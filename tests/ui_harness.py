"""Harnais des tests Tk : une vraie fenêtre `App` avec faux runtime, base mémoire et dossiers temporaires."""
import gc
import queue
import tempfile
import time
import tkinter
import unittest
from pathlib import Path

import customtkinter as ctk

from v2.config.settings import Settings
from v2.core.events import EventBus
from v2.storage import SqliteStorage
from v2.tests.fakes import make_account
from v2.tests.unit.test_ui_controllers import FakeRuntime
from v2.ui.context import AppPaths
from v2.ui.controllers import AppController, PromptBroker
from v2.ui.theme import ThemeStore


def texts_of(widget):
    """Textes de tous les CTkLabel/CTkButton descendants (recherche récursive)."""
    found = []
    for child in widget.winfo_children():
        if isinstance(child, ctk.CTkBaseClass):  # ignore le tk.Label interne de chaque CTkLabel (doublon)
            try:
                found.append(str(child.cget("text")))
            except (tkinter.TclError, ValueError, AttributeError):
                pass
        found.extend(texts_of(child))
    return found


def find_all(widget, cls):
    out = []
    for child in widget.winfo_children():
        if isinstance(child, cls):
            out.append(child)
        out.extend(find_all(child, cls))
    return out


class UiTestCase(unittest.TestCase):
    theme = "PICARD"

    def setUp(self):
        from v2.ui.app import App, AppDeps

        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.base = base = Path(self.tmp.name)
        self.storage = SqliteStorage(snapshots_dir=base / "snapshots")
        self.addCleanup(self.storage.close)
        self.storage.accounts.upsert(make_account(111, live=True, name="step 1", password="pw"))
        self.storage.accounts.upsert(make_account(222, live=False, name="Demo Beta", password="pw"))
        self.bus = EventBus()
        self.runtime = FakeRuntime()
        self.controller = AppController(self.runtime, self.bus)
        self.prompts = PromptBroker(timeout_s=10)
        self.log_queue = queue.Queue()
        self.settings = Settings.load(env={"UI_THEME": self.theme})
        self.reloads = []
        self.quit_calls = []
        deps = AppDeps(
            settings=self.settings, storage=self.storage, bus=self.bus, controller=self.controller, prompts=self.prompts,
            theme_store=ThemeStore(base / "custom_themes.json"), paths=AppPaths(base / "logs", base, base / ".env"),
            log_queue=self.log_queue, reload_settings=lambda: (self.reloads.append(1) or (self.settings, None)),
            on_quit=lambda: self.quit_calls.append(1))
        try:
            self.app = App(deps)
        except tkinter.TclError as exc:
            self.skipTest(f"Tk indisponible : {exc}")
        self.addCleanup(self._destroy)
        self.app.update()

    def _destroy(self):
        app, self.app = self.app, None  # libère l'interpréteur Tcl (les TestCase restent référencés jusqu'à la fin de la suite)
        try:
            # CTk planifie des `after` internes qui se déclenchent après la destruction : on silence leur bgerror Tcl
            app.tk.eval("proc bgerror {args} {}")
            app.destroy()
        except tkinter.TclError:
            pass  # déjà détruite par le test
        gc.collect()

    def pump(self, seconds=0.0):
        deadline = time.monotonic() + seconds
        while True:
            self.app.update()
            if time.monotonic() >= deadline:
                return
            time.sleep(0.02)

    def poll(self):
        self.app._last_cascade = 0.0
        self.app._poll()
        self.app.update()

    def wait_until(self, condition, timeout=5.0):
        deadline = time.monotonic() + timeout
        while not condition() and time.monotonic() < deadline:
            time.sleep(0.02)
        return condition()

    def wait_for_dialog(self, cls):
        dialog = None
        deadline = time.monotonic() + 5
        while dialog is None and time.monotonic() < deadline:
            self.app._poll()
            self.app.update()
            dialog = next((w for w in self.app.winfo_children() if isinstance(w, cls)), None)
            time.sleep(0.02)
        return dialog
