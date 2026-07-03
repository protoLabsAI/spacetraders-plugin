"""Sell-target validation + the CE5C recovery path (fleet.py, host-only via testkit).

The live trap: a miner assigned a sell market that doesn't buy its ore kept a full
hold, so extraction skipped, and every run replayed the whole inventory as sell-400s
until the window deadline (observed: 28 straight rejected sells at X1-FX92-CE5C).
These prove the layers of the fix: _sell_all_here only offers goods the market
TRADES and splits leftovers by cause (REFUSED by the trade list vs listed-but-kept),
the mining/siphon loops side-trip ONCE to an in-system buyer — adopting it as the
standing stop only when it covers everything the assigned market was buying —
jettison ONLY goods whose per-good buyer scan (cached for the window) PROVED no
in-system market takes them (a known buyer or an unproven scan holds the good
instead), never jettison on a side-trip failure (a transient at the very market
that buys the haul must not destroy it — the loop bails, haul kept), bail cleanly
(bounded API calls) when even jettison fails, strike out after three sell stops
that neither earn nor shrink the hold (the listed-but-never-absorbed / unreadable-
market spins) — where 'earn' is THIS ship's sell receipts, never the fleet-global
treasury the rest of the fleet moves concurrently — and never sell/recover at all
when the sell market was never reached; the buyer scan behind the jettison proof
walks EVERY marketplace page (one page 'proved' no buyer while the importer sat on
page 2) AND fails loud when any single market GET was lost (a skipped importer's
clean sell=[] was the same false proof one level down) — plus the assignment-time
picker preferring markets that buy the yield,
with 'buys' meaning imports∪exchange at assignment AND reroute time alike.
"""

from __future__ import annotations

import asyncio
import importlib
import itertools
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


def test_sell_all_here_skips_untraded_goods_and_reports_refused(mods, monkeypatch):
    fleet, client = mods
    game = FakeGame({"IRON_ORE": 5, "COPPER_ORE": 10},
                    {BAD_MKT: {"imports": [{"symbol": "IRON_ORE"}], "exports": [], "exchange": []}},
                    err=client.SpaceTradersError)
    game.wp = BAD_MKT
    monkeypatch.setattr(fleet.C, "call", game.call)

    earned, refused, kept = asyncio.run(fleet._sell_all_here(SHIP))

    assert refused == {"COPPER_ORE": 10}                     # reported, not silently dropped
    assert kept == {}
    assert [(g, u) for _, g, u in game.sells] == [("IRON_ORE", 5)]
    assert earned == 250
    sell_posts = [p for m, p in game.calls if m == "POST" and p.endswith("/sell")]
    assert len(sell_posts) == 1                              # zero 400s fired for COPPER_ORE


def test_sell_all_here_keeps_partial_leftover_when_demand_runs_out(mods, monkeypatch):
    """Market volume limits: the good IS traded, but the market stops absorbing it partway
    through the chunked sell. The leftover comes back as KEPT, not refused — the market
    lists it, so it's a sale deferred (saturation clears), never a jettison candidate."""
    fleet, client = mods
    mkt = {"tradeGoods": [{"symbol": "COPPER_ORE", "tradeVolume": 5}],
           "imports": [{"symbol": "COPPER_ORE"}], "exports": [], "exchange": []}
    game = FakeGame({"COPPER_ORE": 15}, {BAD_MKT: mkt},
                    err=client.SpaceTradersError, sell_cap=10)
    game.wp = BAD_MKT
    monkeypatch.setattr(fleet.C, "call", game.call)

    earned, refused, kept = asyncio.run(fleet._sell_all_here(SHIP))

    assert kept == {"COPPER_ORE": 5}                         # the stuck tail, still held
    assert refused == {}                                     # NOT a recovery candidate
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

    assert "sell recovery failed" in res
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


# ── the reroute is a SIDE-TRIP unless the buyer covers the whole yield ───────────────


class MixedExtractor:
    """st_extract stand-in yielding a MIXED haul — the live norm (the incident hold
    was 15/15 mixed ore), and the shape that used to let a tail good hijack the stop."""

    def __init__(self, game, yields: dict):
        self.game, self.yields = game, yields

    async def ainvoke(self, args):
        self.game.cargo.update(dict(self.yields))
        return "extracted mixed"


