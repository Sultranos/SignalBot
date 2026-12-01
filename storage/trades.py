"""Persistance des trades suivis et de leurs fractions différées (historique conservé après clôture)."""
from __future__ import annotations

import json
import sqlite3
import time

from v2.core.models import DeferredFraction, Side, TrackedTrade
from v2.storage.db import Database


class TradeRepository:
    def __init__(self, db: Database) -> None:
        self._db = db

    def add(self, trade: TrackedTrade) -> TrackedTrade:
        with self._db.transaction():
            trade_id = self._db.execute(
                "INSERT INTO tracked_trades(account_login, symbol, side, signal_id, ticket_tp1, ticket_tp2, "
                "entry_price, tp1_price, first_price, stop_loss, pending_tickets, safe_zone_trigger, "
                "safe_zone_active, peak_price, created_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    trade.account_login, trade.symbol, trade.side.value, trade.signal_id, trade.ticket_tp1,
                    trade.ticket_tp2, trade.entry_price, trade.tp1_price, trade.first_price, trade.stop_loss,
                    json.dumps(list(trade.pending_tickets)), trade.safe_zone_trigger, int(trade.safe_zone_active),
                    trade.peak_price, time.time(),
                ),
            )
            self._write_deferred(trade_id, trade)
        return trade.replace(trade_id=trade_id)

    def save(self, trade: TrackedTrade) -> None:
        if trade.trade_id is None:
            raise ValueError("trade sans identifiant : utiliser add()")
        with self._db.transaction():
            self._db.execute(
                "UPDATE tracked_trades SET ticket_tp2=?, pending_tickets=?, safe_zone_active=?, peak_price=?, "
                "safe_zone_trigger=?, stop_loss=? WHERE id=?",
                (
                    trade.ticket_tp2, json.dumps(list(trade.pending_tickets)), int(trade.safe_zone_active),
                    trade.peak_price, trade.safe_zone_trigger, trade.stop_loss, trade.trade_id,
                ),
            )
            self._db.execute("DELETE FROM deferred_fractions WHERE trade_id=?", (trade.trade_id,))
            self._write_deferred(trade.trade_id, trade)

    def close(self, trade_id: int, closed_at: float, reason: str = "") -> None:
        self._db.execute(
            "UPDATE tracked_trades SET closed_at=?, close_reason=? WHERE id=?", (closed_at, reason, trade_id)
        )

    def list_open(self) -> list[TrackedTrade]:
        return [self._load(row) for row in self._db.rows(
            "SELECT * FROM tracked_trades WHERE closed_at IS NULL ORDER BY id"
        )]

    def _write_deferred(self, trade_id: int, trade: TrackedTrade) -> None:
        for f in trade.deferred:
            self._db.execute(
                "INSERT INTO deferred_fractions(trade_id, label, lots, due, take_profit, role, retries) "
                "VALUES (?,?,?,?,?,?,?)",
                (trade_id, f.label, f.lots, f.due, f.take_profit, f.role, f.retries),
            )

    def _load(self, row: sqlite3.Row) -> TrackedTrade:
        fractions = tuple(
            DeferredFraction(r["label"], r["lots"], r["due"], r["take_profit"], r["role"], r["retries"])
            for r in self._db.rows("SELECT * FROM deferred_fractions WHERE trade_id=? ORDER BY due, id", (row["id"],))
        )
        return TrackedTrade(
            account_login=row["account_login"], symbol=row["symbol"], side=Side(row["side"]),
            ticket_tp1=row["ticket_tp1"], ticket_tp2=row["ticket_tp2"], entry_price=row["entry_price"],
            tp1_price=row["tp1_price"], first_price=row["first_price"], stop_loss=row["stop_loss"],
            signal_id=row["signal_id"], pending_tickets=tuple(json.loads(row["pending_tickets"])),
            safe_zone_trigger=row["safe_zone_trigger"], safe_zone_active=bool(row["safe_zone_active"]),
            peak_price=row["peak_price"], deferred=fractions, trade_id=row["id"],
        )
