"""Traduction des requêtes V2 en ordres MetaTrader 5 (module `mt5` injecté : testable sans terminal)."""
from __future__ import annotations

import logging
import time
from typing import Any, Callable

from v2.core.models import OrderKind, OrderRequest, OrderResult, Side

logger = logging.getLogger(__name__)

RETCODE_PLACED = 10008
RETCODE_DONE = 10009
RETCODE_REQUOTE = 10004
RETCODE_NO_MONEY = 10019
RETCODE_NO_CHANGES = 10025  # SL déjà à cette valeur
SUCCESS = (RETCODE_PLACED, RETCODE_DONE)
MAX_REQUOTE_RETRIES = 3
REQUOTE_DELAY_S = 0.2


def filling_mode(mt5: Any, info: Any, market: bool) -> int:
    """FOK/IOC selon le masque du symbole ; RETURN pour les ordres en attente."""
    if not market:
        return mt5.ORDER_FILLING_RETURN
    flags = int(info.filling_mode)  # masque : 1 = FOK, 2 = IOC (les constantes ORDER_FILLING_* n'en sont pas)
    if flags & 1:
        return mt5.ORDER_FILLING_FOK
    if flags & 2:
        return mt5.ORDER_FILLING_IOC
    return mt5.ORDER_FILLING_RETURN


def order_type(mt5: Any, side: Side, kind: OrderKind) -> int:
    table = {
        (Side.BUY, OrderKind.MARKET): mt5.ORDER_TYPE_BUY, (Side.SELL, OrderKind.MARKET): mt5.ORDER_TYPE_SELL,
        (Side.BUY, OrderKind.LIMIT): mt5.ORDER_TYPE_BUY_LIMIT, (Side.SELL, OrderKind.LIMIT): mt5.ORDER_TYPE_SELL_LIMIT,
        (Side.BUY, OrderKind.STOP): mt5.ORDER_TYPE_BUY_STOP, (Side.SELL, OrderKind.STOP): mt5.ORDER_TYPE_SELL_STOP,
    }
    return table[(side, kind)]


def build_request(mt5: Any, request: OrderRequest, info: Any) -> dict[str, Any]:
    market = request.kind is OrderKind.MARKET
    return {
        "action": mt5.TRADE_ACTION_DEAL if market else mt5.TRADE_ACTION_PENDING,
        "symbol": request.symbol,
        "volume": request.lots,
        "type": order_type(mt5, request.side, request.kind),
        "price": request.price,
        "sl": request.stop_loss,
        "tp": request.take_profit,
        "deviation": request.deviation,
        "magic": request.magic,
        "comment": request.comment,
        "type_time": mt5.ORDER_TIME_GTC,
        "type_filling": filling_mode(mt5, info, market),
    }


def _failure(mt5: Any, result: Any) -> OrderResult:
    if result is None:
        return OrderResult(False, message=f"order_send sans réponse : {mt5.last_error()}")
    return OrderResult(
        False, int(result.order or 0), float(result.price or 0.0), int(result.retcode),
        f"retcode {result.retcode} ({result.comment})", margin_error=int(result.retcode) == RETCODE_NO_MONEY,
    )


def send_order(
    mt5: Any, request: OrderRequest, info: Any, fresh_price: Callable[[], float | None],
    sleep: Callable[[float], None] = time.sleep,
) -> OrderResult:
    """Envoie l'ordre ; sur requote (ordre au marché), retente avec un prix rafraîchi. 10019 n'est jamais retenté."""
    payload = build_request(mt5, request, info)
    result: Any = None
    for attempt in range(1, MAX_REQUOTE_RETRIES + 2):
        logger.info("Envoi ordre (tentative %d) : %s", attempt, {k: payload[k] for k in ("symbol", "volume", "type", "price", "sl", "tp")})
        result = mt5.order_send(payload)
        if result is None:
            return _failure(mt5, None)
        logger.info("Réponse MT5 : retcode=%s comment=%s order=%s price=%s", result.retcode, result.comment, result.order, result.price)
        if int(result.retcode) != RETCODE_REQUOTE or attempt > MAX_REQUOTE_RETRIES:
            break
        sleep(REQUOTE_DELAY_S)
        if request.kind is OrderKind.MARKET:
            price = fresh_price()
            if price:
                payload["price"] = price
    if int(result.retcode) in SUCCESS:
        return OrderResult(True, int(result.order), float(result.price or request.price), int(result.retcode))
    return _failure(mt5, result)


def close_position(mt5: Any, ticket: int, deviation: int, magic: int) -> OrderResult:
    """Ferme la position au marché ; ok=True aussi si elle n'existe plus."""
    positions = mt5.positions_get(ticket=ticket)
    if positions is None:
        return OrderResult(False, ticket, message=f"positions_get({ticket}) en erreur : {mt5.last_error()}")
    if not positions:
        return OrderResult(True, ticket, message="déjà fermée")
    position = positions[0]
    tick, info = mt5.symbol_info_tick(position.symbol), mt5.symbol_info(position.symbol)
    if tick is None or info is None:
        return OrderResult(False, ticket, message=f"données de marché indisponibles pour {position.symbol}")
    is_buy = position.type == mt5.POSITION_TYPE_BUY
    result = mt5.order_send({
        "action": mt5.TRADE_ACTION_DEAL, "position": position.ticket, "symbol": position.symbol,
        "volume": position.volume, "type": mt5.ORDER_TYPE_SELL if is_buy else mt5.ORDER_TYPE_BUY,
        "price": tick.bid if is_buy else tick.ask, "deviation": deviation, "magic": magic,
        "comment": "SafeZone", "type_time": mt5.ORDER_TIME_GTC, "type_filling": filling_mode(mt5, info, True),
    })
    if result is not None and int(result.retcode) == RETCODE_DONE:
        return OrderResult(True, ticket, float(result.price or 0.0), RETCODE_DONE)
    return _failure(mt5, result)


def cancel_order(mt5: Any, ticket: int) -> OrderResult:
    """Annule un ordre en attente ; ok=True aussi s'il n'existe plus (déclenché ou déjà annulé)."""
    orders = mt5.orders_get(ticket=ticket)
    if orders is None:
        return OrderResult(False, ticket, message=f"orders_get({ticket}) en erreur : {mt5.last_error()}")
    if not orders:
        return OrderResult(True, ticket, message="ordre absent")
    result = mt5.order_send({"action": mt5.TRADE_ACTION_REMOVE, "order": ticket})
    if result is not None and int(result.retcode) == RETCODE_DONE:
        return OrderResult(True, ticket, retcode=RETCODE_DONE)
    return _failure(mt5, result)


def modify_stop(mt5: Any, ticket: int, price: float) -> OrderResult:
    """Place le SL d'une position en conservant son TP ; 10025 (aucun changement) est un succès."""
    positions = mt5.positions_get(ticket=ticket)
    if positions is None:
        return OrderResult(False, ticket, message=f"positions_get({ticket}) en erreur : {mt5.last_error()}")
    if not positions:
        return OrderResult(True, ticket, message="position absente")
    position = positions[0]
    result = mt5.order_send({
        "action": mt5.TRADE_ACTION_SLTP, "position": ticket, "symbol": position.symbol,
        "sl": price, "tp": position.tp, "magic": position.magic,
    })
    if result is not None and int(result.retcode) in (RETCODE_DONE, RETCODE_NO_CHANGES):
        return OrderResult(True, ticket, retcode=int(result.retcode))
    return _failure(mt5, result)
