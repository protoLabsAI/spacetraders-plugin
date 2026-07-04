"""watches.py pure predicates + client.py's API error tally — host-free (like
roles/analysis): the tripwire logic must be right BEFORE it's wired to live verifiers,
because a wrong tripwire either cries wolf (wakes the agent for nothing) or sleeps
through the incident it exists for."""

from __future__ import annotations

import client as C
import watches as W


# ── reset_changed ────────────────────────────────────────────────────────────────────

def test_first_sighting_is_baseline_not_change():
    changed, epoch = W.reset_changed({"resetDate": "2026-06-27"}, None)
    assert (changed, epoch) == (False, "2026-06-27")


def test_same_epoch_is_no_change():
    assert W.reset_changed({"resetDate": "2026-06-27"}, "2026-06-27") == (False, "2026-06-27")


def test_new_epoch_trips():
    changed, epoch = W.reset_changed({"resetDate": "2026-07-04"}, "2026-06-27")
    assert (changed, epoch) == (True, "2026-07-04")


def test_missing_reset_date_never_trips():
    assert W.reset_changed({}, "2026-06-27") == (False, "")


# ── drawdown ─────────────────────────────────────────────────────────────────────────

def test_first_reading_sets_mark_without_tripping():
    tripped, hw = W.drawdown(42_000, None, 0.5)
    assert (tripped, hw) == (False, 42_000)


def test_mark_ratchets_up_only():
    _, hw = W.drawdown(172_000, 100_000, 0.5)
    assert hw == 172_000
    _, hw = W.drawdown(90_000, 172_000, 0.5)
    assert hw == 172_000  # a dip never lowers the mark


def test_crash_below_half_trips():
    # The June incident: 172k peak → 36k band. This is the watch that catches it.
    tripped, _ = W.drawdown(36_000, 172_000, 0.5)
    assert tripped is True


def test_dip_above_frac_does_not_trip():
    tripped, _ = W.drawdown(90_000, 172_000, 0.5)
    assert tripped is False


# ── deadline_close ───────────────────────────────────────────────────────────────────

_NOW = "2026-07-01T12:00:00Z"


def _contract(deadline: str, *, accepted=True, fulfilled=False, cid="c1"):
    return {"id": cid, "accepted": accepted, "fulfilled": fulfilled,
            "terms": {"deadline": deadline}}


def test_deadline_inside_margin_trips_with_detail():
    close, detail = W.deadline_close([_contract("2026-07-01T16:00:00Z")], _NOW, hours=6.0)
    assert close is True
    assert "c1" in detail and "4.0h" in detail


def test_deadline_far_out_does_not_trip():
    assert W.deadline_close([_contract("2026-07-02T12:00:00Z")], _NOW, hours=6.0)[0] is False


def test_already_past_deadline_does_not_trip():
    # Nothing to reprioritize — the contract is already lost; don't wake the agent for it.
    assert W.deadline_close([_contract("2026-07-01T11:00:00Z")], _NOW, hours=6.0)[0] is False


def test_unaccepted_and_fulfilled_are_ignored():
    cons = [_contract("2026-07-01T13:00:00Z", accepted=False),
            _contract("2026-07-01T13:00:00Z", fulfilled=True)]
    assert W.deadline_close(cons, _NOW, hours=6.0)[0] is False


# ── net worth + flatline bucketing ───────────────────────────────────────────────────

def _ship(frame):
    return {"frame": {"symbol": frame}}


def test_net_worth_counts_credits_plus_fleet_book_value():
    ships = [_ship("FRAME_FRIGATE"), _ship("FRAME_PROBE")]
    assert W.net_worth(100_000, ships) == 100_000 + 300_000 + 25_000


def test_unknown_frame_counts_conservatively():
    assert W.net_worth(0, [_ship("FRAME_FUTURE_HULL")]) == 25_000


# ── liquid treasury (st-drawdown metric: credits + cargo at best in-system SELL value) ──

def _hold(*items):
    # a ship with the given (symbol, units) cargo — hull frame given but must NOT count
    return {"frame": {"symbol": "FRAME_HEAVY_FREIGHTER"},
            "cargo": {"inventory": [{"symbol": s, "units": u} for s, u in items]}}


