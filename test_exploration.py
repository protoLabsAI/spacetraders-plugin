"""exploration.py pure helpers — host-free (like roles/analysis/watches)."""

from __future__ import annotations

import exploration as X


def _wp(symbol, x=0, y=0, traits=None, chart=None):
    w = {"symbol": symbol, "x": x, "y": y,
         "traits": [{"symbol": t} for t in (traits or [])]}
    if chart:
        w["chart"] = chart
    return w


# ── uncharted detection ─────────────────────────────────────────────────────────────

def test_uncharted_marker_and_empty_traits_count():
    assert X.is_uncharted(_wp("A", traits=["UNCHARTED"])) is True
    assert X.is_uncharted(_wp("B")) is True


def test_charted_or_traited_waypoints_are_skipped():
    assert X.is_uncharted(_wp("C", traits=["MARKETPLACE"])) is False
    assert X.is_uncharted(_wp("D", traits=["UNCHARTED"], chart={"submittedBy": "X"})) is False


def test_uncharted_filters_a_system():
    wps = [_wp("A", traits=["UNCHARTED"]), _wp("B", traits=["MARKETPLACE"]), _wp("C")]
    assert [w["symbol"] for w in X.uncharted(wps)] == ["A", "C"]


# ── sweep ordering ──────────────────────────────────────────────────────────────────

def test_sweep_is_nearest_neighbor_from_origin():
    origin = _wp("HOME", 0, 0)
    targets = [_wp("FAR", 100, 0), _wp("NEAR", 1, 0), _wp("MID", 10, 0)]
    assert [w["symbol"] for w in X.sweep_order(origin, targets)] == ["NEAR", "MID", "FAR"]


def test_sweep_chains_from_each_stop_not_origin():
    # After hopping to (10,0), (12,0) is closer than (5,5) — greedy chains position.
    origin = _wp("HOME", 0, 0)
    targets = [_wp("A", 10, 0), _wp("B", 12, 0), _wp("C", 5, 5)]
    order = [w["symbol"] for w in X.sweep_order(origin, targets)]
    assert order.index("B") == order.index("A") + 1


def test_sweep_handles_empty():
    assert X.sweep_order(_wp("HOME"), []) == []


# ── charted-by count ────────────────────────────────────────────────────────────────

def test_charted_by_counts_only_our_charts():
    wps = [_wp("A", chart={"submittedBy": "PROTO"}),
           _wp("B", chart={"submittedBy": "RIVAL"}),
           _wp("C")]
    assert X.charted_by(wps, "PROTO") == 1
    assert X.charted_by(wps, "proto") == 1   # case-insensitive
    assert X.charted_by(wps, "") == 0        # no agent → never counts


# ── construction gaps ───────────────────────────────────────────────────────────────

def test_construction_gaps_lists_only_shortfalls():
    site = {"materials": [
        {"tradeSymbol": "FAB_MATS", "required": 4000, "fulfilled": 1200},
        {"tradeSymbol": "ADVANCED_CIRCUITRY", "required": 1000, "fulfilled": 1000},
    ]}
    gaps = X.construction_gaps(site)
    assert gaps == [{"good": "FAB_MATS", "required": 4000, "fulfilled": 1200, "missing": 2800}]


def test_construction_gaps_handles_missing_site():
    assert X.construction_gaps({}) == []
    assert X.construction_gaps(None) == []


# ── campaign brief ──────────────────────────────────────────────────────────────────

def test_campaign_brief_is_a_bounded_checklist():
    brief = X.campaign_brief("X1-TEST", [_wp("X1-A"), _wp("X1-B")], probe="P-1")
    assert "X1-A → X1-B" in brief and "P-1" in brief
    assert "report" in brief.lower() and "do not trade" in brief.lower()


# ── v2.5 capital deployment: gate detection + spend budget ─────────────────────────

def test_gate_under_construction_finds_the_building_gate():
    wps = [{"symbol": "X1-FX92-A1", "type": "JUMP_GATE", "isUnderConstruction": False},
           {"symbol": "X1-FX92-I59", "type": "JUMP_GATE", "isUnderConstruction": True}]
    assert X.gate_under_construction(wps) == "X1-FX92-I59"


def test_gate_under_construction_none_when_complete_or_absent():
    assert X.gate_under_construction(
        [{"symbol": "A", "type": "JUMP_GATE", "isUnderConstruction": False}]) is None
    assert X.gate_under_construction([]) is None
    assert X.gate_under_construction(None) is None


def test_gate_spend_budget_zero_below_gate_buffer():
    # Gate supply is a SURPLUS behavior — under the buffer the treasury stays working capital.
    assert X.gate_spend_budget(900_000, 25_000, 600_000, 0.5, 1_000_000) == 0


def test_gate_spend_budget_respects_both_floors():
    # floor = max(reserve 25k, buy_buffer/2 = 300k) → spend caps at min(cr-300k, frac×cr).
    assert X.gate_spend_budget(1_050_000, 25_000, 600_000, 0.5, 1_000_000) == 525_000
    assert X.gate_spend_budget(1_200_000, 25_000, 600_000, 1.0, 1_000_000) == 900_000
    # a huge reserve_floor takes over when it's the bigger cushion
    assert X.gate_spend_budget(1_200_000, 1_000_000, 600_000, 1.0, 1_000_000) == 200_000


def test_gate_spend_budget_missing_frac_knob_disables_that_cap():
    # None = the knob-missing convention _buy uses (disables the frac cap, NOT a 0.0 value).
    assert X.gate_spend_budget(1_200_000, 25_000, 600_000, None, 1_000_000) == 900_000


def test_gate_spend_budget_never_negative():
    assert X.gate_spend_budget(1_000_000, 25_000, 2_500_000, 1.0, 1_000_000) == 0


def test_market_sources_reads_export_and_exchange_from_the_cached_map():
    # The gate job's FREE source lookup: the probes' recorded market visits already
    # know who sells a good — EXPORT/EXCHANGE rows are buy-side, IMPORT is the
    # marked-up side of the spread (never fund construction at it).
    pm = [{"waypointSymbol": "X1-A", "tradeGoods": [{"symbol": "FAB_MATS", "type": "EXPORT"}]},
          {"waypointSymbol": "X1-B", "tradeGoods": [{"symbol": "FAB_MATS", "type": "IMPORT"}]},
          {"waypointSymbol": "X1-C", "tradeGoods": [{"symbol": "FAB_MATS", "type": "EXCHANGE"},
                                                    {"symbol": "FUEL", "type": "EXPORT"}]}]
    assert X.market_sources(pm, "FAB_MATS") == ["X1-A", "X1-C"]
    assert X.market_sources(pm, "fab_mats") == ["X1-A", "X1-C"]   # symbol case-normalized


def test_market_sources_blind_map_is_empty_not_wrong():
    # No cached rows (or rows without the type field — the pre-migration schema) must
    # return [], sending the caller to the live sweep — never a false "no seller".
    assert X.market_sources([], "FAB_MATS") == []
    assert X.market_sources(None, "FAB_MATS") == []
    assert X.market_sources(
        [{"waypointSymbol": "X1-A", "tradeGoods": [{"symbol": "FAB_MATS", "type": None}]}],
        "FAB_MATS") == []
