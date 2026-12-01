"""Liaison thread-safe entre le moteur (bus d'événements, threads) et la boucle CustomTkinter.

L'interface ne parle jamais au moteur directement : elle lit le bus via `UiEventPump` (vidé dans le thread Tk) et
commande l'application via un `RuntimePort` injecté (implémenté ailleurs). Aucun import de Tk ni de MT5 ici.
"""
from __future__ import annotations

import logging
import queue
import threading
from dataclasses import dataclass, field
from typing import Any, Callable, Protocol

from v2.core import events as ev
from v2.core.events import Event, EventBus

logger = logging.getLogger(__name__)

LOG_FORMAT = "%(asctime)s [%(levelname)s] %(name)s: %(message)s"
PROMPT_TIMEOUT_S = 300.0


class RuntimePort(Protocol):
    """Ce que l'interface attend du bot en cours d'exécution."""

    @property
    def listening(self) -> bool: ...

    @property
    def stopping(self) -> bool: ...

    def start(self) -> None:
        """Démarre l'écoute Telegram (non bloquant)."""

    def stop(self) -> None:
        """Arrête l'écoute Telegram (non bloquant) ; le suivi des trades continue."""

    def close_all_positions(self) -> Any:
        """Fermeture d'urgence (bloquante) ; None si une fermeture est déjà en cours."""

    def warm_up_terminal(self, login: int) -> Any:
        """Test du terminal isolé d'un compte (bloquant, résultat journalisé) : jamais d'ordre."""

    def apply_settings(self, settings: Any) -> None: ...

    def shutdown(self) -> None: ...


class QueueLogHandler(logging.Handler):
    """Transmet les logs au thread Tk via une file thread-safe."""

    def __init__(self, sink: "queue.Queue[tuple[str, str]]") -> None:
        super().__init__()
        self._sink = sink
        self.setFormatter(logging.Formatter(LOG_FORMAT, "%H:%M:%S"))

    def emit(self, record: logging.LogRecord) -> None:
        try:
            self._sink.put_nowait((record.levelname, self.format(record)))
        except queue.Full:
            pass  # console saturée : on perd la ligne, jamais le bot
        except Exception:
            self.handleError(record)


class UiEventPump:
    """Abonne l'interface au bus et distribue les événements dans le thread qui appelle `drain` (le thread Tk)."""

    def __init__(self, bus: EventBus, *types: type[Event], maxsize: int = 2000) -> None:
        self._queue, self._unsubscribe = bus.queue(*types, maxsize=maxsize)
        self._handlers: list[tuple[type[Event], Callable[[Any], None]]] = []

    def on(self, event_type: type[Event], callback: Callable[[Any], None]) -> None:
        self._handlers.append((event_type, callback))

    def drain(self, limit: int = 200) -> int:
        """Distribue au plus `limit` événements (garde l'interface fluide) ; retourne le nombre traité."""
        handled = 0
        while handled < limit:
            try:
                event = self._queue.get_nowait()
            except queue.Empty:
                break
            handled += 1
            for event_type, callback in self._handlers:
                if isinstance(event, event_type):
                    try:
                        callback(event)
                    except Exception:
                        logger.exception("Gestionnaire d'interface en erreur pour %s", type(event).__name__)
        return handled

    def close(self) -> None:
        self._unsubscribe()


@dataclass
class PromptRequest:
    kind: str  # "ask" | "confirm"
    title: str
    text: str
    secret: bool = False
    answer: "queue.Queue[Any]" = field(default_factory=lambda: queue.Queue(maxsize=1))

    def respond(self, value: Any) -> None:
        try:
            self.answer.put_nowait(value)
        except queue.Full:
            pass  # déjà répondu (ou expiré) : on ignore


