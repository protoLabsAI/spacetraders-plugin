"""Tripwire watches (ADR 0067) — the fleet's always-on reflexes.

Eight concurrent WATCHes, each ground-truthed by a plugin verifier against the live
game (never the engine's own story — the strategist taught us self-reports confabulate,
see docs/engine-rewrite.md). When one trips, its ``run_prompt`` fires as an agent turn
in the durable Activity thread — the reflex arc is: poll → trip → wake the brain.

* ``st-reset``             — the universe wiped (GET / reset date changed) → recovery playbook
* ``st-drawdown``          — the LIQUID TREASURY (credits + cargo at realizable sell
  value, HULLS EXCLUDED) under ``frac`` × the persisted high-water mark → diagnose.
  Cargo is counted so a deployed trade fleet's credits↔cargo working-capital cycle is
  treasury-neutral (raw credits false-fired at 23k vs a 604k mark while ~250k of the
  fleet's capital sat in in-flight cargo the sell legs hadn't run yet); hulls are
  excluded because a SpaceTraders ship has no resale market (recoverable value ≈ 0), so
  book value would desensitize the ratio and hide a real crash. Still
  deployment-reconciled: a deliberate spend — a hull bought (credits → an uncounted
  hull), gate materials funded (credits → materials consumed by construction) — steps
  the mark down via ``reconcile_deployment``, still required precisely because those
  deploys lower the excluded-asset treasury, so only LOSSES trip it)
* ``st-contract-deadline`` — an accepted contract is running out of runway → reprioritize
* ``st-flatline``          — net worth unchanged for ``stall_after`` checks → diagnose
  (this one never *meets*; it leans on the watch system's stall detector — evidence
  BUCKETS keep credit jitter from defeating it)
* ``st-opportunity``       — a fresh route with an outsized margin appeared → evaluate
* ``st-engine-stopped``    — the engine sat STOPPED past a grace period with a token
  configured → restart or acknowledge (st-flatline only covers "running but earning
  nothing"; this covers "not running at all" — the hour of 375k idle credits)
* ``st-api-errors``        — one endpoint keeps failing the same way (client error
  tally) → diagnose a likely request-shape bug (the 157×422 traits=FUEL_STATION class)
* ``st-idle-capital``      — credits sat over the idle floor for the whole lookback
  with NO deployment (ship bought / gate supplied) → find why capital stopped moving
  (the 2.4M incident: max_ships reached AND the reinvest ladder wedged on an unsold
  hull type, so reinvestment silently bought nothing every window)

Pure predicate helpers live here (host-free tests, like roles.py); the async verifier
closures that wrap them with ``client.call`` + ``VerifyResult`` are registered in
``__init__.py``. ``arm_all()`` (re)creates the suite idempotently — stable watch ids
mean re-arming REPLACES rather than duplicates, and a met (finished) watch comes back
on the next host start, engine start, or window close. Host start matters most: the
host keeps watches in memory only, so without it a restart while the engine is down
would leave ZERO tripwires armed — st-engine-stopped dead in exactly the state it
exists to catch.

State (high-water mark, known reset epoch) persists next to the knobs/plan files in
the agent-scoped config dir — until protoAgent #1632 (metric timeseries) gives
high-water a real home.
"""

from __future__ import annotations

import json
import logging
import os
from pathlib import Path

log = logging.getLogger(__name__)

# The Activity thread (events.ACTIVITY_CONTEXT host-side) — the durable session watch
# turns land in. A literal, not an import: this module stays host-free.
ACTIVITY_SESSION = "system:activity"

_STATE_FILE = "spacetraders_watch_state.json"


# ── persisted watch state (high-water mark, reset epoch) ────────────────────────────

def _state_path() -> Path:
    """Agent-scoped state file (same home as spacetraders_knobs.json / _plan.json).

    The fallback MUST match plan.py/knobs.py exactly: on the live host the
    ``graph.config_io`` import can fail (bundled-app module layout), and the old
    cwd-relative ``Path("config")`` fallback pointed at ``/config`` (app cwd is /) —
    every watch-state write silently failed for months. That one divergence disabled
    drawdown's high-water, reset's epoch baseline, engine-stopped's clock, and the
    gate rung's cargo provenance in one stroke."""
    try:
        from graph.config_io import SECRETS_YAML_PATH   # the scoped, per-agent config dir
        return Path(SECRETS_YAML_PATH).parent / _STATE_FILE
    except Exception:  # noqa: BLE001 — outside the host (tests / bundled app)
        base = os.environ.get("PROTOAGENT_CONFIG_DIR") or str(Path.home() / ".protoagent")
        return Path(base) / _STATE_FILE


