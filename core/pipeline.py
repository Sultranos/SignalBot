"""Pipelines exécutés DANS le worker avec une session broker ouverte (fonctions de module : picklables).

Entrée : `run_entry` (drawdown -> lots -> plan -> envoi). Suivi : `run_tracking` (zone sûre, break-even,
fractions différées). Ces fonctions ne persistent rien : elles retournent des rapports que le processus
parent enregistre (un seul écrivain en base).
"""
from __future__ import annotations

import logging
import time
from dataclasses import dataclass
from typing import Callable

from v2.brokers.base import BrokerSession
from v2.core import risk, tracking
from v2.core.execution_plan import (
    build_plan, build_request, check_stops, sniper_accepts, sniper_threshold, with_sniper_price,
)
from v2.core.models import (
    AccountState, Candle, DeferredFraction, OrderKind, OrderPlan, OrderRequest, OrderResult, RiskDecision, RiskState,
    Signal, SymbolSpec, TrackedTrade, TradingParams,
)

SNIPER_POLL_S = 0.25
logger = logging.getLogger(__name__)


# --------------------------------------------------------------------------- entrée

@dataclass(frozen=True)
class EntryJob:
    signal: Signal
    params: TradingParams
    risk_state: RiskState | None = None


@dataclass(frozen=True)
class LegResult:
    label: str
    request: OrderRequest
    result: OrderResult

    @property
    def fill_price(self) -> float:
        return self.result.price or self.request.price


@dataclass(frozen=True)
class EntryReport:
    login: int
    decision: RiskDecision | None = None
    risk_state: RiskState | None = None
    legs: tuple[LegResult, ...] = ()
    trade: TrackedTrade | None = None
    error: str = ""
    notes: tuple[str, ...] = ()
    account: AccountState | None = None  # équité/solde observés (historique d'équité)
    candles: tuple[Candle, ...] = ()  # bougies M5 prises après l'exécution (snapshot de marché)

    @property
    def executed_lots(self) -> float:
        return round(sum(leg.request.lots for leg in self.legs if leg.result.ok), 8)

    @property
    def success(self) -> bool:
        return bool(self.legs) and all(leg.result.ok for leg in self.legs)


def _wait_sniper(
    session: BrokerSession, job: EntryJob, plan: OrderPlan, fallback: float,
    sleep: Callable[[float], None], monotonic: Callable[[], float],
) -> OrderPlan:
    """Attend jusqu'à sniper_wait_s un prix dans la zone favorable du range, puis fige le prix des ordres marché."""
    signal, params = job.signal, job.params
    threshold = sniper_threshold(signal.side, signal.entry_min, signal.entry_max, params.sniper_zone_ratio)
    if threshold is None:
        return plan
    deadline = monotonic() + params.sniper_wait_s
    price = fallback
    while True:
        tick = session.tick(signal.trade_symbol)
        if tick is not None:
            price = tick.ask if signal.side.is_buy else tick.bid
            if sniper_accepts(signal.side, price, threshold):
                break
        if session.aborted or monotonic() >= deadline:
            break
        sleep(SNIPER_POLL_S)
    return with_sniper_price(plan, price)


def _send_plan(
    session: BrokerSession, job: EntryJob, plan: OrderPlan, spec: SymbolSpec, fallback: float
) -> tuple[list[LegResult], bool]:
    signal, params = job.signal, job.params
    symbol, magic = signal.trade_symbol, session.account.magic_number
    legs: list[LegResult] = []
    for order in plan.orders:
        if session.aborted:  # fermeture d'urgence : plus aucun nouvel ordre
            break
        price = order.price
        if price is None:  # ordre au marché : prix rafraîchi à l'envoi
            tick = session.tick(symbol)
            price = (tick.ask if signal.side.is_buy else tick.bid) if tick else fallback
        request = build_request(
            symbol, signal.side, signal.stop_loss, order.kind, order.lots, price, order.take_profit,
            params, spec, magic,
        )
        problem = check_stops(signal.side, request.price, request.stop_loss, request.take_profit)
        if problem:
            legs.append(LegResult(order.label, request, OrderResult(False, message=f"incohérence des stops ({problem})")))
            continue
        result = session.send(request)
        legs.append(LegResult(order.label, request, result))
        if result.margin_error:  # inutile d'insister : les ordres suivants échoueraient aussi
            return legs, True
    return legs, False


