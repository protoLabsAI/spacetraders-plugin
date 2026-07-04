"""Capital deployment (v2.5, fleet.py — host-only via testkit).

The live wedge: at ≥1.5M credits the reinvest elif chain picked the affordable
HEAVY_FREIGHTER rung, no X1-FX92 yard sells one, the buy skipped, and control never
fell through to the light-hauler rung — reinvest bought NOTHING every window while
the treasury crossed 2.4M. These prove the fixes: the ladder falls through an
affordable-but-unsold rung the SAME window (yard stock scanned ONCE per pass —
counting-mock yards), the gate-supply job respects the spend floors
(max(reserve_floor, buy_buffer/2) + max_spend_frac via gate_spend_budget), skips a
missing-source good cleanly (logged once, never a wedge), stamps ``last_deployment``
+ emits ``construction_supplied`` on a delivery, and the dispatch cap gives gate duty
at most ONE hauler per window — never the contract lead. Rate-budget discipline:
sources resolve from the CACHED price map first (zero live sweeps on a hit) and are
memoized per window either way. Restart resilience: materials a cut window left in
the hold are delivered FIRST — before the budget gate or a shopping leg could dump
paid-for cargo.

Blocker round (post-review hardening), each red on the pre-fix code:
  * dispatch is CARRIER-FIRST (a spare holding gate materials re-enters gate duty
    regardless of the treasury or of traders[-1] shifting after a reinvest buy) and
    arms from LIVE credits — proven at the autopilot level, not just the helpers
    (the v2.4.2 glue lesson);
  * a stale price-map source falls to the NEXT candidate / the one-per-window live
    sweep instead of a silent false 'no in-system source' verdict;
  * a drafted hauler's trade tail is HELD, never _dump_except'ed (sell-guard
    doctrine), and a full hold hands the window back;
  * deliberate deployment steps the st-drawdown high-water mark down
    (watches.reconcile_deployment) so the rung's licensed spending never trips the
    loss alarm.

Blocker round 2 (confirmed on PR #43), each red on the pre-fix code:
  * the ship-purchase receipt field is ``price`` (ShipyardTransaction), not
    ``totalPrice`` — the mark steps by the REAL price, not the _SHIP_COST book row;
  * PROVENANCE: a hauler's own plan-route good is trade capital even when the gate
    lists it — never drafted as a carrier for it, never delivered by the carry leg,
    never shopped on that hull (carrier/job/autopilot levels);
  * the gate sighting (waypoint + material list) persists on DISK: one flaky
    waypoints GET — or a restart plus a flaky read — can no longer skip the carrier
    check and hand a loaded hauler to a trade loop's _dump_except. A stale sighting
    protects cargo only; it never arms NEW spending, and a finished gate clears it.

Blocker round 3 (confirmed on PR #43), each red on the pre-fix code:
  * PROVENANCE IS STAMPED AT BUY TIME (persisted gate_cargo, epoch-scoped like the
    sighting): the plan route can't vouch for a plan-LESS hauler's dynamic trade buys
    (route: None — _trade_loop never writes the plan) or a swapped route's unsold
    tail — both were drafted treasury-blind and their paid cargo donated at zero
    revenue. Only stamped units are drafted/delivered; delivery consumes the stamp;
    an unstamped same-symbol tail rides untouched even while shopping the same good;
  * UNKNOWN ≠ UNSOLD: a flaked per-yard shipyard GET can't prove a rung unsold, so
    the ladder holds the pass instead of falling through and buying the wrong hull;
  * the gate floor holds under FLEET CONCURRENCY: the budget re-derives from live
    credits after the travel leg and rides into _buy as a hard per-chunk floor —
    a concurrent trade buy mid-flight or mid-chunks can no longer drag the shared
    treasury below max(reserve_floor, buy_buffer/2);
  * the MANUAL tools (st_buy_ship / st_supply_construction) stamp last_deployment
    and reconcile the drawdown mark — st-idle-capital's own playbook says 'buy a
    ship / supply the gate', and following it manually used to leave the watch
    re-tripping on evidence that was factually false.
"""

from __future__ import annotations

import asyncio
import importlib
from pathlib import Path

import pytest

testkit = pytest.importorskip("graph.plugins.testkit")
ROOT = Path(__file__).resolve().parent

SHIP = "PROTOTRADER-9"
SYSTEM = "X1-FX92"
YARD = "X1-FX92-YD"
GATE = "X1-FX92-I59"
SRC = "X1-FX92-B7"


@pytest.fixture(scope="module")
def mods():
    pkg = testkit.load_plugin(ROOT, "spacetraders")
    fleet = importlib.import_module(f"{pkg.__name__}.fleet")
    client = importlib.import_module(f"{pkg.__name__}.client")
    prices = importlib.import_module(f"{pkg.__name__}.prices")
    watches = importlib.import_module(f"{pkg.__name__}.watches")
    return fleet, client, prices, watches


class _K:
    """KNOBS stand-in — deterministic values (the real singleton may carry persisted
    local tunes, and these tests assert exact budget math)."""

    VALS = {"max_ships": 8, "reserve_floor": 25_000, "probe_buffer": 150_000,
            "heavy_buffer": 1_500_000, "buy_buffer": 600_000, "map_target": 8,
            "max_probes": 5, "max_spend_frac": 0.5, "gate_buffer": 1_000_000}

    def __init__(self, **over):
        self.vals = {**self.VALS, **over}

    def get(self, name):
        return self.vals.get(name)


def _hull(sym: str, fuel_cap: int) -> dict:
    return {"symbol": sym, "fuel": {"capacity": fuel_cap}}


# ── the availability-aware reinvest ladder ──────────────────────────────────────────


class FakeYards:
    """Counting-mock shipyards: every yard scan and shipyard read is tallied, so a
    regression back to per-rung re-scanning (or to the elif wedge) shows up as counts,
    not just outcomes. ``yards`` (``{yard_symbol: [types] | Exception}``) models a
    multi-yard system where a per-yard read can flake — the unknown-≠-unsold tests;
    default is the original single yard selling ``types``."""

    def __init__(self, types: list = (), credits: int = 2_400_000,
                 receipt: int | None = None, yards: dict | None = None):
        self.types = list(types)
        self.credits = credits
        self.receipt = receipt   # ShipyardTransaction ``price`` on the buy response
        #                          (None = a yard that returns no receipt at all)
        self.yards = yards
        self.calls: list = []
        self.purchases: list = []
        self.yard_scans = 0
        self.shipyard_gets = 0

    async def call(self, method, path, **kw):
        self.calls.append((method, path))
        if len(self.calls) > 100:
            raise RuntimeError("unbounded API loop — the ladder regressed")
        if path == "/my/agent":
            return {"credits": self.credits}
        if method == "GET" and path.endswith("/waypoints") \
                and (kw.get("params") or {}).get("traits") == "SHIPYARD":
            self.yard_scans += 1
            if self.yards is not None:
                return [{"symbol": y} for y in self.yards]
            return [{"symbol": YARD}]
        if path.endswith("/shipyard"):
            self.shipyard_gets += 1
            types = self.types
            if self.yards is not None:
                types = self.yards[path.split("/")[-2]]
                if isinstance(types, Exception):
                    raise types
            return {"shipTypes": [{"type": t} for t in types]}
        if method == "POST" and path == "/my/ships":
            self.purchases.append(kw["json"]["shipType"])
            out = {"ship": {"symbol": "NEW-1"}}
            if self.receipt is not None:
                # The live API's receipt shape: a ShipyardTransaction — the amount
                # field is ``price`` (no totalPrice; that's market transactions).
                out["transaction"] = {"shipSymbol": "NEW-1",
                                      "shipType": kw["json"]["shipType"],
                                      "waypointSymbol": kw["json"]["waypointSymbol"],
                                      "price": self.receipt}
            return out
        return {}


def _wire_ladder(fleet, prices, watches, monkeypatch, game, tmp_path):
    monkeypatch.setattr(fleet.C, "call", game.call)
    monkeypatch.setattr(fleet, "KNOBS", _K())
    monkeypatch.setattr(prices, "stats", lambda system: {"markets": 20})  # map covered
    monkeypatch.setattr(watches, "_state_path", lambda: tmp_path / "wstate.json")

    async def travel(sym, dest, *, max_hops=12, log=None):
        return True
    monkeypatch.setattr(fleet, "travel_to", travel)


FLEET_4 = [_hull("P-1", 0), _hull("H-1", 600), _hull("H-2", 600), _hull("H-3", 600)]


def test_ladder_falls_through_an_unsold_rung_the_same_window(mods, monkeypatch, tmp_path):
    # The live wedge shape: heavy freighter affordable but NOT sold in-system → the
    # light-hauler rung must still buy THIS window (the elif chain never got here).
    fleet, _, prices, watches = mods
    game = FakeYards(types=["SHIP_PROBE", "SHIP_LIGHT_HAULER"])
    _wire_ladder(fleet, prices, watches, monkeypatch, game, tmp_path)

    asyncio.run(fleet._maybe_reinvest(list(FLEET_4), SYSTEM))

    assert game.purchases == ["SHIP_LIGHT_HAULER"]
    # yard stock scanned ONCE for the whole pass — the fall-through must not re-walk yards
    assert game.yard_scans == 1 and game.shipyard_gets == 1
    # the buy stamped the deployment clock (st-idle-capital's ground truth)
    assert watches.load_state()["last_deployment"] > 0


def test_ladder_still_prefers_the_heavy_rung_when_it_is_sold(mods, monkeypatch, tmp_path):
    fleet, _, prices, watches = mods
    game = FakeYards(types=["SHIP_PROBE", "SHIP_LIGHT_HAULER", "SHIP_HEAVY_FREIGHTER"])
    _wire_ladder(fleet, prices, watches, monkeypatch, game, tmp_path)

    asyncio.run(fleet._maybe_reinvest(list(FLEET_4), SYSTEM))

    assert game.purchases == ["SHIP_HEAVY_FREIGHTER"]


def test_ladder_ends_cleanly_when_no_rung_is_sold(mods, monkeypatch, tmp_path):
    fleet, _, prices, watches = mods
    game = FakeYards(types=[])
    _wire_ladder(fleet, prices, watches, monkeypatch, game, tmp_path)

    asyncio.run(fleet._maybe_reinvest(list(FLEET_4), SYSTEM))

    assert game.purchases == []
    assert game.yard_scans == 1          # one scan serves every falling rung


