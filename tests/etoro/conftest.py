"""Local account double at the HTTP boundary. No credentials or external I/O."""

from __future__ import annotations

import json
from contextlib import ExitStack
from datetime import datetime, timezone
from uuid import UUID

import httpx
import pytest
from fastapi.testclient import TestClient

from hypertrade.etoro.api import create_app
from hypertrade.etoro.config import Settings

ALPHA = "unit-tests-alpha-" * 3
BETA = "unit-tests-beta-" * 3
AUTH = {"Authorization": f"Bearer {ALPHA}"}
OTHER = {"Authorization": f"Bearer {BETA}"}
OPEN = {
    "command_id": "entry-01",
    "strategy_id": "alpha",
    "action": "open",
    "symbol": "AAPL",
    "product": "real",
    "side": "long",
    "units": "10",
}
REDUCE = {
    "command_id": "trim-01",
    "strategy_id": "alpha",
    "action": "reduce",
    "position_id": 9001,
    "units": "3",
}
CLOSE = {"command_id": "exit-01", "strategy_id": "alpha", "action": "close", "position_id": 9001}

ME = "/api/v1/me"
AGGREGATE = "/api/v1/trading/info/demo/aggregate-portfolio"
RULES = "/api/v2/trading/info/demo/eligibility"
PORTFOLIO = "/api/v1/trading/info/demo/portfolio"
CREATE = "/api/v3/trading/execution/demo/orders"
LOOKUP = "/api/v2/trading/info/demo/orders:lookup"
EXIT = "/api/v1/trading/execution/demo/market-close-orders/positions/9001"
CLOSED = "/api/v1/trading/info/demo/close-orders/502"
RATES = "/api/v1/market-data/instruments/rates"
EDIT_STOP = "/api/v2/trading/demo/positions/9001"


def position(position_id, units, **kwargs):
    return {
        "positionID": position_id,
        "instrumentID": 101,
        "CID": 42,
        "orderID": 501,
        "orderType": 17,
        "isBuy": True,
        "leverage": 1,
        "mirrorID": 0,
        "parentPositionID": 0,
        "isDetached": False,
        "settlementTypeID": 1,
        "units": units,
        **kwargs,
    }


def execution(position_id=9001, units=10, price=95.25):
    return {
        "positionId": position_id,
        "state": "open",
        "remainingUnits": units,
        "openingData": {"orderId": 501, "units": units, "avgPrice": price},
    }


class Venue:
    """Fixtures use independent wire spellings from the public eToro schema."""

    def __init__(self):
        self.calls = []
        self.overrides = {}
        self.account_id = 42
        self.currency = "usd"
        self.user_key = "user-fixture"
        self.rules = {
            "instrumentId": 101,
            "symbol": "AAPL",
            "maxUnitsPerOrder": 10000,
            "allowOpenPosition": True,
            "allowClosePosition": True,
            "allowPartialClosePosition": True,
            "unitsQuantityType": "FractionalUnits",
            "allowedOrderQuantityType": "Both",
            "tradeUnitType": "Units",
            "leverageConfigs": [
                {
                    "settlementType": "REAL",
                    "direction": "LONG",
                    "leverageValues": [1],
                    "isPotential": False,
                }
            ],
        }
        self.portfolio = {
            "positions": [position(9002, 4, orderID=499)],
            "orders": [],
            "ordersForOpen": [],
            "ordersForClose": [],
            "ordersForCloseMultiple": [],
        }
        self.lookup = {
            "orderId": 501,
            "accountId": 42,
            "action": "open",
            "transaction": "buy",
            "type": "mkt",
            "requestType": "byUnits",
            "etoroOrderTypeId": 17,
            "status": {"id": 3, "errorCode": 0},
            "asset": {
                "instrumentId": 101,
                "symbol": "AAPL",
                "settlementType": "real",
                "side": "long",
                "leverage": 1,
            },
            "positionExecutions": [execution()],
        }
        self.close_ack_id = 502
        self.closed = {
            "orderID": 502,
            "CID": 42,
            "instrumentID": 101,
            "statusID": 3,
            "positions": [
                {"positionID": 9001, "occurred": "2026-07-14T12:30:01Z", "rate": 101.5, "units": 3}
            ],
        }

    def count(self, path):
        return sum(req.url.path == path for req in self.calls)

    def request(self, path):
        return next(req for req in self.calls if req.url.path == path)

    def __call__(self, request):
        path = request.url.path
        assert request.url.host == "public-api.etoro.com" and request.url.scheme == "https"
        assert path in {ME, RATES} or "/demo/" in path
        assert request.headers["x-api-key"] == "application-fixture"
        assert request.headers["x-user-key"] == self.user_key
        assert "authorization" not in request.headers
        ref = request.headers["x-request-id"]
        assert str(UUID(ref)) == ref
        assert all(req.headers["x-request-id"] != ref for req in self.calls)
        self.calls.append(request)
        method = "POST" if path in {RULES, CREATE, EXIT} else "GET"
        assert request.method == ("PATCH" if path == EDIT_STOP else method)
        if path in self.overrides:
            return self.overrides[path](request)
        if path == ME:
            return httpx.Response(200, json={"demoCid": self.account_id, "realCid": 99})
        if path == AGGREGATE:
            return httpx.Response(200, json={"cid": self.account_id, "accountCurrency": "USD"})
        if path == RULES:
            assert json.loads(request.content) in (
                {"symbols": ["AAPL"], "currency": "USD"},
                {"instrumentIds": [101], "currency": "USD"},
            )
            return httpx.Response(
                200, json={"eligibilities": [self.rules], "currency": self.currency}
            )
        if path == PORTFOLIO:
            return httpx.Response(200, json={"clientPortfolio": self.portfolio})
        if path == RATES:
            assert request.url.params["instrumentIds"] == "101"
            quote = {
                "instrumentID": 101,
                "bid": 999.98,
                "ask": 1000,
                "date": datetime.now(timezone.utc).isoformat(),
            }
            return httpx.Response(200, json={"rates": [quote]})
        if path == EDIT_STOP:
            return httpx.Response(
                202,
                json={
                    "positionId": 9001,
                    "operationId": "c7263cb8-9309-4edd-8148-32ac8f7cf4ca",
                    "referenceId": ref,
                },
            )
        if path == CREATE:
            return httpx.Response(202, json={"orderId": 501, "referenceId": ref})
        if path == LOOKUP:
            return httpx.Response(200, json=self.lookup)
        if path == EXIT:
            return httpx.Response(
                200,
                json={
                    "orderForClose": {
                        "orderID": self.close_ack_id,
                        "CID": 42,
                        "positionID": 9001,
                        "instrumentID": 101,
                        "statusID": 1,
                    }
                },
            )
        if path == f"/api/v1/trading/info/demo/close-orders/{self.close_ack_id}":
            return httpx.Response(200, json=self.closed)
        raise AssertionError(f"Unexpected eToro request {request.method} {path}")


@pytest.fixture
def venue():
    return Venue()


@pytest.fixture
def client_for(tmp_path, venue):
    with ExitStack() as stack:

        def make(mode="demo", **changes):
            kwargs = {
                "mode": mode,
                "tokens": {"alpha": ALPHA, "beta": BETA},
                "db_path": tmp_path / "ledger.db",
            }
            if mode != "paper":
                kwargs.update(api_key="application-fixture", user_key="user-fixture")
            config = Settings(**{**kwargs, **changes})
            app = create_app(config, transport=httpx.MockTransport(venue))
            return stack.enter_context(TestClient(app, headers=AUTH, base_url="http://127.0.0.1"))

        yield make
