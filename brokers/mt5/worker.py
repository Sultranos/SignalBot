"""Worker MT5 : un processus par terminal isolé, configuration fraîche à chaque tâche.

Règle clé : la session MT5 reste ouverte tant que le parent déclare un trade suivi sur le compte (`hold`), ce qui
supprime les ré-authentifications répétées. Sans `hold`, elle est fermée dès que le parent le dit, ou après un court
délai d'inactivité. Le même code tourne en processus (production) ou en thread (tests, module MT5 factice).
"""
from __future__ import annotations

import importlib
import heapq
import itertools
import logging
import logging.handlers
import multiprocessing
import pickle
import queue
import threading
import time
from concurrent.futures import Future
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

from v2.brokers.mt5.clone import is_cold_exe
from v2.brokers.mt5.session import ConnectionFailed, ConnectionPolicy, Mt5Session
from v2.brokers.mt5.terminals import TerminalManager
from v2.core.models import AccountConfig

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class WorkerConfig:
    login: int
    exe_path: str
    instances_root: str
    mt5_module: Any = "MetaTrader5"  # nom de module (processus) ou objet (thread de test)
    policy: ConnectionPolicy = field(default_factory=ConnectionPolicy)
    idle_grace_s: float = 10.0  # session fermée après ce délai d'inactivité si le parent ne la retient pas
    portable: bool = True  # False : terminal standard en mode normal (jamais fermé par le nettoyage IPC)


URGENT, NORMAL = 0, 1  # priorités : plus petit = traité en premier ; à priorité égale, ordre d'envoi


@dataclass(frozen=True)
class JobMessage:
    job_id: int
    func: Callable[..., Any]
    account: AccountConfig  # configuration fraîche : jamais de copie périmée dans le worker
    payload: Any
    priority: int = NORMAL
    seq: int = 0


@dataclass(frozen=True)
class ControlMessage:
    command: str  # "hold" | "stop"
    value: bool = False
    priority: int = NORMAL  # même file et même priorité que les tâches : l'ordre d'envoi est respecté
    seq: int = 0


@dataclass(frozen=True)
class ResultMessage:
    job_id: int
    value: Any = None
    error: str = ""


class WorkerLoop:
    """Logique du worker, indépendante du transport (testable sans processus)."""

    def __init__(self, mt5: Any, cfg: WorkerConfig, manager: TerminalManager, abort: Callable[[], bool],
                 clock: Callable[[], float] = time.monotonic, sleep: Callable[[float], None] = time.sleep) -> None:
        self._mt5, self._cfg, self._manager, self._abort = mt5, cfg, manager, abort
        self._clock, self._sleep = clock, sleep
        self._session: Mt5Session | None = None
        self._credentials: tuple[int, str, str] | None = None
        self._last_activity = clock()
        self.held = False

    @property
    def has_session(self) -> bool:
        return self._session is not None

    def _ensure_session(self, account: AccountConfig) -> Mt5Session:
        credentials = (account.login, account.server, account.password)
        if self._session is not None:
            if self._credentials == credentials and self._session.is_alive():
                self._session.account = account  # limites de risque et magic number à jour
                return self._session
            logger.info("[%s] Session MT5 à rétablir", account.name)
            self._drop()

        def on_ipc_error() -> bool:
            if not self._cfg.portable:
                return False  # terminal standard : jamais fermé (peut être ouvert par l'utilisateur)
            tracked = {account.login} if self.held else ()  # jamais de nettoyage sous un trade suivi
            return self._manager.kill_instance(account.login, tracked=tracked) > 0

        self._session = Mt5Session.open(
            self._mt5, account, self._cfg.exe_path, self._cfg.policy,
            on_ipc_error=on_ipc_error, aborted=self._abort, sleep=self._sleep,
            cold_start=self._cfg.portable and is_cold_exe(self._cfg.exe_path), portable=self._cfg.portable,
        )
        self._credentials = credentials
        return self._session

    def handle_job(self, msg: JobMessage) -> ResultMessage:
        try:
            session = self._ensure_session(msg.account)
            result = ResultMessage(msg.job_id, msg.func(session, msg.payload))
        except ConnectionFailed as exc:
            self._drop()
            result = ResultMessage(msg.job_id, error=f"Connexion MT5 impossible : {exc}")
        except Exception as exc:
            logger.exception("[%s] Tâche en erreur", msg.account.name)
            self._drop()  # état de la session incertain : reconnexion au prochain lot
            result = ResultMessage(msg.job_id, error=f"Erreur du worker : {exc!r}")
        self._last_activity = self._clock()
        return result

    def set_hold(self, held: bool) -> None:
        self.held = held
        if not held:
            self._drop()  # plus aucun trade suivi : la session est fermée immédiatement

    def on_idle(self) -> None:
        if self._session is not None and not self.held and self._clock() - self._last_activity >= self._cfg.idle_grace_s:
            logger.info("Session MT5 inactive fermée (compte %s)", self._cfg.login)
            self._drop()

    def close(self) -> None:
        self._drop()

    def _drop(self) -> None:
        session, self._session, self._credentials = self._session, None, None
        if session is not None:
            try:
                session.close()
            except Exception:
                logger.debug("Fermeture de session en erreur", exc_info=True)