def _pm(*rows):
    # price_map shape: (waypoint, [(symbol, sellPrice[, tradeVolume]), ...]). A tradeVolume
    # is carried when given, but the sell-value metric IGNORES it (it caps one sale, not the
    # realizable position — that was blocker 1's undervaluation).
    def _g(t):
        g = {"symbol": t[0], "sellPrice": t[1]}
        if len(t) > 2:
            g["tradeVolume"] = t[2]
        return g
    return [{"waypointSymbol": wp, "tradeGoods": [_g(t) for t in goods]}
            for wp, goods in rows]


def test_sell_index_keeps_the_best_buyer_per_good():
    # Per good, the best (max) sellPrice across all waypoints; a good no market buys is absent.
    idx = W.sell_index(_pm(("A", [("FUEL", 90), ("IRON", 300)]), ("B", [("FUEL", 110)])))
    assert idx == {"FUEL": 110, "IRON": 300}       # B's 110 beats A's 90
    assert "ASSAULT_RIFLES" not in idx


def test_sell_index_ignores_tradevolume_a_full_position_is_valued():
    # Blocker 1: tradeVolume caps a single SALE, not the realizable position. A 900-unit
    # FABRICS hold against a sink posting tradeVolume 60 is valued at ALL 900 × 640, not
    # 60 × 640 — depth-bounding on tradeVolume re-created the deployed-fleet false positive.
    idx = W.sell_index(_pm(("A", [("FABRICS", 640, 60)])))
    assert idx == {"FABRICS": 640}
    assert W.cargo_value([_hold(("FABRICS", 900))], idx) == 900 * 640


def test_sell_index_empty_and_malformed():
    assert W.sell_index([]) == {} and W.sell_index([{"tradeGoods": None}]) == {}
    # a listing with no sellPrice contributes nothing (never a phantom 0-price key)
    assert W.sell_index([{"waypointSymbol": "A", "tradeGoods": [{"symbol": "FUEL"}]}]) == {}


def test_cargo_value_pools_units_across_ships():
    # Blocker 1: a good's units are ONE fleet-wide position, valued at the best sell price.
    # Five haulers each holding 60 FABRICS = 300 units × 640, NOT one sink-tradeVolume of 60.
    idx = W.sell_index(_pm(("A", [("FABRICS", 640, 60)])))
    assert W.cargo_value([_hold(("FABRICS", 60)) for _ in range(5)], idx) == 300 * 640


def test_cargo_value_unsellable_or_unmapped_good_is_zero():
    # A good with no in-system buyer values at 0, so a collapsed/stranded position reads as a
    # treasury DROP, never a masked holding.
    idx = W.sell_index(_pm(("A", [("FUEL", 100)])))
    assert W.cargo_value([_hold(("ASSAULT_RIFLES", 200))], idx) == 0


def test_cargo_value_handles_empty_and_missing_cargo():
    idx = W.sell_index(_pm(("A", [("FUEL", 100)])))
    assert W.cargo_value([{"cargo": {"inventory": []}}, {}], idx) == 0
    assert W.cargo_value([], idx) == 0


# ── fresh_sell_index: the window tension (blockers 1 & 3) ─────────────────────────────

def test_fresh_index_falls_back_to_durable_when_nothing_fresh():
    # Blocker 1: an engine OUTAGE records no fresh prices, so the durable (last-known) window
    # must keep recently-traded cargo valued — else every good ages out mid-outage, cargo → 0,
    # and the treasury collapses to raw credits, re-firing the deployed-fleet false positive.
    assert W.fresh_sell_index([], _pm(("A", [("FABRICS", 640)]))) == {"FABRICS": 640}


def test_fresh_index_a_reobserved_collapse_beats_a_stale_high():
    # Blocker 3 (the false NEGATIVE a loss alarm must never have): FABRICS last read 640 at
    # waypoint B (>1h old — only in the durable window); a ship then re-observes the market
    # COLLAPSED to 5 at A (fresh). The fresh low must WIN over the stale high, else
    # best-across-system books the crashed position at 640 and the loss goes deaf.
    fresh = _pm(("A", [("FABRICS", 5)]))
    durable = _pm(("A", [("FABRICS", 5)]), ("B", [("FABRICS", 640)]))
    assert W.fresh_sell_index(fresh, durable)["FABRICS"] == 5