def test_ladder_respects_max_ships_before_any_api_call(mods, monkeypatch, tmp_path):
    fleet, _, prices, watches = mods
    game = FakeYards(types=["SHIP_LIGHT_HAULER"])
    _wire_ladder(fleet, prices, watches, monkeypatch, game, tmp_path)

    ships = [_hull(f"S-{i}", 600) for i in range(8)]     # at the cap
    asyncio.run(fleet._maybe_reinvest(ships, SYSTEM))

    assert game.calls == [] and game.purchases == []


def test_ladder_holds_the_pass_when_a_yard_read_flakes_and_the_rung_is_absent(mods,
                                                                              monkeypatch,
                                                                              tmp_path):
    # UNKNOWN ≠ unsold: yard A's shipyard GET 429-exhausts (the live norm) while yard
    # B sells only the lower rungs. The heavy rung is affordable and ABSENT from the
    # incomplete scan — pre-fix the fall-through read that as 'not sold in-system'
    # and bought a 450k light hauler the SAME window, converting one flake into an
    # irreversible wrong-rung purchase while the fleet was deliberately banking for
    # the range-unlocking heavy (the old elif chain safely skipped and retried).
    fleet, client, prices, watches = mods
    game = FakeYards(credits=2_000_000,
                     yards={"X1-FX92-YA": client.SpaceTradersError("429 storm"),
                            "X1-FX92-YB": ["SHIP_PROBE", "SHIP_LIGHT_HAULER"]})
    _wire_ladder(fleet, prices, watches, monkeypatch, game, tmp_path)
    logs: list = []

    asyncio.run(fleet._maybe_reinvest(list(FLEET_4), SYSTEM, log=logs.append))

    assert game.purchases == []                # no buy on an unproven absence
    assert any("yard scan incomplete" in ln for ln in logs)   # the hold is SAID


def test_ladder_still_buys_a_rung_a_readable_yard_proves(mods, monkeypatch, tmp_path):
    # Positive evidence stands on its own: a flaked yard elsewhere doesn't matter
    # when a READ yard proves the rung IS sold — the flake only blocks fall-THROUGH.
    fleet, client, prices, watches = mods
    game = FakeYards(credits=2_000_000,
                     yards={"X1-FX92-YA": client.SpaceTradersError("429 storm"),
                            "X1-FX92-YB": ["SHIP_HEAVY_FREIGHTER"]})
    _wire_ladder(fleet, prices, watches, monkeypatch, game, tmp_path)

    asyncio.run(fleet._maybe_reinvest(list(FLEET_4), SYSTEM))

    assert game.purchases == ["SHIP_HEAVY_FREIGHTER"]


# ── the gate-supply rung ────────────────────────────────────────────────────────────


class FakeGateGame:
    """Stateful gate-supply stand-in: purchases mutate cargo + credits, deliveries are
    recorded, and a hard call budget turns any wedge regression into a failure."""

    def __init__(self, *, credits: int, price: int, materials: list, cap: int = 40,
                 dead: tuple = ()):
        self.wp = "X1-FX92-A1"
        self.credits = credits
        self.price = price
        self.materials = materials
        self.cap = cap
        self.dead = set(dead)   # markets whose LIVE listings no longer carry the good
        #                         (the stale price-map row's ground truth)
        self.cargo: dict = {}
        self.calls: list = []
        self.purchases: list = []
        self.supplies: list = []

    def ship(self):
        inv = [{"symbol": g, "units": u} for g, u in self.cargo.items() if u > 0]
        return {"symbol": SHIP,
                "nav": {"status": "IN_ORBIT", "waypointSymbol": self.wp,
                        "systemSymbol": SYSTEM},
                "cargo": {"capacity": self.cap, "units": sum(self.cargo.values()),
                          "inventory": inv},
                "fuel": {"capacity": 600, "current": 600}}

    async def call(self, method, path, **kw):
        self.calls.append((method, path))
        if len(self.calls) > 200:
            raise RuntimeError("unbounded API loop — the gate job regressed")
        if path == "/my/agent":
            return {"credits": self.credits}
        if method == "GET" and path.endswith("/construction"):
            return {"materials": self.materials, "isComplete": False}
        if path.endswith(("/dock", "/orbit")):
            return {}
        if path.endswith("/market"):
            if path.split("/")[-2] in self.dead:
                return {"tradeGoods": [], "imports": [], "exports": [], "exchange": []}
            return {"tradeGoods": [{"symbol": "FAB_MATS", "purchasePrice": self.price,
                                    "sellPrice": self.price - 50, "tradeVolume": 60}],
                    "imports": [], "exports": [{"symbol": "FAB_MATS"}], "exchange": []}
        if path.endswith("/purchase"):
            good, units = kw["json"]["symbol"], kw["json"]["units"]
            self.credits -= units * self.price
            self.cargo[good] = self.cargo.get(good, 0) + units
            self.purchases.append((good, units))
            return {"transaction": {"units": units, "pricePerUnit": self.price,
                                    "totalPrice": units * self.price}}
        if path.endswith("/construction/supply"):
            good, units = kw["json"]["tradeSymbol"], kw["json"]["units"]
            self.supplies.append((good, units))
            self.cargo[good] = self.cargo.get(good, 0) - units
            return {"construction": {"materials": self.materials}}
        if path.startswith("/my/ships/") and method == "GET":
            return self.ship()
        return {}


def _wire_gate(fleet, prices, watches, monkeypatch, game, tmp_path, *, sources: dict,
               clock=(0.0, 100.0), price_map=()):
    """sources: good → in-system seller list the T._good_markets seam returns; every
    LIVE sweep is recorded on ``game.scans`` (the once-per-window + zero-on-cache-hit
    asserts read it). price_map: what the cached price store already knows — the
    job's FIRST source lookup (empty by default so tests of the sweep path stay
    blind-cache). Returns the plan module (state at tmp_path) so provenance tests can
    seed the ship's route."""
    plan = importlib.import_module(fleet.__name__.rsplit(".", 1)[0] + ".plan")
    monkeypatch.setattr(fleet.C, "call", game.call)
    monkeypatch.setattr(fleet, "KNOBS", _K())
    monkeypatch.setattr(watches, "_state_path", lambda: tmp_path / "wstate.json")
    monkeypatch.setattr(plan, "_state_path", lambda: tmp_path / "plan.json")
    monkeypatch.setattr(prices, "price_map", lambda system, max_age=3600.0: list(price_map))
    game.scans = []

    async def travel(sym, dest, *, max_hops=12, log=None):
        game.wp = dest
        return True

    async def good_markets(system, good):
        game.scans.append(good)
        return list(sources.get(good, [])), []

    it = iter(clock)
    monkeypatch.setattr(fleet, "travel_to", travel)
    monkeypatch.setattr(fleet, "_now", lambda: next(it, clock[-1]))
    monkeypatch.setattr(fleet.T, "_good_markets", good_markets)
    return plan


def test_gate_supply_respects_the_spend_floors(mods, monkeypatch, tmp_path):
    # credits 1.05M, floor max(25k, 600k/2)=300k, frac 0.5 → budget 525k; at 20k/unit
    # that's 26 units — NOT the 40-unit hold or the 1,280-unit gap.
    fleet, _, prices, watches = mods
    game = FakeGateGame(credits=1_050_000, price=20_000,
                        materials=[{"tradeSymbol": "FAB_MATS",
                                    "required": 1280, "fulfilled": 0}])
    _wire_gate(fleet, prices, watches, monkeypatch, game, tmp_path,
               sources={"FAB_MATS": [SRC]}, clock=(0.0, 100.0))
    emitted = []
    monkeypatch.setattr(fleet.E, "emit", lambda ev, data=None: emitted.append((ev, data)) or True)

    res = asyncio.run(fleet.job_gate_supply(SHIP, GATE, deadline=50.0))

    assert game.supplies == [("FAB_MATS", 26)]
    assert sum(u for _, u in game.purchases) == 26
    assert game.credits >= 300_000                     # never below max(reserve, buy_buffer/2)
    assert "1 gate-supply run" in res
    # the bus + the idle-capital ground truth both saw the deployment
    assert ("construction_supplied",
            {"ship": SHIP, "good": "FAB_MATS", "units": 26, "site": GATE}) in emitted
    assert watches.load_state()["last_deployment"] > 0


def test_gate_supply_ends_cleanly_when_nothing_is_sourceable(mods, monkeypatch, tmp_path):
    # ADVANCED_CIRCUITRY has no in-system seller and it's the only gap: no buy, no
    # wedge — the job ends with a clear reason instead of spinning to deadline.
    fleet, _, prices, watches = mods
    game = FakeGateGame(credits=2_400_000, price=20_000,
                        materials=[{"tradeSymbol": "ADVANCED_CIRCUITRY",
                                    "required": 400, "fulfilled": 0}])
    _wire_gate(fleet, prices, watches, monkeypatch, game, tmp_path,
               sources={}, clock=(0.0, 1.0, 2.0, 100.0))
    logs: list = []

    res = asyncio.run(fleet.job_gate_supply(SHIP, GATE, deadline=50.0, log=logs.append))

    assert game.purchases == [] and game.supplies == []
    assert "no in-system source" in res and "ADVANCED_CIRCUITRY" in res
    assert game.scans == ["ADVANCED_CIRCUITRY"]        # one scan proved it, then bail


