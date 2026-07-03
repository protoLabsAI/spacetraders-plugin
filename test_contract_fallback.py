"""The contract lead never idles a window (fleet._contract_then_trade): an unworkable
contract exit falls back to trading the remainder on the first UNCLAIMED rank, and the
window's outcome is reported into the plan state reconcile reads — observed live: an
83-min-DRIFT-only DRUGS contract left the only hauler pinned idle window after window
until a human unpinned it over A2A. Loops are mocked; no network, no plan file I/O."""

from __future__ import annotations

import asyncio
import importlib
import sys
from pathlib import Path

import pytest

testkit = pytest.importorskip("graph.plugins.testkit")
ROOT = Path(__file__).resolve().parent


@pytest.fixture(scope="module")
def mods():
    """Import fleet + plan through testkit. fleet → knobs → graph.sdk, and sdk does a bare
    ``from events import …`` (a HOST-root package) — under pytest the plugin's own events.py
    at sys.path[0] shadows it. Promote the host root and purge the shadow for the import,
    then restore both, so test_events.py (which needs the PLUGIN's events) is unaffected."""
    import graph
    host_root = str(Path(graph.__file__).resolve().parents[1])
    saved = sys.modules.pop("events", None)
    sys.path.insert(0, host_root)
    try:
        pkg = testkit.load_plugin(ROOT, "spacetraders")
        fleet = importlib.import_module(f"{pkg.__name__}.fleet")
        plan = importlib.import_module(f"{pkg.__name__}.plan")
    finally:
        sys.path.remove(host_root)
        sys.modules.pop("events", None)
        if saved is not None:
            sys.modules["events"] = saved
    return fleet, plan


def _run_lead(fleet, *, rank):
    async def go():
        return await fleet._contract_then_trade(
            "PT-1", fleet._now() + 300, set(), asyncio.Lock(), "X1-A", ["X1-A-1"], rank=rank)
    return asyncio.run(go())


def test_unworkable_exit_falls_back_to_trade_on_the_unclaimed_rank(mods, monkeypatch):
    fleet, plan = mods
    calls, reported = {}, {}

    async def contract_loop(sym, deadline, claimed, lock, *, log=None):
        return ("0 done; declined an un-sourceable DRUGS contract "
                "(no market sells it in-system) — parking, not hauling dead weight")

    async def trade_loop(sym, deadline, system, market_wps, *, rank=0, log=None):
        calls.update(sym=sym, rank=rank)
        return "completed 2 trade run(s)"

    monkeypatch.setattr(fleet, "_contract_loop", contract_loop)
    monkeypatch.setattr(fleet, "_trade_loop", trade_loop)
    monkeypatch.setattr(plan, "report_contract_window",
                        lambda struck: reported.update(struck=struck))
    out = _run_lead(fleet, rank=2)
    assert calls == {"sym": "PT-1", "rank": 2}     # traded the route the plan left unclaimed
    assert "fell back to trade" in out
    assert reported["struck"] is True              # zero fulfilled + unworkable exit = strikeout


def test_fulfilled_then_dry_window_trades_but_is_not_a_strikeout(mods, monkeypatch):
    fleet, plan = mods
    reported, traded = {}, []

    async def contract_loop(sym, deadline, claimed, lock, *, log=None):
        return "1 contract(s) done; no more available (4511)"

    async def trade_loop(sym, deadline, system, market_wps, *, rank=0, log=None):
        traded.append(sym)
        return "completed 1 trade run(s)"

    monkeypatch.setattr(fleet, "_contract_loop", contract_loop)
    monkeypatch.setattr(fleet, "_trade_loop", trade_loop)
    monkeypatch.setattr(plan, "report_contract_window",
                        lambda struck: reported.update(struck=struck))
    out = _run_lead(fleet, rank=0)
    assert traded == ["PT-1"]                      # dry slot → still earns the remainder
    assert "fell back to trade" in out
    assert reported["struck"] is False             # a fulfilled contract is a SUCCESS window


def test_struck_out_classifier(mods):
    fleet, _ = mods
    assert fleet._contract_struck_out("0 contract(s) done; no more available (4511)")
    assert fleet._contract_struck_out("0 done; declined DRUGS contract — delivery X1-B is only "
                                      "reachable by a multi-hour DRIFT")
    assert fleet._contract_struck_out("0 done; stuck: could not reach buy market X1-C")
    assert not fleet._contract_struck_out("2 contract(s) done; no more available (4511)")
    # deadline-exhausted mid-haul is WORKING, not struck out — must not count toward demotion
    assert not fleet._contract_struck_out("completed 0 contract(s)")