def test_fresh_index_a_still_live_fresh_high_is_used():
    # Symmetry: when the fresh window itself shows a good still selling high, that is what
    # the cargo is worth — the fresh sighting wins whether it is higher or lower than the
    # durable fallback.
    fresh = _pm(("A", [("FABRICS", 700)]))
    durable = _pm(("B", [("FABRICS", 640)]))
    assert W.fresh_sell_index(fresh, durable)["FABRICS"] == 700


def test_treasury_collapse_trips_when_a_reobserved_crash_beats_the_stale_high():
    # Blocker 3 end to end on the pure metric: credits 254k, a 600-unit FABRICS position
    # bought when the market read 640, now re-observed collapsed to 0 at A while B still
    # carries the stale 640. Valuing at the FRESH crash (not the stale high) drops the
    # treasury to ~credits, crossing frac 0.5 — the alarm fires on the real loss.
    ships = [_hold(("FABRICS", 600))]
    idx = W.fresh_sell_index(_pm(("A", [("FABRICS", 0)])),
                             _pm(("A", [("FABRICS", 0)]), ("B", [("FABRICS", 640)])))
    worth = W.treasury_worth(254_000, ships, idx)
    assert worth == 254_000                                   # cargo booked at the crash → 0
    assert W.drawdown(worth, 604_000, 0.5)[0] is True         # 254k < 302k trip line


def test_treasury_is_credits_plus_sellable_cargo_and_excludes_hulls():
    # The working-capital cycle is treasury-NEUTRAL: 23k credits + 400 units of FABRICS
    # (bought with the credits that left) come back as cargo value at the sink's sell price.
    # The 1M hull frame is DELIBERATELY not counted.
    ships = [_hold(("FABRICS", 400))]
    idx = W.sell_index(_pm(("A", [("FABRICS", 500)])))
    assert W.treasury_worth(23_000, ships, idx) == 23_000 + 400 * 500
    # net_worth (the flatline/goal consumer) DOES count that hull — the two metrics diverge
    # on purpose: a loss alarm tracks recoverable value, a growth goal rewards capability.
    assert W.net_worth(23_000, ships) > W.treasury_worth(23_000, ships, idx)


def test_treasury_crash_still_trips_when_cargo_is_unsellable():
    # credits gone AND cargo unsellable → treasury falls to ~credits so the drawdown ratio
    # crosses frac 0.5 and TRIPS (contrast: hull-counting net_worth would hide it).
    ships = [_hold(("ASSAULT_RIFLES", 200))]
    idx = W.sell_index(_pm(("A", [("FUEL", 100)])))
    worth = W.treasury_worth(30_000, ships, idx)
    assert worth == 30_000
    assert W.drawdown(worth, 604_000, 0.5)[0] is True


def test_treasury_working_capital_cycle_does_not_trip():
    # The live false positive: the credits that swung out of the account are sitting as
    # sellable cargo → treasury ≈ the high-water mark → no trip. The sink posts tradeVolume
    # 60 yet the whole 900-unit hold is valued (tradeVolume is NOT a cap — blocker 1).
    ships = [_hold(("FABRICS", 900))]
    idx = W.sell_index(_pm(("A", [("FABRICS", 640, 60)])))
    worth = W.treasury_worth(23_000, ships, idx)
    assert worth == 23_000 + 900 * 640                         # 599k, all 900 units valued
    assert W.drawdown(worth, 604_000, 0.5)[0] is False         # 599k vs a 302k trip line


def test_bucket_absorbs_jitter_but_registers_motion():
    # Same-bucket drift → same evidence (reads as a stall); a real trade jumps buckets →
    # new evidence (progress). A drift that happens to CROSS a bucket edge also reads as
    # motion — that can only delay flatline detection by a check, never false-trip it.
    assert W.worth_bucket(40_100) == W.worth_bucket(41_900)   # sub-step drift: still flat
    assert W.worth_bucket(40_100) != W.worth_bucket(45_000)   # real movement: not flat


# ── opportunity margin ───────────────────────────────────────────────────────────────

