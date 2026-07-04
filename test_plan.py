"""Persistent fleet-plan reconcile (plan.py).

The stateless engine re-planned every window, so positions never stuck (the "position
sabotage" the strategist fought). These cover the incremental reconcile that fixes it:
a hauler KEEPS its route while it's still fresh, is HELD through a strike before being
reassigned, probes STATION the active route's endpoints, and departed ships are dropped.
A contract lead that keeps STRIKING OUT is demoted to trade for a cooldown (the fix for
the lead an unworkable contract slot pinned idle every window).

``plan.reconcile`` is pure (no I/O, no relative imports), so it tests host-free like
``roles`` / ``analysis`` — ``import plan``.
"""

import plan


def _ship(sym):
    return {"symbol": sym}


def _route(good, buy, sell, *, sell_price=200, sink_volume=10):
    return {"good": good, "buy_at": buy, "sell_at": sell,
            "profit_per_unit": 100, "sell_price": sell_price, "sink_volume": sink_volume}


R1 = _route("FUEL", "A", "B")
R2 = _route("IRON", "C", "D")


def _partition(*, probes=(), miners=(), siphoners=(), traders=()):
    return {"probes": [_ship(s) for s in probes], "miners": [_ship(s) for s in miners],
            "siphoners": [_ship(s) for s in siphoners], "traders": [_ship(s) for s in traders]}


def test_lead_trader_works_contracts_others_get_routes():
    pl = plan.reconcile({}, _partition(traders=["LEAD", "H1"]), [R1, R2])
    assert pl["ships"]["LEAD"]["role"] == "contract" and pl["ships"]["LEAD"]["route"] is None
    assert pl["ships"]["H1"]["role"] == "trade"
    assert pl["ships"]["H1"]["route"]["good"] == "FUEL"     # best unused fresh route


def test_haulers_diversify_across_distinct_routes():
    pl = plan.reconcile({}, _partition(traders=["LEAD", "H1", "H2"]), [R1, R2])
    goods = {pl["ships"]["H1"]["route"]["good"], pl["ships"]["H2"]["route"]["good"]}
    assert goods == {"FUEL", "IRON"}                        # not both stacked on R1


def test_route_is_kept_while_still_fresh():
    prev = {"ships": {"H1": {"role": "trade", "route": R1, "strikes": 0, "since": 3}}}
    pl = plan.reconcile(prev, _partition(traders=["LEAD", "H1"]), [R1, R2])
    assert pl["ships"]["H1"]["route"]["good"] == "FUEL"     # kept, not hopped to R2
    assert pl["ships"]["H1"]["strikes"] == 0
    assert pl["ships"]["H1"]["since"] == 4                  # held one more window


def test_dropped_route_is_held_one_window_then_reassigned():
    # R1 fell out of the fresh ranking; under route_strikes=2 it's HELD with a strike.
    prev = {"ships": {"H1": {"role": "trade", "route": R1, "strikes": 0, "since": 2}}}
    held = plan.reconcile(prev, _partition(traders=["LEAD", "H1"]), [R2], route_strikes=2)
    assert held["ships"]["H1"]["route"]["good"] == "FUEL"   # still on R1
    assert held["ships"]["H1"]["strikes"] == 1
    # next window it's still gone → strike hits the limit → reassign to the fresh route R2
    reassigned = plan.reconcile(held, _partition(traders=["LEAD", "H1"]), [R2], route_strikes=2)
    assert reassigned["ships"]["H1"]["route"]["good"] == "IRON"
    assert reassigned["ships"]["H1"]["strikes"] == 0


def test_probes_station_active_route_endpoints_then_scout():
    pl = plan.reconcile({}, _partition(probes=["P1", "P2", "P3"], traders=["LEAD", "H1"]), [R1])
    # active route = R1 (the only hauler is on it) → its two endpoints get stationed probes
    assert pl["active"]["good"] == "FUEL"
    assert pl["ships"]["P1"] == {"role": "station", "route": None, "station": "A",
                                 "strikes": 0, "since": 0}
    assert pl["ships"]["P2"]["station"] == "B"
    assert pl["ships"]["P3"]["role"] == "scout"             # surplus probe explores


