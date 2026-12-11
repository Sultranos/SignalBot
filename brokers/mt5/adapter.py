"""Implémentation MT5 de `Broker` : un worker par terminal, exécution parallèle, sessions maintenues sur trade suivi.

Stratégie hybride : le 1er compte actif utilise le terminal standard (mode normal, `portable=False`) ; à partir du 2e
compte actif simultané, chaque compte a son instance portable isolée (`portable=True`).
"""
from __future__ import annotations

import importlib
import logging
import logging.handlers
import multiprocessing
import threading
from concurrent.futures import Future, wait
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Collection, Generator, Sequence

from v2.brokers.base import Broker, JobFunc, JobResult
from v2.brokers.mt5.clone import is_cold_exe
from v2.brokers.mt5.session import ConnectionPolicy, Mt5Session
from v2.brokers.mt5.terminals import TerminalError, TerminalManager
from v2.brokers.mt5.worker import ResultMessage, WorkerConfig, WorkerHandle
from v2.core.models import AccountConfig

logger = logging.getLogger(__name__)


class _ForwardHandler(logging.Handler):
    """Rejoue dans le parent les logs émis par les workers (fichier rotatif, interface...)."""

    def emit(self, record: logging.LogRecord) -> None:
        logging.getLogger(record.name).handle(record)


