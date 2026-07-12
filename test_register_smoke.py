"""register() smoke — the full contribution set, host-only (testkit).

The pure suites prove the predicates; THIS proves the wiring: ``register(FakeRegistry)``
must contribute every seam the manifest and docs/sdk-round2.md claim — twelve goal
verifiers, watch hooks, own-bus subscriptions, routers (dashboard + gated data + the
test-connection route), crew subagents, and the toolset. Plus the verifiers whose
logic spans an API call + persisted state (drawdown, reset_detected, engine_stopped,
idle_capital), run end-to-end against a faked client.

Note: FakeRegistry keeps only surface NAMES — ``register_surface`` drops the
start/stop callables (protoAgent#1729), so the fleet surface's lifecycle wiring is
asserted here through a local capturing subclass until the upstream mirror lands
(the same route ``register_chat_command`` took before protoAgent#1637 closed it).
"""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

testkit = pytest.importorskip("graph.plugins.testkit")  # skip when protoAgent isn't on the path

ROOT = Path(__file__).resolve().parent

EXPECTED_VERIFIERS = {
    "spacetraders:credits", "spacetraders:fleet_size", "spacetraders:cargo_capacity",
    "spacetraders:net_worth", "spacetraders:drawdown", "spacetraders:reset_detected",
    "spacetraders:contract_deadline", "spacetraders:opportunity",
    "spacetraders:charted_count", "spacetraders:api_errors", "spacetraders:engine_stopped",
    "spacetraders:idle_capital",
}


@pytest.fixture(scope="module")
def pkg():
    return testkit.load_plugin(ROOT, "spacetraders")


@pytest.fixture()
def reg(pkg):
    r = testkit.FakeRegistry({"token": "", "account_token": "", "call_sign": "", "faction": ""})
    pkg.register(r)
    return r


def test_register_contributes_the_full_set(reg):
    assert set(reg.verifiers) == EXPECTED_VERIFIERS
    # one watch-hook triple, all three reflexes wired
    assert len(reg.watch_hooks) == 1 and all(reg.watch_hooks[0])
    # own-bus housekeeping subscriptions
    assert set(reg.handlers) == {"spacetraders.window_closed", "spacetraders.reset_recovered"}
    # goal hook (stop + ladder), crew, engine surface, tools
    assert len(reg.goal_hooks) == 1
    assert len(reg.subagents) == 6          # crew + the v2.0 explorer
    assert reg.surfaces == ["spacetraders-fleet"]
    assert len(reg.tools) >= 46             # 38 + the v2.0 exploration/construction set
    # v2.1 A2A card skills: typed, finalizer-enforced (output_schema + result_mime)
    skills = {s["id"]: s for s in reg.a2a_skills}
    assert set(skills) == {"fleet_report", "quote_route"}
    assert all(s.get("output_schema") and s.get("result_mime") == "application/json"
               for s in skills.values())
    # routers: dashboard page (default prefix), gated /api data router, test route ("")
    prefixes = [p for p, _ in reg.routers]
    assert prefixes.count(None) == 1
    assert "/api/plugins/spacetraders" in prefixes
    assert "" in prefixes


class _SurfaceCapturingRegistry(testkit.FakeRegistry):
    """FakeRegistry.register_surface drops the start/stop callables (protoAgent#1729),
    so without this capture the arm-at-host-start wiring would ship green even with the
    ``arm_all()`` call deleted — verified by exactly that mutation. Delete once the
    upstream mirror captures the callables."""

    def register_surface(self, start, stop=None, name=None, reload=None) -> None:
        super().register_surface(start, stop=stop, name=name, reload=reload)
        self.surface_specs = getattr(self, "surface_specs", {})
        self.surface_specs[name] = (start, stop, reload)


