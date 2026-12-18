"""Exercise the documented entry point, HTTP server and persistent paper ledger."""

import json
import os
import secrets
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from pathlib import Path

import httpx

from .conftest import CLOSE, OPEN, REDUCE


@contextmanager
def paper_server(directory, port):
    token = secrets.token_hex(32)
    env = {
        "HOME": os.environ["HOME"],
        "PYTHONPATH": str(Path(__file__).resolve().parents[2]),
        "HYPERTRADE_ETORO_PORT": str(port),
        "HYPERTRADE_ETORO_MODE": "paper",
        "HYPERTRADE_ETORO_TOKENS": json.dumps({"alpha": token}),
    }
    process = subprocess.Popen(
        [sys.executable, "-B", "-m", "hypertrade.etoro"],
        env=env,
        cwd=directory,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
    )
    try:
        with httpx.Client(base_url=f"http://127.0.0.1:{port}", trust_env=False) as http:
            deadline = time.monotonic() + 15
            while process.poll() is None and time.monotonic() < deadline:
                try:
                    if http.get("/health").json() == {"status": "alive"}:
                        break
                except httpx.TransportError:
                    time.sleep(0.05)
            else:
                raise AssertionError("The paper service failed to start")
            assert http.get("/ready").status_code == 401
            http.headers["Authorization"] = f"Bearer {token}"
            assert http.get("/ready").json()["mode"] == "paper"
            yield http
    finally:
        process.terminate()
        try:
            output, _ = process.communicate(timeout=10)
        except subprocess.TimeoutExpired:
            process.kill()
            process.communicate()
            raise
        assert token.encode() not in output


def test_paper_duplicate_over_http_and_restart(tmp_path, unused_tcp_port_factory):
    with paper_server(tmp_path, unused_tcp_port_factory()) as http:
        entry = http.post("/v1/orders", json=OPEN).raise_for_status().json()
        pid = entry["position_ids"][0]
        reduction = {**REDUCE, "position_id": pid}

        def send(_):
            return http.post("/v1/orders", json=reduction).raise_for_status().json()

        with ThreadPoolExecutor(max_workers=8) as pool:
            replies = list(pool.map(send, range(16)))
        assert all(reply == replies[0] for reply in replies)
        assert replies[0]["filled_units"] == "3"
        assert http.get("/v1/positions").json()["positions"][0]["units"] == "7"

    # A new process and token must be able to recover the same strategy's ledger.
    with paper_server(tmp_path, unused_tcp_port_factory()) as http:
        assert http.post("/v1/orders", json=reduction).json() == replies[0]
        assert http.get("/v1/positions").json()["positions"][0]["units"] == "7"
        exit_order = http.post("/v1/orders", json={**CLOSE, "position_id": pid})
        assert exit_order.json()["filled_units"] == "7"
        assert http.get("/v1/positions").json()["positions"] == []
