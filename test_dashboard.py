"""Dashboard contract — page markers (host-free) + the /state data endpoint (v2.6).

Two layers, both host-free (CI has pytest/ruff/httpx only — no host, no fastapi):

* **Page-source tests** — the served page is one inline template rendered client-side,
  so the markup contract is asserted on SOURCE: the #1640 bridge-replay markers (since/
  seq/poll-disarm — losing one silently regresses freshness), and the v2.6 sections
  (dense header strip, jump-gate card, tripwire panel, decision-log tail) including
  their DEGRADE paths (no watches → panel hidden; no gate → Universe fallback).

* **Data-endpoint tests** — ``dashboard.py`` is a relative-import module, so it loads
  under a synthetic package (``__path__`` = this repo) with the host-side siblings
  (fleet / knobs / routes / prices) stubbed in ``sys.modules`` and ``client.call``
  mocked: ``_snapshot()`` runs for real and the new JSON fields (net_worth, gate
  progress + rung, watches, decision ts/now) are asserted. FastAPI imports live inside
  the router builders precisely so this module-load works host-free.
"""

from __future__ import annotations

import asyncio
import importlib.util
import sys
import types
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent
PAGE_SRC = (ROOT / "dashboard.py").read_text(encoding="utf-8")

_PKG = "stdash_pkg"  # synthetic package: gives dashboard.py its relative-import context


def _load_dashboard():
    if f"{_PKG}.dashboard" in sys.modules:
        return sys.modules[f"{_PKG}.dashboard"]
    pkg = types.ModuleType(_PKG)
    pkg.__path__ = [str(ROOT)]  # so `from . import client` resolves this repo's modules
    sys.modules[_PKG] = pkg
    spec = importlib.util.spec_from_file_location(f"{_PKG}.dashboard", ROOT / "dashboard.py")
    mod = importlib.util.module_from_spec(spec)
    sys.modules[f"{_PKG}.dashboard"] = mod
    spec.loader.exec_module(mod)
    return mod


DASH = _load_dashboard()


# ── #1640 bridge-replay markers (v2.2 contract — unchanged) ──────────────────────────

def test_subscribes_with_since_high_water_mark():
    # The subscribe must carry `since` (0 on first boot = "replay what you have"),
    # sourced from the persisted mark — not a bare pre-#1640 subscribe.
    assert '"protoagent:subscribe", patterns:["spacetraders.#"], since: since' in PAGE_SRC
    assert 'sessionStorage.getItem(SEQ_KEY)' in PAGE_SRC


def test_tracks_seq_per_event_in_session_storage():
    # Every seq'd protoagent:event advances the stored high-water mark, so a
    # remounted page resumes from where it left off (sessionStorage is same-origin
    # with the console — it survives the hide→unmount→reopen cycle).
    assert 'typeof m.seq === "number"' in PAGE_SRC
    assert "sessionStorage.setItem(SEQ_KEY, String(m.seq))" in PAGE_SRC


def test_disarms_poll_on_first_seq_but_keeps_it_for_old_hosts():
    # The first seq'd event proves the host replays (#1640) → the 60s poll dies.
    assert "clearInterval(pollTimer)" in PAGE_SRC
    # …but it must still ARM at boot: hosts that predate #1640 never send seq,
    # and the standalone page has no bridge at all — the poll is their freshness.
    assert "pollTimer = setInterval(poll, 60000)" in PAGE_SRC


def test_poll_guards_non_2xx_and_render_guards_missing_agent():
    # A 401 (this view can't reach its agent — a proxied sister agent, an expired token)
    # returns an ERROR body, not the dashboard shape. The poll loop must branch on res.ok,
    # else render() dereferences d.agent (undefined) and throws 'a.symbol' — the crash the
    # user saw as "dashboard offline — TypeError: … 'a.symbol'".
    assert "if(!res.ok){" in PAGE_SRC
    assert "dashboard unavailable — " in PAGE_SRC
    # Defence in depth: a 2xx with an unexpected (agent-less) shape must not throw either.
    assert "if(!d.agent){" in PAGE_SRC


# ── v2.6 sections: markup present in the page template ──────────────────────────────

