"""Regression cases for each documented eToro status and failure boundary."""

from concurrent.futures import ThreadPoolExecutor
from threading import Barrier, Event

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
    PORTFOLIO,
    REDUCE,
    RULES,
    execution,
    position,
)


@pytest.mark.parametrize(
    "code,state,terminal",
    [
        (1, "pending", False),
        (2, "pending", False),
        (3, "filled", True),
        (4, "rejected", True),
        (5, "partial", False),
        (6, "pending_cancel", False),
        (7, "cancelled", True),
        (8, "expired", True),
        (9, "cancelled_partial", True),
        (10, "rejected_partial", True),
        (11, "waiting_for_market", False),
        (12, "pending", False),
    ],
)
def test_open_statuses_preserve_partial_fills(client_for, venue, code, state, terminal):
    client = client_for()
    expected = 10 if code == 3 else 3 if code in {5, 9, 10} else 0
    venue.lookup["status"] = {"id": code, "errorCode": 37 if code in {4, 10} else 0}
    venue.lookup["positionExecutions"] = [execution(units=expected)] if expected else []
    response = client.post("/v1/orders", json=OPEN)
    assert response.status_code == (200 if terminal else 202)
    order = response.json()
    assert order["status"] == state and order["terminal"] == terminal
    assert order["broker_status_id"] == code
    assert order["filled_units"] == str(expected)
    assert order["position_ids"] == ([9001] if expected else [])
    assert order["error_code"] == (37 if code in {4, 10} else None)
    assert client.get("/v1/orders").json() == ([] if terminal else [order])
    assert client.get("/v1/orders", headers=OTHER).json() == []
    assert client.post("/v1/orders", json=OPEN).json() == order
    if not terminal:
        assert client.post("/v1/orders", json={**OPEN, "command_id": "again"}).status_code == 409
        venue.lookup.update(status={"id": 3}, positionExecutions=[execution()])
    result = client_for().get("/v1/orders/entry-01").json()
    assert result["terminal"]
    assert result["filled_units"] == (str(expected) if terminal else "10")
    assert venue.count(CREATE) == 1
    assert venue.count(LOOKUP) == (1 if terminal else 2)


def test_multiple_executions_include_every_position_and_weighted_average(venue, client_for):
    venue.lookup["positionExecutions"] = [execution(9001, 2, 10), execution(9003, 8, 15)]
    venue.portfolio["positions"] += [position(9001, 2), position(9003, 8)]
    client = client_for()
    result = client.post("/v1/orders", json=OPEN).json()
    assert result["position_ids"] == [9001, 9003]
    assert result["avg_price"] == "14" and result["filled_units"] == "10"
    assert [p["units"] for p in client.get("/v1/positions").json()["positions"]] == ["2", "8"]


def test_individual_opening_order_is_preserved_across_restart(venue, client_for):
    venue.lookup["positionExecutions"][0]["openingData"]["orderId"] = 5001
    order = client_for().post("/v1/orders", json=OPEN).json()
    assert order["order_id"] == 501 and order["opening_order_ids"] == {"9001": 5001}
    venue.portfolio["positions"].append(position(9001, 10, orderID=5001))
    restarted = client_for()
    managed = restarted.get("/v1/positions").json()["positions"][0]
    assert managed["opening_order_id"] == 5001 and managed["opening_order_type_id"] == 17
    assert restarted.post("/v1/orders", json=REDUCE).json()["status"] == "filled"
    assert venue.count(EXIT) == 1


def test_partial_open_cannot_change_opening_order_on_later_polls(venue, client_for):
    venue.lookup.update(status={"id": 5}, positionExecutions=[execution(units=2)])
    order = client_for().post("/v1/orders", json=OPEN).json()
    assert order["status"] == "partial"
    venue.lookup.update(status={"id": 3}, positionExecutions=[execution()])
    venue.lookup["positionExecutions"][0]["openingData"]["orderId"] = 5001
    later = client_for().get("/v1/orders/entry-01").json()
    assert later["status"] == "partial" and later["filled_units"] == "2"
    assert later["opening_order_ids"] == {"9001": 501}