def test_fleet_surface_start_arms_the_tripwires(pkg, monkeypatch, tmp_path):
    import importlib

    r = _SurfaceCapturingRegistry({"token": "", "account_token": "", "call_sign": "", "faction": ""})
    pkg.register(r)
    start, _stop, _reload = r.surface_specs["spacetraders-fleet"]

    # A host restart while the engine is stopped must re-arm the suite: the host keeps
    # watches in memory only, and st-engine-stopped exists for exactly that state.
    watches = importlib.import_module(f"{pkg.__name__}.watches")
    # Isolate the on-disk state to an EMPTY tmp file: with no autopilot_wanted intent
    # persisted, surface start arms once and does NOT resume ops (v2.9 resume only fires
    # when the operator intent survives). Without this the test reads the real machine
    # state file and double-arms whenever a live autopilot_wanted=True is present.
    monkeypatch.setattr(watches, "_state_path", lambda: tmp_path / "state.json")
    armed = []
    monkeypatch.setattr(watches, "arm_all", lambda *a, **kw: armed.append(True) or {})
    asyncio.run(start())
    assert armed == [True]


def test_fleet_surface_reload_resumes_autopilot_on_intent(pkg, monkeypatch, tmp_path):
    # A hot-reload doesn't re-run surface START, so the resume that lives there never fired —
    # the engine stayed stranded after every rollout (#54). The reload hook (called by the
    # host's _reload_plugin_surfaces) must mirror the resume: arm the tripwires and, IF the
    # operator intent survived, restart ops.
    import importlib

    r = _SurfaceCapturingRegistry({"token": "", "account_token": "", "call_sign": "", "faction": ""})
    pkg.register(r)
    _start, _stop, reload_cb = r.surface_specs["spacetraders-fleet"]
    assert reload_cb is not None                         # a reload hook is registered (#54)

    watches = importlib.import_module(f"{pkg.__name__}.watches")
    fleet = importlib.import_module(f"{pkg.__name__}.fleet")
    monkeypatch.setattr(watches, "_state_path", lambda: tmp_path / "state.json")
    watches.save_state({"autopilot_wanted": True})       # operator had autopilot running
    armed, resumed = [], []
    monkeypatch.setattr(watches, "arm_all", lambda *a, **kw: armed.append(True) or {})
    monkeypatch.setattr(fleet, "start_ops", lambda m: resumed.append(m) or "started")
    asyncio.run(reload_cb({}))                            # host calls reload(new_config)
    assert armed == [True]                               # tripwires re-armed
    assert resumed and resumed[0]                        # autopilot RESUMED (not left stranded)


def test_fleet_surface_reload_stays_quiet_without_intent(pkg, monkeypatch, tmp_path):
    # A deliberate operator stop cleared the intent — a reload must NOT auto-start against it.
    import importlib

    r = _SurfaceCapturingRegistry({"token": "", "account_token": "", "call_sign": "", "faction": ""})
    pkg.register(r)
    _start, _stop, reload_cb = r.surface_specs["spacetraders-fleet"]

    watches = importlib.import_module(f"{pkg.__name__}.watches")
    fleet = importlib.import_module(f"{pkg.__name__}.fleet")
    monkeypatch.setattr(watches, "_state_path", lambda: tmp_path / "state.json")   # empty → no intent
    monkeypatch.setattr(watches, "arm_all", lambda *a, **kw: {})
    resumed = []
    monkeypatch.setattr(fleet, "start_ops", lambda m: resumed.append(m) or "started")
    asyncio.run(reload_cb({}))
    assert resumed == []                                 # never auto-starts a deliberately-stopped engine


def _fake_call(responses: dict):
    async def call(method, path, **kw):
        key = f"{method} {path}"
        out = responses[key]
        if isinstance(out, Exception):
            raise out
        return out
    return call


