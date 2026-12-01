"""Session MT5 : connexion avec retries IPC, validation du compte et implémentation de `BrokerSession`.

Usage : `with Mt5Session.open(mt5, account, exe, policy) as session:` ; la session se ferme (`mt5.shutdown`)
à la sortie du bloc, même en cas d'exception. Le worker, lui, la garde ouverte tant qu'un trade est suivi.
"""
from __future__ import annotations

import logging
import os
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Callable

from v2.brokers.base import BrokerSession, TerminalStatus
from v2.brokers.mt5 import orders
from v2.core.models import (
    AccountConfig, AccountState, Candle, OrderRequest, OrderResult, PendingOrderInfo, PositionInfo, Side, SymbolSpec, Tick,
)

logger = logging.getLogger(__name__)

IPC_CODES = frozenset({-10001, -10004, -10005})
ERROR_HINTS = {
    -2: "argument invalide (chemin, login ou serveur)", -5: "terminal MT5 introuvable",
    -6: "authentification refusée (login / mot de passe / serveur)",
    -10001: "IPC : terminal injoignable (processus MT5 bloqué ou absent)",
    -10004: "IPC : envoi impossible vers le terminal",
    -10005: "IPC : le terminal n'a pas répondu à temps (démarrage lent ou terminal occupé)",
}
REFERENCE_SYMBOL = "EURUSD"
PING_UNMEASURED_US = 10_000_000  # valeur de `terminal_info().ping_last` tant que le ping n'a pas été mesuré


class ConnectionFailed(RuntimeError):
    def __init__(self, message: str, code: int = 0) -> None:
        super().__init__(message)
        self.code = code


@dataclass(frozen=True)
class ConnectionPolicy:
    timeout_ms: int = 30000
    retries: int = 2
    retry_delay_s: float = 3.0
    cleanup_pause_s: float = 2.0
    link_wait_s: float = 15.0
    close_deviation: int = 20  # tolérance de prix des fermetures au marché (zone sûre, urgence)
    cold_start_timeout_ms: int = 90000  # timeout de `initialize` au premier démarrage à froid d'une instance
    cold_link_wait_s: float = 45.0  # attente de la liaison serveur après un démarrage à froid
    cold_retry_delay_s: float = 10.0  # attente avant de se rattacher à un terminal qui démarre encore

    def attempt_budget_s(self, cold: bool) -> float:
        """Durée maximale d'une connexion complète (tous les essais) : sert à dimensionner le délai d'une tâche."""
        timeout_s = max(self.timeout_ms, self.cold_start_timeout_ms if cold else 0) / 1000
        link = max(self.link_wait_s, self.cold_link_wait_s if cold else 0)
        delay = self.cold_retry_delay_s if cold else self.retry_delay_s
        return (timeout_s + link + delay) * (self.retries + 1 + (1 if cold else 0))


def validate_credentials(account: AccountConfig) -> list[str]:
    """Problèmes bloquants avant même d'appeler MT5 (login entier, serveur propre, mot de passe présent)."""
    problems = []
    if isinstance(account.login, bool) or not isinstance(account.login, int) or account.login <= 0:
        problems.append("login invalide")
    if not account.server or account.server != account.server.strip():
        problems.append("serveur vide ou avec espaces")
    if not account.password:
        problems.append("mot de passe manquant")
    return problems


def format_error(mt5: Any) -> str:
    code, message = mt5.last_error()
    hint = ERROR_HINTS.get(code)
    return f"code={code} ({message}){' - ' + hint if hint else ''}"


def initialize_kwargs(account: AccountConfig, exe_path: str, timeout_ms: int, portable: bool = True) -> dict[str, Any]:
    """Arguments de `mt5.initialize`, ceux de la V1 (`mt5_connect.build_kwargs`) : login entier, mot de passe texte,
    serveur nettoyé, timeout, chemin normalisé et `portable` (True pour une instance isolée, lancée avec /portable ;
    False pour le terminal standard, qui garde son répertoire de données utilisateur)."""
    return {
        "login": int(account.login), "password": str(account.password), "server": str(account.server).strip(),
        "timeout": timeout_ms, "path": os.path.normpath(str(exe_path).strip().strip('"')), "portable": portable,
    }