class Mt5Broker(Broker):
    def __init__(
        self, manager: TerminalManager, *, policy: ConnectionPolicy | None = None, job_timeout_s: float = 120.0,
        mode: str = "process", mt5_module: Any = "MetaTrader5", idle_grace_s: float = 10.0,
    ) -> None:
        self._manager = manager
        self._policy = policy or ConnectionPolicy()
        self._job_timeout_s, self._mode, self._mt5_module, self._idle_grace_s = job_timeout_s, mode, mt5_module, idle_grace_s
        self._handles: dict[int, WorkerHandle] = {}
        self._held: frozenset[int] = frozenset()
        self._order: list[AccountConfig] = []  # comptes actifs par ordre de priorité (le 1er a le terminal standard)
        self._lock = threading.RLock()
        self._abort = False
        self._log_queue: Any = None
        self._listener: logging.handlers.QueueListener | None = None
        if mode == "process":
            self._log_queue = multiprocessing.get_context("spawn").Queue()
            self._listener = logging.handlers.QueueListener(self._log_queue, _ForwardHandler())
            self._listener.start()

    # ------------------------------------------------------------------ workers

    def _wants_standard(self, account: AccountConfig) -> bool:
        """True si le compte doit utiliser le terminal standard : il est libre et le compte est le 1er compte actif
        (ou, hors liste connue, un appel isolé sans autre terminal occupé). Sans effet de bord."""
        manager, login = self._manager, account.login
        if not manager.hybrid or manager.standard_terminal() is None:
            return False
        if manager.dedicated_terminal(login, account.terminal_path) is not None:
            return False  # terminal dédié choisi par l'utilisateur : le terminal standard reste disponible pour un autre
        owner = manager.standard_owner
        owner_handle = self._handles.get(owner) if owner is not None else None
        if owner not in (None, login) and owner_handle is not None and owner_handle.alive:
            return False
        first = next((a.login for a in self._order
                      if manager.dedicated_terminal(a.login, a.terminal_path) is None), login)
        return login == first or not any(other != login and h.alive for other, h in self._handles.items())

    def _handle_for(self, account: AccountConfig) -> WorkerHandle:
        with self._lock:
            handle = self._handles.get(account.login)
            if handle is not None and handle.alive:
                return handle
            owner = self._manager.standard_owner
            if owner not in (None, account.login) and not (owner in self._handles and self._handles[owner].alive):
                self._manager.release_standard(owner)  # titulaire disparu : le terminal standard est libre
            assignment = self._manager.acquire(account.login, account.terminal_path,
                                               allow_standard=self._wants_standard(account))  # TerminalError si impossible
            cfg = WorkerConfig(account.login, str(assignment.exe), str(self._manager.root),
                               self._mt5_module[account.login] if isinstance(self._mt5_module, dict) else self._mt5_module,
                               self._policy, self._idle_grace_s, assignment.portable)
            handle = WorkerHandle(cfg, mode=self._mode, log_queue=self._log_queue)
            if self._abort:
                handle.request_abort()
            handle.set_hold(account.login in self._held)
            self._handles[account.login] = handle
            return handle

    def _stop_handle(self, login: int) -> None:
        handle = self._handles.pop(login, None)
        self._manager.release_standard(login)
        if handle is not None:
            handle.stop()

    def _rebalance(self) -> None:
        """Redonne le terminal standard au 1er compte actif quand un autre le tient sans trade suivi."""
        manager = self._manager
        first = next((a for a in self._order if manager.dedicated_terminal(a.login, a.terminal_path) is None), None)
        if first is None or not manager.hybrid:
            return
        owner = manager.standard_owner
        if owner is not None and owner != first.login and owner not in self._held:
            self._stop_handle(owner)
        handle = self._handles.get(first.login)
        if (handle is not None and handle.cfg.portable and manager.owns(Path(handle.cfg.exe_path))
                and first.login not in self._held and manager.standard_owner is None
                and manager.standard_terminal() is not None):
            self._stop_handle(first.login)  # recréé sur le terminal standard au prochain accès

    def set_base_terminal(self, path: str | None) -> None:
        """Nouveau terminal standard (réglage MT5_DEFAULT_PATH) : utilisé par les prochains workers."""
        self._manager.base_terminal = Path(path) if path else None

    def prepare(self, accounts: Sequence[AccountConfig]) -> None:
        """Au démarrage : attribue les terminaux, nettoie les terminaux isolés résiduels (sans trade suivi) et prépare
        les instances."""
        with self._lock:
            self._order = [a for a in accounts if a.enabled]
            self._rebalance()
        stale = self._manager.cleanup_stale(self._held)
        if stale:
            logger.info("Terminaux isolés résiduels fermés : %s", stale)
        for account in self._order:
            self._handle_for(account)  # attribue le terminal et démarre le worker avant le 1er signal

    # ------------------------------------------------------------------ Broker

    def is_cold_start(self, account: AccountConfig) -> bool:
        handle = self._handles.get(account.login)
        if handle is not None and handle.alive:
            return handle.cfg.portable and self._manager.is_cold_start(account.login, account.terminal_path)
        if self._wants_standard(account):
            return False  # terminal standard : déjà démarré un jour, données dans AppData
        return self._manager.is_cold_start(account.login, account.terminal_path)

    def _timeout_for(self, cold: bool) -> float:
        """Délai d'une tâche : le défaut, allongé si une instance démarre à froid (connexion plus lente)."""
        return max(self._job_timeout_s, self._policy.attempt_budget_s(True) + 30.0) if cold else self._job_timeout_s

    def _job_timeout_for(self, accounts: Sequence[AccountConfig]) -> float:
        return self._timeout_for(any(self.is_cold_start(a) for a in accounts))

    def run(self, func: JobFunc, jobs: Sequence[tuple[AccountConfig, Any]], *, priority: bool = False) -> list[JobResult]:
        cold = False
        submitted: list[tuple[AccountConfig, WorkerHandle | None, Future[ResultMessage] | None, str]] = []
        for account, payload in jobs:
            try:
                cold = self.is_cold_start(account) or cold  # avant l'attribution : le terminal est encore inconnu
                handle = self._handle_for(account)
                submitted.append((account, handle, handle.submit(func, account, payload, priority=priority), ""))
            except (TerminalError, OSError) as exc:
                submitted.append((account, None, None, str(exc)))
        timeout_s = self._timeout_for(cold)

        futures = [f for _, _, f, _ in submitted if f is not None]
        wait(futures, timeout=timeout_s)
        results: list[JobResult] = []
        for account, handle, future, error in submitted:
            if future is None:
                results.append(JobResult(account.login, error=error))
            elif not future.done():
                # Les ordres ont pu partir : on ne rejoue jamais ; on arrête le worker (et son terminal) bloqué.
                logger.error("[%s] Tâche sans réponse après %.0fs : worker arrêté", account.name, timeout_s)
                self._discard(account.login, handle)
                results.append(JobResult(account.login, error=f"délai dépassé ({timeout_s:.0f}s) : vérifiez les positions"))
            else:
                try:
                    message = future.result()
                except Exception as exc:
                    self._discard(account.login, handle)
                    results.append(JobResult(account.login, error=str(exc)))
                else:
                    results.append(JobResult(account.login, message.value, message.error))
        return results

    def _discard(self, login: int, handle: WorkerHandle | None) -> None:
        with self._lock:
            if handle is not None and self._handles.get(login) is handle:
                del self._handles[login]
                self._manager.release_standard(login)
        if handle is not None:
            handle.kill()
            self._manager.kill_instance(login, tracked=())  # terminal isolé orphelin (jamais le terminal standard)

    def hold_sessions(self, logins: Collection[int]) -> None:
        with self._lock:
            self._held = frozenset(logins)
            for login, handle in self._handles.items():
                handle.set_hold(login in self._held)

    def request_abort(self) -> None:
        with self._lock:
            self._abort = True
            for handle in self._handles.values():
                handle.request_abort()

    def clear_abort(self) -> None:
        with self._lock:
            self._abort = False
            for handle in self._handles.values():
                handle.clear_abort()

    def shutdown(self) -> None:
        with self._lock:
            handles, self._handles = list(self._handles.values()), {}
            tracked, self._held = self._held, frozenset()
            self._order = []
        for handle in handles:
            handle.stop()
        self._manager.release_standard()
        removed = self._manager.remove_unused(tracked)  # les comptes avec trade suivi gardent leur instance
        if removed:
            logger.info("Instances MT5 temporaires supprimées : %s", removed)
        if self._listener is not None:
            self._listener.stop()
            self._listener = None

    # ------------------------------------------------------------------ usage direct

    def _module_for(self, login: int) -> Any:
        """Module MT5 du compte (dict login -> module factice : tests uniquement)."""
        module = self._mt5_module[login] if isinstance(self._mt5_module, dict) else self._mt5_module
        return importlib.import_module(module) if isinstance(module, str) else module

    @contextmanager
    def session(self, account: AccountConfig) -> Generator[Mt5Session, None, None]:
        """`with broker.session(account) as s:` : session éphémère sur le terminal du compte, dans CE processus.

        À réserver aux outils et diagnostics : le moteur passe par `run`, donc par les workers.
        """
        with self._lock:
            assignment = self._manager.acquire(account.login, account.terminal_path,
                                               allow_standard=self._wants_standard(account))
        cold = assignment.portable and is_cold_exe(assignment.exe)
        try:
            with Mt5Session.open(self._module_for(account.login), account, str(assignment.exe), self._policy,
                                 cold_start=cold, portable=assignment.portable) as session:
                yield session
        finally:
            if not assignment.portable and account.login not in self._handles:
                self._manager.release_standard(account.login)
