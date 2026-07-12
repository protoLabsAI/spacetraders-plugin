"""spacetraders plugin — protoTrader-in-space.

Wires the agent to the live SpaceTraders v2 API (https://spacetraders.io): a
persistent, shared galactic economy of ships, markets, and contracts. Contributes
the fleet/market/mining/contract **tools** so the agent can actually play —
register, scan, navigate, mine, sell, work contracts. Needs a SpaceTraders token
(``SPACETRADERS_TOKEN`` env or ``config/spacetraders.token``); the tools return a
clear hint until one is present. Built on the plugin reach (ADR 0018) — no core
edit. Disable: ``plugins: { disabled: [spacetraders] }``.
"""

from __future__ import annotations

import logging

log = logging.getLogger("protoagent.plugins.spacetraders")


def register(registry) -> None:
    from . import events
    from .client import set_config_token
    from .subagents import space_subagents
    from .tools import get_spacetraders_tools

    # Bind the bus handle FIRST — the engine emits through events.py long after
    # register() returns (ADR 0039); re-binding on hot-reload is idempotent.
    events.bind(registry)

    # Seed the token(s) the user set in the console (System → Settings →
    # SpaceTraders), so the tools authenticate without a hand-edited file.
    cfg = getattr(registry, "config", {}) or {}
    set_config_token(
        cfg.get("token"), cfg.get("account_token"),
        call_sign=cfg.get("call_sign"), faction=cfg.get("faction"),
    )

    registry.register_tools(get_spacetraders_tools())
    log.info("[spacetraders] registered galactic fleet/market/contract tools")

    # Goal verifier (ADR 0028, PR1) — ground-truth "reach N credits" against LIVE
    # game state, in-process, no host shell (replaces the check_credits.py shell-out).
    # Use: /goal {"condition": "...", "verifier":
    #   {"type": "plugin", "check": "spacetraders:credits", "args": {"min": 1000000}}}
    if hasattr(registry, "register_goal_verifier"):
        async def _verify_credits(spec, ctx):
            from graph.goals.types import VerifyResult

            from .client import call
            try:
                have = (await call("GET", "/my/agent")).get("credits", 0)
            except Exception as e:  # noqa: BLE001
                return VerifyResult(False, f"could not read credits: {e}", "")
            want = int((spec.get("args") or {}).get("min", 0))
            return VerifyResult(have >= want, f"credits {have:,} / {want:,}", str(have))

        registry.register_goal_verifier("spacetraders:credits", _verify_credits)
        log.info("[spacetraders] registered goal verifier spacetraders:credits")

        async def _verify_fleet_size(spec, ctx):
            # A SECOND objective alongside credits — because a pure 'reach N credits' goal
            # punishes buying ships (spending dips credits), so the agent under-invests in
            # its own fleet. A standalone fleet-size monitor goal makes growth explicit.
            from graph.goals.types import VerifyResult

            from .client import call
            try:
                ships = await call("GET", "/my/ships", params={"limit": 20})
                have = len(ships)
            except Exception as e:  # noqa: BLE001
                return VerifyResult(False, f"could not read fleet: {e}", "")
            want = int((spec.get("args") or {}).get("min", 0))
            return VerifyResult(have >= want, f"fleet {have} / {want} ships", str(have))

        registry.register_goal_verifier("spacetraders:fleet_size", _verify_fleet_size)
        log.info("[spacetraders] registered goal verifier spacetraders:fleet_size")

        async def _verify_cargo_capacity(spec, ctx):
            # HAULING POWER, not ship count. A 'reach N ships' goal gets gamed by buying
            # cheap zero-hold probes (5 scouts = "6 ships" but no cargo to carry). Summing
            # cargo capacity rewards the ship that actually grows income: another hauler.
            from graph.goals.types import VerifyResult

            from .client import call
            try:
                ships = await call("GET", "/my/ships", params={"limit": 20})
                have = sum((s.get("cargo") or {}).get("capacity", 0) for s in ships)
            except Exception as e:  # noqa: BLE001
                return VerifyResult(False, f"could not read fleet: {e}", "")
            want = int((spec.get("args") or {}).get("min", 0))
            return VerifyResult(have >= want, f"cargo capacity {have} / {want} units", str(have))

        registry.register_goal_verifier("spacetraders:cargo_capacity", _verify_cargo_capacity)
        log.info("[spacetraders] registered goal verifier spacetraders:cargo_capacity")

        # ── the v1.8 tripwire/ladder verifiers (docs/sdk-round2.md) ──────────────
        # Thin async wrappers over the PURE predicates in watches.py (host-free
        # tested there) — the wrapper owns only the API call + VerifyResult shape.
        # Dual-use by design: a WATCH polls them as a tripwire; a GOAL grounds a
        # ladder rung on the same check.

        async def _verify_net_worth(spec, ctx):
            # Credits + conservative fleet book value. A pure-credits goal punishes
            # buying ships; net worth rewards the hauler that grows income. Evidence
            # is BUCKETED (~2k) so the st-flatline watch's stall detector reads
            # sub-noise drift as "unchanged" (ADR 0067 stall semantics).
            from graph.goals.types import VerifyResult

            from . import watches
            from .client import call
            try:
                agent = await call("GET", "/my/agent")
                ships = await call("GET", "/my/ships", params={"limit": 20})
            except Exception as e:  # noqa: BLE001
                return VerifyResult(False, f"could not read agent/fleet: {e}", "")
            worth = watches.net_worth(agent.get("credits", 0), ships)
            want = int((spec.get("args") or {}).get("min", 0))
            import time as _t

            from . import fleet
            running = bool(fleet.ops_status().get("running"))
            return VerifyResult(worth >= want, f"net worth {worth:,} / {want:,}"
                                + ("" if running else " (engine stopped)"),
                                watches.flatline_evidence(worth, running, _t.time()))

        registry.register_goal_verifier("spacetraders:net_worth", _verify_net_worth)

        async def _verify_drawdown(spec, ctx):
            # Met = the LIQUID TREASURY (credits + cargo at its depth-bounded realizable
            # sell value, hulls EXCLUDED) crashed below frac × the persisted high-water
            # mark (the June incident's shape: 172k peak → 36k band). Cargo is valued so a
            # deployed trade fleet's credits↔cargo working-capital cycle is treasury-
            # neutral — raw credits false-fired at 23k vs a 604k mark while ~250k of the
            # fleet's capital sat in in-flight cargo (sell legs pending). Hulls are
            # excluded (no SpaceTraders resale ⇒ ~0 recoverable, and a big constant hull
            # mass would desensitize the ratio and mask a real crash). The mark ratchets
            # up inside the verifier — ground truth owns its own history until protoAgent
            # #1632 gives metrics a real home.
            from graph.goals.types import VerifyResult

            from . import prices, watches
            from .client import call
            try:
                credits = (await call("GET", "/my/agent")).get("credits", 0)
                # PAGE THE WHOLE FLEET — a limit-20 GET truncates ships 21..N, and for a
                # LOSS alarm that undercount is UNSAFE (asymmetric from net_worth, where a
                # short read only makes a growth goal harder): a deployed fleet's working
                # capital lives in IN-FLIGHT CARGO, and the fleet that grows past 20 ships
                # is exactly the one whose dropped cargo would bias the treasury down and
                # FALSE-TRIP. The API caps a page at 20; walk pages until a short/empty one.
                ships: list = []
                for page in range(1, 26):          # 25×20 = 500 ships, far past any fleet
                    batch = await call("GET", "/my/ships", params={"limit": 20, "page": page})
                    if not batch:
                        break
                    ships.extend(batch)
                    if len(batch) < 20:
                        break
            except Exception as e:  # noqa: BLE001
                return VerifyResult(False, f"could not read agent/fleet: {e}", "")
            # Cargo values off the system price map (host-free sqlite read, no API call),
            # valued PER SHIP AGAINST ITS OWN SYSTEM — a multi-system fleet's cargo must
            # not be priced against ship[0]'s map (→ 0 for anything elsewhere, a second
            # undercount vector). Each good's pooled position is LIQUIDATED into the observed
            # market depth (watches.fresh_depth → cargo_value): best buyers first up to their
            # tradeVolume, the remainder at the cheapest observed price. The book PREFERS a
            # FRESH observation over a stale one:
            #   * the DURABLE window (1 day, matching prices.prune's horizon) keeps
            #     recently-traded cargo valued through a multi-hour ENGINE OUTAGE — the
            #     exact incident: capital parked in in-flight cargo while the sell legs
            #     can't run. At the trade finder's 1h cutoff a down engine records no fresh
            #     prices, so every good ages out mid-outage → cargo → 0 → the treasury
            #     collapses to raw credits and re-fires the very false positive this metric
            #     exists to kill.
            #   * the FRESH window (1h) supersedes a good's stale buyers where present, so a
            #     re-observed market COLLAPSE (the fleet's own oversupply, or another agent
            #     dumping a shared-universe market) drives the valuation instead of a >1h-old
            #     high at a different waypoint — the false negative a loss alarm must never
            #     have. Both are host-free sqlite reads (no new API on the hot path).
            # Depth (not full-position-at-best-price) is what keeps a crashed PRIMARY market
            # from hiding behind a THIN waypoint that still posts high: the hoard overflows
            # the thin volume and the remainder drags to the crashed price. RESIDUAL (honest):
            # a good held across a crash NEVER re-observed inside the 1-day window still books
            # at its stale high — no data exists to see the crash with. This is NOT
            # st-engine-stopped's case while the engine is RUNNING (that watch only fires when
            # the engine is STOPPED); it is a real, bounded blind spot that self-heals the
            # moment any ship re-visits the market or the stale row ages out of the 24h window.
            # A first reading (empty map / fresh agent) just sets the mark, never trips.
            by_system: dict = {}
            for s in ships:
                sysid = (s.get("nav") or {}).get("systemSymbol")
                by_system.setdefault(sysid, []).append(s)
            cargo = 0
            for sysid, sys_ships in by_system.items():
                if not sysid:
                    continue          # can't price a ship with no system → cargo 0 (safe drop)
                depth = watches.fresh_depth(
                    prices.price_map(sysid, max_age=3_600.0),
                    prices.price_map(sysid, max_age=86_400.0))
                cargo += watches.cargo_value(sys_ships, depth)
            worth = int(credits) + cargo
            frac = float((spec.get("args") or {}).get("frac", 0.5))
            st = watches.load_state()
            tripped, hw = watches.drawdown(worth, st.get("high_water"), frac)
            if hw != st.get("high_water"):
                st["high_water"] = hw
                watches.save_state(st)
            return VerifyResult(
                tripped,
                f"treasury {worth:,} (credits {credits:,} + cargo {cargo:,}) "
                f"vs high-water {hw:,} (frac {frac})", str(worth))

        registry.register_goal_verifier("spacetraders:drawdown", _verify_drawdown)

        async def _verify_reset_detected(spec, ctx):
            # Met = the universe epoch CHANGED since the stored baseline. First
            # sighting only sets the baseline. On a trip the state resets to the new
            # epoch immediately (drops the high-water mark with it) so the watch
            # doesn't re-trip every poll of the same wipe.
            from graph.goals.types import VerifyResult

            from . import watches
            from .client import call
            try:
                server = await call("GET", "/")
            except Exception as e:  # noqa: BLE001
                return VerifyResult(False, f"could not read server status: {e}", "")
            st = watches.load_state()
            changed, epoch = watches.reset_changed(server, st.get("reset_date"))
            if epoch and (changed or "reset_date" not in st):
                # Record the new epoch, then drop the EPOCH-SCOPED keys via clear_epoch_state
                # — which preserves cross-epoch keys like autopilot_wanted (the v2.9 resume
                # intent). The old `save_state({"reset_date": epoch})` REPLACED the whole dict
                # and silently wiped that intent at every wipe (found live 2026-07-05: the
                # engine survived the reset but a restart afterward would no longer resume).
                st["reset_date"] = epoch
                watches.save_state(st)
                watches.clear_epoch_state()
            return VerifyResult(changed, f"epoch {epoch or '?'} (known: {st.get('reset_date') or 'none'})",
                                epoch)

        registry.register_goal_verifier("spacetraders:reset_detected", _verify_reset_detected)

        async def _verify_contract_deadline(spec, ctx):
            # Met = an accepted, unfulfilled contract is inside its deadline margin
            # (and still salvageable — already-past deadlines don't wake anyone).
            from datetime import UTC, datetime

            from graph.goals.types import VerifyResult

            from . import watches
            from .client import call
            try:
                cons = await call("GET", "/my/contracts", params={"limit": 20})
            except Exception as e:  # noqa: BLE001
                return VerifyResult(False, f"could not read contracts: {e}", "")
            hours = float((spec.get("args") or {}).get("hours", 6.0))
            close, detail = watches.deadline_close(cons, datetime.now(UTC).isoformat(), hours)
            return VerifyResult(close, detail, detail)

        registry.register_goal_verifier("spacetraders:contract_deadline", _verify_contract_deadline)

        async def _verify_opportunity(spec, ctx):
            # Met = the FRESH price map shows a route with an outsized margin%. Reads
            # the same rank_routes the engine dispatches on — the tripwire and the
            # dispatcher can't disagree about what a route is.
            from graph.goals.types import VerifyResult

            from . import analysis, prices, watches
            from .client import call
            try:
                ships = await call("GET", "/my/ships", params={"limit": 1})
            except Exception as e:  # noqa: BLE001
                return VerifyResult(False, f"could not read fleet: {e}", "")
            if not ships:
                return VerifyResult(False, "no ships — no system to scan", "")
            system = ships[0]["nav"]["systemSymbol"]
            routes = analysis.rank_routes(prices.price_map(system))
            want = float((spec.get("args") or {}).get("min_margin_pct", 15.0))
            # 'Fresh' = not already worked by the plan, and not the route the last trip
            # already asked the agent to judge — the naive best-margin check re-tripped
            # every window on the fleet's own routes (an identical eval turn per window).
            from . import plan as _plan
            pst = _plan.load()
            assigned = {_plan._route_key(a.get("route")) for a in (pst.get("ships") or {}).values()
                        if a.get("route")}
            assigned.add(_plan._route_key(pst.get("active")))
            wst = watches.load_state()
            met, detail, evidence, trip = watches.fresh_opportunity(
                routes, assigned, wst.get("opportunity_last_trip"), want)
            if met and trip:
                wst["opportunity_last_trip"] = trip
                watches.save_state(wst)
            return VerifyResult(met, detail, evidence)

        registry.register_goal_verifier("spacetraders:opportunity", _verify_opportunity)

        async def _verify_charted_count(spec, ctx):
            # Met = we CHARTED at least args.min waypoints in the fleet's home system
            # (chart.submittedBy == our call sign — contributions, not visits). The
            # exploration goal-ladder rung; a reputation rung is impossible today
            # (the v2 API exposes no /my/factions reputation surface).
            from graph.goals.types import VerifyResult

            from .client import call
            from .exploration import charted_by
            try:
                agent = await call("GET", "/my/agent")
                ships = await call("GET", "/my/ships", params={"limit": 1})
            except Exception as e:  # noqa: BLE001
                return VerifyResult(False, f"could not read agent/fleet: {e}", "")
            if not ships:
                return VerifyResult(False, "no ships — no system to count charts in", "")
            system = ships[0]["nav"]["systemSymbol"]
            wps, page = [], 1
            try:
                while page <= 12:   # cap ~240 waypoints (st_waypoints' idiom) — a bigger
                    # system would undercount, which for a >=min goal only DELAYS
                    # achievement (never falsely meets); no real system is near the cap
                    batch = await call("GET", f"/systems/{system}/waypoints",
                                       params={"limit": 20, "page": page})
                    if not batch:
                        break
                    wps.extend(batch)
                    if len(batch) < 20:
                        break
                    page += 1
            except Exception as e:  # noqa: BLE001
                return VerifyResult(False, f"could not read waypoints: {e}", "")
            have = charted_by(wps, agent.get("symbol", ""))
            want = int((spec.get("args") or {}).get("min", 0))
            return VerifyResult(have >= want, f"charted {have} / {want} in {system}", str(have))

        registry.register_goal_verifier("spacetraders:charted_count", _verify_charted_count)

        async def _verify_api_errors(spec, ctx):
            # Met = ONE (endpoint, status) pair crossed the floor inside the window.
            # No API call here — the ground truth is the client's own in-process error
            # tally (client.record_api_error, every non-429 error response), because
            # the failure class this catches never surfaces server-side: a malformed
            # request that fails politely forever (157×422 on ?traits=FUEL_STATION).
            from graph.goals.types import VerifyResult

            from . import client, watches
            args = spec.get("args") or {}
            window_s = float(args.get("window_s", 1800.0))
            met, detail = watches.api_errors_met(
                client.api_error_stats(window_s), int(args.get("min_count", 10)),
                client.api_error_samples(window_s))   # detail carries the last concrete request
            return VerifyResult(met, detail, detail)

        registry.register_goal_verifier("spacetraders:api_errors", _verify_api_errors)

        async def _verify_engine_stopped(spec, ctx):
            # Met = the engine sat STOPPED past the grace period while a token is
            # configured (the hour of 375k idle credits st-flatline can't see — its
            # stall detector only runs while the engine produces windows). The stop
            # clock starts at the first stopped SIGHTING and persists in the watch
            # state file — the drawdown idiom: ground truth owns its own history.
            import time

            from graph.goals.types import VerifyResult

            from . import fleet, watches
            from .client import load_token
            running = bool(fleet.ops_status().get("running"))
            has_token = load_token() is not None
            min_s = float((spec.get("args") or {}).get("min_stopped_s", 1800.0))
            st = watches.load_state()
            now = time.time()
            met, since = watches.engine_stopped_too_long(
                running, has_token, st.get("engine_stopped_since"), now, min_s)
            if since != st.get("engine_stopped_since"):
                if since is None:
                    st.pop("engine_stopped_since", None)
                else:
                    st["engine_stopped_since"] = since
                watches.save_state(st)
            if running:
                detail = "engine running"
            elif not has_token:
                detail = "no token configured — stopped is the expected state"
            else:
                detail = (f"engine stopped for {(now - (since or now)) / 60:.0f} min "
                          f"(grace {min_s / 60:.0f} min)")
            return VerifyResult(met, detail, detail)

        registry.register_goal_verifier("spacetraders:engine_stopped", _verify_engine_stopped)

        async def _verify_idle_capital(spec, ctx):
            # Met = credits sat ABOVE the idle floor for the whole lookback with NO
            # capital deployment (ship bought / gate supplied — the engine stamps
            # ``last_deployment`` on both). The over-floor clock persists in the watch
            # state file (the engine_stopped_since idiom); the floor reads the
            # idle_capital_floor knob live so st_tune steers the tripwire too. This is
            # the 2.4M incident's watch: max_ships reached AND the reinvest ladder
            # wedged, so capital silently stopped moving — nothing tripped.
            import time

            from graph.goals.types import VerifyResult

            from . import watches
            from .client import call
            try:
                credits = (await call("GET", "/my/agent")).get("credits", 0)
            except Exception as e:  # noqa: BLE001
                return VerifyResult(False, f"could not read credits: {e}", "")
            from .knobs import KNOBS
            args = spec.get("args") or {}
            floor = int(args.get("floor") or KNOBS.get("idle_capital_floor"))
            # Banking exception: while the home gate is under construction the engine
            # is DELIBERATELY saving toward gate_buffer — the gate rung spends the
            # surplus the moment it clears — so the effective floor rises to
            # gate_buffer (watches.idle_floor) and normal banking never wakes the
            # agent. Checked lazily (only once credits clear the base floor: two cheap
            # GETs per poll at most) and failing OPEN to the base floor: if the gate
            # can't be read, the watch stays willing to trip — silence is the failure
            # mode this tripwire exists to kill.
            banking = False
            if credits > floor:
                try:
                    from . import fleet
                    ships = await call("GET", "/my/ships", params={"limit": 1})
                    system = ships[0]["nav"]["systemSymbol"] if ships else None
                    # (gate_wp, live) — the stale-sighting fallback is fine HERE too:
                    # banking toward a gate the last confirmed read saw building is
                    # still deliberate saving, and a finished gate clears the memory.
                    gate_wp, _ = (await fleet._gate_under_construction(system)
                                  if system else (None, False))
                    if gate_wp:
                        floor = watches.idle_floor(floor, True, KNOBS.get("gate_buffer") or 0)
                        banking = credits <= floor
                except Exception:  # noqa: BLE001 — unknown gate ⇒ base floor (fail toward waking)
                    pass
            lookback = float(args.get("lookback_s", 5400.0))
            st = watches.load_state()
            now = time.time()
            met, since = watches.idle_capital(
                credits, int(floor), st.get("capital_over_floor_since"),
                st.get("last_deployment"), now, lookback)
            if since != st.get("capital_over_floor_since"):
                if since is None:
                    st.pop("capital_over_floor_since", None)
                else:
                    st["capital_over_floor_since"] = since
                watches.save_state(st)
            if banking:
                detail = (f"credits {credits:,} banking toward the gate build — the idle "
                          f"floor rises to gate_buffer ({int(floor):,}) while the gate is "
                          f"under construction")
            elif credits <= int(floor):
                detail = f"credits {credits:,} at/below the idle floor {int(floor):,} — capital is working"
            elif met:
                detail = (f"credits {credits:,} sat over {int(floor):,} for "
                          f"{(now - (since or now)) / 60:.0f} min with no deployment "
                          f"(lookback {lookback / 60:.0f} min)")
            else:
                detail = (f"credits {credits:,} over the floor — quiet for "
                          f"{(now - max(since or now, st.get('last_deployment') or 0)) / 60:.0f} "
                          f"of {lookback / 60:.0f} min")
            return VerifyResult(met, detail, detail)

        registry.register_goal_verifier("spacetraders:idle_capital", _verify_idle_capital)
        log.info("[spacetraders] registered tripwire verifiers: net_worth, drawdown, "
                 "reset_detected, contract_deadline, opportunity, charted_count, "
                 "api_errors, engine_stopped, idle_capital")

    # Goal hook (ADR 0028, PR3) — when the operator's substrate goal is achieved, wind
    # down the self-perpetuating engine. This is why WHEN to stop isn't hardcoded in the
    # engine: the target lives in the goal system (any spacetraders:credits value), and
    # achieving it stops the fleet here.
    #
    # v1.8 adds the LADDER (docs/sdk-round2.md): achieving a rung also enqueues a
    # follow-up turn (sdk.run_in_session — non-blocking, safe from a hook) in the goal's
    # own session, prompting the agent to propose the NEXT rung. The ladder lives in the
    # goal system + the agent's judgment, not hardcoded thresholds.
    if hasattr(registry, "register_goal_hook"):
        def _on_goal_achieved(goal) -> None:
            from . import fleet
            fleet.request_stop()
            log.info("[spacetraders] goal achieved (%s) — winding down the fleet engine",
                     getattr(goal, "condition", "?"))
            session = getattr(goal, "session_id", "") or ""
            if not session:
                return
            try:
                from graph.sdk import run_in_session
                run_in_session(
                    session,
                    f"GOAL ACHIEVED: {getattr(goal, 'condition', '?')} "
                    f"(evidence: {getattr(goal, 'last_evidence', '') or 'n/a'}). The fleet engine "
                    "is winding down. Decide the next rung of the ladder — the shape so far: "
                    "seed capital (contracts) → hauling power (cargo_capacity) → treasury "
                    "(credits/net_worth) → the frontier. Propose ONE next goal with a "
                    "spacetraders:* verifier and set it with set_goal, then restart the engine "
                    "(st_autopilot_start) — or, if the operator's intent is met, summarize and stop.",
                    job_id="spacetraders-goal-ladder",
                )
            except Exception:  # noqa: BLE001 — the ladder is optional; stopping cleanly is not
                log.debug("[spacetraders] goal-ladder follow-up not enqueued", exc_info=True)
        registry.register_goal_hook(on_achieved=_on_goal_achieved)
        log.info("[spacetraders] registered goal hook (stop engine + ladder follow-up)")

    # Watch hooks (ADR 0067) — every tripwire trip/expiry/stall lands in the strategist
    # DecisionLog (the dashboard's audit trail). st-flatline reacts HERE (on_stalled →
    # run_in_session) because a stall isn't "met": the watch stays active while the
    # diagnosis turn runs. Hooks fire for every plugin's watches — filter to ours.
    if hasattr(registry, "register_watch_hook"):
        def _ours(watch) -> bool:
            return str(getattr(watch, "id", "")).startswith("st-")

        def _on_watch_met(watch) -> None:
            if not _ours(watch):
                return
            from .knobs import DLOG
            DLOG.record("watch-tripped", f"{watch.id}: {getattr(watch, 'condition', '')} "
                                       f"— {getattr(watch, 'last_reason', '')}")

        def _on_watch_expired(watch) -> None:
            if not _ours(watch):
                return
            from .knobs import DLOG
            DLOG.record("watch-expired", f"{watch.id}: deadline passed unmet")

        def _on_watch_stalled(watch) -> None:
            if not _ours(watch):
                return
            from .knobs import DLOG
            DLOG.record("watch-stalled", f"{watch.id}: evidence frozen "
                                       f"({getattr(watch, 'last_evidence', '?')})")
            if getattr(watch, "id", "") == "st-flatline":
                try:
                    import time as _t

                    from graph.sdk import run_in_session

                    from . import watches
                    # Wall-clock floor on the reflex: the host may tick watches far
                    # faster than interval_s (#1753 — 39 diagnosis turns in one day).
                    st = watches.load_state()
                    due, st = watches.flatline_reflex_due(st, _t.time())
                    if not due:
                        return
                    watches.save_state(st)
                    run_in_session(watches.ACTIVITY_SESSION, watches.FLATLINE_STALL_PROMPT,
                                   job_id="spacetraders-flatline")
                except Exception:  # noqa: BLE001
                    log.debug("[spacetraders] flatline follow-up not enqueued", exc_info=True)

        registry.register_watch_hook(on_met=_on_watch_met, on_expired=_on_watch_expired,
                                     on_stalled=_on_watch_stalled)
        log.info("[spacetraders] registered watch hooks (DecisionLog + flatline reflex)")

    # Own-bus subscriptions (ADR 0039) — reactive housekeeping, no polling:
    #  • window_closed → re-arm the tripwire suite (a met watch FINISHES host-side;
    #    stable ids make arm_all a replace, so the suite is always whole while the
    #    engine runs — and this costs nothing when nothing tripped).
    #  • reset_recovered → drop epoch-scoped state (high-water mark); the persisted
    #    plan is already cleared by the recovery path in fleet._recover.
    def _rearm(_payload) -> None:
        from . import watches
        watches.arm_all()

    def _epoch_clear(_payload) -> None:
        from . import client, watches
        watches.clear_epoch_state()
        client.clear_api_errors()   # the dead token's 401 wall must not trip st-api-errors
        log.info("[spacetraders] universe reset — epoch state (high-water mark, "
                 "API error tally) cleared")

    async def _synthesize(payload) -> None:
        # v1.9: every lesson_every-th window, distill ground truth into ONE durable
        # lesson (sdk.complete → knowledge_add, epoch-stamped). See lessons.py.
        from . import lessons
        await lessons.on_window_closed((payload or {}).get("data") or {})

    registry.on("spacetraders.window_closed", _rearm)
    registry.on("spacetraders.window_closed", _synthesize)
    registry.on("spacetraders.reset_recovered", _epoch_clear)

    # Console fleet dashboard (ADR 0026) — TWO routers at DISTINCT prefixes: the
    # PAGE stays on the public /plugins/spacetraders (an iframe page-load can't
    # carry a bearer), the /state DATA route mounts under /api/plugins/spacetraders
    # so it inherits the operator bearer gate (plugin-view rule 2, issue #5).
    from .dashboard import build_dashboard_router, build_data_router
    registry.register_router(build_dashboard_router())
    registry.register_router(build_data_router(), prefix="/api/plugins/spacetraders")

    for cfg in space_subagents():
        registry.register_subagent(cfg)
    log.info("[spacetraders] registered crew subagents: navigator, trader, miner, fleet-commander")

    # Fleet-engine lifecycle surface (ADR 0018) — the background autopilot starts
    # on demand (st_autopilot_start) as an asyncio task; register a surface so it's
    # cleanly STOPPED on server shutdown/reload instead of orphaned mid-loop.
    from . import fleet

    async def _fleet_surface_start() -> None:
        # Arm the tripwires HERE, not only at engine start: the host keeps watches in
        # memory only, so a restart while the engine is stopped would otherwise boot
        # with ZERO watches armed — st-engine-stopped dead in exactly the state it
        # exists to catch (the idle-hour incident). Surfaces start after the watch
        # controller is up (server lifespan vs agent_init), and arm_all() degrades to
        # a logged no-op if it isn't. (FakeRegistry keeps only surface NAMES —
        # protoAgent#1729 — so the register() smoke captures this callable through a
        # subclass to keep the arming wiring asserted.)
        from . import watches
        watches.arm_all()
        # RESUME the autopilot if the operator had it running when a reload/restart
        # interrupted it (v2.9). The intent is persisted (fleet.autopilot_intended),
        # so a plugin reload — which STOPS the engine via _fleet_surface_stop — no
        # longer strands it stopped needing a manual st_autopilot_start. A deliberate
        # operator stop cleared the intent, so this never auto-starts against their will.
        if fleet.autopilot_intended():
            try:
                fleet.start_ops(fleet.KNOBS.get("window_minutes") or 30.0)
                log.info("[spacetraders] fleet-engine surface ready — RESUMED autopilot "
                         "(operator intent survived the reload); tripwires armed")
            except Exception:  # noqa: BLE001 — a failed resume must not break boot
                log.exception("[spacetraders] autopilot resume failed; start manually")
        else:
            log.info("[spacetraders] fleet-engine surface ready (autopilot starts on demand; "
                     "tripwires armed)")

    async def _fleet_surface_stop() -> None:
        try:
            fleet.lifecycle_stop()   # stop the task, KEEP the intent — resume on next start
            log.info("[spacetraders] fleet engine stopped for shutdown/reload (intent kept)")
        except Exception:  # noqa: BLE001 — shutdown must not raise
            pass

    async def _fleet_surface_reload(_config) -> None:
        # A config reload / plugin hot-update re-execs register() but the host does NOT re-run
        # surface START (surfaces wire once at process init) — it calls THIS reload hook instead
        # (_reload_plugin_surfaces). Without it a reload leaves the engine stopped, stranded:
        # the "manually st_autopilot_start after every rollout" gap (#54). Mirror surface-start's
        # resume so a running autopilot rides through a reload. Idempotent: start_ops no-ops if
        # already running, arm_all replaces cleanly — so this is safe whether or not the reload
        # actually interrupted the engine. (Takes effect once the surface handles are captured at
        # a full boot; from then on every reload auto-resumes.)
        from . import watches
        watches.arm_all()
        if fleet.autopilot_intended():
            try:
                fleet.start_ops(fleet.KNOBS.get("window_minutes") or 30.0)
                log.info("[spacetraders] fleet-engine RESUMED after reload (operator intent "
                         "survived); tripwires re-armed")
            except Exception:  # noqa: BLE001 — a failed resume must not break the reload
                log.exception("[spacetraders] autopilot resume-on-reload failed; start manually")

    registry.register_surface(_fleet_surface_start, stop=_fleet_surface_stop,
                              reload=_fleet_surface_reload, name="spacetraders-fleet")

    # A2A card skills (v2.1, docs/sdk-round2.md) — advertised on the agent card so OTHER
    # agents (a portfolio commander over delegate_to, a sibling trader) consume this
    # fleet structurally. The declared output_schema + result_mime make the executor's
    # structured finalizer enforce the shape (#570): the caller gets JSON it can parse,
    # not prose it must scrape. This is the Syndicate's wire format (docs/syndicate.md).
    if hasattr(registry, "register_a2a_skill"):
        registry.register_a2a_skill({
            "id": "fleet_report",
            "name": "Fleet report",
            "description": (
                "Structured snapshot of this agent's SpaceTraders fleet: credits, net "
                "worth, ship count by role, engine state, active strategy, and credits/hr. "
                "Ground truth from the live game API (st_report / st_agent)."
            ),
            "tags": ["spacetraders", "fleet", "telemetry"],
            "examples": ["Send me your fleet report."],
            "output_schema": {
                "type": "object",
                "required": ["agent", "credits", "ships", "engine_running"],
                "properties": {
                    "agent": {"type": "string", "description": "call sign"},
                    "credits": {"type": "integer"},
                    "net_worth": {"type": "integer",
                                  "description": "credits + conservative fleet book value"},
                    "ships": {"type": "integer"},
                    "roles": {"type": "object",
                              "description": "role -> count (probes/miners/traders/…)"},
                    "engine_running": {"type": "boolean"},
                    "strategy": {"type": "string"},
                    "per_hour": {"type": "integer",
                                 "description": "credits/hr over the last engine window"},
                },
            },
            "result_mime": "application/json",
        })
        registry.register_a2a_skill({
            "id": "quote_route",
            "name": "Quote a trade route",
            "description": (
                "The best FRESH trade route this agent's price map can confirm right now "
                "(st_trade_routes): good, buy/sell waypoints, margin per unit. Empty route "
                "fields mean nothing fresh clears the margin floor — not an error."
            ),
            "tags": ["spacetraders", "trade", "intel"],
            "examples": ["Quote me your best route.", "Any route better than 15% margin?"],
            "output_schema": {
                "type": "object",
                "required": ["has_route"],
                "properties": {
                    "has_route": {"type": "boolean"},
                    "system": {"type": "string"},
                    "good": {"type": "string"},
                    "buy_at": {"type": "string"},
                    "sell_at": {"type": "string"},
                    "margin_per_unit": {"type": "integer"},
                    "margin_pct": {"type": "number"},
                },
            },
            "result_mime": "application/json",
        })
        log.info("[spacetraders] registered A2A card skills: fleet_report, quote_route")

    # /spacetraders chat command (ADR 0018) — a user-only control command: instant
    # fleet status straight off the live API, no model turn, no tokens spent. The
    # agent can't invoke it; that's the seam's design (control plane ≠ tool plane).
    if hasattr(registry, "register_chat_command"):
        async def _status_command(rest: str, session_id: str) -> str | None:
            from . import fleet
            from .client import call
            try:
                agent = await call("GET", "/my/agent")
            except Exception as e:  # noqa: BLE001 — a readable reply beats a stack trace
                return f"**SpaceTraders**: not reachable — {e}"
            try:
                ships = await call("GET", "/my/ships", params={"limit": 20})
            except Exception:  # noqa: BLE001
                ships = []
            ops = fleet.ops_status()
            running = "running" if ops.get("running") else "stopped"
            lines = [
                f"**{agent.get('symbol', '?')}** — {agent.get('credits', 0):,} credits",
                f"fleet: {len(ships)} ship(s) · engine: {running}",
            ]
            tail = (ops.get("recent_log") or [])[-3:]
            if tail:
                lines.append("recent: " + " · ".join(tail))
            return "\n".join(lines)

        registry.register_chat_command("spacetraders", _status_command)
        log.info("[spacetraders] registered /spacetraders chat command")

    # Token test route (ADR 0029 convention) — the manifest's `test: true` renders a
    # console Test button that POSTs here; validate the token against the live API.
    from fastapi import APIRouter

    test_router = APIRouter()

    @test_router.post("/api/config/test-spacetraders")
    async def _test(body: dict | None = None):
        from .client import call
        try:
            agent = await call("GET", "/my/agent")
            return {"ok": True,
                    "identity": f"{agent.get('symbol', '?')} ({agent.get('credits', 0):,} cr)",
                    "error": ""}
        except Exception as e:  # noqa: BLE001 — the button needs a message, not a 500
            return {"ok": False, "identity": "", "error": str(e)}

    registry.register_router(test_router, prefix="")
