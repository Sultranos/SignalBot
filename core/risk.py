"""Gestion du risque : garde de drawdown journalier, taille de lot et découpage TP1/TP2 (logique V1 nettoyée).

Les données de marché (équité, perte par lot, spécifications du symbole) sont fournies par l'appelant :
ce module ne connaît pas le broker.
"""
from __future__ import annotations

import logging
import re
from dataclasses import dataclass, replace
from datetime import date, datetime, time
from decimal import Decimal

from v2.core.models import (
    AccountConfig, AccountState, RiskDecision, RiskMode, RiskState, Signal, SymbolSpec, Tick, TradingParams,
)

logger = logging.getLogger(__name__)

TP2_SHARE = 0.30  # part du lot réservée au TP2 (mode standard, 2 TP ou plus)
LAYER_SHARE = 0.30  # part du lot TP1 de chacune des 2 fractions différées (layering)


def floor_to_step(value: float, step: float) -> float:
    """Arrondit vers le bas au multiple de step, sans erreur IEEE 754."""
    dec_step = Decimal(str(step))
    return float((Decimal(str(value)) // dec_step) * dec_step)


# --------------------------------------------------------------------------- drawdown journalier

@dataclass(frozen=True)
class DrawdownVerdict:
    state: RiskState
    drawdown_pct: float
    allowed: bool
    reason: str = ""


def _is_newer_date(server_date: str, saved_date: str) -> bool:
    """True si server_date est postérieure ; une date enregistrée illisible force le reset."""
    try:
        return date.fromisoformat(server_date) > date.fromisoformat(saved_date)
    except ValueError:
        return True


def check_daily_drawdown(
    previous: RiskState | None, login: int, account: AccountState, max_daily_drawdown_pct: float
) -> DrawdownVerdict:
    """Met à jour l'état journalier puis autorise ou bloque le trade (verrou de la journée une fois atteint)."""
    try:
        date.fromisoformat(account.server_date)
    except ValueError:
        fallback = previous or RiskState(login, "", account.equity)
        return DrawdownVerdict(fallback, 0.0, False, "Date serveur indisponible")

    state = previous
    if state is None or _is_newer_date(account.server_date, state.server_date):
        state = RiskState(login, account.server_date, account.equity, False)
        logger.info("[%s] Nouvelle journée serveur %s : equity de départ %.2f", login, account.server_date, account.equity)
    if state.start_of_day_equity <= 0:
        return DrawdownVerdict(state, 0.0, False, "start_of_day_equity invalide")

    drawdown = (state.start_of_day_equity - account.equity) / state.start_of_day_equity * 100
    if drawdown >= max_daily_drawdown_pct or state.daily_lockout:
        state = replace(state, daily_lockout=True)
        return DrawdownVerdict(
            state, drawdown, False, f"Drawdown journalier max atteint (>= {max_daily_drawdown_pct}%)"
        )
    return DrawdownVerdict(state, drawdown, True)


# --------------------------------------------------------------------------- filtres avant exécution

def parse_hours_range(raw: str) -> tuple[time, time]:
    """"HH:MM-HH:MM" -> (début, fin) ; ValueError avec un message clair si le format est invalide."""
    match = re.fullmatch(r"\s*(\d{1,2}):(\d{2})\s*-\s*(\d{1,2}):(\d{2})\s*", raw or "")
    if match is None:
        raise ValueError("format attendu HH:MM-HH:MM (ex: 08:00-21:00)")
    h1, m1, h2, m2 = (int(g) for g in match.groups())
    if h1 > 23 or h2 > 23 or m1 > 59 or m2 > 59:
        raise ValueError("heure invalide (de 00:00 à 23:59)")
    if (h1, m1) == (h2, m2):
        raise ValueError("le début et la fin doivent différer")
    return time(h1, m1), time(h2, m2)


def within_hours(now: time, start: time, end: time) -> bool:
    """Début inclus, fin exclue ; une plage qui passe minuit (22:00-06:00) est gérée."""
    return start <= now < end if start < end else (now >= start or now < end)


def trading_hours_block(params: TradingParams, now: datetime) -> str:
    """Raison du rejet d'un signal hors de la plage horaire configurée, ou "" s'il peut être traité."""
    if not params.trading_hours_enabled:
        return ""
    try:
        start, end = parse_hours_range(params.trading_hours_range)
    except ValueError as exc:
        return f"[FILTRE] Plage horaire invalide ({exc}) : signal refusé par sécurité"
    if within_hours(now.time(), start, end):
        return ""
    return f"[FILTRE] Hors plage horaire de trading ({params.trading_hours_range}, il est {now:%H:%M})"


def spread_block(params: TradingParams, tick: Tick, point: float) -> str:
    """Raison du rejet si le spread dépasse `max_spread_points` (0 = filtre désactivé), sinon ""."""
    if params.max_spread_points <= 0 or point <= 0:
        return ""
    spread = round((tick.ask - tick.bid) / point, 6)  # arrondi : 30.000000000004 ne doit pas dépasser 30
    if spread <= params.max_spread_points:
        return ""
    return f"[FILTRE] Spread trop élevé : {spread:.0f} pts > {params.max_spread_points} pts"


# --------------------------------------------------------------------------- taille de lot

def positions_in_engaged_mode(take_profits: int) -> int:
    """Positions du mode engagé : 1 immédiate + fraction TP1 différée (+ fraction TP2 s'il y a 2 TP)."""
    return 3 if take_profits >= 2 else 2


def size_trade(
    signal: Signal,
    account: AccountConfig,
    params: TradingParams,
    spec: SymbolSpec,
    *,
    equity: float,
    entry_price: float,
    loss_per_lot: float | None,
    drawdown_pct: float = 0.0,
) -> RiskDecision:
    """Calcule les lots. `loss_per_lot` : perte (montant positif, devise du compte) d'1 lot entre entrée et SL."""

    def reject(reason: str, **fields: float) -> RiskDecision:
        logger.warning("[%s] Trade rejeté : %s", account.login, reason)
        return RiskDecision.reject(reason, mode=params.risk_mode, drawdown_pct=drawdown_pct, **fields)

    if equity <= 0:
        return reject("Equity invalide")
    if entry_price <= 0:
        return reject("Prix de marché invalide")
    if entry_price == signal.stop_loss:
        return reject("Distance au SL nulle")
    if spec.volume_step <= 0 or spec.volume_min <= 0 or spec.volume_max < spec.volume_min:
        return reject(f"Métadonnées de {signal.trade_symbol} invalides")
    if loss_per_lot is None or loss_per_lot <= 0:
        return reject("Calcul de la perte par lot impossible ou SL invalide")

    n_tps = len(signal.take_profits)
    cap = account.max_risk_per_trade_pct
    engaged = params.risk_mode is RiskMode.ENGAGED
    positions = positions_in_engaged_mode(n_tps) if engaged else 1
    per_position = min(params.fixed_trade_risk_pct, cap / positions) if engaged else cap
    capped = engaged and per_position < params.fixed_trade_risk_pct
    if not 0 < per_position < 100:
        return reject("Le pourcentage de risque doit être dans ]0, 100[")

    risk_amount = equity * per_position / 100
    lots = floor_to_step(risk_amount / loss_per_lot, spec.volume_step)
    if lots < spec.volume_min:
        return reject("Taille de lot inférieure au minimum broker", risk_amount=risk_amount)
    lots = min(lots, floor_to_step(spec.volume_max, spec.volume_step))

    common = dict(
        approved=True, mode=params.risk_mode, drawdown_pct=drawdown_pct, risk_amount=risk_amount,
        risk_pct_per_position=per_position, total_risk_pct=per_position * positions, capped=capped,
    )
    if engaged:
        lots_tp1, lots_tp2 = 2 * lots, (lots if n_tps >= 2 else 0.0)
        return RiskDecision(
            lots_total=round(lots_tp1 + lots_tp2, 8), lots_tp1=lots_tp1, lots_tp2=lots_tp2, position_lots=lots, **common
        )

    lots_tp1, lots_tp2 = lots, 0.0
    if n_tps >= 2:
        candidate = floor_to_step(lots * TP2_SHARE, spec.volume_step)
        remainder = floor_to_step(lots - candidate, spec.volume_step)
        if candidate >= spec.volume_min and remainder >= spec.volume_min:
            lots_tp1, lots_tp2 = remainder, candidate
    layer_first = layer_deferred = 0.0
    wide = abs(signal.entry_max - signal.entry_min) >= params.layering_min_range_points * spec.point
    if lots_tp2 > 0 and wide:
        deferred = floor_to_step(lots_tp1 * LAYER_SHARE, spec.volume_step)
        first = floor_to_step(lots_tp1 - 2 * deferred, spec.volume_step)  # le reliquat d'arrondi reste dans la 1re fraction
        if deferred >= spec.volume_min and first >= spec.volume_min:
            layer_first, layer_deferred = first, deferred
    return RiskDecision(
        lots_total=lots, lots_tp1=lots_tp1, lots_tp2=lots_tp2,
        layer_first=layer_first, layer_deferred=layer_deferred, **common,
    )