def test_tail_reroute_does_not_hijack_the_sell_stop(mods, monkeypatch):
    """Assigned market buys the PRIMARY ore (12/15 of every haul); a 3-unit tail good
    triggers the one reroute to a market that does NOT buy the primary. The stop must
    NOT move — otherwise every later run would strand the primary yield the assigned
    market still buys, losing the window's whole revenue stream to a minor tail. And
    once the trip budget is spent, the tail — whose buyer was PROVEN in run 1 — must
    ride along, never be jettisoned: 'budget spent' is not 'no buyer exists'."""
    fleet, client = mods
    tail_mkt = "X1-FX92-TAIL"
    game = FakeGame({"COPPER_ORE": 12, "AMMONIA_ICE": 3},
                    {BAD_MKT: ORE_BUYER,
                     tail_mkt: {"imports": [{"symbol": "AMMONIA_ICE"}],
                                "exports": [], "exchange": []}},
                    err=client.SpaceTradersError)
    dests = _wire(fleet, monkeypatch, game, clock=(0.0, 1.0, 2.0, 100.0))

    async def good_markets(system, good):
        game.scans.append(good)
        return [], [tail_mkt] if good == "AMMONIA_ICE" else [BAD_MKT]

    monkeypatch.setattr(fleet.T, "_good_markets", good_markets)
    monkeypatch.setattr(fleet.T, "st_extract",
                        MixedExtractor(game, {"COPPER_ORE": 12, "AMMONIA_ICE": 3}))

    res = asyncio.run(fleet._mining_loop(SHIP, 10.0, AST, BAD_MKT))

    assert res.startswith("2 mining run(s)")
    # The primary ore sold at the ASSIGNED market EVERY run — the side-trip didn't move it...
    copper = [(w, u) for w, g, u in game.sells if g == "COPPER_ORE"]
    assert copper == [(BAD_MKT, 12), (BAD_MKT, 12)]
    assert dests == [AST, BAD_MKT, tail_mkt, AST, BAD_MKT]   # returned to the assigned stop
    # ...the tail sold on the one side-trip, then (budget spent, buyer KNOWN) is HELD.
    assert (tail_mkt, "AMMONIA_ICE", 3) in game.sells
    assert game.jettisons == []                              # a proven buyer bars the airlock
    assert game.cargo["AMMONIA_ICE"] == 3                    # rides along for the next window
    assert game.scans == ["AMMONIA_ICE"]                     # run 2 reused the cached scan


def test_reroute_moves_the_stop_when_the_buyer_covers_the_whole_yield(mods, monkeypatch):
    """The pure CE5C trap: the assigned market buys NOTHING of the yield. Moving the
    stop is lossless there, and later runs must sell straight at the buyer instead of
    re-tripping the trap (and, with the budget spent, jettisoning a sellable haul)."""
    fleet, client = mods
    game = FakeGame({"COPPER_ORE": 15}, {BAD_MKT: FUEL_ONLY, BUYER: ORE_BUYER},
                    err=client.SpaceTradersError)
    dests = _wire(fleet, monkeypatch, game, sellers=[BUYER], clock=(0.0, 1.0, 2.0, 100.0))
    monkeypatch.setattr(fleet.T, "st_extract", Extractor(game, "COPPER_ORE", 15))

    res = asyncio.run(fleet._mining_loop(SHIP, 10.0, AST, BAD_MKT))

    assert res.startswith("2 mining run(s)")
    assert [(w, u) for w, g, u in game.sells] == [(BUYER, 15), (BUYER, 15)]
    assert dests == [AST, BAD_MKT, BUYER, AST, BUYER]        # run 2 skips the trap market
    assert game.jettisons == []


