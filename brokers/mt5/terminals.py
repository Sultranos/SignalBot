"""Terminaux MT5 : stratégie hybride entre le terminal standard et des instances portables isolées.

Le terminal standard (ex: `C:\\Program Files\\MetaTrader 5`, mode normal : données dans AppData, serveurs et certificats
déjà enregistrés) sert le 1er compte actif. Les comptes suivants ont chacun une instance portable privée
(`mt5_instances/<login>/`, clone du terminal standard) pour tourner en parallèle sans conflit IPC.
Tout nettoyage est limité aux processus dont l'exécutable se trouve dans le dossier des instances du bot : le terminal
standard n'est jamais fermé, et un compte qui a un trade suivi n'est jamais touché.
"""
from __future__ import annotations

import logging
import os
import shutil
import subprocess
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Collection, Protocol

from v2.brokers.mt5.clone import clean_terminal_path, copy_installation, is_cold_exe, is_writable_dir, prepare_config

logger = logging.getLogger(__name__)

TEMPLATE_TERMINAL = Path(r"C:\Program Files\MetaTrader 5\terminal64.exe")
READY_MARKER = ".ready"
CLONE_VERSION = "2"  # change quand la méthode de clonage évolue : les anciennes instances sont complétées


class TerminalError(RuntimeError):
    pass


@dataclass(frozen=True)
class TerminalProcess:
    pid: int
    exe: Path


@dataclass(frozen=True)
class TerminalAssignment:
    exe: Path
    portable: bool  # False : terminal standard en mode normal ; True : instance isolée ou terminal dédié


class ProcessInspector(Protocol):
    def list_terminals(self) -> list[TerminalProcess]:
        """Tous les terminal64.exe en cours d'exécution sur la machine."""

    def terminate(self, pid: int, force: bool = False) -> None: ...


class WindowsProcessInspector:
    def list_terminals(self) -> list[TerminalProcess]:
        command = (
            "Get-CimInstance Win32_Process -Filter \"Name='terminal64.exe'\" | "
            "ForEach-Object { \"$($_.ProcessId)|$($_.ExecutablePath)\" }"
        )
        try:
            out = subprocess.run(["powershell", "-NoProfile", "-Command", command], timeout=20,
                                 capture_output=True, text=True, check=False).stdout
        except (OSError, subprocess.SubprocessError):
            logger.debug("Liste des terminaux impossible", exc_info=True)
            return []
        found = []
        for line in out.splitlines():
            pid, _, exe = line.partition("|")
            if pid.strip().isdigit() and exe.strip():
                found.append(TerminalProcess(int(pid), Path(exe.strip())))
        return found

    def terminate(self, pid: int, force: bool = False) -> None:
        args = ["taskkill"] + (["/F"] if force else []) + ["/PID", str(pid)]
        try:
            subprocess.run(args, capture_output=True, check=False, timeout=20)
        except (OSError, subprocess.SubprocessError):
            logger.debug("Arrêt du processus %s impossible", pid, exc_info=True)


def default_instances_root() -> Path:
    return Path(os.environ.get("LOCALAPPDATA") or tempfile.gettempdir()) / "SignalBot" / "v2" / "mt5_instances"


def _norm(path: Path | str) -> str:
    return os.path.normcase(os.path.abspath(str(path)))


