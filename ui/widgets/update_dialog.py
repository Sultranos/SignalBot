"""Dialogue LCARS de mise à jour : version, notes de version, « Mettre à jour maintenant » / « Plus tard » et progression."""
from __future__ import annotations

from typing import Any, Callable

import customtkinter as ctk

from v2.core.updater import UpdateInfo
from v2.ui.background import percent, run_in_background
from v2.ui.theme import Theme
from v2.ui.widgets.dialogs import _Dialog
from v2.ui.widgets.lcars_widgets import ThemedButton, ThemedLabel, bold_font, mono_font

MAX_NOTES_CHARS = 3000
Installer = Callable[[UpdateInfo, Callable[[int, int], None]], str]


class UpdateDialog(_Dialog):
    def __init__(self, master: Any, theme: Theme, info: UpdateInfo, install: Installer,
                 schedule: Callable[[int, Callable[[], None]], None] | None = None) -> None:
        super().__init__(master, theme, "Mise à jour disponible", "560x500")
        self.info, self._install, self._schedule = info, install, schedule
        ThemedLabel(self, theme=theme, text="MISE À JOUR DISPONIBLE", font=bold_font(theme, 16)).pack(padx=24, pady=(18, 4))
        ThemedLabel(self, theme=theme, text=f"v{info.current_version}  →  v{info.latest_version}", font=bold_font(theme, 14),
                    text_color=theme["accent"]).pack(pady=(0, 8))
        notes = info.release_notes or "Aucune note de version."
        if len(notes) > MAX_NOTES_CHARS:
            notes = notes[:MAX_NOTES_CHARS].rstrip() + "\n[…]"
        self.notes = ctk.CTkTextbox(self, width=500, height=230, font=mono_font(11))
        self.notes.insert("1.0", notes)
        self.notes.configure(state="disabled")
        self.notes.pack(padx=24, pady=4)
        self.progress = ctk.CTkProgressBar(self, width=500)
        self.progress.set(0)
        self.status = ThemedLabel(self, theme=theme, text="", wraplength=500)
        self.status.pack(pady=(8, 2))
        actions = ctk.CTkFrame(self, fg_color="transparent")
        actions.pack(pady=(8, 16))
        self.update_button = ThemedButton(actions, theme=theme, text="Mettre à jour maintenant", width=230, command=self.start_update)
        self.update_button.pack(side="left", padx=6)
        self.later_button = ThemedButton(actions, theme=theme, text="Plus tard", width=130, command=self.destroy)
        self.later_button.pack(side="left", padx=6)

    def start_update(self) -> None:
        self.update_button.configure(state="disabled")
        self.later_button.configure(state="disabled")
        self.progress.pack(pady=(6, 0), before=self.status)
        self.status.configure(text="Téléchargement… 0 %", text_color=self.theme["text"])
        run_in_background(self, lambda progress: self._install(self.info, progress), self._finished, self._progressed, self._schedule)

    def _progressed(self, done: int, total: int) -> None:
        self.progress.set(percent(done, total) / 100)
        self.status.configure(text=f"Téléchargement… {percent(done, total)} %")

    def _finished(self, outcome: str | None, error: BaseException | None) -> None:
        self.later_button.configure(state="normal", text="Fermer")
        if error is not None:
            self.update_button.configure(state="normal", text="Réessayer")
            self.status.configure(text=f"Mise à jour impossible : {error}", text_color=self.theme["alert"])
        else:
            self.status.configure(text="Page de la release ouverte dans le navigateur." if outcome == "browser"
                                  else "Installation en cours…", text_color=self.theme["ok"])
