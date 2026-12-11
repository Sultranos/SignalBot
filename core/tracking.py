"""Zone sûre, break-even et échéances des fractions différées : logique pure (aucun appel broker).

`evaluate` retourne l'état mis à jour du trade et les actions à exécuter ; l'exécution des actions et
la persistance sont à la charge de l'appelant (pipeline / moteur).
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Callable, Sequence, Union

from v2.core.models import DeferredFraction, PendingOrderInfo, PositionInfo, TrackedTrade, TradingParams


@dataclass(frozen=True)
class TradeView:
    """État observé du marché et des positions pour un trade suivi (None = information indisponible)."""

    tp1_open: bool | None
    tp2_open: bool | None
    bid: float | None
    ask: float | None
    point: float
    digits: int | None = None  # arrondi du prix de break-even (None : prix brut)


@dataclass(frozen=True)
class CloseTrade:
    reason: str
    tickets: tuple[int, ...]  # positions à fermer au marché
    cancel_orders: tuple[int, ...]  # ordres en attente à annuler d'abord


@dataclass(frozen=True)
class CancelOrders:
    tickets: tuple[int, ...]


@dataclass(frozen=True)
class MoveStop:
    ticket: int
    price: float


@dataclass(frozen=True)
class OpenFraction:
    fraction: DeferredFraction


Action = Union[CloseTrade, CancelOrders, MoveStop, OpenFraction]


@dataclass(frozen=True)
class TrackingDecision:
    trade: TrackedTrade
    actions: tuple[Action, ...] = ()
    finalize: bool = False  # sortir du suivi une fois toutes les actions réussies
    notes: tuple[str, ...] = ()


def safe_zone_trigger(entry_price: float, tp1_price: float, ratio: float) -> float:
    return entry_price + (tp1_price - entry_price) * ratio


PIP_POINTS = 10  # 1 pip = 10 points (convention MT5 : 5 décimales FX, 3 JPY, 0.1 sur l'or)


def break_even_price(trade: TrackedTrade, offset_pips: float, point: float, digits: int | None = None) -> float:
    """Prix d'entrée décalé de `offset_pips` dans le sens du gain : au-dessus pour un BUY, en dessous pour un SELL."""
    shift = offset_pips * PIP_POINTS * point
    price = trade.entry_price + shift if trade.side.is_buy else trade.entry_price - shift
    return round(price, digits) if digits is not None else price


def _safe_zone(
    trade: TrackedTrade, view: TradeView, params: TradingParams
) -> tuple[TrackedTrade, CloseTrade | None, tuple[str, ...]]:
    buy = trade.side.is_buy
    price = view.bid if buy else view.ask  # prix de sortie : bid ferme un BUY, ask ferme un SELL
    assert price is not None
    trigger = trade.safe_zone_trigger or safe_zone_trigger(trade.entry_price, trade.tp1_price, params.safe_zone_ratio)

    if not trade.safe_zone_active:
        if (price >= trigger) if buy else (price <= trigger):
            return (
                trade.replace(safe_zone_active=True, peak_price=price), None,
                (f"Zone Sûre activée sur {trade.symbol} (prix {price}, seuil {trigger})",),
            )
        return trade, None, ()

    peak = trade.peak_price
    if peak == 0.0 or (price > peak if buy else price < peak):
        peak = price
        trade = trade.replace(peak_price=peak)
    retracement = (peak - price) if buy else (price - peak)
    if retracement <= params.safe_zone_retracement_points * view.point:
        return trade, None, ()

    tickets = tuple(t for t in (trade.ticket_tp1, trade.ticket_tp2) if t) + trade.pending_tickets
    close = CloseTrade("Protection Zone Sûre : fermeture anticipée (gain sécurisé)", tickets, trade.pending_tickets)
    return trade, close, ()


def _process_deferred(
    trade: TrackedTrade, view: TradeView, now: float
) -> tuple[TrackedTrade, tuple[Action, ...], tuple[str, ...]]:
    due = sorted((f for f in trade.deferred if f.due <= now), key=lambda f: f.due)
    if not due:
        return trade, (), ()
    buy = trade.side.is_buy
    price = view.ask if buy else view.bid  # prix d'entrée
    assert price is not None
    tp1, first, stop = trade.tp1_price, trade.first_price or trade.entry_price, trade.stop_loss

    remaining = [f for f in trade.deferred if f.due > now]
    actions: list[Action] = []
    notes: list[str] = []
    for fraction in due:
        reached_tp1 = price >= tp1 if buy else price <= tp1
        reached_target = price >= fraction.take_profit if buy else price <= fraction.take_profit
        better = price < first if buy else price > first
        beyond_sl = bool(stop) and (price <= stop if buy else price >= stop)
        if trade.safe_zone_active or reached_tp1 or reached_target or beyond_sl or not better:
            notes.append(
                f"Fraction différée {fraction.label} annulée : prix {price} non plus avantageux que la 1ère "
                f"fraction ({first}) ou TP1 ({tp1}) proche"
            )
            continue
        remaining.append(fraction)  # reste en suivi tant que l'ouverture n'est pas confirmée
        actions.append(OpenFraction(fraction))
    return trade.replace(deferred=tuple(remaining)), tuple(actions), tuple(notes)


