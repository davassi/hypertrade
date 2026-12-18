"""Safeguards at the command, account, environment and dependency boundaries."""

import json
import os
import sqlite3
import subprocess
import sys
from pathlib import Path

import httpx
import pytest
from pydantic import ValidationError

from hypertrade.etoro.config import Settings

from .conftest import (
    ALPHA,
    CLOSE,
    CREATE,
    EXIT,
    ME,
    OPEN,
    PORTFOLIO,
    REDUCE,
    RULES,
)


@pytest.mark.parametrize(
    "changes",
    [
        {"mode": "real"},
        {"mode": "prod"},
        {"mode": "demo"},
        {"mode": "read_only"},
        {"tokens": {}},
        {"tokens": {"alpha": "too-short"}},
        {"tokens": {"alpha": ALPHA, "beta": ALPHA}},
        {"tokens": {"alpha": ALPHA + " "}},
        {"tokens": {"": ALPHA}},
        {"api_key": ALPHA},
        {"db_path": ":memory:"},
        {"user_key": "  "},
        {"user_key": "same", "api_key": "same"},
        {"port": 0},
        {"port": 65536},
    ],
)
def test_config_rejects_bad_credentials_and_real_modes(changes, tmp_path):
    kwargs = {"tokens": {"alpha": ALPHA}, "db_path": tmp_path / "test.db"}
    with pytest.raises(ValidationError) as err:
        Settings(**{**kwargs, **changes})
    assert ALPHA not in str(err.value)


def test_paper_client_is_offline_and_persistent(client_for, venue, tmp_path):
    client = client_for("paper")
    assert client.get("/health").json()["status"] == "alive"
    assert client.get("/ready").json() == {
        "status": "ready",
        "mode": "paper",
        "entries_enabled": True,
    }
    response = client.post("/v1/orders", json=OPEN).json()
    assert response["mode"] == "paper"
    assert response["terminal"] and response["filled_units"] == "10"
    assert response["avg_price"] is None and response["order_id"] is None
    assert client.post("/v1/orders", json={**OPEN, "units": "10.0000"}).json() == response
    assert client.post("/v1/orders", json={**OPEN, "symbol": "MSFT"}).status_code == 409
    pid = response["position_ids"][0]
    client = client_for("paper", entries_enabled=False)
    assert not client.get("/ready").json()["entries_enabled"]
    assert client.post("/v1/orders", json={**OPEN, "command_id": "different"}).status_code == 403
    assert (
        client.post("/v1/orders", json={**REDUCE, "position_id": pid}).json()["filled_units"] == "3"
    )
    assert client.get("/v1/positions").json()["positions"][0]["units"] == "7"
    assert (
        client.post("/v1/orders", json={**CLOSE, "position_id": pid}).json()["filled_units"] == "7"
    )
    assert client.get("/v1/positions").json()["positions"] == []
    assert client.get("/v1/orders").json() == []
    assert client.get("/v1/instruments?symbol=AAPL").status_code == 409
    assert not venue.calls
    assert (tmp_path / "ledger.db").stat().st_mode & 0o777 == 0o600
    assert client_for("demo").get("/ready").status_code == 503


def test_read_only_permits_account_and_instrument_checks_only(client_for, venue):
    client = client_for("read_only")
    venue.portfolio["orders"] = [{"orderID": 3}]
    venue.portfolio["ordersForOpen"] = [{"orderID": 4}]
    venue.portfolio["ordersForClose"] = [{"orderID": 7}]
    assert client.get("/v1/account").json() == {
        "mode": "read_only",
        "entries_enabled": False,
        "position_count": 1,
        "pending_open_count": 2,
        "pending_close_count": 1,
    }
    assert client.get("/v1/instruments?symbol=AAPL").json()["long_1x_products"] == ["real"]
    for cmd in (OPEN, REDUCE, CLOSE):
        assert client.post("/v1/orders", json=cmd).status_code == 403
    assert {r.url.path for r in venue.calls} == {ME, PORTFOLIO, RULES}


def test_new_keys_for_different_demo_account_cannot_use_ledger(client_for, venue):
    client = client_for()
    client.post("/v1/orders", json=OPEN).raise_for_status()
    venue.account_id = 43
    venue.user_key = "another-account"
    other = client_for(user_key="another-account")
    assert other.get("/ready").status_code == 503
    assert other.get("/v1/orders/entry-01").status_code == 503
    assert other.post("/v1/orders", json=CLOSE).status_code == 503
    assert venue.count(EXIT) == 0
    venue.account_id = 42
    venue.user_key = "rotated"
    assert client_for("read_only", user_key="rotated").get("/v1/orders/entry-01").status_code == 200


