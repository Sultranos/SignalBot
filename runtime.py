"""Runtime : assemble Engine + Broker + Telegram + flux Yahoo + boucle de suivi, hors de l'interface.

Deux exécutions indépendantes, chacune dans son thread asyncio :
  - `background` (dès le lancement de l'application) : flux de marché et suivi des trades (zone sûre, break-even,
    fractions). La pause de l'écoute ne l'arrête JAMAIS : un trade ouvert reste protégé.
  - `listen` (START / PAUSE) : réception des signaux Telegram.
Implémente le `RuntimePort` de `v2.ui.controllers` sans dépendre de l'interface.
"""
from __future__ import annotations

import asyncio
import dataclasses
import logging
import threading
from pathlib import Path
from typing import Any, Awaitable, Callable, Sequence

from v2.brokers.base import Broker, TerminalCheck
from v2.config.profiles import AccountValidationError
from v2.config.settings import DEFAULT_MAGIC_NUMBER, Settings
from v2.core import events as ev
from v2.core.engine import Engine
from v2.core.events import EventBus
from v2.core.models import AccountConfig
from v2.market.yahoo import YahooMarketFeed
from v2.signals.symbols import resolve_broker_symbol
from v2.signals.telegram_source import TelegramSource, TelegramSourceError
from v2.storage import SqliteStorage

logger = logging.getLogger(__name__)

TRACK_ACTIVE_S = 1.0  # intervalle de suivi avec un trade ouvert
TRACK_IDLE_S = 5.0  # sans trade : aucune requête broker, simple lecture locale


