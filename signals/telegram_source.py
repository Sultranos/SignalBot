"""Réception Telegram (Telethon) : filtres de sécurité, déduplication, reconnexion et arrêt propre.

Chaque message est traité de bout en bout : filtres -> parser -> `Engine` (déduplication `message.id` en base).
Les appels au moteur sont bloquants : ils s'exécutent dans un thread pour garder la boucle Telegram réactive.
"""
from __future__ import annotations

import asyncio
import inspect
import logging
import time
from pathlib import Path
from typing import Any, Callable, Iterable, Sequence

from v2.config.settings import SignalFilters, TelegramSettings
from v2.core import events as ev
from v2.core.engine import Engine
from v2.core.events import EventBus
from v2.core.models import AccountConfig
from v2.signals.parser import find_ignored_keyword, parse_signal, parse_sl_update

logger = logging.getLogger(__name__)

SOURCE_NAME = "telegram"
# Erreurs Telethon qu'aucune reconnexion ne peut résoudre (identifiants, session révoquée...), reconnues par leur nom.
FATAL_ERRORS = frozenset({
    "ApiIdInvalidError", "AuthKeyError", "AuthKeyUnregisteredError", "PhoneNumberInvalidError",
    "PasswordHashInvalidError", "SessionRevokedError", "UserDeactivatedError", "UserDeactivatedBanError",
})


class TelegramSourceError(RuntimeError):
    pass


def telethon_client_factory(session: Path | str, api_id: int, api_hash: str) -> Any:
    from telethon import TelegramClient  # import tardif : le reste du module n'en dépend pas
    return TelegramClient(str(session), api_id, api_hash, connection_retries=-1, retry_delay=2)


def telethon_new_message(**kwargs: Any) -> Any:
    from telethon import events
    return events.NewMessage(**kwargs)


def _normalize_sender(value: Any) -> str:
    text = str(value).strip().lstrip("@").casefold()
    return text[4:] if text.startswith("-100") and text[4:].isdigit() else text  # ID de canal : avec ou sans -100


async def sender_identifiers(message: Any) -> set[str]:
    """Identités de l'expéditeur (ID, @username, nom affiché, signature), normalisées pour la comparaison."""
    found: set[str] = set()

    def add(*values: Any) -> None:
        found.update(_normalize_sender(v) for v in values if v not in (None, ""))

    add(getattr(message, "sender_id", None), getattr(message, "post_author", None))
    sender = getattr(message, "sender", None)
    get_sender = getattr(message, "get_sender", None)
    if sender is None and callable(get_sender):
        try:
            sender = get_sender()
            sender = await sender if inspect.isawaitable(sender) else sender
        except Exception:
            logger.debug("Expéditeur illisible", exc_info=True)
            sender = None
    if sender is not None:
        names = [getattr(sender, attr, None) for attr in ("first_name", "last_name")]
        add(getattr(sender, "id", None), getattr(sender, "username", None), getattr(sender, "title", None),
            getattr(sender, "name", None), " ".join(n for n in names if n))
    return found


def sender_allowed(identities: set[str], allowed: Iterable[str]) -> bool:
    """Liste vide : tous les expéditeurs du canal sont acceptés ; sinon une identité doit correspondre (casse ignorée)."""
    wanted = {_normalize_sender(a) for a in allowed if a.strip()}
    return not wanted or bool(identities & wanted)