def test_glut_at_the_reroute_target_is_kept_not_jettisoned(mods, monkeypatch):
    """[4604] partway through the SIDE-TRIP sell: the buyer lists the ore but its demand
    runs out mid-haul. The leftover must ride along — not be jettisoned at the very
    market just adopted as the standing stop (which provably buys it next visit)."""
    fleet, client = mods
    buyer = {"tradeGoods": [{"symbol": "COPPER_ORE", "tradeVolume": 5}],
             "imports": [{"symbol": "COPPER_ORE"}], "exports": [], "exchange": []}
    game = FakeGame({"COPPER_ORE": 15}, {BAD_MKT: FUEL_ONLY, BUYER: buyer},
                    err=client.SpaceTradersError, sell_cap=10)
    _wire(fleet, monkeypatch, game, sellers=[BUYER])

    res = asyncio.run(fleet._mining_loop(SHIP, 10.0, AST, BAD_MKT))

    assert res.startswith("1 mining run(s)")
    assert game.jettisons == []                              # the glut tail survives
    assert game.cargo["COPPER_ORE"] == 5                     # held for the next visit
    assert [(w, u) for w, g, u in game.sells] == [(BUYER, 5), (BUYER, 5)]


def test_saturated_importer_tail_is_kept_not_jettisoned(mods, monkeypatch):
    """[4604] mid-haul at the sole ore importer: the market LISTS the good, demand just
    ran out (documented-normal saturation). The tail must ride along for the next visit
    — no reroute spend, no jettison: recovery is for trade-list refusals only."""
    fleet, client = mods
    mkt = {"tradeGoods": [{"symbol": "COPPER_ORE", "tradeVolume": 5}],
           "imports": [{"symbol": "COPPER_ORE"}], "exports": [], "exchange": []}
    game = FakeGame({"COPPER_ORE": 15}, {BAD_MKT: mkt},
                    err=client.SpaceTradersError, sell_cap=10)
    _wire(fleet, monkeypatch, game, sellers=[BAD_MKT])

    res = asyncio.run(fleet._mining_loop(SHIP, 10.0, AST, BAD_MKT))

    assert res.startswith("1 mining run(s)")
    assert game.jettisons == []                              # the tail survives the glut
    assert game.scans == []                                  # reroute budget never armed
    assert game.cargo["COPPER_ORE"] == 5                     # still in the hold, next visit sells


def test_unreachable_sell_market_bails_with_the_haul_intact(mods, monkeypatch):
    """travel_to(market) fails (drift-cap REFUSED / out of hops): the ship never reached
    a marketplace, so selling would replay 400s from the rock and the recovery would
    destroy a perfectly sellable haul. The loop must bail like the extract guard —
    cargo kept, zero sell POSTs, zero jettisons, no deadline spin."""
    fleet, client = mods
    game = FakeGame({"COPPER_ORE": 15}, {BAD_MKT: ORE_BUYER}, err=client.SpaceTradersError)
    monkeypatch.setattr(fleet.C, "call", game.call)
    game.scans = []

    async def travel(sym, dest, *, max_hops=12, log=None):
        if dest == BAD_MKT:
            return False                                     # REFUSED — market out of range
        game.wp = dest
        return True

    it = iter((0.0, 100.0))
    monkeypatch.setattr(fleet, "travel_to", travel)
    monkeypatch.setattr(fleet, "_now", lambda: next(it, 100.0))

    res = asyncio.run(fleet._mining_loop(SHIP, 10.0, AST, BAD_MKT))

    assert "could not reach sell market" in res
    assert [p for m, p in game.calls if m == "POST" and p.endswith("/sell")] == []
    assert game.jettisons == []
    assert game.cargo["COPPER_ORE"] == 15                    # the haul survives the window


# ── a side-trip failure never falls through to jettison ─────────────────────────────


class DockFailsAtBuyer(FakeGame):
    """One transient failure at the side-trip buyer — the live 429-storm shape."""

    async def call(self, method, path, **kw):
        if path.endswith("/dock") and self.wp == BUYER:
            raise self.err("[429] rate limit exceeded (retries exhausted)")
        return await super().call(method, path, **kw)


