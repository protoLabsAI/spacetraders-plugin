"""FUEL_STATION is a waypoint TYPE, not a trait — querying ?traits=FUEL_STATION 422s
(live: 157 rejects in one protoTrader session, so _nearest_fuel never found a station:
st_travel's low-fuel reroute errored and fleet's _reachable guard degraded to always-True).
_nearest_fuel and st_waypoints must route type-like filters through ?type=."""

from __future__ import annotations

import asyncio
import importlib
from pathlib import Path

import pytest

testkit = pytest.importorskip("graph.plugins.testkit")
ROOT = Path(__file__).resolve().parent


@pytest.fixture(scope="module")
def tools():
    pkg = testkit.load_plugin(ROOT, "spacetraders")
    return importlib.import_module(f"{pkg.__name__}.tools")


def _capture(seen: list, waypoints: list):
    async def fake_call(method, path, **kw):
        if "/waypoints" in path:
            seen.append(kw.get("params") or {})
            return waypoints
        return {}
    return fake_call


def test_nearest_fuel_queries_type_not_traits(tools, monkeypatch):
    seen: list = []
    stations = [{"symbol": "X1-FX92-B6", "type": "FUEL_STATION", "x": 121, "y": 148}]
    monkeypatch.setattr(tools, "call", _capture(seen, stations))
    tools._COORDS.update({"X1-FX92-B6": (121, 148), "X1-FX92-A1": (0, 0)})

    best = asyncio.run(tools._nearest_fuel("X1-FX92", "X1-FX92-A1"))

    assert best is not None and best[0] == "X1-FX92-B6"
    assert seen and seen[0].get("type") == "FUEL_STATION"
    assert "traits" not in seen[0]


def test_waypoints_routes_types_to_type_param(tools, monkeypatch):
    seen: list = []
    monkeypatch.setattr(tools, "call", _capture(seen, []))

    asyncio.run(tools.st_waypoints.ainvoke({"system": "X1-FX92", "trait": "FUEL_STATION"}))
    asyncio.run(tools.st_waypoints.ainvoke({"system": "X1-FX92", "trait": "asteroid"}))
    asyncio.run(tools.st_waypoints.ainvoke({"system": "X1-FX92", "trait": "MARKETPLACE"}))

    assert seen[0].get("type") == "FUEL_STATION" and "traits" not in seen[0]
    assert seen[1].get("type") == "ASTEROID" and "traits" not in seen[1]
    assert seen[2].get("traits") == "MARKETPLACE" and "type" not in seen[2]


def test_waypoints_flags_fuel_station_by_type(tools, monkeypatch):
    wps = [{"symbol": "X1-FX92-B6", "type": "FUEL_STATION", "x": 121, "y": 148,
            "traits": [{"symbol": "MARKETPLACE"}]}]
    monkeypatch.setattr(tools, "call", _capture([], wps))

    out = asyncio.run(tools.st_waypoints.ainvoke({"system": "X1-FX92", "trait": "FUEL_STATION"}))

    assert "fuel" in out and "market" in out