class TelegramSource:
    def __init__(
        self, settings: TelegramSettings, engine: Engine, accounts: Callable[[], Sequence[AccountConfig]], bus: EventBus,
        *, session_path: Path | str, code_callback: Callable[[], str] | None = None,
        password_callback: Callable[[], str] | None = None, client_factory: Callable[..., Any] = telethon_client_factory,
        new_message_event: Callable[..., Any] = telethon_new_message, max_message_age_s: float = 120.0,
        min_message_length: int = 10, reconnect_initial_s: float = 2.0, reconnect_max_s: float = 60.0,
        clock: Callable[[], float] = time.time, filters: Callable[[], SignalFilters] | None = None,
    ) -> None:
        self._settings, self._engine, self._accounts, self._bus = settings, engine, accounts, bus
        self._session_path = session_path
        self._code_callback, self._password_callback = code_callback, password_callback
        self._client_factory, self._new_message_event = client_factory, new_message_event
        self._max_age_s, self._min_length = max_message_age_s, min_message_length
        self._filters = filters or (lambda: SignalFilters(max_signal_age_s=int(self._max_age_s)))  # relu à chaque message
        self._backoff_initial_s, self._backoff_max_s = reconnect_initial_s, reconnect_max_s
        self._clock = clock
        self._lock: asyncio.Lock | None = None  # un signal à la fois, créé dans la boucle en cours

    # ------------------------------------------------------------------ messages

    async def handle_message(self, message: Any, text: str | None = None) -> None:
        """Applique les filtres puis confie le message au moteur ; ne lève jamais (la réception continue)."""
        try:
            await self._handle(message, (text if text is not None else getattr(message, "raw_text", "")) or "")
        except Exception:
            logger.exception("Erreur lors du traitement du message Telegram")

    async def _handle(self, message: Any, raw: str) -> None:
        message_id = int(message.id)
        signal_id = f"{SOURCE_NAME}:{self._settings.channel}:{message_id}"
        if getattr(message, "fwd_from", None) is not None:
            logger.info("Message %s ignoré (transféré)", message_id)
            return
        filters = self._filters()
        if self._is_stale(message, filters.max_signal_age_s):
            logger.warning("Message %s ignoré : trop ancien (rattrapage après reconnexion ?)", message_id)
            self._bus.publish(ev.SignalRejected(signal_id=signal_id, reason="Message trop ancien"))
            return
        text = raw.strip()
        if filters.allowed_senders and not sender_allowed(await sender_identifiers(message), filters.allowed_senders):
            logger.info("[FILTRE] Message ignoré : expéditeur non autorisé (message %s)", message_id)
            return
        keyword = find_ignored_keyword(text, filters.ignored_keywords)
        if keyword is not None:
            logger.info("[FILTRE] Message ignoré : mot-clé ignoré '%s' (message %s)", keyword, message_id)
            return
        lock = self._lock = self._lock or asyncio.Lock()

        update = parse_sl_update(text)  # un ajustement de SL est souvent une réponse courte : testé avant les filtres
        if update is not None:
            logger.info("------------------ AJUSTEMENT SL TELEGRAM ------------------")
            async with lock:
                await asyncio.to_thread(self._engine.handle_sl_update, update, self._accounts())
            return
        if getattr(message, "is_reply", False):
            logger.info("Message %s ignoré (réponse)", message_id)
            return
        if len(text) < self._min_length:
            logger.debug("Message %s ignoré (trop court)", message_id)
            return

        logger.info("------------------ NOUVEAU SIGNAL TELEGRAM ------------------")
        parsed = parse_signal(text, signal_id=signal_id, source=SOURCE_NAME, message_id=message_id)
        if parsed.signal is None:
            logger.warning("Signal invalide : %s", parsed.error)
            self._bus.publish(ev.SignalRejected(signal_id=signal_id, reason=parsed.error))
            return
        async with lock:
            await asyncio.to_thread(self._engine.handle_signal, parsed.signal, self._accounts(), text)

    def _is_stale(self, message: Any, max_age_s: float) -> bool:
        date = getattr(message, "date", None)
        return date is not None and self._clock() - date.timestamp() > max_age_s

    async def _on_event(self, event: Any) -> None:
        await self.handle_message(event.message, event.raw_text)

    # ------------------------------------------------------------------ connexion

    async def run(self, stop: asyncio.Event) -> None:
        """Écoute jusqu'à `stop` ; reconnexion automatique avec attente croissante ; arrêt propre à tout moment."""
        missing = self._settings.missing()
        if missing:
            raise TelegramSourceError("Réglages Telegram manquants : " + ", ".join(missing))
        backoff = self._backoff_initial_s
        while not stop.is_set():
            client = None
            try:
                client = self._client_factory(self._session_path, self._settings.api_id, self._settings.api_hash)
                await client.start(phone=self._settings.phone or None, code_callback=self._code_callback,
                                   password=self._password_callback)
                await client.get_dialogs()  # remplit le cache d'entités pour résoudre le nom du canal
                client.add_event_handler(self._on_event, self._new_message_event(chats=self._settings.channel, incoming=True))
                logger.info("Écoute démarrée sur %s", self._settings.channel)
                backoff = self._backoff_initial_s
                await self._until_stopped_or_disconnected(client, stop)
                if not stop.is_set():
                    logger.warning("Telegram déconnecté : reconnexion")
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                if type(exc).__name__ in FATAL_ERRORS:
                    raise TelegramSourceError(f"Telegram : erreur irrécupérable ({type(exc).__name__})") from exc
                logger.error("Telegram indisponible (%s) : nouvel essai dans %.0fs", exc, backoff)
            finally:
                if client is not None:
                    await self._disconnect(client)
            if stop.is_set():
                break
            try:
                await asyncio.wait_for(stop.wait(), backoff)
            except asyncio.TimeoutError:
                pass
            backoff = min(backoff * 2, self._backoff_max_s)

    @staticmethod
    async def _until_stopped_or_disconnected(client: Any, stop: asyncio.Event) -> None:
        stop_task = asyncio.ensure_future(stop.wait())
        disconnected = asyncio.ensure_future(client.disconnected)
        try:
            await asyncio.wait({stop_task, disconnected}, return_when=asyncio.FIRST_COMPLETED)
        finally:
            for task in (stop_task, disconnected):
                task.cancel()

    @staticmethod
    async def _disconnect(client: Any) -> None:
        try:
            result = client.disconnect()
            if asyncio.iscoroutine(result) or isinstance(result, asyncio.Future):
                await result
        except Exception:
            logger.debug("Déconnexion Telegram en erreur", exc_info=True)