def test_one_dock_failure_at_the_buyer_never_jettisons_the_haul(mods, monkeypatch):
    """The reroute reached the buyer but the dock POST fails once. The haul must NOT
    fall through to the jettison pass — that would destroy the cargo AT the very
    market that provably buys it. The loop bails for the window, hold intact."""
    fleet, client = mods
    game = DockFailsAtBuyer({"COPPER_ORE": 15}, {BAD_MKT: FUEL_ONLY, BUYER: ORE_BUYER},
                            err=client.SpaceTradersError)
    _wire(fleet, monkeypatch, game, sellers=[BUYER])

    res = asyncio.run(fleet._mining_loop(SHIP, 10.0, AST, BAD_MKT))

    assert "sell recovery failed" in res
    assert game.jettisons == []                              # nothing destroyed at its buyer
    assert game.sells == []
    assert game.cargo["COPPER_ORE"] == 15                    # the haul survives the transient
    assert len(game.calls) < 25                              # a clean bail, not a retry storm


def test_refused_travel_to_the_buyer_never_jettisons_the_haul(mods, monkeypatch):
    """travel_to(target) returns False (drift-cap REFUSED — routine for a low-fuel
    drone): the buyer is KNOWN to exist, only this leg failed. Jettisoning here would
    destroy a sellable haul over travel — the loop must bail with the hold intact."""
    fleet, client = mods
    game = FakeGame({"COPPER_ORE": 15}, {BAD_MKT: FUEL_ONLY, BUYER: ORE_BUYER},
                    err=client.SpaceTradersError)
    monkeypatch.setattr(fleet.C, "call", game.call)
    game.scans = []

    async def travel(sym, dest, *, max_hops=12, log=None):
        if dest == BUYER:
            return False                                     # REFUSED — buyer out of range
        game.wp = dest
        return True

    async def good_markets(system, good):
        game.scans.append(good)
        return [], [BUYER]

    it = iter((0.0, 100.0))
    monkeypatch.setattr(fleet, "travel_to", travel)
    monkeypatch.setattr(fleet, "_now", lambda: next(it, 100.0))
    monkeypatch.setattr(fleet.T, "_good_markets", good_markets)

    res = asyncio.run(fleet._mining_loop(SHIP, 10.0, AST, BAD_MKT))

    assert "sell recovery failed" in res
    assert game.jettisons == []
    assert game.cargo["COPPER_ORE"] == 15


# ── jettison requires a per-good, scan-proven no-buyer ──────────────────────────────


def test_every_refused_good_gets_its_own_buyer_check(mods, monkeypatch):
    """Two refused goods: the biggest stack has a buyer (side-trip sells it), the tail
    scans to NO seller anywhere — only the tail is jettisoned, and only after ITS OWN
    scan proved no buyer. No refused good ever skips the existence check."""
    fleet, client = mods
    game = FakeGame({"COPPER_ORE": 12, "AMMONIA_ICE": 3},
                    {BAD_MKT: FUEL_ONLY, BUYER: ORE_BUYER}, err=client.SpaceTradersError)
    _wire(fleet, monkeypatch, game)

    async def good_markets(system, good):
        game.scans.append(good)
        return [], [BUYER] if good == "COPPER_ORE" else []

    monkeypatch.setattr(fleet.T, "_good_markets", good_markets)

    res = asyncio.run(fleet._mining_loop(SHIP, 10.0, AST, BAD_MKT))

    assert res.startswith("1 mining run(s)")
    assert game.scans == ["COPPER_ORE", "AMMONIA_ICE"]       # BOTH goods got the check
    assert (BUYER, "COPPER_ORE", 12) in game.sells
    assert game.jettisons == [("AMMONIA_ICE", 3)]            # proven no-buyer — and only it