def test_gate_supply_missing_source_is_logged_once_and_skipped_across_rounds(mods,
                                                                             monkeypatch,
                                                                             tmp_path):
    # Mixed gaps across TWO rounds: the unsourceable good is scanned + logged exactly
    # once for the window (the no_source cache), and the sourceable one keeps flowing
    # off ONE live sweep (the window memo) — a per-round rescan regression shows here.
    fleet, _, prices, watches = mods
    game = FakeGateGame(credits=2_400_000, price=20_000,
                        materials=[{"tradeSymbol": "ADVANCED_CIRCUITRY",
                                    "required": 400, "fulfilled": 0},
                                   {"tradeSymbol": "FAB_MATS",
                                    "required": 1280, "fulfilled": 0}])
    _wire_gate(fleet, prices, watches, monkeypatch, game, tmp_path,
               sources={"FAB_MATS": [SRC]}, clock=(0.0, 1.0, 100.0))
    logs: list = []

    asyncio.run(fleet.job_gate_supply(SHIP, GATE, deadline=50.0, log=logs.append))

    assert [g for g, _ in game.supplies] == ["FAB_MATS", "FAB_MATS"]   # two rounds ran
    assert game.scans == ["ADVANCED_CIRCUITRY", "FAB_MATS"]   # one sweep each, ever
    assert sum("ADVANCED_CIRCUITRY" in ln for ln in logs) == 1           # logged once


def test_gate_supply_holds_below_the_gate_buffer(mods, monkeypatch, tmp_path):
    # Under gate_buffer the budget is 0 — gate supply is a SURPLUS behavior and must
    # hand the window back without buying anything.
    fleet, _, prices, watches = mods
    game = FakeGateGame(credits=900_000, price=20_000,
                        materials=[{"tradeSymbol": "FAB_MATS",
                                    "required": 1280, "fulfilled": 0}])
    _wire_gate(fleet, prices, watches, monkeypatch, game, tmp_path,
               sources={"FAB_MATS": [SRC]}, clock=(0.0, 100.0))

    res = asyncio.run(fleet.job_gate_supply(SHIP, GATE, deadline=50.0))

    assert game.purchases == [] and game.supplies == []
    assert "holding" in res


def test_gate_supply_sources_from_the_cached_price_map_without_a_live_sweep(mods,
                                                                            monkeypatch,
                                                                            tmp_path):
    # Rate-budget discipline: when the probes' recorded market visits already know a
    # seller (an EXPORT row in the price map), the job must buy off THAT — zero
    # _good_markets sweeps (a GET per marketplace, the burstiest pattern on the
    # fleet's one shared rate budget).
    fleet, _, prices, watches = mods
    game = FakeGateGame(credits=1_050_000, price=20_000,
                        materials=[{"tradeSymbol": "FAB_MATS",
                                    "required": 1280, "fulfilled": 0}])
    _wire_gate(fleet, prices, watches, monkeypatch, game, tmp_path,
               sources={}, clock=(0.0, 100.0),
               price_map=[{"waypointSymbol": SRC,
                           "tradeGoods": [{"symbol": "FAB_MATS", "type": "EXPORT"}]}])

    res = asyncio.run(fleet.job_gate_supply(SHIP, GATE, deadline=50.0))

    assert game.supplies == [("FAB_MATS", 26)]
    assert game.scans == []                    # the cache answered — no live sweep at all
    assert "1 gate-supply run" in res


def test_gate_supply_delivers_leftover_cargo_before_shopping(mods, monkeypatch, tmp_path):
    # Restart resilience: a cut window (or a failed gate leg) leaves BOUGHT materials
    # in the hold. The next run must deliver them FIRST — even under gate_buffer where
    # the budget gate holds all shopping — and must NEVER dump/sell them at a source
    # (the money is already spent; delivery is the only non-lossy move).
    fleet, _, prices, watches = mods
    game = FakeGateGame(credits=900_000, price=20_000,
                        materials=[{"tradeSymbol": "FAB_MATS",
                                    "required": 1280, "fulfilled": 0}])
    game.cargo["FAB_MATS"] = 12                # the prior window's stranded purchase
    _wire_gate(fleet, prices, watches, monkeypatch, game, tmp_path,
               sources={}, clock=(0.0, 100.0))
    fleet._stamp_gate_cargo(SHIP, "FAB_MATS", 12)   # ...which stamped it at buy time

    res = asyncio.run(fleet.job_gate_supply(SHIP, GATE, deadline=50.0))

    assert game.supplies == [("FAB_MATS", 12)]
    assert game.purchases == [] and game.scans == []
    assert not any(p.endswith(("/sell", "/jettison")) for _, p in game.calls)
    assert "1 gate-supply run" in res
    assert watches.load_state()["last_deployment"] > 0    # a delivery IS a deployment
    # the delivery CONSUMED the stamp — residue provenance must not outlive its cargo
    assert not fleet._stamped_gate_cargo(SHIP)


# ── stale-source recovery (the false 'no in-system source' wedge) ──────────────────

DEAD = "X1-FX92-A9"   # a stale price-map row's waypoint — the good left its listings


def test_gate_supply_falls_to_the_next_cached_source_when_one_goes_stale(mods, monkeypatch,
                                                                          tmp_path):
    # The live shape: a 50-minute-old map row says DEAD exports FAB_MATS (record_market
    # only upserts goods PRESENT in a new read, so a delisted good's row survives until
    # age-out) while a perfectly good seller sits one entry later in the SAME cache.
    # The old code took sources[good][0] only, failed the price read at DEAD, silently
    # marked the good no_source and reported a FALSE 'no in-system source' every window
    # until the row aged out (≤1h) — the hauler idling all the while.
    fleet, _, prices, watches = mods
    game = FakeGateGame(credits=1_050_000, price=20_000, dead=(DEAD,),
                        materials=[{"tradeSymbol": "FAB_MATS",
                                    "required": 1280, "fulfilled": 0}])
    _wire_gate(fleet, prices, watches, monkeypatch, game, tmp_path,
               sources={}, clock=(0.0, 1.0, 100.0),
               price_map=[{"waypointSymbol": DEAD,
                           "tradeGoods": [{"symbol": "FAB_MATS", "type": "EXPORT"}]},
                          {"waypointSymbol": SRC,
                           "tradeGoods": [{"symbol": "FAB_MATS", "type": "EXPORT"}]}])
    logs: list = []

    res = asyncio.run(fleet.job_gate_supply(SHIP, GATE, deadline=50.0, log=logs.append))

    assert game.supplies == [("FAB_MATS", 26)]
    assert game.scans == []                    # the cache's second row answered — no sweep
    assert any("no live price" in ln and DEAD in ln for ln in logs)   # the drop is SAID
    assert "no in-system source" not in res


def test_gate_supply_live_sweep_rescues_a_fully_stale_cache(mods, monkeypatch, tmp_path):
    # Every cached seller failed its live price read → the good still gets its ONE live
    # _good_markets sweep this window (the old `good not in sources` gate permanently
    # precluded it after any cache hit), and the sweep's fresh answer flows.
    fleet, _, prices, watches = mods
    game = FakeGateGame(credits=1_050_000, price=20_000, dead=(DEAD,),
                        materials=[{"tradeSymbol": "FAB_MATS",
                                    "required": 1280, "fulfilled": 0}])
    _wire_gate(fleet, prices, watches, monkeypatch, game, tmp_path,
               sources={"FAB_MATS": [SRC]}, clock=(0.0, 1.0, 100.0),
               price_map=[{"waypointSymbol": DEAD,
                           "tradeGoods": [{"symbol": "FAB_MATS", "type": "EXPORT"}]}])

    res = asyncio.run(fleet.job_gate_supply(SHIP, GATE, deadline=50.0))

    assert game.scans == ["FAB_MATS"]          # exactly one sweep, only after the cache died
    assert game.supplies == [("FAB_MATS", 26)]
    assert "1 gate-supply run" in res


def test_gate_supply_price_fail_everywhere_is_logged_not_silent(mods, monkeypatch, tmp_path):
    # The old not-price path put the good straight into no_source with NO log at all —
    # feeding the exact false diagnosis the st-idle-capital run_prompt tells the agent
    # to trust. Now the drop is narrated per source and the verdict logged once.
    fleet, _, prices, watches = mods
    game = FakeGateGame(credits=1_050_000, price=20_000, dead=(DEAD,),
                        materials=[{"tradeSymbol": "FAB_MATS",
                                    "required": 1280, "fulfilled": 0}])
    _wire_gate(fleet, prices, watches, monkeypatch, game, tmp_path,
               sources={}, clock=(0.0, 1.0, 100.0),
               price_map=[{"waypointSymbol": DEAD,
                           "tradeGoods": [{"symbol": "FAB_MATS", "type": "EXPORT"}]}])
    logs: list = []

    res = asyncio.run(fleet.job_gate_supply(SHIP, GATE, deadline=50.0, log=logs.append))

    assert game.supplies == [] and game.purchases == []
    assert "no in-system source" in res
    assert any("no live price" in ln and DEAD in ln for ln in logs)
    assert sum("skipping it this window" in ln for ln in logs) == 1
    assert any("no live price at any known source" in ln for ln in logs)


# ── the sell-guard doctrine on gate duty (no _dump_except of a trade tail) ──────────


def test_gate_shopping_holds_a_trade_tail_instead_of_dumping_it(mods, monkeypatch, tmp_path):
    # The drafted gate ship is a route hauler: windows are deadline-cut mid-route by
    # design, and the v2.4.x sell-guard deliberately HOLDS unsold cargo across windows
    # for its known buyer. The old shopping leg _dump_except'ed the tail at the source
    # market — paid cargo fire-sold at a non-sink bid or jettisoned. Now the tail rides
    # along: shopping fills only the free room, and the route sells it next window.
    fleet, _, prices, watches = mods
    game = FakeGateGame(credits=1_050_000, price=20_000,
                        materials=[{"tradeSymbol": "FAB_MATS",
                                    "required": 1280, "fulfilled": 0}])
    game.cargo["GOLD"] = 15                    # window N's cut sell leg, held for its sink
    _wire_gate(fleet, prices, watches, monkeypatch, game, tmp_path,
               sources={"FAB_MATS": [SRC]}, clock=(0.0, 100.0))

    res = asyncio.run(fleet.job_gate_supply(SHIP, GATE, deadline=50.0))

    assert game.supplies == [("FAB_MATS", 25)]   # room-capped: 40-unit hold − 15 held
    assert game.cargo["GOLD"] == 15              # the paid tail is untouched
    assert not any(p.endswith(("/sell", "/jettison")) for _, p in game.calls)
    assert "1 gate-supply run" in res