def test_drawdown_verifier_measures_liquid_treasury(pkg, reg, tmp_path, monkeypatch):
    # Drives the REGISTERED verifier (the v2.4.2 glue-bug rule — the pure treasury math
    # is tested in test_watches, but the wiring that PAGES the whole fleet, reads each
    # ship's own-system price map and feeds cargo_value into drawdown ships only if THIS
    # end-to-end case holds). The metric is credits + cargo-at-realizable-sell-value,
    # hulls excluded.
    import importlib

    watches = importlib.import_module(f"{pkg.__name__}.watches")
    prices = importlib.import_module(f"{pkg.__name__}.prices")
    client = importlib.import_module(f"{pkg.__name__}.client")
    monkeypatch.setattr(watches, "_state_path", lambda: tmp_path / "state.json")
    verify = reg.verifiers["spacetraders:drawdown"]
    spec = {"args": {"frac": 0.5}}

    # Seeded per-system price map (host-free sqlite read in prod): FABRICS has an in-system
    # buyer at 640 (tradeVolume is irrelevant — the metric values the whole position, not one
    # sale); ASSAULT_RIFLES has none (values at 0 — unsellable). The lambda captures BOTH the
    # system it's asked for (per-ship pricing) and the max_age (the window assertions below).
    pm_calls = []

    def fake_price_map(system, max_age=3600.0):
        pm_calls.append((system, max_age))
        return [{"waypointSymbol": f"{system}-A1",
                 "tradeGoods": [{"symbol": "FABRICS", "sellPrice": 640}]}]

    monkeypatch.setattr(prices, "price_map", fake_price_map)

    def _ship(inventory, system="X1-AB"):
        return {"nav": {"systemSymbol": system},
                "frame": {"symbol": "FRAME_HEAVY_FREIGHTER"},   # 1M hull, uncounted
                "cargo": {"inventory": inventory}}

    def make_call(credits, ships):
        # Pages /my/ships the way the live API does (a page caps at 20) so the verifier's
        # pagination loop is actually exercised — a one-page fake would hide the truncation.
        async def call(method, path, **kw):
            if path == "/my/agent":
                return {"credits": credits}
            if path == "/my/ships":
                params = kw.get("params") or {}
                page, limit = params.get("page", 1), params.get("limit", 20)
                return ships[(page - 1) * limit:(page - 1) * limit + limit]
            raise AssertionError(f"unexpected call {method} {path}")
        return call

    # 1) Peak: 604k credits, empty holds → sets the high-water mark, no trip.
    monkeypatch.setattr(client, "call", make_call(604_000, [_ship([])]))
    res = asyncio.run(verify(spec, None))
    assert res.met is False
    assert watches.load_state()["high_water"] == 604_000

    # 2) The live false positive: credits swung to 23k because the fleet's working
    # capital is now in-flight CARGO (haulers bought inventory; the engine was down so
    # sell legs couldn't run). Raw credits (23k < 302k trip line) would fire — liquid
    # treasury (23k + 900×640 = 599k, ≈ the stable mark) does NOT.
    monkeypatch.setattr(client, "call",
                        make_call(23_000, [_ship([{"symbol": "FABRICS", "units": 900}])]))
    res = asyncio.run(verify(spec, None))
    assert res.met is False                          # working-capital cycle is treasury-neutral
    assert "cargo 576,000" in res.reason and "treasury 599,000" in res.reason

    # 3) A GENUINE crash: credits gone AND the cargo is unsellable (a bought-high/
    # sold-low or market-collapse left ASSAULT_RIFLES no in-system buyer) → treasury
    # falls to ~credits, crosses frac 0.5, TRIPS. A hull-counting metric would hide this
    # (2.6M→2.4M, never crossing) — the false-negative the design exists to prevent.
    monkeypatch.setattr(client, "call",
                        make_call(30_000, [_ship([{"symbol": "ASSAULT_RIFLES", "units": 200}])]))
    res = asyncio.run(verify(spec, None))
    assert res.met is True and "treasury 30,000" in res.reason

    # 4) …and the same crash with EMPTY holds still trips (the classic 172k→36k shape).
    monkeypatch.setattr(client, "call", make_call(30_000, [_ship([])]))
    assert asyncio.run(verify(spec, None)).met is True

    # 5) BLOCKER-2 regression: a 24-ship fleet whose working capital lives on ships 21-24
    # (each holding 100×FABRICS = 64k, 256k total in-flight). A single limit-20 GET would
    # DROP those four ships → treasury undercounts by 256k → false trip. Paging the whole
    # fleet counts them: 30k credits + 24×100×640 = 1.566M ≫ the 604k mark's 302k line.
    big = [_ship([{"symbol": "FABRICS", "units": 100}]) for _ in range(24)]
    monkeypatch.setattr(client, "call", make_call(30_000, big))
    res = asyncio.run(verify(spec, None))
    assert res.met is False and "cargo 1,536,000" in res.reason   # all 24 counted, no trip

    # The valuation asks for BOTH windows on every poll. DURABLE (≥1 day): an engine outage
    # (the incident) records no fresh prices, so at a 1h-only window every good would age out
    # mid-outage → cargo 0 → treasury collapses to raw credits and re-fires the very false
    # positive case (2) proves it kills. FRESH (≤1h): a re-observed market collapse must be
    # able to supersede a stale high so a real loss can't hide (see
    # test_drawdown_verifier_catches_a_reobserved_market_collapse). fresh_depth merges the two
    # into one buyer book, the fresh sighting winning.
    ages = [age for _sys, age in pm_calls]
    assert ages and max(ages) >= 86_400 and min(ages) <= 3_600