def test_best_margin_pct_picks_the_best_route():
    routes = [{"buy_price": 100, "profit_per_unit": 10},   # 10%
              {"buy_price": 40, "profit_per_unit": 10}]    # 25%
    assert W.best_margin_pct(routes) == 25.0


def test_best_margin_handles_empty_and_zero_buy():
    assert W.best_margin_pct([]) == 0.0
    assert W.best_margin_pct([{"buy_price": 0, "profit_per_unit": 5}]) == 0.0


# ── API error tally (client.py) ──────────────────────────────────────────────────────

def test_tally_records_non_429_errors_only():
    C._API_ERRORS.clear()
    C.record_api_error("GET", "/my/ships", 429)                       # backoff — not a defect
    C.record_api_error("GET", "/systems/X1-AB/waypoints", 422, ts=1.0)
    C.record_api_error("GET", "/systems/X1-AB/waypoints", 422, ts=2.0)
    assert C.api_error_stats(window_s=60.0, now=3.0) == {
        ("GET /systems/{system}/waypoints", 422): 2}


def test_template_collapses_ids_but_not_collections():
    # The 157×422 incident was ONE broken request shape across many ships/waypoints —
    # per-id keys would have split it below any sane floor.
    assert C.path_template("/my/ships/PROTO-1/navigate") == "/my/ships/{ship}/navigate"
    assert (C.path_template("/systems/X1-AB12/waypoints/X1-AB12-C3")
            == "/systems/{system}/waypoints/{waypoint}")
    assert C.path_template("/my/contracts/clx123/deliver") == "/my/contracts/{contract}/deliver"
    assert C.path_template("/my/ships") == "/my/ships"   # bare collection: nothing to collapse
    assert C.path_template("/my/agent") == "/my/agent"


def test_window_filtering_drops_old_errors():
    C._API_ERRORS.clear()
    C.record_api_error("GET", "/my/agent", 500, ts=1_000.0)
    C.record_api_error("GET", "/my/agent", 500, ts=2_500.0)
    assert C.api_error_stats(window_s=1_800.0, now=3_000.0) == {("GET /my/agent", 500): 1}


def test_tally_is_bounded():
    C._API_ERRORS.clear()
    for i in range(600):
        C.record_api_error("GET", "/my/agent", 500, ts=float(i))
    assert len(C._API_ERRORS) == 512


def test_sample_keeps_the_concrete_request_the_template_drops():
    # The 157×422's smoking gun was a QUERY PARAM (?traits=FUEL_STATION) — the template
    # aggregates it away, so the sample must carry it or the trip can't name the bug.
    C._API_ERRORS.clear()
    C.record_api_error("GET", "/systems/X1-AB/waypoints", 422, ts=1.0,
                       params={"traits": "FUEL_STATION", "page": 2})
    C.record_api_error("GET", "/systems/X1-CD/waypoints", 422, ts=2.0,
                       params={"traits": "FUEL_STATION"})
    assert C.api_error_samples(window_s=60.0, now=3.0) == {
        ("GET /systems/{system}/waypoints", 422):
            "GET /systems/X1-CD/waypoints?traits=FUEL_STATION"}   # latest concrete call wins


def test_clear_api_errors_drops_the_old_epochs_tally():
    # Reset recovery clears the tally: the dead token's 401 wall must not keep tripping
    # st-api-errors for a full window after the fresh token already fixed it.
    C._API_ERRORS.clear()
    C.record_api_error("GET", "/my/agent", 401, ts=1.0)
    C.clear_api_errors()
    assert C.api_error_stats(window_s=60.0, now=2.0) == {}


# ── api_errors_met ───────────────────────────────────────────────────────────────────

def test_api_errors_met_at_the_floor_names_the_endpoint():
    met, detail = W.api_errors_met({("GET /systems/{system}/waypoints", 422): 10}, 10)
    assert met is True
    assert "422" in detail and "{system}" in detail


def test_api_errors_met_quotes_the_last_concrete_sample():
    key = ("GET /systems/{system}/waypoints", 422)
    met, detail = W.api_errors_met(
        {key: 10}, 10, {key: "GET /systems/X1-AB/waypoints?traits=FUEL_STATION"})
    assert met is True and "traits=FUEL_STATION" in detail


