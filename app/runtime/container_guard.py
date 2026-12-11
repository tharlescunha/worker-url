"""Limite de tamanho da pasta de saída (out/) de um container.

A pasta é do disco do servidor (bind mount): sem limite, um robô com defeito (ou hostil) enche o disco e derruba todos
os outros containers. O guarda mede a pasta a cada poucos segundos e, passando do limite, avisa na task e destrói o
container; a task termina como erro com o motivo no log. Limite: ORKAFLOW_OUT_MAX_MB (padrão 2048; 0 desliga).
"""
from __future__ import annotations

import os
import threading
from pathlib import Path

OUT_MAX_MB_ENV = "ORKAFLOW_OUT_MAX_MB"
DEFAULT_OUT_MAX_MB = 2048
CHECK_INTERVAL_SECONDS = 2.0


def out_limit_bytes(environ=None) -> int:
    """Limite em bytes; 0 = sem limite. Valor inválido cai no padrão (nunca desliga por engano)."""
    raw = (environ if environ is not None else os.environ).get(OUT_MAX_MB_ENV, "").strip()
    try:
        megabytes = int(raw) if raw else DEFAULT_OUT_MAX_MB
    except ValueError:
        megabytes = DEFAULT_OUT_MAX_MB
    return max(0, megabytes) * 1024 * 1024


def dir_size_bytes(path: Path) -> int:
    """Soma dos tamanhos dos arquivos (sem seguir links). Arquivo que some no meio da contagem é ignorado."""
    total = 0
    try:
        stack = [str(path)]
        while stack:
            with os.scandir(stack.pop()) as entries:
                for entry in entries:
                    try:
                        if entry.is_symlink():
                            continue
                        if entry.is_dir(follow_symlinks=False):
                            stack.append(entry.path)
                        else:
                            total += entry.stat(follow_symlinks=False).st_size
                    except OSError:
                        continue
    except OSError:
        pass
    return total


class OutDirGuard:
    def __init__(self, out_dir: Path, limit_bytes: int, on_exceeded, interval_seconds: float = CHECK_INTERVAL_SECONDS):
        self.out_dir = out_dir
        self.limit_bytes = limit_bytes
        self.on_exceeded = on_exceeded  # on_exceeded(size_bytes, limit_bytes)
        self.interval_seconds = interval_seconds
        self.exceeded = False
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def start(self) -> None:
        if self.limit_bytes <= 0:
            return
        self._thread = threading.Thread(target=self._run, daemon=True, name="out-dir-guard")
        self._thread.start()

    def _run(self) -> None:
        while not self._stop.wait(self.interval_seconds):
            if self.check_once():
                return

    def check_once(self) -> bool:
        """True se passou do limite (e já avisou/encerrou, uma única vez)."""
        if self.limit_bytes <= 0 or self.exceeded:
            return self.exceeded
        size = dir_size_bytes(self.out_dir)
        if size > self.limit_bytes:
            self.exceeded = True
            try:
                self.on_exceeded(size, self.limit_bytes)
            except Exception:  # noqa: BLE001
                pass
        return self.exceeded

    def stop(self) -> None:
        self._stop.set()
        if self._thread and self._thread.is_alive():
            self._thread.join(timeout=3)
