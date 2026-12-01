"""Header LCARS « Data Cascade » (1/3 supérieur) : matrice 4x3 de labels PRÉ-ALLOUÉS + commandes globales.

Les 12 labels sont créés une seule fois ; `render()` ne fait que `configure(text=...)` sur ceux dont le texte change :
aucune recréation de widget à chaque tick.
"""
from __future__ import annotations

from typing import Any, Callable, Mapping

import customtkinter as ctk

from v2.ui.state import CASCADE_KEYS, CASCADE_LAYOUT
from v2.ui.theme import Theme, text_on
from v2.ui.widgets.lcars_widgets import MatrixIds, ThemedButton, ThemedLabel, bold_font, mono_font

HEADER_HEIGHT = 130
STATE_TEXT = {"paused": "01-START", "listening": "01-PAUSE", "stopping": "01-STOPPING..."}


class DataCascade(ctk.CTkFrame):
    def __init__(self, master: Any, *, theme: Theme, ids: MatrixIds, version: str,
                 on_toggle: Callable[[], None], on_clear_alert: Callable[[], None]) -> None:
        super().__init__(master, fg_color="transparent", corner_radius=0, height=HEADER_HEIGHT)
        self.theme = theme
        self.labels: dict[str, ThemedLabel] = {}  # pré-alloués : jamais recréés
        self._shown: dict[str, str] = {}
        self._alert_frames: list[tuple[Any, str]] = []
        self.grid_propagate(False)
        self.grid_columnconfigure(1, weight=1)
        self.grid_rowconfigure(0, weight=1)
        self._build_elbow(version)
        self._build_matrix()
        self._build_controls(ids, on_toggle, on_clear_alert)
        self.render({key: "" for key in CASCADE_KEYS})

    # ------------------------------------------------------------------ construction

    def _build_elbow(self, version: str) -> None:
        t = self.theme
        if not t.lcars:
            ThemedLabel(self, theme=t, text=f"SIGNAL//BOT v{version}", text_color=t["accent"],
                        font=mono_font(16, "bold")).grid(row=0, column=0, sticky="w", padx=(12, 8))
            return
        arc = t["accent_dim"] if t.picard else t["accent"]
        trim = {"border_width": 2, "border_color": t["accent"]} if t.picard else {}
        elbow = ctk.CTkFrame(self, width=210, height=HEADER_HEIGHT, fg_color=arc, corner_radius=40, **trim)
        elbow.grid(row=0, column=0, sticky="nsw", padx=(0, 2))
        elbow.grid_propagate(False)
        top_fill = ctk.CTkFrame(elbow, width=70, height=34, fg_color=arc, corner_radius=0)
        top_fill.place(x=140, y=0)
        left_fill = ctk.CTkFrame(elbow, width=70, height=HEADER_HEIGHT - 40, fg_color=arc, corner_radius=0)
        left_fill.place(x=0, y=40)
        ThemedLabel(elbow, theme=t, text=f"SIGNALBOT V2 v{version}", text_color=text_on(arc), anchor="w",
                    font=bold_font(t, 11)).place(x=40, y=HEADER_HEIGHT - 58)
        ThemedLabel(elbow, theme=t, text="LCARS-47101", text_color=text_on(arc), anchor="w",
                    font=bold_font(t, 14)).place(x=40, y=HEADER_HEIGHT - 34)
        self._alert_frames += [(elbow, arc), (top_fill, arc), (left_fill, arc)]

    def _build_matrix(self) -> None:
        t = self.theme
        cascade = ctk.CTkFrame(self, border_width=t["border"], corner_radius=t["btn_radius"])
        cascade.grid(row=0, column=1, sticky="nsew", padx=2)
        self.matrix = cascade
        font = mono_font(11)
        for r, keys in enumerate(CASCADE_LAYOUT):
            cascade.grid_rowconfigure(r, weight=1)
            for c, key in enumerate(keys):
                cascade.grid_columnconfigure(c, weight=1, uniform="cascade")
                label = ThemedLabel(cascade, theme=t, text="", anchor="w", font=font, text_color=t["accent"])
                label.grid(row=r, column=c, sticky="ew", padx=(12, 4), pady=1)
                self.labels[key] = label

    def _build_controls(self, ids: MatrixIds, on_toggle: Callable[[], None], on_clear_alert: Callable[[], None]) -> None:
        t = self.theme
        controls = ctk.CTkFrame(self, fg_color="transparent", corner_radius=0)
        controls.grid(row=0, column=2, sticky="nsew", padx=(2, 0))
        controls.grid_columnconfigure(0, weight=1)
        controls.grid_rowconfigure((0, 1), weight=1)
        self.toggle_button = ThemedButton(
            controls, theme=t, ids=ids, kind="pill", text="01-START", width=230, height=60, command=on_toggle,
            font=bold_font(t, 15), fg_color=t["accent"], hover_color=t["accent_hover"], text_color=t["on_accent"])
        self.toggle_button.grid(row=0, column=0, sticky="s", pady=(0, 4))
        # Bandeau 02-ALERT : un clic remet l'alerte à zéro.
        self.alert_status = ThemedLabel(controls, theme=t, width=230, height=40, corner_radius=t["btn_radius"],
                                        font=bold_font(t, 13), **t.status_style(False))
        self.alert_status.grid(row=1, column=0, sticky="n", pady=(4, 0))
        self.alert_status.bind("<Button-1>", lambda _e: on_clear_alert())

    # ------------------------------------------------------------------ mises à jour en place

    def render(self, texts: Mapping[str, str]) -> int:
        """Met à jour UNIQUEMENT les labels dont le texte a changé ; retourne leur nombre."""
        changed = 0
        for key, label in self.labels.items():
            text = texts.get(key, "")
            if self._shown.get(key) != text:
                label.configure(text=text)
                self._shown[key] = text
                changed += 1
        return changed

    def set_state(self, state: str) -> None:
        """'paused' | 'listening' | 'stopping' : texte et disponibilité du bouton 01-START / PAUSE."""
        self.toggle_button.configure(text=STATE_TEXT.get(state, "01-START"),
                                     state="disabled" if state == "stopping" else "normal")

    def set_alert(self, active: bool, level: str = "") -> None:
        t = self.theme
        self.alert_status.configure(**t.status_style(active, level))
        for frame, normal in self._alert_frames:
            frame.configure(fg_color=t["alert"] if active else normal)
        self.matrix.configure(border_color=t["alert"] if active else t["accent_dim"])