def test_api_errors_below_floor_and_empty_do_not_trip():
    assert W.api_errors_met({("GET /my/agent", 500): 9}, 10)[0] is False
    assert W.api_errors_met({}, 10)[0] is False


def test_api_errors_spread_across_endpoints_does_not_pool():
    # 6 + 6 across two shapes is ambient flake, not one broken request shape.
    stats = {("GET /my/agent", 500): 6, ("GET /my/ships", 500): 6}
    assert W.api_errors_met(stats, 10)[0] is False


# ── engine_stopped_too_long ──────────────────────────────────────────────────────────

def test_running_engine_clears_the_stop_clock():
    assert W.engine_stopped_too_long(True, True, 100.0, 5_000.0, 1_800.0) == (False, None)


def test_no_token_never_trips():
    # Fresh install / post-wipe: a stopped engine is the expected state, not an incident.
    assert W.engine_stopped_too_long(False, False, 100.0, 5_000.0, 1_800.0) == (False, None)


def test_first_stopped_sighting_starts_the_clock_without_tripping():
    assert W.engine_stopped_too_long(False, True, None, 1_000.0, 1_800.0) == (False, 1_000.0)


def test_stopped_inside_grace_does_not_trip():
    # Exactly AT the grace boundary is still inside it (strict >).
    assert W.engine_stopped_too_long(False, True, 1_000.0, 2_800.0, 1_800.0) == (False, 1_000.0)


def test_stopped_past_grace_trips_and_keeps_the_clock():
    # The live incident: ~an hour STOPPED with 375k idle credits and nothing fired.
    assert W.engine_stopped_too_long(False, True, 1_000.0, 2_801.0, 1_800.0) == (True, 1_000.0)


# ── state + arming (host-free paths) ─────────────────────────────────────────────────

def test_state_roundtrip_and_epoch_clear(tmp_path, monkeypatch):
    monkeypatch.setattr(W, "_state_path", lambda: tmp_path / "state.json")
    W.save_state({"high_water": 172_000, "reset_date": "2026-06-27",
                  "capital_over_floor_since": 1_000.0, "last_deployment": 2_000.0,
                  "gate_wp_seen": "X1-FX92-I59", "gate_goods_seen": ["FAB_MATS"],
                  "gate_cargo": {"H-2": {"FAB_MATS": 26}}})
    W.clear_epoch_state()   # a wipe drops the treasury history but keeps the (new) epoch
    # the capital clocks are epoch-scoped too (a dead epoch's rich treasury / stale ship
    # buy must not color the new epoch's idle-capital story), and so are the gate
    # sighting and the stamped gate cargo (a dead epoch's gate waypoint / provenance
    # must never draft carriers post-wipe)
    assert W.load_state() == {"reset_date": "2026-06-27"}


def test_arm_all_is_a_safe_noop_without_host():
    res = W.arm_all()
    assert res["ok"] is False and res["armed"] == 0


def test_flatline_spec_never_mets_and_uses_stall():
    # The flatline tripwire works through the stall detector — if someone gives it a
    # reachable min or drops stall_after, it silently becomes a different watch.
    spec = next(s for s in W.WATCH_SPECS if s["watch_id"] == "st-flatline")
    assert spec["verifier_args"]["min"] >= 10**12
    assert spec["stall_after"] == 3 and spec["run_prompt"] == ""


def test_every_armed_prompt_names_its_tripwire():
    # run_prompts land in the Activity thread with no other context — the prompt itself
    # must say which tripwire fired.
    for spec in W.WATCH_SPECS:
        if spec["run_prompt"]:
            assert spec["watch_id"] in spec["run_prompt"]


def test_watch_ids_are_unique_so_arm_all_stays_idempotent():
    # arm_all replaces by watch_id — a duplicate would silently clobber a sibling, and
    # an unstable id would DUPLICATE the watch on every re-arm.
    ids = [s["watch_id"] for s in W.WATCH_SPECS]
    assert len(ids) == len(set(ids))
    assert {"st-engine-stopped", "st-api-errors"} <= set(ids)


# ── v2.4.2: opportunity freshness/hysteresis + flatline defenses (live-audit fixes) ──