def evaluate(trade: TrackedTrade, view: TradeView, now: float, params: TradingParams) -> TrackingDecision:
    """Décide des actions d'un cycle de suivi pour un trade."""
    if view.tp1_open is None or view.tp2_open is None:
        return TrackingDecision(trade, notes=("positions_get en erreur : suivi reporté",))

    if not view.tp1_open:
        # TP1 fermé (TP atteint ou SL touché) : plus de fractions ni d'ordres en attente ; TP2 au break-even (si activé).
        be_wanted = bool(view.tp2_open and trade.ticket_tp2 and params.be_auto_enabled)
        if be_wanted and params.be_offset_pips > 0 and view.point <= 0:
            return TrackingDecision(trade, notes=("spécifications du symbole indisponibles : break-even reporté",))
        notes = ("TP1 fermé : fractions différées annulées",) if trade.deferred else ()
        actions: list[Action] = []
        if trade.pending_tickets:
            actions.append(CancelOrders(trade.pending_tickets))
        if be_wanted:
            price = break_even_price(trade, params.be_offset_pips, view.point, view.digits)
            actions.append(MoveStop(trade.ticket_tp2, price))
        return TrackingDecision(trade.replace(deferred=()), tuple(actions), finalize=True, notes=notes)

    if view.bid is None or view.ask is None:
        return TrackingDecision(trade, notes=("tick indisponible : suivi reporté",))

    trade, close, notes = _safe_zone(trade, view, params)
    if close is not None:
        return TrackingDecision(trade, (close,), finalize=True, notes=notes)
    if notes:  # zone sûre activée ce cycle : les fractions seront traitées au cycle suivant
        return TrackingDecision(trade, notes=notes)
    trade, actions_deferred, notes = _process_deferred(trade, view, now)
    return TrackingDecision(trade, actions_deferred, notes=notes)


def apply_fraction_result(
    trade: TrackedTrade, fraction: DeferredFraction, *, ticket: int = 0, margin_error: bool = False,
    max_retries: int = 3,
) -> tuple[TrackedTrade, str]:
    """Met à jour le trade après une tentative d'ouverture de fraction ; retourne (trade, message)."""
    others = tuple(f for f in trade.deferred if f.label != fraction.label)
    if ticket:
        fields: dict[str, object] = {"deferred": others, "pending_tickets": trade.pending_tickets + (ticket,)}
        if fraction.role == "TP2":
            fields["ticket_tp2"] = ticket
        return trade.replace(**fields), f"Fraction différée {fraction.label} exécutée : ticket #{ticket}"
    if margin_error:
        return trade.replace(deferred=()), "[Marge insuffisante] Annulation des fractions différées pour ce compte"
    retries = fraction.retries + 1
    if retries >= max_retries:
        return trade.replace(deferred=others), f"Fraction différée {fraction.label} abandonnée après {retries} échecs"
    retried = DeferredFraction(
        fraction.label, fraction.lots, fraction.due, fraction.take_profit, fraction.role, retries
    )
    return trade.replace(deferred=others + (retried,)), f"Fraction différée {fraction.label} : échec {retries}/{max_retries}"


# --------------------------------------------------------------------------- stop loss par message

@dataclass(frozen=True)
class SlPlan:
    moves: tuple[tuple[PositionInfo, float], ...]  # (position, nouveau SL arrondi)
    matched: int  # positions du compte concernées (déjà à la bonne valeur incluses)


def plan_sl_update(
    positions: Sequence[PositionInfo], new_sl: float, magic: int, digits_of: Callable[[str], int]
) -> SlPlan:
    """Positions du bot (magic number) dont le SL doit changer ; celles déjà à la valeur demandée sont ignorées."""
    mine = [p for p in positions if p.magic == magic]
    moves = []
    for position in mine:
        target = round(new_sl, digits_of(position.symbol))
        if round(position.stop_loss, digits_of(position.symbol)) != target:
            moves.append((position, target))
    return SlPlan(tuple(moves), len(mine))


def apply_sl_update(trade: TrackedTrade, new_sl: float) -> TrackedTrade:
    """Le trade suivi adopte le nouveau SL (utilisé aussi pour les fractions différées à venir)."""
    return trade.replace(stop_loss=new_sl)


# --------------------------------------------------------------------------- fermeture d'urgence

def select_emergency_targets(
    positions: Sequence[PositionInfo], orders: Sequence[PendingOrderInfo], magic: int
) -> tuple[tuple[int, ...], tuple[int, ...]]:
    """(tickets de positions à fermer, tickets d'ordres à annuler) : uniquement ceux du bot (magic number)."""
    return (
        tuple(p.ticket for p in positions if p.magic == magic),
        tuple(o.ticket for o in orders if o.magic == magic),
    )