class TerminalManager:
    def __init__(self, root: Path | str | None = None, base_terminal: Path | str | None = None,
                 inspector: ProcessInspector | None = None, *, grace_s: float = 3.0,
                 sleep: Callable[[float], None] = time.sleep, monotonic: Callable[[], float] = time.monotonic,
                 hybrid: bool = True) -> None:
        self.root = Path(root) if root else default_instances_root()
        self.base_terminal = Path(base_terminal) if base_terminal else None
        self.hybrid = hybrid  # False : jamais le terminal standard, uniquement des instances isolées
        self._inspector = inspector or WindowsProcessInspector()
        self._grace_s, self._sleep, self._monotonic = grace_s, sleep, monotonic
        self._claims: dict[int, Path] = {}  # login -> terminal dédié utilisé tel quel (un dossier = un seul compte)
        self._standard_owner: int | None = None  # compte qui utilise actuellement le terminal standard

    # ------------------------------------------------------------------ terminal standard

    def standard_terminal(self) -> Path | None:
        """Terminal standard : réglage global (MT5_PATH) puis emplacement d'installation usuel ; None s'il n'existe pas."""
        for candidate in (clean_terminal_path(self.base_terminal), TEMPLATE_TERMINAL):
            if candidate and Path(candidate).is_file() and not self.owns(Path(candidate)):
                return Path(candidate)
        return None

    def is_standard(self, exe: Path | str) -> bool:
        """True si `exe` est un terminal standard (installation de l'utilisateur) : jamais fermé par le bot."""
        return any(_norm(exe) == _norm(c) for c in (self.base_terminal, TEMPLATE_TERMINAL) if c)

    @property
    def standard_owner(self) -> int | None:
        return self._standard_owner

    def release_standard(self, login: int | None = None) -> None:
        """Libère le terminal standard (celui de `login`, ou quel que soit son titulaire si `login` est None)."""
        if login is None or self._standard_owner == login:
            self._standard_owner = None

    def acquire(self, login: int, hint: str | Path | None = None, *, allow_standard: bool = False) -> TerminalAssignment:
        """Terminal du compte : le terminal standard (mode normal) si `allow_standard` et libre, sinon son terminal
        dédié ou son instance isolée (mode portable)."""
        if allow_standard and self.hybrid and self._standard_owner in (None, int(login)):
            standard = self.standard_terminal()
            if standard is not None and self.dedicated_terminal(login, hint) is None:
                self._claims.pop(int(login), None)
                if self._standard_owner != int(login):
                    logger.info("Compte %s : terminal standard utilisé en mode normal (%s)", login, standard)
                self._standard_owner = int(login)
                return TerminalAssignment(standard, False)
        self.release_standard(int(login))
        return TerminalAssignment(self.ensure_instance(login, hint), True)

    # ------------------------------------------------------------------ instances

    def instance_dir(self, login: int) -> Path:
        return self.root / str(int(login))

    def is_cold_start(self, login: int, hint: str | Path | None = None) -> bool:
        """True tant que le terminal du compte (dédié ou instance isolée) n'a jamais démarré."""
        exe = self.dedicated_terminal(login, hint) or self.instance_dir(login) / "terminal64.exe"
        return is_cold_exe(exe)

    def dedicated_terminal(self, login: int, hint: str | Path | None) -> Path | None:
        """`path` du compte s'il désigne un MT5 DÉDIÉ utilisable tel quel en mode portable, sinon None (on clone).

        Dédié = fichier valide, différent du terminal par défaut (celui qu'on clone, souvent déjà ouvert par
        l'utilisateur), hors des instances du bot, dossier inscriptible et non partagé avec un autre compte
        (un dossier = un seul terminal).
        """
        path = clean_terminal_path(hint)
        if path is None or self.owns(path):
            return None
        defaults = [Path(c) for c in (self.base_terminal, TEMPLATE_TERMINAL) if c]
        if any(_norm(path) == _norm(d) or _norm(path.parent) == _norm(d.parent) for d in defaults):
            return None
        for other, claimed in self._claims.items():
            if other != int(login) and _norm(claimed) == _norm(path):
                logger.warning("Compte %s : le terminal %s est déjà utilisé par le compte %s, instance isolée créée", login, path, other)
                return None
        if not is_writable_dir(path.parent):
            logger.warning("Compte %s : dossier %s non inscriptible (mode portable impossible), instance isolée créée", login, path.parent)
            return None
        return path

    def find_template(self, hint: str | Path | None = None) -> Path:
        """Terminal à cloner : indice du compte, puis réglage global, puis emplacement d'installation usuel."""
        for candidate in (clean_terminal_path(hint), self.base_terminal, TEMPLATE_TERMINAL):
            if candidate and Path(candidate).is_file() and not self.owns(Path(candidate)):
                return Path(candidate)
        raise TerminalError("Aucun terminal MT5 modèle trouvé : renseignez MT5_PATH (terminal64.exe) ou le chemin du compte")

    def ensure_instance(self, login: int, hint: str | Path | None = None) -> Path:
        """Retourne le terminal64.exe du compte : son `path` dédié tel quel, sinon son instance portable privée
        (copie du répertoire d'installation, créée au besoin)."""
        dedicated = self.dedicated_terminal(login, hint)
        if dedicated is not None:
            if self._claims.get(int(login)) != dedicated:
                logger.info("Compte %s : terminal MT5 dédié utilisé en mode portable (%s)", login, dedicated)
            self._claims[int(login)] = dedicated
            return dedicated
        self._claims.pop(int(login), None)
        directory = self.instance_dir(login)
        marker = directory / READY_MARKER
        existing = next(iter(directory.glob("terminal64.exe")), None) if directory.is_dir() else None
        if existing is not None and marker.is_file() and marker.read_text(encoding="ascii", errors="ignore") == CLONE_VERSION:
            return existing
        template = self.find_template(hint)
        try:
            failures = copy_installation(template.parent, directory)  # complète aussi une ancienne instance (V1/V2 initiale)
            prepare_config(directory)
            marker.write_text(CLONE_VERSION, encoding="ascii")
        except OSError as exc:
            raise TerminalError(f"Instance MT5 isolée impossible pour le compte {login} : {exc}") from exc
        exe = directory / template.name
        if not exe.is_file():
            raise TerminalError(f"Instance incomplète pour le compte {login} : {exe} absent")
        for failure in failures:
            logger.warning("Instance %s : fichier non copié (%s)", login, failure)
        logger.info("Instance MT5 isolée prête pour le compte %s (copie complète de %s)", login, template.parent)
        return exe

    # ------------------------------------------------------------------ processus

    def owns(self, exe: Path | str) -> bool:
        root = _norm(self.root)
        return _norm(exe).startswith(root + os.sep)

    def login_of(self, process: TerminalProcess) -> int | None:
        """Compte propriétaire d'un terminal du bot (nom du sous-dossier d'instance)."""
        if not self.owns(process.exe):
            return None
        relative = _norm(process.exe)[len(_norm(self.root)) + 1:]
        first = relative.split(os.sep, 1)[0]
        return int(first) if first.isdigit() else None

    def bot_processes(self) -> list[TerminalProcess]:
        return [p for p in self._inspector.list_terminals() if self.login_of(p) is not None]

    def foreign_processes(self) -> list[TerminalProcess]:
        """Terminaux qui n'appartiennent pas au bot : signalés, jamais fermés."""
        return [p for p in self._inspector.list_terminals() if not self.owns(p.exe)]

    def kill_instance(self, login: int, *, tracked: Collection[int] = ()) -> int:
        """Arrête le terminal isolé d'un compte (jamais s'il a un trade suivi) ; retourne le nombre arrêté."""
        if login in tracked:
            logger.info("[Nettoyage IPC] compte %s : trade suivi, terminal conservé", login)
            return 0
        victims = [p for p in self.bot_processes() if self.login_of(p) == login]
        for process in victims:
            self._stop(process)
        return len(victims)

    def cleanup_stale(self, tracked: Collection[int]) -> list[int]:
        """Arrête les terminaux isolés des comptes sans trade suivi ; retourne les comptes concernés."""
        cleaned: list[int] = []
        for process in self.bot_processes():
            login = self.login_of(process)
            if login is None or login in tracked:
                continue
            self._stop(process)
            cleaned.append(login)
        return sorted(set(cleaned))

    def remove_unused(self, tracked: Collection[int]) -> list[int]:
        """Supprime les dossiers d'instances des comptes sans trade suivi (arrête d'abord leur terminal)."""
        self.cleanup_stale(tracked)
        removed: list[int] = []
        if not self.root.is_dir():
            return removed
        for directory in sorted(self.root.iterdir()):
            if directory.is_dir() and directory.name.isdigit() and int(directory.name) not in tracked:
                shutil.rmtree(directory, ignore_errors=True)
                removed.append(int(directory.name))
        return removed

    def _stop(self, process: TerminalProcess) -> None:
        if not self.owns(process.exe) or self.is_standard(process.exe):  # dernière vérification avant toute fermeture
            return
        logger.info("[Nettoyage IPC] arrêt du terminal isolé pid %s (%s)", process.pid, process.exe)
        self._inspector.terminate(process.pid, force=False)
        deadline = self._monotonic() + self._grace_s
        while self._monotonic() < deadline:
            if all(p.pid != process.pid for p in self._inspector.list_terminals()):
                return
            self._sleep(0.25)
        if any(p.pid == process.pid for p in self._inspector.list_terminals()):
            logger.warning("[Nettoyage IPC] pid %s ne répond pas : arrêt forcé", process.pid)
            self._inspector.terminate(process.pid, force=True)
