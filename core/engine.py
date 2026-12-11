"""Orchestrateur : signal -> comptes -> exécution parallèle (via Broker) -> persistance -> événements.

Le moteur ne connaît ni MetaTrader5 ni l'interface : il parle à un `Broker`, à un `Storage` et à un `EventBus`.
"""
from __future__ import annotations

import dataclasses
import logging
import threading
import time
from dataclasses import dataclass
from datetime import datetime
from typing import Callable, Sequence

from v2.brokers.base import Broker, JobResult
from v2.core import events as ev
from v2.core import risk, tracking
from v2.core.events import EventBus
from v2.core.maintenance import EmergencyJob, EmergencyReport, SlUpdateJob, SlUpdateReport, run_emergency, run_sl_update
from v2.core.models import AccountConfig, Signal, SlUpdate, TradingParams
from v2.core.pipeline import EntryJob, EntryReport, TrackingJob, TrackingReport, run_entry, run_tracking
from v2.core.ports import Storage

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class EmergencyOutcome:
    closed: int = 0
    cancelled: int = 0
    failed: int = 0


class Engine:
    def __init__(
        self, broker: Broker, storage: Storage, bus: EventBus, params: TradingParams, *,
        resolve_symbol: Callable[[str], str] = lambda name: name,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self._broker, self._storage, self._bus = broker, storage, bus
        self._params = params
        self._resolve_symbol = resolve_symbol  # nom du message (alias ou canonique) -> symbole du broker
        self._clock = clock
        self._emergency = threading.Event()
        self._emergency_lock = threading.Lock()

    def set_params(self, params: TradingParams) -> None:
        """Nouveaux paramètres : pris en compte au lot suivant (ils sont transmis aux workers à chaque lot)."""
        self._params = params

    @property
    def emergency_active(self) -> bool:
        return self._emergency.is_set()

    # ------------------------------------------------------------------ signaux

    def handle_signal(self, signal: Signal, accounts: Sequence[AccountConfig], raw_text: str = "") -> bool:
        """Traite un signal ; False s'il est ignoré (doublon)."""
        signal = dataclasses.replace(signal, broker_symbol=self._resolve_symbol(signal.raw_symbol or signal.symbol))
        is_new = self._storage.signals.register(
            signal.signal_id, signal.source, signal.message_id, raw_text, self._clock()
        )
        if not is_new:
            self._bus.publish(ev.SignalDuplicate(signal_id=signal.signal_id))
            logger.info("Signal %s ignoré : déjà traité", signal.signal_id)
            return False

        summary = f"{signal.side.value} {signal.trade_symbol} {signal.entry_min}-{signal.entry_max} SL {signal.stop_loss}"
        self._bus.publish(ev.SignalReceived(signal_id=signal.signal_id, summary=summary))
        if self._emergency.is_set():
            return self._reject(signal, "Fermeture d'urgence en cours")
        targets = [a for a in accounts if a.enabled]
        if not targets:
            return self._reject(signal, "Aucun compte actif")

        params = self._params  # figé pour tout le lot
        outside_hours = risk.trading_hours_block(params, datetime.fromtimestamp(self._clock()))
        if outside_hours:
            logger.warning("Signal %s rejeté : %s", signal.signal_id, outside_hours)
            return self._reject(signal, outside_hours)
        jobs = [(a, EntryJob(signal, params, self._storage.risk.get(a.login))) for a in targets]
        try:
            results = self._broker.run(run_entry, jobs)
        except Exception as exc:
            logger.exception("Exécution du signal %s en erreur", signal.signal_id)
            return self._reject(signal, f"Erreur du broker : {exc}", status="error")

        by_login = {a.login: a for a in targets}
        executed = 0
        for result in results:
            account = by_login[result.login]
            try:
                executed += self._record_entry(signal, account, result)
            except Exception:
                logger.exception("[%s] Enregistrement du résultat impossible", account.name)
        self._storage.signals.set_status(signal.signal_id, "executed" if executed else "no_order", f"{executed} compte(s)")
        self._sync_holds()  # les comptes ayant un trade suivi gardent leur session ouverte, les autres la libèrent
        return True

    def _reject(self, signal: Signal, reason: str, status: str = "rejected") -> bool:
        self._storage.signals.set_status(signal.signal_id, status, reason)
        self._bus.publish(ev.SignalRejected(signal_id=signal.signal_id, reason=reason))
        return True

    def _record_entry(self, signal: Signal, account: AccountConfig, result: JobResult) -> int:
        """Persiste et publie le résultat d'un compte ; retourne 1 si au moins un ordre est passé."""
        common = dict(login=account.login, account=account.name)
        if not result.ok:
            self._bus.publish(ev.WorkerFailed(error=result.error, **common))
            return 0
        report: EntryReport = result.value
        if report.risk_state is not None:
            self._storage.risk.save(report.risk_state)
        if report.account is not None:
            self._storage.risk.record_equity(account.login, self._clock(), report.account.equity, report.account.balance)
        if report.error:
            self._bus.publish(ev.TradeUpdated(message=report.error, level="ERROR", **common))
        if report.decision is not None and not report.decision.approved:
            self._bus.publish(ev.RiskRejected(signal_id=signal.signal_id, reason=report.decision.reason, **common))
        for note in report.notes:
            self._bus.publish(ev.TradeUpdated(message=note, **common))
        for leg in report.legs:
            self._storage.orders.record(signal.signal_id, account.login, leg.label, leg.request, leg.result)
            self._bus.publish(ev.OrderResultEvent(
                signal_id=signal.signal_id, label=leg.label, ok=leg.result.ok, ticket=leg.result.ticket,
                lots=leg.request.lots, price=leg.fill_price, retcode=leg.result.retcode,
                message=leg.result.message, **common,
            ))
        if report.trade is not None:
            stored = self._storage.trades.add(report.trade)
            self._bus.publish(ev.TradeOpened(
                signal_id=signal.signal_id, symbol=stored.symbol, ticket_tp1=stored.ticket_tp1,
                ticket_tp2=stored.ticket_tp2, deferred=len(stored.deferred), **common,
            ))
        self._save_snapshot(signal, account, report)
        return 1 if any(leg.result.ok for leg in report.legs) else 0

    def _save_snapshot(self, signal: Signal, account: AccountConfig, report: EntryReport) -> None:
        """Instantané de marché du trade ; une erreur ici ne doit jamais affecter le traitement du signal."""
        done = [leg for leg in report.legs if leg.result.ok]
        if not report.candles or not done:
            return
        try:
            self._storage.snapshots.save(
                signal_id=signal.signal_id, login=account.login, symbol=signal.trade_symbol, side=signal.side.value,
                tickets=[leg.result.ticket for leg in done], entry_price=sum(l.fill_price for l in done) / len(done),
                stop_loss=signal.stop_loss, take_profits=list(signal.take_profits),
                lots=report.executed_lots, candles=report.candles, ts=self._clock(),
            )
        except Exception:
            logger.exception("[%s] Snapshot de marché impossible", account.name)

    def _sync_holds(self) -> None:
        """Les sessions restent ouvertes tant qu'un trade est suivi sur le compte, et seulement alors."""
        self._broker.hold_sessions({t.account_login for t in self._storage.trades.list_open()})

    # ------------------------------------------------------------------ stop loss par message

    def handle_sl_update(self, update: SlUpdate, accounts: Sequence[AccountConfig]) -> bool:
        """Applique le nouveau SL aux positions du bot (et aux trades suivis) ; False si ignoré."""
        if self._emergency.is_set():
            logger.warning("Ajustement de SL ignoré : fermeture d'urgence en cours")
            return False
        targets = [a for a in accounts if a.enabled]
        symbol = self._resolve_symbol(update.symbol) if update.symbol else ""
        by_login = {a.login: a for a in targets}
        results = self._broker.run(run_sl_update, [(a, SlUpdateJob(update, symbol)) for a in targets]) if targets else []
        for result in results:
            account = by_login[result.login]
            if not result.ok:
                self._bus.publish(ev.WorkerFailed(login=account.login, account=account.name, error=result.error))
                continue
            report: SlUpdateReport = result.value
            common = dict(login=account.login, account=account.name)
            if report.matched == 0 and not report.failed:
                self._bus.publish(ev.TradeUpdated(message="Ajustement SL : aucune position ouverte", level="WARNING", **common))
            for error in report.errors:
                self._bus.publish(ev.TradeUpdated(message=f"Ajustement SL échoué : {error}", level="ERROR", **common))
            self._bus.publish(ev.SlUpdated(new_sl=update.new_sl, updated=report.updated, failed=report.failed, **common))
            if report.updated:
                self._follow_new_sl(account.login, symbol, update.new_sl)
        self._sync_holds()
        return True

    def _follow_new_sl(self, login: int, symbol: str, new_sl: float) -> None:
        for trade in self._storage.trades.list_open():
            if trade.account_login == login and (not symbol or trade.symbol == symbol):
                self._storage.trades.save(tracking.apply_sl_update(trade, new_sl))

    # ------------------------------------------------------------------ fermeture d'urgence

    def close_all_positions(self, accounts: Sequence[AccountConfig]) -> EmergencyOutcome | None:
        """Ferme positions et ordres du bot sur TOUS les comptes fournis ; None si une urgence est déjà en cours.

        Prioritaire : elle ne partage aucun verrou avec le traitement des signaux. Elle interrompt les envois en
        cours (`request_abort`), passe devant les tâches en attente des workers, et le moteur refuse tout nouveau
        signal tant qu'elle dure.
        """
        if not self._emergency_lock.acquire(blocking=False):
            return None
        self._emergency.set()
        closed = cancelled = failed = 0
        try:
            self._broker.request_abort()
            by_login = {a.login: a for a in accounts}
            results = self._broker.run(run_emergency, [(a, EmergencyJob()) for a in accounts], priority=True)
            for result in results:
                account = by_login[result.login]
                common = dict(login=account.login, account=account.name)
                if not result.ok:
                    failed += 1
                    self._bus.publish(ev.WorkerFailed(error=result.error, **common))
                    continue
                report: EmergencyReport = result.value
                closed, cancelled, failed = closed + report.closed, cancelled + report.cancelled, failed + report.failed
                for error in report.errors:
                    self._bus.publish(ev.TradeUpdated(message=f"Fermeture d'urgence : {error}", level="ERROR", **common))
                if report.failed == 0:  # le suivi n'est purgé que si tout est réellement fermé
                    self._close_tracked(account.login, "Fermeture d'urgence")
            self._bus.publish(ev.EmergencyCompleted(closed=closed, cancelled=cancelled, failed=failed))
            return EmergencyOutcome(closed, cancelled, failed)
        finally:
            self._broker.clear_abort()
            self._emergency.clear()
            self._emergency_lock.release()
            self._sync_holds()

    def _close_tracked(self, login: int, reason: str) -> None:
        for trade in self._storage.trades.list_open():
            if trade.account_login == login and trade.trade_id is not None:
                self._storage.trades.close(trade.trade_id, self._clock(), reason)

    # ------------------------------------------------------------------ suivi

    def track_once(self, accounts: Sequence[AccountConfig]) -> int:
        """Un cycle de suivi ; retourne le nombre de trades encore suivis.

        Sans trade suivi : aucun appel broker, et les sessions sont libérées (silence au repos).
        """
        open_trades = self._storage.trades.list_open()
        if self._emergency.is_set():  # l'urgence est en train de tout fermer : ne rien rouvrir
            return len(open_trades)
        if not open_trades:
            self._broker.hold_sessions(())
            return 0

        by_login = {a.login: a for a in accounts}
        grouped: dict[int, list] = {}
        for trade in open_trades:
            grouped.setdefault(trade.account_login, []).append(trade)
        jobs = []
        for login, trades in grouped.items():
            if login not in by_login:
                logger.warning("Trade suivi sur le compte %s absent de la configuration : ignoré", login)
                continue
            jobs.append((by_login[login], TrackingJob(tuple(trades), self._params)))

        for result in self._broker.run(run_tracking, jobs) if jobs else []:
            account = by_login[result.login]
            if not result.ok:  # le suivi reprend au cycle suivant
                self._bus.publish(ev.WorkerFailed(login=account.login, account=account.name, error=result.error))
                continue
            try:
                self._apply_tracking(account, grouped[account.login], result.value)
            except Exception:
                logger.exception("[%s] Enregistrement du suivi impossible", account.name)
        remaining = self._storage.trades.list_open()
        self._broker.hold_sessions({t.account_login for t in remaining})
        return len(remaining)

    def _apply_tracking(self, account: AccountConfig, before: list, report: TrackingReport) -> None:
        common = dict(login=account.login, account=account.name)
        for original, outcome in zip(before, report.outcomes):
            for note in outcome.notes:
                self._bus.publish(ev.TradeUpdated(message=note, **common))
            for error in outcome.errors:
                self._bus.publish(ev.TradeUpdated(message=error, level="ERROR", **common))
            if outcome.finalized:
                reason = outcome.closed_reason or "Suivi terminé"
                if original.trade_id is not None:
                    self._storage.trades.close(original.trade_id, self._clock(), reason)
                self._bus.publish(ev.TradeClosed(ticket_tp1=original.ticket_tp1, reason=reason, **common))
            elif outcome.trade != original:
                self._storage.trades.save(outcome.trade)