def _build_trade(
    job: EntryJob, session: BrokerSession, plan: OrderPlan, legs: list[LegResult], margin_stop: bool,
    now: Callable[[], float],
) -> TrackedTrade | None:
    market = {leg.label: leg for leg in legs if leg.result.ok and leg.request.kind is OrderKind.MARKET}
    tp1_leg = market.get(plan.tp1_label)
    deferred = () if margin_stop else plan.deferred
    if tp1_leg is None or ("TP2" not in market and not deferred):
        return None
    fills = [leg.fill_price for leg in market.values()]
    entry = sum(fills) / len(fills)
    signal = job.signal
    return TrackedTrade(
        account_login=session.account.login, symbol=signal.trade_symbol, side=signal.side,
        ticket_tp1=tp1_leg.result.ticket, ticket_tp2=market["TP2"].result.ticket if "TP2" in market else 0,
        entry_price=entry, tp1_price=signal.take_profits[0], first_price=tp1_leg.fill_price,
        stop_loss=signal.stop_loss, signal_id=signal.signal_id,
        pending_tickets=tuple(l.result.ticket for l in legs if l.result.ok and l.request.kind is not OrderKind.MARKET),
        safe_zone_trigger=tracking.safe_zone_trigger(entry, signal.take_profits[0], job.params.safe_zone_ratio),
        deferred=tuple(
            DeferredFraction(d.label, d.lots, now() + d.delay_s, d.take_profit, d.role) for d in deferred
        ),
    )


def run_entry(
    session: BrokerSession, job: EntryJob, *,
    sleep: Callable[[float], None] = time.sleep, monotonic: Callable[[], float] = time.monotonic,
    now: Callable[[], float] = time.time,
) -> EntryReport:
    account, signal, params = session.account, job.signal, job.params
    login, symbol = account.login, signal.trade_symbol

    if session.aborted:
        return EntryReport(login, risk_state=job.risk_state, error="Interrompu par la fermeture d'urgence")
    state = session.account_state(symbol)
    if state is None:
        return EntryReport(login, risk_state=job.risk_state, error="Infos du compte indisponibles")
    verdict = risk.check_daily_drawdown(job.risk_state, login, state, account.max_daily_drawdown_pct)
    if not verdict.allowed:
        decision = RiskDecision.reject(verdict.reason, mode=params.risk_mode, drawdown_pct=verdict.drawdown_pct)
        return EntryReport(login, decision, verdict.state, account=state)

    spec, tick = session.symbol_spec(symbol), session.tick(symbol)
    if spec is None or tick is None:
        return EntryReport(login, risk_state=verdict.state, error=f"Données de marché indisponibles pour {symbol}",
                           account=state)
    entry_price = tick.ask if signal.side.is_buy else tick.bid
    blocked = risk.spread_block(params, tick, spec.point)
    if blocked:
        logger.warning("[%s] %s", account.name, blocked)
        return EntryReport(login, RiskDecision.reject(blocked, mode=params.risk_mode, drawdown_pct=verdict.drawdown_pct),
                           verdict.state, account=state)
    loss = session.loss_per_lot(signal.side, symbol, entry_price, signal.stop_loss)
    decision = risk.size_trade(
        signal, account, params, spec, equity=state.equity, entry_price=entry_price,
        loss_per_lot=loss, drawdown_pct=verdict.drawdown_pct,
    )
    if not decision.approved:
        return EntryReport(login, decision, verdict.state, account=state)

    plan = build_plan(signal, decision, params, spec, tick)
    if plan.sniper:
        plan = _wait_sniper(session, job, plan, entry_price, sleep, monotonic)
    legs, margin_stop = _send_plan(session, job, plan, spec, entry_price)
    trade = _build_trade(job, session, plan, legs, margin_stop, now)
    notes = plan.notes + (("[Marge insuffisante] ordres suivants annulés",) if margin_stop else ())
    # Snapshot de marché APRÈS l'envoi : jamais de latence ajoutée avant les ordres.
    candles = tuple(session.candles(symbol, 16) or ()) if any(leg.result.ok for leg in legs) else ()
    return EntryReport(login, decision, verdict.state, tuple(legs), trade, notes=notes, account=state, candles=candles)