def test_drawdown_verifier_catches_a_reobserved_market_collapse(pkg, reg, tmp_path, monkeypatch):
    # Blocker 3 end to end (the false NEGATIVE a loss alarm must never have): a large FABRICS
    # position bought when the market read 640, then the market COLLAPSES and a ship
    # re-observes it at 0. A stale 640 still sits at another waypoint in the durable window.
    # The verifier must value the cargo at the FRESH crash — not the stale high — so the real
    # ~58% treasury loss trips. Drives the REGISTERED verifier (the v2.4.2 glue-bug rule): the
    # two-window read + fresh-preferring merge are WIRING, not the pure math tested upstream.
    import importlib

    watches = importlib.import_module(f"{pkg.__name__}.watches")
    prices = importlib.import_module(f"{pkg.__name__}.prices")
    client = importlib.import_module(f"{pkg.__name__}.client")
    monkeypatch.setattr(watches, "_state_path", lambda: tmp_path / "state.json")
    watches.save_state({"high_water": 604_000})     # peak treasury already banked, trip line 302k
    verify = reg.verifiers["spacetraders:drawdown"]

    # Window-aware fake: the FRESH window (≤1h) sees only the crashed price at A; the DURABLE
    # window also still carries the >1h-old high at B. fresh must win → cargo values at 0.
    def fake_price_map(system, max_age=3600.0):
        crash = {"waypointSymbol": f"{system}-A1",
                 "tradeGoods": [{"symbol": "FABRICS", "sellPrice": 0}]}
        stale_high = {"waypointSymbol": f"{system}-B2",
                      "tradeGoods": [{"symbol": "FABRICS", "sellPrice": 640}]}
        return [crash] if max_age <= 3_600 else [crash, stale_high]

    monkeypatch.setattr(prices, "price_map", fake_price_map)

    async def call(method, path, **kw):
        if path == "/my/agent":
            return {"credits": 254_000}          # credits left after buying the position
        if path == "/my/ships":
            page = (kw.get("params") or {}).get("page", 1)
            ship = {"nav": {"systemSymbol": "X1-AB"},
                    "frame": {"symbol": "FRAME_HEAVY_FREIGHTER"},
                    "cargo": {"inventory": [{"symbol": "FABRICS", "units": 600}]}}
            return [ship] if page == 1 else []
        raise AssertionError(f"unexpected call {method} {path}")

    monkeypatch.setattr(client, "call", call)
    res = asyncio.run(verify({"args": {"frac": 0.5}}, None))
    # cargo booked at the fresh crash (0) → treasury = 254k credits < the 604k mark's 302k line.
    # Had the stale 640 won, cargo would read 384k and treasury 638k — no trip, the loss deaf.
    assert res.met is True and "treasury 254,000" in res.reason and "cargo 0" in res.reason