def load_state() -> dict:
    try:
        p = _state_path()
        return json.loads(p.read_text()) if p.exists() else {}
    except Exception:  # noqa: BLE001 — unreadable state == no state
        return {}


def save_state(st: dict) -> bool:
    """Persist state atomically. Returns True iff it landed — callers that must KNOW
    (e.g. clearing the autopilot-resume intent, where a silent failure would resurrect a
    stopped engine) check the bool; advisory callers ignore it, exactly as before."""
    try:
        p = _state_path()
        p.parent.mkdir(parents=True, exist_ok=True)
        tmp = p.with_suffix(".json.tmp")   # atomic: a mid-write crash can't corrupt the
        tmp.write_text(json.dumps(st))     # real file (a torn read would silently reset
        tmp.replace(p)                     # the high-water mark / reset baseline)
        return True
    except Exception:  # noqa: BLE001 — state is advisory; never break a verifier over it
        # WARNING, not debug: a silently-dead state layer disabled four tripwires and
        # the gate rung's provenance for months — a failed write must be visible.
        log.warning("[spacetraders] watch state save FAILED at %s", _state_path(), exc_info=True)
        return False


def clear_epoch_state() -> None:
    """A universe wipe invalidates the treasury history: drop the high-water mark AND
    the capital-deployment clocks (over-floor since / last deployment — a dead epoch's
    rich treasury or stale ship buy must not color the new epoch's idle-capital story)
    AND the gate-sighting memory (a dead epoch's gate waypoint / material list /
    stamped gate cargo must not draft carriers in the new universe) but KEEP the new
    reset epoch (the reset watch just learned it)."""
    st = load_state()
    # NOTE: 'autopilot_wanted' is deliberately NOT dropped here. A universe wipe is survived
    # by the RUNNING engine (its window hits 4113 → _recover re-registers and the watchdog
    # keeps it running in the new epoch) — clearing the intent would desync it (engine up,
    # intent says don't-resume) and silently break the resume after the next restart. The
    # operator still wants it running post-wipe, so the intent rightly persists across epochs.
    for k in ("high_water", "capital_over_floor_since", "last_deployment",
              "gate_wp_seen", "gate_goods_seen", "gate_cargo"):
        st.pop(k, None)
    save_state(st)


# ── pure predicates (host-free tested) ──────────────────────────────────────────────

def reset_changed(server_status: dict, known_epoch: str | None) -> tuple[bool, str]:
    """(changed?, current_epoch). First sighting (no known epoch) is NOT a change —
    it's the baseline; the caller stores it."""
    current = str(server_status.get("resetDate") or "")
    if not current or known_epoch is None:
        return (False, current)
    return (current != known_epoch, current)


def drawdown(credits: int, high_water: int | None, frac: float) -> tuple[bool, int]:
    """(tripped?, new_high_water). The mark only ratchets UP; a trip needs a real mark
    first (a fresh agent's first reading can't be 'down' from anything)."""
    hw = max(int(high_water or 0), int(credits))
    tripped = high_water is not None and credits < int(high_water) * frac
    return (tripped, hw)


def deadline_close(contracts: list[dict], now_iso: str, hours: float) -> tuple[bool, str]:
    """(any accepted+unfulfilled contract within ``hours`` of its deadline?, detail).
    ISO-8601 strings compare safely after normalizing the Z suffix."""
    from datetime import datetime, timedelta

    try:
        now = datetime.fromisoformat(now_iso.replace("Z", "+00:00"))
    except ValueError:
        return (False, f"unparseable now: {now_iso}")
    for c in contracts:
        if not c.get("accepted") or c.get("fulfilled"):
            continue
        raw = (c.get("terms") or {}).get("deadline") or ""
        try:
            dl = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        except ValueError:
            continue
        if now <= dl <= now + timedelta(hours=hours):
            left = dl - now
            return (True, f"contract {c.get('id', '?')} deadline in {left.total_seconds() / 3600:.1f}h")
    return (False, "no accepted contract near its deadline")


# Conservative frame book values (cr) for net worth — deliberately rough: the number
# feeds goal thresholds and a flatline *bucket*, not accounting.
_FRAME_VALUE = {
    "FRAME_PROBE": 25_000, "FRAME_DRONE": 40_000, "FRAME_MINER": 60_000,
    "FRAME_LIGHT_FREIGHTER": 250_000, "FRAME_FRIGATE": 300_000,
    "FRAME_HEAVY_FREIGHTER": 1_000_000,
}


