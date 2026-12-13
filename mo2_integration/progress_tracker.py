"""Progress tracker with ETA estimation using a rolling window of per-file durations."""
from __future__ import annotations

import time
from collections import deque


def format_seconds(seconds: float) -> str:
    s = int(seconds)
    if s < 60:
        return f"{s}s"
    if s < 3600:
        return f"{s // 60}min {s % 60}s"
    hours = s // 3600
    minutes = (s % 3600) // 60
    return f"{hours}h {minutes}min"


class ProgressTracker:
    """Emits per-file progress with rolling-window ETA estimation."""

    def __init__(self, total: int, window_size: int = 50, *, prior_seconds: float | None = None):
        self._prior = prior_seconds / total if total and prior_seconds else None
        self.total = total
        self.current = 0
        self.window_size = window_size
        self._recent_intervals: deque[float] = deque(maxlen=window_size)
        self._last_tick: float | None = None
        self._start_time: float = time.time()
        self._current_file: str = ""
        self._current_voice_type: str = ""
        self._current_plugin: str = ""

    def advance(self, file_name: str, voice_type: str, plugin: str) -> None:
        """Mark one file complete and record its elapsed time."""
        now = time.time()
        if self._last_tick is not None:
            self._recent_intervals.append(now - self._last_tick)
        self._last_tick = now
        self.current += 1
        self._current_file = file_name
        self._current_voice_type = voice_type
        self._current_plugin = plugin

    def snapshot(self) -> dict:
        """Return a serializable dict for WebSocket emit."""
        now = time.time()
        elapsed = now - self._start_time
        percent = (self.current / self.total * 100) if self.total else 0.0

        eta_seconds = self._prior * (self.total-self.current) if self._prior else None
        files_per_minute: float | None = None
        if self._recent_intervals:
            avg_interval = sum(self._recent_intervals) / len(self._recent_intervals)
            if avg_interval > 0:
                remaining = self.total - self.current
                weight = min(1., len(self._recent_intervals)/12) if self._prior else 1.
                eta_seconds = (avg_interval*weight + (self._prior or 0)*(1-weight)) * remaining
                files_per_minute = 60.0 / avg_interval

        return {
            "current": self.current,
            "total": self.total,
            "percent": round(percent, 2),
            "file_name": self._current_file,
            "voice_type": self._current_voice_type,
            "plugin": self._current_plugin,
            "eta_seconds": int(eta_seconds) if eta_seconds is not None else None,
            "eta_display": format_seconds(eta_seconds) if eta_seconds is not None else "—",
            "elapsed": format_seconds(elapsed),
            "files_per_minute": round(files_per_minute, 2) if files_per_minute else None,
        }