def test_no_routes_means_all_probes_scout_and_haulers_idle():
    pl = plan.reconcile({}, _partition(probes=["P1", "P2"], traders=["LEAD", "H1"]), [])
    assert pl["active"] is None
    assert pl["ships"]["P1"]["role"] == "scout" and pl["ships"]["P2"]["role"] == "scout"
    assert pl["ships"]["H1"]["route"] is None              # nothing fresh → idle


def test_departed_ship_is_dropped():
    prev = {"ships": {"GONE": {"role": "trade", "route": R1, "strikes": 0, "since": 5},
                      "H1": {"role": "trade", "route": R2, "strikes": 0, "since": 1}}}
    pl = plan.reconcile(prev, _partition(traders=["LEAD", "H1"]), [R1, R2])
    assert "GONE" not in pl["ships"]                        # sold/lost ship not carried


def test_miners_and_siphoners_keep_capability_role():
    pl = plan.reconcile({}, _partition(miners=["M1"], siphoners=["S1"], traders=["LEAD"]), [R1])
    assert pl["ships"]["M1"]["role"] == "mine"
    assert pl["ships"]["S1"]["role"] == "siphon"


# ── proactive route rotation (v2.7) — swap off a lane BEFORE it saturates ───────────────


def test_rotation_counter_increments_only_on_profitable_holds():
    part = _partition(traders=["LEAD", "H1"])
    pl = plan.reconcile({}, part, [R1, R2])
    assert pl["ships"]["H1"]["route_cycles"] == 0          # fresh pick — nothing held yet
    pl = plan.reconcile(pl, part, [R1, R2])
    assert pl["ships"]["H1"]["route_cycles"] == 1          # one profitable hold
    pl = plan.reconcile(pl, part, [R1, R2])
    assert pl["ships"]["H1"]["route_cycles"] == 2
    # the route drops out of the fresh ranking → a HELD (strike) window is not a
    # profitable hold — the consecutive count restarts
    pl = plan.reconcile(pl, part, [R2], route_strikes=2)
    assert pl["ships"]["H1"]["strikes"] == 1
    assert pl["ships"]["H1"]["route_cycles"] == 0


def test_rotation_swaps_to_the_best_unused_fresh_route_at_the_threshold():
    prev = {"ships": {"H1": {"role": "trade", "route": R1, "station": None,
                             "strikes": 0, "since": 5, "route_cycles": 3}}}
    pl = plan.reconcile(prev, _partition(traders=["LEAD", "H1"]),
                        [R1, R2], route_rotate_cycles=4)
    assert pl["ships"]["H1"]["route"] == R2                # rotated off the held lane
    assert pl["ships"]["H1"]["route_cycles"] == 0          # counter reset on the swap


def test_rotation_never_steals_and_never_idles():
    # H2 carries R2 in — rotation must not steal it (no-steal intact), and with no
    # OTHER fresh alternative H1 keeps its lane (never idle a hauler for rotation).
    prev = {"ships": {"H1": {"role": "trade", "route": R1, "station": None,
                             "strikes": 0, "since": 9, "route_cycles": 7},
                      "H2": {"role": "trade", "route": R2, "station": None,
                             "strikes": 0, "since": 2, "route_cycles": 0}}}
    pl = plan.reconcile(prev, _partition(traders=["LEAD", "H1", "H2"]),
                        [R1, R2], route_rotate_cycles=4)
    assert pl["ships"]["H1"]["route"] == R1                # kept — no alternative existed
    assert pl["ships"]["H2"]["route"] == R2                # holder undisturbed
    # the counter keeps riding above the threshold, so the swap fires the first window
    # an alternative actually appears
    assert pl["ships"]["H1"]["route_cycles"] == 8
    R3 = _route("GOLD", "E", "F")
    pl2 = plan.reconcile(pl, _partition(traders=["LEAD", "H1", "H2"]),
                         [R1, R2, R3], route_rotate_cycles=4)
    assert pl2["ships"]["H1"]["route"] == R3


