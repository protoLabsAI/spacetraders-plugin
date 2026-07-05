"""fleet._recover rides out a universe wipe (v2.9.2).

SpaceTraders 503s on /register for the first minutes after a reset while it rebuilds the
universe. The supervisor gives on_crash exactly one shot per crash (its `recovered` latch),
and the runner can't run without a fresh token — so a single failed re-register strands the
engine on a dead token. _recover must therefore RETRY the re-register in place across the
rebuild window, giving up only on a terminal failure (call sign claimed / unconfigured) or
after the retry budget. Live 2026-07-05: the engine stopped at the wipe and did not restart
until a manual start — the gap this closes.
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
def fleet():
    """Import fleet through testkit with the host root promoted so graph.sdk's bare
    `from events import …` binds the HOST events, not this repo's shadowing events.py
    (same shim as test_contract_fallback)."""
    import graph
    host_root = str(Path(graph.__file__).resolve().parents[1])
    saved = sys.modules.pop("events", None)
    sys.path.insert(0, host_root)
    try:
        pkg = testkit.load_plugin(ROOT, "spacetraders")
        mod = importlib.import_module(f"{pkg.__name__}.fleet")
    finally:
        sys.path.remove(host_root)
        sys.modules.pop("events", None)
        if saved is not None:
            sys.modules["events"] = saved
    return mod


@pytest.fixture
def wired(fleet, monkeypatch):
    """No real sleeps, a short backoff, a clear plan, and a captured event bus."""
    async def _no_sleep(_seconds):
        return None

    emitted: list[tuple[str, dict]] = []
    monkeypatch.setattr(fleet.asyncio, "sleep", _no_sleep)
    monkeypatch.setattr(fleet, "_RESET_REREGISTER_BACKOFF", (0.0, 0.0, 0.0, 0.0))
    monkeypatch.setattr(fleet.E, "emit", lambda name, payload=None: emitted.append((name, payload)))
    plan_mod = importlib.import_module(f"{fleet.__package__}.plan")  # patch clear on the real module
    monkeypatch.setattr(plan_mod, "clear", lambda: None)
    return emitted


def _recover(fleet, err):
    return asyncio.run(fleet._recover({"error": err}))


def test_transient_503_retries_then_recovers(fleet, wired, monkeypatch):
    # Server rebuilding: two 503s, then it comes back. _recover must ride it out.
    calls = {"n": 0}

    async def recover():
        calls["n"] += 1
        if calls["n"] < 3:
            return "re-register failed: HTTP 503: Service Unavailable (universe rebuilding)"
        return "re-registered PROTOTRADER after the reset — fresh token saved (credits 175000)."

    monkeypatch.setattr(fleet.C, "recover_from_reset", recover)
    assert _recover(fleet, "[4113] token reset_date does not match") is True
    assert calls["n"] == 3                                   # retried past the two 503s
    assert wired and wired[-1][0] == "reset_recovered"       # signalled the epoch clear


def test_claimed_call_sign_is_terminal_no_retry(fleet, wired, monkeypatch):
    # A claimed call sign can't be fixed by retrying — stop after ONE try so a human picks a
    # new one, rather than hammering a wall for the whole backoff budget.
    calls = {"n": 0}

    async def recover():
        calls["n"] += 1
        return "call sign PROTOTRADER is already claimed this cycle — re-register with a new call sign (st_register)."

    monkeypatch.setattr(fleet.C, "recover_from_reset", recover)
    assert _recover(fleet, "reset_date mismatch") is False
    assert calls["n"] == 1                                   # no retry on a terminal failure
    assert not any(n == "reset_recovered" for n, _ in wired)


def test_persistent_503_gives_up_after_budget(fleet, wired, monkeypatch):
    # Universe never comes back within the window → stop cleanly (return False) after the
    # whole budget, so the supervisor doesn't spin forever on a dead token.
    calls = {"n": 0}

    async def recover():
        calls["n"] += 1
        return "re-register failed: HTTP 503"

    monkeypatch.setattr(fleet.C, "recover_from_reset", recover)
    assert _recover(fleet, "4113") is False
    assert calls["n"] == len(fleet._RESET_REREGISTER_BACKOFF)  # exhausted every attempt
    assert not any(n == "reset_recovered" for n, _ in wired)


def test_fast_path_recovers_first_try(fleet, wired, monkeypatch):
    calls = {"n": 0}

    async def recover():
        calls["n"] += 1
        return "re-registered PROTOTRADER after the reset — fresh token saved (credits 175000)."

    monkeypatch.setattr(fleet.C, "recover_from_reset", recover)
    assert _recover(fleet, "4113") is True
    assert calls["n"] == 1                                   # no needless retry when it's back


def test_non_reset_crash_rekicks_without_reregister(fleet, wired, monkeypatch):
    called = {"n": 0}

    async def recover():
        called["n"] += 1
        return "re-registered ..."

    monkeypatch.setattr(fleet.C, "recover_from_reset", recover)
    assert _recover(fleet, "some transient ops error, not a reset") is True  # re-kick
    assert called["n"] == 0                                  # never touched re-registration
