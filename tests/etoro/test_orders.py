"""Test the public bot contract against a simulated HTTP broker."""

import json

import httpx
import pytest

from .conftest import (
    CLOSE,
    CLOSED,
    CREATE,
    EXIT,
    LOOKUP,
    OPEN,
    OTHER,
    REDUCE,
    RULES,
    position,
)


def test_open_reduce_replay_close_does_not_touch_manual_position(client_for, venue):
    client = client_for()
    response = client.post("/v1/orders", json=OPEN)
    assert response.status_code == 200, response.text
    result = response.json()
    assert result["status"] == "filled"
    assert result["position_ids"] == [9001]
    assert result["filled_units"] == "10"
    assert result["avg_price"] == "95.25"
    assert result["order_id"] == 501
    assert result["reference_id"] == venue.request(CREATE).headers["x-request-id"]
    assert json.loads(venue.request(CREATE).content) == {
        "instrumentId": 101,
        "action": "open",
        "transaction": "buy",
        "leverage": 1,
        "orderType": "mkt",
        "settlementType": "real",
        "units": 10,
    }
    assert dict(venue.request(LOOKUP).url.params) == {"orderId": "501"}
    venue.portfolio["positions"].append(position(9001, 10))
    assert client.post("/v1/orders", json=REDUCE).json()["status"] == "filled"
    assert json.loads(venue.request(EXIT).content) == {"InstrumentID": 101, "UnitsToDeduct": 3}
    venue.portfolio["positions"][-1]["units"] = 7

    # Restart with the identical DB. The exact same command cannot sell another three.
    client = client_for()
    assert client.post("/v1/orders", json=REDUCE).json()["filled_units"] == "3"
    assert venue.count(EXIT) == 1
    positions = client.get("/v1/positions").json()["positions"]
    assert [(p["position_id"], p["units"]) for p in positions] == [(9001, "7")]
    assert venue.portfolio["positions"][0]["units"] == 4
    assert client.post("/v1/orders", json={**REDUCE, "units": "4"}).status_code == 409
    venue.close_ack_id = venue.closed["orderID"] = 503
    venue.closed["positions"][0]["units"] = 7
    response = client.post("/v1/orders", json=CLOSE)
    assert response.json()["filled_units"] == "7"
    assert response.json()["order_id"] == 503
    assert response.json()["status"] == "filled"
    assert json.loads([r for r in venue.calls if r.url.path == EXIT][-1].content) == {
        "InstrumentID": 101
    }
    venue.portfolio["positions"].pop()
    assert client.get("/v1/positions").json()["positions"] == []
    assert client.post("/v1/orders", json={**CLOSE, "command_id": "again"}).status_code == 409
    assert venue.count(EXIT) == 2


def test_foreign_manual_and_copied_positions_are_not_owned(client_for, venue):
    client = client_for()
    client.post("/v1/orders", json=OPEN).raise_for_status()
    venue.portfolio["positions"].append(position(9001, 10))
    assert client.get("/v1/positions", headers=OTHER).json()["positions"] == []
    assert client.get("/v1/orders/entry-01", headers=OTHER).status_code == 404
    assert client.post("/v1/orders", json=REDUCE, headers=OTHER).status_code == 403
    for cmd in ({**REDUCE, "position_id": 9002}, {**CLOSE, "strategy_id": "beta"}):
        headers = OTHER if cmd["strategy_id"] == "beta" else {}
        assert client.post("/v1/orders", json=cmd, headers=headers).status_code == 409
    venue.portfolio["positions"][-1]["mirrorID"] = 38
    assert client.post("/v1/orders", json=CLOSE).status_code == 409
    assert venue.count(EXIT) == 0


