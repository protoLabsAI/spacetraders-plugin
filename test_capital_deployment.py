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
    not just outcomes."""

    def __init__(self, types: list, credits: int = 2_400_000):
        self.types = types
        self.credits = credits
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
            return [{"symbol": YARD}]
        if path.endswith("/shipyard"):
            self.shipyard_gets += 1
            return {"shipTypes": [{"type": t} for t in self.types]}
        if method == "POST" and path == "/my/ships":
            self.purchases.append(kw["json"]["shipType"])
            return {"ship": {"symbol": "NEW-1"}}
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


# ── the gate-supply rung ────────────────────────────────────────────────────────────


class FakeGateGame:
    """Stateful gate-supply stand-in: purchases mutate cargo + credits, deliveries are
    recorded, and a hard call budget turns any wedge regression into a failure."""

    def __init__(self, *, credits: int, price: int, materials: list, cap: int = 40):
        self.wp = "X1-FX92-A1"
        self.credits = credits
        self.price = price
        self.materials = materials
        self.cap = cap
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
    blind-cache)."""
    monkeypatch.setattr(fleet.C, "call", game.call)
    monkeypatch.setattr(fleet, "KNOBS", _K())
    monkeypatch.setattr(watches, "_state_path", lambda: tmp_path / "wstate.json")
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

    res = asyncio.run(fleet.job_gate_supply(SHIP, GATE, deadline=50.0))

    assert game.supplies == [("FAB_MATS", 12)]
    assert game.purchases == [] and game.scans == []
    assert not any(p.endswith(("/sell", "/jettison")) for _, p in game.calls)
    assert "1 gate-supply run" in res
    assert watches.load_state()["last_deployment"] > 0    # a delivery IS a deployment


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