def test_dense_header_strip_replaces_the_sparse_stats():
    # One compact row: treasury · autopilot · strategy · ships · net worth.
    assert 'class="hdr"' in PAGE_SRC
    for label in ("Treasury", "Autopilot", "Strategy", "Ships", "Net worth"):
        assert label in PAGE_SRC, f"header cell {label!r} missing"
    assert "pl-stats" not in DASH._PAGE  # the old sparse 3-stat strip is gone
    assert "max-height:64px" in PAGE_SRC  # the density budget, enforced in CSS


def test_gate_card_with_progress_bars_rung_and_universe_footer():
    assert "Jump gate — ${esc(g.waypoint)}" in PAGE_SRC
    assert 'class="mat"' in PAGE_SRC and 'class="fill"' in PAGE_SRC   # per-material bars
    assert "gate rung" in PAGE_SRC and "gate_buffer" in PAGE_SRC      # armed/holding line
    assert "last delivery:" in PAGE_SRC
    # the wipe countdown + galaxy stats moved INTO the card, not dropped
    assert 'class="wipe"' in PAGE_SRC and "galaxy:" in PAGE_SRC
    # complete gate → connections; no gate → Universe fallback
    assert "gate COMPLETE" in PAGE_SRC
    assert "no jump gate sighted" in PAGE_SRC


def test_tripwire_panel_markup_and_host_free_degrade():
    assert "Tripwires (${tw.length})" in PAGE_SRC
    # degrade: watches default to [] and the whole card is conditional on tw.length —
    # a host-free /state (no sdk) renders the page with the panel simply absent.
    assert "const tw=(d.watches||[]);" in PAGE_SRC
    assert "tw.length?" in PAGE_SRC
    assert "st-dot" in PAGE_SRC  # active/met/error status dots


def test_decision_log_tail_with_relative_timestamps():
    assert "Decision log" in PAGE_SRC
    assert "rel(x.ts)" in PAGE_SRC              # relative timestamp column
    assert "LAST_D&&LAST_D.now" in PAGE_SRC     # rel() ticks against the SERVER clock
    assert "what it decided while you were away" in PAGE_SRC


def test_fleet_map_routes_contracts_sections_survive_the_polish():
    for marker in ("System map — ", "Fleet (${d.ships.length})", "Contracts",
                   "Learned routes", "Engine log"):
        assert marker in PAGE_SRC, f"pre-existing section {marker!r} lost"


# ── /state data endpoint (mocked client.call; host-side modules stubbed) ─────────────

SYSTEM = "X1-TEST"
GATE_WP = "X1-TEST-I59"

AGENT = {"symbol": "TESTER", "credits": 1_400_000, "headquarters": "X1-TEST-A1",
         "startingFaction": "COSMIC", "shipCount": 2}
SHIPS = [
    {"symbol": "TESTER-1", "frame": {"symbol": "FRAME_FRIGATE"}, "mounts": [],
     "nav": {"status": "DOCKED", "waypointSymbol": "X1-TEST-A1", "route": {}},
     "fuel": {"current": 400, "capacity": 400}, "cargo": {"units": 0, "capacity": 40}},
    {"symbol": "TESTER-2", "frame": {"symbol": "FRAME_PROBE"}, "mounts": [],
     "nav": {"status": "IN_ORBIT", "waypointSymbol": "X1-TEST-B2", "route": {}},
     "fuel": {"current": 0, "capacity": 0}, "cargo": {"units": 0, "capacity": 0}},
]
WAYPOINTS = [
    {"symbol": "X1-TEST-A1", "type": "PLANET", "x": 0, "y": 0, "traits": []},
    {"symbol": GATE_WP, "type": "JUMP_GATE", "x": 50, "y": 60, "traits": []},
]
STATUS = {"leaderboards": {"mostCredits": [{"agentSymbol": "WHALE", "credits": 9_000_000}]},
          "serverResets": {"next": "2026-07-10T00:00:00Z", "frequency": "weekly"},
          "resetDate": "2026-06-27",
          "stats": {"agents": 1200, "ships": 5400, "systems": 8500}}
