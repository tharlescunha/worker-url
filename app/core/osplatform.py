"""Pontos em que o worker depende do sistema operacional (fase 1b do plano de containers).

Regra desta camada: o ramo Windows é o código que já rodava em produção, só movido de lugar, sem nenhuma mudança de
comportamento. O ramo não-Windows existe para o worker conseguir rodar no Linux (serviço systemd, modo container).
Cada função lê IS_WINDOWS na hora da chamada, então os testes conseguem exercitar os dois ramos.
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import psutil

IS_WINDOWS = sys.platform == "win32"


def venv_python(venv_dir: Path | str) -> Path:
    """Python de uma venv: Scripts/python.exe no Windows, bin/python no Linux."""
    venv_dir = Path(venv_dir)
    if IS_WINDOWS:
        return venv_dir / "Scripts" / "python.exe"
    return venv_dir / "bin" / "python"


def robot_creationflags() -> int:
    """creationflags do Popen do robô: console próprio no Windows; nos demais sistemas o argumento não existe."""
    if IS_WINDOWS:
        return subprocess.CREATE_NEW_CONSOLE
    return 0


def kill_process_tree(pid: int) -> None:
    """Mata o processo e todos os descendentes. Nunca levanta exceção."""
    if IS_WINDOWS:
        subprocess.run(
            ["taskkill", "/F", "/T", "/PID", str(pid)],
            capture_output=True,
            text=True,
            shell=False,
            check=False,
        )
        return
    _kill_tree_with_psutil(pid)


def _kill_tree_with_psutil(pid: int) -> None:
    try:
        parent = psutil.Process(pid)
    except psutil.Error:
        return
    try:
        victims = parent.children(recursive=True)
    except psutil.Error:
        victims = []
    victims.append(parent)
    for process in victims:
        try:
            process.kill()
        except psutil.Error:
            pass
