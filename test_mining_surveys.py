"""Survey-fed mining + the extract-409 retry (v2.7, fleet.py — host-only via testkit).

Two research-round upgrades to the mining path, both driven END TO END through
``_mining_loop`` (the v2.4.2 lesson: a pure helper can pass while the glue ships broken):

  * SURVEYS — a hull with a ``MOUNT_SURVEYOR_*`` charts its rock once per fill cycle and
    every extract targets the best cached survey ({"survey": …} on the POST). Surveys
    expire/exhaust server-side, so a survey-shaped rejection drops the dead chart and
    falls back to a PLAIN extract in the same swing — survey trouble never costs a
    window. No surveyor mount ⇒ plain extraction exactly as before.
  * 409 RETRY — a rejected extract that is the cooldown-skew shape ([4000]/HTTP 409;
    LIVE: five in one night, each killing the miner's window via the bail-on-reject
    guard) waits the cooldown out and retries ONCE; a second consecutive rejection — or
    any other rejection class — stays terminal (the J58 guard must not weaken).

Loops are mocked at the API seam; no network, no plan file I/O.
"""

from __future__ import annotations

import asyncio
import importlib
import sys
from pathlib import Path

import pytest

testkit = pytest.importorskip("graph.plugins.testkit")
ROOT = Path(__file__).resolve().parent

SHIP = "PT-MINER-1"
ROCK = "X1-RS7-XA1"
MARKET = "X1-RS7-B2"


@pytest.fixture(scope="module")
def mods():
    """Import fleet through testkit (same host-root shim as test_contract_fallback)."""
    import graph
    host_root = str(Path(graph.__file__).resolve().parents[1])
    saved = sys.modules.pop("events", None)
    sys.path.insert(0, host_root)
    try:
        pkg = testkit.load_plugin(ROOT, "spacetraders")
        fleet = importlib.import_module(f"{pkg.__name__}.fleet")
        client = importlib.import_module(f"{pkg.__name__}.client")
    finally:
        sys.path.remove(host_root)
        sys.modules.pop("events", None)
        if saved is not None:
            sys.modules["events"] = saved
    return fleet, client


SURVEY = {"signature": f"{ROCK}-SIG1", "symbol": ROCK, "size": "LARGE",
          "deposits": [{"symbol": "IRON_ORE"}], "expiration": "2099-01-01T00:00:00Z"}


class MiningGame:
    """API seam for the mining loop: a ship whose hold fills 5 units per extract, a
    survey endpoint that hands out SURVEY, and an extract endpoint whose behaviour is
    scripted per test (yield / reject)."""

    def __init__(self, client, *, mounts, cap=10, survey_extract_errors=(), survey_errors=()):
        self._err = client.SpaceTradersError
        self.mounts = mounts
        self.cap = cap
        self.units = 0
        self.survey_calls = 0
        self.extract_bodies: list = []       # json body of every direct extract POST
        self.survey_extract_errors = list(survey_extract_errors)
        self.survey_errors = list(survey_errors)   # rejections scripted onto the SURVEY POST

    def ship(self):
        return {"symbol": SHIP,
                "nav": {"status": "IN_ORBIT", "waypointSymbol": ROCK, "systemSymbol": "X1-RS7"},
                "cargo": {"units": self.units, "capacity": self.cap,
                          "inventory": ([{"symbol": "IRON_ORE", "units": self.units}]
                                        if self.units else [])},
                "cooldown": {"remainingSeconds": 0},
                "fuel": {"capacity": 0, "current": 0},
                "mounts": [{"symbol": m} for m in self.mounts]}

    async def call(self, method, path, **kw):
        if path == f"/my/ships/{SHIP}":
            return self.ship()
        if path.endswith("/orbit") or path.endswith("/dock"):
            return {}
        if path == f"/my/ships/{SHIP}/survey":
            self.survey_calls += 1
            if self.survey_errors:
                raise self._err(self.survey_errors.pop(0))
            return {"surveys": [dict(SURVEY)], "cooldown": {"remainingSeconds": 1}}
        if path == f"/my/ships/{SHIP}/extract":
            self.extract_bodies.append(kw.get("json"))
            if self.survey_extract_errors:
                raise self._err(self.survey_extract_errors.pop(0))
            self.units += 5
            return {"extraction": {"yield": {"symbol": "IRON_ORE", "units": 5}},
                    "cooldown": {"remainingSeconds": 1}, "cargo": self.ship()["cargo"]}
        raise AssertionError(f"unexpected API call {method} {path}")