def test_gate_supply_hands_back_a_full_hold_of_trade_cargo_untouched(mods, monkeypatch,
                                                                     tmp_path):
    # A completely full hold of route cargo: gate shopping can't load a unit, and
    # dumping is banned — the window goes back to the ship's route, hold intact.
    fleet, _, prices, watches = mods
    game = FakeGateGame(credits=2_400_000, price=20_000,
                        materials=[{"tradeSymbol": "FAB_MATS",
                                    "required": 1280, "fulfilled": 0}])
    game.cargo["GOLD"] = 40                    # cap 40 — the sell-guard's held glut
    _wire_gate(fleet, prices, watches, monkeypatch, game, tmp_path,
               sources={"FAB_MATS": [SRC]}, clock=(0.0, 100.0))

    res = asyncio.run(fleet.job_gate_supply(SHIP, GATE, deadline=50.0))

    assert "hold full of trade cargo" in res
    assert game.cargo["GOLD"] == 40 and game.purchases == [] and game.supplies == []
    assert not any(p.endswith(("/sell", "/jettison")) for _, p in game.calls)


def test_gate_supply_never_donates_the_ships_own_route_cargo(mods, monkeypatch, tmp_path):
    # PROVENANCE: the engine manufactures this state itself — the gate rung's premise
    # (an in-system FAB_MATS exporter) is exactly what lets a FAB_MATS route rank and
    # be plan-assigned, and windows are deadline-cut after the buy leg by design. The
    # old carry branch couldn't tell that bought-not-yet-sold load from gate leftovers
    # and delivered it to the site at ZERO revenue (cost basis + the whole sell leg
    # forfeited, recorded as a healthy delivery). Now the hold is trade capital: the
    # carry leg skips it, and shopping never buys the route's own good on this hull
    # (the supply call sends EVERY held unit — a gate buy would blend with the tail
    # and donate both).
    fleet, _, prices, watches = mods
    game = FakeGateGame(credits=1_050_000, price=20_000,
                        materials=[{"tradeSymbol": "FAB_MATS",
                                    "required": 1280, "fulfilled": 0}])
    game.cargo["FAB_MATS"] = 15                # the ROUTE's cut-window load, not gate cargo
    plan = _wire_gate(fleet, prices, watches, monkeypatch, game, tmp_path,
                      sources={"FAB_MATS": [SRC]}, clock=(0.0, 100.0))
    plan.save({"ships": {SHIP: {"role": "trade",
                                "route": {"good": "FAB_MATS", "buy_at": SRC,
                                          "sell_at": "X1-FX92-C3"}}}})
    logs: list = []

    res = asyncio.run(fleet.job_gate_supply(SHIP, GATE, deadline=50.0, log=logs.append))

    assert game.supplies == [] and game.purchases == []
    assert game.cargo["FAB_MATS"] == 15            # the route still owns its load
    assert not any(p.endswith(("/sell", "/jettison")) for _, p in game.calls)
    assert "own route" in res and "provenance" in res
    assert sum("provenance guard" in ln for ln in logs) == 1   # said once, not spammed


def test_gate_supply_never_delivers_an_unstamped_trade_tail(mods, monkeypatch, tmp_path):
    # (blocker round 3, the demonstrated donation) A plan-less hauler's 26-unit
    # FAB_MATS trade tail rides into gate duty at 900k credits (below gate_buffer —
    # working capital, not surplus). The old carry leg matched it by symbol (own=None)
    # and delivered the paid-for load at zero revenue, recorded as a healthy
    # construction_supplied that ALSO quieted st-idle-capital. No stamp ⇒ no carry:
    # the budget gate holds, the hold rides back to its sell leg untouched.
    fleet, _, prices, watches = mods
    game = FakeGateGame(credits=900_000, price=20_000,
                        materials=[{"tradeSymbol": "FAB_MATS",
                                    "required": 1280, "fulfilled": 0}])
    game.cargo["FAB_MATS"] = 26                # trade capital, NOT a gate leftover
    plan = _wire_gate(fleet, prices, watches, monkeypatch, game, tmp_path,
                      sources={}, clock=(0.0, 100.0))
    plan.save({"ships": {SHIP: {"role": "trade", "route": None,
                                "station": None, "strikes": 0, "since": 0}}})

    res = asyncio.run(fleet.job_gate_supply(SHIP, GATE, deadline=50.0))

    assert game.supplies == [] and game.purchases == []
    assert game.cargo["FAB_MATS"] == 26            # the tail is intact for its sell leg
    assert not any(p.endswith(("/sell", "/jettison")) for _, p in game.calls)
    assert "holding" in res


def test_gate_shopping_delivers_only_the_stamped_buy_never_the_matching_tail(mods,
                                                                             monkeypatch,
                                                                             tmp_path):
    # Same tail, but the treasury is over the buffer so shopping RUNS — and the gate
    # needs the very good the tail carries. Shopping fills only the free room (14),
    # stamps what it bought, and delivery sends ONLY the stamped units: the 26-unit
    # trade tail stays aboard for its own sell leg instead of blending into the
    # supply call (which sends whatever unit count it's told — the old code told it
    # the whole hold).
    fleet, _, prices, watches = mods
    game = FakeGateGame(credits=1_050_000, price=20_000,
                        materials=[{"tradeSymbol": "FAB_MATS",
                                    "required": 1280, "fulfilled": 0}])
    game.cargo["FAB_MATS"] = 26                # a plan-less _trade_loop buy, unsold
    _wire_gate(fleet, prices, watches, monkeypatch, game, tmp_path,
               sources={"FAB_MATS": [SRC]}, clock=(0.0, 100.0))

    res = asyncio.run(fleet.job_gate_supply(SHIP, GATE, deadline=50.0))

    assert game.purchases == [("FAB_MATS", 14)]    # room-capped: 40-unit hold − 26 tail
    assert game.supplies == [("FAB_MATS", 14)]     # only the stamped buy shipped
    assert game.cargo["FAB_MATS"] == 26            # the tail is untouched
    assert not fleet._stamped_gate_cargo(SHIP)     # delivery consumed the stamp
    assert "1 gate-supply run" in res


# ── st-drawdown reconciliation (deployment is not a treasury crash) ─────────────────

# A gate spend lowers the st-drawdown treasury at TWO moments, because gate materials are
# EXPORT goods the metric values at their (lower) in-system SELL price S, not the
# purchasePrice P the fleet paid: the BUY drops the realizable treasury by units·(P − S) the
# instant credits become cargo the metric marks to S (S is often 0 — no in-system market
# buys the export), and the residual units·S drops only when construction CONSUMES the
# cargo. So the rung steps the mark in two parts — units·(P − S) at buy, units·S at delivery
# — each when that portion actually falls. A delivery-only step (the reverted shape) left the
# buy→deliver window unreconciled and false-tripped on the exact incident it exists for:
# engine down, capital parked in in-flight cargo the metric already marks to S. Both parts
# read S from the DURABLE 1-day window (the drawdown verifier's own window); P is the live
# purchase price, known at buy.


def _seed_src(sell=None):
    # The cached/durable price-map row for the gate source: an EXPORT of FAB_MATS at 20k. A
    # sellPrice is added only when given (that is S — what an in-system buyer would pay back).
    g = {"symbol": "FAB_MATS", "type": "EXPORT", "purchasePrice": 20_000}
    if sell is not None:
        g["sellPrice"] = sell
    return [{"waypointSymbol": SRC, "tradeGoods": [g]}]


def test_gate_buy_steps_only_the_export_spread_at_buy(mods, monkeypatch, tmp_path):
    # S>0: the source's in-system sell price is 3,000 (the export sells back cheaply). A buy
    # of 26 @ 20k that never reaches the gate steps the mark by ONLY the spread it lost
    # becoming cargo — 26·(20,000 − 3,000) = 442,000 — NOT the full spend and NOT zero. The
    # residual 26·3,000 stays realizable in the hold and steps only at consumption.
    fleet, _, prices, watches = mods
    game = FakeGateGame(credits=1_050_000, price=20_000,
                        materials=[{"tradeSymbol": "FAB_MATS", "required": 1280, "fulfilled": 0}])
    _wire_gate(fleet, prices, watches, monkeypatch, game, tmp_path, sources={},
               clock=(0.0, 100.0), price_map=_seed_src(sell=3_000))
    watches.save_state({"high_water": 1_200_000})

    async def travel_no_gate(sym, dest, *, max_hops=12, log=None):
        if dest == GATE:
            return False                 # the gate leg fails — bought, never consumed
        game.wp = dest
        return True
    monkeypatch.setattr(fleet, "travel_to", travel_no_gate)

    asyncio.run(fleet.job_gate_supply(SHIP, GATE, deadline=50.0))

    assert sum(u for _, u in game.purchases) == 26 and game.supplies == []
    assert watches.load_state()["high_water"] == 1_200_000 - 26 * (20_000 - 3_000)


def test_gate_buy_that_values_at_zero_steps_the_full_spend_at_buy(mods, monkeypatch, tmp_path):
    # The blocker's motivating shape: a gate export with NO in-system buyer (S=0) values the
    # bought cargo at 0, so the WHOLE spend drops the realizable treasury the instant the buy
    # lands — before any delivery. The mark MUST step here; a delivery-only reconcile would
    # leave this window (engine down, capital parked in cargo the metric marks to 0)
    # unreconciled and false-trip st-drawdown on the licensed spend.
    fleet, _, prices, watches = mods
    game = FakeGateGame(credits=1_050_000, price=20_000,
                        materials=[{"tradeSymbol": "FAB_MATS", "required": 1280, "fulfilled": 0}])
    _wire_gate(fleet, prices, watches, monkeypatch, game, tmp_path, sources={},
               clock=(0.0, 100.0), price_map=_seed_src())      # no sellPrice → S=0
    watches.save_state({"high_water": 1_200_000})

    async def travel_no_gate(sym, dest, *, max_hops=12, log=None):
        if dest == GATE:
            return False
        game.wp = dest
        return True
    monkeypatch.setattr(fleet, "travel_to", travel_no_gate)

    asyncio.run(fleet.job_gate_supply(SHIP, GATE, deadline=50.0))

    assert sum(u for _, u in game.purchases) == 26 and game.supplies == []
    stepped = watches.load_state()["high_water"]
    assert stepped == 1_200_000 - 26 * 20_000                 # 680k — full spend at buy
    # the step is exactly what keeps the buy→deliver window from false-tripping: credits are
    # now 530k and the cargo values at 0, so treasury == 530k. Against the STEPPED mark that
    # is safe; against the un-stepped 1.2M mark it would have cried wolf on the licensed spend.
    assert watches.drawdown(game.credits, stepped, 0.5)[0] is False
    assert watches.drawdown(game.credits, 1_200_000, 0.5)[0] is True