def test_never_initializes_ledger_in_legacy_database(tmp_path, client_for):
    db = tmp_path / "legacy.db"
    with sqlite3.connect(db) as conn:
        conn.execute("CREATE TABLE orders (id INTEGER)")
    original = db.read_bytes()
    with pytest.raises(ValueError, match="dedicated"):
        client_for(db_path=db)
    assert db.read_bytes() == original


@pytest.mark.parametrize(
    "method, url",
    [
        ("GET", "/v1/positions"),
        ("GET", "/v1/orders"),
        ("GET", "/v1/orders/entry-01"),
        ("GET", "/v1/account"),
        ("GET", "/v1/instruments?symbol=AAPL"),
        ("GET", "/ready"),
        ("POST", "/v1/orders"),
        ("POST", "/v1/orders/trim-01/verify-close"),
    ],
)
def test_private_endpoints_require_bearer_and_never_auth_via_webhook(
    method, url, client_for, venue
):
    client = client_for()
    client.headers.pop("authorization")
    for headers in ({}, {"Authorization": "Bearer not-the-token"}):
        response = client.request(
            method, url, headers=headers, json=OPEN if method == "POST" else None
        )
        assert response.status_code == 401
        assert response.headers["WWW-Authenticate"] == "Bearer"
    assert not venue.calls


def test_no_tradingview_hyperliquid_or_public_docs(client_for, venue):
    client = client_for()
    for path in ("/webhook", "/history/orders", "/v1/btc/order", "/docs", "/openapi.json"):
        assert client.post(path, json=OPEN).status_code == 404
        assert client.get(path).status_code == 404
    assert client.get("/health", headers={"Host": "example.org"}).status_code == 400
    assert client.post("/v1/orders", content="bad").status_code == 415
    assert client.post("/v1/orders", json={"data": "a" * 8300}).status_code == 413
    assert not venue.calls


@pytest.mark.parametrize(
    "change",
    [
        {"units": 0},
        {"units": -1},
        {"units": True},
        {"units": "NaN"},
        {"units": "Infinity"},
        {"units": "0.00000000001"},
        {"units": "1234567890123456"},
        {"action": "reverse"},
        {"leverage": 2},
        {"leverage": True},
        {"side": "short"},
        {"product": "marginTrade"},
        {"command_id": ""},
        {"symbol": " "},
        {"strategy_id": "desk/euro"},
        {"mode": "real"},
        {"broker": "hyperliquid"},
        {"amount": 1000},
        {"position_id": 9002},
    ],
)
def test_unsupported_or_malformed_commands_never_trade(change, client_for, venue):
    client = client_for()
    response = client.post("/v1/orders", json={**OPEN, **change})
    assert response.status_code == 422, response.text
    assert venue.count(CREATE) == 0 and venue.count(EXIT) == 0


@pytest.mark.parametrize(
    "cmd",
    [
        {**CLOSE, "units": 1},
        {**CLOSE, "position_id": True},
        {**REDUCE, "units": 0},
        {**REDUCE, "position_id": "9001"},
        {**CLOSE, "symbol": "AAPL"},
    ],
)
def test_exits_do_not_allow_implicit_sizing_or_wrong_target(cmd, client_for, venue):
    assert client_for().post("/v1/orders", json=cmd).status_code == 422
    assert not venue.count(EXIT)


def test_errors_mask_credentials_and_do_not_follow_redirects(client_for, venue, caplog):
    client = client_for()
    response = client.post("/v1/orders", json={**OPEN, "secret": ALPHA})
    assert response.status_code == 422 and ALPHA not in response.text
    venue.overrides[ME] = lambda _: httpx.Response(302, headers={"Location": "https://example.org"})
    # Switch to a fresh client so the identity check is not cached.
    assert client_for().get("/ready").status_code == 503
    venue.overrides[ME] = lambda _: httpx.Response(401, json={"detail": "user-fixture"})
    error = client_for().get("/ready")
    assert error.status_code == 503
    for secret in ("user-fixture", "application-fixture", ALPHA):
        assert secret not in caplog.text + error.text


def test_paper_import_without_hyperliquid_or_dotenv(tmp_path):
    (tmp_path / ".env").write_text("HYPERTRADE_ENVIRONMENT=broken\nHYPERTRADE_ETORO_MODE=real\n")
    root = Path(__file__).resolve().parents[2]
    script = """
import sys
from hypertrade.etoro.api import create_app
app = create_app()
assert app.state.executor.client is None
assert not {'hyperliquid','hypertrade.config','hypertrade.daemon','hypertrade.routes.webhooks'} & sys.modules.keys()
"""
    env = {
        "HOME": os.environ["HOME"],
        "PYTHONPATH": str(root),
        "HYPERTRADE_ETORO_TOKENS": json.dumps({"alpha": ALPHA}),
    }
    subprocess.run(
        [sys.executable, "-B", "-c", script], cwd=tmp_path, env=env, check=True, timeout=15
    )