def worker_main(cfg: WorkerConfig, inbox: Any, results: Any, abort: Any, log_queue: Any = None) -> None:
    """Point d'entrée du processus : une seule file ; urgences d'abord, sinon ordre d'envoi strict."""
    if log_queue is not None:
        root = logging.getLogger()
        root.handlers[:] = [logging.handlers.QueueHandler(log_queue)]
        root.setLevel(logging.INFO)
    mt5 = importlib.import_module(cfg.mt5_module) if isinstance(cfg.mt5_module, str) else cfg.mt5_module
    loop = WorkerLoop(mt5, cfg, TerminalManager(Path(cfg.instances_root)), abort.is_set)
    heap: list[tuple[int, int, Any]] = []
    try:
        while True:
            try:
                while True:  # tout ce qui est déjà arrivé est trié avant d'exécuter quoi que ce soit
                    message = inbox.get_nowait()
                    heapq.heappush(heap, (message.priority, message.seq, message))
            except queue.Empty:
                pass
            if not heap:
                try:
                    message = inbox.get(timeout=0.25)
                    heapq.heappush(heap, (message.priority, message.seq, message))
                except queue.Empty:
                    loop.on_idle()
                continue
            _, _, msg = heapq.heappop(heap)
            if isinstance(msg, ControlMessage):
                if msg.command == "stop":
                    break
                if msg.command == "hold":
                    loop.set_hold(msg.value)
                continue
            results.put(loop.handle_job(msg))
    finally:
        loop.close()


class WorkerHandle:
    """Côté parent : lance le worker et expose des tâches sous forme de `Future`."""

    def __init__(self, cfg: WorkerConfig, *, mode: str = "process", log_queue: Any = None,
                 mp_context: Any = None) -> None:
        self.cfg, self._mode = cfg, mode
        if mode == "process":
            ctx = mp_context or multiprocessing.get_context("spawn")
            self._inbox, self._results = ctx.Queue(), ctx.Queue()
            self._abort = ctx.Event()
            self._runner: Any = ctx.Process(
                target=worker_main, name=f"mt5-worker-{cfg.login}", daemon=True,
                args=(cfg, self._inbox, self._results, self._abort, log_queue),
            )
        else:
            self._inbox, self._results = queue.Queue(), queue.Queue()
            self._abort = threading.Event()
            self._runner = threading.Thread(
                target=worker_main, name=f"mt5-worker-{cfg.login}", daemon=True,
                args=(cfg, self._inbox, self._results, self._abort, None),
            )
        self._ids = itertools.count(1)
        self._seq = itertools.count(1)
        self._pending: dict[int, Future[ResultMessage]] = {}
        self._lock = threading.Lock()
        self._closed = False
        self._runner.start()
        self._reader = threading.Thread(target=self._read, name=f"mt5-reader-{cfg.login}", daemon=True)
        self._reader.start()

    @property
    def alive(self) -> bool:
        return not self._closed and self._runner.is_alive()

    def submit(self, func: Callable[..., Any], account: AccountConfig, payload: Any, *, priority: bool = False) -> "Future[ResultMessage]":
        future: Future[ResultMessage] = Future()
        job_id = next(self._ids)
        with self._lock:  # numéro d'ordre et mise en file atomiques : l'ordre d'envoi est l'ordre d'exécution
            message = JobMessage(job_id, func, account, payload, URGENT if priority else NORMAL, next(self._seq))
            if self._mode == "process":
                try:
                    pickle.dumps(message)  # erreur de sérialisation immédiate, pas perdue dans le thread d'envoi
                except Exception as exc:
                    future.set_exception(TypeError(f"tâche non sérialisable : {exc}"))
                    return future
            if self._closed:
                future.set_exception(RuntimeError("worker arrêté"))
                return future
            self._pending[job_id] = future
            self._inbox.put(message)
        return future

    def _control(self, command: str, value: bool = False, priority: int = NORMAL) -> None:
        with self._lock:
            if not self._closed:
                self._inbox.put(ControlMessage(command, value, priority, next(self._seq)))

    def set_hold(self, held: bool) -> None:
        self._control("hold", held)

    def request_abort(self) -> None:
        self._abort.set()

    def clear_abort(self) -> None:
        self._abort.clear()

    def _read(self) -> None:
        while not self._closed:
            try:
                message = self._results.get(timeout=0.3)
            except queue.Empty:
                if not self._runner.is_alive():
                    self._fail_pending("processus du worker arrêté")
                    return
                continue
            except (EOFError, OSError):
                self._fail_pending("canal du worker fermé")
                return
            with self._lock:
                future = self._pending.pop(message.job_id, None)
            if future is not None and not future.done():
                future.set_result(message)

    def _fail_pending(self, reason: str) -> None:
        with self._lock:
            pending, self._pending = list(self._pending.values()), {}
        for future in pending:
            if not future.done():
                future.set_exception(RuntimeError(reason))

    def kill(self) -> None:
        """Arrêt immédiat (tâche bloquée) : les tâches en attente échouent, rien n'est rejoué."""
        self._closed = True
        if self._mode == "process" and self._runner.is_alive():
            self._runner.terminate()
        else:
            self._inbox.put(ControlMessage("stop", priority=URGENT, seq=0))
        self._fail_pending("worker arrêté (délai dépassé)")

    def stop(self, timeout: float = 5.0) -> None:
        """Arrêt ordonné : ferme la session puis termine le worker."""
        if self._closed:
            return
        self._control("stop", priority=URGENT)
        self._runner.join(timeout)
        if self._runner.is_alive() and self._mode == "process":
            self._runner.terminate()
        self._closed = True
        self._fail_pending("worker arrêté")