def net_worth(credits: int, ships: list[dict]) -> int:
    """credits + conservative fleet book value (frame-based; unknown frames count 25k).

    This is the st-flatline / net_worth-GOAL metric — it WANTS fleet capability rewarded
    (a bought hull must not read as a loss), and its number only feeds a ~2k stall
    bucket, so the rough replacement-cost frame value is fine here. The st-drawdown LOSS
    alarm is the opposite need and uses ``treasury_worth`` instead: it excludes hulls (no
    resale ⇒ ~0 recoverable) and counts cargo at realizable sell value."""
    fleet_value = sum(
        _FRAME_VALUE.get(((s.get("frame") or {}).get("symbol") or ""), 25_000) for s in ships
    )
    return int(credits) + fleet_value


# ── liquid-treasury valuation (the st-drawdown loss metric) ──────────────────────────
# Deliberately NOT net_worth: a loss alarm must track RECOVERABLE value. Hulls have no
# SpaceTraders resale market (recoverable ≈ 0) and a large near-constant hull mass would
# desensitize a ratio alarm — the canonical 172k→36k crash would read as a few-percent
# net_worth dip and never cross frac. So hulls are excluded and cargo is valued at what a
# LIQUIDATION would actually realize: filled into the observed market DEPTH, best-buyer
# first. Two commits fought over this and each broke the other's case — the depth model
# here is the synthesis that satisfies BOTH:
#   * Full-position-at-best-price alone (no depth) goes DEAF to a crashed primary market
#     that a second thin waypoint still posts high: the whole hoard books at the thin
#     top-of-book price and the loss hides (the false NEGATIVE a loss alarm must never
#     have — a crashed sale venue).
#   * Raw-tradeVolume depth with overflow→0 alone RE-FIRES the deployed-fleet false
#     positive it exists to kill: a healthy hold larger than one importer's per-transaction
#     volume books all but a sliver at 0, even though the fleet clears it over many windows.
# The reconciliation (``cargo_value``): clear the best buyers up to each one's tradeVolume,
# then value the REMAINDER at the CHEAPEST observed buyer's price — not at 0. A single
# healthy buyer (or one with unknown volume) absorbs the whole position at its price (no
# false positive), while a crashed deep market drags the remainder down to its low
# re-observed price (the crash surfaces, the alarm trips). A good NO market buys anywhere
# still values at 0 (truly unsellable inventory is not treasury).

def market_depth(price_map: list[dict]) -> dict[str, list[tuple[int, int | None]]]:
    """Per good, the observed buyers in a system as ``[(sellPrice, tradeVolume), ...]``
    sorted BEST-price first — the book ``cargo_value`` liquidates a position into. Input:
    ``prices.price_map`` rows ``[{waypointSymbol, tradeGoods:[{symbol, sellPrice,
    tradeVolume, ...}]}, ...]``.

    A good with NO buyer anywhere is simply ABSENT (values at 0 in ``cargo_value`` —
    unsellable inventory is not treasury), never a phantom key. A ``tradeVolume`` the
    market didn't report is carried as ``None`` (= we can't prove a per-transaction cap, so
    we don't invent one — that buyer absorbs whatever reaches it). We keep MULTIPLE rows per
    good (one per waypoint), never collapsing to the max: the whole point is that a large
    position can't all clear at one thin market's top-of-book price."""
    by_good: dict[str, list[tuple[int, int | None]]] = {}
    for row in price_map or []:
        for g in row.get("tradeGoods") or []:
            sym, sp = g.get("symbol"), g.get("sellPrice")
            if not sym or sp is None:
                continue
            vol = g.get("tradeVolume")
            by_good.setdefault(sym, []).append((int(sp), int(vol) if vol is not None else None))
    for rows in by_good.values():
        rows.sort(key=lambda r: r[0], reverse=True)
    return by_good