class PromptBroker:
    """Demandes à l'utilisateur depuis n'importe quel thread (code Telegram, mot de passe 2FA, confirmations).

    Le thread demandeur bloque ; le thread Tk appelle `poll()` et affiche chaque demande, puis `respond()`.
    """

    def __init__(self, timeout_s: float = PROMPT_TIMEOUT_S) -> None:
        self._pending: "queue.Queue[PromptRequest]" = queue.Queue()
        self._timeout_s = timeout_s
        self._attached = threading.Event()

    def attach(self) -> None:
        """Appelé par l'interface une fois prête à afficher des dialogues."""
        self._attached.set()

    def detach(self) -> None:
        self._attached.clear()

    def _ask(self, request: PromptRequest) -> Any:
        if not self._attached.is_set():
            return None  # pas d'interface : jamais de blocage indéfini
        self._pending.put(request)
        try:
            return request.answer.get(timeout=self._timeout_s)
        except queue.Empty:
            return None

    def ask(self, title: str, prompt: str, *, secret: bool = False) -> str | None:
        value = self._ask(PromptRequest("ask", title, prompt, secret))
        return value.strip() if isinstance(value, str) and value.strip() else None

    def require(self, title: str, prompt: str, *, secret: bool = False) -> str:
        """Comme `ask` mais lève RuntimeError si l'utilisateur annule (attendu par Telethon)."""
        value = self.ask(title, prompt, secret=secret)
        if value is None:
            raise RuntimeError(f"{title} : saisie annulée")
        return value

    def confirm(self, title: str, message: str) -> bool:
        """Demande de confirmation (ex: signal exigeant une validation) ; False par défaut (jamais d'accord implicite)."""
        return self._ask(PromptRequest("confirm", title, message)) is True

    def poll(self, show: Callable[[PromptRequest], None]) -> int:
        """Thread Tk : affiche les demandes en attente ; `show` doit finir par appeler `request.respond(...)`."""
        shown = 0
        while True:
            try:
                request = self._pending.get_nowait()
            except queue.Empty:
                return shown
            shown += 1
            try:
                show(request)
            except Exception:
                logger.exception("Affichage de la demande utilisateur impossible")
                request.respond(None)


class AppController:
    """Actions de l'utilisateur (démarrer/pause, fermeture d'urgence) sans jamais bloquer le thread Tk."""

    def __init__(self, runtime: RuntimePort, bus: EventBus) -> None:
        self.runtime, self._bus = runtime, bus
        self._emergency_lock = threading.Lock()
        self._emergency_running = threading.Event()
        self._tests: set[int] = set()
        self._tests_lock = threading.Lock()

    def test_terminal(self, login: int) -> bool:
        """TEST MT5 : lance `warm_up_terminal` dans un thread dédié ; False si un test est déjà en cours pour ce compte."""
        with self._tests_lock:
            if login in self._tests:
                return False
            self._tests.add(login)
        threading.Thread(target=self._run_test, args=(login,), name=f"test-mt5-{login}", daemon=True).start()
        return True

    def testing(self) -> frozenset[int]:
        """Comptes dont le test est en cours."""
        with self._tests_lock:
            return frozenset(self._tests)

    def _run_test(self, login: int) -> None:
        try:
            self.runtime.warm_up_terminal(login)  # le résultat est écrit dans les logs par le runtime
        except Exception:
            logger.exception("[TEST MT5] compte #%s : test en erreur", login)
        finally:
            with self._tests_lock:
                self._tests.discard(login)
    @property
    def state(self) -> str:
        """'paused' | 'listening' | 'stopping' (états du bouton 01-START / PAUSE)."""
        if self.runtime.stopping:
            return "stopping"
        return "listening" if self.runtime.listening else "paused"

    def toggle(self) -> str:
        """START si en pause, PAUSE si à l'écoute ; retourne l'action demandée."""
        if self.runtime.stopping:
            return "ignored"
        if self.runtime.listening:
            self.runtime.stop()
            return "stop"
        self.runtime.start()
        return "start"

    @property
    def emergency_busy(self) -> bool:
        return self._emergency_running.is_set()

    def emergency(self) -> bool:
        """Lance la fermeture d'urgence dans un thread dédié ; False si une est déjà en cours."""
        if not self._emergency_lock.acquire(blocking=False):
            return False
        self._emergency_running.set()
        threading.Thread(target=self._run_emergency, name="emergency-close", daemon=True).start()
        return True

    def _run_emergency(self) -> None:
        try:
            self.runtime.close_all_positions()  # le moteur publie EmergencyCompleted
        except Exception as exc:
            logger.exception("Fermeture d'urgence en erreur")
            self._bus.publish(ev.TradeUpdated(login=0, account="URGENCE", message=f"Fermeture d'urgence en erreur : {exc}",
                                              level="CRITICAL"))
            self._bus.publish(ev.EmergencyCompleted(closed=0, cancelled=0, failed=1))
        finally:
            self._emergency_running.clear()
            self._emergency_lock.release()