R_FRESH = {"good": "FUEL", "buy_at": "A", "sell_at": "B", "buy_price": 100, "profit_per_unit": 80}
R_WORKED = {"good": "IRON", "buy_at": "C", "sell_at": "D", "buy_price": 100, "profit_per_unit": 160}


def test_opportunity_ignores_routes_the_plan_already_works():
    # The live suite tripped every window on the fleet's own 77-159% routes.
    met, detail, _, _ = W.fresh_opportunity(
        [R_WORKED], {("IRON", "C", "D")}, None, 15.0)
    assert not met and "no unassigned route" in detail


def test_opportunity_trips_on_an_unassigned_route_and_records_it():
    met, detail, evidence, trip = W.fresh_opportunity(
        [R_WORKED, R_FRESH], {("IRON", "C", "D")}, None, 15.0)
    assert met and "FUEL" in detail and evidence == "80.0%"
    assert trip == {"key": ["FUEL", "A", "B"], "margin_pct": 80.0}


def test_opportunity_same_route_needs_a_material_margin_move_to_retrip():
    last = {"key": ["FUEL", "A", "B"], "margin_pct": 80.0}
    met, detail, _, _ = W.fresh_opportunity([R_FRESH], set(), last, 15.0)
    assert not met and "already tripped" in detail
    jumped = dict(R_FRESH, profit_per_unit=95)          # 95% >= 80 + RETRIP_PTS
    met, _, _, trip = W.fresh_opportunity([jumped], set(), last, 15.0)
    assert met and trip["margin_pct"] == 95.0


def test_flatline_evidence_freezes_while_running_and_moves_while_stopped():
    # Running: sub-2k drift stays in one bucket (that IS the flatline signal).
    assert W.flatline_evidence(100_500, True, 0) == W.flatline_evidence(101_900, True, 600)
    # Stopped: evidence changes minute to minute, so the stall streak never builds —
    # a stopped engine is st-engine-stopped's case, not a false "flatline".
    assert W.flatline_evidence(100_500, False, 0) != W.flatline_evidence(100_500, False, 60)


def test_flatline_reflex_rate_limited_by_wall_clock():
    due, st = W.flatline_reflex_due({}, 1000.0)
    assert due and st["flatline_last_fired"] == 1000.0
    due, _ = W.flatline_reflex_due(st, 1000.0 + 120)     # host fast-tick re-stall
    assert not due
    due, st2 = W.flatline_reflex_due(st, 1000.0 + 2701)
    assert due and st2["flatline_last_fired"] == 3701.0


# ── v2.5: st-idle-capital (the 2.4M wedge: capital stopped moving, nothing tripped) ──

def test_idle_capital_below_floor_clears_the_clock():
    assert W.idle_capital(100_000, 625_000, 500.0, None, 1_000.0, 5_400.0) == (False, None)


def test_idle_capital_first_over_floor_sighting_starts_clock_without_tripping():
    assert W.idle_capital(2_400_000, 625_000, None, None, 1_000.0, 5_400.0) == (False, 1_000.0)


def test_idle_capital_quiet_past_lookback_trips():
    # The live shape: 2.4M credits over the floor for hours, no buy, no gate delivery.
    met, since = W.idle_capital(2_400_000, 625_000, 1_000.0, None, 6_500.0, 5_400.0)
    assert met is True and since == 1_000.0


def test_idle_capital_exactly_at_lookback_is_still_inside_it():
    # Strict > — the engine_stopped_too_long boundary convention.
    assert W.idle_capital(2_400_000, 625_000, 1_000.0, None, 6_400.0, 5_400.0)[0] is False


def test_idle_capital_deployment_inside_lookback_holds_the_trip():
    # A ship bought (or gate supplied) 3.5k s ago proves money is moving — no trip.
    assert W.idle_capital(2_400_000, 625_000, 1_000.0, 3_000.0, 6_500.0, 5_400.0)[0] is False
    # A STALE deployment (older than the lookback) doesn't hold it off.
    assert W.idle_capital(2_400_000, 625_000, 1_000.0, 1_000.0, 6_500.0, 5_400.0)[0] is True


