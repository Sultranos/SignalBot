"""SQLite en mode WAL avec migrations versionnées (PRAGMA user_version).

Une seule connexion partagée entre threads et protégée par un verrou ; WAL autorise en plus des lecteurs
dans d'autres processus (ex: l'interface). Règle d'architecture : seul le processus parent écrit.
"""
from __future__ import annotations

import sqlite3
import threading
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Generator, Sequence

SCHEMA_V1 = """
CREATE TABLE accounts (
    login INTEGER PRIMARY KEY,
    name TEXT NOT NULL,
    server TEXT NOT NULL,
    live INTEGER NOT NULL CHECK (live IN (0, 1)),
    profile TEXT NOT NULL,
    max_daily_drawdown_pct REAL NOT NULL,
    max_risk_per_trade_pct REAL NOT NULL,
    magic_number INTEGER NOT NULL DEFAULT 123456,
    enabled INTEGER NOT NULL DEFAULT 1 CHECK (enabled IN (0, 1)),
    terminal_path TEXT,
    position INTEGER NOT NULL DEFAULT 0  -- ordre de réaction : le plus petit réagit en premier
);
CREATE TABLE account_secrets (
    login INTEGER PRIMARY KEY REFERENCES accounts(login) ON DELETE CASCADE,
    password TEXT NOT NULL
);
CREATE TABLE signals (
    signal_id TEXT PRIMARY KEY,
    source TEXT NOT NULL,
    message_id INTEGER,
    received_at REAL NOT NULL,
    raw_text TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'received',
    detail TEXT NOT NULL DEFAULT '',
    UNIQUE (source, message_id)
);
CREATE TABLE orders (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    signal_id TEXT NOT NULL,
    account_login INTEGER NOT NULL,
    label TEXT NOT NULL,
    symbol TEXT NOT NULL,
    side TEXT NOT NULL,
    kind TEXT NOT NULL,
    lots REAL NOT NULL,
    price REAL NOT NULL,
    stop_loss REAL NOT NULL,
    take_profit REAL NOT NULL,
    ok INTEGER NOT NULL,
    ticket INTEGER NOT NULL DEFAULT 0,
    fill_price REAL NOT NULL DEFAULT 0,
    retcode INTEGER NOT NULL DEFAULT 0,
    message TEXT NOT NULL DEFAULT '',
    created_at REAL NOT NULL
);
CREATE INDEX idx_orders_signal ON orders(signal_id);
CREATE TABLE tracked_trades (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    account_login INTEGER NOT NULL,
    symbol TEXT NOT NULL,
    side TEXT NOT NULL,
    signal_id TEXT NOT NULL DEFAULT '',
    ticket_tp1 INTEGER NOT NULL,
    ticket_tp2 INTEGER NOT NULL DEFAULT 0,
    entry_price REAL NOT NULL,
    tp1_price REAL NOT NULL,
    first_price REAL NOT NULL,
    stop_loss REAL NOT NULL,
    pending_tickets TEXT NOT NULL DEFAULT '[]',
    safe_zone_trigger REAL NOT NULL DEFAULT 0,
    safe_zone_active INTEGER NOT NULL DEFAULT 0,
    peak_price REAL NOT NULL DEFAULT 0,
    created_at REAL NOT NULL,
    closed_at REAL,
    close_reason TEXT NOT NULL DEFAULT ''
);
CREATE INDEX idx_tracked_open ON tracked_trades(closed_at);
CREATE TABLE deferred_fractions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    trade_id INTEGER NOT NULL REFERENCES tracked_trades(id) ON DELETE CASCADE,
    label TEXT NOT NULL,
    lots REAL NOT NULL,
    due REAL NOT NULL,
    take_profit REAL NOT NULL,
    role TEXT NOT NULL DEFAULT 'TP1',
    retries INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE risk_state (
    login INTEGER PRIMARY KEY,
    server_date TEXT NOT NULL,
    start_of_day_equity REAL NOT NULL,
    daily_lockout INTEGER NOT NULL DEFAULT 0
);
"""

SCHEMA_V2 = """
CREATE TABLE equity_snapshots (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    login INTEGER NOT NULL,
    ts REAL NOT NULL,
    equity REAL NOT NULL,
    balance REAL NOT NULL DEFAULT 0
);
CREATE INDEX idx_equity_login_ts ON equity_snapshots(login, ts);
"""

MIGRATIONS: tuple[str, ...] = (SCHEMA_V1, SCHEMA_V2)


class Database:
    def __init__(self, path: str | Path = ":memory:") -> None:
        self.path = str(path)
        if self.path != ":memory:":
            Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._depth = 0
        self._conn = sqlite3.connect(self.path, check_same_thread=False, isolation_level=None, timeout=5.0)
        self._conn.row_factory = sqlite3.Row
        if self.path != ":memory:":
            self._conn.execute("PRAGMA journal_mode=WAL")
            self._conn.execute("PRAGMA synchronous=NORMAL")
        self._conn.execute("PRAGMA foreign_keys=ON")
        self._conn.execute("PRAGMA busy_timeout=5000")
        self._migrate()

    @property
    def schema_version(self) -> int:
        return int(self._conn.execute("PRAGMA user_version").fetchone()[0])

    def _migrate(self) -> None:
        with self._lock:
            for version, script in enumerate(MIGRATIONS[self.schema_version:], start=self.schema_version + 1):
                try:
                    self._conn.executescript(f"BEGIN;\n{script}\nPRAGMA user_version={version};\nCOMMIT;")
                except sqlite3.Error:
                    if self._conn.in_transaction:
                        self._conn.execute("ROLLBACK")
                    raise

    def execute(self, sql: str, params: Sequence[Any] = ()) -> int:
        """Exécute une écriture ; retourne lastrowid."""
        with self._lock:
            return self._conn.execute(sql, params).lastrowid or 0

    def rows(self, sql: str, params: Sequence[Any] = ()) -> list[sqlite3.Row]:
        with self._lock:
            return self._conn.execute(sql, params).fetchall()

    def one(self, sql: str, params: Sequence[Any] = ()) -> sqlite3.Row | None:
        with self._lock:
            return self._conn.execute(sql, params).fetchone()

    @contextmanager
    def transaction(self) -> Generator[None, None, None]:
        """Transaction atomique ; les imbrications rejoignent la transaction extérieure."""
        with self._lock:
            outermost = self._depth == 0
            if outermost:
                self._conn.execute("BEGIN IMMEDIATE")
            self._depth += 1
            try:
                yield
            except BaseException:
                self._depth -= 1
                if outermost:
                    self._conn.execute("ROLLBACK")
                raise
            self._depth -= 1
            if outermost:
                self._conn.execute("COMMIT")

    def close(self) -> None:
        with self._lock:
            self._conn.close()
