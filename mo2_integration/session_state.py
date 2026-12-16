"""Pause/resume state for long-running generation sessions."""
from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import datetime, timezone
from enum import Enum
from pathlib import Path


class SessionStatus(str, Enum):
    IN_PROGRESS = "in_progress"
    PAUSED = "paused"
    COMPLETED = "completed"


@dataclass
class SessionState:
    path: Path
    status: SessionStatus
    phase: str
    work_list: list[str]
    completed_files: list[str]
    selected_mods: list[str]
    started_at: str
    paused_at: str | None = None
    #: Every list the job was started with, plus its CSV. Empty for sessions saved before 4.5.1.
    selection: dict = field(default_factory=dict)

    def __post_init__(self):
        self._done = set(self.completed_files)

    @property
    def progress_percent(self) -> float:
        total = len(self.work_list)
        if total == 0:
            return 0.0
        return len(self.completed_files) / total * 100

    @classmethod
    def load(cls, path: Path) -> "SessionState | None":
        path = Path(path)
        if not path.exists():
            return None
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            return cls(
                path=path,
                status=SessionStatus(data["status"]),
                phase=data["phase"],
                work_list=data["work_list"],
                completed_files=data["completed_files"],
                selected_mods=data["selected_mods"],
                started_at=data["started_at"],
                paused_at=data.get("paused_at"),
                selection=data.get("selection") or {},
            )
        except (OSError, ValueError, KeyError, TypeError):
            return None

    def save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        data = {
            "status": self.status.value,
            "phase": self.phase,
            "work_list": self.work_list,
            "completed_files": self.completed_files,
            "selected_mods": self.selected_mods,
            "started_at": self.started_at,
            "paused_at": self.paused_at,
            "selection": self.selection,
        }
        from director_audio import save_json
        save_json(self.path, data)

    def pause(self) -> None:
        self.status = SessionStatus.PAUSED
        self.paused_at = datetime.now(timezone.utc).isoformat()
        self.save()

    def mark_complete(self, stem: str) -> None:
        if stem not in self._done:
            self._done.add(stem)
            self.completed_files.append(stem)

    def delete(self) -> None:
        if self.path.exists():
            self.path.unlink()