def test_budget_spent_tail_with_a_known_buyer_is_held_not_jettisoned(mods, monkeypatch):
    """The pure-trap + mixed-yield shape: the assigned market buys NOTHING, the stop
    moves to a copper-only buyer (must_trade=∅ makes adoption legal), and the AMMONIA
    tail — whose buyer was proven in run 1 — is refused on every later run with the
    trip budget spent. It must ride along run after run, never be destroyed: 'budget
    spent' is a weaker fact than 'no buyer exists' and only the latter may jettison."""
    fleet, client = mods
    tail_mkt = "X1-FX92-TAIL"
    game = FakeGame({"COPPER_ORE": 12, "AMMONIA_ICE": 3},
                    {BAD_MKT: FUEL_ONLY, BUYER: ORE_BUYER,
                     tail_mkt: {"imports": [{"symbol": "AMMONIA_ICE"}],
                                "exports": [], "exchange": []}},
                    err=client.SpaceTradersError)
    dests = _wire(fleet, monkeypatch, game, clock=(0.0, 1.0, 2.0, 3.0, 100.0))

    async def good_markets(system, good):
        game.scans.append(good)
        return [], [tail_mkt] if good == "AMMONIA_ICE" else [BUYER]

    monkeypatch.setattr(fleet.T, "_good_markets", good_markets)
    monkeypatch.setattr(fleet.T, "st_extract",
                        MixedExtractor(game, {"COPPER_ORE": 12, "AMMONIA_ICE": 3}))

    res = asyncio.run(fleet._mining_loop(SHIP, 10.0, AST, BAD_MKT))

    assert res.startswith("3 mining run(s)")
    assert game.jettisons == []                              # the known-buyer tail SURVIVES
    copper = [(w, u) for w, g, u in game.sells if g == "COPPER_ORE"]
    assert copper == [(BUYER, 12), (BUYER, 12)]              # the adopted stop keeps earning
    assert game.cargo["AMMONIA_ICE"] == 3                    # held, not destroyed
    assert game.scans == ["COPPER_ORE", "AMMONIA_ICE"]       # scanned once each, then cached
    assert dests == [AST, BAD_MKT, BUYER, AST, BUYER, AST, BUYER]


def test_transient_buyer_scan_failure_spares_the_haul_then_recovers(mods, monkeypatch):
    """T._good_markets fails once (a waypoints-page 429): that is NOT proof of no
    buyer, so nothing is jettisoned — and because only a launched trip spends the
    budget, run 2's retried scan finds the buyer and the side-trip sells the haul."""
    fleet, client = mods
    game = FakeGame({"COPPER_ORE": 15}, {BAD_MKT: FUEL_ONLY, BUYER: ORE_BUYER},
                    err=client.SpaceTradersError)
    _wire(fleet, monkeypatch, game, clock=(0.0, 1.0, 100.0))

    async def good_markets(system, good):
        game.scans.append(good)
        if len(game.scans) == 1:
            raise client.SpaceTradersError("[429] rate limit exceeded")
        return [], [BUYER]

    monkeypatch.setattr(fleet.T, "_good_markets", good_markets)

    res = asyncio.run(fleet._mining_loop(SHIP, 10.0, AST, BAD_MKT))

    assert res.startswith("2 mining run(s)")
    assert game.jettisons == []                              # an unproven scan never destroys
    assert game.sells == [(BUYER, "COPPER_ORE", 15)]         # run 2 recovered the whole haul
    assert game.scans == ["COPPER_ORE", "COPPER_ORE"]        # failed once, retried once


# ── the zero-progress strike-out: no spin survives the refusal check ─────────────────


def test_listed_but_never_absorbing_market_strikes_out(mods, monkeypatch):
    """A market that LISTS the ore but never absorbs a unit (every sell [4604]s — a
    glut that won't clear): refused stays empty so no reroute/jettison ever arms, but
    three straight sell stops with no credits and no hold shrink end the window —
    haul kept, a handful of probing sell POSTs, no replay until the deadline (the
    CE5C shape with the refusal check passed)."""
    fleet, client = mods
    mkt = {"tradeGoods": [{"symbol": "COPPER_ORE", "tradeVolume": 5}],
           "imports": [{"symbol": "COPPER_ORE"}], "exports": [], "exchange": []}
    game = FakeGame({"COPPER_ORE": 15}, {BAD_MKT: mkt},
                    err=client.SpaceTradersError, sell_cap=0)
    _wire(fleet, monkeypatch, game, sellers=[BAD_MKT])
    counter = itertools.count()
    monkeypatch.setattr(fleet, "_now", lambda: float(next(counter)))

    res = asyncio.run(fleet._mining_loop(SHIP, 1e9, AST, BAD_MKT))

    assert "no sell progress" in res
    rejected = [p for m, p in game.calls if m == "POST" and p.endswith("/sell")]
    assert len(rejected) == 3                                # one probing chunk per run, thrice
    assert game.jettisons == []
    assert game.cargo["COPPER_ORE"] == 15                    # the haul survives the strike-out


