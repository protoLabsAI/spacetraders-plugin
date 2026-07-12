"""SpaceTraders agent tools — protoTrader-in-space's hands on the galaxy.

A curated slice of the v2 API shaped for an LLM: each tool returns a compact,
human-readable line the model can reason over (not raw JSON), and turns API
errors into a clean ``Error: …`` instead of raising. Enough to run the core loop
— register → check the fleet → scan for an asteroid/market → navigate → mine →
sell → work a contract. Disable with ``plugins: { disabled: [spacetraders] }``.
"""

from __future__ import annotations

import math
from datetime import datetime, timezone

from langchain_core.tools import tool

from .client import SpaceTradersError, call

# Active surveys per ship, cached so st_extract can target a deposit. Surveys
# expire server-side (a few minutes); we filter expired ones lazily on use.
_SURVEYS: dict[str, list[dict]] = {}

# st_travel won't auto-DRIFT a ship farther than this (minutes) — a multi-hour DRIFT (the
# slow ~1-fuel mode) ties the ship + its cargo up for nothing. Beyond it, st_travel REFUSES
# so the job picks a closer target; st_navigate(ship, dest, DRIFT) still forces it explicitly.
# Tunable via the `max_drift_min` engine knob (this is the fallback if the knob isn't loaded).
_MAX_AUTO_DRIFT_MIN = 30


def _max_drift_min() -> float:
    """The live drift cap (knob `max_drift_min`), falling back to the constant off-host."""
    try:
        from .knobs import KNOBS
        return float(KNOBS.get("max_drift_min"))
    except Exception:  # noqa: BLE001 — knob/host not available → use the default
        return float(_MAX_AUTO_DRIFT_MIN)

# Ship purchases above this (credits) pause for operator approval (HITL gate).
_BUY_APPROVAL_THRESHOLD = 400_000  # gate only BIG buys; routine probes/haulers (~290k)
# clear within the strategist's reserve rules (autonomous fleet growth shouldn't need
# per-buy operator approval — the reserve guard is the safety).

# Waypoint coordinates, cached per session (static within a reset).
_COORDS: dict[str, tuple] = {}


async def _coord(system: str, waypoint: str) -> tuple:
    if waypoint not in _COORDS:
        w = await call("GET", f"/systems/{system}/waypoints/{waypoint}")
        _COORDS[waypoint] = (w["x"], w["y"])
    return _COORDS[waypoint]


async def _distance(system: str, a: str, b: str) -> float:
    (ax, ay), (bx, by) = await _coord(system, a), await _coord(system, b)
    return math.hypot(ax - bx, ay - by)


async def _nearest_fuel(system: str, here: str) -> tuple | None:
    """(waypoint, distance) of the closest FUEL_STATION to ``here``, or None."""
    # FUEL_STATION is a waypoint TYPE, not a trait — traits=FUEL_STATION 422s.
    stations = await call("GET", f"/systems/{system}/waypoints",
                          params={"type": "FUEL_STATION", "limit": 20})
    best = None
    for s in stations:
        d = await _distance(system, here, s["symbol"])
        if best is None or d < best[1]:
            best = (s["symbol"], d)
    return best


def _eta_seconds(nav: dict) -> int | None:
    arr = nav.get("route", {}).get("arrival")
    if not arr:
        return None
    try:
        return max(0, round((datetime.fromisoformat(arr.replace("Z", "+00:00"))
                             - datetime.now(timezone.utc)).total_seconds()))
    except ValueError:
        return None


def _system_from_symbol(symbol: str) -> str:
    return _system_of(symbol)


def _system_of(waypoint: str) -> str:
    """X1-DF55-A1 → X1-DF55 (system = first two dash-segments)."""
    parts = waypoint.split("-")
    return "-".join(parts[:2]) if len(parts) >= 2 else waypoint


def _cargo_line(cargo: dict) -> str:
    items = cargo.get("inventory", [])
    if not items:
        return f"cargo {cargo.get('units', 0)}/{cargo.get('capacity', 0)} (empty)"
    held = ", ".join(f"{i['units']}×{i['symbol']}" for i in items)
    return f"cargo {cargo.get('units', 0)}/{cargo.get('capacity', 0)}: {held}"


def _ship_line(s: dict) -> str:
    nav = s.get("nav", {})
    fuel = s.get("fuel", {})
    # A 0-capacity fuel tank means a probe/satellite — it navigates for FREE (no
    # fuel needed), so it's never "stranded". Say so, or the model thinks it's stuck.
    if fuel.get("capacity", 0) == 0:
        fuel_str = "fuel n/a (flies free)"
    else:
        fuel_str = f"fuel {fuel.get('current', '?')}/{fuel.get('capacity', '?')}"
    return (
        f"{s['symbol']} — {nav.get('status', '?')} @ {nav.get('waypointSymbol', '?')} "
        f"({nav.get('systemSymbol', '?')}) | {fuel_str} | {_cargo_line(s.get('cargo', {}))}"
    )


# ── Identity / registration ──────────────────────────────────────────────────


@tool
async def st_register(symbol: str, faction: str = "", account_token: str = "") -> str:
    """Register a NEW SpaceTraders agent and save its token for all later calls.

    Needs an account token (from your spacetraders.io account) — pass it as
    account_token, or set SPACETRADERS_ACCOUNT_TOKEN. Faction options: COSMIC,
    GALACTIC, QUANTUM, DOMINION, ASTRO.

    Args:
        symbol: the agent call sign, 3–14 chars, alphanumeric/_/- (e.g. "PROTOTRADER").
        faction: starting faction enum. If omitted, uses the CONFIGURED Starting Faction
            (Settings → SpaceTraders), then COSMIC. Omit on reset-recovery so a re-register
            honors the operator's chosen faction — passing a literal default here is what
            silently re-registered a COSMIC agent over a configured DOMINION one at a wipe (#57).
        account_token: your account bearer token (required to register).
    """
    from .client import account_token as _config_account_token, faction as _config_faction, register_agent
    tok = (account_token or "").strip() or _config_account_token()
    # Default to the CONFIGURED faction, never a hardcoded COSMIC: reset-recovery calls this
    # WITHOUT a faction (the 4113 prompt says "re-register"), and a literal default there
    # ignores the operator's Settings faction — the #57 race that clobbered a DOMINION switch.
    faction = (faction or "").strip() or _config_faction()
    if not tok:
        return ("Error: registration needs an account token. Create an account at "
                "spacetraders.io and paste its account token in the console "
                "(System → Settings → SpaceTraders → Account token), or pass it as account_token.")
    try:
        # register_agent saves the returned agent token (live + secrets) AND the call
        # sign, so every later call — and reset-recovery — uses the fresh token.
        data = await register_agent(symbol, faction, tok)
    except SpaceTradersError as e:
        if getattr(e, "code", None) == 4111:
            return (f"Error: call sign {symbol!r} is already claimed — choose a different one "
                    f"(3–14 chars, A–Z/0–9/_/-). After a universe reset your old call sign is "
                    f"usually free again; if it's still taken, try a variant like {symbol}2.")
        return f"Error: {e}"
    ag = data.get("agent", {})
    ships = data.get("ships") or ([data["ship"]] if "ship" in data else [])
    contract = data.get("contract", {})
    return (
        f"✦ Registered {ag.get('symbol')} ({faction}) — credits {ag.get('credits'):,}, "
        f"HQ {ag.get('headquarters')}. Starting ships: {', '.join(s['symbol'] for s in ships)}. "
        f"First contract: {contract.get('id', 'none')}. Agent token saved."
    )


@tool
async def st_recover_token() -> str:
    """Recover from a SpaceTraders universe reset (error 4113 "token reset_date does
    not match"). Re-registers your CONFIGURED call sign with your account token and
    saves the fresh agent token automatically — call this when a tool reports the
    token is from a previous reset. If your call sign is now claimed, register a new
    one with st_register instead.
    """
    from .client import recover_from_reset
    return await recover_from_reset()


@tool
async def st_agent() -> str:
    """Your SpaceTraders agent's status: credits, HQ, faction, ship/account totals."""
    try:
        a = await call("GET", "/my/agent")
    except SpaceTradersError as e:
        return f"Error: {e}"
    return (f"✦ {a['symbol']} | credits {a['credits']:,} | HQ {a['headquarters']} | "
            f"faction {a.get('startingFaction', '?')} | ships {a.get('shipCount', '?')}")


# ── Fleet ────────────────────────────────────────────────────────────────────


@tool
async def st_fleet() -> str:
    """List all your ships with location, status, fuel, and cargo."""
    try:
        ships = await call("GET", "/my/ships")
    except SpaceTradersError as e:
        return f"Error: {e}"
    if not ships:
        return "No ships."
    return f"Fleet ({len(ships)}):\n" + "\n".join("  " + _ship_line(s) for s in ships)


