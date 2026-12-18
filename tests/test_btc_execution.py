"""BTC execution contract. All venue traffic is replaced by local doubles."""

import fcntl
import time
from unittest.mock import Mock

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient
from hyperliquid.utils.signing import order_request_to_order_wire
from pydantic import ValidationError

from hypertrade import idempotency
from hypertrade.config import Settings, get_settings
from hypertrade.routes import btc_execution as btc

TOKEN = "only-for-local-testing-" * 2
AUTH = {"Authorization": f"Bearer {TOKEN}"}


def config(**kwargs):
    base = dict(
        environment="test",
        master_addr="0x" + "1" * 40,
        subaccount_addr="0x" + "2" * 40,
        api_wallet_priv="invalid",
        webhook_secret="other",
        btc_execution="test",
        btc_token=TOKEN,
        btc_max_notional_usd="500",
        ip_whitelist_enabled=False,
        dry_run=False,
        idempotency_enabled=True,
        db_enabled=True,
    )
    return Settings(_env_file=None, **{**base, **kwargs})


def envelope(settings, **kwargs):
    now = int(time.time())
    value = dict(
        mode=settings.btc_execution,
        account=btc.scope(settings),
        issued=now,
        trade=now // 3600 * 3600,
        action="enter",
        side="long",
        quantity="0.002",
        expected="0",
        price="50000",
        leverage=3,
    )
    return {**value, **kwargs}


def snapshot(**kwargs):
    result = dict(
        size="0",
        stop=None,
        entry_status=None,
        bid="49999",
        ask="50000",
        mark="50000",
        available="1000",
        equity="1000",
        venue_max=40,
        leverage=3,
        cross=True,
    )
    return {**result, **kwargs}


def response(*statuses):
    return {"status": "ok", "response": {"data": {"statuses": list(statuses)}}}


def filled(qty="0.002"):
    return {"filled": {"totalSz": qty, "oid": 12, "avgPx": "50000"}}


def app_for(settings, monkeypatch):
    app = FastAPI()
    app.include_router(btc.router)
    app.state.settings = settings
    app.dependency_overrides[get_settings] = lambda: settings
    monkeypatch.setattr(idempotency, "get_settings", lambda: settings)
    if not settings.dry_run:
        app.state.idempotency = idempotency.IdempotencyStore(settings.db_path)

    @app.middleware("http")
    async def identify(request, call_next):
        request.state.request_id = "fixture"
        return await call_next(request)

    return TestClient(app, raise_server_exceptions=False)


@pytest.mark.parametrize(
    "change",
    [
        {"dry_run": True},
        {"btc_execution": "preview"},
        {"btc_execution": "prod"},
        {"btc_token": "short"},
        {"btc_token": None},
        {"webhook_secret": TOKEN},
        {"btc_max_leverage": 11},
        {"btc_max_leverage": 15},
        {"btc_max_risk_pct": "0"},
        {"subaccount_addr": None},
        {"subaccount_addr": "0x" + "1" * 40},
        {"btc_max_notional_usd": "0"},
        {"idempotency_enabled": False},
        {"db_path": ":memory:"},
    ],
)
def test_gates(change):
    with pytest.raises(ValidationError):
        config(**change)


@pytest.mark.parametrize("mode", ["preview", "test", "prod"])
def test_ten_is_the_absolute_ceiling_before_any_venue_access(mode, monkeypatch, tmp_path):
    cfg = config(
        btc_execution=mode,
        environment="prod" if mode == "prod" else "test",
        dry_run=mode == "preview",
        btc_max_leverage=10,
        db_path=str(tmp_path / "ht.db"),
    )
    http = app_for(cfg, monkeypatch)
    forbidden = Mock(side_effect=AssertionError("Must not contact exchange"))
    monkeypatch.setattr(btc, "venue_state", forbidden)
    monkeypatch.setattr(btc, "execution_client", forbidden)
    assert btc.Command(**envelope(cfg, leverage=10)).leverage == 10
    for level in (11, 15, 40):
        answer = http.post("/v1/btc/order", json=envelope(cfg, leverage=level), headers=AUTH)
        assert answer.status_code == 422
    forbidden.assert_not_called()