def test_unreadable_sell_market_strikes_out(mods, monkeypatch):
    """The market GET fails every visit (no marketplace data at sell_wp): traded=None
    means every rejected sell lands in `kept` and no refusal evidence ever forms —
    the strike-out is the only guard left, and it must end the window instead of
    replaying full-inventory sell-400s run after run."""
    fleet, client = mods
    game = FakeGame({"COPPER_ORE": 15}, {}, err=client.SpaceTradersError)
    _wire(fleet, monkeypatch, game)
    counter = itertools.count()
    monkeypatch.setattr(fleet, "_now", lambda: float(next(counter)))

    res = asyncio.run(fleet._mining_loop(SHIP, 1e9, AST, BAD_MKT))

    assert "no sell progress" in res
    rejected = [p for m, p in game.calls if m == "POST" and p.endswith("/sell")]
    assert len(rejected) == 3
    assert game.jettisons == []                              # no proof — nothing destroyed
    assert game.cargo["COPPER_ORE"] == 15


class ConcurrentFleetGame(FakeGame):
    """The live norm: run_fleet sells every ship concurrently against ONE treasury,
    so any /my/agent read lands mid-window earnings from OTHER ships. A guard that
    measures progress off the shared balance sees phantom '+credits' here and never
    strikes out — the shape that defeated the credits-delta version of the guard."""

    async def call(self, method, path, **kw):
        if path == "/my/agent":
            self.credits += 100          # another ship's sale since the last read
        return await super().call(method, path, **kw)


def test_sell_all_here_books_only_this_ships_receipts(mods, monkeypatch):
    """Earnings come from the sell transactions' receipts, never a treasury bracket:
    with the fleet earning +100 on every balance read, a 5×50 sale must book exactly
    250 — and the sell path must not consult /my/agent at all."""
    fleet, client = mods
    game = ConcurrentFleetGame(
        {"IRON_ORE": 5},
        {BAD_MKT: {"imports": [{"symbol": "IRON_ORE"}], "exports": [], "exchange": []}},
        err=client.SpaceTradersError)
    game.wp = BAD_MKT
    monkeypatch.setattr(fleet.C, "call", game.call)

    earned, refused, kept = asyncio.run(fleet._sell_all_here(SHIP))

    assert earned == 250                                     # receipts, not the moving balance
    assert refused == {} and kept == {}
    assert [p for _, p in game.calls if p == "/my/agent"] == []


def test_strikeout_survives_concurrent_fleet_earnings(mods, monkeypatch):
    """The listed-but-never-absorbing spin under normal fleet load: other ships keep
    earning, but this ship's stops neither sell nor shrink the hold — the strike-out
    must still fire at 3, not replay rejected sells to the deadline on phantom
    global credits (the CE5C shape the guard exists to close)."""
    fleet, client = mods
    mkt = {"tradeGoods": [{"symbol": "COPPER_ORE", "tradeVolume": 5}],
           "imports": [{"symbol": "COPPER_ORE"}], "exports": [], "exchange": []}
    game = ConcurrentFleetGame({"COPPER_ORE": 15}, {BAD_MKT: mkt},
                               err=client.SpaceTradersError, sell_cap=0)
    _wire(fleet, monkeypatch, game, sellers=[BAD_MKT])
    counter = itertools.count()
    monkeypatch.setattr(fleet, "_now", lambda: float(next(counter)))

    res = asyncio.run(fleet._mining_loop(SHIP, 1e9, AST, BAD_MKT))

    assert "no sell progress" in res
    rejected = [p for m, p in game.calls if m == "POST" and p.endswith("/sell")]
    assert len(rejected) == 3                                # bounded even with the fleet earning
    assert "+0 cr" in res                                    # other ships' sales never booked as ours
    assert game.cargo["COPPER_ORE"] == 15