def test_gate_reconcile_totals_the_full_spend_across_buy_and_delivery(mods, monkeypatch,
                                                                      tmp_path):
    # S>0, buy AND deliver: the buy steps 26·(20k−3k)=442k and the delivery steps the residual
    # 26·3k=78k — together 26·20k=520k, the full licensed spend, so the mark lands at 680k and
    # the rung's own spending never reads as a crash.
    fleet, _, prices, watches = mods
    game = FakeGateGame(credits=1_050_000, price=20_000,
                        materials=[{"tradeSymbol": "FAB_MATS", "required": 1280, "fulfilled": 0}])
    _wire_gate(fleet, prices, watches, monkeypatch, game, tmp_path, sources={},
               clock=(0.0, 100.0), price_map=_seed_src(sell=3_000))
    watches.save_state({"high_water": 1_200_000})

    asyncio.run(fleet.job_gate_supply(SHIP, GATE, deadline=50.0))

    assert game.supplies == [("FAB_MATS", 26)]
    st = watches.load_state()
    assert st["high_water"] == 1_200_000 - 26 * 20_000        # spread at buy + residual at delivery
    assert watches.drawdown(game.credits, st["high_water"], 0.5)[0] is False
    # the unreconciled mark WOULD have cried wolf on this exact deliberate spend
    assert watches.drawdown(game.credits, 1_200_000, 0.5)[0] is True


def test_gate_reconcile_fires_even_when_the_fresh_price_window_is_empty(mods, monkeypatch,
                                                                        tmp_path):
    # A gate SOURCE is visited only for gate runs, so its price row is routinely >1h old. The
    # buy step reads the LIVE purchase price for P (known at buy) and the DURABLE window for S,
    # so a stale/empty ≤1h window can't under-reconcile it — the old delivery-only lookup read
    # price_map's 1h DEFAULT, found nothing, reconciled by 0, and the licensed spend
    # false-tripped. Here the ≤1h map is EMPTY; the source comes from the live sweep so buying
    # still works, and the mark still steps by the full 520k.
    fleet, _, prices, watches = mods
    game = FakeGateGame(credits=1_050_000, price=20_000,
                        materials=[{"tradeSymbol": "FAB_MATS", "required": 1280, "fulfilled": 0}])
    _wire_gate(fleet, prices, watches, monkeypatch, game, tmp_path,
               sources={"FAB_MATS": [SRC]}, clock=(0.0, 100.0))
    seeded = _seed_src()      # durable has purchasePrice only (no sellPrice → S=0)
    monkeypatch.setattr(prices, "price_map",
                        lambda system, max_age=3600.0: [] if max_age <= 3600 else list(seeded))
    watches.save_state({"high_water": 1_200_000})

    asyncio.run(fleet.job_gate_supply(SHIP, GATE, deadline=50.0))

    assert game.supplies == [("FAB_MATS", 26)]
    assert watches.load_state()["high_water"] == 1_200_000 - 26 * 20_000


def test_ship_buy_reconciles_the_drawdown_mark(mods, monkeypatch, tmp_path):
    # A hull purchase is deployment too — without reconciliation the same-window
    # ship-buy + gate-spend norm crosses the drawdown line even faster.
    fleet, _, prices, watches = mods
    game = FakeYards(types=["SHIP_PROBE", "SHIP_LIGHT_HAULER"])
    _wire_ladder(fleet, prices, watches, monkeypatch, game, tmp_path)
    watches.save_state({"high_water": 1_000_000})

    asyncio.run(fleet._maybe_reinvest(list(FLEET_4), SYSTEM))

    assert game.purchases == ["SHIP_LIGHT_HAULER"]
    # no receipt in the yard response → the book estimate steps the mark (v2.7 price
    # book: a light hauler's typical yard price is ~393k)
    assert watches.load_state()["high_water"] == 1_000_000 - 393_000


def test_ship_buy_reconciles_from_the_receipt_not_the_book_estimate(mods, monkeypatch,
                                                                    tmp_path):
    # The ShipyardTransaction receipt's amount field is ``price`` (st_buy_ship reads
    # this same endpoint's receipt as t['price']); ``totalPrice`` exists only on
    # MARKET transactions, so the old read left the receipt branch dead live and every
    # hull reconciled by the static _SHIP_COST row. Concrete failure: a hull priced
    # ABOVE the book row (yards fluctuate with supply) left the mark too high, and
    # st-drawdown fired on the exact deliberate buy the reconcile licenses — and kept
    # re-firing every re-arm, since the mark only ratchets UP.
    fleet, _, prices, watches = mods
    game = FakeYards(types=["SHIP_PROBE", "SHIP_LIGHT_HAULER"], receipt=520_000)
    _wire_ladder(fleet, prices, watches, monkeypatch, game, tmp_path)
    watches.save_state({"high_water": 1_000_000})

    asyncio.run(fleet._maybe_reinvest(list(FLEET_4), SYSTEM))

    assert game.purchases == ["SHIP_LIGHT_HAULER"]
    # the REAL price stepped the mark — not the 393k book estimate
    assert watches.load_state()["high_water"] == 1_000_000 - 520_000


# ── the gate floor under fleet concurrency (one shared treasury) ────────────────────


def test_gate_budget_is_recomputed_from_live_credits_after_the_travel_leg(mods,
                                                                          monkeypatch,
                                                                          tmp_path):
    # Round-start budget: 1.05M → 525k (26 units @ 20k). run_fleet runs every ship's
    # job concurrently on ONE treasury, and the travel leg takes minutes — a trade
    # hauler's own buy leg spends 400k mid-flight. Pre-fix the stale want (26)
    # chunk-bought through the guarantee: 650k − 520k = 130k, 170k BELOW the
    # documented max(reserve_floor, buy_buffer/2) floor. Re-deriving
    # gate_spend_budget from LIVE credits on arrival sees the surplus evaporated
    # (650k < gate_buffer) and HOLDS — gate supply is a surplus behavior, and new
    # spending under the buffer is refused everywhere else too.
    fleet, _, prices, watches = mods
    game = FakeGateGame(credits=1_050_000, price=20_000,
                        materials=[{"tradeSymbol": "FAB_MATS",
                                    "required": 1280, "fulfilled": 0}])
    _wire_gate(fleet, prices, watches, monkeypatch, game, tmp_path,
               sources={"FAB_MATS": [SRC]}, clock=(0.0, 100.0))

    async def travel(sym, dest, *, max_hops=12, log=None):
        if dest == SRC:
            game.credits -= 400_000        # the concurrent job_trade buy, mid-flight
        game.wp = dest
        return True
    monkeypatch.setattr(fleet, "travel_to", travel)

    res = asyncio.run(fleet.job_gate_supply(SHIP, GATE, deadline=50.0))

    assert game.purchases == [] and game.supplies == []
    assert game.credits == 650_000                 # floor trivially held: no spend at all
    assert "holding" in res


def test_gate_budget_shrinks_to_the_live_treasury_when_surplus_survives(mods,
                                                                        monkeypatch,
                                                                        tmp_path):
    # The drain leaves the surplus intact (1.4M − 200k = 1.2M > gate_buffer): the
    # round still buys, but sized to the LIVE treasury — max_spend_frac of 1.2M is
    # 600k → 30 units, not the 35 the round-start snapshot licensed (700k would be
    # 58% of the post-drain treasury: the working-capital doctrine violated).
    fleet, _, prices, watches = mods
    game = FakeGateGame(credits=1_400_000, price=20_000,
                        materials=[{"tradeSymbol": "FAB_MATS",
                                    "required": 1280, "fulfilled": 0}])
    _wire_gate(fleet, prices, watches, monkeypatch, game, tmp_path,
               sources={"FAB_MATS": [SRC]}, clock=(0.0, 100.0))

    async def travel(sym, dest, *, max_hops=12, log=None):
        if dest == SRC:
            game.credits -= 200_000        # a smaller concurrent buy, mid-flight
        game.wp = dest
        return True
    monkeypatch.setattr(fleet, "travel_to", travel)

    res = asyncio.run(fleet.job_gate_supply(SHIP, GATE, deadline=50.0))

    assert game.supplies == [("FAB_MATS", 30)]
    assert game.credits == 600_000                 # ≥ the 300k floor, frac respected
    assert "1 gate-supply run" in res


def test_gate_buy_floor_holds_against_concurrent_spend_between_chunks(mods, monkeypatch,
                                                                      tmp_path):
    # Even the re-derived budget is a snapshot: _buy chunks the purchase (≤20/trade)
    # and another ship can spend between chunks. The hard floor rides INTO _buy and
    # re-checks LIVE credits per chunk: after chunk one (20 u → 650k) a concurrent
    # 300k spend lands (→ 350k); chunk two must shrink to 2 units — not the 6 the
    # want still allows — keeping the treasury at/above the 300k floor.
    fleet, _, prices, watches = mods

    class Drain(FakeGateGame):
        async def call(self, method, path, **kw):
            out = await super().call(method, path, **kw)
            if path.endswith("/purchase") and len(self.purchases) == 1:
                self.credits -= 300_000    # the other hauler's buy, between chunks
            return out

    game = Drain(credits=1_050_000, price=20_000,
                 materials=[{"tradeSymbol": "FAB_MATS",
                             "required": 1280, "fulfilled": 0}])
    _wire_gate(fleet, prices, watches, monkeypatch, game, tmp_path,
               sources={"FAB_MATS": [SRC]}, clock=(0.0, 100.0))

    res = asyncio.run(fleet.job_gate_supply(SHIP, GATE, deadline=50.0))

    assert game.purchases == [("FAB_MATS", 20), ("FAB_MATS", 2)]
    assert game.credits == 310_000                 # floor held per chunk
    assert game.supplies == [("FAB_MATS", 22)]
    assert "1 gate-supply run" in res


# ── the one-hauler dispatch cap ─────────────────────────────────────────────────────


