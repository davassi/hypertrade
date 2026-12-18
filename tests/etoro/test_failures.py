"""Integration boundaries that are easy to miss in a normal open/close cycle."""

import json
import sqlite3

import httpx
import pytest

from hypertrade.etoro.__main__ import main

from .conftest import ALPHA, CLOSE, CREATE, EXIT, LOOKUP, OPEN, PORTFOLIO, REDUCE, RULES, position


def test_entry_point_defaults_to_local_paper_and_never_uses_proxy_headers(monkeypatch):
    monkeypatch.setenv("HYPERTRADE_ETORO_TOKENS", json.dumps({"alpha": ALPHA}))
    monkeypatch.setenv("HYPERTRADE_ENVIRONMENT", "prod")
    captured = {}
    monkeypatch.setattr("uvicorn.run", lambda app, **kwargs: captured.update(app=app, **kwargs))
    main()
    assert captured["app"].state.executor.settings.mode == "paper"
    assert captured["host"] == "127.0.0.1" and captured["port"] == 6490
    assert captured["proxy_headers"] is False
    assert captured["access_log"] is False


@pytest.mark.parametrize("value", ["not-json", "{}", '{"alpha":"weak"}'])
def test_bad_token_configuration_has_a_safe_startup_error(monkeypatch, value):
    monkeypatch.setenv("HYPERTRADE_ETORO_TOKENS", value)
    with pytest.raises(SystemExit) as exc:
        main()
    assert "HYPERTRADE_ETORO_" in str(exc.value)
    assert value not in str(exc.value)


def test_failed_reservation_never_executes(client_for, venue, monkeypatch):
    client = client_for()

    def fail(*args):
        raise sqlite3.OperationalError("private database data")

    monkeypatch.setattr(client.app.state.executor.ledger, "reserve", fail)
    response = client.post("/v1/orders", json=OPEN)
    assert response.status_code == 503 and "private database data" not in response.text
    assert venue.count(CREATE) == 0


def test_lost_local_ack_write_recovers_by_persisted_uuid(client_for, venue, monkeypatch):
    client = client_for()

    def fail(*args):
        raise sqlite3.OperationalError("disk unavailable")

    monkeypatch.setattr(client.app.state.executor.ledger, "save", fail)
    assert client.post("/v1/orders", json=OPEN).status_code == 503
    restarted = client_for()
    assert restarted.post("/v1/orders", json=OPEN).status_code == 202
    assert restarted.get("/v1/orders/entry-01").json()["status"] == "filled"
    assert venue.count(CREATE) == 1
    assert (
        venue.request(LOOKUP).url.params["referenceId"]
        == venue.request(CREATE).headers["x-request-id"]
    )


@pytest.mark.parametrize("units", ["10", "10.1"])
def test_reduction_cannot_be_a_full_close(venue, client_for, units):
    client = client_for()
    client.post("/v1/orders", json=OPEN).raise_for_status()
    assert client.post("/v1/orders", json={**REDUCE, "units": units}).status_code == 422
    assert venue.count(EXIT) == 0


@pytest.mark.parametrize(
    "limits",
    [
        {"allowClosePosition": False},
        {"allowPartialClosePosition": False},
        {"maxUnitsPerOrder": 1},
        {"unitsQuantityType": "whole"},
    ],
)
def test_exit_eligibility_checked_for_the_actual_instrument(venue, client_for, limits):
    client = client_for()
    client.post("/v1/orders", json=OPEN).raise_for_status()
    venue.portfolio["positions"].append(position(9001, 10))
    venue.rules.update(limits)
    assert client.post("/v1/orders", json={**REDUCE, "units": "2.5"}).status_code == 422
    assert venue.count(EXIT) == 0


@pytest.mark.parametrize(
    "group, pending",
    [
        ("ordersForClose", {"positionID": 9001}),
        ("ordersForCloseMultiple", {"orderID": 700}),
    ],
)
def test_external_close_already_pending(venue, client_for, group, pending):
    client = client_for()
    client.post("/v1/orders", json=OPEN).raise_for_status()
    venue.portfolio["positions"].append(position(9001, 10))
    venue.portfolio[group].append(pending)
    assert client.post("/v1/orders", json=CLOSE).status_code == 409
    assert venue.count(EXIT) == 0


def test_exit_only_mode_still_allows_full_close_even_if_new_entries_are_disallowed(
    venue, client_for
):
    client = client_for()
    client.post("/v1/orders", json=OPEN).raise_for_status()
    venue.portfolio["positions"].append(position(9001, 10))
    venue.rules.update(allowOpenPosition=False, allowPartialClosePosition=False, leverageConfigs=[])
    venue.closed["positions"][0]["units"] = 10
    draining = client_for(entries_enabled=False)
    assert draining.post("/v1/orders", json={**OPEN, "command_id": "new"}).status_code == 403
    assert draining.post("/v1/orders", json=CLOSE).json()["status"] == "filled"
    assert venue.count(CREATE) == 1 and venue.count(EXIT) == 1


