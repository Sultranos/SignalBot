"""Travail en arrière-plan pour l'interface : un thread daemon, résultat rendu au thread Tk par interrogation périodique."""
from __future__ import annotations

import queue
import threading
import tkinter
from typing import Any, Callable, TypeVar

T = TypeVar("T")
POLL_MS = 100


def run_in_background(
    widget: Any, work: Callable[[Callable[[int, int], None]], T],
    on_done: Callable[[T | None, BaseException | None], None],
    on_progress: Callable[[int, int], None] | None = None,
    schedule: Callable[[int, Callable[[], None]], None] | None = None,
) -> threading.Thread:
    """Exécute `work(progress)` hors du thread Tk ; `on_done(résultat, erreur)` et `on_progress` reviennent dans Tk.

    Si le widget est détruit entre-temps, le résultat est abandonné sans erreur.
    """
    results: queue.Queue[tuple[str, Any, Any]] = queue.Queue()

    def target() -> None:
        try:
            value = work(lambda done, total: results.put(("progress", done, total)))
        except BaseException as exc:  # rendu à l'appelant : le thread ne doit jamais mourir en silence
            results.put(("error", exc, None))
            return
        results.put(("done", value, None))

    plan = schedule or (lambda delay, func: widget.after(delay, func))

    def poll() -> None:
        try:
            if not widget.winfo_exists():
                return
        except tkinter.TclError:
            return
        try:
            while True:
                kind, first, second = results.get_nowait()
                if kind == "progress":
                    if on_progress is not None:
                        on_progress(first, second)
                    continue
                on_done(first, None) if kind == "done" else on_done(None, first)
                return
        except queue.Empty:
            plan(POLL_MS, poll)

    thread = threading.Thread(target=target, name="ui-background", daemon=True)
    thread.start()
    plan(POLL_MS, poll)
    return thread


def percent(done: int, total: int) -> int:
    return min(100, done * 100 // total) if total > 0 else 0
