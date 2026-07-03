"""Sell-target validation + the CE5C recovery path (fleet.py, host-only via testkit).

The live trap: a miner assigned a sell market that doesn't buy its ore kept a full
hold, so extraction skipped, and every run replayed the whole inventory as sell-400s
until the window deadline (observed: 28 straight rejected sells at X1-FX92-CE5C).
These prove the four layers of the fix: _sell_all_here only offers goods the market
TRADES (and reports the rest), the mining/siphon loops reroute ONCE to an in-system
buyer, jettison when none exists, and bail cleanly (bounded API calls) when even
that fails — plus the assignment-time picker preferring markets that buy the yield.
"""

from __future__ import annotations

import asyncio
import importlib
from pathlib import Path

import pytest

testkit = pytest.importorskip("graph.plugins.testkit")
ROOT = Path(__file__).resolve().parent

SHIP = "PROTOTRADER-3"
AST = "X1-FX92-AST"
BAD_MKT = "X1-FX92-CE5C"    # the assigned market that does NOT buy the ore
BUYER = "X1-FX92-H55"       # the in-system market that does

# Market shapes: the trap market trades only FUEL; the buyer imports the ore/gas.
FUEL_ONLY = {"imports": [{"symbol": "FUEL"}], "exports": [], "exchange": []}
ORE_BUYER = {"imports": [{"symbol": "COPPER_ORE"}], "exports": [], "exchange": []}


@pytest.fixture(scope="module")
def mods():
    pkg = testkit.load_plugin(ROOT, "spacetraders")
    fleet = importlib.import_module(f"{pkg.__name__}.fleet")
    client = importlib.import_module(f"{pkg.__name__}.client")
    return fleet, client


class FakeGame:
    """Stateful API stand-in: cargo/credits mutate on sell/jettison, sells against a
    good the current market doesn't list raise (the live 400), and a hard call budget
    turns any regression back into an unbounded loop into a test FAILURE, not a hang."""

    def __init__(self, cargo: dict, markets: dict, *, err, jettison_fails=False,
                 sell_cap=None):
        self.wp = AST
        self.cargo = dict(cargo)
        self.markets = markets
        self.credits = 10_000
        self.err = err                      # the client's SpaceTradersError class
        self.jettison_fails = jettison_fails
        self.sell_cap = sell_cap            # total units the market will absorb, then [4604]
        self.sold_total = 0
        self.calls: list = []               # every (method, path) — the bounded-work assert
        self.sells: list = []               # (waypoint, good, units) actually accepted
        self.jettisons: list = []           # (good, units)

    def ship(self):
        inv = [{"symbol": g, "units": u} for g, u in self.cargo.items() if u > 0]
        return {"symbol": SHIP,
                "nav": {"status": "IN_ORBIT", "waypointSymbol": self.wp,
                        "systemSymbol": "X1-FX92"},
                "cargo": {"capacity": 15, "units": sum(self.cargo.values()), "inventory": inv},
                "mounts": [{"symbol": "MOUNT_MINING_LASER_I"},
                           {"symbol": "MOUNT_GAS_SIPHON_I"}],
                "fuel": {"capacity": 400, "current": 400}}

    def _traded(self, wp):
        m = self.markets.get(wp) or {}
        return {g["symbol"] for k in ("tradeGoods", "imports", "exports", "exchange")
                for g in m.get(k) or []}

    async def call(self, method, path, **kw):
        self.calls.append((method, path))
        if len(self.calls) > 200:
            raise RuntimeError("unbounded API loop — the guard regressed")
        if path == "/my/agent":
            return {"credits": self.credits}
        if path.endswith(("/dock", "/orbit")):
            return {}
        if path.endswith("/sell"):
            good, units = kw["json"]["symbol"], kw["json"]["units"]
            if good not in self._traded(self.wp):
                raise self.err(f"[400] Market {self.wp} does not trade {good}")
            if self.sell_cap is not None and self.sold_total + units > self.sell_cap:
                raise self.err(f"[4604] insufficient demand for {good}")
            take = min(units, self.cargo.get(good, 0))
            self.sold_total += take
            self.cargo[good] = self.cargo.get(good, 0) - take
            self.credits += take * 50
            self.sells.append((self.wp, good, take))
            return {"transaction": {"units": take, "pricePerUnit": 50,
                                    "totalPrice": take * 50}}
        if path.endswith("/jettison"):
            if self.jettison_fails:
                raise self.err("[4227] cannot jettison")
            good = kw["json"]["symbol"]
            self.jettisons.append((good, kw["json"]["units"]))
            self.cargo.pop(good, None)
            return {}
        if path.endswith("/market"):
            m = self.markets.get(path.rsplit("/", 2)[-2])
            if m is None:
                raise self.err("[404] no market here")
            return m
        if path.startswith("/my/ships") and method == "GET":
            return self.ship()
        return {}