@tool
async def st_autopilot_status() -> str:
    """Fleet overview: which ships are IDLE vs BUSY, plus whether the background
    autopilot is running and its recent progress.

    Use this to supervise — start the engine with st_autopilot_start, then poll this.
    """
    from . import fleet
    from . import roles
    try:
        ships = await call("GET", "/my/ships")
    except SpaceTradersError as e:
        return f"Error: {e}"
    idle, busy = [], []
    for s in ships:
        st = s["nav"]["status"]
        cd = s.get("cooldown", {}).get("remainingSeconds", 0)
        if s["cargo"]["capacity"] == 0:
            role = "scout (flies free)"
        elif roles.can_mine(s):
            role = "miner"
        else:
            role = "cargo"
        if st == "IN_TRANSIT":
            busy.append(f"{s['symbol']} (in transit, {_eta_seconds(s['nav']) or '?'}s)")
        elif cd:
            busy.append(f"{s['symbol']} (cooldown {cd}s)")
        else:
            idle.append(f"{s['symbol']} [{role}] @ {s['nav']['waypointSymbol']}")
    ops = fleet.ops_status()
    lines = [f"IDLE ({len(idle)}): {', '.join(idle) or '—'}",
             f"BUSY ({len(busy)}): {', '.join(busy) or '—'}"]
    if ops["running"]:
        lines.append(f"AUTOPILOT: running (~{ops['started_minutes']:g} min window)")
        for m in ops["recent_log"]:
            lines.append(f"  · {m}")
    elif ops["result"]:
        r = ops["result"]
        if "gained" in r:
            lines.append(f"AUTOPILOT: last run gained {r['gained']:,} cr (≈ {r['per_hour']:,} cr/hr)")
        elif "error" in r:
            lines.append(f"AUTOPILOT: last run errored — {r['error']}")
        elif r.get("stopped"):
            lines.append("AUTOPILOT: stopped")
    else:
        lines.append("AUTOPILOT: idle (start it with st_autopilot_start)")
    return "\n".join(lines)


@tool
async def st_autopilot_start(minutes: float = 20) -> str:
    """Start the fleet autopilot in the BACKGROUND for `minutes`, then return at once.

    Every cargo ship works procurement contracts back-to-back; probes scout. All
    ships share the one rate budget. This does NOT block — it runs while you do
    other things; poll st_autopilot_status to watch progress and credits. This is the
    hands-off way to keep the fleet earning.

    Args:
        minutes: how long the background run should last before it stops on its own.
    """
    from . import fleet
    return fleet.start_ops(float(minutes))


@tool
async def st_autopilot_stop() -> str:
    """Stop the background fleet autopilot if it's running."""
    from . import fleet
    return fleet.stop_ops()


@tool
async def st_knobs() -> str:
    """Read the engine's current strategy knobs — for auditing how the engine is behaving.

    Cash policy (one coherent story): reserve_floor (the single hard cash floor — reinvest
    never dips below it) + max_spend_frac (caps one trade's goods buy to a fraction of credits).
    buy_buffer is legacy (an optional extra comfort threshold for the hauler reinvest).
    Other knobs: min_margin, route_max_age, max_ships, probe_buffer/heavy_buffer, map_target,
    max_probes, window_minutes, sink_volume_mult + sink_supply_cutoff (saturation damping),
    route_strikes (how long a hauler holds a route in the persistent plan),
    contract_strikeouts + contract_cooldown (demote a lead that keeps striking out on
    contracts to trade, and for how long), strategist_cadence_min."""
    from . import fleet
    return ", ".join(f"{k}={v}" for k, v in fleet.knobs().items())


@tool
async def st_tune(knob: str, value: str) -> str:
    """Tune ONE engine knob at runtime (reversible, fine-grained) — takes effect on the
    running autopilot immediately. This is the strategist's micro-control; for a whole
    doctrine in one move use st_strategy instead. Examples:
      st_tune("min_margin", "15")        — surface trade routes in a thin market
      st_tune("max_spend_frac", "0.3")   — commit at most 30% of cash to any one buy (safer)
      st_tune("window_minutes", "8")     — tighter window → faster OODA cadence
      st_tune("sink_supply_cutoff", "HIGH") — stop selling into importers already at HIGH supply

    Args:
        knob: min_margin | max_ships | probe_buffer | map_target | max_probes | reserve_floor |
            max_spend_frac | window_minutes | sink_volume_mult | sink_supply_cutoff |
            route_max_age | route_strikes | contract_strikeouts | contract_cooldown |
            strategist_cadence_min
        value: the new value (a number, or a supply tier like "HIGH" for sink_supply_cutoff)
    """
    from . import fleet
    return fleet.set_knob(knob, value)


@tool
async def st_strategy(name: str = "") -> str:
    """Set or show the fleet STRATEGY preset — a named doctrine that retunes the engine's
    knobs + role policy in ONE move (vs st_tune's single knobs). Takes effect on the
    running engine from the next window. Call with no name to show the current strategy
    and the menu.

    Presets:
      • balanced       — default: contracts seed, trade compounds, dedicated drones mine
      • trade-max      — pure arbitrage: mining off, every hold trades, haulers sooner
      • mining         — mining-heavy: every mining-capable hull digs; a hauler trades/sells
      • contract-grind — capital-safe: prioritise contracts, conservative reinvestment

    Args:
        name: the preset to switch to, or "" to show the current strategy + menu.
    """
    from . import fleet
    if not name:
        cur = fleet.current_strategy()
        presets = fleet.KNOBS.presets()
        menu = "\n".join(
            f"  {'➤' if n == cur['name'] else ' '} {n} — {p['blurb']}"
            for n, p in presets.items())
        return f"strategy: {cur['name']} (mining {'on' if cur['mining'] else 'off'})\n{menu}"
    return fleet.apply_strategy(name)


@tool
async def st_assign(ship: str, role: str) -> str:
    """Pin a specific SHIP to a role, overriding the engine's auto-classifier on the next
    window. Use when your reasoning beats the heuristic — e.g. hold a hauler back to scout,
    or force the frigate to mine. Pass role "auto" to clear the pin.

    Roles: mine | siphon (gas giants — needs a gas-siphon mount, e.g. the frigate) | trade |
    contract (lead/contract worker) | scout | idle (park it) | auto.

    Args:
        ship: ship symbol, e.g. "PROTOTRADERS-4".
        role: the role to pin, or "auto" to clear.
    """
    from . import fleet
    return fleet.set_override(ship, role)


@tool
async def st_report() -> str:
    """Rich fleet telemetry for OODA OBSERVE — credits + credits/hr trajectory toward 1M,
    per-ship role/status/health (flags stranded ships), engine state, the live knobs +
    strategy + per-ship pins, and deterministic HINTS (idle capital, dead routes, stranded
    ships) to seed your decision. Read this first each time you manage the fleet."""
    from . import fleet
    r = await fleet.report()
    if not r.get("ok"):
        return f"Error: {r.get('error')}"
    eng = r["engine"]
    proj = r["projection"]
    mining_s = "on" if r["mining"] else "off"
    run_s = "running" if eng["running"] else "stopped"
    gained = eng["last_gained"]
    last_s = f"+{gained:,}" if gained is not None else "—"
    eta_s = f" · ~{proj['to_1m']}h to 1M" if proj["to_1m"] else ""
    lines = [
        f"CREDITS {r['credits']:,} · {r['ships']} ships · strategy {r['strategy']} (mining {mining_s})",
        f"ENGINE {run_s} · window {eng['window_min']:g}m · last {last_s} cr "
        f"· {eng['per_hour']:,} cr/hr{eta_s}",
        "FLEET:",
    ]
    for s in r["fleet"]:
        pin = f" (pinned {s['pinned']})" if s.get("pinned") else ""
        flag = " ⚠STRANDED" if s["stranded"] else ""
        lines.append(f"  {s['symbol']} [{s['role']}{pin}] {s['status']} @ {s['at']} "
                     f"cargo {s['cargo']}{flag}")
    lines.append("KNOBS: " + ", ".join(f"{k}={v}" for k, v in r["knobs"].items()))
    if r["hints"]:
        lines.append("HINTS:")
        lines += [f"  • {h}" for h in r["hints"]]
    if r.get("decisions"):
        lines.append("MY RECENT DECISIONS: "
                     + " | ".join(f"{d['action']}: {d['detail']}" for d in r["decisions"]))
    if eng["recent_log"]:
        lines.append("RECENT: " + " | ".join(eng["recent_log"]))
    return "\n".join(lines)


@tool
async def st_ship(ship: str) -> str:
    """Full status for one ship — nav, fuel, cargo, and crew/cooldown.

    Args:
        ship: ship symbol, e.g. "PROTOTRADER-1".
    """
    try:
        s = await call("GET", f"/my/ships/{ship}")
    except SpaceTradersError as e:
        return f"Error: {e}"
    cd = s.get("cooldown", {}).get("remainingSeconds", 0)
    extra = f" | cooldown {cd}s" if cd else ""
    if s.get("nav", {}).get("status") == "IN_TRANSIT":
        eta = _eta_seconds(s["nav"])
        if eta is not None:
            # Nudge the yield: an agent that lands here mid-transit should wait, not
            # re-check in a loop (#1702). One check is fine; a second means wait().
            extra += f" | arriving in {eta}s → wait({eta}, …) to yield, don't re-check"
    return _ship_line(s) + extra


