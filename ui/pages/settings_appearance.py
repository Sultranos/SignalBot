"""Réglages > Apparence : choix du thème et éditeur de couleurs hexadécimales (custom_themes.json)."""
from __future__ import annotations

from tkinter import colorchooser
from typing import Any

import customtkinter as ctk

from v2.config.envfile import update_env_file
from v2.ui.context import PageContext
from v2.ui.theme import EDITABLE_KEYS, THEME_LABELS, is_valid_hex
from v2.ui.widgets.lcars_widgets import ThemedButton, ThemedLabel, bold_font


class AppearanceSection(ctk.CTkFrame):
    def __init__(self, master: Any, ctx: PageContext) -> None:
        super().__init__(master, fg_color="transparent")
        self.ctx, t = ctx, ctx.theme
        ThemedLabel(self, theme=t, text="THÈME VISUEL", font=bold_font(t, 16), anchor="w").pack(anchor="w", pady=(0, 8))
        row = ctk.CTkFrame(self, fg_color="transparent")
        row.pack(anchor="w")
        self.theme_var = ctk.StringVar(value=THEME_LABELS[t.name])
        ctk.CTkOptionMenu(row, values=list(THEME_LABELS.values()), variable=self.theme_var, width=240).pack(side="left")
        ThemedButton(row, theme=t, ids=ctx.ids, text="Appliquer", width=150, command=self.apply_theme).pack(side="left", padx=10)
        ThemedLabel(self, theme=t, text=f"COULEURS DU THÈME ACTIF ({THEME_LABELS[t.name]})", font=bold_font(t, 14),
                    anchor="w").pack(anchor="w", pady=(18, 6))
        self.entries: dict[str, ctk.CTkEntry] = {}
        self.swatches: dict[str, ctk.CTkFrame] = {}
        for key, label in EDITABLE_KEYS:
            line = ctk.CTkFrame(self, fg_color="transparent")
            line.pack(anchor="w", pady=3)
            ThemedLabel(line, theme=t, text=label, width=260, anchor="w").pack(side="left")
            entry = ctk.CTkEntry(line, width=110)
            entry.insert(0, t[key])
            entry.pack(side="left", padx=6)
            entry.bind("<KeyRelease>", lambda _e, k=key: self._sync_swatch(k))
            swatch = ctk.CTkFrame(line, width=34, height=22, corner_radius=4, fg_color=t[key])
            swatch.pack(side="left", padx=6)
            ThemedButton(line, theme=t, text="…", width=34, command=lambda k=key: self._pick(k)).pack(side="left")
            self.entries[key], self.swatches[key] = entry, swatch
        actions = ctk.CTkFrame(self, fg_color="transparent")
        actions.pack(anchor="w", pady=12)
        ThemedButton(actions, theme=t, ids=ctx.ids, text="Enregistrer les couleurs", width=230, command=self.save_colors).pack(side="left")
        ThemedButton(actions, theme=t, ids=ctx.ids, text="Réinitialiser", width=170, command=self.reset_colors).pack(side="left", padx=8)
        self.message = ThemedLabel(self, theme=t, text="", anchor="w")
        self.message.pack(anchor="w")

    def _theme_name(self) -> str:
        return next(name for name, label in THEME_LABELS.items() if label == self.theme_var.get())

    def _sync_swatch(self, key: str) -> None:
        value = self.entries[key].get().strip()
        if is_valid_hex(value):
            self.swatches[key].configure(fg_color=value)

    def _pick(self, key: str) -> None:
        _rgb, hex_value = colorchooser.askcolor(color=self.entries[key].get().strip() or None, parent=self)
        if hex_value:
            self.entries[key].delete(0, "end")
            self.entries[key].insert(0, hex_value)
            self._sync_swatch(key)

    def apply_theme(self) -> None:
        name = self._theme_name()
        update_env_file(self.ctx.paths.env_file, {"UI_THEME": name})
        self.ctx.set_theme(name)

    def save_colors(self) -> None:
        colors = {key: entry.get().strip() for key, entry in self.entries.items()}
        try:
            self.ctx.theme_store.save(self.ctx.theme.name, colors)
        except (ValueError, OSError) as exc:
            self.message.configure(text=str(exc), text_color=self.ctx.theme["alert"])
            return
        self.ctx.set_theme(self.ctx.theme.name)  # reconstruit l'interface avec les couleurs enregistrées

    def reset_colors(self) -> None:
        self.ctx.theme_store.reset(self.ctx.theme.name)
        self.ctx.set_theme(self.ctx.theme.name)