def test_unreadable_market_strikeout_survives_concurrent_fleet_earnings(mods, monkeypatch):
    """Same fleet-load pressure on the other strike-out-only spin: the market GET
    fails every visit (traded=None ⇒ full-inventory sell probes, all rejected).
    Three stalls must end the window regardless of the treasury ticking upward."""
    fleet, client = mods
    game = ConcurrentFleetGame({"COPPER_ORE": 15}, {}, err=client.SpaceTradersError)
    _wire(fleet, monkeypatch, game)
    counter = itertools.count()
    monkeypatch.setattr(fleet, "_now", lambda: float(next(counter)))

    res = asyncio.run(fleet._mining_loop(SHIP, 1e9, AST, BAD_MKT))

    assert "no sell progress" in res
    assert len([p for m, p in game.calls if m == "POST" and p.endswith("/sell")]) == 3
    assert game.jettisons == []
    assert game.cargo["COPPER_ORE"] == 15


def test_siphon_strikeout_survives_concurrent_fleet_earnings(mods, monkeypatch):
    fleet, client = mods
    mkt = {"tradeGoods": [{"symbol": "HYDROCARBON", "tradeVolume": 5}],
           "imports": [{"symbol": "HYDROCARBON"}], "exports": [], "exchange": []}
    game = ConcurrentFleetGame({"HYDROCARBON": 15}, {BAD_MKT: mkt},
                               err=client.SpaceTradersError, sell_cap=0)
    _wire(fleet, monkeypatch, game, sellers=[BAD_MKT])
    counter = itertools.count()
    monkeypatch.setattr(fleet, "_now", lambda: float(next(counter)))

    res = asyncio.run(fleet._siphon_loop(SHIP, 1e9, "X1-FX92-GG", BAD_MKT))

    assert "no sell progress" in res
    assert game.cargo["HYDROCARBON"] == 15


def test_good_markets_sell_side_includes_exchange(mods, monkeypatch):
    """An EXCHANGE listing takes sells too. Imports-only on the sell side left the
    runtime reroute blind to exchange buyers (classic outpost goods like QUARTZ_SAND) —
    jettisoning a tail an in-system market provably buys — and contradicted the
    assignment pool's imports∪exchange definition of a buying market."""
    fleet, _ = mods
    markets = {
        "X1-FX92-EXCH": {"imports": [], "exports": [],
                         "exchange": [{"symbol": "QUARTZ_SAND"}]},
        "X1-FX92-IMP": {"imports": [{"symbol": "QUARTZ_SAND"}],
                        "exports": [], "exchange": []},
    }

    async def call(method, path, **kw):
        if path.endswith("/waypoints"):
            return [{"symbol": w} for w in markets]
        return markets[path.rsplit("/", 2)[-2]]

    monkeypatch.setattr(fleet.T, "call", call)

    buy, sell = asyncio.run(fleet.T._good_markets("X1-FX92", "QUARTZ_SAND"))

    assert set(sell) == {"X1-FX92-EXCH", "X1-FX92-IMP"}      # both take a sell
    assert buy == ["X1-FX92-EXCH"]                           # exchange still a buy source too


def test_good_markets_sees_buyers_past_the_first_waypoint_page(mods, monkeypatch):
    """21 marketplaces, the ONLY importer 21st: a one-page scan (the API caps a page
    at 20) returned sellers=[] and that empty list was recorded as jettison PROOF —
    cargo with a legal in-system buyer destroyed. The scan must walk every page
    before an empty sell side may count as evidence of absence."""
    fleet, _ = mods
    wps = [f"X1-FX92-M{i:02d}" for i in range(21)]
    markets = {w: {"imports": [], "exports": [], "exchange": []} for w in wps}
    markets[wps[-1]] = {"imports": [{"symbol": "COPPER_ORE"}], "exports": [], "exchange": []}

    async def call(method, path, **kw):
        if path.endswith("/waypoints"):
            page = (kw.get("params") or {}).get("page", 1)
            return [{"symbol": w} for w in wps[(page - 1) * 20:page * 20]]
        return markets[path.rsplit("/", 2)[-2]]

    monkeypatch.setattr(fleet.T, "call", call)

    buy, sell = asyncio.run(fleet.T._good_markets("X1-FX92", "COPPER_ORE"))

    assert sell == [wps[-1]]                                 # the page-2 importer is seen
    assert buy == []