class FakeExtractTool:
    """Stand-in for tools.st_extract (the PLAIN extract path): scripted outputs, and a
    success mutates the game's hold exactly like the real yield would."""

    def __init__(self, game, outputs=()):
        self.game, self.outputs, self.calls = game, list(outputs), 0

    async def ainvoke(self, args):
        self.calls += 1
        out = self.outputs.pop(0) if self.outputs else f"{SHIP} extracted 5×IRON_ORE | cooldown 1s"
        if "extracted" in out:
            self.game.units += 5
        return out


def _wire(fleet, monkeypatch, game, *, clock, tool=None):
    monkeypatch.setattr(fleet.C, "call", game.call)
    monkeypatch.setattr(fleet, "_ASTEROID_SURVEYS", {})    # module cache — isolate tests
    # Record every skew-wait the loop asks for (proving the glue hands the REJECTION
    # text to the parser) while returning 0 so the suite never actually sleeps.
    game.conflict_waits = []
    monkeypatch.setattr(fleet, "_conflict_wait_s",
                        lambda out: game.conflict_waits.append(out) or 0.0)

    async def travel(sym, dest, *, max_hops=12, log=None):
        return True

    async def sell_stop(sym, market, *, allow_reroute, buyers, log=None):
        return 100, None, True, False                       # sold the haul, no drama

    it = iter(clock)
    monkeypatch.setattr(fleet, "travel_to", travel)
    monkeypatch.setattr(fleet, "_sell_stop", sell_stop)
    monkeypatch.setattr(fleet, "_now", lambda: next(it, clock[-1]))
    if tool is not None:
        monkeypatch.setattr(fleet.T, "st_extract", tool)
    return lambda: asyncio.run(fleet._mining_loop(SHIP, 50.0, ROCK, MARKET))


LASER = "MOUNT_MINING_LASER_I"
SURVEYOR = "MOUNT_SURVEYOR_II"


def test_surveyor_hull_charts_once_and_every_extract_targets_the_survey(mods, monkeypatch):
    fleet, client = mods
    game = MiningGame(client, mounts=[LASER, SURVEYOR])
    tool = FakeExtractTool(game)
    run = _wire(fleet, monkeypatch, game, clock=(0.0, 1.0, 2.0, 100.0), tool=tool)

    out = run()

    assert "1 mining run" in out
    assert game.survey_calls == 1                          # one chart per fill cycle
    # both swings went through the DIRECT survey-targeted extract, not the plain tool
    assert tool.calls == 0
    assert [b["survey"]["signature"] for b in game.extract_bodies] == [SURVEY["signature"]] * 2


def test_spent_survey_falls_back_to_plain_extract_in_the_same_swing(mods, monkeypatch):
    # The API is the arbiter of expiry/exhaustion: a survey-shaped rejection drops the
    # dead chart and the SAME swing mines plain — never a bail, never a lost window.
    fleet, client = mods
    game = MiningGame(client, mounts=[LASER, SURVEYOR],
                      survey_extract_errors=["[4224] Ship survey has been exhausted."])
    tool = FakeExtractTool(game)
    run = _wire(fleet, monkeypatch, game, clock=(0.0, 1.0, 2.0, 100.0), tool=tool)

    out = run()

    assert "1 mining run" in out                           # window completed regardless
    assert tool.calls == 2                                 # both swings landed plain
    assert game.extract_bodies == [{"survey": dict(SURVEY)}]   # the one rejected attempt


