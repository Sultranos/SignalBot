"""Génération des ordres (mode standard / mode engagé, layering, fractions différées) : logique pure."""
from __future__ import annotations

from v2.core.models import (
    DeferredSpec, OrderKind, OrderPlan, OrderRequest, PlannedOrder, RiskDecision, RiskMode, Side, Signal,
    SymbolSpec, Tick, TradingParams,
)

ORDER_COMMENT = "TG-signal"  # MT5 tronque au-delà de 31 caractères


def resolve_entry_order(
    side: Side, entry_min: float, entry_max: float, tick: Tick, tolerance: float
) -> tuple[OrderKind, float]:
    """Marché si le prix est dans la zone d'entrée, sinon ordre en attente (limit ou stop) au bord de la zone."""
    if side.is_buy:
        if entry_min - tolerance <= tick.ask <= entry_max + tolerance:
            return OrderKind.MARKET, tick.ask
        if tick.ask > entry_max:
            return OrderKind.LIMIT, entry_max  # attend un repli vers la zone
        return OrderKind.STOP, entry_min  # attend une cassure haussière
    if entry_min - tolerance <= tick.bid <= entry_max + tolerance:
        return OrderKind.MARKET, tick.bid
    if tick.bid < entry_min:
        return OrderKind.LIMIT, entry_min  # attend un rebond vers la zone
    return OrderKind.STOP, entry_max  # attend une cassure baissière


def check_stops(side: Side, price: float, stop_loss: float, take_profit: float) -> str | None:
    """Message d'erreur si SL/TP sont incohérents avec le prix d'exécution, sinon None."""
    if side.is_buy:
        if not stop_loss < price:
            return f"Pour un BUY, le SL ({stop_loss}) doit être inférieur au prix actuel ({price})"
        if not take_profit > price:
            return f"Pour un BUY, le TP ({take_profit}) doit être supérieur au prix actuel ({price})"
    else:
        if not stop_loss > price:
            return f"Pour un SELL, le SL ({stop_loss}) doit être supérieur au prix actuel ({price})"
        if not take_profit < price:
            return f"Pour un SELL, le TP ({take_profit}) doit être inférieur au prix actuel ({price})"
    return None


def sniper_threshold(side: Side, entry_min: float, entry_max: float, zone_ratio: float) -> float | None:
    """Seuil de l'entrée sniper : BUY dans les `zone_ratio` inférieurs du range, SELL dans les supérieurs."""
    span = entry_max - entry_min
    if span <= 0:
        return None
    return entry_min + span * zone_ratio if side.is_buy else entry_max - span * zone_ratio


def sniper_accepts(side: Side, price: float, threshold: float) -> bool:
    return price <= threshold if side.is_buy else price >= threshold


def build_plan(signal: Signal, decision: RiskDecision, params: TradingParams, spec: SymbolSpec, tick: Tick) -> OrderPlan:
    """Ordres immédiats et fractions différées d'une décision de risque approuvée."""
    tps = signal.take_profits
    tp1 = tps[0]

    if decision.mode is RiskMode.ENGAGED:
        lots = decision.position_lots
        deferred = [DeferredSpec("TP1-P2", lots, params.layer_delay_2_s, tp1, "TP1")]
        if len(tps) >= 2:
            deferred.append(DeferredSpec("TP2-P3", lots, params.layer_delay_3_s, tps[1], "TP2"))
        # Le mode engagé entre toujours au marché, quelle que soit la position dans la zone.
        return OrderPlan(
            orders=(PlannedOrder("TP1-P1", lots, tp1, OrderKind.MARKET, None),),
            deferred=tuple(deferred), sniper=True, tp1_label="TP1-P1",
        )

    has_tp2 = decision.lots_tp2 > 0 and len(tps) >= 2
    if decision.layer_first > 0 and has_tp2:
        return OrderPlan(
            orders=(
                PlannedOrder("TP1-P1", decision.layer_first, tp1, OrderKind.MARKET, None),
                PlannedOrder("TP2", decision.lots_tp2, tps[1], OrderKind.MARKET, None),
            ),
            deferred=(
                DeferredSpec("TP1-P2", decision.layer_deferred, params.layer_delay_2_s, tp1, "TP1"),
                DeferredSpec("TP1-P3", decision.layer_deferred, params.layer_delay_3_s, tp1, "TP1"),
            ),
            sniper=True, tp1_label="TP1-P1", notes=("Layering 3 niveaux",),
        )

    kind, price = resolve_entry_order(
        signal.side, signal.entry_min, signal.entry_max, tick, tolerance=params.deviation * spec.point
    )
    orders = [PlannedOrder("TP1", decision.lots_tp1, tp1, kind, price)]
    if has_tp2:
        orders.append(PlannedOrder("TP2", decision.lots_tp2, tps[1], kind, price))
    return OrderPlan(orders=tuple(orders), sniper=kind is OrderKind.MARKET, tp1_label="TP1")


def with_sniper_price(plan: OrderPlan, price: float) -> OrderPlan:
    """Applique le prix de l'entrée sniper aux ordres marché qui avaient un prix fixé à la planification."""
    orders = tuple(
        PlannedOrder(o.label, o.lots, o.take_profit, o.kind, price)
        if (o.kind is OrderKind.MARKET and o.price is not None) else o
        for o in plan.orders
    )
    return OrderPlan(orders, plan.deferred, plan.sniper, plan.tp1_label, plan.notes)


def build_request(
    symbol: str, side: Side, stop_loss: float, kind: OrderKind, lots: float, price: float, take_profit: float,
    params: TradingParams, spec: SymbolSpec, magic: int,
) -> OrderRequest:
    """Requête d'ordre prête pour le broker (prix, SL et TP arrondis aux décimales du symbole)."""
    return OrderRequest(
        symbol=symbol, side=side, kind=kind, lots=lots,
        price=round(price, spec.digits), stop_loss=round(stop_loss, spec.digits),
        take_profit=round(take_profit, spec.digits), deviation=params.deviation, magic=magic,
        comment=ORDER_COMMENT,
    )
