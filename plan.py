"""Persistent fleet plan — the engine's memory ACROSS windows.

The stateless engine re-derived every ship's job from scratch each window, so probes
abandoned route hubs and haulers hopped routes — positions never stuck, so a route
never compounded (the "position sabotage" the hourly strategist fought and lost: each
window erased its fixes). This holds a PERSISTENT assignment reconciled INCREMENTALLY:

  * a hauler KEEPS its route until it's been unprofitable for ``route_strikes`` windows
    (hysteresis — one stale scan won't thrash it off a good route);
  * probes are STATIONED at the active route's two endpoints so both ends stay
    live-priced (the fix for the blind/stale-sink problem), surplus probes explore;
  * miners / siphoners keep their capability role (targets are picked by the engine);
  * the contract LEAD is demoted to trade after repeated contract strikeouts (with a
    cooldown before re-pinning), so a dead contract slot can't idle the best hauler.

The reconcile core is PURE (no I/O, no relative imports) so it unit-tests host-free
exactly like ``roles`` / ``analysis``. Persistence is a thin JSON file next to the
scoped knobs (same home as ``spacetraders_knobs.json``). This IS the engine's dispatch
model — every window reconciles + dispatches through it (it replaced the old stateless
re-plan-every-window path).
"""

from __future__ import annotations

import json
import logging
import os
from pathlib import Path

_log = logging.getLogger("spacetraders.plan")


def _route_key(r: dict | None):
    """Identity of a route — the good + both legs. None for a missing route."""
    if not r:
        return None
    return (r.get("good"), r.get("buy_at"), r.get("sell_at"))


def _bump(prev_ships: dict, sym: str, role: str) -> int:
    """Windows the ship has held this role: prior+1 if unchanged, else reset to 0."""
    pa = prev_ships.get(sym) or {}
    return (pa.get("since", 0) + 1) if pa.get("role") == role else 0