CONSTRUCTION = {"symbol": GATE_WP, "isComplete": False, "materials": [
    {"tradeSymbol": "FAB_MATS", "required": 1600, "fulfilled": 320},
    {"tradeSymbol": "ADVANCED_CIRCUITRY", "required": 400, "fulfilled": 0},
    {"tradeSymbol": "QUANTUM_STABILIZERS", "required": 1, "fulfilled": 1},
]}
DECISIONS = [
    {"action": "tune", "detail": "min_margin: 30 → 25", "ts": 1_000.0},
    {"action": "gate-supply", "detail": "TESTER-1: delivered 40×FAB_MATS to " + GATE_WP,
     "ts": 2_000.0},
]


def _fake_call(construction=CONSTRUCTION, jump_gate=None):
    async def call(method, path, **kw):
        assert method == "GET"
        if path == "/my/agent":
            return dict(AGENT)
        if path == "/my/ships":
            return [dict(s) for s in SHIPS]
        if path == "/my/contracts":
            return []
        if path == "/":
            return STATUS
        if path == f"/systems/{SYSTEM}/waypoints":
            return list(WAYPOINTS)   # < page size → pagination stops after one page
        if path == f"/systems/{SYSTEM}/waypoints/{GATE_WP}/construction":
            return dict(construction)
        if path == f"/systems/{SYSTEM}/waypoints/{GATE_WP}/jump-gate":
            return dict(jump_gate or {})
        raise AssertionError(f"unexpected API call: {path}")
    return call


@pytest.fixture()
def snapshot_env(monkeypatch):
    """Fresh caches + stubbed host-side siblings, deterministic in AND out of a host
    checkout (the real knobs/fleet read live host state when graph.sdk is importable)."""
    DASH._CACHE.update(at=-999.0, data=None)
    DASH._STATUS_CACHE.update(at=-999.0, data=None)
    DASH._GATE_CACHE.update(at=-999.0, data=None)
    DASH._MAP_CACHE.clear()

    fleet = types.ModuleType(f"{_PKG}.fleet")
    fleet.ops_status = lambda: {"running": True, "want_running": True, "watchdog": True,
                                "started_minutes": 15, "recent_log": ["w1 done"],
                                "watchdog_log": [], "result": {"per_hour": 1200, "gained": 300}}
    fleet.current_strategy = lambda: {"name": "balanced", "mining": True}
    fleet.decisions = lambda: list(DECISIONS)
    monkeypatch.setitem(sys.modules, f"{_PKG}.fleet", fleet)

    knobs = types.ModuleType(f"{_PKG}.knobs")
    knobs.KNOBS = types.SimpleNamespace(get=lambda name: {"gate_buffer": 1_000_000}[name])
    monkeypatch.setitem(sys.modules, f"{_PKG}.knobs", knobs)

    routes = types.ModuleType(f"{_PKG}.routes")

    async def recall_routes(system):
        return [{"good": "FUEL", "buy_at": "X1-TEST-A1", "sell_at": "X1-TEST-B2", "margin": 42}]
    routes.recall_routes = recall_routes
    monkeypatch.setitem(sys.modules, f"{_PKG}.routes", routes)

    prices = types.ModuleType(f"{_PKG}.prices")
    prices.price_map = lambda system: []
    monkeypatch.setitem(sys.modules, f"{_PKG}.prices", prices)
    return monkeypatch


def test_state_carries_net_worth_gate_progress_and_decision_timestamps(snapshot_env):
    snapshot_env.setattr(DASH.C, "call", _fake_call())
    data = asyncio.run(DASH._snapshot())

    # dense header: net worth = credits + conservative book value (frigate + probe)
    assert data["agent"]["net_worth"] == 1_400_000 + 300_000 + 25_000

    # gate card: waypoint + per-material progress (ALL materials, finished ones too)
    gate = data["gate"]
    assert gate["waypoint"] == GATE_WP and gate["complete"] is False
    mats = {m["good"]: m for m in gate["materials"]}
    assert mats["FAB_MATS"] == {"good": "FAB_MATS", "required": 1600,
                                "fulfilled": 320, "pct": 20}
    assert mats["ADVANCED_CIRCUITRY"]["pct"] == 0
    assert mats["QUANTUM_STABILIZERS"]["pct"] == 100

    # gate rung: 1.4M treasury ≥ 1.0M gate_buffer → armed; last delivery off the DLOG
    rung = gate["rung"]
    assert rung == {"gate_buffer": 1_000_000, "armed": True,
                    "last_delivery": DECISIONS[1]["detail"], "last_delivery_ts": 2_000.0}

    # decision tail keeps its ts (the page's relative timestamps), payload carries now
    assert data["decisions"][-1]["ts"] == 2_000.0
    assert isinstance(data["now"], float)

    # host-free: no watch system → empty list → the page hides the panel
    assert data["watches"] == []


