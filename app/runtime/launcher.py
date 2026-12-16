"""Inicializador do worker em Python (alternativa ao iniciar_worker.bat).

Existe para máquinas onde antivírus/EDR apaga o `iniciar_worker.bat`. Faz o mesmo que o .bat:
- antes de cada (re)início: pede o pacote do worker ao Regente (sem Git); se não der, git fetch + checkout +
  reset --hard + clean (sobe sempre na versão do repositório);
- instala as dependências quando o requirements.txt muda;
- roda o supervisor (`python -m app.runtime.supervisor`) e, se ele cair, sobe de novo em 10 s;
- código 130 (Ctrl+C) encerra de vez.

Uso (com o python do ambiente do worker, dentro da pasta do runtime):
    C:\\OrkaFlow\\venvs\\worker-runtime\\Scripts\\python.exe -m app.runtime.launcher

Só usa a biblioteca padrão. Não importa nada do restante do worker, para continuar funcionando
mesmo quando o `git reset` troca os arquivos por baixo dele.
"""
from __future__ import annotations

import os
import shutil
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path

BRANCH = "main"
RESTART_DELAY_SECONDS = 10
RETRY_DELAY_SECONDS = 30
LOG_MAX_BYTES = 1_048_576
GIT_TIMEOUT_SECONDS = 300
PIP_TIMEOUT_SECONDS = 1800
PACKAGE_TIMEOUT_SECONDS = 300
POST_SWAP_WAIT_SECONDS = 30  # depois de trocar o código, dá tempo ao antivírus/EDR de examinar os arquivos novos
POST_SWAP_WAIT_ENV = "ORKAFLOW_POST_SWAP_WAIT"
EXIT_PACKAGE_UPDATED = 10  # mesmo valor de package_update.EXIT_UPDATED
PACKAGE_DISABLE_ENV = "ORKAFLOW_PACKAGE_UPDATE"  # "0" desliga o pacote e usa só o Git
EXIT_INTERRUPTED = 130


class Paths:
    def __init__(self, base: Path):
        self.base = base
        self.repo = base / "bots" / "worker-runtime"
        self.logs = base / "logs"
        self.runtime = base / "runtime"
        self.log_file = self.logs / "launcher.log"
        self.req_stamp = self.runtime / "requirements.installed"
        self.package_marker = self.runtime / "package_commit.json"


def default_base() -> Path:
    # ORKAFLOW_BASE_DIR existe só para testes; em produção é sempre C:\OrkaFlow.
    return Path(os.environ.get("ORKAFLOW_BASE_DIR") or r"C:\OrkaFlow")


def log(paths: Paths, message: str) -> None:
    line = f"[{datetime.now():%d/%m/%Y %H:%M:%S}] {message}"
    print(f"[LAUNCHER] {line}", flush=True)
    try:
        paths.logs.mkdir(parents=True, exist_ok=True)
        with paths.log_file.open("a", encoding="utf-8", errors="replace") as fh:
            fh.write(line + "\n")
    except OSError:
        pass


def rotate_log(paths: Paths) -> None:
    try:
        if paths.log_file.exists() and paths.log_file.stat().st_size > LOG_MAX_BYTES:
            old = paths.log_file.with_name(paths.log_file.name + ".old")
            os.replace(paths.log_file, old)
    except OSError:
        pass


def _git(paths: Paths, *args: str) -> subprocess.CompletedProcess:
    env = {**os.environ, "GIT_TERMINAL_PROMPT": "0"}
    return subprocess.run(
        ["git", *args],
        cwd=str(paths.repo),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=GIT_TIMEOUT_SECONDS,
        env=env,
    )


def _git_logged(paths: Paths, *args: str) -> bool:
    """Roda o git, registra a saída no launcher.log e diz se deu certo. Nunca levanta erro."""
    try:
        result = _git(paths, *args)
    except (OSError, subprocess.SubprocessError) as exc:
        log(paths, f"git {args[0]} não rodou: {exc}")
        return False
    output = ((result.stdout or "") + (result.stderr or "")).strip()
    if output:
        log(paths, f"git {args[0]}: {output[:500]}")
    return result.returncode == 0


def _post_swap_wait() -> int:
    try:
        return max(0, int(os.environ.get(POST_SWAP_WAIT_ENV, POST_SWAP_WAIT_SECONDS)))
    except ValueError:
        return POST_SWAP_WAIT_SECONDS


