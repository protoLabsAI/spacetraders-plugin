"""Trade-route ranking + saturation guard (analysis.py).

Pure (no imports), tests host-free (``import analysis``). Covers the supply-chain ranking
(margin × tradeVolume, export→import over exchange) and the saturation guard that skips
importers already glutted — the mechanism the sink_supply_cutoff knob drives.
"""

import analysis


def _mkt(wp, goods):
    return {"waypointSymbol": wp, "tradeGoods": goods}


def _good(symbol, gtype, *, purchase=None, sell=None, vol=10, supply="MODERATE"):
    return {"symbol": symbol, "type": gtype, "purchasePrice": purchase,
            "sellPrice": sell, "tradeVolume": vol, "supply": supply}


def test_export_to_import_route_is_found_and_scored():
    markets = [
        _mkt("A", [_good("IRON_ORE", "EXPORT", purchase=10, vol=60)]),
        _mkt("B", [_good("IRON_ORE", "IMPORT", sell=50, supply="SCARCE")]),
    ]
    best = analysis.best_route(markets, min_margin=1)
    assert best["good"] == "IRON_ORE"
    assert best["buy_at"] == "A" and best["sell_at"] == "B"
    assert best["profit_per_unit"] == 40
    assert best["score"] == 40 * 60   # margin × buy-leg tradeVolume


def test_throughput_beats_raw_spread():
    # A 10-margin route moving 1000 units must outrank a 50-margin route capped at 5.
    markets = [
        _mkt("X", [_good("FUEL", "EXPORT", purchase=90, vol=1000),
                   _good("GOLD", "EXPORT", purchase=10, vol=5)]),
        _mkt("Y", [_good("FUEL", "IMPORT", sell=100, supply="SCARCE"),
                   _good("GOLD", "IMPORT", sell=60, supply="SCARCE")]),
    ]
    ranked = analysis.rank_routes(markets, min_margin=1)
    assert ranked[0]["good"] == "FUEL"   # 10×1000 = 10000 > 50×5 = 250


def test_min_margin_filters_thin_routes():
    markets = [
        _mkt("A", [_good("SILICON", "EXPORT", purchase=48, vol=20)]),
        _mkt("B", [_good("SILICON", "IMPORT", sell=50, supply="LIMITED")]),
    ]
    assert analysis.best_route(markets, min_margin=30) == {}   # 2 cr/unit < floor
    assert analysis.best_route(markets, min_margin=1)["good"] == "SILICON"


def test_saturation_guard_skips_glutted_importers():
    # The only importer is already ABUNDANT (glutted) → no sellable sink → no route.
    markets = [
        _mkt("A", [_good("COPPER", "EXPORT", purchase=10, vol=30)]),
        _mkt("B", [_good("COPPER", "IMPORT", sell=80, supply="ABUNDANT")]),
    ]
    assert analysis.best_route(markets, min_margin=1, sink_supply_cutoff="ABUNDANT") == {}


def test_saturation_cutoff_is_tunable():
    markets = [
        _mkt("A", [_good("COPPER", "EXPORT", purchase=10, vol=30)]),
        _mkt("B", [_good("COPPER", "IMPORT", sell=80, supply="HIGH")]),
    ]
    # Default cutoff (ABUNDANT) keeps a HIGH sink; tightening to HIGH skips it.
    assert analysis.best_route(markets, min_margin=1, sink_supply_cutoff="ABUNDANT")["good"] == "COPPER"
    assert analysis.best_route(markets, min_margin=1, sink_supply_cutoff="HIGH") == {}


def test_exchange_is_fallback_only():
    # No export→import pair exists, so a cross-market EXCHANGE spread is used as last resort.
    markets = [
        _mkt("A", [_good("ANTIMATTER", "EXCHANGE", purchase=100, sell=90, vol=10)]),
        _mkt("B", [_good("ANTIMATTER", "EXCHANGE", purchase=160, sell=150, vol=10)]),
    ]
    best = analysis.best_route(markets, min_margin=1)
    assert best["kind"] == "exchange"
    assert best["buy_at"] == "A" and best["sell_at"] == "B"