def fresh_depth(fresh_map: list[dict], durable_map: list[dict]) -> dict[str, list[tuple[int, int | None]]]:
    """The buyer book st-drawdown values cargo against: ``market_depth`` PREFERRING a FRESH
    observation over a stale one. A good with ANY fresh sighting uses ONLY its fresh buyers
    (a re-observed market supersedes stale rows — believe what a ship just saw); a good with
    no fresh sighting falls back to its DURABLE buyers. This resolves the window tension at
    the heart of the metric — the two failure modes pull in opposite directions:

    * The DURABLE fallback keeps recently-traded cargo valued through a multi-hour ENGINE
      OUTAGE (no fresh prices get recorded while the engine is down). Without it every good
      ages out mid-outage, cargo → 0, and the treasury collapses to raw credits — re-firing
      the deployed-fleet false positive the metric exists to kill.
    * FRESH-WINS keeps a real market COLLAPSE from hiding behind a stale high at a DIFFERENT
      waypoint. When a ship re-observes a good crashing (the fleet's own oversupply, or
      another agent dumping a SHARED-universe market), its fresh buyers replace the good's
      stale ones so the crash drives the valuation, not a >1h-old high elsewhere — otherwise
      the loss goes DEAF (a false negative a loss alarm must never have). Preferring the
      fresh sighting values LOWER, so the alarm leans to TRIP and self-heals on the next
      re-observation — the right bias when a missed crash is worse than a needless wake.

    RESIDUAL (honest, NOT covered by st-engine-stopped while the engine RUNS): a good held
    across a market crash that is NEVER re-observed inside the 1-day durable window still
    books at its stale high — no data exists to see the crash with. ``market_depth`` narrows
    this to only a still-DEEP stale waypoint (a large position overflows even a stale high's
    volume and the remainder drags to the next buyer), and it self-heals the moment any ship
    re-visits the market or the stale row ages out of the 24h window; but a single deep
    market gone quietly stale IS a genuine blind spot while the engine keeps trading. It is
    NOT st-engine-stopped's case (that watch only fires when the engine is STOPPED)."""
    depth = market_depth(durable_map)
    depth.update(market_depth(fresh_map))   # a good re-observed fresh uses ONLY its fresh buyers
    return depth


def cargo_value(ships: list[dict], depth: dict[str, list[tuple[int, int | None]]]) -> int:
    """Realizable value of the fleet's holds, LIQUIDATED into the observed market ``depth``.

    Per good, pool the units held across ALL ships (a fleet-wide position is one position),
    then fill the buyers best-price first: each buyer takes up to its ``tradeVolume`` at its
    ``sellPrice``, and the CHEAPEST (last) buyer — or any buyer whose volume is unknown —
    absorbs ALL the remainder at its price. Valuing the overflow at the cheapest OBSERVED
    price (not at 0) is what threads the needle between the two failure modes: a healthy
    single-buyer position is valued IN FULL (no deployed-fleet false positive), while a
    crashed deep market drags the remainder down to its low re-observed price so the loss
    surfaces (no masked crash). A good with NO buyer anywhere values at 0 — unsellable
    inventory is not treasury, so a stranded/collapsed position reads as a treasury DROP."""
    held: dict[str, int] = {}
    for s in ships or []:
        for item in (s.get("cargo") or {}).get("inventory") or []:
            sym = item.get("symbol")
            if sym:
                held[sym] = held.get(sym, 0) + int(item.get("units") or 0)
    total = 0
    for sym, units in held.items():
        buyers = depth.get(sym) or ()
        for i, (price, vol) in enumerate(buyers):     # already best-price first
            if units <= 0:
                break
            last = i == len(buyers) - 1
            take = units if (vol is None or last) else min(units, vol)
            total += take * price
            units -= take
        # units left over only when the good had NO buyer at all → 0 (unsellable, not treasury)
    return total


def best_sell_price(price_map: list[dict], good: str) -> int:
    """Best (max) in-system sellPrice for one good, 0 if no market buys it — the per-unit
    realizable value the treasury metric assigns a unit of ``good``. Used by the gate
    reconcile split: a gate EXPORT bought at purchasePrice P values as held cargo at this
    (lower) sell price S, so the buy drops the realizable treasury by units·(P − S) at buy
    and the remaining units·S only when construction consumes it."""
    best = 0
    for row in price_map or []:
        for g in row.get("tradeGoods") or []:
            if g.get("symbol") == good and g.get("sellPrice") is not None:
                best = max(best, int(g["sellPrice"]))
    return best


def treasury_worth(credits: int, ships: list[dict],
                   depth: dict[str, list[tuple[int, int | None]]]) -> int:
    """The LIQUID treasury st-drawdown measures: credits + cargo at its depth-liquidated
    realizable sell value, HULLS DELIBERATELY NOT COUNTED (see the section note). Valuing
    cargo near what a sale would realize makes the credits↔cargo working-capital cycle
    treasury-neutral — killing the deployed-fleet false positive — without blinding the
    alarm to a real bought-high/sold-low, an illiquid/collapsed market, or a fuel/refit
    drain (those drop the realizable treasury with no offsetting cargo value)."""
    return int(credits) + cargo_value(ships, depth)