# --------------------------------------------------------------------------- suivi

@dataclass(frozen=True)
class TrackingJob:
    trades: tuple[TrackedTrade, ...]
    params: TradingParams


@dataclass(frozen=True)
class TrackingOutcome:
    trade: TrackedTrade
    finalized: bool  # toutes les actions de sortie ont réussi : le trade quitte le suivi
    notes: tuple[str, ...] = ()
    errors: tuple[str, ...] = ()
    closed_reason: str = ""


@dataclass(frozen=True)
class TrackingReport:
    login: int
    outcomes: tuple[TrackingOutcome, ...] = ()


def _open_fraction(
    session: BrokerSession, trade: TrackedTrade, fraction: DeferredFraction, params: TradingParams
) -> OrderResult:
    symbol = trade.symbol
    spec, tick = session.symbol_spec(symbol), session.tick(symbol)
    if spec is None or tick is None:
        return OrderResult(False, message=f"données de marché indisponibles pour {symbol}")
    price = tick.ask if trade.side.is_buy else tick.bid
    request = build_request(
        symbol, trade.side, trade.stop_loss, OrderKind.MARKET, fraction.lots, price, fraction.take_profit,
        params, spec, session.account.magic_number,
    )
    problem = check_stops(trade.side, request.price, request.stop_loss, request.take_profit)
    if problem:
        return OrderResult(False, message=f"incohérence des stops ({problem})")
    return session.send(request)


def _track_one(session: BrokerSession, trade: TrackedTrade, params: TradingParams, now: float) -> TrackingOutcome:
    tp1_open = session.is_position_open(trade.ticket_tp1)
    tp2_open = session.is_position_open(trade.ticket_tp2) if trade.ticket_tp2 else False
    tick, spec = session.tick(trade.symbol), session.symbol_spec(trade.symbol)
    market_ok = tick is not None and spec is not None
    view = tracking.TradeView(
        tp1_open, tp2_open, tick.bid if market_ok else None, tick.ask if market_ok else None,
        spec.point if spec else 0.0, spec.digits if spec else None,
    )
    decision = tracking.evaluate(trade, view, now, params)
    current, notes, errors, all_ok, closed = decision.trade, list(decision.notes), [], True, ""

    for action in decision.actions:
        if isinstance(action, tracking.CloseTrade):
            steps = [session.cancel_order(t) for t in action.cancel_orders]
            steps += [session.close_position(t) for t in action.tickets]
            failed = [s.message for s in steps if not s.ok]
            errors += failed
            all_ok = all_ok and not failed
            if not failed:
                closed = action.reason
        elif isinstance(action, tracking.CancelOrders):
            failed = [r.message for r in map(session.cancel_order, action.tickets) if not r.ok]
            errors += failed
            all_ok = all_ok and not failed
        elif isinstance(action, tracking.MoveStop):
            result = session.modify_stop(action.ticket, action.price)
            if result.ok:
                notes.append(f"SL du TP2 (ticket {action.ticket}) ajusté au Break Even suite à la validation du TP1")
            else:
                errors.append(result.message)
                all_ok = False
        elif isinstance(action, tracking.OpenFraction):
            if session.aborted:
                continue
            result = _open_fraction(session, current, action.fraction, params)
            current, message = tracking.apply_fraction_result(
                current, action.fraction, ticket=result.ticket if result.ok else 0,
                margin_error=result.margin_error, max_retries=params.max_deferred_retries,
            )
            notes.append(message)
            if not result.ok and result.message:
                errors.append(result.message)
            if result.margin_error:
                break
    return TrackingOutcome(current, decision.finalize and all_ok, tuple(notes), tuple(errors), closed)


def run_tracking(
    session: BrokerSession, job: TrackingJob, *, now: Callable[[], float] = time.time
) -> TrackingReport:
    outcomes = tuple(_track_one(session, trade, job.params, now()) for trade in job.trades)
    return TrackingReport(session.account.login, outcomes)
