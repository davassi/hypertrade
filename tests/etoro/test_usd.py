"""Demo USD sizing, fixed stops and trading-only keys."""

import json

import httpx
import pytest

from .conftest import AGGREGATE, CLOSE, CREATE, EXIT, ME, OPEN, execution, position

BUY = {
    "command_id": "usd-1",
    "strategy_id": "alpha",
    "action": "open",
    "symbol": "AAPL",
    "product": "cfd",
    "side": "long",
    "leverage": 2,
    "amount_usd": "1000",
    "stop_loss_rate": "875.00",
}


@pytest.fixture
def cfd(venue):
    venue.rules["leverageConfigs"] = [
        {
            "direction": "long",
            "leverageValues": [2, 5],
            "settlementType": "cfd",
            "isPotential": False,
            "minPositionAmount": 10,
            "minStopLossPercentage": 10,
            "maxStopLossPercentage": 50,
            "allowStopLossTakeProfit": True,
            "allowEditStopLoss": True,
        }
    ]
    venue.lookup["asset"].update(leverage=2, settlementType="CFD")
    venue.lookup.update(
        requestType="byAmount",
        requestedAmount=1000,
        requestedUnits=2,
        orderCurrency="usd",
        openStopLossRate=875,
        positionExecutions=[execution(units=2, price=1000)],
    )
    return venue


def test_trading_only_key_and_2x_order_survive_restart(cfd, client_for):
    cfd.overrides[ME] = lambda _: httpx.Response(403)
    client = client_for(allow_2x=True)
    assert client.get("/ready").status_code == 200
    rules = client.get("/v1/instruments?symbol=AAPL").json()["long_usd"]
    assert rules == [
        {
            "product": "cfd",
            "leverage": 2,
            "min_amount_usd": "10",
            "min_stop_loss_pct": "10",
            "max_stop_loss_pct": "50",
        }
    ]
    result = client.post("/v1/orders", json=BUY).json()
    assert result["requested_units"] is None
    assert result["requested_amount_usd"] == "1000"
    assert result["status"] == "filled" and result["filled_units"] == "2"
    assert json.loads(cfd.request(CREATE).content) == {
        "instrumentId": 101,
        "action": "open",
        "transaction": "buy",
        "orderType": "mkt",
        "settlementType": "cfd",
        "leverage": 2,
        "amount": 1000,
        "orderCurrency": "usd",
        "stopLossRate": 875,
        "stopLossType": "fixed",
    }
    assert cfd.count(AGGREGATE) == 1
    cfd.portfolio["positions"].append(
        position(9001, 2, leverage=2, settlementTypeID=0, stopLossRate=875, isNoStopLoss=False)
    )
    restarted = client_for()
    assert restarted.post("/v1/orders", json={**BUY, "amount_usd": 1000}).json() == result
    assert restarted.post("/v1/orders", json={**BUY, "stop_loss_rate": 880}).status_code == 409
    current = restarted.get("/v1/positions").json()["positions"][0]
    assert current["leverage"] == 2 and current["stop_loss_rate"] == "875"
    cfd.portfolio["positions"][-1]["stopLossRate"] = 900
    assert restarted.get("/v1/positions").json()["positions"][0]["stop_loss_rate"] == "900"
    cfd.portfolio["positions"][-1]["isNoStopLoss"] = True
    assert restarted.get("/v1/positions").json()["positions"][0]["stop_loss_rate"] is None
    cfd.portfolio["positions"][-1]["leverage"] = 1
    assert restarted.post("/v1/orders", json=CLOSE).status_code == 409
    cfd.portfolio["positions"][-1]["leverage"] = 2
    cfd.closed["positions"][0]["units"] = 2
    assert restarted.post("/v1/orders", json=CLOSE).json()["status"] == "filled"
    assert cfd.count(CREATE) == cfd.count(EXIT) == 1


@pytest.mark.parametrize("cid", [None, 0, "42", True, 43])
def test_identity_fallback_rejects_bad_or_changed_demo_cid(cid, venue, client_for):
    assert client_for().get("/ready").status_code == 200
    venue.overrides[ME] = lambda _: httpx.Response(403)
    venue.overrides[AGGREGATE] = lambda _: httpx.Response(200, json={"cid": cid})
    assert client_for().post("/v1/orders", json=OPEN).status_code == 503
    assert not venue.count(CREATE)


@pytest.mark.parametrize("status", [401, 429, 500])
def test_identity_fallback_only_for_403(status, venue, client_for):
    venue.overrides[ME] = lambda _: httpx.Response(status)
    assert client_for().get("/ready").status_code == 503
    assert not venue.count(AGGREGATE)