@tool
async def st_orbit(ship: str) -> str:
    """Move a ship into orbit (required before navigating, mining, or jumping).

    Args:
        ship: ship symbol.
    """
    try:
        d = await call("POST", f"/my/ships/{ship}/orbit")
    except SpaceTradersError as e:
        return f"Error: {e}"
    return f"{ship} now in ORBIT @ {d.get('nav', {}).get('waypointSymbol', '?')}"


@tool
async def st_dock(ship: str) -> str:
    """Dock a ship at its current waypoint (required to refuel, trade, or sell).

    Args:
        ship: ship symbol.
    """
    try:
        d = await call("POST", f"/my/ships/{ship}/dock")
    except SpaceTradersError as e:
        return f"Error: {e}"
    return f"{ship} now DOCKED @ {d.get('nav', {}).get('waypointSymbol', '?')}"


@tool
async def st_navigate(ship: str, waypoint: str, mode: str = "") -> str:
    """Low-level single hop with an explicit flight `mode` — prefer st_travel
    (it handles fuel + routing); use st_navigate only to force a mode. Auto-orbits.

    Burns fuel; returns the ETA in SECONDS and the exact ``wait(eta, …)`` call to
    yield until arrival — do NOT poll st_ship in a loop to wait it out (that stacks
    wake-ups and burns the turn). Same system only — use a jump gate for
    interstellar travel. ``mode`` sets the flight mode before flying:
    CRUISE (default, fuel ≈ distance), DRIFT (≈1 fuel, slow — use to limp to a
    fuel station when low), BURN (2× fuel, fast), STEALTH. CRUISE fuel cost equals
    the distance, so if fuel < distance, DRIFT instead.

    Args:
        ship: ship symbol.
        waypoint: destination waypoint symbol, e.g. "X1-DF55-B6".
        mode: optional flight mode (CRUISE/DRIFT/BURN/STEALTH).
    """
    if mode:
        try:
            await call("PATCH", f"/my/ships/{ship}/nav", json={"flightMode": mode.upper()})
        except SpaceTradersError as e:
            return f"Error: {e}"
    try:
        await call("POST", f"/my/ships/{ship}/orbit")  # harmless if already orbiting
    except SpaceTradersError:
        pass
    try:
        d = await call("POST", f"/my/ships/{ship}/navigate", json={"waypointSymbol": waypoint})
    except SpaceTradersError as e:
        return f"Error: {e}"
    nav = d.get("nav", {})
    fuel = d.get("fuel", {})
    eta = _eta_seconds(nav)
    eta_s = f"{eta}s" if eta is not None else "?"
    mode_s = nav.get("flightMode", mode or "CRUISE")
    fuel_s = f"{fuel.get('current', '?')}/{fuel.get('capacity', '?')}"
    # Hand the agent the ETA in SECONDS + the exact wait() call — don't make it diff an
    # ISO arrival against current_time (it lowballs and then polls, stacking wakes, #1702).
    return (
        f"{ship} → {waypoint} [{mode_s}]: IN_TRANSIT, arriving in {eta_s} | fuel {fuel_s}. "
        f"Don't poll st_ship to wait it out — call wait({eta if eta is not None else '<eta>'}, "
        f'"<what to do when {ship} arrives at {waypoint}>") ONCE to yield until arrival.'
    )


@tool
async def st_plan_route(system: str, from_waypoint: str, to_waypoint: str) -> str:
    """Plan a hop: distance, CRUISE fuel cost, and the nearest fuel station.

    CRUISE fuel cost ≈ the distance, so if a ship's fuel is below this, it can't
    reach the target in one CRUISE — DRIFT (≈1 fuel) to the nearest fuel station
    first, or use st_travel which handles that automatically.

    Args:
        system: system symbol, e.g. "X1-XU2".
        from_waypoint: origin waypoint symbol.
        to_waypoint: destination waypoint symbol.
    """
    try:
        d = await _distance(system, from_waypoint, to_waypoint)
        fuel = await _nearest_fuel(system, to_waypoint)
    except SpaceTradersError as e:
        return f"Error: {e}"
    fuel_note = (f"nearest fuel to dest: {fuel[0]} ({fuel[1]:.0f} away)"
                 if fuel else "no fuel station in system")
    return (f"{from_waypoint} → {to_waypoint}: distance {d:.0f}, "
            f"CRUISE fuel ≈ {d:.0f} | {fuel_note}")


@tool
async def st_travel(ship: str, destination: str) -> str:
    """The DEFAULT way to move a ship: send it to a destination, handling fuel
    automatically (one hop).

    The reliable way to move: it refuels if docked low on fuel, picks CRUISE when
    fuel covers the distance, and otherwise routes via the nearest fuel station —
    CRUISE there if reachable, else DRIFT (≈1 fuel, slow) to avoid stranding. This
    is ONE hop and returns immediately with an ETA; if it reports a fuel stop,
    wait for arrival (st_ship shows the ETA) and call st_travel again for the same
    destination until the ship is there. Same system only.

    Args:
        ship: ship symbol.
        destination: destination waypoint symbol in the same system.
    """
    try:
        s = await call("GET", f"/my/ships/{ship}")
    except SpaceTradersError as e:
        return f"Error: {e}"
    nav = s["nav"]
    here = nav["waypointSymbol"]
    system = nav["systemSymbol"]
    if nav["status"] == "IN_TRANSIT":
        eta = _eta_seconds(nav)
        return (
            f"{ship} already IN_TRANSIT → {here}, arriving in {eta}s. "
            f'Call wait({eta}, "call st_travel({ship}, {destination}) again") ONCE — don\'t poll.'
        )
    if here == destination:
        return f"{ship} is already at {destination}."

    fuel = s["fuel"]["current"]
    cap = s["fuel"]["capacity"]
    # Top off if we're sitting on a fuel market and not full (cheap insurance).
    if cap and fuel < cap:
        try:
            await call("POST", f"/my/ships/{ship}/dock")
            r = await call("POST", f"/my/ships/{ship}/refuel")
            fuel = r.get("fuel", {}).get("current", fuel)
        except SpaceTradersError:
            pass  # this waypoint doesn't sell fuel — carry on with what we have

    try:
        dist = await _distance(system, here, destination)
    except SpaceTradersError as e:
        return f"Error: {e}"

    # Direct CRUISE if fuel covers it (or the ship doesn't use fuel, e.g. a probe).
    if cap == 0 or fuel >= dist + 1:
        return await st_navigate.ainvoke({"ship": ship, "waypoint": destination, "mode": "CRUISE"})

    # Not enough fuel for a direct CRUISE — route via the nearest fuel station, or DRIFT.
    speed = (s.get("engine") or {}).get("speed") or 30   # DRIFT ≈ 1 fuel but ~10× slow
    cap_min = _max_drift_min()                            # tunable via the max_drift_min knob

    def _drift_min(d: float) -> float:
        return (d * 250 / max(speed, 1) + 15) / 60       # dist × 250/speed + 15s, in minutes

    try:
        fstop = await _nearest_fuel(system, here)
    except SpaceTradersError as e:
        return f"Error: {e}"
    if not fstop or fstop[0] == here:
        # No closer fuel station — the only way is a DRIFT straight there. Refuse a marathon:
        # a multi-hour DRIFT ties the ship + its cargo up for nothing. Skip; let the job pick a
        # closer target. st_navigate(ship, dest, DRIFT) still forces it if you really mean to.
        dm = _drift_min(dist)
        if dm > cap_min:
            return (f"REFUSED: {destination} is ~{dm:.0f} min away by DRIFT (no fuel stop en route; "
                    f"cap {cap_min:.0f} min) — too far to tie up {ship}. Skipped — pick a closer "
                    f"target, or st_navigate({ship}, {destination}, DRIFT) to force it.")
        out = await st_navigate.ainvoke({"ship": ship, "waypoint": destination, "mode": "DRIFT"})
        return f"(low fuel, no closer fuel station) {out}"
    fwp, fdist = fstop
    mode = "CRUISE" if fuel >= fdist + 1 else "DRIFT"
    if mode == "DRIFT" and _drift_min(fdist) > cap_min:
        return (f"REFUSED: even the nearest fuel stop ({fwp}) is ~{_drift_min(fdist):.0f} min by DRIFT "
                f"(cap {cap_min:.0f} min) — {destination} is out of practical range for {ship}. Skipped.")
    out = await st_navigate.ainvoke({"ship": ship, "waypoint": fwp, "mode": mode})
    return f"FUEL STOP en route to {destination}: {out}\n  → on arrival, call st_travel({ship}, {destination}) again."