def test_gate_ship_is_one_spare_hauler_never_the_lead(mods):
    fleet, _, _, _ = mods
    traders = [{"symbol": "LEAD"}, {"symbol": "H-2"}, {"symbol": "H-3"}]
    assert fleet._gate_ship(traders, GATE, 2_400_000, 1_000_000) == "H-3"
    # a lone trader IS the contract lead — gate duty never takes it
    assert fleet._gate_ship([{"symbol": "LEAD"}], GATE, 2_400_000, 1_000_000) is None
    # below the buffer or with no building gate the rung stays dark
    assert fleet._gate_ship(traders, GATE, 900_000, 1_000_000) is None
    assert fleet._gate_ship(traders, None, 2_400_000, 1_000_000) is None


def _trader(sym: str, *, cap: int = 40, inventory: tuple = ()) -> dict:
    inv = [dict(i) for i in inventory]
    return {"symbol": sym, "fuel": {"capacity": 600}, "mounts": [],
            "nav": {"status": "IN_ORBIT", "waypointSymbol": "X1-FX92-A1",
                    "systemSymbol": SYSTEM},
            "cargo": {"capacity": cap, "units": sum(i["units"] for i in inv),
                      "inventory": inv}}


def test_gate_ship_skips_a_spare_with_a_full_hold(mods):
    # A full hold is trade cargo the sell-guard holds for its buyer — gate shopping
    # can't load a unit, and only the ship's route sells the hold. Pick the next spare.
    fleet, _, _, _ = mods
    full = _trader("H-3", inventory=({"symbol": "GOLD", "units": 40},))
    assert fleet._gate_ship([_trader("LEAD"), _trader("H-2"), full],
                            GATE, 2_400_000, 1_000_000) == "H-2"
    assert fleet._gate_ship([_trader("LEAD"), full], GATE, 2_400_000, 1_000_000) is None


# ── dispatch: carrier-first re-entry + live-credit arming ───────────────────────────


class FakeDispatchGame:
    """Stand-in for _gate_dispatch's three reads: the JUMP_GATE waypoint scan, the
    construction site (the carrier check), and the LIVE treasury. ``wp_error`` /
    ``site_error`` make either read flake (the exhausted-retry 429 norm);
    ``under_construction=False`` is a finished gate."""

    def __init__(self, *, credits: int, gaps: list, site_error: Exception | None = None,
                 wp_error: Exception | None = None, under_construction: bool = True):
        self.credits = credits
        self.gaps = list(gaps)
        self.site_error = site_error
        self.wp_error = wp_error
        self.under_construction = under_construction
        self.calls: list = []

    async def call(self, method, path, **kw):
        self.calls.append((method, path))
        if path == "/my/agent":
            return {"credits": self.credits}
        if method == "GET" and path.endswith("/waypoints"):
            if self.wp_error is not None:
                raise self.wp_error
            return [{"symbol": GATE, "type": "JUMP_GATE",
                     "isUnderConstruction": self.under_construction}]
        if path.endswith("/construction"):
            if self.site_error is not None:
                raise self.site_error
            return {"materials": self.gaps, "isComplete": False}
        return {}


GAP_FAB = {"tradeSymbol": "FAB_MATS", "required": 1280, "fulfilled": 0}
GAP_ACIRC = {"tradeSymbol": "ADVANCED_CIRCUITRY", "required": 400, "fulfilled": 0}


def _wire_dispatch(fleet, watches, monkeypatch, game, tmp_path):
    """Dispatch-level wiring: isolated watch state (the persisted gate sighting now
    lives there) + isolated plan state (the provenance guard reads the ship's route)
    + a cold module cache. Returns the plan module for route seeding."""
    plan = importlib.import_module(fleet.__name__.rsplit(".", 1)[0] + ".plan")
    monkeypatch.setattr(fleet.C, "call", game.call)
    monkeypatch.setattr(fleet, "KNOBS", _K())
    monkeypatch.setattr(watches, "_state_path", lambda: tmp_path / "wstate.json")
    monkeypatch.setattr(plan, "_state_path", lambda: tmp_path / "plan.json")
    fleet._GATE_GOODS_SEEN.clear()
    return plan


def test_gate_dispatch_is_carrier_first_and_arms_from_live_credits(mods, monkeypatch,
                                                                   tmp_path):
    fleet, _, _, watches = mods
    game = FakeDispatchGame(credits=650_000, gaps=[GAP_FAB])
    _wire_dispatch(fleet, watches, monkeypatch, game, tmp_path)

    # BELOW the buffer AND not traders[-1] (a reinvest buy shifted the tail onto a new
    # hull): the loaded spare still gets gate duty — job_gate_supply's leftover-first
    # delivery is the no-dump guarantee, and it only runs on RE-ENTRY. The old
    # start_credits >= gate_buffer arm gate handed exactly this ship to a trade loop
    # whose _dump_except sold the paid-for materials. (The cut window stamped the
    # cargo at buy time — the stamp IS what makes it a carrier.)
    fleet._stamp_gate_cargo("H-2", "FAB_MATS", 12)
    loaded = [_trader("LEAD"),
              _trader("H-2", inventory=({"symbol": "FAB_MATS", "units": 12},)),
              _trader("NEW-1")]
    assert asyncio.run(fleet._gate_dispatch(loaded, SYSTEM)) == ("H-2", GATE)

    # No loaded spare: the rung arms from LIVE credits (the post-reinvest treasury) —
    # 650k stays dark, 1.05M drafts the last spare.
    empty = [_trader("LEAD"), _trader("H-2"), _trader("H-3")]
    assert asyncio.run(fleet._gate_dispatch(empty, SYSTEM)) == (None, GATE)
    game.credits = 1_050_000
    assert asyncio.run(fleet._gate_dispatch(empty, SYSTEM)) == ("H-3", GATE)


def test_gate_carrier_survives_a_flaky_site_read(mods, monkeypatch, tmp_path):
    # A transient construction GET failure must not hand the loaded hauler to a trade
    # loop (the dump again): a build's material LIST is static even though the amounts
    # move, so the last good read's cached set keeps the carrier drafted.
    fleet, client, _, watches = mods
    spares = [_trader("H-2", inventory=({"symbol": "FAB_MATS", "units": 12},))]

    ok = FakeDispatchGame(credits=0, gaps=[GAP_FAB])
    _wire_dispatch(fleet, watches, monkeypatch, ok, tmp_path)
    fleet._stamp_gate_cargo("H-2", "FAB_MATS", 12)     # the cut window's buy-time stamp
    assert asyncio.run(fleet._gate_carrier(spares, SYSTEM, GATE)) == "H-2"   # seeds the list

    flaky = FakeDispatchGame(credits=0, gaps=[],
                             site_error=client.SpaceTradersError("429 storm"))
    monkeypatch.setattr(fleet.C, "call", flaky.call)
    assert asyncio.run(fleet._gate_carrier(spares, SYSTEM, GATE)) == "H-2"   # cache holds

    # ...and the RESTART variant: the module cache is process-lifetime, wiped by the
    # exact watchdog re-kick that strands cargo mid-window — the DISK mirror answers.
    fleet._GATE_GOODS_SEEN.clear()
    assert asyncio.run(fleet._gate_carrier(spares, SYSTEM, GATE)) == "H-2"


def test_gate_carrier_ignores_the_ships_own_route_cargo(mods, monkeypatch, tmp_path):
    # PROVENANCE, belt-and-suspenders: even with STAMPED units of the good aboard (an
    # orphaned stamp — e.g. a route later assigned over gate residue), the ship's own
    # plan-route good is never drafted: the treasury-blind draft would hand the
    # route's working load to the zero-revenue delivery leg, below gate_buffer
    # included. Symbols can't tell the cargo apart; the stamp + route line can.
    fleet, _, _, watches = mods
    game = FakeDispatchGame(credits=0, gaps=[GAP_FAB, GAP_ACIRC])
    plan = _wire_dispatch(fleet, watches, monkeypatch, game, tmp_path)
    plan.save({"ships": {"H-2": {"role": "trade",
                                 "route": {"good": "FAB_MATS", "buy_at": SRC,
                                           "sell_at": "X1-FX92-C3"}}}})
    fleet._stamp_gate_cargo("H-2", "FAB_MATS", 40)

    own = [_trader("H-2", inventory=({"symbol": "FAB_MATS", "units": 40},))]
    assert asyncio.run(fleet._gate_carrier(own, SYSTEM, GATE)) is None

    # a DIFFERENT stamped gap good aboard is a genuine gate leftover — still drafted
    fleet._stamp_gate_cargo("H-2", "ADVANCED_CIRCUITRY", 3)
    mixed = [_trader("H-2", inventory=({"symbol": "FAB_MATS", "units": 40},
                                       {"symbol": "ADVANCED_CIRCUITRY", "units": 3}))]
    assert asyncio.run(fleet._gate_carrier(mixed, SYSTEM, GATE)) == "H-2"


def test_gate_carrier_ignores_an_unstamped_tail_on_a_planless_hauler(mods, monkeypatch,
                                                                     tmp_path):
    # (blocker round 3, shape A) plan.reconcile leaves a spare with route: None
    # whenever ranked routes < traders; autopilot hands it _trade_loop, which picks
    # routes dynamically and NEVER writes the plan — so its FAB_MATS aboard is trade
    # capital cut before the sell leg. The old route-based guard saw own=None and
    # drafted it treasury-blind; no buy-time stamp ⇒ not a carrier, full stop.
    fleet, _, _, watches = mods
    game = FakeDispatchGame(credits=0, gaps=[GAP_FAB])
    plan = _wire_dispatch(fleet, watches, monkeypatch, game, tmp_path)
    plan.save({"ships": {"H-2": {"role": "trade", "route": None,
                                 "station": None, "strikes": 0, "since": 0}}})

    spares = [_trader("H-2", inventory=({"symbol": "FAB_MATS", "units": 26},))]
    assert asyncio.run(fleet._gate_carrier(spares, SYSTEM, GATE)) is None


