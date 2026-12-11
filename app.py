"""Point d'entrée unique de SignalBot V2 : composition (logs, config, base, secrets, bot) puis lancement de l'interface."""
from __future__ import annotations

import multiprocessing
import queue
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

if __package__ in (None, "") and not getattr(sys, "frozen", False):  # lancement direct : `python app.py`
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))  # dossier nommé `v2` dans un dépôt plus grand
    import _v2_alias  # noqa: F401  # dépôt autonome : rend la racine importable sous le nom `v2`

import logging

from v2.brokers.base import Broker
from v2.config.settings import V2_DIR, ConfigError, Settings
from v2.core.events import EventBus
from v2.observability.logging import AUDIT_FILE, AuditLog, EventAuditor, EventLogger, setup_logging, teardown_logging
from v2.runtime import BotRuntime
from v2.storage import SqliteStorage, default_secret_store
from v2.ui.context import AppPaths
from v2.ui.controllers import AppController, PromptBroker, QueueLogHandler
from v2.ui.theme import ThemeStore

logger = logging.getLogger("v2.app")


@dataclass
class Composition:
    """Tout ce qui est assemblé avant l'ouverture de la fenêtre (testable sans Tk)."""

    settings: Settings
    storage: SqliteStorage
    bus: EventBus
    runtime: BotRuntime
    controller: AppController
    prompts: PromptBroker
    paths: AppPaths
    theme_store: ThemeStore
    log_queue: "queue.Queue[tuple[str, str]]"
    current_settings: Callable[[], Settings]
    reload_settings: Callable[[], tuple[Settings, str | None]]
    close: Callable[[], None]


def legacy_accounts_file(base: Path = V2_DIR, frozen: bool | None = None) -> Path | None:
    """Ancien accounts.json de la V1, importé une seule fois.

    Deux emplacements seulement, dans cet ordre : à côté de `v2/` (ou de l'exécutable), puis à la racine du dépôt
    (`dist/SignalBotV2` -> `dist` -> racine pour l'exécutable). Jamais `dist/` ni un dossier plus haut : un vieux
    fichier oublié y serait importé à la place des vrais comptes.
    """
    is_frozen = getattr(sys, "frozen", False) if frozen is None else frozen
    repo_root = base.parent.parent if is_frozen else base.parent
    for directory in (base, repo_root):
        candidate = directory / "accounts.json"
        if candidate.is_file():
            return candidate
    return None


def default_broker(settings: Settings) -> Broker:
    from v2.brokers.mt5.adapter import Mt5Broker
    from v2.brokers.mt5.session import ConnectionPolicy
    from v2.brokers.mt5.terminals import TerminalManager

    policy = ConnectionPolicy(timeout_ms=settings.mt5_timeout_ms, close_deviation=settings.trading.deviation)
    return Mt5Broker(TerminalManager(base_terminal=settings.base_terminal), policy=policy)


def compose(settings: Settings, *, broker_factory: Callable[[Settings], Broker] = default_broker,
            attach_root_logging: bool = True, legacy_file: Path | None = None) -> Composition:
    log_handler = setup_logging(settings.log_dir) if attach_root_logging else None
    prompts = PromptBroker()
    storage = SqliteStorage(settings.db_path, secrets_factory=default_secret_store)
    migrated = storage.migrate_secrets()  # mots de passe de la base -> Gestionnaire d'identifiants (silencieux)
    imported = None
    legacy = legacy_file or legacy_accounts_file()
    if legacy is not None:
        imported = storage.accounts.bootstrap_from_legacy(legacy)
    if imported is not None:
        logger.info("Comptes importés depuis %s : %s", legacy, ", ".join(imported.imported) or "aucun")
    elif migrated:
        logger.info("%d secret(s) migré(s) vers keyring", migrated)

    bus = EventBus()
    audit = AuditLog(settings.log_dir / AUDIT_FILE)
    auditor, event_logger = EventAuditor(bus, audit), EventLogger(bus)
    log_queue: "queue.Queue[tuple[str, str]]" = queue.Queue(maxsize=5000)
    ui_handler = QueueLogHandler(log_queue)
    if attach_root_logging:
        logging.getLogger().addHandler(ui_handler)

    runtime = BotRuntime(
        settings, storage, bus, broker_factory(settings),
        code_callback=lambda: prompts.require("Code Telegram", "Entrez le code reçu sur Telegram / par SMS :"),
        password_callback=lambda: prompts.require("Mot de passe 2FA", "Entrez votre mot de passe Telegram (2FA) :", secret=True),
    )
    state = {"settings": settings}

    def reload_settings() -> tuple[Settings, str | None]:
        try:
            fresh = Settings.load()
        except ConfigError as exc:
            return state["settings"], str(exc)
        state["settings"] = fresh
        runtime.apply_settings(fresh)
        return fresh, None

    def close() -> None:
        try:
            runtime.shutdown()
        finally:
            auditor.close(), event_logger.close(), audit.close()
            if attach_root_logging:
                logging.getLogger().removeHandler(ui_handler)
            storage.close()
            if log_handler is not None:
                teardown_logging(log_handler)

    return Composition(
        settings=settings, storage=storage, bus=bus, runtime=runtime, controller=AppController(runtime, bus),
        prompts=prompts, paths=AppPaths(settings.log_dir, settings.data_dir, settings.env_file or V2_DIR / ".env"),
        theme_store=ThemeStore(settings.data_dir / "custom_themes.json"), log_queue=log_queue,
        current_settings=lambda: state["settings"], reload_settings=reload_settings, close=close,
    )


def _fatal(message: str) -> int:
    print(message, file=sys.stderr)
    try:
        import tkinter
        from tkinter import messagebox

        root = tkinter.Tk()
        root.withdraw()
        messagebox.showerror("SignalBot V2", message)
        root.destroy()
    except Exception:  # pas d'affichage disponible : le message est déjà sur stderr
        pass
    return 2


def main() -> int:
    multiprocessing.freeze_support()  # indispensable : les workers MT5 sont des processus `spawn`
    try:
        settings = Settings.load()
    except ConfigError as exc:
        return _fatal(str(exc))
    comp = compose(settings)
    from v2.ui.app import App, AppDeps  # import tardif : aucune dépendance Tk avant la composition

    deps = AppDeps(settings=settings, storage=comp.storage, bus=comp.bus, controller=comp.controller, prompts=comp.prompts,
                   theme_store=comp.theme_store, paths=comp.paths, log_queue=comp.log_queue,
                   reload_settings=comp.reload_settings, on_quit=comp.close, auto_update_check=True)
    try:
        app: Any = App(deps)
        comp.runtime.start_background()
        app.mainloop()
    except Exception:
        logger.exception("L'interface s'est arrêtée sur une erreur")
        comp.close()
        raise
    return 0


if __name__ == "__main__":
    sys.exit(main())