def test_empty_markets_return_empty():
    assert analysis.best_route([]) == {}
    assert analysis.rank_routes([]) == []


def test_route_carries_sink_price_and_volume_for_confirmed_dispatch():
    # PR2: a route carries absolute buy/sell prices + the SINK's tradeVolume, so the engine can
    # confirm a sink (won't buy blind) and size a delivery against the IMPORTER's volume.
    markets = [
        _mkt("EXP", [_good("FUEL", "EXPORT", purchase=100, sell=90, vol=60, supply="ABUNDANT")]),
        _mkt("IMP", [_good("FUEL", "IMPORT", purchase=210, sell=200, vol=12, supply="SCARCE")]),
    ]
    r = analysis.best_route(markets, min_margin=1)
    assert r["buy_at"] == "EXP" and r["sell_at"] == "IMP"
    assert r["buy_price"] == 100 and r["sell_price"] == 200
    assert r["profit_per_unit"] == 100
    assert r["sink_volume"] == 12          # the IMPORTER's tradeVolume, not the exporter's 60
    assert r["volume"] == 60               # buy-leg volume still carried (for scoring)


def test_exchange_route_also_carries_prices():
    # Distinct volumes per waypoint so sink_volume must be the SELL (sink) leg, not the buy leg.
    markets = [
        _mkt("A", [_good("ANTIMATTER", "EXCHANGE", purchase=100, sell=90, vol=10)]),
        _mkt("B", [_good("ANTIMATTER", "EXCHANGE", purchase=160, sell=150, vol=7)]),
    ]
    r = analysis.best_route(markets, min_margin=1)   # buy A (100) → sell B (150)
    assert r["kind"] == "exchange"
    assert r["buy_price"] == 100 and r["sell_price"] == 150
    assert r["sink_volume"] == 7      # the SINK (sell_wp=B) tradeVolume, not buy_wp=A's 10
    assert r["volume"] == 10          # buy-leg volume (A) still carried for scoring


# ── time-aware lane scoring (v2.7) ─────────────────────────────────────────────────────────


def test_time_aware_scoring_prefers_the_near_lane_over_a_fatter_far_one():
    # Time-blind, IRON wins (50×80=4000 > 40×60=2400); but its sink is 400 units out
    # while FUEL's is 10 — priced per second of ship time, the near lane compounds
    # faster and must outrank the fat-but-far one.
    markets = [
        _mkt("NEAR-EXP", [_good("FUEL", "EXPORT", purchase=10, vol=60)]),
        _mkt("NEAR-IMP", [_good("FUEL", "IMPORT", sell=50, supply="SCARCE")]),
        _mkt("FAR-EXP", [_good("IRON", "EXPORT", purchase=10, vol=80)]),
        _mkt("FAR-IMP", [_good("IRON", "IMPORT", sell=60, supply="SCARCE")]),
    ]
    coords = {"NEAR-EXP": (0, 0), "NEAR-IMP": (0, 10),
              "FAR-EXP": (0, 0), "FAR-IMP": (0, 400)}
    assert analysis.rank_routes(markets, min_margin=1)[0]["good"] == "IRON"
    assert analysis.rank_routes(markets, min_margin=1, coords=coords)[0]["good"] == "FUEL"


