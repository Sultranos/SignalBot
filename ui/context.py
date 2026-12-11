"""Contexte injecté dans chaque page : tout ce dont une vue a besoin, sans accès direct au moteur ni à MT5."""
from __future__ import annotations

import queue
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

from v2.config.settings import Settings
from v2.core.updater import UpdateInfo
from v2.storage import SqliteStorage
from v2.ui.controllers import AppController
from v2.ui.state import LogBuffer
from v2.ui.theme import Theme, ThemeStore
from v2.ui.widgets.lcars_widgets import MatrixIds


@dataclass(frozen=True)
class AppPaths:
    log_dir: Path
    data_dir: Path
    env_file: Path


@dataclass
class PageContext:
    theme: Theme
    ids: MatrixIds
    storage: SqliteStorage
    controller: AppController
    get_settings: Callable[[], Settings]
    reload_settings: Callable[[], str | None]  # relit .env et l'applique au bot ; retourne une erreur ou None
    set_theme: Callable[[str], None]  # reconstruit l'interface avec le thème choisi
    on_accounts_changed: Callable[[], None]
    log_buffer: LogBuffer
    log_queue: "queue.Queue[tuple[str, str]]"
    theme_store: ThemeStore
    paths: AppPaths
    check_update: Callable[[], UpdateInfo] | None = None  # appel bloquant : à lancer hors du thread Tk
    install_update: Callable[[UpdateInfo, Callable[[int, int], None]], str] | None = None
