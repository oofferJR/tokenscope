"""Multi-token continuous logger + storage management.

Built for a near-full disk: storage safety is the first-class concern, not an
afterthought. Every write is gated by TWO independent limits — a hard DB-size cap
AND a disk-free floor — and the loop hard-stops the instant either trips. Live
metrics (bytes, write-rate, ETA-to-cap) are always visible, and purge is one call.

Store = SQLite (compact, queryable, single file you can delete in one rm). Trades
dedupe on tx; prices are periodic snapshots. Optional parquet+zstd export crunches
the data ~5-10x smaller if you want to keep a slice before purging.
"""
from __future__ import annotations

import shutil
import sqlite3
import time
from dataclasses import dataclass
from pathlib import Path

GB = 1_000_000_000


class LogStore:
    def __init__(self, path: str = "data/log.db"):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._connect()
        self._init()

    def _connect(self):
        self.db = sqlite3.connect(str(self.path), timeout=10)
        # INCREMENTAL auto_vacuum lets enforce_retention reclaim pages IN PLACE (no
        # scratch file) — safe on a near-full disk where full VACUUM can't run.
        # Must be set before first table creation on a fresh db to take effect.
        self.db.execute("PRAGMA auto_vacuum=INCREMENTAL")
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute("PRAGMA synchronous=NORMAL")
        # so a second logger on the same db waits instead of instantly erroring
        self.db.execute("PRAGMA busy_timeout=5000")

    def _init(self):
        self.db.executescript("""
        CREATE TABLE IF NOT EXISTS trades(
          tx TEXT PRIMARY KEY, token TEXT, ts INTEGER, side TEXT,
          price REAL, volume_usd REAL, wallet TEXT, pool TEXT DEFAULT '');
        CREATE INDEX IF NOT EXISTS i_trades_tok_ts ON trades(token, ts);
        CREATE TABLE IF NOT EXISTS prices(
          token TEXT, ts INTEGER, price REAL, liquidity REAL, vol24h REAL,
          PRIMARY KEY(token, ts));
        CREATE TABLE IF NOT EXISTS tokens(
          token TEXT PRIMARY KEY, symbol TEXT, chain TEXT, added INTEGER);
        """)
        # migrate older DBs (trades table predates the `pool` column) BEFORE the
        # pool index — else CREATE INDEX on a missing column raises OperationalError.
        cols = [r[1] for r in self.db.execute("PRAGMA table_info(trades)").fetchall()]
        if "pool" not in cols:
            self.db.execute("ALTER TABLE trades ADD COLUMN pool TEXT DEFAULT ''")
        self.db.execute("CREATE INDEX IF NOT EXISTS i_trades_pool_ts ON trades(pool, ts)")
        self.db.commit()

    def add_token(self, token, symbol, chain, ts):
        self.db.execute("INSERT OR IGNORE INTO tokens VALUES(?,?,?,?)",
                        (token, symbol, chain, int(ts)))
        self.db.commit()

    def insert_trades(self, token, trades) -> int:
        if not trades:
            return 0
        before = self.db.total_changes
        self.db.executemany(
            "INSERT OR IGNORE INTO trades VALUES(?,?,?,?,?,?,?,?)",
            [(t.tx_hash, (t.mint or token), t.ts, t.side, t.price_usd, t.volume_usd,
              t.wallet, t.pool) for t in trades])
        self.db.commit()
        return self.db.total_changes - before

    def insert_price(self, token, ts, price, liq, vol):
        self.db.execute("INSERT OR IGNORE INTO prices VALUES(?,?,?,?,?)",
                        (token, int(ts), price, liq, vol))
        self.db.commit()

    def size_bytes(self) -> int:
        b = 0
        for suf in ("", "-wal", "-shm"):
            p = Path(str(self.path) + suf)
            if p.exists():
                b += p.stat().st_size
        return b

    def counts(self) -> dict:
        c = self.db.cursor()
        trades = c.execute("SELECT COUNT(*) FROM trades").fetchone()[0]
        prices = c.execute("SELECT COUNT(*) FROM prices").fetchone()[0]
        per = c.execute("""SELECT t.symbol, COUNT(tr.tx) FROM tokens t
                           LEFT JOIN trades tr ON tr.token=t.token GROUP BY t.token
                           ORDER BY 2 DESC""").fetchall()
        return {"trades": trades, "prices": prices, "per_token": per}

    def enforce_retention(self, max_age_days: float, also_trades: bool = False) -> int:
        """Delete rows older than max_age_days and reclaim pages in place (no
        scratch, thanks to auto_vacuum=INCREMENTAL). Returns bytes reclaimed."""
        before = self.size_bytes()
        cutoff = int(time.time() - max_age_days * 86400)
        self.db.execute("DELETE FROM prices WHERE ts < ?", (cutoff,))
        if also_trades:
            self.db.execute("DELETE FROM trades WHERE ts < ?", (cutoff,))
        self.db.commit()
        self.db.execute("PRAGMA incremental_vacuum").fetchall()  # fetchall = actually run it
        self.db.commit()
        self.db.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchall()  # flush WAL so files shrink
        self.db.commit()
        return before - self.size_bytes()

    def auto_vacuum_mode(self) -> int:
        return self.db.execute("PRAGMA auto_vacuum").fetchone()[0]  # 0=NONE 1=FULL 2=INCREMENTAL

    def _free(self) -> int:
        return shutil.disk_usage(self.path.parent).free

    def vacuum(self):
        # VACUUM rebuilds the whole db into scratch (~db size) — refuse if the disk
        # this is meant to relieve is too full to hold the rebuild.
        if self._free() < self.size_bytes():
            raise RuntimeError("not enough free disk to VACUUM safely (needs ~db size in scratch)")
        self.db.execute("VACUUM")
        self.db.commit()
        self.db.execute("PRAGMA wal_checkpoint(TRUNCATE)")  # truncate AFTER vacuum
        self.db.commit()

    def export_parquet(self, out_dir: str = "data/export") -> str:
        import pandas as pd
        d = Path(out_dir)
        d.mkdir(parents=True, exist_ok=True)
        for tbl in ("trades", "prices"):
            df = pd.read_sql_query(f"SELECT * FROM {tbl}", self.db)
            if not df.empty:
                df.to_parquet(d / f"{tbl}.parquet", index=False, compression="zstd")
        return str(d)

    def purge(self) -> int:
        """Empty all data and reclaim disk. Returns bytes reclaimed.

        Order matters: DELETE -> VACUUM -> wal_checkpoint(TRUNCATE) LAST. If the
        truncating checkpoint runs before VACUUM, under WAL the rebuilt db lands in
        the WAL and the main .db is never shrunk (a big db stays big). If there's
        not enough scratch to VACUUM-rebuild, fall back to deleting the files
        (~0 scratch) — the safest reclaim on a near-full disk."""
        before = self.size_bytes()
        self.db.execute("DELETE FROM trades")
        self.db.execute("DELETE FROM prices")
        self.db.execute("DELETE FROM tokens")
        self.db.commit()
        if self._free() >= before:
            self.db.execute("VACUUM")
            self.db.commit()
            self.db.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            self.db.commit()
        else:
            self._reset_files()  # no room to rebuild -> drop files entirely
        return before - self.size_bytes()

    def _reset_files(self):
        self.delete_files()
        self._connect()
        self._init()

    def delete_files(self):
        """Hard-remove the db files entirely (call after close())."""
        self.close()
        for suf in ("", "-wal", "-shm"):
            p = Path(str(self.path) + suf)
            if p.exists():
                try:
                    p.unlink()
                except OSError:
                    pass

    def close(self):
        self.db.close()


@dataclass
class StorageGuard:
    store: LogStore
    cap_gb: float
    min_free_gb: float

    def _disk_free(self) -> int:
        return shutil.disk_usage(self.store.path.parent).free

    def metrics(self) -> dict:
        size = self.store.size_bytes()
        free = self._disk_free()
        return {
            "db_bytes": size, "db_mb": size / 1e6, "db_gb": size / GB,
            "cap_gb": self.cap_gb, "pct_cap": (size / (self.cap_gb * GB) * 100) if self.cap_gb else 0,
            "disk_free_gb": free / GB, "min_free_gb": self.min_free_gb,
        }

    def should_stop(self) -> str | None:
        if self.store.size_bytes() >= self.cap_gb * GB:
            return f"size cap reached ({self.cap_gb} GB)"
        if self._disk_free() <= self.min_free_gb * GB:
            return f"disk-free floor hit (< {self.min_free_gb} GB free) — protecting your drive"
        return None