def worth_bucket(worth: int, step: int = 2_000) -> str:
    """Evidence bucket for the flatline stall detector: the watch system counts a stall
    as N checks with UNCHANGED evidence, so sub-``step`` jitter must not read as motion."""
    return f"~{(int(worth) // step) * step:,} cr"


def api_errors_met(stats: dict, min_count: int, samples: dict | None = None) -> tuple[bool, str]:
    """(met?, detail). ``stats`` is client.api_error_stats() output — (endpoint template,
    status) → count inside the window. Met when ANY single pair crosses ``min_count``:
    one endpoint failing the SAME way over and over is a request-shape bug (precedent:
    157×422 on ?traits=FUEL_STATION), while the same total spread across endpoints is
    ambient flake — so pairs never pool. ``samples`` (client.api_error_samples()) puts
    the last CONCRETE request in the detail — the trip must hand the agent the exact
    call, because the defect usually hides in the query string the template drops."""
    if not stats:
        return (False, "no API errors in the window")
    (endpoint, status), n = max(stats.items(), key=lambda kv: kv[1])
    detail = f"{n}x HTTP {status} on {endpoint}"
    sample = (samples or {}).get((endpoint, status), "")
    if sample:
        detail += f" — last: {sample}"
    return (n >= int(min_count), detail if n >= int(min_count)
            else f"worst: {detail} (floor {min_count})")


def engine_stopped_too_long(running: bool, has_token: bool, stopped_since: float | None,
                            now: float, min_stopped_s: float) -> tuple[bool, float | None]:
    """(met?, new_stopped_since). The stop clock starts at the first STOPPED sighting
    (the verifier persists it — the drawdown idiom: ground truth owns its own history)
    and clears the moment the engine runs. No token configured means stopped is the
    EXPECTED state (fresh install / post-wipe), never an incident."""
    if running or not has_token:
        return (False, None)
    if stopped_since is None:
        return (False, now)
    return (now - stopped_since > min_stopped_s, stopped_since)


def idle_capital(credits: int, floor: int, over_since: float | None,
                 last_deployment: float | None, now: float,
                 lookback_s: float) -> tuple[bool, float | None]:
    """(met?, new_over_since). Met = credits sat ABOVE ``floor`` for the ENTIRE lookback
    with NO capital deployment (a ship purchase or a construction delivery — the engine
    stamps ``last_deployment`` on both) inside it. The over-floor clock starts at the
    first above-floor sighting and clears the moment credits dip below the floor (the
    ``engine_stopped_since`` idiom: the verifier persists it — ground truth owns its own
    history). A deployment inside the lookback proves money is MOVING, so it holds the
    trip off exactly like a dip does — the watch is about capital that stopped working,
    not about being rich."""
    if credits <= floor:
        return (False, None)
    if over_since is None:
        return (False, now)
    quiet_start = max(over_since, last_deployment or 0.0)
    return (now - quiet_start > lookback_s, over_since)


def idle_floor(base: int, gate_building: bool, gate_buffer: int) -> int:
    """The EFFECTIVE st-idle-capital floor. While the home gate is under construction,
    banking toward ``gate_buffer`` IS deployment in progress — the gate rung spends the
    surplus the moment it clears the buffer — so the floor rises to gate_buffer and the
    watch never nags the fleet for deliberately saving toward a goal the engine itself
    executes. Gate done (or never building) ⇒ the base floor is back in force. A base
    floor tuned ABOVE gate_buffer keeps ruling (max, not replace) — the operator's
    stricter dial always wins. Pure — host-free testable."""
    return max(int(base), int(gate_buffer)) if gate_building else int(base)


