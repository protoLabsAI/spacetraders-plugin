"""Autopilot marketplace scan (v2.7 fix, fleet._market_scan — host-only via testkit).

The window-open scan feeds two surfaces: ``market_wps`` (scout coverage + the per-window
price refresh) and ``_WP_COORDS`` (the time-aware lane score + the ride-along picker's
proven-nearby sinks). A single limit-20 GET silently truncated BOTH in a >20-marketplace
system — the documented live shape that already hardened ``_good_markets`` ("the only
importer sat on page 2") — so every page-2 market's routes ranked as unknown-distance for
the process lifetime while the sqlite price map kept recording them. Driven END TO END
through the real ``_market_scan`` and ``_ranked_routes`` (the v2.4.2 glue lesson: the
paginated helper being pure-tested elsewhere is not evidence the engine wires it in).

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

SYSTEM = "X1-T7"
# Page 1 (a full 20 → the scan must keep going) carries the near FUEL lane; page 2
# carries the IRON lane a limit-20 scan never sees.
NEAR_EXP, NEAR_IMP = "X1-T7-A1", "X1-T7-B1"
P2_EXP, P2_IMP = "X1-T7-P2E", "X1-T7-P2I"
FILLERS = [f"X1-T7-F{i:02d}" for i in range(18)]
PAGE1 = ([{"symbol": NEAR_EXP, "x": 0, "y": 0}, {"symbol": NEAR_IMP, "x": 0, "y": 10}]
         + [{"symbol": s, "x": 50 + i, "y": 50} for i, s in enumerate(FILLERS)])
PAGE2 = [{"symbol": P2_EXP, "x": 0, "y": 300}, {"symbol": P2_IMP, "x": 0, "y": 310}]


@pytest.fixture(scope="module")
def mods():
    """Import fleet + prices + routes through testkit (same host-root shim as
    test_contract_fallback / test_ride_along)."""
    import graph
    host_root = str(Path(graph.__file__).resolve().parents[1])
    saved = sys.modules.pop("events", None)
    sys.path.insert(0, host_root)
    try:
        pkg = testkit.load_plugin(ROOT, "spacetraders")
        fleet = importlib.import_module(f"{pkg.__name__}.fleet")
        prices = importlib.import_module(f"{pkg.__name__}.prices")
        routes = importlib.import_module(f"{pkg.__name__}.routes")
    finally:
        sys.path.remove(host_root)
        sys.modules.pop("events", None)
        if saved is not None:
            sys.modules["events"] = saved
    return fleet, prices, routes


async def _paged_waypoints(method, path, **kw):
    assert path == f"/systems/{SYSTEM}/waypoints"
    params = kw.get("params") or {}
    assert params.get("limit") == 20          # the helper's page size, not a one-shot
    return {1: PAGE1, 2: PAGE2}.get(params.get("page"), [])


def _good(symbol, gtype, *, purchase=None, sell=None, vol=10, supply="MODERATE"):
    return {"symbol": symbol, "type": gtype, "purchasePrice": purchase,
            "sellPrice": sell, "tradeVolume": vol, "supply": supply}


# The recorded price map: a near FUEL lane worth 2400/visit on page-1 waypoints, and a
# mediocre IRON lane (150/visit) whose endpoints only a PAGINATED scan maps.
PRICE_MAP = [
    {"waypointSymbol": NEAR_EXP, "tradeGoods": [_good("FUEL", "EXPORT", purchase=10, vol=60)]},
    {"waypointSymbol": NEAR_IMP, "tradeGoods": [_good("FUEL", "IMPORT", sell=50, supply="SCARCE")]},
    {"waypointSymbol": P2_EXP, "tradeGoods": [_good("IRON", "EXPORT", purchase=10, vol=10)]},
    {"waypointSymbol": P2_IMP, "tradeGoods": [_good("IRON", "IMPORT", sell=25, supply="SCARCE")]},
]


class _K:
    VALS = {"min_margin": 1, "sink_supply_cutoff": "ABUNDANT", "route_max_age": 900.0}

    def get(self, name):
        return self.VALS.get(name)


def test_market_scan_paginates_and_caches_page_2_coords(mods, monkeypatch):
    fleet, _, _ = mods
    monkeypatch.setattr(fleet.T, "call", _paged_waypoints)   # _all_waypoints' seam
    monkeypatch.setattr(fleet, "_WP_COORDS", {})

    market_wps = asyncio.run(fleet._market_scan(SYSTEM))

    assert len(market_wps) == 22                             # both pages, not the first 20
    assert P2_EXP in market_wps and P2_IMP in market_wps
    assert fleet._WP_COORDS[P2_EXP] == (0, 300)              # page-2 coords cached too
    assert fleet._WP_COORDS[NEAR_IMP] == (0, 10)


def test_scanned_coords_keep_the_ranking_commensurable_end_to_end(mods, monkeypatch):
    """The composed defect: a limit-20 scan left the page-2 lane coord-unmapped, and the
    raw-base fallback then scored it 150 credits/VISIT against the mapped lane's ~62
    credits/SECOND — a ~16×-worse route took the top slot and the haulers. After the
    paginated scan + penalty-distance fallback, the real winner ranks first."""
    fleet, prices, routes = mods
    monkeypatch.setattr(fleet.T, "call", _paged_waypoints)

    async def market_get(method, path, **kw):
        return {}                                            # nothing lit → no re-record

    async def no_remember(*a, **kw):
        return None

    monkeypatch.setattr(fleet.C, "call", market_get)
    monkeypatch.setattr(fleet, "_WP_COORDS", {})
    monkeypatch.setattr(fleet, "_ROUTE_CACHE", {"at": -1e9, "routes": []})
    monkeypatch.setattr(fleet, "KNOBS", _K())
    monkeypatch.setattr(prices, "price_map", lambda system, max_age=900.0: list(PRICE_MAP))
    monkeypatch.setattr(routes, "remember_route", no_remember)

    async def run():
        market_wps = await fleet._market_scan(SYSTEM)
        return await fleet._ranked_routes(SYSTEM, market_wps)

    ranked = asyncio.run(run())

    assert [r["good"] for r in ranked] == ["FUEL", "IRON"]   # 2400/visit near lane wins
    # both lanes are mapped now, so both scores are credits/second — one unit, one list
    assert all(r["score"] < 100 for r in ranked)