def test_preview_is_inert_and_strict(monkeypatch):
    cfg = config(btc_execution="preview", dry_run=True)
    http = app_for(cfg, monkeypatch)
    forbidden = Mock(side_effect=AssertionError("Must not contact exchange"))
    monkeypatch.setattr(btc, "execution_client", forbidden)
    monkeypatch.setattr(btc, "venue_state", forbidden)
    body = envelope(cfg)
    assert http.post("/v1/btc/order", json=body).status_code == 401
    assert (
        http.post("/v1/btc/order", json=body, headers={"Authorization": "Bearer other"}).status_code
        == 401
    )
    for extra in [dict(mode="test"), dict(issued=1), dict(account="f" * 24), dict(leverage=4)]:
        assert http.post("/v1/btc/order", json={**body, **extra}, headers=AUTH).status_code == 409
    for extra in [
        dict(coin="ETH"),
        dict(price="51234.2"),
        dict(quantity="0.000001"),
        dict(expected=1),
        dict(quantity="NaN"),
        dict(quantity="-1"),
        dict(leverage=16),
        dict(action="cancelAll"),
    ]:
        result = http.post("/v1/btc/order", json={**body, **extra}, headers=AUTH)
        assert result.status_code == 422, (extra, result.text)
    result = http.post("/v1/btc/order", json=body, headers=AUTH).json()
    assert result["status"] == "dry_run"
    assert result["orders"][0]["order_type"] == {"limit": {"tif": "Ioc"}}
    assert result["orders"][1]["order_type"]["trigger"]["triggerPx"] == 47500
    assert (
        http.post(
            "/v1/btc/state",
            json=dict(mode="preview", trade=0, issued=int(time.time())),
            headers=AUTH,
        ).json()["account"]
        == "preview"
    )
    forbidden.assert_not_called()


@pytest.mark.parametrize("side,px", [("long", "47500"), ("short", "52500")])
def test_sdk_wire_for_entry_and_protection(side, px):
    cmd = btc.Command(**envelope(config(), side=side))
    entry, stop = [order_request_to_order_wire(o, 0) for o in btc.signed_specs(cmd)]
    assert entry["t"] == {"limit": {"tif": "Ioc"}}
    assert entry["b"] == (side == "long") and not entry["r"]
    assert entry["c"] == btc.order_id(cmd)
    assert stop["r"] and stop["b"] != entry["b"] and stop["s"] == entry["s"]
    assert stop["t"]["trigger"] == {"isMarket": True, "triggerPx": px, "tpsl": "sl"}
    assert stop["c"] != entry["c"]


@pytest.mark.parametrize(
    "state,command",
    [
        ({"size": "0.001"}, {}),
        ({"available": "1"}, {}),
        ({"equity": "100"}, {}),
        ({"mark": "49000"}, {}),
        ({"ask": "50001"}, {}),
        ({"venue_max": 2}, {}),
        ({"entry_status": "canceled"}, {}),
        ({"stop": {"oid": 1}}, {}),
        ({}, {"leverage": 4}),
        ({}, {"quantity": "0.0101"}),
        ({}, {"trade": 3600}),
        ({"size": "-0.002"}, {"action": "close", "expected": "0.002"}),
        ({"size": "0.002"}, {"action": "stop", "expected": "0.002"}),
        (
            {"size": "0.002", "stop": {"price": "48000", "quantity": "0.002"}},
            {"action": "stop", "expected": "0.002", "price": "47000"},
        ),
    ],
)
def test_limits(state, command):
    settings = config()
    with pytest.raises(HTTPException):
        btc.limits(settings, btc.Command(**envelope(settings, **command)), snapshot(**state))


@pytest.fixture
def venue(monkeypatch, tmp_path):
    cfg = config(db_path=str(tmp_path / "ht.db"))
    client = Mock()
    client.update_leverage.return_value = {"status": "ok"}
    client.exchange.bulk_orders.return_value = response(filled(), {"resting": {"oid": 22}})
    monkeypatch.setattr(btc, "execution_client", lambda _: client)
    read = Mock()
    monkeypatch.setattr(btc, "venue_state", read)
    return app_for(cfg, monkeypatch), cfg, client, read


def test_open_and_duplicate(venue):
    http, cfg, client, read = venue
    read.side_effect = [
        snapshot(),
        snapshot(size="0.002", stop=dict(quantity="0.002", price="47500")),
    ]
    body = envelope(cfg)
    result = http.post("/v1/btc/order", json=body, headers=AUTH)
    assert result.status_code == 200, result.text
    assert result.json()["status"] == "protected"
    client.update_leverage.assert_called_once_with(3, "BTC", is_cross=True)
    assert client.exchange.bulk_orders.call_args.kwargs["grouping"] == "normalTpsl"
    assert http.post("/v1/btc/order", json=body, headers=AUTH).json()["duplicate"] is True
    conflict = http.post("/v1/btc/order", json=dict(body, side="short"), headers=AUTH)
    assert conflict.status_code == 409
    client.exchange.bulk_orders.assert_called_once()
    client.close_position.assert_not_called()


def test_rejected_leverage_never_opens(venue):
    http, cfg, client, read = venue
    read.return_value = snapshot()
    client.update_leverage.return_value = {"status": "err"}
    for _ in range(2):
        assert http.post("/v1/btc/order", json=envelope(cfg), headers=AUTH).status_code == 409
    client.update_leverage.assert_called_once()
    client.exchange.bulk_orders.assert_not_called()