def _wire(fleet, monkeypatch, game, *, sellers=(), clock=(0.0, 100.0)):
    """Patch the engine's seams: the shared client call, teleporting travel (records the
    itinerary), the window clock, and the T._good_markets seam the reroute reuses (each
    scan recorded on ``game.scans`` — the reroute-budget asserts count them)."""
    monkeypatch.setattr(fleet.C, "call", game.call)
    dests: list = []
    game.scans = []

    async def travel(sym, dest, *, max_hops=12, log=None):
        dests.append(dest)
        game.wp = dest
        return True

    async def good_markets(system, good):
        game.scans.append(good)
        return [], list(sellers)

    it = iter(clock)
    monkeypatch.setattr(fleet, "travel_to", travel)
    monkeypatch.setattr(fleet, "_now", lambda: next(it, clock[-1]))
    monkeypatch.setattr(fleet.T, "_good_markets", good_markets)
    return dests


class Extractor:
    """st_extract stand-in that refills the hold — lets a test drive MULTIPLE mining runs."""

    def __init__(self, game, good, units):
        self.game, self.good, self.units = game, good, units

    async def ainvoke(self, args):
        self.game.cargo[self.good] = self.units
        return f"extracted {self.units}×{self.good}"


# ── _sell_all_here: validate against the market's trade list ────────────────────────


def test_sell_all_here_skips_untraded_goods_and_reports_unsold(mods, monkeypatch):
    fleet, client = mods
    game = FakeGame({"IRON_ORE": 5, "COPPER_ORE": 10},
                    {BAD_MKT: {"imports": [{"symbol": "IRON_ORE"}], "exports": [], "exchange": []}},
                    err=client.SpaceTradersError)
    game.wp = BAD_MKT
    monkeypatch.setattr(fleet.C, "call", game.call)

    earned, unsold = asyncio.run(fleet._sell_all_here(SHIP))

    assert unsold == {"COPPER_ORE": 10}                      # reported, not silently dropped
    assert [(g, u) for _, g, u in game.sells] == [("IRON_ORE", 5)]
    assert earned == 250
    sell_posts = [p for m, p in game.calls if m == "POST" and p.endswith("/sell")]
    assert len(sell_posts) == 1                              # zero 400s fired for COPPER_ORE


def test_sell_all_here_reports_partial_leftover_when_demand_runs_out(mods, monkeypatch):
    """Market volume limits: the good IS traded, but the market stops absorbing it partway
    through the chunked sell. The leftover must come back as unsold — the recovery path
    treats it exactly like an untraded good instead of replaying the failing sell."""
    fleet, client = mods
    mkt = {"tradeGoods": [{"symbol": "COPPER_ORE", "tradeVolume": 5}],
           "imports": [{"symbol": "COPPER_ORE"}], "exports": [], "exchange": []}
    game = FakeGame({"COPPER_ORE": 15}, {BAD_MKT: mkt},
                    err=client.SpaceTradersError, sell_cap=10)
    game.wp = BAD_MKT
    monkeypatch.setattr(fleet.C, "call", game.call)

    earned, unsold = asyncio.run(fleet._sell_all_here(SHIP))

    assert unsold == {"COPPER_ORE": 5}                       # the stuck tail, reported
    assert earned == 500                                     # the 10 that DID sell are booked
    assert [(g, u) for _, g, u in game.sells] == [("COPPER_ORE", 5), ("COPPER_ORE", 5)]


# ── the mining loop's bounded recovery ───────────────────────────────────────────────


def test_mining_loop_reroutes_once_to_a_buying_market(mods, monkeypatch):
    fleet, client = mods
    game = FakeGame({"COPPER_ORE": 15},                      # hold FULL → extract phase skips
                    {BAD_MKT: FUEL_ONLY, BUYER: ORE_BUYER}, err=client.SpaceTradersError)
    dests = _wire(fleet, monkeypatch, game, sellers=[BUYER])

    res = asyncio.run(fleet._mining_loop(SHIP, 10.0, AST, BAD_MKT))

    assert dests == [AST, BAD_MKT, BUYER]                    # exactly ONE reroute leg
    assert game.sells == [(BUYER, "COPPER_ORE", 15)]         # sold at the buyer, never at CE5C
    assert game.jettisons == []
    assert res.startswith("1 mining run(s)")


def test_mining_loop_jettisons_when_no_in_system_buyer(mods, monkeypatch):
    fleet, client = mods
    game = FakeGame({"COPPER_ORE": 15}, {BAD_MKT: FUEL_ONLY}, err=client.SpaceTradersError)
    dests = _wire(fleet, monkeypatch, game, sellers=[])

    res = asyncio.run(fleet._mining_loop(SHIP, 10.0, AST, BAD_MKT))

    assert game.jettisons == [("COPPER_ORE", 15)]            # hold freed → mining can continue
    assert game.sells == []
    assert dests == [AST, BAD_MKT]                           # no pointless reroute travel
    assert res.startswith("1 mining run(s)")
    # The destroyed cargo lands in the DecisionLog — the tail the window's lesson
    # synthesis distills, so the KB learns the trap (market×good), not just the log.
    assert any(d.get("action") == "sell-guard" and "jettisoned" in d.get("detail", "")
               for d in fleet.decisions())