def test_drawdown_verifier_a_fresh_thin_high_cannot_mask_a_crashed_primary(pkg, reg, tmp_path,
                                                                           monkeypatch):
    # Blocker 4 end to end (the false NEGATIVE the depth model exists for): a 2000-unit FABRICS
    # position, the mark ratcheted to 1.28M when the market was deep. The deep PRIMARY Y then
    # CRASHES to 40 and a ship re-observes it, while a THIN waypoint Z still posts 640 (vol 20).
    # Full-position-at-best-price books the whole hoard at Z's 640 = 1.28M and stays DEAF; the
    # depth model clears Z's 20 units then dumps the 1980-unit remainder at the crashed 40 →
    # 92k, so the real crash of the sale venue trips. Both waypoints are FRESH (the realistic
    # multi-market case), so a plain fresh-wins merge — which only makes fresh beat DURABLE,
    # still MAX within a window — would NOT catch it; depth-stepping is what does. Drives the
    # REGISTERED verifier (the v2.4.2 glue-bug rule): the two-window read + depth liquidation
    # are WIRING, not the pure math tested upstream.
    import importlib

    watches = importlib.import_module(f"{pkg.__name__}.watches")
    prices = importlib.import_module(f"{pkg.__name__}.prices")
    client = importlib.import_module(f"{pkg.__name__}.client")
    monkeypatch.setattr(watches, "_state_path", lambda: tmp_path / "state.json")
    watches.save_state({"high_water": 1_280_000})   # trip line 640k
    verify = reg.verifiers["spacetraders:drawdown"]

    # Both buyers are fresh (≤1h): the crashed primary Y (40, vol 200) and the thin high Z
    # (640, vol 20). Same rows in the durable window — the DB stores one latest row per
    # waypoint, so a re-observed crash already lives in both.
    def fake_price_map(system, max_age=3600.0):
        return [{"waypointSymbol": f"{system}-Z", "tradeGoods":
                 [{"symbol": "FABRICS", "sellPrice": 640, "tradeVolume": 20}]},
                {"waypointSymbol": f"{system}-Y", "tradeGoods":
                 [{"symbol": "FABRICS", "sellPrice": 40, "tradeVolume": 200}]}]

    monkeypatch.setattr(prices, "price_map", fake_price_map)

    async def call(method, path, **kw):
        if path == "/my/agent":
            return {"credits": 200_000}
        if path == "/my/ships":
            page = (kw.get("params") or {}).get("page", 1)
            ship = {"nav": {"systemSymbol": "X1-AB"},
                    "frame": {"symbol": "FRAME_HEAVY_FREIGHTER"},
                    "cargo": {"inventory": [{"symbol": "FABRICS", "units": 2000}]}}
            return [ship] if page == 1 else []
        raise AssertionError(f"unexpected call {method} {path}")

    monkeypatch.setattr(client, "call", call)
    res = asyncio.run(verify({"args": {"frac": 0.5}}, None))
    # 20×640 + 1980×40 = 92,000; treasury 200k + 92k = 292k < the 640k trip line → trips.
    # A full-position read (2000×640 = 1.28M) would have left treasury at 1.48M — deaf.
    assert res.met is True and "cargo 92,000" in res.reason and "treasury 292,000" in res.reason