def reconcile_deployment(spent: int) -> None:
    """Deliberate capital deployment (a hull bought, gate materials funded) converts
    credits into an asset the st-drawdown treasury metric does NOT count — step the
    persisted high-water mark DOWN by the spend, so the watch keeps measuring LOSSES
    (the June 172k→36k crash shape) instead of firing on spending the engine did on
    purpose.

    STILL REQUIRED under the credits+cargo treasury metric (v2.8.0): ``treasury_worth``
    values cargo at realizable sell price, so the ordinary buy→sell TRADE cycle (bought
    low, cargo worth ≥ what left) is treasury-neutral and needs no reconciling — but a HULL
    purchase moves credits into a hull the metric deliberately EXCLUDES (no SpaceTraders
    resale), and gate materials are EXPORT goods the metric values at their (lower) in-system
    SELL price S while the fleet paid purchasePrice P: the buy alone drops the realizable
    treasury by units·(P − S) IMMEDIATELY (credits → cargo the metric marks down to S; S is
    often 0 when no in-system market buys the export), and the remaining units·S drops only
    when construction CONSUMES the cargo for no credits back. So the gate caller steps this
    mark down in TWO parts — units·(P − S) at buy, units·S at delivery — each at the moment
    that portion of the treasury actually falls; a delivery-only step would leave the buy→
    deliver window (engine down, capital parked in cargo the metric already marks to S)
    unreconciled and false-trip on the exact motivating incident. Both hull and gate are
    licensed deploys, not losses, yet both lower the treasury — so the mark must step down
    with them or the gate rung trips the alarm deterministically: the rung is licensed to
    spend down to gate_buffer (1M) while a live ~2.4M mark puts the trip line at 1.2M, and
    since deployed capital never returns as credits and the mark only ratchets up, the alarm
    would re-fire on every window_closed re-arm, forever. The mark still ratchets UP from
    live treasury on the next poll (``drawdown``), so an over-correction self-heals; no mark
    yet means nothing to reconcile (a fresh agent's first buys can't be 'down' from anything)."""
    if int(spent) <= 0:
        return
    st = load_state()
    hw = st.get("high_water")
    if hw is None:
        return
    st["high_water"] = max(0, int(hw) - int(spent))
    save_state(st)


def stamp_deployment(now: float | None = None) -> None:
    """Record that capital was DEPLOYED (a hull bought, a gate delivery landed) — the
    evidence st-idle-capital needs to stay quiet. Called from the engine's two deploy
    paths (``fleet._buy_ship_at_yard`` success, ``fleet.job_gate_supply`` delivery)
    AND the manual tools that do the same deed by hand (``st_buy_ship``,
    ``st_supply_construction``) — the watch's own run_prompt tells the agent to buy a
    ship or supply the gate, so a manual follow-through that left no stamp made the
    watch re-trip with a factually false 'no deployment' detail on the next poll;
    persistence failures are already swallowed by save_state (advisory state, never a
    reason to fail a buy)."""
    import time as _t
    st = load_state()
    st["last_deployment"] = float(now if now is not None else _t.time())
    save_state(st)


def best_margin_pct(routes: list[dict]) -> float:
    """Best margin%% among ranked routes (rank_routes output: buy_price + profit_per_unit)."""
    best = 0.0
    for r in routes:
        buy = r.get("buy_price") or 0
        margin = r.get("profit_per_unit") or 0
        if buy > 0:
            best = max(best, 100.0 * margin / buy)
    return round(best, 1)


def _margin_pct(r: dict) -> float:
    buy = r.get("buy_price") or 0
    return round(100.0 * (r.get("profit_per_unit") or 0) / buy, 1) if buy > 0 else 0.0


# Re-trip floor: a margin move under this many points on the same route is market
# noise, not a new opportunity — the agent already judged that route once.
OPPORTUNITY_RETRIP_PTS = 10.0


def fresh_opportunity(routes: list[dict], assigned_keys: set, last_trip: dict | None,
                      min_margin_pct: float) -> tuple:
    """(met, detail, evidence, trip_record|None) for st-opportunity.

    'Fresh' means what the spec always promised: a route the plan is NOT already
    working — the live suite tripped every window on the fleet's own assigned routes
    (margins sit 70%+ for hours), burning an identical evaluation turn per window.
    Hysteresis on top: the SAME fresh route only re-trips after a material margin move
    (>= OPPORTUNITY_RETRIP_PTS), so a persistent standout is judged once, not hourly.
    ``last_trip`` is the persisted {"key": [good, buy, sell], "margin_pct": x} of the
    previous trip; ``trip_record`` is the replacement to persist when met."""
    best, best_key = None, None
    for r in routes:
        key = (r.get("good"), r.get("buy_at"), r.get("sell_at"))
        if key in assigned_keys:
            continue
        pct = _margin_pct(r)
        if pct >= min_margin_pct and (best is None or pct > best):
            best, best_key = pct, key
    if best is None:
        return False, f"no unassigned route over {min_margin_pct}%", "", None
    prev_key = tuple((last_trip or {}).get("key") or ()) or None
    prev_pct = float((last_trip or {}).get("margin_pct") or 0.0)
    if prev_key == best_key and best < prev_pct + OPPORTUNITY_RETRIP_PTS:
        return (False, f"fresh best {best}% on {best_key[0]} already tripped at {prev_pct}%",
                f"{best}%", None)
    return (True, f"fresh route {best_key[0]} {best_key[1]}->{best_key[2]} at {best}% "
            f"(floor {min_margin_pct}%)", f"{best}%",
            {"key": list(best_key), "margin_pct": best})