class Mt5Session(BrokerSession):
    def __init__(self, mt5: Any, account: AccountConfig, policy: ConnectionPolicy | None = None,
                 aborted: Callable[[], bool] = lambda: False, sleep: Callable[[float], None] = time.sleep) -> None:
        self._mt5, self.account, self._policy = mt5, account, policy or ConnectionPolicy()
        self._aborted, self._sleep = aborted, sleep
        self._last_symbol: str | None = None
        self._open = False

    # ------------------------------------------------------------------ connexion

    @classmethod
    def open(cls, mt5: Any, account: AccountConfig, exe_path: str, policy: ConnectionPolicy | None = None, *,
             on_ipc_error: Callable[[], bool] | None = None, aborted: Callable[[], bool] = lambda: False,
             sleep: Callable[[float], None] = time.sleep, monotonic: Callable[[], float] = time.monotonic,
             cold_start: bool = False, portable: bool = True) -> "Mt5Session":
        """Connecte le terminal du compte. `on_ipc_error()` retourne True si un terminal résiduel a été fermé.

        `cold_start` : premier démarrage de l'instance, le timeout passe à `cold_start_timeout_ms` (jamais moins que
        `timeout_ms`). `portable=True` : instance isolée lancée en mode portable (`/portable`) dans son dossier privé ;
        `portable=False` : terminal standard en mode normal (données dans AppData, serveurs déjà enregistrés).
        """
        policy = policy or ConnectionPolicy()
        problems = validate_credentials(account)
        if problems:
            raise ConnectionFailed(f"compte {account.login} invalide : {', '.join(problems)}")
        timeout_ms = max(policy.timeout_ms, policy.cold_start_timeout_ms) if cold_start else policy.timeout_ms
        if cold_start:
            logger.info("[%s] Premier démarrage à froid du terminal isolé : timeout %d s", account.name, timeout_ms // 1000)
        kwargs = initialize_kwargs(account, exe_path, timeout_ms, portable)
        attempts = policy.retries + 1 + (1 if cold_start else 0)  # un essai de plus : le 1er démarrage est lent
        delay = policy.cold_retry_delay_s if cold_start else policy.retry_delay_s
        ipc_failures = 0
        for attempt in range(1, attempts + 1):
            if mt5.initialize(**kwargs):
                break
            code = mt5.last_error()[0]
            logger.error("[%s] mt5.initialize échec (essai %d/%d) : %s", account.name, attempt, attempts, format_error(mt5))
            mt5.shutdown()  # ferme seulement le lien Python : le processus terminal64.exe lancé continue de démarrer
            if code not in IPC_CODES or attempt == attempts:
                raise ConnectionFailed(f"connexion impossible : {ERROR_HINTS.get(code, 'erreur MT5')} (code {code})", code)
            ipc_failures += 1
            # 1re erreur IPC : le terminal a été lancé mais démarre encore (ou n'a pas pu l'être) : on ATTEND puis on
            # relance `initialize`, qui s'y rattache. Un terminal n'est fermé qu'à la 2e erreur IPC consécutive.
            if ipc_failures >= 2 and on_ipc_error is not None and on_ipc_error():
                logger.warning("[Nettoyage IPC] Fermeture du processus MT5 résiduel avant nouvelle tentative...")
                sleep(policy.cleanup_pause_s)
            else:
                logger.info("[%s] Terminal en cours de démarrage : attente de %.0f s avant le nouvel essai", account.name, delay)
                sleep(delay)

        session = cls(mt5, account, policy, aborted, sleep)
        session._open = True
        try:
            session._verify(monotonic, policy.cold_link_wait_s if cold_start else policy.link_wait_s)
        except BaseException:
            session.close()
            raise
        logger.info("[%s] Session MT5 ouverte (%s)", account.name, account.server)
        return session

    def _verify(self, monotonic: Callable[[], float], link_wait_s: float) -> None:
        deadline = monotonic() + max(link_wait_s, self._policy.link_wait_s)
        while True:
            info = self._mt5.terminal_info()
            if info is not None and info.connected:
                break
            if monotonic() >= deadline:
                raise ConnectionFailed(f"terminal non relié au serveur '{self.account.server}'")
            self._sleep(0.5)
        state = self._mt5.account_info()
        if state is None or int(state.login) != self.account.login:
            raise ConnectionFailed(f"terminal ouvert sur un autre compte ({getattr(state, 'login', None)})")

    def is_alive(self) -> bool:
        if not self._open:
            return False
        info, state = self._mt5.terminal_info(), self._mt5.account_info()
        return bool(info is not None and info.connected and state is not None and int(state.login) == self.account.login)

    def close(self) -> None:
        if self._open:
            self._open = False
            self._mt5.shutdown()

    def __enter__(self) -> "Mt5Session":
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    @property
    def aborted(self) -> bool:
        return self._aborted()

    # ------------------------------------------------------------------ lecture

    def terminal_status(self) -> TerminalStatus | None:
        info, account = self._mt5.terminal_info(), self._mt5.account_info()
        if info is None or account is None:
            return None
        ping = getattr(info, "ping_last", None)  # microsecondes ; 10 000 000 = pas encore mesuré
        ping_ms = round(ping / 1000, 1) if ping and 0 < ping < PING_UNMEASURED_US else None
        return TerminalStatus(
            login=int(account.login), server=str(getattr(account, "server", "") or self.account.server),
            balance=float(account.balance), equity=float(account.equity), currency=str(account.currency),
            algo_trading=bool(info.trade_allowed), ping_ms=ping_ms)

    def account_state(self, symbol: str | None = None) -> AccountState | None:
        info = self._mt5.account_info()
        if info is None:
            return None
        return AccountState(float(info.equity), float(info.balance), str(info.currency), self._server_date(symbol))

    def _server_date(self, symbol: str | None) -> str:
        """Date serveur (heure serveur lue comme UTC « naïf ») : dernier tick, sinon dernière bougie M1."""
        for candidate in dict.fromkeys(s for s in (symbol, self._last_symbol, REFERENCE_SYMBOL) if s):
            self._mt5.symbol_select(candidate, True)
            tick = self._mt5.symbol_info_tick(candidate)
            stamp = int(tick.time) if tick is not None and tick.time > 0 else 0
            if not stamp:
                rates = self._mt5.copy_rates_from_pos(candidate, self._mt5.TIMEFRAME_M1, 0, 1)
                stamp = int(rates[0]["time"]) if rates is not None and len(rates) else 0
            if stamp:
                return datetime.fromtimestamp(stamp, tz=timezone.utc).date().isoformat()
        return ""

    def symbol_spec(self, symbol: str) -> SymbolSpec | None:
        if not self._mt5.symbol_select(symbol, True):
            return None
        info = self._mt5.symbol_info(symbol)
        if info is None:
            return None
        self._last_symbol = symbol
        return SymbolSpec(float(info.volume_min), float(info.volume_max), float(info.volume_step),
                          float(info.point), int(info.digits))

    def tick(self, symbol: str) -> Tick | None:
        tick = self._mt5.symbol_info_tick(symbol)
        return Tick(float(tick.bid), float(tick.ask), float(tick.time)) if tick is not None else None

    def loss_per_lot(self, side: Side, symbol: str, entry: float, stop: float) -> float | None:
        kind = self._mt5.ORDER_TYPE_BUY if side is Side.BUY else self._mt5.ORDER_TYPE_SELL
        profit = self._mt5.order_calc_profit(kind, symbol, 1.0, entry, stop)
        return abs(float(profit)) if profit is not None and profit < 0 else None

    def is_position_open(self, ticket: int) -> bool | None:
        positions = self._mt5.positions_get(ticket=ticket)
        return None if positions is None else len(positions) > 0

    def open_positions(self, symbol: str | None = None) -> list[PositionInfo] | None:
        raw = self._mt5.positions_get(symbol=symbol) if symbol else self._mt5.positions_get()
        if raw is None:
            return None
        buy = self._mt5.POSITION_TYPE_BUY
        return [PositionInfo(int(p.ticket), p.symbol, Side.BUY if p.type == buy else Side.SELL, float(p.volume),
                             float(p.sl), float(p.tp), int(p.magic)) for p in raw]

    def pending_orders(self) -> list[PendingOrderInfo] | None:
        raw = self._mt5.orders_get()
        return None if raw is None else [PendingOrderInfo(int(o.ticket), o.symbol, int(o.magic)) for o in raw]

    def candles(self, symbol: str, count: int = 16) -> list[Candle] | None:
        rates = self._mt5.copy_rates_from_pos(symbol, self._mt5.TIMEFRAME_M5, 0, count)
        if rates is None or len(rates) == 0:
            return None
        return [Candle(int(r["time"]), float(r["open"]), float(r["high"]), float(r["low"]), float(r["close"]),
                       int(r["tick_volume"])) for r in rates]

    # ------------------------------------------------------------------ ordres

    def send(self, request: OrderRequest) -> OrderResult:
        info = self._mt5.symbol_info(request.symbol)
        if info is None:
            return OrderResult(False, message=f"symbole {request.symbol} introuvable")

        def fresh_price() -> float | None:
            tick = self._mt5.symbol_info_tick(request.symbol)
            if tick is None:
                return None
            return float(tick.ask if request.side is Side.BUY else tick.bid)

        return orders.send_order(self._mt5, request, info, fresh_price, self._sleep)

    def close_position(self, ticket: int) -> OrderResult:
        return orders.close_position(self._mt5, ticket, self._policy.close_deviation, self.account.magic_number)

    def cancel_order(self, ticket: int) -> OrderResult:
        return orders.cancel_order(self._mt5, ticket)

    def modify_stop(self, ticket: int, price: float) -> OrderResult:
        return orders.modify_stop(self._mt5, ticket, price)
