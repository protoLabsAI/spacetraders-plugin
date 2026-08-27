"""Persistence contracts for the instance-scoped market price store."""

from __future__ import annotations

import sqlite3
import sys
from concurrent.futures import ThreadPoolExecutor
from types import ModuleType

import prices


def _good(symbol: str, price: int = 10) -> dict:
    return {
        "symbol": symbol,
        "type": "EXPORT",
        "supply": "ABUNDANT",
        "tradeVolume": 50,
        "purchasePrice": price,
        "sellPrice": price + 5,
    }


def test_store_uses_the_host_sdk(monkeypatch, tmp_path):
    seen = []

    class FakeSdk:
        @staticmethod
        def plugin_store(*, plugin_id):
            seen.append(plugin_id)
            return tmp_path

    graph = ModuleType("graph")
    graph.sdk = FakeSdk
    monkeypatch.setitem(sys.modules, "graph", graph)
    assert prices._store_dir() == tmp_path
    assert seen == ["spacetraders"]


def test_legacy_database_is_copied_once_without_overwriting_new_state(monkeypatch, tmp_path):
    old = tmp_path / "old" / "prices.db"
    old.parent.mkdir()
    new = tmp_path / "new"
    new.mkdir()
    monkeypatch.setattr(prices, "_legacy_db_paths", lambda: (old,))

    monkeypatch.setattr(prices.time, "time", lambda: 100.0)
    monkeypatch.setattr(prices, "_store_dir", lambda: old.parent)
    prices.record_market("X1", "OLD", [_good("FUEL")])

    monkeypatch.setattr(prices, "_store_dir", lambda: new)
    assert prices.stats("X1") == {"markets": 1, "observations": 1}

    monkeypatch.setattr(prices, "_store_dir", lambda: old.parent)
    prices.record_market("X1", "LATE-LEGACY", [_good("FOOD")])
    monkeypatch.setattr(prices, "_store_dir", lambda: new)
    assert prices.stats("X1") == {"markets": 1, "observations": 1}

    prices.record_market("X1", "NEW", [_good("ORE")])
    prices.record_market("X1", "OLD", [_good("FUEL", 99)])
    assert prices.stats("X1") == {"markets": 2, "observations": 2}


def test_concurrent_writers_do_not_drop_observations(monkeypatch, tmp_path):
    store = tmp_path / "store"
    store.mkdir()
    monkeypatch.setattr(prices, "_store_dir", lambda: store)
    monkeypatch.setattr(prices, "_legacy_db_paths", lambda: ())

    def record(index: int) -> None:
        prices.record_market("X1", f"WP-{index}", [_good(f"GOOD-{index}")])

    with ThreadPoolExecutor(max_workers=8) as pool:
        list(pool.map(record, range(80)))

    assert prices.stats("X1") == {"markets": 80, "observations": 80}
    with sqlite3.connect(store / "prices.db") as db:
        assert db.execute("PRAGMA journal_mode").fetchone()[0] == "wal"


def test_corrupt_legacy_cache_does_not_block_a_fresh_store(monkeypatch, tmp_path):
    legacy = tmp_path / "legacy.db"
    legacy.write_bytes(b"not sqlite")
    store = tmp_path / "store"
    store.mkdir()
    monkeypatch.setattr(prices, "_store_dir", lambda: store)
    monkeypatch.setattr(prices, "_legacy_db_paths", lambda: (legacy,))

    prices.record_market("X1", "FRESH", [_good("FUEL")])

    assert prices.stats("X1") == {"markets": 1, "observations": 1}
