"""Indicateurs système légers (CPU, mémoire) via l'API Windows, sans dépendance externe ; None ailleurs."""
from __future__ import annotations

import os


class SystemStats:
    def __init__(self) -> None:
        self._previous: tuple[int, int, int] | None = None

    def memory_percent(self) -> int | None:
        if os.name != "nt":
            return None
        import ctypes

        class MemoryStatus(ctypes.Structure):
            _fields_ = [("dwLength", ctypes.c_ulong), ("dwMemoryLoad", ctypes.c_ulong),
                        ("ullTotalPhys", ctypes.c_ulonglong), ("ullAvailPhys", ctypes.c_ulonglong),
                        ("ullTotalPageFile", ctypes.c_ulonglong), ("ullAvailPageFile", ctypes.c_ulonglong),
                        ("ullTotalVirtual", ctypes.c_ulonglong), ("ullAvailVirtual", ctypes.c_ulonglong),
                        ("ullAvailExtendedVirtual", ctypes.c_ulonglong)]

        status = MemoryStatus()
        status.dwLength = ctypes.sizeof(MemoryStatus)
        try:
            ok = ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(status))  # type: ignore[attr-defined]
        except (AttributeError, OSError):
            return None
        return int(status.dwMemoryLoad) if ok else None

    def cpu_percent(self) -> int | None:
        """Charge CPU depuis le dernier appel (None au premier appel)."""
        if os.name != "nt":
            return None
        import ctypes
        from ctypes import wintypes

        idle, kernel, user = (wintypes.FILETIME() for _ in range(3))
        try:
            ok = ctypes.windll.kernel32.GetSystemTimes(  # type: ignore[attr-defined]
                ctypes.byref(idle), ctypes.byref(kernel), ctypes.byref(user))
        except (AttributeError, OSError):
            return None
        if not ok:
            return None
        now = tuple((f.dwHighDateTime << 32) | f.dwLowDateTime for f in (idle, kernel, user))
        previous, self._previous = self._previous, now  # type: ignore[assignment]
        if previous is None:
            return None
        d_idle, d_kernel, d_user = (a - b for a, b in zip(now, previous))
        total = d_kernel + d_user  # « kernel » inclut le temps d'inactivité
        return None if total <= 0 else max(0, min(100, round(100 * (total - d_idle) / total)))
