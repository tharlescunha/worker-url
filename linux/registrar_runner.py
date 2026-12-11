"""Cadastra esta maquina Linux no Regente (equivalente sem janela do configurar_worker.bat).

Uso (como o usuario de servico, com o venv do worker):
    ORKAFLOW_BASE_DIR=/opt/orkaflow /opt/orkaflow/venvs/worker-runtime/bin/python linux/registrar_runner.py

Pergunta a URL da API, o login do painel e a senha (a senha nao aparece na tela nem fica no historico do shell).
Grava runner.json (token da maquina) e auth.json com permissao 0600. Nao prepara o runtime (git clone + pip sao feitos a mao) nem cria BAT ou atalho.
"""
from __future__ import annotations

import getpass
import os
import socket
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

DEFAULT_API_URL = "http://10.50.156.202:8008"


def _ask(prompt: str, default: str = "") -> str:
    suffix = f" [{default}]" if default else ""
    value = input(f"{prompt}{suffix}: ").strip()
    return value or default


def main() -> int:
    if os.name == "nt":
        print("Este script e so para Linux. No Windows use o configurar_worker.bat.")
        return 2
    if not os.environ.get("ORKAFLOW_BASE_DIR"):
        print("Defina ORKAFLOW_BASE_DIR (ex.: /opt/orkaflow) antes de rodar.")
        return 2

    from app.installer import runner_registration as rr

    # Windows-only: BAT e atalho na area de trabalho nao existem no Linux (o servico systemd faz esse papel).
    rr.create_worker_bat = lambda: ""
    rr.create_desktop_shortcut = lambda run_as_admin=False: ""
    # O repositorio e o venv do worker ja foram preparados a mao (git clone + pip); aqui so cadastra.
    rr.install_or_update_worker_runtime = lambda: type("R", (), {"__dict__": {"message": "preparado manualmente"}})()

    host = socket.gethostname()
    data = rr.InstallerInput(
        base_url=_ask("URL da API", DEFAULT_API_URL).rstrip("/"),
        login=_ask("Login do painel"),
        password=getpass.getpass("Senha do painel: ") if sys.stdin.isatty() else input().strip(),
        runner_name=_ask("Nome da maquina no painel", host.upper()),
        runner_label=_ask("Descricao (aparece no painel)", f"Linux {host}"),
        access_remote=False,
        run_as_admin=False,
    )
    if not data.login or not data.password:
        print("Login e senha sao obrigatorios.")
        return 2

    result = rr.run_registration_flow(data, progress_callback=lambda m: print(f"  {m}", flush=True))
    runtime = result.get("runtime") or {}
    print("\nMaquina cadastrada. Runtime:", runtime.get("message") or runtime)
    base = Path(os.environ["ORKAFLOW_BASE_DIR"]) / "config"
    for path in base.glob("*.json"):  # token da maquina, login e credencial do git: so o usuario de servico le
        path.chmod(0o600)
    print("Proximo passo: sudo ./linux/instalar_servico.sh e depois systemctl start orkaflow-worker")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
