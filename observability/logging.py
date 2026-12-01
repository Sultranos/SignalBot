"""Journaux : fichier rotatif `signalbot.log` et journal d'audit JSONL `orders_audit.jsonl`.

L'audit est alimenté uniquement par le bus d'événements (jamais par du code métier) : un enregistrement par
événement, avec `signal_id`, compte, volume, prix, `retcode` et ticket. Aucun secret n'y figure.
"""
from __future__ import annotations

import dataclasses
import json
import logging
import logging.handlers
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from v2.core import events as ev
from v2.core.events import EventBus

LOG_FILE = "signalbot.log"
AUDIT_FILE = "orders_audit.jsonl"
LOG_FORMAT = "%(asctime)s [%(levelname)s] %(name)s: %(message)s"
_MARK = "_signalbot_v2_file_handler"
_SECRET_RE = re.compile(r"""(?i)(password|passwd|api_hash|secret)(["']?\s*[:=]\s*["']?)[^\s,"'}]+""")


class SecretFilter(logging.Filter):
    """Dernier garde-fou : masque tout `password=...` qui se glisserait dans un message."""

    def filter(self, record: logging.LogRecord) -> bool:
        message = record.getMessage()
        masked = _SECRET_RE.sub(r"\1\2***", message)
        if masked != message:
            record.msg, record.args = masked, ()
        return True


def setup_logging(log_dir: Path | str, *, level: int = logging.INFO, max_bytes: int = 2_000_000,
                  backups: int = 5) -> logging.Handler:
    """Ajoute le fichier rotatif au logger racine (idempotent : un appel remplace le précédent)."""
    directory = Path(log_dir)
    directory.mkdir(parents=True, exist_ok=True)
    root = logging.getLogger()
    for existing in [h for h in root.handlers if getattr(h, _MARK, False)]:
        root.removeHandler(existing)
        existing.close()
    handler = logging.handlers.RotatingFileHandler(
        directory / LOG_FILE, maxBytes=max_bytes, backupCount=backups, encoding="utf-8")
    handler.setFormatter(logging.Formatter(LOG_FORMAT))
    handler.addFilter(SecretFilter())
    setattr(handler, _MARK, True)
    root.addHandler(handler)
    if root.level == logging.NOTSET or root.level > level:
        root.setLevel(level)
    return handler


def teardown_logging(handler: logging.Handler) -> None:
    logging.getLogger().removeHandler(handler)
    handler.close()


class AuditLog:
    """Fichier JSONL rotatif (thread-safe) : une ligne JSON par enregistrement."""

    def __init__(self, path: Path | str, *, max_bytes: int = 10_000_000, backups: int = 20) -> None:
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._logger = logging.getLogger(f"signalbot.audit.{id(self)}")
        self._logger.propagate = False  # jamais mélangé au journal applicatif
        self._logger.setLevel(logging.INFO)
        self._handler = logging.handlers.RotatingFileHandler(
            self.path, maxBytes=max_bytes, backupCount=backups, encoding="utf-8")
        self._handler.setFormatter(logging.Formatter("%(message)s"))
        self._logger.addHandler(self._handler)

    def write(self, record: dict[str, Any]) -> None:
        line = json.dumps({"ts": datetime.now(timezone.utc).isoformat(timespec="milliseconds"), **record},
                          ensure_ascii=False, default=str)
        self._logger.info(line)

    def close(self) -> None:
        self._logger.removeHandler(self._handler)
        self._handler.close()


def _snake(name: str) -> str:
    return re.sub(r"(?<!^)(?=[A-Z])", "_", name).lower()


def audit_record(event: ev.Event) -> dict[str, Any]:
    """Enregistrement d'audit d'un événement (l'horodatage est ajouté par `AuditLog`)."""
    data = dataclasses.asdict(event)
    data.pop("ts", None)
    kind = _snake(type(event).__name__)
    if isinstance(event, ev.OrderResultEvent):
        kind = "order"
        data["volume"] = data.pop("lots")
    return {"event": kind, **data}


AUDITED = (
    ev.SignalReceived, ev.SignalDuplicate, ev.SignalRejected, ev.RiskRejected, ev.OrderResultEvent, ev.TradeOpened,
    ev.TradeClosed, ev.TradeUpdated, ev.WorkerFailed, ev.SlUpdated, ev.EmergencyCompleted,
)


class EventAuditor:
    """Branche l'audit sur le bus (les flux de marché, trop bavards, sont exclus)."""

    def __init__(self, bus: EventBus, audit: AuditLog) -> None:
        self._audit = audit
        self._unsubscribe = bus.subscribe(self._on_event, *AUDITED)

    def _on_event(self, event: ev.Event) -> None:
        self._audit.write(audit_record(event))

    def close(self) -> None:
        self._unsubscribe()


class EventLogger:
    """Écrit les événements du moteur dans le journal applicatif, en lignes lisibles."""

    def __init__(self, bus: EventBus, logger: logging.Logger | None = None) -> None:
        self._log = logger or logging.getLogger("signalbot.events")
        self._unsubscribe = bus.subscribe(self._on_event, *AUDITED)

    def close(self) -> None:
        self._unsubscribe()

    def _on_event(self, event: ev.Event) -> None:
        level, message = self._format(event)
        self._log.log(level, message)

    @staticmethod
    def _format(event: ev.Event) -> tuple[int, str]:
        who = f"[{getattr(event, 'account', '')}] " if hasattr(event, "account") else ""
        if isinstance(event, ev.OrderResultEvent):
            text = f"{who}{event.label} {'OK' if event.ok else 'ÉCHEC'} : {event.lots} lots à {event.price} ticket #{event.ticket} retcode {event.retcode} {event.message}".strip()
            return (logging.INFO if event.ok else logging.ERROR), f"[{event.signal_id}] {text}"
        if isinstance(event, ev.RiskRejected):
            return logging.WARNING, f"[{event.signal_id}] {who}Trade refusé : {event.reason}"
        if isinstance(event, ev.WorkerFailed):
            return logging.ERROR, f"{who}Worker en échec : {event.error} (vérifiez les positions MT5)"
        if isinstance(event, ev.TradeUpdated):
            return getattr(logging, event.level, logging.INFO), f"{who}{event.message}"
        if isinstance(event, ev.TradeOpened):
            return logging.INFO, f"[{event.signal_id}] {who}Trade suivi : TP1 #{event.ticket_tp1} TP2 #{event.ticket_tp2} ({event.deferred} fraction(s) différée(s))"
        if isinstance(event, ev.TradeClosed):
            return logging.INFO, f"{who}Suivi terminé #{event.ticket_tp1} : {event.reason}"
        if isinstance(event, ev.SlUpdated):
            return logging.INFO, f"{who}SL ajusté à {event.new_sl} ({event.updated} position(s), {event.failed} échec(s))"
        if isinstance(event, ev.EmergencyCompleted):
            level = logging.ERROR if event.failed else logging.INFO
            return level, f"Fermeture d'urgence : {event.closed} position(s), {event.cancelled} ordre(s) annulé(s), {event.failed} échec(s)"
        if isinstance(event, ev.SignalRejected):
            return logging.WARNING, f"[{event.signal_id}] Signal rejeté : {event.reason}"
        if isinstance(event, ev.SignalDuplicate):
            return logging.INFO, f"[{event.signal_id}] Signal ignoré : déjà traité"
        return logging.INFO, f"{type(event).__name__}: {getattr(event, 'summary', '')}"