def reconcile(prev: dict | None, partition: dict, ranked: list, *, route_strikes: int = 2,
              contract_strikeouts: int = 2, contract_cooldown: int = 4,
              route_rotate_cycles: int = 4) -> dict:
    """Produce the next fleet plan from the previous one, the capability ``partition``
    (``roles.assign_roles`` output: probes / miners / siphoners / traders), and the freshly
    ``ranked`` routes — changing only what must change:

      * traders[0] → the contract lead (no fixed route) — but not unconditionally: a window
        the engine reported as STRUCK OUT (``contract_struck`` on ``prev``, stamped via
        ``note_contract_struck`` — unworkable exit, nothing fulfilled) bumps the lead's
        ``contract_strikes``; at ``contract_strikeouts`` the lead is DEMOTED to a plain trade
        route — one no other hauler is carrying in, so the demotion can't bounce a hauler
        off its route — for ``contract_cooldown`` windows, then re-pinned to contract with a clean
        slate. Only an EXPLICIT non-struck report clears the count; an ABSENT flag (the
        window errored/was killed before the engine's report seam ran) holds it unchanged.
        The flag is consumed here (never carried into the returned plan), so one
        struck window counts exactly once. This is the fix for the pinned-idle lead: an
        unworkable contract slot used to idle the fleet's best hauler EVERY window;
      * each other trader KEEPS its prior route while that route is still in ``ranked``;
        if the route drops out, it's HELD for up to ``route_strikes`` windows (strike count)
        before being reassigned to the best unused fresh route — so a transient stale scan
        doesn't bounce a hauler off a good route (the anti-churn hysteresis);
      * PROACTIVE ROTATION (v2.7): ``route_cycles`` counts the CONSECUTIVE still-profitable
        windows a hauler has held one route; at ``route_rotate_cycles`` the plan prefers
        swapping it onto the best unused fresh route — repeated deliveries walk a sink up
        the supply tiers, so rotating BEFORE the margin collapses beats waiting for the
        strike hysteresis to react after it has. The no-steal rules stay intact (never a
        route another trader holds or carries in), and with no alternative the hauler
        KEEPS its route — rotation must never idle a profitable ship. The vacated lane
        RESTS for the rest of the window (no later trader may pick it up until the next
        reconcile) — handing it straight to the next at-threshold hauler would make
        rotation a reshuffle, not a breather. 0 disables;
      * probes STATION at the active route's buy/sell waypoints (the most-assigned route, else
        the top ranked), surplus probes scout;
      * miners / siphoners hold their capability role.

    Ships absent from ``partition`` are dropped (sold / gone). Pure — returns a dict
    ``{"ships": {sym: assignment}, "active": route|None}``; no I/O.
    """
    prev_ships = (prev or {}).get("ships", {}) if isinstance(prev, dict) else {}
    # Tri-state, NOT bool: True/False is the engine's explicit report (the seam always
    # stamps one when the window reaches it); None means NO report was written — the
    # window errored or was killed before ``report_contract_window`` ran. Absent must
    # stay distinguishable from an explicit False: an errored window fulfilled nothing,
    # so folding it into "success" would clear strikes on every API hiccup.
    _flag = prev.get("contract_struck") if isinstance(prev, dict) else None
    struck = None if _flag is None else bool(_flag)
    ranked = ranked or []
    by_key = {_route_key(r): r for r in ranked}
    new: dict[str, dict] = {}
    used: set = set()                       # routes already handed out this window (diversify)

    traders = partition.get("traders", []) or []
    # Routes CURRENT traders carried in from the previous window: a trader picking a FRESH
    # route (the else branch below) must not grab one a later-processed trader is about to
    # KEEP — the lead is processed first, so a just-demoted lead would otherwise steal the
    # best route out from under its holder and bounce that hauler elsewhere (exactly the
    # position churn this module exists to prevent).
    inbound = {k for k in (_route_key((prev_ships.get(t.get("symbol")) or {}).get("route"))
                           for t in traders) if k is not None}
    for i, s in enumerate(traders):
        sym = s.get("symbol")
        pa = prev_ships.get(sym) or {}
        lead_extra: dict = {}
        if i == 0:
            # The lead works contracts — unless it keeps striking out. contract_strikes
            # counts consecutive struck-out contract windows (the engine's report, consumed
            # above); contract_cooldown counts remaining demoted-to-trade windows. Mirrors
            # the strikes/since hysteresis the trade routes already use.
            cstrikes = pa.get("contract_strikes", 0)
            cooldown = pa.get("contract_cooldown", 0)
            if cooldown > 0:
                cooldown -= 1               # serving the demotion — trade one more window
                if cooldown == 0:
                    cstrikes = 0            # cooldown served → clean slate, re-pin contract
            else:
                if pa.get("role") == "contract":
                    if struck is True:
                        cstrikes += 1
                    elif struck is False:
                        # A successful (or merely slow) contract window clears the count —
                        # only the engine's EXPLICIT non-struck report does. An absent flag
                        # (errored/killed window — the seam never ran) HOLDS the count:
                        # such a window fulfilled nothing, and clearing on it would let
                        # intermittent API errors postpone demotion indefinitely — the
                        # pinned-idle lead this demotion exists to break.
                        cstrikes = 0
                if cstrikes >= contract_strikeouts:
                    cooldown = contract_cooldown   # demote — first window of the cooldown
            if cooldown == 0:
                new[sym] = {"role": "contract", "route": None, "station": None,
                            "strikes": 0, "since": _bump(prev_ships, sym, "contract"),
                            "contract_strikes": cstrikes, "contract_cooldown": 0}
                inbound.discard(_route_key(pa.get("route")))   # a re-pinned lead frees its route
                continue
            lead_extra = {"contract_strikes": cstrikes, "contract_cooldown": cooldown}
            # demoted: fall through — the lead takes a trade route like any other hauler
        pr = pa.get("route")
        pk = _route_key(pr)
        if pr and pk in by_key and pk not in used:
            # still fresh + profitable → normally keep it. route_cycles counts these
            # consecutive profitable holds; at the rotation threshold PREFER the best
            # unused fresh route (same no-steal rules as a fresh pick) so the sink gets
            # a breather BEFORE saturation kills the margin. No alternative → keep.
            cycles = pa.get("route_cycles", 0) + 1
            alt = None
            if route_rotate_cycles and cycles >= route_rotate_cycles:
                alt = next((r for r in ranked
                            if _route_key(r) not in used and _route_key(r) not in inbound
                            and _route_key(r) != pk), None)
            if alt is not None:
                used.add(_route_key(alt))
                # pk stays in ``inbound`` ON PURPOSE: the lane was vacated BECAUSE it's
                # saturating, so no later trader may re-occupy it this same window (both
                # the alt scan above and the fresh-pick branch below filter on inbound).
                # Discarding it here handed the just-vacated lane straight to the next
                # at-threshold hauler — fresh picks assigned together advance route_cycles
                # in lockstep, so at every threshold window rotation degenerated into a
                # fleet-wide reshuffle with zero rest for the saturated sink (the exact
                # position churn this module exists to prevent). Next reconcile nobody
                # carries it in, so it re-enters the pool after exactly one breather
                # window — and the staggered pickup desyncs the counters as a bonus.
                new[sym] = {"role": "trade", "route": alt, "station": None, "strikes": 0,
                            "since": _bump(prev_ships, sym, "trade"), "route_cycles": 0}
            else:
                used.add(pk)
                new[sym] = {"role": "trade", "route": by_key[pk], "station": None,
                            "strikes": 0, "since": _bump(prev_ships, sym, "trade"),
                            "route_cycles": cycles}
        elif pr and pk not in used and pa.get("strikes", 0) + 1 < route_strikes:
            # dropped out of the fresh ranking, but under the strike limit → HOLD one more
            # window (don't thrash off a route on a single stale/saturated scan). Not a
            # profitable hold, so the rotation counter restarts.
            used.add(pk)
            new[sym] = {"role": "trade", "route": pr, "station": None,
                        "strikes": pa.get("strikes", 0) + 1,
                        "since": _bump(prev_ships, sym, "trade"), "route_cycles": 0}
        else:
            # no usable prior route → take the best fresh route neither handed out this
            # window (used) nor inbound with another trader (may be None → idle)
            route = next((r for r in ranked
                          if _route_key(r) not in used and _route_key(r) not in inbound), None)
            if route:
                used.add(_route_key(route))
            new[sym] = {"role": "trade", "route": route, "station": None,
                        "strikes": 0, "since": 0, "route_cycles": 0}
        if lead_extra:                      # a demoted lead carries its strikeout state
            new[sym].update(lead_extra)

    # Active route = the one the most haulers are on (else the top ranked) — its endpoints
    # are what the probes hold live.
    counts: dict = {}
    routes_by_key: dict = {}
    for a in new.values():
        if a.get("route"):
            k = _route_key(a["route"])
            counts[k] = counts.get(k, 0) + 1
            routes_by_key[k] = a["route"]
    active = None
    if counts:
        # Count ties break by route RANK, not dict insertion order — the (demoted) lead
        # is inserted first, so insertion order would flip the probes onto its worse
        # cooldown route for the whole cooldown. Off-ranking routes sort last.
        rank_of = {_route_key(r): i for i, r in enumerate(ranked)}
        best = min(counts, key=lambda k: (-counts[k], rank_of.get(k, len(ranked))))
        active = routes_by_key[best]
    elif ranked:
        active = ranked[0]

    station_wps = [active["buy_at"], active["sell_at"]] if active else []
    for i, s in enumerate(partition.get("probes", []) or []):
        sym = s.get("symbol")
        if i < len(station_wps):
            new[sym] = {"role": "station", "route": None, "station": station_wps[i],
                        "strikes": 0, "since": _bump(prev_ships, sym, "station")}
        else:
            new[sym] = {"role": "scout", "route": None, "station": None,
                        "strikes": 0, "since": _bump(prev_ships, sym, "scout")}

    for s in partition.get("miners", []) or []:
        sym = s.get("symbol")
        new[sym] = {"role": "mine", "route": None, "station": None,
                    "strikes": 0, "since": _bump(prev_ships, sym, "mine")}
    for s in partition.get("siphoners", []) or []:
        sym = s.get("symbol")
        new[sym] = {"role": "siphon", "route": None, "station": None,
                    "strikes": 0, "since": _bump(prev_ships, sym, "siphon")}

    return {"ships": new, "active": active}