def test_reset_verifier_baselines_then_trips_and_rolls_epoch(pkg, reg, tmp_path, monkeypatch):
    import importlib

    watches = importlib.import_module(f"{pkg.__name__}.watches")
    client = importlib.import_module(f"{pkg.__name__}.client")
    monkeypatch.setattr(watches, "_state_path", lambda: tmp_path / "state.json")
    # epoch-scoped state (high_water) must NOT survive a wipe; the cross-epoch resume
    # intent (autopilot_wanted, v2.9) MUST — the old code replaced the whole state dict
    # and wiped it (found live at the 2026-07-05 wipe: engine survived but a restart
    # afterward would not have resumed).
    watches.save_state({"high_water": 99_000, "autopilot_wanted": True})
    verify = reg.verifiers["spacetraders:reset_detected"]

    monkeypatch.setattr(client, "call", _fake_call({"GET /": {"resetDate": "2026-06-27"}}))
    assert asyncio.run(verify({"args": {}}, None)).met is False   # baseline, not a trip

    monkeypatch.setattr(client, "call", _fake_call({"GET /": {"resetDate": "2026-07-04"}}))
    res = asyncio.run(verify({"args": {}}, None))
    assert res.met is True and res.evidence == "2026-07-04"
    st = watches.load_state()
    assert st.get("reset_date") == "2026-07-04"        # epoch rolled
    assert "high_water" not in st                       # epoch-scoped: dropped with the wipe
    assert st.get("autopilot_wanted") is True           # cross-epoch: resume intent SURVIVES

    res = asyncio.run(verify({"args": {}}, None))  # same epoch again → no re-trip storm
    assert res.met is False


def test_engine_stopped_verifier_persists_clock_and_trips(pkg, reg, tmp_path, monkeypatch):
    import importlib
    import time as _time

    watches = importlib.import_module(f"{pkg.__name__}.watches")
    fleet = importlib.import_module(f"{pkg.__name__}.fleet")
    client = importlib.import_module(f"{pkg.__name__}.client")
    monkeypatch.setattr(watches, "_state_path", lambda: tmp_path / "state.json")
    monkeypatch.setattr(client, "load_token", lambda: "tok")
    monkeypatch.setattr(fleet, "ops_status", lambda: {"running": False})
    verify = reg.verifiers["spacetraders:engine_stopped"]
    spec = {"args": {"min_stopped_s": 1800.0}}

    res = asyncio.run(verify(spec, None))            # first stopped sighting: clock starts
    assert res.met is False
    assert watches.load_state()["engine_stopped_since"] > 0

    watches.save_state({"engine_stopped_since": _time.time() - 3_600})
    res = asyncio.run(verify(spec, None))            # the idle-hour incident shape
    assert res.met is True and "stopped for" in res.reason

    monkeypatch.setattr(fleet, "ops_status", lambda: {"running": True})
    res = asyncio.run(verify(spec, None))            # running again → clock cleared
    assert res.met is False
    assert "engine_stopped_since" not in watches.load_state()


def test_api_errors_verifier_reads_the_client_tally(pkg, reg):
    import importlib

    client = importlib.import_module(f"{pkg.__name__}.client")
    client._API_ERRORS.clear()
    for _ in range(10):
        client.record_api_error("GET", "/systems/X1-AB/waypoints", 422,
                                params={"traits": "FUEL_STATION"})
    res = asyncio.run(reg.verifiers["spacetraders:api_errors"](
        {"args": {"min_count": 10, "window_s": 1800.0}}, None))
    client._API_ERRORS.clear()                       # don't leak tallies into sibling tests
    assert res.met is True
    assert "422" in res.reason and "{system}" in res.reason
    # the trip detail must quote the CONCRETE request — the query param IS the bug
    assert "traits=FUEL_STATION" in res.reason


def test_reset_recovered_clears_the_api_error_tally(pkg, reg, tmp_path, monkeypatch):
    import importlib

    watches = importlib.import_module(f"{pkg.__name__}.watches")
    client = importlib.import_module(f"{pkg.__name__}.client")
    monkeypatch.setattr(watches, "_state_path", lambda: tmp_path / "state.json")
    client._API_ERRORS.clear()
    client.record_api_error("GET", "/my/agent", 401)   # the dead token's 401 wall
    for handler in reg.handlers["spacetraders.reset_recovered"]:
        handler({})
    assert client.api_error_stats() == {}


def test_verifier_api_failure_is_a_readable_miss(reg, pkg, monkeypatch):
    import importlib

    client = importlib.import_module(f"{pkg.__name__}.client")
    monkeypatch.setattr(client, "call",
                        _fake_call({"GET /my/agent": RuntimeError("api down")}))
    res = asyncio.run(reg.verifiers["spacetraders:drawdown"]({"args": {}}, None))
    assert res.met is False and "api down" in res.reason


