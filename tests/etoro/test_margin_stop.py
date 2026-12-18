"""Verify stop sizing and edits at the same HTTP boundary as Demo trading."""

import json
from datetime import datetime, timezone

import httpx
import pytest

from .conftest import CLOSE, CREATE, EDIT_STOP, EXIT, OTHER, RATES, execution, position

ENTRY = {
    "command_id": "margin-open",
    "strategy_id": "alpha",
    "action": "open",
    "symbol": "AAPL",
    "product": "cfd",
    "side": "long",
    "leverage": 2,
    "amount_usd": "1000",
}
EDIT = {
    "command_id": "margin-stop",
    "strategy_id": "alpha",
    "action": "set_margin_stop",
    "position_id": 9001,
    "expected_stop_loss_rate": "1280.48",
}


@pytest.fixture
def broker(venue):
    venue.rules["leverageConfigs"] = [
        {
            "direction": "long",
            "leverageValues": [2],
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
        requestedUnits=1.36667,
        orderCurrency="usd",
        positionExecutions=[execution(units=1.36667, price=1463.41)],
    )

    def rates(_):
        date = datetime.now(timezone.utc).isoformat()
        return httpx.Response(
            200,
            json={"rates": [{"instrumentID": 101, "bid": 1463.4, "ask": 1463.41, "date": date}]},
        )

    venue.overrides[RATES] = rates
    return venue


@pytest.fixture
def managed(broker, client_for):
    client = client_for(allow_2x=True)
    entry = {**ENTRY, "stop_loss_rate": "1280.48"}
    assert client.post("/v1/orders", json=entry).json()["status"] == "filled"
    broker.portfolio["positions"].append(
        position(
            9001,
            1.36667,
            leverage=2,
            settlementTypeID=0,
            stopLossRate=1280.48,
            isNoStopLoss=False,
            openRate=1463.41,
            openConversionRate=1,
            initialAmountInDollars=999.99,
            amount=999.99,
            isTslEnabled=False,
            takeProfitRate=5000,
        )
    )
    return client


@pytest.mark.parametrize("maximum, target", [(50, 1097.56), (80, 1097.56), (25, 1280.49)])
def test_default_cap_uses_margin_and_rounds_up(broker, client_for, maximum, target):
    broker.rules["leverageConfigs"][0]["maxStopLossPercentage"] = maximum
    client = client_for(allow_2x=True)
    result = client.post("/v1/orders", json=ENTRY).json()
    assert result["status"] == "filled"
    assert result["stop_loss_rate"] == str(target)
    payload = json.loads(broker.request(CREATE).content)
    assert payload["stopLossRate"] == target and payload["stopLossType"] == "fixed"
    assert client.post("/v1/orders", json=ENTRY).json() == result
    assert broker.count(CREATE) == broker.count(RATES) == 1


@pytest.mark.parametrize("rate", ["1097.55", "1400", "1800"])
def test_out_of_bounds_explicit_rate_is_refused(broker, client_for, rate):
    result = client_for(allow_2x=True).post("/v1/orders", json={**ENTRY, "stop_loss_rate": rate})
    assert result.status_code == 422 and broker.count(CREATE) == 0


@pytest.mark.parametrize(
    "bad",
    [
        {"instrumentID": 200},
        {"ask": True},
        {"bid": 1800},
        {"date": "2021-01-01T10:00:00Z"},
        {"date": "invalid"},
        {"date": "2026-01-01T00:00:00"},
    ],
)
def test_bad_or_stale_quote_never_trades(broker, client_for, bad):
    row = {
        "instrumentID": 101,
        "bid": 998,
        "ask": 999,
        "date": datetime.now(timezone.utc).isoformat(),
        **bad,
    }
    broker.overrides[RATES] = lambda _: httpx.Response(200, json={"rates": [row]})
    assert client_for(allow_2x=True).post("/v1/orders", json=ENTRY).status_code == 503
    assert not broker.count(CREATE)


def test_edit_uses_booked_margin_and_preserves_take_profit_and_units(broker, managed, client_for):
    response = managed.post("/v1/orders", json=EDIT)
    assert response.status_code == 202
    assert not response.json()["terminal"] and response.json()["operation_id"]
    assert json.loads(broker.request(EDIT_STOP).content) == {
        "stopLossRate": 1097.57,
        "stopLossType": "fixed",
    }
    assert managed.post("/v1/orders", json=EDIT).status_code == 202
    assert (
        managed.post("/v1/orders/margin-stop/verify-close", json={"order_id": 502}).status_code
        == 409
    )
    client = client_for("read_only")
    row = broker.portfolio["positions"][-1]
    row["stopLossRate"] = 1097.57
    result = client.get("/v1/orders/margin-stop").json()
    assert result["status"] == "stop_confirmed" and result["terminal"]
    assert result["filled_units"] == "0" and result["stop_loss_rate"] == "1097.57"
    assert client.get("/v1/orders").json() == []
    assert client.get("/v1/positions").json()["positions"][0]["units"] == "1.36667"
    assert managed.post("/v1/orders", json=EDIT).json() == result
    assert broker.count(EDIT_STOP) == broker.count(CREATE) == 1
    assert not broker.count(EXIT)


@pytest.mark.parametrize(
    "change",
    [
        {"orderID": 82},
        {"leverage": 1},
        {"stopLossRate": 1210},
        {"isTslEnabled": True},
        {"isNoStopLoss": True},
        {"units": 1},
        {"openConversionRate": 0.9},
    ],
)
def test_unexpected_changes_block_stop_edit(broker, managed, change):
    broker.portfolio["positions"][-1].update(change)
    assert managed.post("/v1/orders", json=EDIT).status_code in (409, 422)
    assert not broker.count(EDIT_STOP)


def test_edit_access_and_broker_permissions(broker, managed, client_for):
    assert client_for("read_only").post("/v1/orders", json=EDIT).status_code == 403
    assert managed.post("/v1/orders", headers=OTHER, json=EDIT).status_code == 403
    assert managed.post("/v1/orders", json={**EDIT, "position_id": 9002}).status_code == 409
    broker.rules["leverageConfigs"][0]["allowEditStopLoss"] = False
    assert managed.post("/v1/orders", json=EDIT).status_code == 422
    assert not broker.count(EDIT_STOP)


def test_uncertain_edit_does_not_prevent_full_exit(broker, managed):
    broker.overrides[EDIT_STOP] = lambda _: httpx.Response(503)
    assert managed.post("/v1/orders", json=EDIT).status_code == 202
    assert managed.post("/v1/orders", json={**EDIT, "command_id": "again"}).status_code == 409
    broker.closed["positions"][0]["units"] = 1.36667
    assert managed.post("/v1/orders", json=CLOSE).json()["status"] == "filled"
    assert managed.get("/v1/orders/margin-stop").json()["status"] == "superseded"
    assert managed.get("/v1/orders").json() == []
    assert broker.count(EDIT_STOP) == broker.count(EXIT) == 1


def test_noop_edit_checks_current_stop_without_a_write(broker, managed):
    broker.portfolio["positions"][-1]["stopLossRate"] = 1097.57
    cmd = {**EDIT, "expected_stop_loss_rate": "1097.57"}
    result = managed.post("/v1/orders", json=cmd).json()
    assert result["status"] == "stop_confirmed" and result["terminal"]
    assert not broker.count(EDIT_STOP)


@pytest.mark.parametrize(
    "changes",
    [
        {"maxStopLossPercentage": None},
        {"minStopLossPercentage": 60},
        {"minStopLossPercentage": 30, "maxStopLossPercentage": 20},
    ],
)
def test_incomplete_or_conflicting_limits_block_cfd_entries(broker, client_for, changes):
    broker.rules["leverageConfigs"][0].update(changes)
    assert client_for(allow_2x=True).post("/v1/orders", json=ENTRY).status_code == 422
    assert not broker.count(CREATE)


def test_unit_cfd_at_1x_uses_half_the_ask(broker, client_for):
    broker.rules["leverageConfigs"][0]["leverageValues"] = [1]
    broker.lookup["asset"]["leverage"] = 1
    broker.lookup.update(requestType="byUnits", requestedUnits=1.36667)
    cmd = {**ENTRY, "leverage": 1, "units": "1.36667"}
    del cmd["amount_usd"]
    result = client_for().post("/v1/orders", json=cmd).json()
    assert result["status"] == "filled"
    assert json.loads(broker.request(CREATE).content)["stopLossRate"] == 731.71


def test_edit_is_conditional_on_the_original_strategy_and_stop(broker, managed):
    wrong_strategy = {**EDIT, "strategy_id": "beta"}
    assert managed.post("/v1/orders", headers=OTHER, json=wrong_strategy).status_code == 409
    broker.portfolio["ordersForClose"].append({"positionID": 9001})
    assert managed.post("/v1/orders", json=EDIT).status_code == 409
    assert not broker.count(EDIT_STOP)