def test_state_complete_gate_reports_connections_instead_of_materials(snapshot_env):
    done = {"symbol": GATE_WP, "isComplete": True, "materials": [
        {"tradeSymbol": "FAB_MATS", "required": 1600, "fulfilled": 1600}]}
    snapshot_env.setattr(DASH.C, "call", _fake_call(
        construction=done, jump_gate={"connections": ["X1-AA11", "X1-BB22"]}))
    data = asyncio.run(DASH._snapshot())
    gate = data["gate"]
    assert gate["complete"] is True
    assert gate["connections"] == ["X1-AA11", "X1-BB22"]


def test_state_survives_a_dead_construction_read_and_a_missing_knob_layer(snapshot_env, monkeypatch):
    # site read fails → the card degrades to the sighting; knobs import fails
    # (host-free) → the rung renders without a buffer, never raises.
    async def call(method, path, **kw):
        if path == f"/systems/{SYSTEM}/waypoints/{GATE_WP}/construction":
            raise DASH.C.SpaceTradersError("boom")
        return await _fake_call()(method, path, **kw)
    snapshot_env.setattr(DASH.C, "call", call)
    monkeypatch.setitem(sys.modules, f"{_PKG}.knobs", None)  # None → ImportError on import
    data = asyncio.run(DASH._snapshot())
    gate = data["gate"]
    assert gate["waypoint"] == GATE_WP and gate["materials"] == []
    assert gate["rung"]["gate_buffer"] is None and gate["rung"]["armed"] is False


# ── the tripwire rows (fake SDK: the panel's data shape) ─────────────────────────────

def test_watch_rows_read_sdk_list_and_enrich_last_reason(monkeypatch):
    sdk = types.ModuleType("graph.sdk")
    sdk.list_watches = lambda prefix="": [
        {"id": "st-reset", "status": "active", "condition": "…", "verifier": {}},
        {"id": "st-drawdown", "status": "met", "condition": "…", "verifier": {}},
    ]
    monkeypatch.setitem(sys.modules, "graph", types.ModuleType("graph"))
    monkeypatch.setitem(sys.modules, "graph.sdk", sdk)
    rt_state = types.ModuleType("runtime.state")
    rt_state.STATE = types.SimpleNamespace(watch_controller=types.SimpleNamespace(
        list_watches=lambda: [
            types.SimpleNamespace(id="st-reset", last_reason="baseline 2026-06-27 " + "x" * 200),
            types.SimpleNamespace(id="st-drawdown", last_reason="credits 36k < half of 172k"),
        ]))
    monkeypatch.setitem(sys.modules, "runtime", types.ModuleType("runtime"))
    monkeypatch.setitem(sys.modules, "runtime.state", rt_state)

    rows = DASH._watch_rows()
    assert [r["id"] for r in rows] == ["st-drawdown", "st-reset"]   # stable, sorted
    assert rows[0] == {"id": "st-drawdown", "status": "met",
                       "reason": "credits 36k < half of 172k"}
    assert len(rows[1]["reason"]) == 90                              # truncated for the panel


def test_watch_rows_are_empty_without_a_watch_system(monkeypatch):
    # Even with the SDK importable, no controller (host-free tests, standalone page)
    # must mean an empty panel — never an exception in the data path.
    sdk = types.ModuleType("graph.sdk")
    sdk.list_watches = lambda prefix="": []
    monkeypatch.setitem(sys.modules, "graph", types.ModuleType("graph"))
    monkeypatch.setitem(sys.modules, "graph.sdk", sdk)
    assert DASH._watch_rows() == []
