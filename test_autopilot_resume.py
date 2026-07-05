"""Autopilot intent survives a reload so the fleet-engine surface RESUMES a running
autopilot the reload interrupted — but NEVER auto-starts one the operator deliberately
stopped (v2.9). The persisted intent tracks OPERATOR decisions only: a lifecycle stop
(reload/shutdown) leaves it untouched; stop_ops / request_stop clear it.

Safety property under test: reload after a deliberate stop → stays stopped; reload while
running → resumes. Driven through the real start_ops/stop_ops/lifecycle_stop with a fake
engine (no graph.sdk supervisor), intent read back off a tmp watch-state file.
"""

from __future__ import annotations

import importlib
import sys
from pathlib import Path

import pytest

testkit = pytest.importorskip("graph.plugins.testkit")
ROOT = Path(__file__).resolve().parent


@pytest.fixture()
def mods(monkeypatch, tmp_path):
    import graph
    host_root = str(Path(graph.__file__).resolve().parents[1])
    saved = sys.modules.pop("events", None)
    sys.path.insert(0, host_root)
    try:
        pkg = testkit.load_plugin(ROOT, "spacetraders")
        fleet = importlib.import_module(f"{pkg.__name__}.fleet")
        watches = importlib.import_module(f"{pkg.__name__}.watches")
    finally:
        sys.path.remove(host_root)
        sys.modules.pop("events", None)
        if saved is not None:
            sys.modules["events"] = saved
    # Isolate the intent store to a tmp file, and stub the event bus so start/stop don't
    # touch the console.
    monkeypatch.setattr(watches, "_state_path", lambda: tmp_path / "state.json")
    monkeypatch.setattr(fleet.E, "emit", lambda *a, **k: None)
    monkeypatch.setattr(fleet.E, "navigate", lambda *a, **k: None)
    monkeypatch.setattr(fleet, "set_knob", lambda *a, **k: None)
    monkeypatch.setattr(watches, "arm_all", lambda *a, **k: {})   # start_ops does `from . import watches`
    return fleet, watches


class FakeEngine:
    """Stands in for the graph.sdk Supervisor: start()/stop()/running()."""

    def __init__(self):
        self._running = False

    def start(self):
        if self._running:
            return "already running"
        self._running = True
        return "started"

    def stop(self):
        self._running = False

    def running(self):
        return self._running


def _wire_engine(fleet, monkeypatch):
    eng = FakeEngine()
    monkeypatch.setattr(fleet, "_engine", lambda: eng)
    monkeypatch.setattr(fleet, "_ENGINE", eng)   # so stop_ops/lifecycle_stop see a live engine
    return eng


def test_start_sets_intent_stop_clears_it(mods, monkeypatch):
    fleet, _ = mods
    _wire_engine(fleet, monkeypatch)
    assert fleet.autopilot_intended() is False          # fresh: no intent

    fleet.start_ops(30.0)
    assert fleet.autopilot_intended() is True            # operator wants it running

    fleet.stop_ops()
    assert fleet.autopilot_intended() is False           # deliberate stop clears intent


def test_lifecycle_stop_keeps_intent_so_surface_resumes(mods, monkeypatch):
    # The reload path: lifecycle_stop halts the task but the operator's intent STANDS,
    # so the next surface start resumes — the whole point of the feature.
    fleet, _ = mods
    eng = _wire_engine(fleet, monkeypatch)
    fleet.start_ops(30.0)
    assert eng.running() is True

    fleet.lifecycle_stop()                               # reload/shutdown interruption
    assert eng.running() is False                        # task stopped
    assert fleet.autopilot_intended() is True            # ...but intent kept → resume-able


def test_deliberate_stop_then_reload_stays_stopped(mods, monkeypatch):
    # The safety property: an operator stop must NOT be resurrected by a later reload.
    fleet, _ = mods
    _wire_engine(fleet, monkeypatch)
    fleet.start_ops(30.0)
    fleet.stop_ops()                                     # operator turns it off
    fleet.lifecycle_stop()                               # a reload happens afterwards
    assert fleet.autopilot_intended() is False           # surface will NOT resume it


def test_goal_achieved_winddown_clears_intent(mods, monkeypatch):
    fleet, _ = mods
    _wire_engine(fleet, monkeypatch)
    fleet.start_ops(30.0)
    monkeypatch.setattr(fleet._engine(), "request_stop", lambda: None, raising=False)
    fleet.request_stop()                                 # goal met — deliberate wind-down
    assert fleet.autopilot_intended() is False


def test_intent_survives_epoch_reset(mods):
    # The RUNNING engine survives a wipe (window 4113 → _recover keeps it up in the new
    # epoch WITHOUT calling start_ops). Clearing the intent would desync — engine running,
    # intent says don't-resume — and silently break the resume after the next restart. So
    # the operator's "keep it running" intent must persist across the wipe.
    fleet, watches = mods
    fleet._set_autopilot_intent(True)
    watches.save_state({**watches.load_state(), "reset_date": "2026-06-28"})
    watches.clear_epoch_state()
    assert fleet.autopilot_intended() is True            # survives the wipe (unlike treasury state)


def test_start_while_already_running_still_records_intent(mods, monkeypatch):
    # Intent is set BEFORE the "already running" guard, so calling st_autopilot_start on a
    # live engine (re)asserts the intent — the only way to repair it while the engine is up
    # (e.g. after an epoch recovery that kept it running). Without this the next restart
    # wouldn't resume.
    fleet, _ = mods
    eng = _wire_engine(fleet, monkeypatch)
    eng._running = True                                  # already running, intent not yet set
    assert fleet.autopilot_intended() is False
    out = fleet.start_ops(30.0)
    assert "already running" in out
    assert fleet.autopilot_intended() is True            # repaired despite the idempotency guard


def test_transient_stop_write_failure_falls_back_to_key_deletion(mods, monkeypatch):
    # A TRANSIENT failure on the clear path: the retry-loop writes of `False` don't land,
    # but the delete-fallback's write does. The key-deletion makes it read not-wanted → safe.
    fleet, watches = mods
    fleet._set_autopilot_intent(True)
    assert fleet.autopilot_intended() is True
    real_save = watches.save_state
    calls = {"n": 0}

    def flaky_save(st):
        calls["n"] += 1
        if calls["n"] <= 2 and st.get("autopilot_wanted") is False:
            return False   # the two retry-loop clear-writes fail to persist
        return real_save(st)   # the delete-fallback write lands

    monkeypatch.setattr(watches, "save_state", flaky_save)
    fleet._set_autopilot_intent(False)
    assert fleet.autopilot_intended() is False           # deletion fallback → safe


def test_persistent_dead_disk_leaves_flag_but_warns_loud(mods, monkeypatch):
    # The honest residual: a TOTALLY dead state layer (every save returns False) can't clear
    # the flag — you can't write to a dead disk. The flag stays True (a reload MAY resume,
    # recoverable), but the failure is now LOUD in the engine log, not silent (the whole
    # point of save_state returning a bool + the reachable WARN).
    fleet, watches = mods
    fleet._set_autopilot_intent(True)
    assert fleet.autopilot_intended() is True
    fleet._LOG.clear()
    monkeypatch.setattr(watches, "save_state", lambda st: False)   # every write fails
    fleet._set_autopilot_intent(False)
    assert fleet.autopilot_intended() is True             # honest: can't clear a dead disk
    assert any("could not clear autopilot intent" in m for m in fleet._LOG)   # but LOUD