def test_rotation_rests_the_vacated_lane_instead_of_reshuffling():
    # THE deploy steady state: haulers assigned in the same window advance route_cycles
    # in lockstep, so at every threshold window they ALL rotate together. The vacated
    # lane must REST this window — freeing it mid-reconcile handed the just-saturated
    # R1 straight to H2 (zero breather, both haulers churning position, recurring every
    # threshold window as a fleet-wide reshuffle).
    R3 = _route("GOLD", "E", "F")
    prev = {"ships": {"H1": {"role": "trade", "route": R1, "station": None,
                             "strikes": 0, "since": 9, "route_cycles": 3},
                      "H2": {"role": "trade", "route": R2, "station": None,
                             "strikes": 0, "since": 9, "route_cycles": 3}}}
    part = _partition(traders=["LEAD", "H1", "H2"])
    pl = plan.reconcile(prev, part, [R1, R2, R3], route_rotate_cycles=4)
    assert pl["ships"]["H1"]["route"] == R3                # rotated onto the spare lane
    assert pl["ships"]["H2"]["route"] == R2                # kept — NOT the vacated R1
    held = {a["route"]["good"] for a in pl["ships"].values() if a.get("route")}
    assert "FUEL" not in held                              # R1 rests this window
    # NEXT reconcile nobody carries R1 in, so it re-enters the pool: H2 (still over the
    # threshold) rotates onto it after exactly one breather window — and the staggered
    # pickup has desynced the two counters, breaking the lockstep for good.
    pl2 = plan.reconcile(pl, part, [R1, R2, R3], route_rotate_cycles=4)
    assert pl2["ships"]["H2"]["route"] == R1
    assert pl2["ships"]["H1"]["route"] == R3               # under threshold — undisturbed


def test_fresh_pick_never_grabs_a_lane_vacated_by_rotation_this_window():
    # The else-branch has the same hole as the alt scan: a routeless hauler processed
    # after the rotation must not re-man the lane it just vacated.
    R3 = _route("GOLD", "E", "F")
    prev = {"ships": {"H1": {"role": "trade", "route": R1, "station": None,
                             "strikes": 0, "since": 9, "route_cycles": 3}}}
    pl = plan.reconcile(prev, _partition(traders=["LEAD", "H1", "H3"]),
                        [R1, R2, R3], route_rotate_cycles=4)
    assert pl["ships"]["H1"]["route"] == R2                # best free alt at the threshold
    assert pl["ships"]["H3"]["route"] == R3                # fresh pick skips the vacated R1


def test_rotation_knob_zero_disables():
    prev = {"ships": {"H1": {"role": "trade", "route": R1, "station": None,
                             "strikes": 0, "since": 20, "route_cycles": 19}}}
    pl = plan.reconcile(prev, _partition(traders=["LEAD", "H1"]),
                        [R1, R2], route_rotate_cycles=0)
    assert pl["ships"]["H1"]["route"] == R1                # never rotated
    assert pl["ships"]["H1"]["route_cycles"] == 20


def test_rotation_tolerates_legacy_plan_state_without_the_counter():
    # A pre-2.7 plan file has no route_cycles on the assignment — the counter starts
    # from zero instead of crashing or insta-rotating (safe deploy onto live state).
    prev = {"ships": {"H1": {"role": "trade", "route": R1, "station": None,
                             "strikes": 0, "since": 40}}}
    pl = plan.reconcile(prev, _partition(traders=["LEAD", "H1"]),
                        [R1, R2], route_rotate_cycles=4)
    assert pl["ships"]["H1"]["route"] == R1
    assert pl["ships"]["H1"]["route_cycles"] == 1


# ── contract-lead strikeouts — demote a lead the contract slot keeps idling ─────────────


def test_lead_demoted_to_trade_after_two_strikeouts():
    part = _partition(traders=["LEAD", "H1"])
    # strikeout 1: the engine reported the window struck out → count it, keep the lead on
    p1 = plan.reconcile(plan.note_contract_struck(plan.reconcile({}, part, [R1, R2]), True),
                        part, [R1, R2])
    assert p1["ships"]["LEAD"]["role"] == "contract"
    assert p1["ships"]["LEAD"]["contract_strikes"] == 1
    assert "contract_struck" not in p1                     # the flag is consumed, not carried
    # strikeout 2: threshold hit → demoted to a REAL trade route with the cooldown armed
    p2 = plan.reconcile(plan.note_contract_struck(p1, True), part, [R1, R2])
    lead = p2["ships"]["LEAD"]
    assert lead["role"] == "trade" and lead["contract_cooldown"] == 4
    assert lead["route"] is not None                       # trades, not idles
    # the demotion must not STEAL a route: the lead is reconciled first, but H1 keeps the
    # route it already holds and the lead takes the next one (no position churn)
    assert p2["ships"]["H1"]["route"] == p1["ships"]["H1"]["route"] == R1
    assert lead["route"] == R2