def test_lost_open_recovers_by_reference_after_restart(client_for, venue):
    def timeout(request):
        raise httpx.ReadTimeout("response lost")

    venue.overrides[CREATE] = timeout
    venue.overrides[LOOKUP] = lambda _: httpx.Response(404)
    response = client_for().post("/v1/orders", json=OPEN)
    assert response.status_code == 202
    ref = response.json()["reference_id"]
    assert response.json()["status"] == "unknown"
    del venue.overrides[LOOKUP]
    client = client_for()
    assert client.post("/v1/orders", json={**OPEN, "command_id": "new"}).status_code == 409
    checked = client.get("/v1/orders/entry-01").json()
    assert checked["status"] == "filled" and checked["position_ids"] == [9001]
    assert dict(venue.request(LOOKUP).url.params) == {"referenceId": ref}
    assert client.post("/v1/orders", json={**OPEN, "units": "10.000"}).json() == checked
    assert venue.count(CREATE) == 1


@pytest.mark.parametrize(
    "ack", [{"orderId": True}, {"orderId": 501, "referenceId": "foreign"}, {}, None]
)
def test_invalid_open_ack_forces_a_lookup_by_the_saved_reference(client_for, venue, ack):
    venue.overrides[CREATE] = lambda _: httpx.Response(202, json=ack)
    response = client_for().post("/v1/orders", json=OPEN).json()
    assert response["status"] == "filled"
    assert dict(venue.request(LOOKUP).url.params) == {
        "referenceId": venue.request(CREATE).headers["x-request-id"]
    }
    assert venue.count(CREATE) == 1


@pytest.mark.parametrize("change", [{"positionID": 9002}, {"CID": 99}, {"instrumentID": 103}])
def test_mismatched_close_ack_never_authorizes_a_second_exit(client_for, venue, change):
    client = client_for()
    client.post("/v1/orders", json=OPEN).raise_for_status()
    venue.portfolio["positions"].append(position(9001, 10))
    ack = {"orderID": 502, "CID": 42, "instrumentID": 101, "positionID": 9001, **change}
    venue.overrides[EXIT] = lambda _: httpx.Response(200, json={"orderForClose": ack})
    result = client.post("/v1/orders", json=REDUCE).json()
    assert result["status"] == "review_required" and result["order_id"] is None
    assert client_for().post("/v1/orders", json=CLOSE).status_code == 409
    assert venue.count(EXIT) == 1 and venue.count(CLOSED) == 0


def test_uncertain_exit_blocks_further_sales_even_after_restart(client_for, venue):
    client = client_for()
    client.post("/v1/orders", json=OPEN).raise_for_status()
    venue.portfolio["positions"].append(position(9001, 10))
    venue.overrides[EXIT] = lambda _: httpx.Response(503)
    response = client.post("/v1/orders", json=REDUCE)
    assert response.status_code == 202 and not response.json()["terminal"]
    venue.portfolio["positions"][-1]["units"] = 7
    client = client_for()
    observed = client.get("/v1/orders/trim-01").json()
    assert observed["status"] == "review_required" and observed["observed_units"] == "7"
    assert client.post("/v1/orders", json=REDUCE).status_code == 202
    assert client.post("/v1/orders", json=CLOSE).status_code == 409
    assert venue.count(EXIT) == 1
    assert venue.count(CLOSED) == 0


@pytest.mark.parametrize(
    "change",
    [
        {"allowOpenPosition": False},
        {"maxUnitsPerOrder": 9},
        {"leverageConfigs": []},
        {"symbol": "AAPLE"},
        {"allowedOrderQuantityType": "amountOnly"},
        {"tradeUnitType": "contracts"},
        {
            "leverageConfigs": [
                {"settlementType": "cfd", "direction": "long", "leverageValues": [1]}
            ]
        },
    ],
)
def test_preflight_refuses_ineligible_order_without_submitting(change, venue, client_for):
    venue.rules.update(change)
    assert client_for().post("/v1/orders", json=OPEN).status_code == 422
    assert venue.count(RULES) == 1 and venue.count(CREATE) == 0