def test_good_markets_page_cap_reads_as_unproven_not_as_no_buyer(mods, monkeypatch):
    """A system so big the scan hits the page cap: the list may be incomplete, so an
    empty sell side is NOT proof of absence — the helper must raise (every caller
    treats an error as 'unproven, spare the cargo'), never return a clean []."""
    fleet, client = mods
    wps = [f"X1-FX92-M{i:03d}" for i in range(240)]          # 12 full pages, maybe more
    market_gets: list = []

    async def call(method, path, **kw):
        if path.endswith("/waypoints"):
            page = (kw.get("params") or {}).get("page", 1)
            return [{"symbol": w} for w in wps[(page - 1) * 20:page * 20]]
        market_gets.append(path)
        return {"imports": [], "exports": [], "exchange": []}

    monkeypatch.setattr(fleet.T, "call", call)

    with pytest.raises(client.SpaceTradersError):
        asyncio.run(fleet.T._good_markets("X1-FX92", "COPPER_ORE"))

    assert market_gets == []                                 # bailed before burning 240 GETs


def test_good_markets_market_get_failure_reads_as_unproven_not_as_no_buyer(mods, monkeypatch):
    """The page-cap hole one level down: every waypoint page arrives, but the sole
    importer's own market GET fails (an exhausted-retries 429 — the scan is the
    engine's burstiest call pattern on the fleet's shared budget). Silently skipping
    that market returned a CLEAN sell=[] that was cached as jettison proof for the
    whole window — the scan must raise when ANY market went unread."""
    fleet, client = mods

    async def call(method, path, **kw):
        if path.endswith("/waypoints"):
            return [{"symbol": BAD_MKT}, {"symbol": BUYER}]
        if path.rsplit("/", 2)[-2] == BUYER:
            raise client.SpaceTradersError("[429] rate limited — gave up after retries")
        return FUEL_ONLY

    monkeypatch.setattr(fleet.T, "call", call)

    with pytest.raises(client.SpaceTradersError):
        asyncio.run(fleet.T._good_markets("X1-FX92", "COPPER_ORE"))


class ScanGapGame(FakeGame):
    """FakeGame whose BUYER market GET fails exactly once — the truncated-scan shape:
    waypoint pages complete, one per-market read lost to a transient."""

    def __init__(self, *args, **kw):
        super().__init__(*args, **kw)
        self.buyer_gets = 0

    async def call(self, method, path, **kw):
        if path.endswith("/waypoints"):
            self.calls.append((method, path))
            return [{"symbol": BAD_MKT}, {"symbol": BUYER}]
        if path.endswith("/market") and path.rsplit("/", 2)[-2] == BUYER:
            self.buyer_gets += 1
            if self.buyer_gets == 1:
                raise self.err("[429] rate limited — gave up after retries")
        return await super().call(method, path, **kw)


def test_transient_market_get_inside_the_scan_spares_the_haul_then_recovers(mods, monkeypatch):
    """End to end against the REAL T._good_markets (no scan seam): run 1's buyer scan
    loses the sole importer's market GET to a one-off 429, so the scan is unproven —
    nothing may be jettisoned or cached as proof — and run 2's retried scan finds the
    buyer and the side-trip recovers the whole haul."""
    fleet, client = mods
    game = ScanGapGame({"COPPER_ORE": 15}, {BAD_MKT: FUEL_ONLY, BUYER: ORE_BUYER},
                       err=client.SpaceTradersError)
    monkeypatch.setattr(fleet.C, "call", game.call)
    monkeypatch.setattr(fleet.T, "call", game.call)      # _good_markets calls tools.call

    async def travel(sym, dest, *, max_hops=12, log=None):
        game.wp = dest
        return True

    it = iter((0.0, 1.0, 100.0))
    monkeypatch.setattr(fleet, "travel_to", travel)
    monkeypatch.setattr(fleet, "_now", lambda: next(it, 100.0))

    res = asyncio.run(fleet._mining_loop(SHIP, 10.0, AST, BAD_MKT))

    assert res.startswith("2 mining run(s)")
    assert game.jettisons == []                          # a truncated scan never destroys
    assert game.sells == [(BUYER, "COPPER_ORE", 15)]     # run 2 recovered the whole haul
    scans = [p for m, p in game.calls if p.endswith("/waypoints")]
    assert len(scans) == 2                               # failed scan NOT cached — retried once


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
