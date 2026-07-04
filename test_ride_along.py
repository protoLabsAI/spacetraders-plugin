"""Contract ride-along (v2.7, fleet.job_contract — host-only via testkit).

The research round's "never fly half-empty": after the contract units are aboard and
before the buy market is departed, spare hold room carries a good the CURRENT market
exports and the DELIVERY stop imports — sold right after the delivery lands. Driven END
TO END through ``job_contract`` (the v2.4.2 glue lesson): the picker being pure-tested in
test_analysis.py is not evidence the contract loop loads, hauls, and realizes it.

The invariants under test:
  * the ride-along BUYS only when margin (min_margin), space (spare room) and budget
    (reserve_floor riding into ``_buy`` as the hard floor) all allow;
  * it is sold AFTER the contract delivery, never before (the contract owns the leg);
  * any ride-along failure — no pick, a dead price map, a refused buy — degrades to the
    PLAIN contract flow: same deliveries, same fulfillment, nothing blocked or delayed.

Mocked at the API seam; no network, no plan/price file I/O.
"""

from __future__ import annotations

import asyncio
import importlib
import sys
from pathlib import Path

import pytest

testkit = pytest.importorskip("graph.plugins.testkit")
ROOT = Path(__file__).resolve().parent

SHIP = "PT-LEAD-1"
SYSTEM = "X1-RS7"
HQ = "X1-RS7-A1"
BUY_WP = "X1-RS7-B1"      # exports the contract good AND the ride-along candidate
DELIV = "X1-RS7-C3"       # the contract delivery stop; imports the ride-along good
CID = "ct-1"
GOOD = "IRON"             # the contract good
RIDE = "TOOLS"            # the ride-along candidate


@pytest.fixture(scope="module")
def mods():
    """Import fleet + prices through testkit (same host-root shim as test_contract_fallback)."""
    import graph
    host_root = str(Path(graph.__file__).resolve().parents[1])
    saved = sys.modules.pop("events", None)
    sys.path.insert(0, host_root)
    try:
        pkg = testkit.load_plugin(ROOT, "spacetraders")
        fleet = importlib.import_module(f"{pkg.__name__}.fleet")
        prices = importlib.import_module(f"{pkg.__name__}.prices")
    finally:
        sys.path.remove(host_root)
        sys.modules.pop("events", None)
        if saved is not None:
            sys.modules["events"] = saved
    return fleet, prices


class _K:
    """KNOBS stand-in — exact values so the guard math is deterministic."""

    VALS = {"min_margin": 10, "reserve_floor": 0, "max_spend_frac": 0.5,
            "route_max_age": 900.0, "sink_volume_mult": 1.0}

    def __init__(self, **over):
        self.vals = {**self.VALS, **over}

    def get(self, name):
        return self.vals.get(name)


