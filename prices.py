"""Market price memory — durable, instance-scoped observations for route planning.

A market only shows live prices while a ship is parked there, while supply-chain
routing needs observations from several markets at once. Every observation therefore
lives in this plugin's host-owned store and ages out naturally.

SQLite connections are deliberately per-call. The fleet engine records from worker
threads, so sharing one module-global connection recreates the FTS race fixed in
protoAgent #1500. An in-process lock queues writes; SQLite's busy timeout covers any
cross-process contention.
"""

from __future__ import annotations

import os
import sqlite3
import threading
import time
from pathlib import Path

_WRITE_LOCK = threading.RLock()


def _store_dir() -> Path:
    # Lazy so the plugin's pure-domain modules remain importable in host-free tests.
    from graph import sdk

    return sdk.plugin_store(plugin_id="spacetraders")


def _legacy_db_paths() -> tuple[Path, ...]:
    """Locations used before protoAgent v0.148's plugin-store seam."""
    return (
        Path("/sandbox/spacetraders/prices.db"),
        Path.home() / ".protoagent" / "spacetraders" / "prices.db",
        Path.home() / ".protoagent" / "spacetraders-prices.db",
    )


def _migrate_legacy(target: Path) -> None:
    """Copy the first legacy database once, never replacing new-store state.

    SQLite's backup API includes committed WAL pages and produces a valid standalone
    database. The temporary file is replaced into place only after backup succeeds.
    """
    if target.exists():
        return
    source = next((path for path in _legacy_db_paths() if path.is_file()), None)
    if source is None:
        return
    temporary = target.with_name(f".{target.name}.{os.getpid()}.{threading.get_ident()}.migrating")
    try:
        with sqlite3.connect(source) as legacy, sqlite3.connect(temporary) as migrated:
            legacy.backup(migrated)
        if not target.exists():
            temporary.replace(target)
    except sqlite3.Error:
        # A damaged legacy cache must not prevent a fresh store from rebuilding.
        return
    finally:
        temporary.unlink(missing_ok=True)


def _db_path() -> Path:
    target = _store_dir() / "prices.db"
    _migrate_legacy(target)
    return target


def _connect() -> sqlite3.Connection:
    db = sqlite3.connect(_db_path())
    # The WAL transition itself takes locks, so arm the wait before requesting it.
    db.execute("PRAGMA busy_timeout=5000")
    db.execute("PRAGMA journal_mode=WAL")
    with _WRITE_LOCK:
        # Older schema stored only buy/sell. Observations are ephemeral, so rebuild
        # rather than guessing values for the newer supply-chain fields.
        cols = {row[1] for row in db.execute("PRAGMA table_info(prices)").fetchall()}
        if cols and "type" not in cols:
            db.execute("DROP TABLE prices")
        db.execute(
            "CREATE TABLE IF NOT EXISTS prices ("
            "waypoint TEXT, good TEXT, system TEXT, type TEXT, supply TEXT, "
            "volume INTEGER, buy INTEGER, sell INTEGER, ts REAL, "
            "PRIMARY KEY (waypoint, good))"
        )
        db.commit()
    return db


def record_market(system: str, waypoint: str, trade_goods: list) -> None:
    """Persist a market's live prices (call whenever a ship reads a market)."""
    if not trade_goods:
        return
    try:
        with _WRITE_LOCK:
            db = _connect()
            try:
                now = time.time()
                for good in trade_goods:
                    buy, sell = good.get("purchasePrice"), good.get("sellPrice")
                    if buy is None or sell is None:
                        continue
                    db.execute(
                        "INSERT OR REPLACE INTO prices VALUES (?,?,?,?,?,?,?,?,?)",
                        (
                            waypoint,
                            good["symbol"],
                            system,
                            good.get("type"),
                            good.get("supply"),
                            good.get("tradeVolume"),
                            buy,
                            sell,
                            now,
                        ),
                    )
                db.commit()
            finally:
                db.close()
    except Exception:  # noqa: BLE001 — price memory is best-effort
        pass


def price_map(system: str, max_age: float = 3600.0) -> list[dict]:
    """Latest recorded markets for ``system``, shaped as ``best_route`` input."""
    try:
        db = _connect()
        try:
            cutoff = time.time() - max_age
            rows = db.execute(
                "SELECT waypoint, good, type, supply, volume, buy, sell "
                "FROM prices WHERE system=? AND ts>=?",
                (system, cutoff),
            ).fetchall()
        finally:
            db.close()
    except Exception:  # noqa: BLE001 — price memory is best-effort
        return []
    by_waypoint: dict[str, list] = {}
    for waypoint, good, good_type, supply, volume, buy, sell in rows:
        by_waypoint.setdefault(waypoint, []).append(
            {
                "symbol": good,
                "type": good_type,
                "supply": supply,
                "tradeVolume": volume,
                "purchasePrice": buy,
                "sellPrice": sell,
            }
        )
    return [{"waypointSymbol": waypoint, "tradeGoods": goods} for waypoint, goods in by_waypoint.items()]


def stats(system: str) -> dict:
    """How much the price map has learned (for the dashboard / supervision)."""
    try:
        db = _connect()
        try:
            markets = db.execute(
                "SELECT COUNT(DISTINCT waypoint) FROM prices WHERE system=?", (system,)
            ).fetchone()[0]
            observations = db.execute("SELECT COUNT(*) FROM prices WHERE system=?", (system,)).fetchone()[0]
        finally:
            db.close()
        return {"markets": markets, "observations": observations}
    except Exception:  # noqa: BLE001 — price memory is best-effort
        return {"markets": 0, "observations": 0}


def prune(keep_system: str | None = None, max_age: float = 86_400.0) -> int:
    """Drop other systems and observations older than ``max_age``; return rows removed."""
    try:
        with _WRITE_LOCK:
            db = _connect()
            try:
                before = db.execute("SELECT COUNT(*) FROM prices").fetchone()[0]
                cutoff = time.time() - max_age
                if keep_system:
                    db.execute("DELETE FROM prices WHERE system != ? OR ts < ?", (keep_system, cutoff))
                else:
                    db.execute("DELETE FROM prices WHERE ts < ?", (cutoff,))
                db.commit()
                after = db.execute("SELECT COUNT(*) FROM prices").fetchone()[0]
                return before - after
            finally:
                db.close()
    except Exception:  # noqa: BLE001 — price memory is best-effort
        return 0