def test_survey_cooldown_409_gets_one_retry_then_charts_the_rock(mods, monkeypatch):
    # The survey shares the extract cooldown, so the same seconds-wide skew that 409s an
    # extract 409s the survey (LIVE: the first survey-fed dig charted NEVER, mining plain
    # forever). One retry after the server-stated wait lands the chart — inert feature → live.
    fleet, client = mods
    game = MiningGame(client, mounts=[LASER, SURVEYOR],
                      survey_errors=["[4000] Ship action is still on cooldown for 2 second(s)."])
    tool = FakeExtractTool(game)
    run = _wire(fleet, monkeypatch, game, clock=(0.0, 1.0, 2.0, 100.0), tool=tool)

    out = run()

    assert "1 mining run" in out
    assert game.survey_calls == 2                          # first 409'd, the retry charted
    assert tool.calls == 0                                 # both swings survey-targeted
    assert game.conflict_waits == [                        # waited the survey rejection's remainder
        "[4000] Ship action is still on cooldown for 2 second(s).",
    ]


def test_survey_second_409_falls_back_to_plain_no_spin(mods, monkeypatch):
    # A persistent survey 409 (both attempts) must not spin: one retry, then mine plain.
    fleet, client = mods
    game = MiningGame(client, mounts=[LASER, SURVEYOR], survey_errors=[
        "[4000] Ship action is still on cooldown for 2 second(s).",
        "[4000] Ship action is still on cooldown for 2 second(s).",
    ])
    tool = FakeExtractTool(game)
    run = _wire(fleet, monkeypatch, game, clock=(0.0, 1.0, 2.0, 100.0), tool=tool)

    out = run()

    assert "1 mining run" in out                           # window completed regardless
    assert game.survey_calls == 2                          # bounded: attempt + one retry, no more
    assert tool.calls == 2                                 # both swings mined plain
    assert len(game.conflict_waits) == 1                   # only the first 409 waited


def test_survey_non_409_rejection_does_not_retry(mods, monkeypatch):
    # A non-cooldown survey failure keeps the best-effort log-and-continue (no retry) —
    # only the transient skew class earns the extra call.
    fleet, client = mods
    game = MiningGame(client, mounts=[LASER, SURVEYOR],
                      survey_errors=["[4238] Ship survey could not be completed."])
    tool = FakeExtractTool(game)
    run = _wire(fleet, monkeypatch, game, clock=(0.0, 1.0, 2.0, 100.0), tool=tool)

    out = run()

    assert "1 mining run" in out
    assert game.survey_calls == 1                          # no retry on a non-skew failure
    assert tool.calls == 2 and game.conflict_waits == []   # mined plain, never parsed a wait


def test_no_surveyor_mount_means_plain_extraction_exactly_as_before(mods, monkeypatch):
    fleet, client = mods
    game = MiningGame(client, mounts=[LASER])
    tool = FakeExtractTool(game)
    run = _wire(fleet, monkeypatch, game, clock=(0.0, 1.0, 2.0, 100.0), tool=tool)

    out = run()

    assert "1 mining run" in out
    assert game.survey_calls == 0                          # skipped silently
    assert tool.calls == 2 and game.extract_bodies == []


# ── the extract-409 (cooldown skew) retry ────────────────────────────────────────────────


def test_cooldown_409_gets_one_retry_after_waiting_the_cooldown_out(mods, monkeypatch):
    fleet, client = mods
    game = MiningGame(client, mounts=[LASER])
    tool = FakeExtractTool(game, outputs=[
        "Error: [4000] Ship action is still on cooldown for 2 second(s).",
    ])
    run = _wire(fleet, monkeypatch, game, clock=(0.0, 1.0, 2.0, 3.0, 100.0), tool=tool)

    out = run()

    assert "1 mining run" in out                           # the skew cost a swing, not the window
    assert tool.calls == 3                                 # 409 → retry → two clean swings
    # the retry waited the SERVER-stated remainder (parsed from the rejection itself —
    # our own cooldown read said ready, which is exactly what the skew means)
    assert game.conflict_waits == [
        "Error: [4000] Ship action is still on cooldown for 2 second(s).",
    ]


def test_second_consecutive_rejection_bails_for_the_window(mods, monkeypatch):
    fleet, client = mods
    game = MiningGame(client, mounts=[LASER])
    tool = FakeExtractTool(game, outputs=[
        "Error: [4000] Ship action is still on cooldown for 2 second(s).",
        "Error: [4000] Ship action is still on cooldown for 2 second(s).",
    ])
    run = _wire(fleet, monkeypatch, game, clock=(0.0, 1.0, 2.0, 100.0), tool=tool)

    out = run()

    assert "can't extract" in out                          # bounded: retry once, then bail
    assert tool.calls == 2
    assert len(game.conflict_waits) == 1                   # only the FIRST rejection waited