class ContractGame:
    """API seam for one procurement contract: req units of GOOD from BUY_WP to DELIV.
    BUY_WP's live market exports GOOD @100 and RIDE @50; DELIV imports RIDE @120.
    Every purchase/sell/delivery is journaled on ``events`` so ORDER is assertable."""

    def __init__(self, *, cap=20, credits=100_000, req=10):
        self.cap, self.credits, self.req = cap, credits, req
        self.wp = HQ
        self.inv: dict = {}
        self.fulfilled_units = 0
        self.events: list = []          # ("buy"|"sell"|"deliver", good, units, waypoint)

    def contract(self):
        return {"id": CID, "accepted": True, "fulfilled": self.fulfilled_units >= self.req,
                "terms": {"deliver": [{"tradeSymbol": GOOD, "destinationSymbol": DELIV,
                                       "unitsRequired": self.req,
                                       "unitsFulfilled": self.fulfilled_units}],
                          "payment": {"onAccepted": 1_000, "onFulfilled": 9_000}}}

    def ship(self):
        units = sum(self.inv.values())
        return {"symbol": SHIP,
                "nav": {"status": "DOCKED", "waypointSymbol": self.wp, "systemSymbol": SYSTEM},
                "cargo": {"units": units, "capacity": self.cap,
                          "inventory": [{"symbol": g, "units": u}
                                        for g, u in self.inv.items() if u > 0]},
                "fuel": {"capacity": 400, "current": 400}, "mounts": []}

    def market(self, wp):
        if wp == BUY_WP:
            return {"tradeGoods": [
                {"symbol": GOOD, "type": "EXPORT", "purchasePrice": 100, "sellPrice": 90,
                 "tradeVolume": 40, "supply": "HIGH"},
                {"symbol": RIDE, "type": "EXPORT", "purchasePrice": 50, "sellPrice": 45,
                 "tradeVolume": 40, "supply": "HIGH"}]}
        if wp == DELIV:
            return {"tradeGoods": [
                {"symbol": RIDE, "type": "IMPORT", "purchasePrice": 130, "sellPrice": 120,
                 "tradeVolume": 40, "supply": "SCARCE"}]}
        return {"tradeGoods": []}

    def price(self, wp, good):
        g = next((x for x in self.market(wp)["tradeGoods"] if x["symbol"] == good), None)
        return g or {}

    async def call(self, method, path, **kw):
        if path == "/my/contracts":
            return [self.contract()]
        if path == f"/my/ships/{SHIP}":
            return self.ship()
        if path == "/my/agent":
            return {"credits": self.credits}
        if path.endswith("/dock") or path.endswith("/orbit"):
            return {}
        if path.endswith("/market"):
            return self.market(path.split("/")[-2])
        if path == f"/my/ships/{SHIP}/purchase":
            g, u = kw["json"]["symbol"], kw["json"]["units"]
            p = self.price(self.wp, g).get("purchasePrice")
            assert p is not None, f"bought {g} at {self.wp} which doesn't sell it"
            self.inv[g] = self.inv.get(g, 0) + u
            self.credits -= u * p
            self.events.append(("buy", g, u, self.wp))
            return {"transaction": {"units": u, "pricePerUnit": p, "totalPrice": u * p}}
        if path == f"/my/ships/{SHIP}/sell":
            g, u = kw["json"]["symbol"], kw["json"]["units"]
            p = self.price(self.wp, g).get("sellPrice") or 0
            self.inv[g] = self.inv.get(g, 0) - u
            self.credits += u * p
            self.events.append(("sell", g, u, self.wp))
            return {"transaction": {"units": u, "pricePerUnit": p, "totalPrice": u * p}}
        if path == f"/my/contracts/{CID}/deliver":
            g, u = kw["json"]["tradeSymbol"], kw["json"]["units"]
            self.inv[g] = self.inv.get(g, 0) - u
            self.fulfilled_units += u
            self.events.append(("deliver", g, u, self.wp))
            return {}
        if path == f"/my/contracts/{CID}/fulfill":
            return {"agent": {"credits": self.credits}}
        raise AssertionError(f"unexpected API call {method} {path}")


PRICE_MAP = [{"waypointSymbol": DELIV,
              "tradeGoods": [{"symbol": RIDE, "type": "IMPORT", "purchasePrice": 130,
                              "sellPrice": 120, "tradeVolume": 40, "supply": "SCARCE"}]}]


def _wire(fleet, prices, monkeypatch, game, *, knobs=None, price_map=PRICE_MAP):
    monkeypatch.setattr(fleet.C, "call", game.call)
    monkeypatch.setattr(fleet, "KNOBS", knobs or _K())
    monkeypatch.setattr(fleet, "_WP_COORDS", {})

    async def travel(sym, dest, *, max_hops=12, log=None):
        game.wp = dest
        return True

    async def good_markets(system, good):
        return [BUY_WP], []

    monkeypatch.setattr(fleet, "travel_to", travel)
    monkeypatch.setattr(fleet.T, "_good_markets", good_markets)
    if isinstance(price_map, Exception):
        def broken(system, max_age=3600.0):
            raise price_map
        monkeypatch.setattr(prices, "price_map", broken)
    else:
        monkeypatch.setattr(prices, "price_map", lambda system, max_age=3600.0: list(price_map))
    return lambda: asyncio.run(fleet.job_contract(SHIP, CID))