def flatline_evidence(worth: int, engine_running: bool, now: float) -> str:
    """st-flatline stall evidence. While the engine runs: the ~2k worth bucket (sub-noise
    drift reads as unchanged — that IS the flatline signal). While it's STOPPED: a
    per-minute stamp, so the evidence keeps CHANGING and the stall streak never builds —
    a stopped engine is st-engine-stopped's case, and the flatline prompt ('running but
    producing nothing') was firing false diagnoses all night on a stopped fleet."""
    if engine_running:
        return worth_bucket(worth)
    return f"engine stopped @{int(now // 60)}"


def flatline_reflex_due(state: dict, now: float, cooldown_s: float = 2700.0) -> tuple:
    """(due, new_state) — rate-limit the flatline diagnosis reflex. The host may tick
    watches far faster than interval_s (protoAgent #1753 collapsed 'stall = ~90 min
    quiet' to ~6 min: 39 spurious diagnosis turns in a day), so the reflex carries its
    own wall-clock floor: fire at most once per ``cooldown_s`` regardless of tick rate."""
    last = state.get("flatline_last_fired")
    if last is not None and now - float(last) < cooldown_s:
        return False, state
    return True, {**state, "flatline_last_fired": now}


# ── the suite: specs + arming ───────────────────────────────────────────────────────

# NOTE: st-flatline's min is unreachable BY DESIGN — that watch never *meets*; it exists
# for its stall detector (evidence buckets above). ADR 0067's stall_after counts
# unchanged-evidence checks, which is exactly "the fleet is running but nothing moves".
WATCH_SPECS: list[dict] = [
    {
        "watch_id": "st-reset",
        "condition": "the SpaceTraders universe has reset (new epoch)",
        "verifier": "spacetraders:reset_detected",
        "verifier_args": {},
        "interval_s": 900,
        "run_prompt": (
            "TRIPWIRE st-reset: the SpaceTraders universe has WIPED (new epoch). Run the "
            "recovery playbook now: 1) st_recover_token (if the call sign is claimed, "
            "st_register a NEW one); 2) verify with st_agent; 3) st_autopilot_start. "
            "The plan/high-water state was cleared automatically; learned lessons survive."
        ),
    },
    {
        "watch_id": "st-drawdown",
        "condition": "the treasury crashed below half its high-water mark",
        "verifier": "spacetraders:drawdown",
        "verifier_args": {"frac": 0.5},
        "interval_s": 600,
        "run_prompt": (
            "TRIPWIRE st-drawdown: credits fell below half the high-water mark. Diagnose from "
            "GROUND TRUTH (st_report + the engine log), not narrative: look for capital stuck in "
            "cargo, a route that went to loss, or a fuel/refit drain. Tune knobs (st_tune) only "
            "with evidence; do NOT micro-pin ships."
        ),
    },
    {
        "watch_id": "st-contract-deadline",
        "condition": "an accepted contract is close to its deadline",
        "verifier": "spacetraders:contract_deadline",
        "verifier_args": {"hours": 6.0},
        "interval_s": 1800,
        "run_prompt": (
            "TRIPWIRE st-contract-deadline: an accepted contract is inside its deadline margin. "
            "Check st_contracts: if it is still fulfillable, make sure the contract ship is on it "
            "(st_report shows roles); if it is NOT fulfillable, let it expire and note why in a "
            "lesson so the next negotiation avoids the shape."
        ),
    },
    {
        "watch_id": "st-flatline",
        "condition": "net worth is growing (stall detector: unchanged = flatline)",
        "verifier": "spacetraders:net_worth",
        "verifier_args": {"min": 10**12},
        "interval_s": 1800,
        "stall_after": 3,
        "run_prompt": "",   # never mets — reacts via the on_stalled hook instead
    },
    {
        "watch_id": "st-opportunity",
        "condition": "an outsized trade margin appeared on a fresh route",
        "verifier": "spacetraders:opportunity",
        "verifier_args": {"min_margin_pct": 15.0},
        "interval_s": 600,
        "run_prompt": (
            "TRIPWIRE st-opportunity: the price map shows a fresh route with an outsized margin. "
            "Evaluate it against the CURRENT plan (st_report, st_trade_routes): if it beats a "
            "hauler's assigned route meaningfully, retune (st_tune min_margin / st_assign) — "
            "otherwise leave the plan alone and log why."
        ),
    },
    {
        "watch_id": "st-engine-stopped",
        "condition": "the fleet engine has sat stopped past the grace period",
        "verifier": "spacetraders:engine_stopped",
        "verifier_args": {"min_stopped_s": 1800.0},
        "interval_s": 600,
        "run_prompt": (
            "TRIPWIRE st-engine-stopped: the fleet engine has been STOPPED for over 30 minutes "
            "with a token configured — idle credits earn nothing. Check st_report and the recent "
            "engine log: if there is NO evidence the stop was intentional (an operator stop, a "
            "goal achieved, a deliberate wind-down), st_autopilot_start and note what took it "
            "down; if it WAS intentional, acknowledge and leave it stopped."
        ),
    },
    {
        "watch_id": "st-api-errors",
        "condition": "one API endpoint keeps failing the same way (error tally over floor)",
        "verifier": "spacetraders:api_errors",
        "verifier_args": {"min_count": 10, "window_s": 1800.0},
        "interval_s": 600,
        "run_prompt": (
            "TRIPWIRE st-api-errors: one endpoint racked up repeated non-429 errors inside the "
            "window — the trip detail names the endpoint AND the last concrete request. First "
            "rule out auth: 401s piling up across endpoints mean a dead token (universe reset "
            "— the st-reset playbook / st_recover_token), NOT a bad request. Otherwise this "
            "smells like a REQUEST-SHAPE BUG in the plugin, not the API flaking — precedent: "
            "157x 422 on ?traits=FUEL_STATION (a waypoint TYPE sent as a trait), silent for "
            "weeks. Diagnose from the tally detail + the engine log (st_report), write a "
            "lesson (memory_ingest) quoting the exact request so the shape is never retried "
            "blind, and if it IS a plugin defect say so explicitly so the operator ships a fix."
        ),
    },
    {
        "watch_id": "st-idle-capital",
        "condition": "capital is piling up idle — over the floor all lookback, nothing deployed",
        "verifier": "spacetraders:idle_capital",
        "verifier_args": {"lookback_s": 5400.0},
        "interval_s": 900,
        "run_prompt": (
            "TRIPWIRE st-idle-capital: capital is piling up idle — credits sat above the "
            "idle_capital_floor for the whole lookback with NO ship purchase and NO "
            "construction delivery. Check st_report and the reinvest ladder state from "
            "GROUND TRUTH: likely causes are the max_ships cap being reached (consider "
            "st_tune max_ships), a wedged rung (a hull type no in-system yard sells — the "
            "ladder logs 'falling through'), or gate supply stalled on a missing source "
            "(the engine logs which good has no in-system seller). Note: banking toward "
            "gate_buffer while the gate is building does NOT trip this — the floor rises "
            "to gate_buffer during construction, so a trip means capital sat above even "
            "that. Diagnose, then either "
            "DEPLOY the capital (retune max_ships/gate_buffer, supply the gate) or say "
            "explicitly why holding cash is right at this moment."
        ),
    },
]

