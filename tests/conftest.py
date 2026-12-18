"""Keep every test away from the operator's .env, environment and live databases."""

import os

import pytest


@pytest.fixture(autouse=True)
def isolated_hypertrade_environment(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    for name in tuple(os.environ):
        if name.upper().startswith("HYPERTRADE_"):
            monkeypatch.delenv(name)