@tool
async def st_refuel(ship: str) -> str:
    """Refuel a ship (must be DOCKED at a waypoint that sells fuel).

    Args:
        ship: ship symbol.
    """
    try:
        d = await call("POST", f"/my/ships/{ship}/refuel")
    except SpaceTradersError as e:
        return f"Error: {e}"
    fuel = d.get("fuel", {})
    spent = d.get("transaction", {}).get("totalPrice", "?")
    return f"{ship} refueled to {fuel.get('current', '?')}/{fuel.get('capacity', '?')} (spent {spent} cr)"


# ── The galaxy: waypoints + markets ──────────────────────────────────────────


@tool
async def st_transfer(from_ship: str, to_ship: str, good: str, units: int) -> str:
    """Move cargo from one of YOUR ships to another (both at the same waypoint).

    The fleet-logistics move: a miner fills up, a hauler carries it to market. Only
    works between your own co-located ships — there's no trade with other players.

    Args:
        from_ship: ship to take cargo from.
        to_ship: ship to give cargo to.
        good: trade-good symbol.
        units: how many units to move.
    """
    try:
        d = await call("POST", f"/my/ships/{from_ship}/transfer",
                       json={"tradeSymbol": good.upper(), "units": int(units), "shipSymbol": to_ship})
    except SpaceTradersError as e:
        return f"Error: {e}"
    return f"Transferred {units}×{good.upper()} {from_ship} → {to_ship}. {_cargo_line(d.get('cargo', {}))}"


@tool
async def st_shipyard(waypoint: str) -> str:
    """List the ships a shipyard sells (with prices if one of your ships is there).

    Args:
        waypoint: a SHIPYARD waypoint symbol, e.g. "X1-XU2-A2".
    """
    system = _system_of(waypoint)
    try:
        sy = await call("GET", f"/systems/{system}/waypoints/{waypoint}/shipyard")
    except SpaceTradersError as e:
        return f"Error: {e}"
    ships = sy.get("ships")
    if ships:
        rows = [f"  {s['type']}: {s['purchasePrice']:,} cr — {s.get('frame', {}).get('name', '?')}"
                for s in ships]
        return f"Shipyard @ {waypoint} (live prices):\n" + "\n".join(rows)
    types = ", ".join(t["symbol"] if "symbol" in t else t["type"] for t in sy.get("shipTypes", []))
    return (f"Shipyard @ {waypoint} sells: {types or '—'}\n"
            f"  (dock a ship here to see prices; buy with st_buy_ship)")


@tool
async def st_buy_ship(waypoint: str, ship_type: str) -> str:
    """Buy a ship at a shipyard (one of your ships must be at the waypoint).

    Common types: SHIP_PROBE (cheap scout), SHIP_MINING_DRONE (mines unattended),
    SHIP_LIGHT_HAULER (cargo), SHIP_LIGHT_SHUTTLE. Use st_shipyard to see what's
    sold + the price.

    Args:
        waypoint: the SHIPYARD waypoint symbol.
        ship_type: the ship type to buy, e.g. "SHIP_MINING_DRONE".
    """
    # HITL gate: a high-value purchase pauses for operator approval (LangGraph
    # interrupt → A2A input-required → resume). The operator's fleet spend over a
    # threshold is genuinely their call, not the agent's.
    system = _system_of(waypoint)
    price = None
    try:
        sy = await call("GET", f"/systems/{system}/waypoints/{waypoint}/shipyard")
        price = next((sh["purchasePrice"] for sh in sy.get("ships", [])
                      if sh.get("type") == ship_type.upper()), None)
    except SpaceTradersError:
        pass  # price unknown → buy without the gate (the API still enforces credits)
    if price is not None and price > _BUY_APPROVAL_THRESHOLD:
        from langgraph.types import interrupt
        decision = interrupt({
            "kind": "approval",
            "title": "Approve high-value ship purchase?",
            "message": f"Buy {ship_type.upper()} at {waypoint} for {price:,} cr? "
                       f"Reply 'approve' to proceed or 'deny' to cancel.",
            "amount": price,
        })
        if str(decision).strip().lower() not in ("approve", "approved", "yes", "y", "ok", "true"):
            return f"Purchase of {ship_type.upper()} ({price:,} cr) cancelled — operator did not approve."
    try:
        d = await call("POST", "/my/ships",
                       json={"shipType": ship_type.upper(), "waypointSymbol": waypoint})
    except SpaceTradersError as e:
        return f"Error: {e}"
    s = d.get("ship", {})
    t = d.get("transaction", {})
    ag = d.get("agent", {})
    # A manual buy IS capital deployment — the same ground truth the engine's ladder
    # stamps (fleet._buy_ship_at_yard). st-idle-capital's run_prompt sends the agent
    # HERE, so without the stamp the watch re-tripped right after its own playbook was
    # followed, claiming 'no ship purchase' — false. And st-drawdown: an operator-
    # approved hull converts credits into an ASSET, so the high-water mark steps down
    # by the spend (receipt ``price`` first — ShipyardTransaction's amount field — the
    # HITL gate's quote as fallback) or the alarm fires on the exact deliberate buy
    # the approval licensed.
    from . import watches as W
    W.stamp_deployment()
    W.reconcile_deployment(int(t.get("price") or price or 0))
    return (f"✦ Bought {s.get('symbol')} ({ship_type.upper()}) for "
            f"{t.get('price', '?'):,} cr. Credits now {ag.get('credits', '?'):,}.")


_WP_PAGES = 12   # ×20/page ≈ 240 waypoints — plenty for any system


async def _all_waypoints(system: str, params: dict) -> list:
    """Every waypoint matching ``params``, auto-paginated. The API caps a page at 20
    and big systems hold far more, so a single GET silently truncates the list — fine
    for a candidate pool, fatal where the ABSENCE of a match is acted on (the sell
    guard jettisons cargo on an empty buyer scan, so a buyer past page 1 must still
    be seen). Errors propagate: a half-finished scan must read as failed, never as a
    shorter complete list."""
    wps: list = []
    for page in range(1, _WP_PAGES + 1):
        batch = await call("GET", f"/systems/{system}/waypoints",
                           params={**params, "limit": 20, "page": page})
        if not batch:
            break
        wps.extend(batch)
        if len(batch) < 20:
            break
    return wps


@tool
async def st_waypoints(system: str, trait: str = "") -> str:
    """Scan a system's waypoints (auto-paginated), optionally filtered by a trait.

    Pass a ``trait`` to get the focused list you actually need (MARKETPLACE, SHIPYARD,
    ASTEROID, ASTEROID_FIELD, FUEL_STATION, JUMP_GATE) — that's the cheap, common call.
    Omit it and a big system returns a COMPACT SUMMARY (counts by type + the actionable
    waypoints) rather than dumping every rock; re-query with a trait for a full filtered
    list. Each line is ``SYMBOL [TYPE] (x,y)`` plus short flags (market/shipyard/fuel/mineable).

    Args:
        system: system symbol, e.g. "X1-DF55".
        trait: optional trait or waypoint-type filter (recommended).
    """
    # The API filters waypoint TYPES (ASTEROID, FUEL_STATION, JUMP_GATE, …) via ?type=
    # and traits (MARKETPLACE, SHIPYARD, …) via ?traits= — sending a type as a trait 422s.
    _TYPES = {"PLANET", "GAS_GIANT", "MOON", "ORBITAL_STATION", "JUMP_GATE",
              "ASTEROID_FIELD", "ASTEROID", "ENGINEERED_ASTEROID", "ASTEROID_BASE",
              "NEBULA", "DEBRIS_FIELD", "GRAVITY_WELL", "ARTIFICIAL_GRAVITY_WELL",
              "FUEL_STATION"}
    base: dict = {}
    if trait:
        f = trait.upper()
        base["type" if f in _TYPES else "traits"] = f
    try:
        wps = await _all_waypoints(system, base)
    except SpaceTradersError as e:
        return f"Error: {e}"
    if not wps:
        return f"No waypoints in {system}" + (f" with trait {trait}" if trait else "")

    _KEY = {"MARKETPLACE": "market", "SHIPYARD": "shipyard", "FUEL_STATION": "fuel"}

    def _row(w: dict) -> str:
        flags = [_KEY[t["symbol"]] for t in w.get("traits", []) if t["symbol"] in _KEY]
        if (w.get("type") or "") == "FUEL_STATION":
            flags.append("fuel")             # it's a type, never a trait — _KEY misses it
        if "ASTEROID" in (w.get("type") or ""):
            flags.append("mineable")
        tail = " · " + " ".join(flags) if flags else ""
        return f"  {w['symbol']} [{w['type']}] ({w.get('x')},{w.get('y')}){tail}"

    rows = [_row(w) for w in wps]
    CAP = 60
    if trait or len(rows) <= CAP:
        head = f"{system} waypoints ({len(wps)}{', ' + trait.upper() if trait else ''}):"
        return head + "\n" + "\n".join(rows)

    # Unfiltered + long → a type summary + only the actionable waypoints (keep the context lean).
    from collections import Counter
    by_type = Counter(w.get("type", "?") for w in wps)
    notable = [r for r in rows if any(f in r for f in ("market", "shipyard", "fuel", "mineable"))]
    summary = ", ".join(f"{n}×{t}" for t, n in by_type.most_common())
    return (f"{system}: {len(wps)} waypoints — {summary}.\n"
            f"Actionable ({len(notable)} markets/shipyards/fuel/asteroids):\n"
            + "\n".join(notable[:CAP])
            + "\n(re-query st_waypoints(system, trait=MARKETPLACE|SHIPYARD|ASTEROID|…) for a full filtered list)")


