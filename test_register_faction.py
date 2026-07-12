"""st_register honors the CONFIGURED faction (issue #57).

The live 2026-07-12 wipe failure: `st_register` hardcoded `faction="COSMIC"`, so when the
agent auto-re-registered after the reset (the 4113 prompt says "re-register", no faction
passed) it minted a COSMIC agent — clobbering the `_recover` path's configured-DOMINION
registration (which correctly uses `faction()`). The token saved last won, and the faction
was doomed either way. Fix: st_register defaults to the configured faction, so EVERY register
path honors the operator's choice and the race is harmless.
"""

from __future__ import annotations

import asyncio
import importlib
import sys
from pathlib import Path

import pytest

testkit = pytest.importorskip("graph.plugins.testkit")
ROOT = Path(__file__).resolve().parent


@pytest.fixture(scope="module")
def pkgmods():
    import graph
    host_root = str(Path(graph.__file__).resolve().parents[1])
    saved = sys.modules.pop("events", None)
    sys.path.insert(0, host_root)
    try:
        pkg = testkit.load_plugin(ROOT, "spacetraders")
        tools = importlib.import_module(f"{pkg.__name__}.tools")
        client = importlib.import_module(f"{pkg.__name__}.client")
    finally:
        sys.path.remove(host_root)
        sys.modules.pop("events", None)
        if saved is not None:
            sys.modules["events"] = saved
    return tools, client


@pytest.fixture(autouse=True)
def _reset_cfg(pkgmods, monkeypatch):
    # set_config_token only *updates* fields it's given, so reset the globals directly to
    # keep tests independent, and drop any env faction override.
    _, client = pkgmods
    monkeypatch.delenv("SPACETRADERS_FACTION", raising=False)
    for attr in ("_CONFIG_TOKEN", "_CONFIG_ACCOUNT_TOKEN", "_CONFIG_CALL_SIGN", "_CONFIG_FACTION"):
        setattr(client, attr, None)
    yield


def _capture_register(client, monkeypatch):
    used = {}

    async def fake_register(symbol, faction_, acct):
        used.update(symbol=symbol, faction=faction_, acct=acct)
        return {"agent": {"symbol": symbol, "credits": 175_000, "headquarters": "X1-BB67-A1"},
                "ships": []}

    monkeypatch.setattr(client, "register_agent", fake_register)
    return used


def test_defaults_to_configured_faction_not_cosmic(pkgmods, monkeypatch):
    tools, client = pkgmods
    client.set_config_token(None, "acct-tok", call_sign="PROTOTRADER", faction="DOMINION")
    used = _capture_register(client, monkeypatch)
    out = asyncio.run(tools.st_register.ainvoke({"symbol": "PROTOTRADER"}))   # NO faction passed
    assert used["faction"] == "DOMINION"        # honored config, NOT the old hardcoded COSMIC
    assert "DOMINION" in out


def test_explicit_faction_overrides_config(pkgmods, monkeypatch):
    tools, client = pkgmods
    client.set_config_token(None, "acct-tok", call_sign="PROTOTRADER", faction="DOMINION")
    used = _capture_register(client, monkeypatch)
    asyncio.run(tools.st_register.ainvoke({"symbol": "PROTO", "faction": "ASTRO"}))
    assert used["faction"] == "ASTRO"           # an explicit arg still wins


def test_falls_back_to_cosmic_when_unconfigured(pkgmods, monkeypatch):
    tools, client = pkgmods
    client.set_config_token(None, "acct-tok", call_sign="PROTO")   # no faction configured
    used = _capture_register(client, monkeypatch)
    asyncio.run(tools.st_register.ainvoke({"symbol": "PROTO"}))
    assert used["faction"] == "COSMIC"          # ultimate default preserved for new users