def test_subaccount_lock(venue):
    http, cfg, client, read = venue
    with open(cfg.db_path + ".btc.lock", "a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        assert http.post("/v1/btc/order", json=envelope(cfg), headers=AUTH).status_code == 409
    read.assert_not_called()
    client.exchange.bulk_orders.assert_not_called()


def test_partial_entry_without_stop_attempts_only_a_reduce(venue):
    http, cfg, client, read = venue
    client.exchange.bulk_orders.return_value = response(filled("0.001"), {"error": "no child"})
    read.side_effect = [snapshot(), snapshot(size="0.001"), snapshot()]
    result = http.post("/v1/btc/order", json=envelope(cfg), headers=AUTH)
    assert result.json()["status"] == "emergency_flat"
    assert client.close_position.call_args.args[2] == 0.001
    assert client.close_position.call_args.kwargs["premium_bps"] == 50


def test_lost_ack_does_not_repeat_entry(venue):
    http, cfg, client, read = venue
    client.exchange.bulk_orders.side_effect = TimeoutError()
    read.return_value = snapshot()
    assert http.post("/v1/btc/order", json=envelope(cfg), headers=AUTH).status_code == 502
    assert http.post("/v1/btc/order", json=envelope(cfg), headers=AUTH).status_code == 409
    client.exchange.bulk_orders.assert_called_once()


@pytest.mark.parametrize("action", ["partial", "stop", "close", "emergency"])
def test_exit_is_reduce_only_and_does_not_change_margin(venue, action):
    http, cfg, client, read = venue
    before = snapshot(size="0.002", stop=dict(quantity="0.002", price="47500", oid=23))
    after = snapshot()
    if action == "stop":
        after = snapshot(size="0.002", stop=dict(quantity="0.002", price="48000", oid=24))
    if action == "partial":
        after = snapshot(size="0.001", stop=before["stop"])
    read.side_effect = [before, after]
    body = envelope(
        cfg,
        action=action,
        quantity="0.001" if action == "partial" else "0.002",
        expected="0.002",
        price="48000" if action == "stop" else "49950",
    )
    client.exchange.modify_order.return_value = response({"resting": {"oid": 24}})
    result = http.post("/v1/btc/order", json=body, headers=AUTH)
    assert result.status_code == 200, result.text
    client.update_leverage.assert_not_called()
    if action == "stop":
        args = client.exchange.modify_order.call_args.args
        assert args[0] == 23 and args[6] and not args[2]
        client.exchange.bulk_orders.assert_not_called()
    else:
        order = client.exchange.bulk_orders.call_args.args[0][0]
        assert order["reduce_only"] and not order["is_buy"]


def test_moved_quote_releases_only_before_submission(venue):
    http, cfg, client, read = venue
    read.side_effect = [
        snapshot(ask="50001"),
        snapshot(),
        snapshot(size="0.002", stop=dict(quantity="0.002", price="47500")),
    ]
    body = envelope(cfg)
    assert http.post("/v1/btc/order", json=body, headers=AUTH).json()["status"] == "missed"
    client.update_leverage.assert_not_called()
    client.exchange.bulk_orders.assert_not_called()
    assert http.post("/v1/btc/order", json=body, headers=AUTH).json()["status"] == "protected"
    client.exchange.bulk_orders.assert_called_once()


def test_rejected_stop_does_not_remove_existing_stop(venue):
    http, cfg, client, read = venue
    read.return_value = snapshot(size="0.002", stop=dict(quantity="0.002", price="47500", oid=23))
    body = envelope(cfg, action="stop", expected="0.002", price="48000")
    client.exchange.modify_order.return_value = response({"error": "rejected"})
    assert http.post("/v1/btc/order", json=body, headers=AUTH).status_code == 409
    client.exchange.cancel.assert_not_called()
    client.close_position.assert_not_called()


def test_reduction_losing_protection_triggers_safety_exit(venue):
    http, cfg, client, read = venue
    before = snapshot(size="0.002", stop=dict(quantity="0.002", price="47500", oid=23))
    read.side_effect = [before, snapshot(size="0.001"), snapshot()]
    body = envelope(cfg, action="partial", expected="0.002", quantity="0.001", price="49950")
    assert http.post("/v1/btc/order", json=body, headers=AUTH).json()["status"] == "emergency_flat"
    assert client.close_position.call_args.args[2] == 0.001


def test_wrong_position_or_foreign_order_blocks_submission(monkeypatch):
    cfg = config()
    data = Mock()
    monkeypatch.setattr(btc, "HyperliquidDataClient", lambda **kwargs: data)
    data.get_meta.return_value = dict(szDecimals=5, maxLeverage=40)
    for symbol in ("BTC", "ETH"):
        data._post.side_effect = [
            dict(assetPositions=[dict(position=dict(szi="0.01", coin=symbol))]),
            [],
        ]
        with pytest.raises(HTTPException):
            btc.venue_state(cfg, 0)
    data._post.side_effect = [dict(assetPositions=[]), [dict(coin="BTC", reduceOnly=False)]]
    with pytest.raises(HTTPException):
        btc.venue_state(cfg, 0)


def test_different_api_wallet_and_subaccount_needed():
    with pytest.raises(ValidationError):
        config(subaccount_addr="not-an-address")