@tool
async def st_market(waypoint: str) -> str:
    """Market at a waypoint: imports, exports, and live trade-good prices.

    Live purchase/sell prices only show when one of YOUR ships is at the
    waypoint; otherwise you see the import/export list.

    Args:
        waypoint: a MARKETPLACE waypoint symbol, e.g. "X1-DF55-B6".
    """
    system = _system_of(waypoint)
    try:
        m = await call("GET", f"/systems/{system}/waypoints/{waypoint}/market")
    except SpaceTradersError as e:
        return f"Error: {e}"
    goods = m.get("tradeGoods")
    if goods:
        rows = [f"  {g['symbol']}: buy {g['purchasePrice']} / sell {g['sellPrice']} "
                f"({g.get('supply', '?')}, vol {g.get('tradeVolume', '?')})" for g in goods]
        return f"Market @ {waypoint} (live prices):\n" + "\n".join(rows)
    imp = ", ".join(g["symbol"] for g in m.get("imports", [])) or "—"
    exp = ", ".join(g["symbol"] for g in m.get("exports", [])) or "—"
    exch = ", ".join(g["symbol"] for g in m.get("exchange", [])) or "—"
    return (f"Market @ {waypoint} (no ship present — list only):\n"
            f"  imports: {imp}\n  exports: {exp}\n  exchange: {exch}")


async def _good_markets(system: str, good: str) -> tuple:
    """(buy_waypoints, sell_waypoints) for a good — exported/exchanged means you can
    BUY it there, imported/exchanged means you can SELL/deliver it there. An EXCHANGE
    listing trades BOTH ways, so those markets appear on both sides: counting it only
    as a buy source left the fleet's sell-reroute blind to exchange takers (goods
    jettisoned despite a legal in-system buyer) and contradicted the assignment pool's
    imports∪exchange definition of a buying market. Plain helper shared by the tool
    and the fleet engine. The marketplace list is PAGINATED (the API caps a page at
    20): the sell guard treats an empty sell side as PROOF of no in-system buyer and
    destroys cargo on it, so a one-page scan in a >20-marketplace system would
    'prove' absence while the only importer sat on page 2. A scan the page cap may
    have cut short raises instead of returning — possibly-incomplete is unproven,
    and every caller already treats an error that way. The SAME hole exists one
    level down: a per-market GET that fails (this scan is the engine's burstiest
    call pattern on the fleet's one shared rate budget, so an exhausted-retries 429
    is the live norm, and the failed market can be the sole importer) must not be
    silently dropped — a clean return with markets missing is the empty-side lie
    again, so ANY skipped market fails the whole scan loud."""
    want = good.upper()
    wps = await _all_waypoints(system, {"traits": "MARKETPLACE"})
    if len(wps) >= _WP_PAGES * 20:
        raise SpaceTradersError(f"marketplace scan for {want} hit the {_WP_PAGES}-page "
                                f"cap — absence of a buyer can't be proven")
    buy, sell, skipped = [], [], 0
    for w in wps:
        try:
            m = await call("GET", f"/systems/{system}/waypoints/{w['symbol']}/market")
        except SpaceTradersError:
            skipped += 1    # listings UNKNOWN, not empty — tallied, judged after the loop
            continue
        exch = {g["symbol"] for g in m.get("exchange", [])}
        if want in {g["symbol"] for g in m.get("exports", [])} | exch:
            buy.append(w["symbol"])
        if want in {g["symbol"] for g in m.get("imports", [])} | exch:
            sell.append(w["symbol"])
    if skipped:
        raise SpaceTradersError(f"market scan for {want} skipped {skipped} of "
                                f"{len(wps)} marketplace(s) (GET failed) — absence "
                                f"of a buyer can't be proven")
    return buy, sell


@tool
async def st_find_market(system: str, good: str) -> str:
    """Scan every market in a system for who SELLS or BUYS a good (no ship needed).

    Reads each marketplace's import/export/exchange lists — the supply chain map
    for a trade or a procurement contract: buy where it's exported, sell/deliver
    where it's imported.

    Args:
        system: system symbol, e.g. "X1-XU2".
        good: trade-good symbol, e.g. "ALUMINUM_ORE".
    """
    try:
        buy, sell = await _good_markets(system, good)
    except SpaceTradersError as e:
        return f"Error: {e}"
    return (f"{good.upper()} in {system}:\n"
            f"  BUY at:  {', '.join(buy) or '— none'}\n"
            f"  SELL at: {', '.join(sell) or '— none'}")


@tool
async def st_trade_routes(system: str, limit: int = 8) -> str:
    """Map a system's arbitrage routes — goods exported one place and imported
    another, so you can buy low and sell high.

    Structural map from each market's import/export lists (no ship needed; live
    per-unit prices need a ship at the market — station a probe to scout them).
    Each route is a good with a source (export) and a sink (import).

    Args:
        system: system symbol, e.g. "X1-XU2".
        limit: max routes to list.
    """
    try:
        wps = await call("GET", f"/systems/{system}/waypoints",
                         params={"traits": "MARKETPLACE", "limit": 20})
    except SpaceTradersError as e:
        return f"Error: {e}"
    exporters: dict[str, list] = {}
    importers: dict[str, list] = {}
    markets: list[dict] = []
    for w in wps:
        try:
            m = await call("GET", f"/systems/{system}/waypoints/{w['symbol']}/market")
        except SpaceTradersError:
            continue
        markets.append({"waypointSymbol": w["symbol"], "tradeGoods": m.get("tradeGoods", [])})
        for g in m.get("exports", []):
            exporters.setdefault(g["symbol"], []).append(w["symbol"])
        for g in m.get("imports", []):
            importers.setdefault(g["symbol"], []).append(w["symbol"])
    routes = []
    for good in sorted(set(exporters) & set(importers)):
        routes.append(f"  {good}: buy @ {exporters[good][0]} → sell @ {importers[good][0]}")
    if not routes:
        return f"No export→import arbitrage routes found in {system}."
    # Price-ranked best, where live prices exist (a ship has visited the market). The
    # waypoint scan carries coordinates, so the ranking is time-aware (net-per-second —
    # see analysis._lane_score) exactly like the engine's own dispatch ranking.
    from .analysis import best_route
    best = best_route(markets, coords={w["symbol"]: (w["x"], w["y"]) for w in wps
                                       if w.get("x") is not None and w.get("y") is not None})
    head = (f"💰 Best route: {best['good']} buy @ {best['buy_at']} → sell @ "
            f"{best['sell_at']} (+{best['profit_per_unit']:,}/unit × {best.get('volume', '?')} vol, "
            f"{best.get('kind', '?')})\n" if best else "")
    return (head + f"Trade routes in {system} (buy-export → sell-import):\n"
            + "\n".join(routes[:limit])
            + "\n  (station a ship/probe at a market for live per-unit prices)")


# ── Mining + trading ─────────────────────────────────────────────────────────


@tool
async def st_survey(ship: str) -> str:
    """Survey the current asteroid to reveal its deposits (needs a SURVEYOR mount).

    Caches the surveys so a later st_extract(ship, prefer="ALUMINUM_ORE") can
    target a specific ore instead of mining blind. Surveys expire after a few
    minutes. Ship must be in ORBIT at an asteroid.

    Args:
        ship: ship symbol.
    """
    try:
        d = await call("POST", f"/my/ships/{ship}/survey")
    except SpaceTradersError as e:
        return f"Error: {e}"
    surveys = d.get("surveys", [])
    _SURVEYS[ship] = surveys
    cd = d.get("cooldown", {}).get("remainingSeconds", "?")
    lines = []
    for sv in surveys:
        deps = ", ".join(sorted({x["symbol"] for x in sv.get("deposits", [])}))
        lines.append(f"  [{sv['size']}] {deps}")
    return f"{ship} surveyed {len(surveys)} site(s) | cooldown {cd}s:\n" + "\n".join(lines)


