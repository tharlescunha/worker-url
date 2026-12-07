"""Guarda dos robôs: Job Object do Windows e limpeza de robôs órfãos na partida do worker (M1).

Problema: `taskkill /T` mata a árvore pelo processo pai. Se o processo do meio já morreu, os netos ficam órfãos e a janela de
console do robô (CREATE_NEW_CONSOLE) fica aberta, como a da SRVVM824 em 02/12/2026. O Job Object agrupa o robô e TUDO que ele
abrir (mesmo órfão): terminar o job derruba todos.

O que muda no dia a dia: nada. O robô roda como sempre. O job só é usado onde o worker já encerrava o robô (parada remota,
timeout, inatividade). Robô que termina sozinho não é tocado. Qualquer falha aqui é engolida: sem Job Object o worker volta ao
`taskkill /T` de sempre.

Órfãos: o PID de cada robô é gravado em RUNTIME_DIR/robots.json (com a hora de criação). Na partida o worker encerra os que
ainda estão vivos com a mesma hora de criação (mesmo processo, não um PID reaproveitado); a task deles já foi recolocada na fila
pelo orquestrador, então um robô antigo vivo só atrapalharia a nova execução.
"""
from __future__ import annotations

import ctypes
import json
import logging
import os
import subprocess
import threading
from ctypes import wintypes
from pathlib import Path

import psutil

from app.core.constants import RUNTIME_DIR

logger = logging.getLogger(__name__)

ROBOTS_FILE = RUNTIME_DIR / "robots.json"

_JOB_OBJECT_EXTENDED_LIMIT_INFORMATION = 9
_PROCESS_SET_QUOTA_TERMINATE = 0x0100 | 0x0001
_IS_WINDOWS = os.name == "nt"

_lock = threading.Lock()
_jobs: dict[int, "RobotJob"] = {}


class RobotJob:
    """Um Job Object com um robô dentro. Falha vira `attached = False`, nunca exceção."""

    def __init__(self) -> None:
        self.handle = None
        self.attached = False
        if not _IS_WINDOWS:
            return
        try:
            kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
            kernel32.CreateJobObjectW.restype = wintypes.HANDLE
            kernel32.CreateJobObjectW.argtypes = [wintypes.LPVOID, wintypes.LPCWSTR]
            handle = kernel32.CreateJobObjectW(None, None)
            self.handle = handle or None
            self._kernel32 = kernel32
        except Exception:  # noqa: BLE001
            self.handle = None

    def attach(self, process: subprocess.Popen) -> bool:
        """Põe o robô no job. Devolve False (e segue sem job) se o Windows recusar."""
        if not self.handle:
            return False
        try:
            k = self._kernel32
            k.AssignProcessToJobObject.restype = wintypes.BOOL
            k.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
            ok = bool(k.AssignProcessToJobObject(self.handle, wintypes.HANDLE(int(process._handle))))  # noqa: SLF001
            self.attached = ok
            return ok
        except Exception:  # noqa: BLE001
            return False

    def terminate(self) -> bool:
        """Derruba o robô e todos os processos dele, inclusive os órfãos. True se o Windows aceitou."""
        if not (self.handle and self.attached):
            return False
        try:
            k = self._kernel32
            k.TerminateJobObject.restype = wintypes.BOOL
            k.TerminateJobObject.argtypes = [wintypes.HANDLE, wintypes.UINT]
            return bool(k.TerminateJobObject(self.handle, 1))
        except Exception:  # noqa: BLE001
            return False

    def close(self) -> None:
        """Solta o job SEM matar nada (o job não tem a opção de matar ao fechar)."""
        handle, self.handle = self.handle, None
        if not handle:
            return
        try:
            self._kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
            self._kernel32.CloseHandle(handle)
        except Exception:  # noqa: BLE001
            pass


def register_robot(process: subprocess.Popen) -> None:
    """Chamar logo depois do Popen: põe o robô num job e anota o PID para a limpeza de órfãos. Nunca levanta."""
    try:
        job = RobotJob()
        job.attach(process)
        with _lock:
            _jobs[process.pid] = job
        _remember_pid(process.pid)
    except Exception:  # noqa: BLE001
        logger.debug("Falha ao registrar o robô no guarda", exc_info=True)


