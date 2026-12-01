"""Console temps réel : lignes du journal applicatif (alimenté par le bus via EventLogger), plafonnées à 2000 en mémoire."""
from __future__ import annotations

import os
import tkinter
from typing import Any

import customtkinter as ctk

from v2.ui.context import PageContext
from v2.ui.state import MAX_LOG_LINES
from v2.ui.widgets.lcars_widgets import ThemedButton, ThemedLabel, mono_font

LEVELS = ("DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL")


class LogsPage(ctk.CTkFrame):
    def __init__(self, master: Any, ctx: PageContext) -> None:
        super().__init__(master, corner_radius=0, fg_color="transparent")
        self.ctx, t = ctx, ctx.theme
        self.autoscroll = True
        self._lines_in_widget = 0
        self.grid_columnconfigure(0, weight=1)
        self.grid_rowconfigure(1, weight=1)
        bar = ctk.CTkFrame(self, fg_color="transparent")
        bar.grid(row=0, column=0, sticky="ew", pady=(0, 6))
        ThemedButton(bar, theme=t, ids=ctx.ids, text="Ouvrir le dossier logs", width=190, command=self.open_logs_folder).pack(side="left")
        ThemedButton(bar, theme=t, text="Effacer", width=100, command=self.clear).pack(side="left", padx=6)
        self.scroll_switch = ctk.CTkSwitch(bar, text="Défilement auto", command=self._toggle_scroll)
        self.scroll_switch.select()
        self.scroll_switch.pack(side="left", padx=10)
        self.counter = ThemedLabel(bar, theme=t, text="0 ligne", anchor="e", font=mono_font(10))
        self.counter.pack(side="right")
        self.box = ctk.CTkTextbox(self, font=mono_font(11), wrap="none", state="disabled")
        self.box.grid(row=1, column=0, sticky="nsew")
        for level in LEVELS:
            self.box._textbox.tag_config(level, foreground=t.log_colors[level])  # type: ignore[attr-defined]
        self.replay()

    def _toggle_scroll(self) -> None:
        self.autoscroll = bool(self.scroll_switch.get())

    def replay(self) -> None:
        """Réaffiche le tampon (après un changement de thème, la page est recréée)."""
        self._set_text([])
        self._append(self.ctx.log_buffer.lines)

    def poll(self, limit: int = 200) -> list[tuple[str, str]]:
        """Vide la file de logs dans le tampon et la console ; retourne les nouvelles lignes (niveau, texte)."""
        fresh: list[tuple[str, str]] = []
        while len(fresh) < limit:
            try:
                fresh.append(self.ctx.log_queue.get_nowait())
            except Exception:
                break
        if fresh:
            self.ctx.log_buffer.extend(fresh)
            self._append(fresh)
        return fresh

    def _set_text(self, _lines: list[tuple[str, str]]) -> None:
        self.box.configure(state="normal")
        self.box.delete("1.0", "end")
        self.box.configure(state="disabled")
        self._lines_in_widget = 0

    def _append(self, lines: list[tuple[str, str]]) -> None:
        if not lines:
            return
        self.box.configure(state="normal")
        for level, text in lines:
            self.box.insert("end", text + "\n", level if level in LEVELS else "INFO")
        self._lines_in_widget += len(lines)
        excess = self._lines_in_widget - MAX_LOG_LINES
        if excess > 0:  # plafond : la console reste fluide quelle que soit la durée de la session
            self.box.delete("1.0", f"{excess + 1}.0")
            self._lines_in_widget = MAX_LOG_LINES
        if self.autoscroll:
            self.box.see("end")
        self.box.configure(state="disabled")
        self.counter.configure(text=f"{self._lines_in_widget} ligne(s)")

    @property
    def line_count(self) -> int:
        return self._lines_in_widget

    def clear(self) -> None:
        self.ctx.log_buffer.clear()
        self._set_text([])
        self.counter.configure(text="0 ligne")

    def open_logs_folder(self) -> None:
        folder = self.ctx.paths.log_dir
        folder.mkdir(parents=True, exist_ok=True)
        try:
            os.startfile(folder)  # type: ignore[attr-defined]
        except (OSError, AttributeError, tkinter.TclError):
            self.counter.configure(text=str(folder))
