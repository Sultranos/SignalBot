"""Compile app.py en dist/SignalBotV2/SignalBotV2.exe (mode dossier) avec PyInstaller.

Fonctionne depuis la racine d'un dépôt autonome comme depuis un dossier `v2/` d'un dépôt plus grand : les sources sont
copiées dans `build/stage/v2/` (sans données locales ni tests) pour que le paquet s'appelle toujours `v2`. N'écrit que
dans `dist/` et `build/` de ce dossier.
"""
from __future__ import annotations

import importlib.util
import shutil
import subprocess
import sys
from pathlib import Path

PROJECT = Path(__file__).resolve().parent
NAME = "SignalBotV2"
PACKAGE = "v2"
COLLECT_ALL = ("customtkinter", "matplotlib", "PIL", "numpy", "MetaTrader5", "keyring")
OPTIONAL_COLLECT_ALL = ("win32ctypes", "jaraco")  # dépendances du backend Windows de keyring, si présentes
HIDDEN_IMPORTS = (
    "dotenv", "MetaTrader5",  # chargé par nom dans les workers : invisible pour l'analyse statique
    "keyring.backends.Windows", "keyring.backends.fail",
)
COLLECT_SUBMODULES = ("telethon", PACKAGE)
# Jamais copiés dans la zone de build : données locales, identifiants, sorties de compilation, tests.
STAGE_IGNORE = shutil.ignore_patterns(
    "build", "dist", "data", "logs", "mt5_instances", "tests", "__pycache__", ".git", ".venv", "venv", ".pytest_cache",
    ".env", "*.env", "accounts.json", "*.db", "*.db-wal", "*.db-shm", "*.sqlite*", "*.session*", "*.jsonl", "*.spec",
)


def stage_dir(project: Path = PROJECT) -> Path:
    return project / "build" / "stage"


def stage_sources(project: Path = PROJECT) -> Path:
    """Copie propre des sources dans `build/stage/v2` ; retourne son dossier parent (à mettre dans le chemin d'import)."""
    stage = stage_dir(project)
    shutil.rmtree(stage, ignore_errors=True)
    shutil.copytree(project, stage / PACKAGE, ignore=STAGE_IGNORE)
    return stage


def build_command(project: Path = PROJECT, python: str = sys.executable) -> list[str]:
    stage = stage_dir(project)
    work = project / "build" / "pyinstaller"
    cmd = [python, "-m", "PyInstaller", "--noconfirm", "--clean", "--windowed", "--name", NAME,
           "--distpath", str(project / "dist"), "--workpath", str(work),
           "--specpath", str(work), "--paths", str(stage)]
    for package in COLLECT_ALL:
        cmd += ["--collect-all", package]
    for package in OPTIONAL_COLLECT_ALL:
        if importlib.util.find_spec(package) is not None:
            cmd += ["--collect-all", package]
    for package in COLLECT_SUBMODULES:
        cmd += ["--collect-submodules", package]
    for module in HIDDEN_IMPORTS:
        cmd += ["--hidden-import", module]
    cmd += ["--exclude-module", f"{PACKAGE}.tests", str(stage / PACKAGE / "app.py")]
    return cmd


def main() -> int:
    if importlib.util.find_spec("PyInstaller") is None:
        print(f'PyInstaller est absent. Installez-le avec :\n "{sys.executable}" -m pip install pyinstaller')
        return 1
    stage_sources()
    cmd = build_command()
    print("Commande :", " ".join(cmd))
    code = subprocess.call(cmd, cwd=PROJECT)
    if code == 0:
        print(f"\nExécutable généré : {PROJECT / 'dist' / NAME / (NAME + '.exe')}")
    return code


if __name__ == "__main__":
    sys.exit(main())