def terminate_robot_job(pid: int) -> bool:
    """Derruba o job do robô (se houver). O `taskkill /T` de sempre continua rodando depois, como reforço."""
    with _lock:
        job = _jobs.get(pid)
    return bool(job and job.terminate())


def release_robot(pid: int) -> None:
    """Chamar quando a task acaba: solta o job e tira o PID da lista de órfãos. Nunca levanta e nunca mata."""
    try:
        with _lock:
            job = _jobs.pop(pid, None)
        if job is not None:
            job.close()
        _forget_pid(pid)
    except Exception:  # noqa: BLE001
        logger.debug("Falha ao liberar o robô no guarda", exc_info=True)


def cleanup_stale_task_files(log=None, directory: Path | None = None, min_age_seconds: float = 600.0) -> int:
    """SG2: na partida, apaga os arquivos temporários de tasks de uma execução anterior (task_N.json guarda parâmetros e
    credenciais em texto). Chamar DEPOIS de encerrar os robôs órfãos. Só apaga o que tem mais de `min_age_seconds`. Nunca levanta."""
    import time

    from app.core.constants import TMP_DIR

    log = log or logger
    removed = 0
    try:
        folder = directory or TMP_DIR
        now = time.time()
        for path in folder.glob("task_*"):
            try:
                if path.is_file() and now - path.stat().st_mtime >= min_age_seconds:
                    path.unlink()
                    removed += 1
            except Exception:  # noqa: BLE001
                continue
        if removed:
            log.info("Arquivos temporários de tasks antigas apagados na partida | quantidade=%s", removed)
    except Exception:  # noqa: BLE001
        log.debug("Falha na limpeza de arquivos temporários de tasks", exc_info=True)
    return removed


# ---------------------------------------------------------------------------------------------------- órfãos na partida
def _read_robots(path: Path = ROBOTS_FILE) -> dict[str, float]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return {str(pid): float(created) for pid, created in data.items()} if isinstance(data, dict) else {}
    except Exception:  # noqa: BLE001
        return {}


def _write_robots(robots: dict[str, float], path: Path = ROBOTS_FILE) -> None:
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(robots), encoding="utf-8")
        os.replace(tmp, path)
    except Exception:  # noqa: BLE001
        logger.debug("Falha ao gravar a lista de robôs", exc_info=True)


def _remember_pid(pid: int, path: Path = ROBOTS_FILE) -> None:
    with _lock:
        robots = _read_robots(path)
        try:
            robots[str(pid)] = psutil.Process(pid).create_time()
        except Exception:  # noqa: BLE001
            return
        _write_robots(robots, path)


def _forget_pid(pid: int, path: Path = ROBOTS_FILE) -> None:
    with _lock:
        robots = _read_robots(path)
        if robots.pop(str(pid), None) is not None:
            _write_robots(robots, path)


def kill_orphan_robots(log=None, path: Path = ROBOTS_FILE) -> list[int]:
    """Na partida do worker: encerra os robôs de uma execução anterior que ainda estão vivos. Nunca levanta.

    Só mata o processo cujo PID e hora de criação batem com o que foi gravado (um PID reaproveitado por outro programa tem
    outra hora de criação e é deixado em paz). Depois zera a lista.
    """
    log = log or logger
    killed: list[int] = []
    try:
        robots = _read_robots(path)
        for pid_text, created in robots.items():
            try:
                proc = psutil.Process(int(pid_text))
                if abs(proc.create_time() - created) > 1.0:
                    continue
                children = proc.children(recursive=True)
                for child in children:
                    try:
                        child.kill()
                    except Exception:  # noqa: BLE001
                        pass
                proc.kill()
                killed.append(int(pid_text))
                log.warning("Robô órfão de uma execução anterior encerrado na partida | pid=%s", pid_text)
            except (psutil.NoSuchProcess, psutil.AccessDenied, ValueError):
                continue
            except Exception:  # noqa: BLE001
                log.debug("Falha ao encerrar robô órfão pid=%s", pid_text, exc_info=True)
        if robots:
            _write_robots({}, path)
    except Exception:  # noqa: BLE001
        log.debug("Falha na limpeza de robôs órfãos", exc_info=True)
    return killed