def test_time_blind_fallback_only_when_the_whole_ranking_is_time_blind():
    markets = [
        _mkt("A", [_good("IRON_ORE", "EXPORT", purchase=10, vol=60)]),
        _mkt("B", [_good("IRON_ORE", "IMPORT", sell=50, supply="SCARCE")]),
    ]
    # no coords at all → the exact pre-v2.7 score (margin × buy-leg volume)
    assert analysis.rank_routes(markets, min_margin=1)[0]["score"] == 40 * 60
    # WITH a map, an unmapped endpoint gets the pessimistic penalty-DISTANCE score, not
    # the raw base: raw margin × volume is credits/VISIT while mapped routes score
    # credits/SECOND, and mixing the units let any coord-unknown lane structurally
    # dominate every mapped one (see test_unmapped_route_cannot_dominate below).
    partial = analysis.rank_routes(markets, min_margin=1, coords={"A": (0, 0)})[0]
    d = analysis._UNMAPPED_DIST
    expected = ((40 * 60 - d * analysis._FUEL_CR_PER_DIST)
                / (d * 25.0 / analysis._NOMINAL_SPEED
                   + analysis._ROUTE_STOPS * analysis._STOP_OVERHEAD_S))
    assert abs(partial["score"] - expected) < 1e-9
    # …and it never errors: the route stays ranked, just at unknown-distance pessimism.
    assert partial["good"] == "IRON_ORE"


def test_unmapped_route_cannot_dominate_a_mapped_ranking():
    # The mixed-scale inversion: a mediocre lane recorded via an unmapped (e.g. page-2)
    # market — 15 margin × 10 vol = 150 cr/visit — must NOT outrank a mapped lane worth
    # 2400 cr/visit whose endpoints are 10 units apart. With the raw-base fallback the
    # unmapped lane scored 150 against the mapped lane's ~62 cr/SECOND and took the top
    # slot (and the haulers); commensurable scoring keeps the real winner on top.
    markets = [
        _mkt("A1", [_good("FUEL", "EXPORT", purchase=10, vol=60)]),
        _mkt("B1", [_good("FUEL", "IMPORT", sell=50, supply="SCARCE")]),
        _mkt("P2-EXP", [_good("IRON", "EXPORT", purchase=10, vol=10)]),
        _mkt("P2-IMP", [_good("IRON", "IMPORT", sell=25, supply="SCARCE")]),
    ]
    coords = {"A1": (0, 0), "B1": (0, 10)}       # the IRON endpoints are unmapped
    ranked = analysis.rank_routes(markets, min_margin=1, coords=coords)
    assert [r["good"] for r in ranked] == ["FUEL", "IRON"]


def test_exchange_fallback_is_time_aware_too():
    # Two identical sinks for the same exchange spread — the nearer one must rank first.
    markets = [
        _mkt("A", [_good("ANTIMATTER", "EXCHANGE", purchase=100, sell=90, vol=10)]),
        _mkt("B", [_good("ANTIMATTER", "EXCHANGE", purchase=160, sell=150, vol=10)]),
        _mkt("C", [_good("ANTIMATTER", "EXCHANGE", purchase=160, sell=150, vol=10)]),
    ]
    coords = {"A": (0, 0), "B": (0, 10), "C": (0, 1000)}
    top = analysis.rank_routes(markets, min_margin=1, coords=coords)[0]
    assert (top["buy_at"], top["sell_at"]) == ("A", "B")


# ── contract ride-along picker (v2.7) ──────────────────────────────────────────────────────


def test_ride_along_picks_the_best_margin_export_the_delivery_stop_imports():
    origin = [_good("FUEL", "EXPORT", purchase=100),
              _good("TOOLS", "EXPORT", purchase=50),
              _good("GOLD", "IMPORT", sell=900)]          # an IMPORT here is not a buy
    markets = [_mkt("DELIV", [_good("FUEL", "IMPORT", sell=130),
                              _good("TOOLS", "IMPORT", sell=120)])]
    pick = analysis.ride_along_pick(origin, markets, "DELIV", min_margin=1)
    assert pick["good"] == "TOOLS" and pick["sell_at"] == "DELIV"
    assert pick["margin"] == 70                            # 120−50 beats FUEL's 30