def test_non_409_rejection_stays_terminal_immediately(mods, monkeypatch):
    # The J58 guard: a structural rejection (wrong waypoint / no mount) must never be
    # retried — that's the loop the bail exists to stop.
    fleet, client = mods
    game = MiningGame(client, mounts=[LASER])
    tool = FakeExtractTool(game, outputs=["Error: [4205] Waypoint is not an asteroid."])
    run = _wire(fleet, monkeypatch, game, clock=(0.0, 1.0, 100.0), tool=tool)

    out = run()

    assert "can't extract" in out
    assert tool.calls == 1                                 # no retry for a terminal class
    assert game.conflict_waits == []                       # and no skew-wait either


def test_siphon_cooldown_409_gets_the_same_bounded_retry(mods, monkeypatch):
    # The siphon loop carries its own copy of the 409 glue — drive it separately (the
    # v2.4.2 lesson: a twin code path is not covered by its sibling's test).
    fleet, client = mods
    game = MiningGame(client, mounts=["MOUNT_GAS_SIPHON_I"])
    tool = FakeExtractTool(game, outputs=[
        "Error: [4000] Ship action is still on cooldown for 2 second(s).",
    ])
    _wire(fleet, monkeypatch, game, clock=(0.0, 1.0, 2.0, 3.0, 100.0))
    monkeypatch.setattr(fleet.T, "st_siphon", tool)

    out = asyncio.run(fleet._siphon_loop(SHIP, 50.0, ROCK, MARKET))

    assert "1 siphon run" in out                           # the skew cost a swing, not the window
    assert tool.calls == 3                                 # 409 → retry → two clean swings
    assert len(game.conflict_waits) == 1


# ── pure helpers ─────────────────────────────────────────────────────────────────────────


def test_cooldown_conflict_classifier(mods):
    fleet, _ = mods
    assert fleet._is_cooldown_conflict("Error: [4000] Ship action is still on cooldown for 2 second(s).")
    assert fleet._is_cooldown_conflict("Error: HTTP 409: conflict")
    assert not fleet._is_cooldown_conflict("Error: [4205] Waypoint is not an asteroid.")
    assert not fleet._is_cooldown_conflict("Error: [4228] Ship requires fuel.")
    assert not fleet._is_cooldown_conflict("")


def test_conflict_wait_is_the_server_stated_remainder_bounded(mods):
    # The rejection carries the server's own cooldown clock — the wait must come from
    # THERE (+1s slack), because our cooldown read saying 0 is what the skew IS.
    fleet, _ = mods
    assert fleet._conflict_wait_s(
        "Error: [4000] Ship action is still on cooldown for 2 second(s).") == 3.0
    assert fleet._conflict_wait_s("… on cooldown for 58.5 second(s).") == 59.5
    assert fleet._conflict_wait_s("… on cooldown for 500 second(s).") == 70.0   # capped
    assert fleet._conflict_wait_s("Error: HTTP 409: conflict") == 0.0           # unparseable
    assert fleet._conflict_wait_s("") == 0.0


def test_survey_freshness_and_best_pick(mods, monkeypatch):
    fleet, _ = mods
    assert fleet._survey_fresh({"expiration": "2099-01-01T00:00:00Z"})
    assert not fleet._survey_fresh({"expiration": "2000-01-01T00:00:00Z"})
    assert fleet._survey_fresh({})                          # undated → the API arbitrates
    monkeypatch.setattr(fleet, "_ASTEROID_SURVEYS", {
        ROCK: [{"size": "SMALL", "expiration": "2099-01-01T00:00:00Z"},
               {"size": "LARGE", "expiration": "2099-01-01T00:00:00Z"},
               {"size": "LARGE", "expiration": "2000-01-01T00:00:00Z"}]})
    best = fleet._best_survey(ROCK)
    assert best["size"] == "LARGE"                          # biggest FRESH chart wins
    assert len(fleet._ASTEROID_SURVEYS[ROCK]) == 2          # the expired one was pruned
