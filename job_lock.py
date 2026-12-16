"""One job at a time for everything that uses the GPU or rewrites the output mod.

The web page and the command line run in separate processes, so the lock is a byte lock on a
file. Windows drops it when its process ends, so a crash never leaves the workshop locked.
"""
from __future__ import annotations

import os
from pathlib import Path
import threading

try:
    import msvcrt
except ImportError:  # not Windows: protects one process only
    msvcrt = None

PATH = Path(__file__).resolve().parent / "Temp" / "job.lock"
_guard = threading.Lock()
_held = None
_name = ""
#: Locked bytes cannot be read by others, so lock one far past the holder's name.
_BYTE = 1 << 20


class JobBusy(RuntimeError):
    def __init__(self, name=""):
        super().__init__(f"「{name}」正在运行，请等它结束后再试。" if name else "已有任务正在运行，请稍后再试。")


class Job:
    """Held from creation until `release()`, which may be called from any thread."""

    def __init__(self, name: str):
        global _held, _name
        with _guard:
            if _held is not None:
                raise JobBusy(_name)
            PATH.parent.mkdir(parents=True, exist_ok=True)
            handle = os.open(PATH, os.O_RDWR | os.O_CREAT | getattr(os, "O_BINARY", 0))
            try:
                if msvcrt:
                    os.lseek(handle, _BYTE, os.SEEK_SET)
                    msvcrt.locking(handle, msvcrt.LK_NBLCK, 1)
            except OSError:
                os.lseek(handle, 0, os.SEEK_SET)
                other = os.read(handle, 200).decode("utf-8", errors="replace")
                os.close(handle)
                raise JobBusy(other) from None
            os.ftruncate(handle, 0)
            os.lseek(handle, 0, os.SEEK_SET)
            os.write(handle, name.encode("utf-8"))
            self._handle, _held, _name = handle, self, name

    def release(self) -> None:
        global _held, _name
        with _guard:
            if _held is not self:
                return
            if msvcrt:
                os.lseek(self._handle, _BYTE, os.SEEK_SET)
                msvcrt.locking(self._handle, msvcrt.LK_UNLCK, 1)
            os.close(self._handle)
            _held, _name = None, ""

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.release()


def running() -> str:
    """Name of the job this process is running, or an empty string."""
    return _name