@tool
async def st_extract(ship: str, prefer: str = "") -> str:
    """Mine the current waypoint (ship must be in ORBIT at an asteroid).

    Yields ore into cargo and starts a cooldown. If ``prefer`` is given and a
    cached survey (from st_survey) for this ship contains that good, the extract
    targets it; otherwise it mines whatever the rock gives.

    Args:
        ship: ship symbol.
        prefer: optional trade-good to target, e.g. "ALUMINUM_ORE" (needs a prior survey).
    """
    body = None
    if prefer:
        want = prefer.upper()
        for sv in _SURVEYS.get(ship, []):
            if any(x.get("symbol") == want for x in sv.get("deposits", [])):
                body = {"survey": sv}
                break
    try:
        d = await call("POST", f"/my/ships/{ship}/extract", json=body)
    except SpaceTradersError as e:
        if body and "survey" in str(e).lower():        # survey expired/exhausted — drop & mine plain
            _SURVEYS.pop(ship, None)
            return await st_extract.ainvoke({"ship": ship})
        return f"Error: {e}"
    y = d.get("extraction", {}).get("yield", {})
    cd = d.get("cooldown", {}).get("remainingSeconds", "?")
    cargo = d.get("cargo", {})
    tag = " (targeted)" if body else ""
    return (f"{ship} extracted {y.get('units', '?')}×{y.get('symbol', '?')}{tag} | "
            f"cooldown {cd}s | {_cargo_line(cargo)}")


@tool
async def st_siphon(ship: str) -> str:
    """Siphon gases from a GAS_GIANT (ship must be in ORBIT at a gas giant, with a gas-siphon
    mount). Yields HYDROCARBON / LIQUID_HYDROGEN / LIQUID_NITROGEN into cargo and starts a
    cooldown — higher yield than ore mining (siphon strength ~10–20 vs a laser's 3–5).

    Args:
        ship: ship symbol (must carry a MOUNT_GAS_SIPHON_*).
    """
    try:
        d = await call("POST", f"/my/ships/{ship}/siphon")
    except SpaceTradersError as e:
        return f"Error: {e}"
    y = d.get("siphon", {}).get("yield", {})
    cd = d.get("cooldown", {}).get("remainingSeconds", "?")
    return (f"{ship} siphoned {y.get('units', '?')}×{y.get('symbol', '?')} | "
            f"cooldown {cd}s | {_cargo_line(d.get('cargo', {}))}")


@tool
async def st_jettison(ship: str, good: str, units: int) -> str:
    """Dump cargo into space — free up the hold for what you actually want.

    Args:
        ship: ship symbol.
        good: trade-good symbol to jettison.
        units: how many units to dump.
    """
    try:
        d = await call("POST", f"/my/ships/{ship}/jettison",
                       json={"symbol": good.upper(), "units": int(units)})
    except SpaceTradersError as e:
        return f"Error: {e}"
    return f"{ship} jettisoned {units}×{good.upper()}. {_cargo_line(d.get('cargo', {}))}"


@tool
async def st_purchase(ship: str, good: str, units: int) -> str:
    """Buy cargo at the current market (ship must be DOCKED at a MARKETPLACE).

    Args:
        ship: ship symbol.
        good: trade-good symbol to buy, e.g. "ALUMINUM_ORE".
        units: how many units to buy.
    """
    try:
        d = await call("POST", f"/my/ships/{ship}/purchase",
                       json={"symbol": good.upper(), "units": int(units)})
    except SpaceTradersError as e:
        return f"Error: {e}"
    t = d.get("transaction", {})
    ag = d.get("agent", {})
    return (f"Bought {t.get('units', '?')}×{t.get('tradeSymbol', good)} for "
            f"{t.get('totalPrice', '?')} cr ({t.get('pricePerUnit', '?')}/u). "
            f"Credits now {ag.get('credits', '?'):,}. {_cargo_line(d.get('cargo', {}))}")


@tool
async def st_sell(ship: str, good: str, units: int) -> str:
    """Sell cargo at the current market (ship must be DOCKED at a MARKETPLACE).

    AUTO-CHUNKS to the market's per-transaction limit (tradeVolume), so a low-limit good
    (e.g. CLOTHING cap 20) sells in batches instead of erroring [4604].

    Args:
        ship: ship symbol.
        good: trade-good symbol to sell, e.g. "IRON_ORE".
        units: how many units to sell.
    """
    good, units = good.upper(), int(units)
    try:  # read the market's per-transaction volume limit for this good
        s = await call("GET", f"/my/ships/{ship}")
        wp = s["nav"]["waypointSymbol"]
        m = await call("GET", f"/systems/{_system_of(wp)}/waypoints/{wp}/market")
        vol = next((g.get("tradeVolume", 20) for g in m.get("tradeGoods", []) if g["symbol"] == good), 20) or 20
    except SpaceTradersError:
        vol = 20
    sold, total, credits, cargo = 0, 0, None, {}
    while sold < units:
        try:
            d = await call("POST", f"/my/ships/{ship}/sell",
                           json={"symbol": good, "units": min(units - sold, vol)})
        except SpaceTradersError as e:
            if sold == 0:
                return f"Error: {e}"
            break
        t = d.get("transaction", {})
        sold += t.get("units", 0)
        total += t.get("totalPrice", 0)
        credits = d.get("agent", {}).get("credits")
        cargo = d.get("cargo", {})
    return (f"Sold {sold}×{good} for {total:,} cr"
            + (f". Credits now {credits:,}." if credits is not None else ".")
            + f" {_cargo_line(cargo)}")


# ── Contracts ────────────────────────────────────────────────────────────────


@tool
async def st_contracts() -> str:
    """List your ACTIONABLE contracts — terms, pay, deadline, and what to do next.

    Fulfilled contracts are DONE (payout collected) — they're summarized, not listed,
    so you don't try to act on them again."""
    try:
        cs = await call("GET", "/my/contracts")
    except SpaceTradersError as e:
        return f"Error: {e}"
    if not cs:
        return "No contracts. Negotiate one with st_negotiate_contract (a ship at a faction waypoint)."
    active = [c for c in cs if not c.get("fulfilled")]
    done = [c for c in cs if c.get("fulfilled")]
    lines = []
    for c in active:
        terms = c.get("terms", {})
        pay = terms.get("payment", {})
        deliveries = terms.get("deliver", [])
        deliver = "; ".join(
            f"{d['unitsFulfilled']}/{d['unitsRequired']} {d['tradeSymbol']} → {d['destinationSymbol']}"
            for d in deliveries) or "—"
        ready = c.get("accepted") and deliveries and all(
            d.get("unitsFulfilled", 0) >= d.get("unitsRequired", 0) for d in deliveries)
        if ready:
            nxt = "→ READY TO FULFILL (st_fulfill_contract)"
        elif c.get("accepted"):
            nxt = "→ deliver the goods (st_deliver), then fulfill"
        else:
            nxt = "→ OPEN: accept it (st_accept_contract) to collect the advance"
        lines.append(f"  {c['id']} [{c['type']}] pay {pay.get('onAccepted', 0)}+"
                     f"{pay.get('onFulfilled', 0)} cr | deliver: {deliver} | by {terms.get('deadline', '?')}\n"
                     f"      {nxt}")
    head = (f"Active contracts ({len(active)}):\n" + "\n".join(lines)) if active else "No active contracts."
    if done:
        head += f"\n({len(done)} already fulfilled — DONE, do not fulfill again.)"
    if not active:
        head += " Negotiate a new one with st_negotiate_contract."
    return head


@tool
async def st_accept_contract(contract_id: str) -> str:
    """Accept a contract by id (pays the on-accepted advance immediately).

    Args:
        contract_id: the contract id from st_contracts.
    """
    try:
        d = await call("POST", f"/my/contracts/{contract_id}/accept")
    except SpaceTradersError as e:
        return f"Error: {e}"
    ag = d.get("agent", {})
    return f"Accepted {contract_id}. Advance paid — credits now {ag.get('credits', '?'):,}."


@tool
async def st_negotiate_contract(ship: str) -> str:
    """Get a fresh contract (a ship must be at a faction's waypoint, e.g. its HQ).

    Use when you've run out of work — negotiates a new contract from the local
    faction. You can only hold a limited number of unfulfilled contracts at once.

    Args:
        ship: a ship parked at a faction-controlled waypoint.
    """
    try:
        d = await call("POST", f"/my/ships/{ship}/negotiate/contract")
    except SpaceTradersError as e:
        return f"Error: {e}"
    c = d.get("contract", {})
    terms = c.get("terms", {})
    deliver = "; ".join(f"{x['unitsRequired']} {x['tradeSymbol']} → {x['destinationSymbol']}"
                        for x in terms.get("deliver", [])) or "—"
    pay = terms.get("payment", {})
    return (f"New contract {c.get('id')} [{c.get('type')}]: deliver {deliver} | "
            f"pay {pay.get('onAccepted', 0)}+{pay.get('onFulfilled', 0)} cr. Accept it to start.")