def test_missing_position_at_broker_is_not_closed_by_symbol(venue, client_for):
    client = client_for()
    client.post("/v1/orders", json=OPEN).raise_for_status()
    assert client.get("/v1/positions").json()["positions"] == []
    assert client.post("/v1/orders", json=CLOSE).status_code == 409
    assert venue.count(EXIT) == 0


def test_changed_instrument_id_is_a_conflict(venue, client_for):
    client = client_for()
    client.post("/v1/orders", json=OPEN).raise_for_status()
    venue.portfolio["positions"].append(position(9001, 10))
    venue.rules["instrumentId"] = 102
    assert client.post("/v1/orders", json=CLOSE).status_code == 409
    assert venue.count(EXIT) == 0


@pytest.mark.parametrize("data", [[], {"clientPortfolio": {}}, "not JSON", None])
def test_malformed_demo_portfolio_is_not_an_empty_account(data, venue, client_for):
    venue.overrides[PORTFOLIO] = lambda _: httpx.Response(200, json=data)
    assert client_for("read_only").get("/ready").status_code == 503


def test_ambiguous_or_incomplete_eligibility_is_refused(venue, client_for):
    client = client_for()
    for rows in ([venue.rules, venue.rules], [], [None], [{}]):
        venue.overrides[RULES] = lambda req: httpx.Response(200, json={"eligibilities": rows})
        assert client.post("/v1/orders", json=OPEN).status_code in {422, 503}
    assert not venue.count(CREATE)


def test_rate_limited_poll_returns_delay_without_forgetting_execution(venue, client_for):
    client = client_for()
    venue.overrides[LOOKUP] = lambda _: httpx.Response(429, headers={"Retry-After": "9"})
    assert client.post("/v1/orders", json=OPEN).status_code == 202
    response = client.get("/v1/orders/entry-01")
    assert response.headers["retry-after"] == "9"
    assert response.json()["status"] == "pending" and response.json()["order_id"] == 501
    assert venue.count(CREATE) == 1


def test_db_startup_failure_with_unrelated_database(monkeypatch, tmp_path):
    with sqlite3.connect(tmp_path / "hypertrade_etoro_paper.db") as db:
        db.execute("CREATE TABLE unrelated (id INTEGER PRIMARY KEY)")
    monkeypatch.setenv("HYPERTRADE_ETORO_TOKENS", json.dumps({"alpha": ALPHA}))
    with pytest.raises(SystemExit, match="DB_PATH"):
        main()


def test_chunked_request_cannot_bypass_size_limit(client_for, venue):
    client = client_for()
    response = client.post(
        "/v1/orders",
        content=iter([json.dumps(OPEN).encode()]),
        headers={"Content-Type": "application/json"},
    )
    assert response.status_code == 411 and not venue.calls


def test_closed_position_cannot_be_claimed_when_venue_sends_ambiguous_pending_id(client_for, venue):
    client = client_for()
    client.post("/v1/orders", json=OPEN).raise_for_status()
    venue.portfolio["positions"].append(position(9001, 10))
    venue.portfolio["ordersForClose"].append({"positionID": "9001"})
    assert client.post("/v1/orders", json=REDUCE).status_code == 409
    assert venue.count(EXIT) == 0


@pytest.mark.parametrize("quantity", [True, "3", None, [], -1])
def test_bad_broker_quantities_do_not_authorize_an_exit(client_for, venue, quantity):
    client = client_for()
    client.post("/v1/orders", json=OPEN).raise_for_status()
    venue.portfolio["positions"].append(position(9001, quantity))
    assert client.post("/v1/orders", json=CLOSE).status_code == 503
    assert not venue.count(EXIT)


def test_paper_keeps_first_command_after_more_than_200_subsequent_orders(client_for):
    from hypertrade.etoro.models import Open

    client = client_for("paper")
    entry = client.post("/v1/orders", json=OPEN).json()
    executor = client.app.state.executor
    for i in range(205):
        executor.submit(Open(**{**OPEN, "command_id": f"extra-{i}"}))
    restarted = client_for("paper")
    assert restarted.post("/v1/orders", json=OPEN).json() == entry
    assert len(restarted.get("/v1/positions").json()["positions"]) == 206


@pytest.mark.parametrize(
    "value", ["123456789012345", "123456.78", "12345.1234567891", "0.0000000001"]
)
def test_decimal_limits_are_independent_and_exact(value, client_for):
    client = client_for("paper")
    result = client.post("/v1/orders", json={**OPEN, "units": value})
    assert result.status_code == 200 and result.json()["filled_units"] == value
    assert client.get("/v1/positions").json()["positions"][0]["units"] == value