def test_ride_along_respects_min_margin_and_excludes_the_contract_good():
    origin = [_good("FUEL", "EXPORT", purchase=100), _good("TOOLS", "EXPORT", purchase=50)]
    markets = [_mkt("DELIV", [_good("FUEL", "IMPORT", sell=130),
                              _good("TOOLS", "IMPORT", sell=120)])]
    # the min_margin knob gates it exactly like a route
    assert analysis.ride_along_pick(origin, markets, "DELIV", min_margin=100) is None
    # the contract good itself must never ride along (it would over-deliver)
    pick = analysis.ride_along_pick(origin, markets, "DELIV", min_margin=1, exclude="TOOLS")
    assert pick["good"] == "FUEL"


def test_ride_along_nearby_sink_needs_proven_coords_within_the_detour_cap():
    origin = [_good("TOOLS", "EXPORT", purchase=50)]
    markets = [_mkt("NEARBY", [_good("TOOLS", "IMPORT", sell=120)])]
    coords = {"DELIV": (0, 0), "NEARBY": (0, 30)}
    pick = analysis.ride_along_pick(origin, markets, "DELIV", min_margin=1, coords=coords)
    assert pick["good"] == "TOOLS" and pick["sell_at"] == "NEARBY"
    # beyond the detour cap → not a sink; unmapped → can't PROVE it's nearby → not a sink
    far = {"DELIV": (0, 0), "NEARBY": (0, 500)}
    assert analysis.ride_along_pick(origin, markets, "DELIV", min_margin=1, coords=far) is None
    assert analysis.ride_along_pick(origin, markets, "DELIV", min_margin=1) is None


def test_ride_along_none_when_nothing_overlaps():
    origin = [_good("FUEL", "EXPORT", purchase=100)]
    markets = [_mkt("DELIV", [_good("TOOLS", "IMPORT", sell=120)])]
    assert analysis.ride_along_pick(origin, markets, "DELIV", min_margin=1) is None
    assert analysis.ride_along_pick([], [], "DELIV") is None


# ── working-capital sizing (affordable_units) ──────────────────────────────────────────────


def test_affordable_units_caps_high_value_buy_to_cash_fraction():
    # The ASSAULT_RIFLES crash: a full 40-hold of an ~2800/unit good against 109k credits is
    # ~78k — nearly the whole treasury. At max_spend_frac=0.5 the buy is capped to what 54,500
    # buys (19 units), not the cargo room.
    assert analysis.affordable_units(109_000, 2800, room=40, vol_cap=40, max_spend_frac=0.5) == 19


def test_affordable_units_room_and_volcap_still_bind():
    # Cheap good, plenty of cash → the cargo room / saturation cap are the binding limits.
    assert analysis.affordable_units(200_000, 100, room=40, vol_cap=28, max_spend_frac=0.5) == 28
    assert analysis.affordable_units(200_000, 100, room=10, vol_cap=28, max_spend_frac=0.5) == 10


def test_affordable_units_small_buy_at_low_credits_no_deadlock():
    # Underwater (36k) on a cheap good: still buys SOMETHING (no hard floor → no deadlock).
    # 0.5 × 36k = 18k → 18000 // 556 = 32, capped by room/vol.
    assert analysis.affordable_units(36_000, 556, room=40, vol_cap=40, max_spend_frac=0.5) == 32


def test_affordable_units_zero_when_cant_afford_one_unit():
    # One unit costs more than the per-trade budget → buy nothing (caller skips, holds cash).
    assert analysis.affordable_units(50_000, 30_000, room=40, vol_cap=40, max_spend_frac=0.5) == 0


def test_affordable_units_frac_one_disables_cash_cap():
    # max_spend_frac >= 1 → cash cap off; only room/vol_cap bind (legacy behaviour).
    assert analysis.affordable_units(10_000, 2800, room=40, vol_cap=40, max_spend_frac=1.0) == 40


def test_affordable_units_unknown_price_falls_back_to_size_caps():
    assert analysis.affordable_units(100_000, None, room=40, vol_cap=28, max_spend_frac=0.5) == 28
    assert analysis.affordable_units(100_000, 0, room=5, vol_cap=28, max_spend_frac=0.5) == 5