def test_opportunity_verifier_end_to_end_freshness(pkg, reg, tmp_path, monkeypatch):
    # Drives the REGISTERED verifier, not the pure helper — the v2.4.2 glue shipped an
    # AttributeError (plan.load_state; the module's API is plan.load) that no pure test
    # could catch, and a verifier that raises reads as "verifier error" forever.
    import importlib

    watches = importlib.import_module(f"{pkg.__name__}.watches")
    plan = importlib.import_module(f"{pkg.__name__}.plan")
    analysis = importlib.import_module(f"{pkg.__name__}.analysis")
    prices = importlib.import_module(f"{pkg.__name__}.prices")
    client = importlib.import_module(f"{pkg.__name__}.client")
    monkeypatch.setattr(watches, "_state_path", lambda: tmp_path / "wstate.json")
    monkeypatch.setattr(plan, "_state_path", lambda: tmp_path / "plan.json")

    async def fake_call(method, path, **kw):
        return [{"symbol": "S-1", "nav": {"systemSymbol": "X1-AB"}}]
    monkeypatch.setattr(client, "call", fake_call)
    fresh = {"good": "FUEL", "buy_at": "A", "sell_at": "B",
             "buy_price": 100, "profit_per_unit": 80}
    monkeypatch.setattr(prices, "price_map", lambda system: {})
    monkeypatch.setattr(analysis, "rank_routes", lambda pm: [fresh])

    verify = reg.verifiers["spacetraders:opportunity"]
    spec = {"args": {"min_margin_pct": 15.0}}

    res = asyncio.run(verify(spec, None))            # unassigned route → trips + records
    assert res.met is True and "FUEL" in res.reason
    assert watches.load_state()["opportunity_last_trip"]["key"] == ["FUEL", "A", "B"]

    res = asyncio.run(verify(spec, None))            # same route, same margin → hysteresis
    assert res.met is False and "already tripped" in res.reason

    plan.save({"ships": {"H1": {"role": "trade", "route": fresh}}, "active": fresh})
    (tmp_path / "wstate.json").unlink()              # forget the last trip
    res = asyncio.run(verify(spec, None))            # now plan-assigned → not fresh
    assert res.met is False and "no unassigned route" in res.reason


def test_idle_capital_verifier_end_to_end(pkg, reg, tmp_path, monkeypatch):
    # Drives the REGISTERED verifier (the v2.4.2 lesson: glue bugs live between the pure
    # predicate and the wiring): the quiet clock starts on the first over-floor sighting,
    # trips after the lookback, resets when a deployment is stamped (the ladder / gate
    # rung's ground truth), and clears when credits dip below the floor.
    import importlib
    import time as _time

    watches = importlib.import_module(f"{pkg.__name__}.watches")
    client = importlib.import_module(f"{pkg.__name__}.client")
    monkeypatch.setattr(watches, "_state_path", lambda: tmp_path / "state.json")
    verify = reg.verifiers["spacetraders:idle_capital"]
    spec = {"args": {"lookback_s": 5400.0, "floor": 625_000}}

    monkeypatch.setattr(client, "call", _fake_call({"GET /my/agent": {"credits": 2_400_000}}))
    res = asyncio.run(verify(spec, None))            # absent state: clock starts, no trip
    assert res.met is False
    assert watches.load_state()["capital_over_floor_since"] > 0

    watches.save_state({"capital_over_floor_since": _time.time() - 7_200})
    res = asyncio.run(verify(spec, None))            # the 2.4M incident: hours idle
    assert res.met is True and "no deployment" in res.reason

    watches.stamp_deployment()                       # a buy/delivery lands → quiet again
    res = asyncio.run(verify(spec, None))
    assert res.met is False

    monkeypatch.setattr(client, "call", _fake_call({"GET /my/agent": {"credits": 100_000}}))
    res = asyncio.run(verify(spec, None))            # below the floor: clock cleared
    assert res.met is False
    assert "capital_over_floor_since" not in watches.load_state()


