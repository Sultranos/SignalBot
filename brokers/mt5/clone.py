"""Création d'une instance MT5 portable fonctionnelle : copie du répertoire d'installation et réglages initiaux.

Constat mesuré sur MT5 (build 6318) : un clone limité aux fichiers du dossier racine (méthode de la V1) se connecte,
mais en ~64 s, car il manque `Config\\servers.dat` (liste des serveurs de courtage) et `terminal.lic` : le terminal
redécouvre tout au premier démarrage et dépasse le timeout IPC (-10005). Avec `Config` copié : ~3 s. Le dossier
`Bases` (>100 Mo) n'apporte rien à la connexion et n'est pas copié.
"""
from __future__ import annotations

import logging
import os
import shutil
from pathlib import Path

logger = logging.getLogger(__name__)

ACCOUNTS_DAT = "accounts.dat"
# Jamais copiés : journaux, caches, fichiers temporaires (à tout niveau) et dossiers lourds recréés par MT5.
SKIP_ANYWHERE = frozenset({"logs", "cache", "temp"})
SKIP_TOP_LEVEL = frozenset({"bases", "tester"})
# État propre à l'installation source : comptes enregistrés, dernier login, fenêtres. L'instance repart de zéro.
SKIP_CONFIG_FILES = frozenset({"accounts.dat", "common.ini", "terminal.ini"})
EXPERTS_SECTION = "[Experts]\r\nAllowLiveTrading=1\r\nEnabled=1\r\nAccount=0\r\nProfile=0\r\n"


def clean_terminal_path(path: str | Path | None) -> Path | None:
    """Chemin saisi par l'utilisateur -> terminal64.exe existant (guillemets, variables, dossier), sinon None."""
    if not path:
        return None
    cleaned = os.path.expandvars(str(path).strip().strip('"').strip("'").strip())
    if not cleaned:
        return None
    candidate = Path(os.path.normpath(cleaned))
    if candidate.is_dir():
        candidate = candidate / "terminal64.exe"
    return candidate if candidate.is_file() else None


def is_cold_exe(exe_path: str | Path) -> bool:
    """True tant que le terminal n'a jamais démarré : `config/accounts.dat` (écrit par MT5) n'existe pas encore."""
    return not (Path(exe_path).parent / "config" / ACCOUNTS_DAT).is_file()


def is_writable_dir(directory: Path) -> bool:
    """Le mode portable écrit ses données à côté du terminal : le dossier doit réellement être inscriptible."""
    probe = directory / ".signalbot_write_test"
    try:
        probe.write_bytes(b"")
        probe.unlink()
        return True
    except OSError:
        return False


def _skipped(relative: tuple[str, ...]) -> bool:
    names = [part.lower() for part in relative]
    if names[0] in SKIP_TOP_LEVEL or any(name in SKIP_ANYWHERE for name in names):
        return True
    return len(names) == 2 and names[0] == "config" and names[1] in SKIP_CONFIG_FILES


def copy_installation(source: Path, target: Path) -> list[str]:
    """Copie le répertoire d'installation `source` dans `target` sans jamais écraser un fichier existant.

    Fichiers du dossier racine (exécutables) : hardlink, copie en repli (lecture seule, création instantanée).
    Sous-dossiers : vraies copies (MT5 y écrit). Retourne les fichiers non copiés (verrouillés...).
    """
    failures: list[str] = []
    target.mkdir(parents=True, exist_ok=True)
    stack: list[tuple[Path, tuple[str, ...]]] = [(source, ())]
    while stack:
        folder, relative = stack.pop()
        try:
            entries = list(os.scandir(folder))
        except OSError as exc:
            failures.append(f"{folder} : {exc}")
            continue
        for entry in entries:
            rel = relative + (entry.name,)
            if _skipped(rel):
                continue
            destination = target.joinpath(*rel)
            if entry.is_dir(follow_symlinks=False):
                destination.mkdir(parents=True, exist_ok=True)
                stack.append((Path(entry.path), rel))
            elif entry.is_file() and not destination.exists():
                try:
                    if len(rel) == 1:
                        try:
                            os.link(entry.path, destination)
                            continue
                        except OSError:
                            pass
                    shutil.copy2(entry.path, destination)
                except OSError as exc:
                    failures.append(f"{entry.path} : {exc}")
    return failures


def prepare_config(directory: Path) -> None:
    """Active Algo Trading à la création : sans cela `trade_allowed` est faux et MT5 refuse tout ordre (10027).

    N'écrit que si `common.ini` n'existe pas : le choix ultérieur de l'utilisateur n'est jamais écrasé.
    """
    config = directory / "Config"
    config.mkdir(parents=True, exist_ok=True)
    common = config / "common.ini"
    if not common.exists():
        common.write_bytes(EXPERTS_SECTION.encode("utf-16"))  # UTF-16 avec BOM (attendu par MT5), fins de ligne exactes