def test_ride_along_fills_spare_room_and_sells_after_the_delivery(mods, monkeypatch):
    fleet, prices = mods
    game = ContractGame(cap=20, req=10)                    # 10 spare units after the load
    run = _wire(fleet, prices, monkeypatch, game)

    out = run()

    assert out.startswith("fulfilled")
    # contract load (10×IRON) first, then the ride-along fills the spare 10
    assert ("buy", GOOD, 10, BUY_WP) in game.events
    assert ("buy", RIDE, 10, BUY_WP) in game.events
    # ...and the ride-along is realized at the delivery stop AFTER the delivery lands
    assert game.events.index(("deliver", GOOD, 10, DELIV)) \
        < game.events.index(("sell", RIDE, 10, DELIV))


def test_no_spare_room_means_no_ride_along(mods, monkeypatch):
    fleet, prices = mods
    game = ContractGame(cap=10, req=10)                    # the contract load IS the hold
    run = _wire(fleet, prices, monkeypatch, game)

    out = run()

    assert out.startswith("fulfilled")
    assert not [e for e in game.events if e[1] == RIDE]    # space guard held


def test_margin_below_the_floor_means_no_ride_along(mods, monkeypatch):
    fleet, prices = mods
    game = ContractGame(cap=20, req=10)
    run = _wire(fleet, prices, monkeypatch, game, knobs=_K(min_margin=100))   # 70 < 100

    out = run()

    assert out.startswith("fulfilled")
    assert not [e for e in game.events if e[1] == RIDE]    # margin guard held


def test_budget_floor_blocks_the_ride_along_buy(mods, monkeypatch):
    # reserve_floor rides into _buy as the hard cash floor: after the 1,000 cr contract
    # load the treasury sits at 99,000 — below the 100k floor, so not one ride-along
    # unit may be bought, and the contract still fulfills untouched.
    fleet, prices = mods
    game = ContractGame(cap=20, req=10, credits=100_000)
    run = _wire(fleet, prices, monkeypatch, game, knobs=_K(reserve_floor=100_000))

    out = run()

    assert out.startswith("fulfilled")
    assert ("buy", GOOD, 10, BUY_WP) in game.events        # the contract leg was untouched
    assert not [e for e in game.events if e[1] == RIDE]    # budget guard held


def test_dead_price_map_degrades_to_the_plain_contract_flow(mods, monkeypatch):
    # A failure ANYWHERE in the ride-along path (here: the price store raising) must
    # cost nothing — same deliveries, same fulfillment, no ride cargo.
    fleet, prices = mods
    game = ContractGame(cap=20, req=10)
    run = _wire(fleet, prices, monkeypatch, game, price_map=RuntimeError("price store down"))

    out = run()

    assert out.startswith("fulfilled")
    assert ("deliver", GOOD, 10, DELIV) in game.events
    assert not [e for e in game.events if e[1] == RIDE]


def test_no_import_overlap_at_the_delivery_stop_means_plain_flow(mods, monkeypatch):
    fleet, prices = mods
    game = ContractGame(cap=20, req=10)
    run = _wire(fleet, prices, monkeypatch, game,
                price_map=[{"waypointSymbol": DELIV,
                            "tradeGoods": [{"symbol": "GOLD", "type": "IMPORT",
                                            "purchasePrice": 900, "sellPrice": 880,
                                            "tradeVolume": 5, "supply": "SCARCE"}]}])

    out = run()

    assert out.startswith("fulfilled")
    assert not [e for e in game.events if e[1] == RIDE]