def test_idle_capital_banking_toward_the_gate_stays_quiet(pkg, reg, tmp_path, monkeypatch):
    # The deliberate-saving shape: the home gate is UNDER CONSTRUCTION and credits sit
    # between idle_capital_floor and gate_buffer — that cash is queued for the gate
    # rung (which spends it the moment it clears the buffer), so the effective floor
    # rises to gate_buffer (watches.idle_floor) and the watch stays quiet EVEN with a
    # stale over-floor clock. Above gate_buffer the exception ends: idle is idle.
    import importlib
    import time as _time

    watches = importlib.import_module(f"{pkg.__name__}.watches")
    client = importlib.import_module(f"{pkg.__name__}.client")
    monkeypatch.setattr(watches, "_state_path", lambda: tmp_path / "state.json")
    verify = reg.verifiers["spacetraders:idle_capital"]
    spec = {"args": {"lookback_s": 5400.0, "floor": 625_000}}
    building = {
        "GET /my/agent": {"credits": 900_000},
        "GET /my/ships": [{"nav": {"systemSymbol": "X1-TEST"}}],
        "GET /systems/X1-TEST/waypoints": [
            {"symbol": "X1-TEST-I59", "type": "JUMP_GATE", "isUnderConstruction": True}],
    }
    monkeypatch.setattr(client, "call", _fake_call(building))
    watches.save_state({"capital_over_floor_since": _time.time() - 7_200})  # would trip at 625k
    res = asyncio.run(verify(spec, None))
    assert res.met is False and "banking" in res.reason
    assert "capital_over_floor_since" not in watches.load_state()   # under the raised floor ⇒ clock clears

    # Over gate_buffer the exception ENDS — 2.4M sitting idle trips even while the
    # gate builds (that's gate supply stalled: exactly what needs waking).
    monkeypatch.setattr(client, "call",
                        _fake_call({**building, "GET /my/agent": {"credits": 2_400_000}}))
    watches.save_state({"capital_over_floor_since": _time.time() - 7_200})
    res = asyncio.run(verify(spec, None))
    assert res.met is True

    # An unreadable gate FAILS OPEN to the base floor (silence is the failure mode
    # this tripwire exists to kill): waypoints unreadable → still trips at 900k.
    monkeypatch.setattr(client, "call", _fake_call({
        "GET /my/agent": {"credits": 900_000},
        "GET /my/ships": [{"nav": {"systemSymbol": "X1-TEST"}}]}))
    watches.save_state({"capital_over_floor_since": _time.time() - 7_200})
    res = asyncio.run(verify(spec, None))
    assert res.met is True

    # ...but a transient API flake WITH a persisted gate sighting (the fleet's
    # flake-proof re-entry memory, same state file) keeps the banking exception
    # alive: the last CONFIRMED read saw the gate building, so 900k is still
    # deliberate saving — one 429 burst must not page the agent about banked cash.
    monkeypatch.setattr(client, "call", _fake_call({
        "GET /my/agent": {"credits": 900_000},
        "GET /my/ships": [{"nav": {"systemSymbol": "X1-TEST"}}],
        "GET /systems/X1-TEST/waypoints": client.SpaceTradersError("429 storm")}))
    watches.save_state({"capital_over_floor_since": _time.time() - 7_200,
                        "gate_wp_seen": "X1-TEST-I59"})
    res = asyncio.run(verify(spec, None))
    assert res.met is False and "banking" in res.reason


def test_capital_deployment_knobs_registered(pkg):
    # Presence, not exact values — persisted local tunes may shadow the defaults, and
    # that's the knob system working as designed.
    import importlib

    knobs = importlib.import_module(f"{pkg.__name__}.knobs")
    vals = knobs.KNOBS.values()
    assert "gate_buffer" in vals and "idle_capital_floor" in vals