FLATLINE_STALL_PROMPT = (
    "TRIPWIRE st-flatline: net worth has not moved across ~90 minutes of engine windows. "
    "The engine is running but producing nothing. Diagnose from ground truth (st_report: "
    "roles, routes, the engine log): classic causes are an empty price map (scouts not "
    "covering), every route under min_margin, or the fleet wedged on an unreachable target."
)


def arm_all(session: str = ACTIVITY_SESSION) -> dict:
    """(Re)arm the tripwire suite — idempotent: stable ids REPLACE prior watches (a met
    one comes back armed). Called at host (surface) start, engine start, and window
    close — host start included because watches don't survive a restart, and the suite
    must be up while the engine is DOWN (that's st-engine-stopped's whole job).
    Returns a summary."""
    try:
        from graph.sdk import create_watch
    except Exception:  # noqa: BLE001 — host-free: nothing to arm against
        return {"ok": False, "armed": 0, "message": "no host — watches not armed"}
    armed, failed = [], []
    for spec in WATCH_SPECS:
        res = create_watch(
            condition=spec["condition"],
            verifier=spec["verifier"],
            verifier_args=spec["verifier_args"],
            watch_id=spec["watch_id"],
            interval_s=spec.get("interval_s"),
            stall_after=spec.get("stall_after"),
            run_prompt=spec["run_prompt"],
            run_session=session if spec["run_prompt"] else "",
        )
        (armed if res.get("ok") else failed).append(f"{spec['watch_id']}: {res.get('message', '')}")
    if failed:
        log.warning("[spacetraders] %d watch(es) failed to arm: %s", len(failed), "; ".join(failed))
    else:
        log.info("[spacetraders] armed %d tripwire watches", len(armed))
    return {"ok": not failed, "armed": len(armed), "failed": failed}