def test_gate_carrier_ignores_an_unstamped_tail_after_a_route_swap(mods, monkeypatch,
                                                                   tmp_path):
    # (blocker round 3, shape B) reconcile swapped H-2's route to GOLD after strikes
    # while the old good's unsold FAB_MATS tail is still aboard — own_good is now
    # GOLD, so the old guard matched the tail and drafted it. The tail was bought by
    # a TRADE leg, so it carries no stamp ⇒ not a carrier.
    fleet, _, _, watches = mods
    game = FakeDispatchGame(credits=0, gaps=[GAP_FAB])
    plan = _wire_dispatch(fleet, watches, monkeypatch, game, tmp_path)
    plan.save({"ships": {"H-2": {"role": "trade",
                                 "route": {"good": "GOLD", "buy_at": SRC,
                                           "sell_at": "X1-FX92-C3"},
                                 "station": None, "strikes": 0, "since": 0}}})

    spares = [_trader("H-2", inventory=({"symbol": "FAB_MATS", "units": 26},))]
    assert asyncio.run(fleet._gate_carrier(spares, SYSTEM, GATE)) is None


def test_gate_dispatch_survives_a_flaky_waypoint_read_even_across_a_restart(mods,
                                                                            monkeypatch,
                                                                            tmp_path):
    # The whole carrier-first no-dump guarantee sat downstream of ONE waypoints GET:
    # an exhausted-retry 429 (the live norm) made dispatch return (None, None) BEFORE
    # the carrier check, and autopilot handed the loaded hauler to a trade loop whose
    # _dump_except fire-sells the paid-for materials. The sighting now persists on
    # disk, so even the compounding shape — a restart wiping module caches, THEN both
    # reads flaking — keeps the carrier drafted.
    fleet, client, _, watches = mods
    ok = FakeDispatchGame(credits=0, gaps=[GAP_FAB])
    _wire_dispatch(fleet, watches, monkeypatch, ok, tmp_path)
    fleet._stamp_gate_cargo("H-2", "FAB_MATS", 26)     # the cut window's buy-time stamp
    loaded = [_trader("LEAD"),
              _trader("H-2", inventory=({"symbol": "FAB_MATS", "units": 26},))]
    assert asyncio.run(fleet._gate_dispatch(loaded, SYSTEM)) == ("H-2", GATE)  # seeds disk

    fleet._GATE_GOODS_SEEN.clear()             # the restart: module caches gone
    err = client.SpaceTradersError("429 storm")
    flaky = FakeDispatchGame(credits=0, gaps=[], wp_error=err, site_error=err)
    monkeypatch.setattr(fleet.C, "call", flaky.call)
    assert asyncio.run(fleet._gate_dispatch(loaded, SYSTEM)) == ("H-2", GATE)


def test_gate_dispatch_stale_sighting_never_arms_new_spending(mods, monkeypatch, tmp_path):
    # The persisted sighting exists to PROTECT loaded cargo, not to license fresh
    # spending: with no carrier aboard, a flaky scan must not budget-draft a hauler
    # onto a gate that may have completed since the last confirmed read.
    fleet, client, _, watches = mods
    ok = FakeDispatchGame(credits=2_400_000, gaps=[GAP_FAB])
    _wire_dispatch(fleet, watches, monkeypatch, ok, tmp_path)
    empty = [_trader("LEAD"), _trader("H-2"), _trader("H-3")]
    assert asyncio.run(fleet._gate_dispatch(empty, SYSTEM)) == ("H-3", GATE)  # live + rich

    flaky = FakeDispatchGame(credits=2_400_000, gaps=[GAP_FAB],
                             wp_error=client.SpaceTradersError("429 storm"))
    monkeypatch.setattr(fleet.C, "call", flaky.call)
    assert asyncio.run(fleet._gate_dispatch(empty, SYSTEM)) == (None, GATE)


def test_gate_dispatch_forgets_a_finished_gate(mods, monkeypatch, tmp_path):
    # A SUCCESSFUL scan showing no under-construction gate drops the memory — a done
    # gate must never keep drafting carriers off a stale sighting (residue cargo goes
    # back to the normal sell-off path once the site can't take it).
    fleet, client, _, watches = mods
    ok = FakeDispatchGame(credits=0, gaps=[GAP_FAB])
    _wire_dispatch(fleet, watches, monkeypatch, ok, tmp_path)
    fleet._stamp_gate_cargo("H-2", "FAB_MATS", 26)
    loaded = [_trader("LEAD"),
              _trader("H-2", inventory=({"symbol": "FAB_MATS", "units": 26},))]
    assert asyncio.run(fleet._gate_dispatch(loaded, SYSTEM)) == ("H-2", GATE)

    done = FakeDispatchGame(credits=0, gaps=[], under_construction=False)
    monkeypatch.setattr(fleet.C, "call", done.call)
    assert asyncio.run(fleet._gate_dispatch(loaded, SYSTEM)) == (None, None)
    # the whole memory went with it — sighting, material list AND the cargo stamps
    # (residue provenance on a finished gate would draft carriers forever)
    assert fleet._stamped_gate_cargo("H-2") == {}

    # the memory is gone: a later flaky scan has nothing stale to resurrect
    err = client.SpaceTradersError("429 storm")
    flaky = FakeDispatchGame(credits=0, gaps=[], wp_error=err, site_error=err)
    monkeypatch.setattr(fleet.C, "call", flaky.call)
    assert asyncio.run(fleet._gate_dispatch(loaded, SYSTEM)) == (None, None)


# ── autopilot glue: the dispatch actually wires the fixes (the v2.4.2 lesson) ───────


class FakeAutopilotGame:
    """Window-scale stand-in: minutes=0 makes every job loop deadline-exit on entry, so
    the per-ship RESULT strings say which job each hull was handed — the glue (who got
    gate duty, off which treasury read) is exactly what helper-level unit tests can't
    see (the v2.4.2 lesson: only the pure half was tested and the wiring shipped
    broken)."""

    def __init__(self, *, credits: int, ships: list, gaps: list,
                 gate_error: Exception | None = None):
        self.credits = credits
        self.ships = ships
        self.gaps = list(gaps)
        self.gate_error = gate_error   # flakes BOTH gate reads (waypoint scan + site)
        self.calls: list = []

    async def call(self, method, path, **kw):
        self.calls.append((method, path))
        if len(self.calls) > 300:
            raise RuntimeError("unbounded API loop — autopilot regressed")
        if path == "/my/agent":
            return {"credits": self.credits}
        if path == "/my/ships":
            return [dict(s) for s in self.ships]
        if method == "GET" and path.endswith("/waypoints"):
            params = kw.get("params") or {}
            if params.get("type") == "JUMP_GATE":
                if self.gate_error is not None:
                    raise self.gate_error
                return [{"symbol": GATE, "type": "JUMP_GATE", "isUnderConstruction": True}]
            if params.get("traits") == "MARKETPLACE":
                return [{"symbol": "X1-FX92-A1"}]
            return []
        if path.endswith("/construction"):
            if self.gate_error is not None:
                raise self.gate_error
            return {"materials": self.gaps, "isComplete": False}
        if path == "/my/contracts":
            return []
        return {}


def _wire_autopilot(fleet, watches, monkeypatch, game, tmp_path):
    plan = importlib.import_module(fleet.__name__.rsplit(".", 1)[0] + ".plan")
    monkeypatch.setattr(fleet.C, "call", game.call)
    monkeypatch.setattr(fleet.T, "call", game.call)   # _market_scan pages via tools.call
    monkeypatch.setattr(fleet, "KNOBS", _K(route_strikes=2, contract_strikeouts=2,
                                           contract_cooldown=4, mining=True))
    monkeypatch.setattr(watches, "_state_path", lambda: tmp_path / "wstate.json")
    monkeypatch.setattr(plan, "_state_path", lambda: tmp_path / "plan.json")
    fleet._GATE_GOODS_SEEN.clear()

    async def ranked(system, market_wps):
        return []

    async def reinvest(ships, system, *, log=None):
        return None

    monkeypatch.setattr(fleet, "_ranked_routes", ranked)
    monkeypatch.setattr(fleet, "_maybe_reinvest", reinvest)
    return plan


def test_autopilot_redrafts_the_loaded_carrier_not_the_trade_loop(mods, monkeypatch,
                                                                  tmp_path):
    # Blocker shape 1: window N's gate run ends holding materials AND below the buffer
    # (a shopping run starting near gate_buffer necessarily ends under it). Window N+1
    # must send the loaded hauler BACK to gate duty — the old dispatch guard sent it
    # to trade, where _dump_except sold the paid-for FAB_MATS at the buy market's bid.
    fleet, _, _, watches = mods
    ships = [_trader("LEAD"),
             _trader("H-2", inventory=({"symbol": "FAB_MATS", "units": 12},)),
             _trader("H-3")]
    game = FakeAutopilotGame(credits=900_000, ships=ships, gaps=[GAP_FAB])
    _wire_autopilot(fleet, watches, monkeypatch, game, tmp_path)
    fleet._stamp_gate_cargo("H-2", "FAB_MATS", 12)   # window N's shopping leg stamped it

    res = asyncio.run(fleet.autopilot(0.0))

    assert "gate-supply" in res["ships"]["H-2"]          # the carrier re-entered gate duty
    assert all("gate-supply" not in v for k, v in res["ships"].items() if k != "H-2")


def test_autopilot_arms_the_gate_rung_from_post_reinvest_credits(mods, monkeypatch,
                                                                 tmp_path):
    # Blocker shape 2: start_credits 1.05M clears the buffer, then the (fall-through)
    # ladder buys a hauler and the LIVE treasury lands at 650k. The old dispatch armed
    # off the stale snapshot and drafted a hauler whose job budget (live credits) was
    # 0 — it exited on round one and idled the window. Live arming keeps the ship on
    # its plan route instead.
    fleet, _, _, watches = mods
    ships = [_trader("LEAD"), _trader("H-2"), _trader("H-3")]
    game = FakeAutopilotGame(credits=1_050_000, ships=ships, gaps=[GAP_FAB])
    _wire_autopilot(fleet, watches, monkeypatch, game, tmp_path)

    async def reinvest(ships, system, *, log=None):
        game.credits = 650_000                 # the same-window hull buy

    monkeypatch.setattr(fleet, "_maybe_reinvest", reinvest)

    res = asyncio.run(fleet.autopilot(0.0))

    assert not any("gate-supply" in v for v in res["ships"].values())
    assert "route" in res["ships"]["H-3"]      # the would-be gate ship ran trade instead