def update_by_package(paths: Paths, python: str, sleep=time.sleep) -> bool:
    """Pede o pacote ao Regente. True = código em dia por esse caminho; False = usar o Git. Nunca levanta erro.

    Se o código foi trocado agora, espera um pouco antes de devolver: nas máquinas com EDR o worker chegou a ser
    encerrado de fora (código 57005) logo depois de abrir arquivos recém-gravados.
    """
    if os.environ.get(PACKAGE_DISABLE_ENV, "").strip() == "0":
        return False
    try:
        result = subprocess.run(
            [python, "-m", "app.runtime.package_update"],
            cwd=str(paths.repo),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=PACKAGE_TIMEOUT_SECONDS,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        log(paths, f"Pacote do Regente não rodou ({exc}). Usando o Git.")
        return False
    output = ((result.stdout or "") + (result.stderr or "")).strip()
    if output:
        log(paths, f"pacote: {output[-500:]}")
    if result.returncode == EXIT_PACKAGE_UPDATED:
        wait = _post_swap_wait()
        if wait:
            log(paths, f"Código trocado pelo pacote. Aguardando {wait}s antes de abrir o worker (antivírus).")
            sleep(wait)
        return True
    return result.returncode == 0


def update_code(paths: Paths) -> None:
    if not _git_logged(paths, "fetch", "--all", "--prune"):
        log(paths, "AVISO: git fetch falhou - possível falha de rede. Mantendo a versão local.")
        return
    _git_logged(paths, "checkout", "--force", BRANCH)
    if not _git_logged(paths, "reset", "--hard", f"origin/{BRANCH}"):
        log(paths, "ERRO: git reset --hard falhou. Mantendo a versão local.")
        return
    _git_logged(paths, "clean", "-fd")
    try:
        # O Git acabou de definir a versão: o marcador do pacote (se houver) ficou velho.
        paths.package_marker.unlink(missing_ok=True)
    except OSError:
        pass
    try:
        short = _git(paths, "rev-parse", "--short", "HEAD").stdout.strip()
        if short:
            log(paths, f"Código atualizado. Versão {short}")
    except (OSError, subprocess.SubprocessError):
        pass


def install_requirements(paths: Paths, python: str) -> None:
    req = paths.repo / "requirements.txt"
    if not req.exists():
        return
    try:
        if paths.req_stamp.exists() and paths.req_stamp.read_bytes() == req.read_bytes():
            return
    except OSError:
        pass

    log(paths, "requirements.txt mudou. Instalando dependências...")
    try:
        result = subprocess.run(
            [python, "-m", "pip", "install", "-r", "requirements.txt", "--quiet"],
            cwd=str(paths.repo),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=PIP_TIMEOUT_SECONDS,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        log(paths, f"AVISO: pip install não rodou ({exc}). Seguindo com o ambiente atual.")
        return
    if result.returncode != 0:
        detail = ((result.stdout or "") + (result.stderr or "")).strip()
        log(paths, f"AVISO: pip install falhou. Seguindo com o ambiente atual. {detail[-300:]}")
        return
    try:
        paths.runtime.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(req, paths.req_stamp)
    except OSError:
        pass


def run_cycle(paths: Paths, python: str, sleep=time.sleep) -> int | None:
    """Um ciclo: atualiza e roda o supervisor. Devolve o código de saída, ou None se nem pôde começar."""
    if not paths.repo.is_dir():
        log(paths, f"ERRO: pasta do worker não encontrada em {paths.repo}. Nova tentativa em {RETRY_DELAY_SECONDS}s.")
        return None
    if not Path(python).exists():
        log(paths, f"ERRO: python do ambiente não encontrado em {python}. Nova tentativa em {RETRY_DELAY_SECONDS}s.")
        return None

    if not update_by_package(paths, python, sleep):
        if not (paths.repo / ".git").exists():
            log(paths, f"ERRO: sem pacote e sem repositório Git em {paths.repo}. Nova tentativa em {RETRY_DELAY_SECONDS}s.")
            return None
        update_code(paths)
    install_requirements(paths, python)

    code = subprocess.call([python, "-m", "app.runtime.supervisor"], cwd=str(paths.repo))
    log(paths, f"Worker encerrou com código {code}.")
    return code


def main(base: Path | None = None, sleep=time.sleep) -> int:
    paths = Paths(base or default_base())
    python = sys.executable
    if os.name == "nt":
        try:
            os.system("title OrkaFlow Worker")
        except OSError:
            pass

    print("========================================")
    print("         ORKAFLOW WORKER (launcher Python)")
    print("========================================")
    print("Deixe esta janela aberta.")
    print("Reinicia sozinho em caso de erro. Ctrl+C para parar.\n", flush=True)

    try:
        while True:
            rotate_log(paths)
            log(paths, "=== Iniciando ciclo do worker ===")
            code = run_cycle(paths, python, sleep)
            if code is None:
                sleep(RETRY_DELAY_SECONDS)
                continue
            if code == EXIT_INTERRUPTED:
                log(paths, "Interrompido pelo usuário. Encerrando.")
                return EXIT_INTERRUPTED
            print(f"\n[LAUNCHER] Reiniciando em {RESTART_DELAY_SECONDS} segundos. Ctrl+C para parar.", flush=True)
            sleep(RESTART_DELAY_SECONDS)
    except KeyboardInterrupt:
        log(paths, "Interrompido pelo usuário. Encerrando.")
        return EXIT_INTERRUPTED


if __name__ == "__main__":
    sys.exit(main())