@pytest.mark.parametrize(
    "change",
    [
        {"accountId": 100},
        {"action": "close"},
        {"transaction": "sellShort"},
        {"type": "mit"},
        {"requestType": "byAmount"},
        {"etoroOrderTypeId": None},
        {"orderId": 700},
        {"asset": {"instrumentId": 555}},
        {"status": {"id": 99}},
        {"status": {"id": True}},
        {"status": {"id": 1}},
        {"status": {"id": 4}},
        {"status": {"id": 11}},
        {"requestedUnits": 11},
        {"positionExecutions": []},
        {"positionExecutions": [execution(units=15)]},
        {"positionExecutions": [execution(units=5), execution(units=5)]},
        {"positionExecutions": [execution(price=0)]},
        {"positionExecutions": [execution(position_id=True)]},
    ],
)
def test_inconsistent_open_never_appears_filled_or_authorizes_an_exit(change, venue, client_for):
    venue.lookup.update(change)
    client = client_for()
    response = client.post("/v1/orders", json=OPEN)
    assert response.status_code == 202
    assert not response.json()["terminal"] and response.json()["filled_units"] == "0"
    assert client.get("/v1/positions").json()["positions"] == []
    assert client.post("/v1/orders", json=REDUCE).status_code == 409
    assert not venue.count(EXIT)


def test_close_pending_then_partial_then_cancelled_after_restart(client_for, venue):
    client = client_for()
    client.post("/v1/orders", json=OPEN).raise_for_status()
    venue.portfolio["positions"].append(position(9001, 10))
    venue.closed.update(statusID=11, positions=[{"positionID": 9001, "units": 3}])
    response = client.post("/v1/orders", json=REDUCE)
    assert response.status_code == 202
    assert response.json()["status"] == "waiting_for_market"
    assert response.json()["filled_units"] == "0"
    assert client.post("/v1/orders", json=CLOSE).status_code == 409
    venue.closed.update(
        statusID=5,
        positions=[
            {
                "positionID": 9001,
                "units": 2,
                "rate": 101.5,
                "occurred": "2026-07-14T12:31:00Z",
            }
        ],
    )
    venue.portfolio["positions"][-1]["units"] = 8
    client = client_for()
    for _ in range(2):
        result = client.get("/v1/orders/trim-01").json()
        assert result["status"] == "partial" and result["filled_units"] == "2"
        assert not result["terminal"]
    venue.closed["statusID"] = 9
    assert client.get("/v1/orders/trim-01").json()["terminal"]
    assert client.app.state.executor.ledger.owned("alpha", 9001).units == 8
    assert client.get("/v1/positions").json()["positions"][0]["units"] == "8"
    assert venue.count(EXIT) == 1 and venue.count(CLOSED) == 4


@pytest.mark.parametrize(
    "change",
    [
        {"statusID": 3, "positions": []},
        {"positions": [{"positionID": 9001, "units": 3}]},
        {"positions": [{"positionID": 9002, "rate": 91, "occurred": "x", "units": 3}]},
        {"instrumentID": 999},
        {"CID": 44},
        {"orderID": 504},
        {"statusID": 777},
    ],
)
def test_uncorroborated_close_stays_pending(change, venue, client_for):
    client = client_for()
    client.post("/v1/orders", json=OPEN).raise_for_status()
    venue.portfolio["positions"].append(position(9001, 10))
    venue.closed.update(change)
    response = client.post("/v1/orders", json=REDUCE)
    assert response.status_code == 202
    assert response.json()["filled_units"] == "0"
    assert client.post("/v1/orders", json=CLOSE).status_code == 409
    assert venue.count(EXIT) == 1


def test_preflight_error_does_not_consume_command_id(venue, client_for):
    client = client_for()
    venue.overrides[RULES] = lambda _: httpx.Response(429, headers={"Retry-After": "17"})
    response = client.post("/v1/orders", json=OPEN)
    assert response.status_code == 503 and response.headers["retry-after"] == "17"
    assert venue.count(CREATE) == 0
    del venue.overrides[RULES]
    assert client.post("/v1/orders", json=OPEN).json()["status"] == "filled"