@tool
async def st_deliver(contract_id: str, ship: str, good: str, units: int) -> str:
    """Deliver cargo toward a contract (ship must be DOCKED at the destination).

    Args:
        contract_id: the contract id.
        ship: the ship carrying the goods.
        good: trade-good symbol to deliver, e.g. "ALUMINUM_ORE".
        units: how many units to deliver.
    """
    try:
        d = await call("POST", f"/my/contracts/{contract_id}/deliver",
                       json={"shipSymbol": ship, "tradeSymbol": good.upper(), "units": int(units)})
    except SpaceTradersError as e:
        return f"Error: {e}"
    deliv = d.get("contract", {}).get("terms", {}).get("deliver", [{}])[0]
    return (f"Delivered {units}×{good.upper()} to {contract_id}: now "
            f"{deliv.get('unitsFulfilled', '?')}/{deliv.get('unitsRequired', '?')}. "
            f"{_cargo_line(d.get('cargo', {}))}")


@tool
async def st_fulfill_contract(contract_id: str) -> str:
    """Fulfill a fully-delivered contract — collect the on-fulfilled payout.

    Args:
        contract_id: the contract id (all deliver terms must be met).
    """
    try:
        d = await call("POST", f"/my/contracts/{contract_id}/fulfill")
    except SpaceTradersError as e:
        # Already fulfilled (4504) is DONE, not a failure — return a terminal, non-error
        # message so the agent moves on instead of retrying the same call (the 4504 spam).
        if getattr(e, "code", None) == 4504 or "already been fulfilled" in str(e).lower():
            return (f"Contract {contract_id} is already fulfilled — payout already collected, "
                    f"nothing to do. Don't retry; negotiate a new contract (st_negotiate_contract).")
        return f"Error: {e}"
    ag = d.get("agent", {})
    return f"✦ Contract {contract_id} FULFILLED. Credits now {ag.get('credits', '?'):,}."


_DOCS_SPEC: dict | None = None


async def _load_spec() -> dict:
    """Fetch + cache the official SpaceTraders OpenAPI spec (the authoritative reference)."""
    global _DOCS_SPEC
    if _DOCS_SPEC is not None:
        return _DOCS_SPEC
    import httpx
    urls = [
        "https://stoplight.io/api/v1/projects/spacetraders/spacetraders/nodes/reference/SpaceTraders.json",
        "https://raw.githubusercontent.com/SpaceTradersAPI/api-docs/main/reference/SpaceTraders.json",
    ]
    async with httpx.AsyncClient(timeout=15, follow_redirects=True) as c:
        for u in urls:
            try:
                d = (await c.get(u)).json()
                if isinstance(d, dict) and "paths" in d:
                    _DOCS_SPEC = d
                    return d
            except Exception:  # noqa: BLE001
                continue
    _DOCS_SPEC = {}
    return _DOCS_SPEC


# ── exploration & the frontier (v2.0, docs/sdk-round2.md) ───────────────────────────

@tool
async def st_chart(ship: str) -> str:
    """Chart the ship's current waypoint — reveal its hidden traits to the whole galaxy
    (an uncharted waypoint shows only UNCHARTED until someone does this). Charting is how
    the fleet discovers markets/shipyards the price map can't see, and it counts toward a
    `spacetraders:charted_count` goal.

    Args:
        ship: ship symbol (must be AT the waypoint to chart).
    """
    try:
        d = await call("POST", f"/my/ships/{ship}/chart")
    except SpaceTradersError as e:
        return f"Error: {e}"   # 'already charted' comes back here — someone beat you to it
    wp = d.get("waypoint") or {}
    traits = ", ".join(t.get("symbol", "?") for t in wp.get("traits", [])) or "no traits"
    return f"charted {wp.get('symbol', '?')} [{wp.get('type', '?')}] — {traits}"


@tool
async def st_scan_waypoints(ship: str) -> str:
    """Scan nearby waypoints with the ship's sensors (reactor cooldown applies) — a
    cheap way to sight traits without flying there. Use st_chart at a waypoint to make
    a discovery permanent for everyone.

    Args:
        ship: ship symbol.
    """
    try:
        d = await call("POST", f"/my/ships/{ship}/scan/waypoints")
    except SpaceTradersError as e:
        return f"Error: {e}"
    rows = [f"  {w.get('symbol', '?')} [{w.get('type', '?')}] — "
            + (", ".join(t.get("symbol", "?") for t in w.get("traits", [])) or "?")
            for w in d.get("waypoints", [])[:15]]
    cd = (d.get("cooldown") or {}).get("remainingSeconds", 0)
    return (f"scanned {len(d.get('waypoints', []))} waypoint(s) (cooldown {cd}s):\n"
            + "\n".join(rows)) if rows else f"scan returned nothing (cooldown {cd}s)"


@tool
async def st_scan_systems(ship: str) -> str:
    """Scan for nearby star systems (reactor cooldown applies) — the first step of an
    interstellar hop: find a neighbor, then st_jump (via a jump gate) or st_warp to it.

    Args:
        ship: ship symbol.
    """
    try:
        d = await call("POST", f"/my/ships/{ship}/scan/systems")
    except SpaceTradersError as e:
        return f"Error: {e}"
    rows = [f"  {s.get('symbol', '?')} [{s.get('type', '?')}] at ({s.get('x')},{s.get('y')}) "
            f"— distance {s.get('distance', '?')}" for s in d.get("systems", [])[:15]]
    cd = (d.get("cooldown") or {}).get("remainingSeconds", 0)
    return (f"scanned {len(d.get('systems', []))} system(s) (cooldown {cd}s):\n"
            + "\n".join(rows)) if rows else f"scan returned nothing (cooldown {cd}s)"


@tool
async def st_jump(ship: str, waypoint: str) -> str:
    """Jump instantaneously to a CONNECTED waypoint through a jump gate (the ship must
    be at a gate; check connections with st_waypoints trait=JUMP_GATE). Buys antimatter
    from the gate market and starts a reactor cooldown. Auto-orbits first.

    Args:
        ship: ship symbol.
        waypoint: the connected destination waypoint symbol.
    """
    try:
        await call("POST", f"/my/ships/{ship}/orbit")
        d = await call("POST", f"/my/ships/{ship}/jump", json={"waypointSymbol": waypoint})
    except SpaceTradersError as e:
        return f"Error: {e}"
    nav = d.get("nav") or {}
    cd = (d.get("cooldown") or {}).get("remainingSeconds", 0)
    cost = (d.get("transaction") or {}).get("totalPrice", 0)
    return (f"{ship} jumped to {nav.get('waypointSymbol', waypoint)} "
            f"(antimatter {cost:,} cr, cooldown {cd}s)")


@tool
async def st_warp(ship: str, waypoint: str) -> str:
    """Warp to a waypoint in ANOTHER system (needs a WARP_DRIVE module — most starter
    hulls don't have one; st_jump via a gate is the usual interstellar path). Burns fuel;
    auto-orbits first.

    Args:
        ship: ship symbol.
        waypoint: the destination waypoint symbol (in another system).
    """
    try:
        await call("POST", f"/my/ships/{ship}/orbit")
        d = await call("POST", f"/my/ships/{ship}/warp", json={"waypointSymbol": waypoint})
    except SpaceTradersError as e:
        return f"Error: {e}"   # 'no warp drive' lands here with the API's message
    nav = d.get("nav") or {}
    fuel = d.get("fuel") or {}
    arrive = ((nav.get("route") or {}).get("arrival") or "?")
    return (f"{ship} warping to {waypoint} — arrives {arrive}, "
            f"fuel {fuel.get('current', '?')}/{fuel.get('capacity', '?')}")


@tool
async def st_construction(waypoint: str) -> str:
    """Check a construction site (e.g. the system's jump gate — the community build
    goal): what materials it still needs and whether it's complete. Feed it with
    st_supply_construction; the missing goods are ordinary trade goods the engine
    already knows how to source.

    Args:
        waypoint: the construction-site waypoint symbol (type JUMP_GATE, usually).
    """
    system = _system_of(waypoint)
    try:
        d = await call("GET", f"/systems/{system}/waypoints/{waypoint}/construction")
    except SpaceTradersError as e:
        return f"Error: {e}"
    site = d if isinstance(d, dict) else {}
    if site.get("isComplete"):
        return f"{waypoint}: construction COMPLETE"
    from .exploration import construction_gaps
    gaps = construction_gaps(site)
    if not gaps:
        return f"{waypoint}: no construction site (or nothing missing)"
    rows = [f"  {g['good']}: {g['fulfilled']:,}/{g['required']:,} (missing {g['missing']:,})"
            for g in gaps]
    return f"{waypoint} construction needs:\n" + "\n".join(rows)