def test_successful_contract_window_clears_the_strikeout_count():
    prev = {"ships": {"LEAD": {"role": "contract", "route": None, "station": None,
                               "strikes": 0, "since": 2,
                               "contract_strikes": 1, "contract_cooldown": 0}}}
    # success = the engine's EXPLICIT struck=False report (the seam always writes one when
    # the window completes) — a merely ABSENT flag is an errored window, covered below
    pl = plan.reconcile(plan.note_contract_struck(prev, False), _partition(traders=["LEAD"]), [R1])
    assert pl["ships"]["LEAD"]["role"] == "contract"
    assert pl["ships"]["LEAD"]["contract_strikes"] == 0


def test_errored_window_without_report_holds_the_strikeout_count():
    # The seam (fleet._contract_then_trade → plan.report_contract_window) only stamps the
    # flag when the window survives to the report — a window where _contract_loop raised
    # (API error envelope, network retries exhausted) or the process was stall-killed
    # writes NOTHING. That absent flag must HOLD the count, not clear it: those windows
    # fulfilled nothing, and treating them as successes let alternating struck/errored
    # windows ping-pong the count 1→0 forever, postponing demotion indefinitely in exactly
    # the dead-contract environment the demotion exists for.
    part = _partition(traders=["LEAD", "H1"])
    p1 = plan.reconcile(plan.note_contract_struck(plan.reconcile({}, part, [R1, R2]), True),
                        part, [R1, R2])
    assert p1["ships"]["LEAD"]["contract_strikes"] == 1
    # window 2 errored before the report → no flag on the loaded plan → count held
    p2 = plan.reconcile(p1, part, [R1, R2])
    assert p2["ships"]["LEAD"]["role"] == "contract"
    assert p2["ships"]["LEAD"]["contract_strikes"] == 1
    # window 3 struck again → threshold (2) reached across the error gap → demotion fires
    p3 = plan.reconcile(plan.note_contract_struck(p2, True), part, [R1, R2])
    assert p3["ships"]["LEAD"]["role"] == "trade"
    assert p3["ships"]["LEAD"]["contract_cooldown"] == 4


def test_cooldown_counts_down_then_repromotes_with_clean_slate():
    part = _partition(traders=["LEAD"])
    pl = {"ships": {"LEAD": {"role": "trade", "route": R1, "station": None,
                             "strikes": 0, "since": 0,
                             "contract_strikes": 2, "contract_cooldown": 4}}}
    seen = []
    for _ in range(3):
        pl = plan.reconcile(pl, part, [R1])
        seen.append((pl["ships"]["LEAD"]["role"], pl["ships"]["LEAD"]["contract_cooldown"]))
    assert seen == [("trade", 3), ("trade", 2), ("trade", 1)]
    pl = plan.reconcile(pl, part, [R1])                    # cooldown served → re-pin contract
    assert pl["ships"]["LEAD"]["role"] == "contract"
    assert pl["ships"]["LEAD"]["contract_strikes"] == 0    # fresh strikeouts needed to demote again


def test_strikeout_thresholds_are_knobs():
    part = _partition(traders=["LEAD"])
    prev = plan.note_contract_struck(
        {"ships": {"LEAD": {"role": "contract", "route": None, "station": None,
                            "strikes": 0, "since": 0,
                            "contract_strikes": 0, "contract_cooldown": 0}}},
        True)
    p1 = plan.reconcile(prev, part, [R1], contract_strikeouts=1, contract_cooldown=2)
    assert p1["ships"]["LEAD"]["role"] == "trade" and p1["ships"]["LEAD"]["contract_cooldown"] == 2
    p2 = plan.reconcile(p1, part, [R1], contract_strikeouts=1, contract_cooldown=2)
    assert p2["ships"]["LEAD"]["role"] == "trade" and p2["ships"]["LEAD"]["contract_cooldown"] == 1
    p3 = plan.reconcile(p2, part, [R1], contract_strikeouts=1, contract_cooldown=2)
    assert p3["ships"]["LEAD"]["role"] == "contract"