def test_throttled_submission_is_not_automatically_retried(venue, client_for):
    client = client_for()
    venue.overrides[CREATE] = lambda _: httpx.Response(429, headers={"Retry-After": "11"})
    for _ in range(3):
        response = client.post("/v1/orders", json=OPEN)
        assert response.headers["retry-after"] == "11"
        assert response.json()["status"] == "rejected"
    assert venue.count(CREATE) == 1 and venue.count(LOOKUP) == 0


def test_throttled_lookup_persists_order_id_and_does_not_repost(venue, client_for):
    venue.overrides[LOOKUP] = lambda _: httpx.Response(429, headers={"Retry-After": "6"})
    response = client_for().post("/v1/orders", json=OPEN)
    assert response.status_code == 202 and response.headers["retry-after"] == "6"
    assert response.json()["order_id"] == 501
    del venue.overrides[LOOKUP]
    client = client_for()
    assert client.get("/v1/orders/entry-01").json()["status"] == "filled"
    assert venue.count(CREATE) == 1 and venue.count(LOOKUP) == 2


def test_two_instances_and_simultaneous_duplicate_mutate_only_once(client_for, venue):
    clients = [client_for(), client_for()]
    gate = Barrier(2, timeout=5)

    def verify(request):
        gate.wait()
        return httpx.Response(200, json={"eligibilities": [venue.rules]})

    venue.overrides[RULES] = verify
    with ThreadPoolExecutor(2) as pool:
        replies = list(pool.map(lambda c: c.post("/v1/orders", json=OPEN), clients))
    assert {r.status_code for r in replies} <= {200, 202}
    assert len({r.json()["reference_id"] for r in replies}) == 1
    assert venue.count(CREATE) == 1
    assert clients[0].get("/v1/orders/entry-01").json()["status"] == "filled"


def test_slow_poll_cannot_regress_a_newer_result(client_for, venue):
    client = client_for()
    venue.overrides[LOOKUP] = lambda _: httpx.Response(500)
    response = client.post("/v1/orders", json=OPEN)
    assert response.status_code == 202
    started, release = Event(), Event()

    def slow_lookup(request):
        started.set()
        assert release.wait(timeout=5)
        return httpx.Response(
            200, json={**venue.lookup, "status": {"id": 1}, "positionExecutions": []}
        )

    venue.overrides[LOOKUP] = slow_lookup
    with ThreadPoolExecutor(1) as pool:
        first = pool.submit(client.get, "/v1/orders/entry-01")
        assert started.wait(timeout=5)
        del venue.overrides[LOOKUP]
        assert client.get("/v1/orders/entry-01").json()["status"] == "filled"
        release.set()
        assert first.result().json()["status"] == "filled"
    assert client_for().get("/v1/orders/entry-01").json()["status"] == "filled"


@pytest.mark.parametrize(
    "change",
    [
        {"units": 9},
        {"isBuy": False},
        {"settlementTypeID": 0},
        {"settlementTypeID": True},
        {"mirrorID": False},
        {"parentPositionID": 600},
        {"isDetached": True},
        {"orderID": 498},
        {"orderType": 18},
        {"CID": 31},
        {"instrumentID": 102},
        {"leverage": 2},
        {"leverage": True},
    ],
)
def test_portfolio_must_match_receipt_before_any_exit(client_for, venue, change):
    client = client_for()
    client.post("/v1/orders", json=OPEN).raise_for_status()
    venue.portfolio["positions"].append({**position(9001, 10), **change})
    assert client.post("/v1/orders", json=CLOSE).status_code == 409
    assert venue.count(EXIT) == 0 and venue.count(PORTFOLIO) == 1