class AsyncRunner:
    """Une coroutine dans un thread dédié, arrêtable sans bloquer (l'interface ne doit jamais geler)."""

    def __init__(self, name: str, factory: Callable[[asyncio.Event], Awaitable[None]],
                 on_error: Callable[[BaseException], None] | None = None) -> None:
        self._name, self._factory, self._on_error = name, factory, on_error
        self._thread: threading.Thread | None = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self._stop: asyncio.Event | None = None
        self._stop_requested = False

    @property
    def running(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    @property
    def stopping(self) -> bool:
        return self.running and self._stop_requested

    def start(self) -> None:
        if self.running:
            return
        self._stop_requested = False
        ready = threading.Event()
        self._thread = threading.Thread(target=self._main, args=(ready,), name=self._name, daemon=True)
        self._thread.start()
        ready.wait(5)

    def _main(self, ready: threading.Event) -> None:
        async def run() -> None:
            self._loop, self._stop = asyncio.get_running_loop(), asyncio.Event()
            ready.set()
            await self._factory(self._stop)

        try:
            asyncio.run(run())
        except BaseException as exc:
            ready.set()
            logger.exception("Tâche %s arrêtée sur une erreur", self._name)
            if self._on_error is not None:
                self._on_error(exc)
        finally:
            self._loop = self._stop = None

    def stop(self) -> None:
        """Demande l'arrêt (non bloquant)."""
        loop, event = self._loop, self._stop
        if self.running and loop is not None and event is not None:
            self._stop_requested = True
            loop.call_soon_threadsafe(event.set)

    def join(self, timeout: float = 10.0) -> None:
        if self._thread is not None:
            self._thread.join(timeout)


class BotRuntime:
    def __init__(
        self, settings: Settings, storage: SqliteStorage, bus: EventBus, broker: Broker, *,
        code_callback: Callable[[], str] | None = None, password_callback: Callable[[], str] | None = None,
        source_factory: Callable[..., Any] = TelegramSource, feed_factory: Callable[..., Any] = YahooMarketFeed,
    ) -> None:
        self._settings, self._storage, self._bus, self._broker = settings, storage, bus, broker
        self._callbacks = (code_callback, password_callback)
        self._source_factory, self._feed_factory = source_factory, feed_factory
        self.engine = Engine(broker, storage, bus, settings.trading, resolve_symbol=self._resolve_symbol)
        self._listen = AsyncRunner("telegram-listener", self._listen_coro, self._listen_failed)
        self._background = AsyncRunner("background", self._background_coro)
        self._accounts_error = ""

    # ------------------------------------------------------------------ RuntimePort

    @property
    def listening(self) -> bool:
        return self._listen.running

    @property
    def stopping(self) -> bool:
        return self._listen.stopping

    def start(self) -> None:
        missing = self._settings.telegram.missing()
        if missing:
            self._error("Réglages Telegram manquants : " + ", ".join(missing) + " (Réglages > Telegram)")
            return
        self.start_background()
        self._listen.start()

    def stop(self) -> None:
        self._listen.stop()

    def start_background(self) -> None:
        """Flux de marché + suivi des trades : actifs tant que l'application tourne."""
        self._background.start()

    def close_all_positions(self) -> Any:
        return self.engine.close_all_positions(self._all_accounts())

    def warm_up_terminal(self, login: int) -> TerminalCheck:
        """Bouton TEST MT5 (bloquant, à appeler hors du thread Tk) : lance le terminal isolé du compte, vérifie la
        connexion et journalise solde, serveur et état Algo Trading. Lecture seule : aucun ordre."""
        account = self._storage.accounts.get(login, with_secrets=True)
        if account is not None:
            account = self._with_magic([account])[0]
        if account is None:
            check = TerminalCheck(login, False, error="compte introuvable")
            logger.error("[TEST MT5] compte #%s introuvable", login)
            return check
        if not account.password:
            check = TerminalCheck(login, False, error="mot de passe manquant")
        else:
            logger.info("[TEST MT5] %s %s #%s : démarrage du terminal isolé...", account.name, account.badge, login)
            check = self._broker.warm_up_terminal(account)
        self._log_check(account, check)
        return check

    @staticmethod
    def _log_check(account: AccountConfig, check: TerminalCheck) -> None:
        tag = f"[TEST MT5] {account.name} {account.badge} #{account.login}"
        if not check.ok or check.status is None:
            logger.error("%s : ÉCHEC - %s", tag, check.error or "terminal injoignable")
            return
        s = check.status
        cold = " (premier démarrage à froid : dossiers internes générés)" if check.cold_start else ""
        ping = f" · ping {s.ping_ms:g} ms" if s.ping_ms is not None else ""
        logger.info("%s : connecté%s", tag, cold)
        logger.info("%s : serveur %s · solde %.2f %s · équité %.2f%s · Algo Trading %s", tag, s.server, s.balance,
                    s.currency, s.equity, ping, "ACTIVÉ" if s.algo_trading else "DÉSACTIVÉ")
        if not s.algo_trading:
            logger.warning("%s : Algo Trading est DÉSACTIVÉ dans le terminal isolé : MT5 refusera les ordres "
                           "(retcode 10027). Activez-le (bouton « Algo Trading »).", tag)

    def apply_settings(self, settings: Settings) -> None:
        """Nouveaux réglages : pris en compte au signal suivant ; les identifiants Telegram exigent un redémarrage de l'écoute."""
        self._settings = settings
        self.engine.set_params(settings.trading)
        set_terminal = getattr(self._broker, "set_base_terminal", None)
        if set_terminal is not None:
            set_terminal(settings.base_terminal)  # pris en compte par les prochains workers

    def shutdown(self) -> None:
        self._listen.stop()
        self._background.stop()
        self._listen.join(10)
        self._background.join(10)
        self._broker.shutdown()

    # ------------------------------------------------------------------ comptes

    def accounts(self) -> list[AccountConfig]:
        """Comptes actifs pour un signal ; la validation est bloquante (un compte invalide interdit tout trade)."""
        try:
            accounts = self._storage.accounts.load_active()
        except AccountValidationError as exc:
            if str(exc) != self._accounts_error:
                self._accounts_error = str(exc)
                self._error("Comptes refusés, aucun trade possible : " + str(exc))
            return []
        self._accounts_error = ""
        return self._with_magic(accounts)

    def _with_magic(self, accounts: Sequence[AccountConfig]) -> list[AccountConfig]:
        """Le magic number réglé (MT5_MAGIC_NUMBER) remplace celui des comptes restés sur la valeur par défaut."""
        magic = self._settings.mt5_magic_number
        return [dataclasses.replace(a, magic_number=magic) if a.magic_number == DEFAULT_MAGIC_NUMBER else a for a in accounts]

    def _all_accounts(self) -> list[AccountConfig]:
        """Tous les comptes (même désactivés) : un trade ouvert doit rester suivi et l'urgence doit tout couvrir."""
        return self._with_magic([a for a in self._storage.accounts.list(with_secrets=True) if a.password])

    def _resolve_symbol(self, name: str) -> str:
        return resolve_broker_symbol(name, self._settings.symbol_overrides)

    def _error(self, message: str) -> None:
        logger.error(message)
        self._bus.publish(ev.TradeUpdated(login=0, account="SYSTÈME", message=message, level="ERROR"))

    # ------------------------------------------------------------------ tâches asynchrones

    async def _listen_coro(self, stop: asyncio.Event) -> None:
        prepare = getattr(self._broker, "prepare", None)
        if prepare is not None:
            await asyncio.to_thread(prepare, self._all_accounts())  # instances isolées prêtes avant le 1er signal
        code, password = self._callbacks
        source = self._source_factory(
            self._settings.telegram, self.engine, self.accounts, self._bus,
            session_path=Path(self._settings.data_dir) / "telegram_v2", code_callback=code, password_callback=password,
            filters=lambda: self._settings.filters,  # relus à chaque message : réglages appliqués à chaud
        )
        await source.run(stop)

    def _listen_failed(self, exc: BaseException) -> None:
        if isinstance(exc, TelegramSourceError):
            self._error(str(exc))

    async def _background_coro(self, stop: asyncio.Event) -> None:
        feed = self._feed_factory(self._bus)
        await asyncio.gather(feed.run(stop), self._tracking_loop(stop))

    async def _tracking_loop(self, stop: asyncio.Event) -> None:
        while not stop.is_set():
            remaining = 0
            try:
                has_trades = bool(await asyncio.to_thread(self._storage.trades.list_open))
                accounts: Sequence[AccountConfig] = self._all_accounts() if has_trades else []
                remaining = await asyncio.to_thread(self.engine.track_once, accounts)
            except Exception:
                logger.exception("Erreur du suivi des positions")
            try:
                await asyncio.wait_for(stop.wait(), TRACK_ACTIVE_S if remaining else TRACK_IDLE_S)
            except asyncio.TimeoutError:
                pass