@tool
async def st_supply_construction(ship: str, waypoint: str, good: str, units: int) -> str:
    """Deliver cargo to a construction site (the ship must be docked there with the
    goods aboard). Contributing to the jump gate is a long-horizon, community objective —
    a natural top rung for the goal ladder.

    Args:
        ship: ship symbol (docked at the site, cargo aboard).
        waypoint: the construction-site waypoint.
        good: the trade good to deliver (see st_construction for what's missing).
        units: how many to deliver.
    """
    system = _system_of(waypoint)
    try:
        await call("POST", f"/my/ships/{ship}/dock")
        d = await call("POST", f"/systems/{system}/waypoints/{waypoint}/construction/supply",
                       json={"shipSymbol": ship, "tradeSymbol": good, "units": int(units)})
    except SpaceTradersError as e:
        return f"Error: {e}"
    # A manual delivery IS capital deployment — the same ground truth the engine's
    # gate rung stamps (fleet.job_gate_supply). st-idle-capital's run_prompt says
    # 'supply the gate'; without the stamp, doing exactly that left the watch
    # re-tripping with a false 'no construction delivery' detail. The materials also
    # never come back as credits, so the st-drawdown mark steps down by the delivery's
    # cost basis — units × the good's purchase price from the DURABLE 1-day window (the
    # drawdown verifier's window), MAX across the good's markets (a gate source gone >1h
    # stale still supplies the basis; price_map's 1h default would find nothing and
    # reconcile by 0 → the licensed spend false-trips). Unlike the engine rung — which owns
    # both the buy and the delivery and so splits the step (P−S at buy, S at delivery) — the
    # manual tool sees ONLY this delivery and cannot assume the buy was reconciled, so it
    # reconciles the FULL cost basis here: conservative on purpose (over-stepping a
    # separately-reconciled buy self-heals up via drawdown()'s next-poll ratchet, whereas
    # under-stepping would leave a licensed spend to false-trip). Best-effort: an unknown
    # good skips the step and the mark self-heals up from live treasury on the next poll.
    from . import watches as W
    W.stamp_deployment()
    from . import prices as P
    unit_price = max((int(g.get("purchasePrice") or 0)
                      for m in P.price_map(system, max_age=86_400.0)
                      for g in m.get("tradeGoods") or []
                      if g.get("symbol") == good.upper()), default=0)
    W.reconcile_deployment(int(units) * unit_price)
    from .exploration import construction_gaps
    gaps = construction_gaps(d.get("construction") or {})
    left = "; still missing " + ", ".join(f"{g['missing']:,}×{g['good']}" for g in gaps) if gaps \
        else "; site COMPLETE"
    return f"delivered {units:,}×{good} to {waypoint}{left}"


@tool
async def st_explore(system: str = "", probe: str = "") -> str:
    """Launch a background EXPLORATION CAMPAIGN: a detached explorer charts every
    uncharted waypoint in the system (nearest-first sweep) and reports back to the
    Activity thread when done — this turn doesn't wait. Prefer a probe the autopilot
    isn't using (the engine and the campaign share the API rate budget).

    Args:
        system: system to chart (default: the picked ship's current system).
        probe: ship to send (default: the first zero-cargo probe, else any ship).
    """
    try:
        ships = await call("GET", "/my/ships", params={"limit": 20})
    except SpaceTradersError as e:
        return f"Error: {e}"
    if not ships:
        return "No ships — register an agent first (st_register)."
    pick = next((s for s in ships if s["symbol"] == probe), None) if probe else None
    if probe and pick is None:
        return f"No ship named {probe} in the fleet."
    pick = pick or next((s for s in ships if (s.get("cargo") or {}).get("capacity", 0) == 0),
                        ships[0])
    sym = pick["symbol"]
    system = (system or pick["nav"]["systemSymbol"]).upper()
    wps: list = []
    try:
        page = 1
        while page <= 12:
            batch = await call("GET", f"/systems/{system}/waypoints",
                               params={"limit": 20, "page": page})
            if not batch:
                break
            wps.extend(batch)
            if len(batch) < 20:
                break
            page += 1
    except SpaceTradersError as e:
        return f"Error: {e}"
    from .exploration import sweep_order, uncharted
    targets = uncharted(wps)
    here = next((w for w in wps if w["symbol"] == pick["nav"].get("waypointSymbol")),
                {"x": 0, "y": 0})
    from .campaigns import launch
    res = await launch(system, sym, sweep_order(here, targets))
    return res["message"]


@tool
async def st_docs(query: str) -> str:
    """Look up the OFFICIAL SpaceTraders reference (the OpenAPI spec) for a topic — API
    endpoints, data schemas, and enums (flight modes, ship types, factions) with their
    descriptions. Ground gameplay decisions in the real rules instead of guessing — e.g.
    "flight mode" → CRUISE/DRIFT/BURN tradeoffs, "ship type" → the buyable ships, "contract"
    → contract structure. Reliable + structured; reach for web_search only for prose/meta.

    Args:
        query: a topic — e.g. "flight mode", "ship type", "fuel", "contract", "refuel".
    """
    spec = await _load_spec()
    if not spec:
        return "SpaceTraders reference unavailable (couldn't fetch the spec) — fall back to web_search."
    q = query.lower().strip()
    hits: list[str] = []
    for path, methods in (spec.get("paths") or {}).items():
        for verb, op in (methods or {}).items():
            if not isinstance(op, dict):
                continue
            if q in f"{path} {op.get('summary', '')} {op.get('description', '')}".lower():
                hits.append(f"  {verb.upper()} {path} — {op.get('summary', '') or '(endpoint)'}")
    for name, sc in ((spec.get("components") or {}).get("schemas") or {}).items():
        if not isinstance(sc, dict):
            continue
        desc, enum = sc.get("description") or "", sc.get("enum")
        qz = q.replace(" ", "")  # so "flight mode" matches the "ShipNavFlightMode" schema
        if q in name.lower() or qz in name.lower() or q in desc.lower() or (enum and q in str(enum).lower()):
            line = f"  [schema] {name}: {desc[:100]}".rstrip()
            hits.append(line + (f" — values: {enum}" if enum else ""))
    if not hits:
        return (f"No SpaceTraders reference matched '{query}'. Try: flight mode, ship type, "
                f"fuel, cargo, contract, market, navigate, refuel, faction, jump gate.")
    shown = hits[:12]
    more = f"\n(+{len(hits) - len(shown)} more — narrow the query)" if len(hits) > len(shown) else ""
    return f"SpaceTraders reference — '{query}' ({len(hits)} hit(s)):\n" + "\n".join(shown) + more


# Backstop cap on a single tool result. The agent loops many tool calls per turn and EVERY
# prior result rides along in the next call's context, so one fat payload (a giant waypoint
# dump, a huge market) compounds fast. ~12k chars ≈ 3k tokens is generous for any one result;
# the targeted tools (st_waypoints/st_docs) stay well under it, this just bounds the worst case.
_MAX_TOOL_CHARS = 12000


def _cap_output(out):
    if isinstance(out, str) and len(out) > _MAX_TOOL_CHARS:
        dropped = len(out) - _MAX_TOOL_CHARS
        return out[:_MAX_TOOL_CHARS] + f"\n… [truncated {dropped:,} chars — narrow the query/filter]"
    return out


def _harden(tools: list) -> list:
    """Belt-and-suspenders: a tool that raises crashes the agent's whole turn, so
    wrap every coroutine to turn ANY error into a readable 'Error: ...' string the
    model can recover from (create_agent doesn't expose handle_tool_errors), and cap a
    runaway-large result so one payload can't balloon the turn's context."""
    def _wrap(fn):
        async def _safe(**kwargs):
            try:
                return _cap_output(await fn(**kwargs))
            except SpaceTradersError as e:
                return f"Error: {e}"
            except BaseException as e:  # noqa: BLE001
                # NEVER swallow LangGraph control flow (interrupt/resume for HITL,
                # GraphBubbleUp) — re-raise so a tool can pause the turn for an
                # operator approval. Only game/runtime errors become strings.
                if type(e).__module__.split(".")[0] == "langgraph":
                    raise
                if not isinstance(e, Exception):
                    raise
                return f"Error: unexpected {type(e).__name__}: {e}"
        return _safe
    for t in tools:
        if getattr(t, "coroutine", None) is not None:
            t.coroutine = _wrap(t.coroutine)
    return tools


def get_spacetraders_tools() -> list:
    return _harden([
        st_register, st_recover_token, st_agent, st_fleet, st_autopilot_status,
        st_autopilot_start, st_autopilot_stop, st_knobs, st_tune,
        st_strategy, st_assign, st_report, st_ship,
        st_orbit, st_dock, st_navigate, st_travel, st_plan_route, st_refuel,
        st_transfer, st_shipyard, st_buy_ship,
        st_waypoints, st_market, st_find_market, st_trade_routes,
        st_survey, st_extract, st_siphon, st_jettison, st_purchase, st_sell,
        st_contracts, st_accept_contract, st_negotiate_contract,
        st_deliver, st_fulfill_contract,
        st_chart, st_scan_waypoints, st_scan_systems, st_jump, st_warp,
        st_construction, st_supply_construction, st_explore,
        st_docs,
    ])