def test_verify_missing_close_id_only_with_a_matching_reference_and_receipt(client_for, venue):
    client = client_for()
    client.post("/v1/orders", json=OPEN).raise_for_status()
    venue.portfolio["positions"].append(position(9001, 10))
    venue.overrides[EXIT] = lambda _: httpx.Response(502)
    result = client.post("/v1/orders", json=REDUCE).json()
    assert result["status"] == "review_required"
    venue.portfolio["positions"][-1]["units"] = 7

    # Resolving an uncertain write must itself be possible with a read-only key.
    client = client_for("read_only")
    path = "/v1/orders/trim-01/verify-close"
    receipt = {"order_id": 502}
    assert client.post(path, json=receipt, headers=OTHER).status_code == 404
    assert client.post(path, json=receipt).status_code == 409
    venue.closed["referenceID"] = "unrelated-command"
    assert client.post(path, json=receipt).status_code == 409
    assert client.get("/v1/orders/trim-01").json()["status"] == "review_required"
    venue.closed["referenceID"] = result["reference_id"]
    confirmed = client.post(path, json=receipt).json()
    assert confirmed["order_id"] == 502 and confirmed["status"] == "filled"
    assert client.post(path, json=receipt).json() == confirmed
    assert client.get("/v1/orders").json() == []
    assert client.app.state.executor.ledger.owned("alpha", 9001).units == 7
    assert venue.count(EXIT) == 1
    assert client.post("/v1/orders/entry-01/verify-close", json=receipt).status_code == 409


def test_overlapping_reductions_recheck_balance_in_transaction(client_for, venue, monkeypatch):
    first, second = client_for(), client_for()
    first.post("/v1/orders", json=OPEN).raise_for_status()
    venue.portfolio["positions"].append(position(9001, 10))
    ledger = first.app.state.executor.ledger
    reserve = ledger.reserve

    def during_preflight(cmd, order):
        # Another process changed the balance after the first portfolio GET.
        assert second.post("/v1/orders", json=REDUCE).json()["status"] == "filled"
        venue.portfolio["positions"][-1]["units"] = 7
        return reserve(cmd, order)

    monkeypatch.setattr(ledger, "reserve", during_preflight)
    assert first.post("/v1/orders", json={**REDUCE, "command_id": "trim-02"}).status_code == 409
    assert venue.count(EXIT) == 1


def test_identical_close_finishing_during_validation_returns_the_winning_receipt(
    client_for, venue, monkeypatch
):
    first, second = client_for(), client_for()
    first.post("/v1/orders", json=OPEN).raise_for_status()
    venue.portfolio["positions"].append(position(9001, 10))
    venue.closed["positions"][0]["units"] = 10
    ledger = first.app.state.executor.ledger
    owned = ledger.owned

    def finish_duplicate(*args):
        # Both workers saw a new command, but the position is already gone
        # by the time the first worker checks its ownership.
        second.post("/v1/orders", json=CLOSE).raise_for_status()
        return owned(*args)

    monkeypatch.setattr(ledger, "owned", finish_duplicate)
    original = first.post("/v1/orders", json=CLOSE)
    assert original.status_code == 200
    assert original.json() == second.get("/v1/orders/exit-01").json()
    assert original.json()["filled_units"] == "10"
    assert venue.count(EXIT) == 1


def test_broker_cannot_reassign_an_existing_position(venue, client_for):
    client = client_for()
    client.post("/v1/orders", json=OPEN).raise_for_status()
    # A bad lookup claims the same position for a different strategy.
    command = {**OPEN, "command_id": "b-001", "strategy_id": "beta"}
    assert client.post("/v1/orders", json=command, headers=OTHER).status_code == 502
    venue.portfolio["positions"].append(position(9001, 10))
    assert client.get("/v1/positions", headers=OTHER).json()["positions"] == []
    assert client.get("/v1/positions").json()["positions"][0]["position_id"] == 9001


def test_explicit_cfd_fractional_open_and_terminal_partial_fill(client_for, venue):
    venue.rules.update(
        allowedOrderQuantityType="unitsOnly",
        unitsQuantityType="fractional",
        leverageConfigs=[
            {
                "settlementType": "cfd",
                "direction": "long",
                "leverageValues": [1],
                "isPotential": False,
                "minStopLossPercentage": 10,
                "maxStopLossPercentage": 50,
                "allowStopLossTakeProfit": True,
            }
        ],
    )
    venue.lookup["asset"]["settlementType"] = "cfd"
    venue.lookup["positionExecutions"] = [execution(units=0.1)]
    response = client_for().post(
        "/v1/orders", json={**OPEN, "units": "0.123456789", "product": "cfd"}
    )
    order = response.json()
    assert order["terminal"] and order["filled_units"] == "0.1"
    assert order["requested_units"] == "0.123456789"
    assert order["status"] == "filled_partial"
    assert b"0.123456789" in venue.request(CREATE).content