def test_usd_requires_network_and_leverage_is_opt_in(cfd, client_for):
    assert client_for().post("/v1/orders", json=BUY).status_code == 403
    assert client_for("read_only", allow_2x=True).post("/v1/orders", json=BUY).status_code == 403
    assert not cfd.count(CREATE)


def test_paper_cannot_convert_money_into_units(cfd, client_for):
    assert client_for("paper", allow_2x=True).post("/v1/orders", json=BUY).status_code == 422
    assert not cfd.calls


@pytest.mark.parametrize(
    "change",
    [
        {"units": 2},
        {"amount_usd": None},
        {"amount_usd": True},
        {"amount_usd": "3.123"},
        {"amount_usd": 0},
        {"amount_usd": 9},
        {"leverage": 3},
        {"leverage": "2"},
        {"stop_loss_rate": 0},
        {"stop_loss_rate": 749},
        {"product": "real"},
        {"side": "short"},
    ],
)
def test_unsupported_sizes_and_unprotected_entries_never_execute(change, cfd, client_for):
    assert client_for(allow_2x=True).post("/v1/orders", json={**BUY, **change}).status_code == 422
    assert not cfd.count(CREATE)


@pytest.mark.parametrize(
    "change",
    [
        {"direction": "short"},
        {"isPotential": True},
        {"leverageValues": [1, 5]},
        {"allowStopLossTakeProfit": False},
        {"settlementType": "real"},
    ],
)
def test_requires_exact_product_leverage_and_stop_support(change, cfd, client_for):
    cfd.rules["leverageConfigs"][0].update(change)
    assert client_for(allow_2x=True).post("/v1/orders", json=BUY).status_code == 422
    assert not cfd.count(CREATE)


@pytest.mark.parametrize(
    "change",
    [
        {"requestType": "byUnits"},
        {"requestedAmount": 500},
        {"orderCurrency": "eur"},
        {"requestedUnits": 1},
        {"accountId": 43},
    ],
)
def test_usd_mismatches_never_create_owned_position(change, cfd, client_for):
    cfd.lookup.update(change)
    client = client_for(allow_2x=True)
    assert client.post("/v1/orders", json=BUY).status_code == 202
    assert client.get("/v1/positions").json()["positions"] == []
    assert client.post("/v1/orders", json=BUY).status_code == 202
    assert cfd.count(CREATE) == 1


def test_1x_usd_order_can_finish_with_a_partial_fill(venue, client_for):
    client = client_for()
    venue.rules["leverageConfigs"][0]["minPositionAmount"] = 10
    venue.lookup.update(
        requestType="byAmount", requestedAmount=1000, orderCurrency="usd", requestedUnits=12
    )
    cmd = {**BUY, "product": "real", "leverage": 1, "stop_loss_rate": None}
    result = client.post("/v1/orders", json=cmd).json()
    assert result["status"] == "filled_partial"
    assert "stopLossRate" not in json.loads(venue.request(CREATE).content)


@pytest.mark.parametrize("currency", ["eur", None, True])
def test_usd_sizing_requires_usd_rules(currency, cfd, client_for):
    cfd.currency = currency
    assert client_for(allow_2x=True).post("/v1/orders", json=BUY).status_code == 422
    assert not cfd.count(CREATE)


def test_lookup_for_closed_usd_trade_never_reopens_stale_balance(cfd, client_for):
    cfd.lookup["positionExecutions"][0]["state"] = "closed"
    client = client_for(allow_2x=True)
    assert client.post("/v1/orders", json=BUY).json()["status"] == "filled"
    assert client.app.state.executor.ledger.positions("alpha") == []


def test_usd_lookup_pending_then_filled_after_restart(cfd, client_for):
    cfd.lookup.update(status={"id": 2}, positionExecutions=[], requestedUnits=None)
    first = client_for(allow_2x=True).post("/v1/orders", json=BUY)
    assert first.status_code == 202
    cfd.lookup.update(
        status={"id": 3}, requestedUnits=2, positionExecutions=[execution(units=2, price=1000)]
    )
    order = client_for("read_only").get("/v1/orders/usd-1").json()
    assert order["status"] == "filled" and order["filled_units"] == "2"
    assert cfd.count(CREATE) == 1


def test_legacy_unit_order_payload_survives_schema_change():
    from hypertrade.etoro.models import Open

    assert Open(**OPEN).model_dump_json(exclude_none=True) == json.dumps(
        {**OPEN, "leverage": 1}, separators=(",", ":")
    )