def test_autopilot_keeps_a_route_hauler_loaded_with_its_own_good_on_trade(mods,
                                                                          monkeypatch,
                                                                          tmp_path):
    # Blocker shape 3 (provenance): H-2 RUNS the FAB_MATS route — its 12 held units
    # are the route's bought-not-yet-sold load, cut mid-window by design. The old
    # carrier check drafted it anyway (treasury-blind: credits sit at 900k, BELOW
    # gate_buffer) and the carry leg donated the load to the site at zero revenue —
    # recovery working capital converted into a silent donation. The plan route is
    # the provenance line: H-2 must stay on its route and keep its hold.
    fleet, _, _, watches = mods
    ships = [_trader("LEAD"),
             _trader("H-2", inventory=({"symbol": "FAB_MATS", "units": 12},)),
             _trader("H-3")]
    game = FakeAutopilotGame(credits=900_000, ships=ships, gaps=[GAP_FAB])
    plan = _wire_autopilot(fleet, watches, monkeypatch, game, tmp_path)
    plan.save({"ships": {"H-2": {"role": "trade",
                                 "route": {"good": "FAB_MATS", "buy_at": "X1-FX92-A1",
                                           "sell_at": "X1-FX92-B7"},
                                 "station": None, "strikes": 0, "since": 0}}})

    res = asyncio.run(fleet.autopilot(0.0))

    assert not any("gate-supply" in v for v in res["ships"].values())
    assert "fixed-route" in res["ships"]["H-2"]    # its own route keeps the hold


def test_autopilot_gate_scan_flake_still_redrafts_the_carrier(mods, monkeypatch,
                                                              tmp_path):
    # Blocker shape 4, end to end: a restart wiped the module caches AND this
    # window's JUMP_GATE scan + site read both 429-exhaust. The old dispatch returned
    # (None, None) before the carrier check and handed the loaded hauler to a trade
    # loop (the _dump_except fire-sale); the persisted sighting must keep H-2 on gate
    # duty instead.
    fleet, client, _, watches = mods
    ships = [_trader("LEAD"),
             _trader("H-2", inventory=({"symbol": "FAB_MATS", "units": 26},)),
             _trader("H-3")]
    game = FakeAutopilotGame(credits=900_000, ships=ships, gaps=[GAP_FAB],
                             gate_error=client.SpaceTradersError("429 storm"))
    _wire_autopilot(fleet, watches, monkeypatch, game, tmp_path)
    # the sighting + cargo stamp a pre-restart window persisted (module caches start cold)
    watches.save_state({"gate_wp_seen": GATE, "gate_goods_seen": ["FAB_MATS"],
                        "gate_cargo": {"H-2": {"FAB_MATS": 26}}})

    res = asyncio.run(fleet.autopilot(0.0))

    assert "gate-supply" in res["ships"]["H-2"]    # gate duty, not a trade loop
    assert all("gate-supply" not in v for k, v in res["ships"].items() if k != "H-2")
    assert not any(p.endswith(("/sell", "/jettison")) for _, p in game.calls)


# ── manual deployment paths stamp the same ground truth (st-idle-capital's loop) ────


def test_st_buy_ship_stamps_deployment_and_reconciles_the_mark(mods, monkeypatch,
                                                               tmp_path):
    # st-idle-capital's run_prompt tells the agent to deploy capital, and the manual
    # tool does it with its OWN POST (never fleet._buy_ship_at_yard) — pre-fix that
    # left no ``last_deployment`` stamp, so the watch re-tripped on the next re-arm
    # claiming 'no ship purchase': factually false, right after its own playbook was
    # followed. And with a 2.4M mark, an operator-APPROVED 1.5M-class hull dropped
    # credits under frac×mark and deterministically tripped st-drawdown — the exact
    # false-positive class reconcile_deployment exists to kill.
    fleet, _, _, watches = mods
    tools = importlib.import_module(fleet.__name__.rsplit(".", 1)[0] + ".tools")
    monkeypatch.setattr(watches, "_state_path", lambda: tmp_path / "wstate.json")
    watches.save_state({"high_water": 2_400_000})

    async def call(method, path, **kw):
        if path.endswith("/shipyard"):
            return {"ships": [{"type": "SHIP_LIGHT_HAULER", "purchasePrice": 380_000,
                               "frame": {"name": "Hauler"}}]}
        if method == "POST" and path == "/my/ships":
            return {"ship": {"symbol": "NEW-1"},
                    "transaction": {"price": 380_000},   # ShipyardTransaction receipt
                    "agent": {"credits": 2_020_000}}
        raise AssertionError(f"unexpected call {method} {path}")
    monkeypatch.setattr(tools, "call", call)

    out = asyncio.run(tools.st_buy_ship.ainvoke({"waypoint": YARD,
                                                 "ship_type": "SHIP_LIGHT_HAULER"}))

    assert "Bought NEW-1" in out
    st = watches.load_state()
    assert st["last_deployment"] > 0                   # st-idle-capital stays quiet
    assert st["high_water"] == 2_400_000 - 380_000     # deployment, not a crash
    assert watches.drawdown(2_020_000, st["high_water"], 0.5)[0] is False


def test_st_supply_construction_stamps_deployment_and_reconciles_the_mark(mods,
                                                                          monkeypatch,
                                                                          tmp_path):
    # 'supply the gate' is the prompt's other remedy — the manual delivery must stamp
    # the same ground truth the engine's rung does (or the watch re-trips with a false
    # 'no construction delivery'), and the materials never come back as credits, so
    # the mark steps down by the delivery's cost basis (units × the cached map's
    # purchase price — the same map the playbook's buy leg shopped from).
    fleet, _, prices, watches = mods
    tools = importlib.import_module(fleet.__name__.rsplit(".", 1)[0] + ".tools")
    monkeypatch.setattr(watches, "_state_path", lambda: tmp_path / "wstate.json")
    monkeypatch.setattr(prices, "price_map", lambda system, max_age=3600.0: [
        {"waypointSymbol": SRC,
         "tradeGoods": [{"symbol": "FAB_MATS", "type": "EXPORT",
                         "purchasePrice": 20_000}]}])
    watches.save_state({"high_water": 2_400_000})

    async def call(method, path, **kw):
        if path.endswith("/dock"):
            return {}
        if path.endswith("/construction/supply"):
            return {"construction": {"materials": [
                {"tradeSymbol": "FAB_MATS", "required": 1280, "fulfilled": 626}]}}
        raise AssertionError(f"unexpected call {method} {path}")
    monkeypatch.setattr(tools, "call", call)

    out = asyncio.run(tools.st_supply_construction.ainvoke(
        {"ship": SHIP, "waypoint": GATE, "good": "FAB_MATS", "units": 26}))

    assert "delivered 26×FAB_MATS" in out
    st = watches.load_state()
    assert st["last_deployment"] > 0                   # a delivery IS a deployment
    assert st["high_water"] == 2_400_000 - 26 * 20_000


def test_st_supply_construction_with_no_known_price_still_stamps(mods, monkeypatch,
                                                                 tmp_path):
    # An unknown good skips the mark step (advisory, self-heals upward from live
    # credits) — but the idle-capital stamp must land regardless: the false re-trip
    # is the blocker, the mark math is best-effort.
    fleet, _, prices, watches = mods
    tools = importlib.import_module(fleet.__name__.rsplit(".", 1)[0] + ".tools")
    monkeypatch.setattr(watches, "_state_path", lambda: tmp_path / "wstate.json")
    monkeypatch.setattr(prices, "price_map", lambda system, max_age=3600.0: [])
    watches.save_state({"high_water": 2_400_000})

    async def call(method, path, **kw):
        if path.endswith("/dock"):
            return {}
        if path.endswith("/construction/supply"):
            return {"construction": {"materials": []}}
        raise AssertionError(f"unexpected call {method} {path}")
    monkeypatch.setattr(tools, "call", call)

    out = asyncio.run(tools.st_supply_construction.ainvoke(
        {"ship": SHIP, "waypoint": GATE, "good": "ADVANCED_CIRCUITRY", "units": 3}))

    assert "delivered 3×ADVANCED_CIRCUITRY" in out
    st = watches.load_state()
    assert st["last_deployment"] > 0
    assert st["high_water"] == 2_400_000               # untouched — no price, no step


def test_st_supply_construction_reconcile_reads_the_durable_window(mods, monkeypatch,
                                                                   tmp_path):
    # Blocker 2, manual path (identical lookup to the engine rung): a gate source gone >1h
    # stale must still supply the reconcile basis. The old lookup read price_map's 1h DEFAULT,
    # so a stale source reconciled by 0 and the licensed spend false-tripped st-drawdown; the
    # durable 1-day window fixes it. Map is EMPTY at ≤1h, source only in the durable window.
    fleet, _, prices, watches = mods
    tools = importlib.import_module(fleet.__name__.rsplit(".", 1)[0] + ".tools")
    monkeypatch.setattr(watches, "_state_path", lambda: tmp_path / "wstate.json")
    seeded = [{"waypointSymbol": SRC,
               "tradeGoods": [{"symbol": "FAB_MATS", "type": "EXPORT",
                               "purchasePrice": 20_000}]}]
    monkeypatch.setattr(prices, "price_map",
                        lambda system, max_age=3600.0: [] if max_age <= 3600 else list(seeded))
    watches.save_state({"high_water": 2_400_000})

    async def call(method, path, **kw):
        if path.endswith("/dock"):
            return {}
        if path.endswith("/construction/supply"):
            return {"construction": {"materials": [
                {"tradeSymbol": "FAB_MATS", "required": 1280, "fulfilled": 626}]}}
        raise AssertionError(f"unexpected call {method} {path}")
    monkeypatch.setattr(tools, "call", call)

    asyncio.run(tools.st_supply_construction.ainvoke(
        {"ship": SHIP, "waypoint": GATE, "good": "FAB_MATS", "units": 26}))

    # durable window supplied the 20k basis — a 1h-only lookup would have left the mark at 2.4M
    assert watches.load_state()["high_water"] == 2_400_000 - 26 * 20_000