def unclaimed_rank(ships: dict, ranked: list) -> int:
    """The first index into ``ranked`` whose route no assignment in ``ships`` holds — where
    the contract lead's in-window trade FALLBACK slots in without piling onto another
    hauler's route. Counting routed ships is NOT equivalent: the keep/hold hysteresis means
    an assignment's route can sit anywhere in (or outside) the fresh ranking, so the count
    can name a rank a hauler already occupies. Pure — the engine passes the same ``ranked``
    it just reconciled with."""
    held = {_route_key(a.get("route")) for a in (ships or {}).values() if a.get("route")}
    return next((i for i, r in enumerate(ranked or []) if _route_key(r) not in held),
                len(held))


# ── persistence (thin; never breaks the engine) ─────────────────────────────────────────────
def _state_path() -> Path:
    try:
        from graph.config_io import SECRETS_YAML_PATH   # the scoped, per-agent config dir
        return Path(SECRETS_YAML_PATH).parent / "spacetraders_plan.json"
    except Exception:  # noqa: BLE001 — outside the host (tests / fresh_start)
        base = os.environ.get("PROTOAGENT_CONFIG_DIR") or str(Path.home() / ".protoagent")
        return Path(base) / "spacetraders_plan.json"


def load() -> dict:
    try:
        p = _state_path()
        return json.loads(p.read_text()) if p.exists() else {}
    except Exception as e:  # noqa: BLE001
        _log.debug("plan load failed: %s", e)
        return {}


def save(pl: dict) -> None:
    try:
        p = _state_path()
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps(pl))
    except Exception as e:  # noqa: BLE001
        _log.debug("plan save failed: %s", e)


def note_contract_struck(pl: dict | None, struck: bool) -> dict:
    """Pure core of the strikeout seam: return ``pl`` with the contract window's outcome
    stamped on it (``contract_struck``) — the flag the NEXT reconcile consumes to bump or
    clear the lead's strikeout count. Copy-on-write so a caller's dict isn't mutated."""
    out = dict(pl or {})
    out["contract_struck"] = bool(struck)
    return out


def report_contract_window(struck: bool) -> None:
    """The engine's seam: persist the just-finished contract window's outcome into the plan
    state the next reconcile loads. Thin — load → stamp (pure) → save."""
    save(note_contract_struck(load(), struck))


def clear() -> None:
    """Forget the plan — called on a universe reset (4113): the plan references per-reset
    waypoints + ship ids that no longer exist after a wipe, so it must NOT carry across
    (the learned-route memory in routes.py survives; the plan does not)."""
    try:
        p = _state_path()
        if p.exists():
            p.unlink()
    except Exception as e:  # noqa: BLE001
        _log.debug("plan clear failed: %s", e)