def test_legacy_plan_state_counts_strikeouts_from_zero():
    # A pre-2.3.0 plan file (or a fresh one after clear()/reset) has NO contract keys on the
    # lead — the counter must start from zero instead of crashing or mis-demoting, so the
    # feature deploys onto a live agent's existing state file safely.
    prev = plan.note_contract_struck(
        {"ships": {"LEAD": {"role": "contract", "route": None, "station": None,
                            "strikes": 0, "since": 7}}}, True)
    pl = plan.reconcile(prev, _partition(traders=["LEAD"]), [R1])
    assert pl["ships"]["LEAD"]["role"] == "contract"       # 1 strike < threshold — still on
    assert pl["ships"]["LEAD"]["contract_strikes"] == 1
    # a missing plan entirely (first window ever / file wiped): the flag can't be attributed
    # to THIS lead's contract duty (the role guard), so it's dropped — conservative: a
    # bootstrap window can't mis-demote a fresh lead, at worst demotion waits one window
    p0 = plan.reconcile(plan.note_contract_struck(None, True), _partition(traders=["LEAD"]), [R1])
    assert p0["ships"]["LEAD"]["contract_strikes"] == 0


def test_note_contract_struck_is_copy_on_write():
    pl = {"ships": {}}
    marked = plan.note_contract_struck(pl, True)
    assert marked["contract_struck"] is True
    assert "contract_struck" not in pl                     # caller's dict untouched


# ── unclaimed_rank — where the in-window trade fallback slots in ────────────────────────


def test_unclaimed_rank_skips_ranks_haulers_actually_hold():
    R3 = _route("GOLD", "E", "F")
    # H1 KEPT a route that slid to rank 1 (hysteresis) — the count of routed ships (1)
    # would name H1's own rank; the fallback must slot into rank 0 instead.
    ships = {"LEAD": {"role": "contract", "route": None},
             "H1": {"role": "trade", "route": R2}}
    assert plan.unclaimed_rank(ships, [R1, R2, R3]) == 0
    # holding rank 0 pushes the fallback to rank 1
    ships["H1"]["route"] = R1
    assert plan.unclaimed_rank(ships, [R1, R2, R3]) == 1


def test_unclaimed_rank_when_every_route_is_held_or_none_ranked():
    ships = {"H1": {"role": "trade", "route": R1}, "H2": {"role": "trade", "route": R2}}
    # every fresh route held → past the end (the trade loop clamps to the last rank)
    assert plan.unclaimed_rank(ships, [R1, R2]) == 2
    assert plan.unclaimed_rank({}, []) == 0                # no plan / no routes → best rank
    # a HELD stale route (not in the fresh ranking) claims nothing
    assert plan.unclaimed_rank({"H1": {"role": "trade", "route": R2}}, [R1]) == 0


def test_active_route_tie_breaks_by_rank_not_by_the_demoted_lead():
    # A demoted lead (reconciled FIRST) trades R2 while H1 holds top-ranked R1 — a 1-1
    # count tie. Insertion order would crown the lead's worse route and flip both probes
    # onto its endpoints for the whole cooldown; rank must win the tie instead.
    part = _partition(traders=["LEAD", "H1"], probes=["P1", "P2"])
    p1 = plan.reconcile(plan.note_contract_struck(plan.reconcile({}, part, [R1, R2]), True),
                        part, [R1, R2])
    p2 = plan.reconcile(plan.note_contract_struck(p1, True), part, [R1, R2])
    assert p2["ships"]["LEAD"]["role"] == "trade" and p2["ships"]["LEAD"]["route"] == R2
    assert p2["ships"]["H1"]["route"] == R1
    assert p2["active"] == R1                              # rank breaks the 1-1 tie
    stations = {p2["ships"]["P1"]["station"], p2["ships"]["P2"]["station"]}
    assert stations == {R1["buy_at"], R1["sell_at"]}