def test_idle_floor_rises_to_gate_buffer_while_the_gate_builds():
    # Banking toward gate_buffer IS deployment in progress — the effective floor rises
    # so normal saving never wakes the agent; done building, the base floor returns.
    assert W.idle_floor(625_000, True, 1_000_000) == 1_000_000
    assert W.idle_floor(625_000, False, 1_000_000) == 625_000
    # an operator's STRICTER base floor keeps ruling (max, not replace)
    assert W.idle_floor(1_500_000, True, 1_000_000) == 1_500_000


def test_stamp_deployment_persists_ground_truth(tmp_path, monkeypatch):
    monkeypatch.setattr(W, "_state_path", lambda: tmp_path / "state.json")
    W.save_state({"high_water": 1})           # stamping must not clobber sibling state
    W.stamp_deployment(1234.5)
    assert W.load_state() == {"high_water": 1, "last_deployment": 1234.5}


def test_idle_capital_spec_is_armed_with_the_suite():
    spec = next(s for s in W.WATCH_SPECS if s["watch_id"] == "st-idle-capital")
    assert spec["verifier"] == "spacetraders:idle_capital"
    assert spec["verifier_args"]["lookback_s"] > 0


def test_reconcile_deployment_steps_the_drawdown_mark_down_by_the_spend(tmp_path, monkeypatch):
    # The live shape: high-water 2.4M puts the trip line at 1.2M while the gate rung is
    # LICENSED to spend down to gate_buffer (1M) — deliberate deployment would trip
    # st-drawdown deterministically and re-fire forever (materials/hulls never come back
    # as credits; the mark only ratchets up). Reconciling the mark at spend time keeps
    # the watch measuring LOSSES: pure deployment can never cross frac × the new mark.
    monkeypatch.setattr(W, "_state_path", lambda: tmp_path / "state.json")
    W.save_state({"high_water": 2_400_000, "reset_date": "e"})
    W.reconcile_deployment(1_400_000)          # cumulative gate spend down to 1M
    st = W.load_state()
    assert st["high_water"] == 1_000_000 and st["reset_date"] == "e"   # siblings kept
    assert W.drawdown(1_000_000, st["high_water"], 0.5)[0] is False    # no false crash
    # …while a real LOSS below the reconciled line still trips
    assert W.drawdown(400_000, st["high_water"], 0.5)[0] is True


def test_reconcile_deployment_without_a_mark_or_spend_is_a_noop(tmp_path, monkeypatch):
    monkeypatch.setattr(W, "_state_path", lambda: tmp_path / "state.json")
    W.reconcile_deployment(500_000)            # no mark yet — nothing to reconcile
    assert "high_water" not in W.load_state()
    W.save_state({"high_water": 100_000})
    W.reconcile_deployment(0)                  # zero/negative spend never moves the mark
    W.reconcile_deployment(-5)
    assert W.load_state()["high_water"] == 100_000
    W.reconcile_deployment(9_999_999)          # over-spend floors at 0 (ratchet self-heals)
    assert W.load_state()["high_water"] == 0


def test_state_path_fallback_matches_plan_and_knobs_not_cwd(monkeypatch, tmp_path):
    # The live host imports graph.config_io ONLY sometimes (bundled-app layout); the
    # fallback used to be cwd-relative "config/" — with app cwd=/ every state write
    # silently failed for months, disabling drawdown/reset/engine-stopped/gate
    # provenance in one stroke. The fallback must be the SAME per-agent home
    # plan.py/knobs.py use (PROTOAGENT_CONFIG_DIR, else ~/.protoagent).
    import plan as P
    monkeypatch.setenv("PROTOAGENT_CONFIG_DIR", str(tmp_path))
    monkeypatch.setitem(__import__("sys").modules, "graph.config_io", None)  # force fallback
    wp, pp = W._state_path(), P._state_path()
    # knobs.py uses the identical fallback expression but can't import bare (relative
    # imports); plan.py is the parity witness for the shared per-agent home.
    assert wp.parent == pp.parent == tmp_path
    assert not str(wp).startswith("config/")

    # And a write through save_state actually lands there and reads back.
    W.save_state({"probe": 1})
    assert W.load_state() == {"probe": 1}
    assert (tmp_path / "spacetraders_watch_state.json").exists()