def test_no_buyer_scan_happens_once_per_window_not_every_run(mods, monkeypatch):
    """The reroute budget is spent by the ATTEMPT: with no in-system buyer, run 2 must
    jettison straight away, not re-run the full T._good_markets market scan (~a page of
    GETs per good) on every mining run — that re-scan IS a rate-budget leak."""
    fleet, client = mods
    game = FakeGame({"COPPER_ORE": 15}, {BAD_MKT: FUEL_ONLY}, err=client.SpaceTradersError)
    _wire(fleet, monkeypatch, game, sellers=[], clock=(0.0, 1.0, 5.0, 100.0))
    monkeypatch.setattr(fleet.T, "st_extract", Extractor(game, "COPPER_ORE", 15))

    res = asyncio.run(fleet._mining_loop(SHIP, 10.0, AST, BAD_MKT))

    assert res.startswith("2 mining run(s)")
    assert game.jettisons == [("COPPER_ORE", 15), ("COPPER_ORE", 15)]
    assert game.scans == ["COPPER_ORE"]                      # scanned in run 1 ONLY


def test_mining_loop_bails_cleanly_when_even_jettison_fails(mods, monkeypatch):
    fleet, client = mods
    game = FakeGame({"COPPER_ORE": 15}, {BAD_MKT: FUEL_ONLY},
                    err=client.SpaceTradersError, jettison_fails=True)
    # clock frozen at 0 with a huge deadline: only the bail can end the loop
    _wire(fleet, monkeypatch, game, sellers=[], clock=(0.0,))

    res = asyncio.run(fleet._mining_loop(SHIP, 1e9, AST, BAD_MKT))

    assert "stuck with unsellable cargo" in res
    sell_posts = [p for m, p in game.calls if m == "POST" and p.endswith("/sell")]
    assert sell_posts == []                                  # the CE5C regression: no sell-400 spam
    assert len(game.calls) < 25                              # bounded work, not a retry storm


def test_siphon_loop_shares_the_sell_guard(mods, monkeypatch):
    fleet, client = mods
    game = FakeGame({"HYDROCARBON": 15}, {BAD_MKT: FUEL_ONLY}, err=client.SpaceTradersError)
    _wire(fleet, monkeypatch, game, sellers=[])

    res = asyncio.run(fleet._siphon_loop(SHIP, 10.0, "X1-FX92-GG", BAD_MKT))

    assert game.jettisons == [("HYDROCARBON", 15)]
    assert res.startswith("1 siphon run(s)")


# ── assignment-time: pick a sell market that BUYS the yield ─────────────────────────


def _targets_call(markets_by_wp, asteroid):
    async def call(method, path, **kw):
        params = kw.get("params") or {}
        if path.endswith("/waypoints"):
            if params.get("type") == "ENGINEERED_ASTEROID":
                return [asteroid]
            if params.get("type"):
                return []
            return list(markets_by_wp.values())              # traits=MARKETPLACE
        if path.endswith("/market"):
            return markets_by_wp[path.rsplit("/", 2)[-2]]["market"]
        return {}
    return call


def test_mining_targets_prefer_markets_that_buy_ore(mods, monkeypatch):
    fleet, _ = mods
    markets = {
        "X1-FX92-NEAR": {"symbol": "X1-FX92-NEAR", "x": 1, "y": 0, "market": FUEL_ONLY},
        "X1-FX92-FAR": {"symbol": "X1-FX92-FAR", "x": 5, "y": 0, "market": ORE_BUYER},
    }
    monkeypatch.setattr(fleet.C, "call",
                        _targets_call(markets, {"symbol": AST, "x": 0, "y": 0}))

    pairs = asyncio.run(fleet._mining_targets("X1-FX92"))

    assert pairs == [(AST, "X1-FX92-FAR")]                   # the buyer wins over mere proximity


def test_mining_targets_fall_back_to_nearest_when_nothing_buys_ore(mods, monkeypatch):
    fleet, _ = mods
    markets = {
        "X1-FX92-NEAR": {"symbol": "X1-FX92-NEAR", "x": 1, "y": 0, "market": FUEL_ONLY},
        "X1-FX92-FAR": {"symbol": "X1-FX92-FAR", "x": 5, "y": 0, "market": FUEL_ONLY},
    }
    monkeypatch.setattr(fleet.C, "call",
                        _targets_call(markets, {"symbol": AST, "x": 0, "y": 0}))

    pairs = asyncio.run(fleet._mining_targets("X1-FX92"))

    # nothing buys ore anywhere → old nearest-market behaviour (the runtime guard covers it)
    assert pairs == [(AST, "X1-FX92-NEAR")]
