"""Atualização do código do worker pelo pacote (.zip) entregue pelo Regente (dez/2026).

O launcher chama este módulo antes de abrir o worker (``python -m app.runtime.package_update``):
- pergunta ao Regente qual commit está publicado (``/worker/package/info``);
- se for o mesmo do marcador local, não baixa nada;
- se for outro, baixa o .zip, confere o sha256 e os nomes dos arquivos, monta numa pasta ao lado e troca;
- grava o marcador ``runtime/package_commit.json`` (commit e número de commits, usados no painel).

Código de saída: 0 = código já estava em dia; 10 = código trocado agora; 2 = não deu (chave desligada, Regente fora do ar, hash errado...) e o launcher
usa o Git como sempre. Nunca deixa a pasta do worker pela metade: a troca é desfeita se falhar.
A pasta ``.git`` nunca é tocada.
Os .bat/.cmd que antivírus ou EDR bloquearem ficam como estavam (o launcher Python não os usa).
Depois de uma troca o launcher espera 30 s antes de abrir o worker (ver launcher.POST_SWAP_WAIT_SECONDS).
"""
from __future__ import annotations

import hashlib
import io
import json
import os
import shutil
import sys
import zipfile
from pathlib import PurePosixPath
from pathlib import Path

import requests

EXIT_OK = 0
EXIT_USE_GIT = 2
EXIT_UPDATED = 10  # trocou o código agora: o launcher espera um pouco antes de abrir o worker

MAX_PACKAGE_BYTES = 5 * 1024 * 1024
MAX_UNPACKED_BYTES = 50 * 1024 * 1024
PACKAGE_MARKER = ".regente-package.json"
REQUIRED_FILES = ("app/runtime/supervisor.py", "requirements.txt", PACKAGE_MARKER)
API_PREFIX = "/api/v1/worker/package"
INFO_TIMEOUT = 30
DOWNLOAD_TIMEOUT = 120


class PackageError(Exception):
    """Qualquer motivo para não usar o pacote; o launcher cai no Git."""


# ---------------------------------------------------------------- marcador
def marker_file(runtime_dir: Path) -> Path:
    return runtime_dir / "package_commit.json"


def read_marker(runtime_dir: Path) -> dict | None:
    try:
        data = json.loads(marker_file(runtime_dir).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    commit = str(data.get("commit") or "").strip().lower()
    if len(commit) < 7:
        return None
    return {"commit": commit, "commits": data.get("commits")}


def write_marker(runtime_dir: Path, commit: str, commits) -> None:
    runtime_dir.mkdir(parents=True, exist_ok=True)
    marker_file(runtime_dir).write_text(json.dumps({"commit": commit, "commits": commits}), encoding="utf-8")


# ---------------------------------------------------------------- validação
def check_zip(data: bytes, expected_sha256: str) -> zipfile.ZipFile:
    if len(data) == 0 or len(data) > MAX_PACKAGE_BYTES:
        raise PackageError(f"tamanho do pacote fora do limite ({len(data)} bytes)")
    if hashlib.sha256(data).hexdigest() != expected_sha256.lower():
        raise PackageError("sha256 do pacote não confere")
    try:
        zf = zipfile.ZipFile(io.BytesIO(data))
        bad = zf.testzip()
    except zipfile.BadZipFile as exc:
        raise PackageError(f"pacote corrompido: {exc}") from exc
    if bad:
        raise PackageError(f"arquivo corrompido no pacote: {bad}")

    total = 0
    names = set()
    for info in zf.infolist():
        name = info.filename
        posix = PurePosixPath(name)
        if "\\" in name or name.startswith("/") or ".." in posix.parts or (len(name) > 1 and name[1] == ":"):
            raise PackageError(f"nome de arquivo inseguro no pacote: {name}")
        if posix.parts and posix.parts[0] == ".git":
            raise PackageError("o pacote não pode conter .git")
        total += info.file_size
        names.add(name.rstrip("/"))
    if total > MAX_UNPACKED_BYTES:
        raise PackageError("pacote grande demais depois de descompactar")
    for required in REQUIRED_FILES:
        if required not in names:
            raise PackageError(f"pacote sem {required}")
    return zf


# ---------------------------------------------------------------- troca da pasta
def _optional(name: str) -> bool:
    """.bat/.cmd não são necessários no launcher Python e antivírus/EDR (Check Point) costumam bloqueá-los."""
    return name.lower().endswith((".bat", ".cmd"))


def apply_package(repo_dir: Path, zf: zipfile.ZipFile) -> list[str]:
    """Troca o conteúdo da pasta (menos .git) pelo do pacote; se falhar, devolve o que havia.

    Devolve os nomes (.bat/.cmd) que não puderam ser trocados e ficaram como estavam; o resto é tudo ou nada.
    """
    skipped: list[str] = []
    staging = repo_dir.parent / (repo_dir.name + ".novo")
    backup = repo_dir.parent / (repo_dir.name + ".antigo")
    for folder in (staging, backup):
        shutil.rmtree(folder, ignore_errors=True)
    staging.mkdir(parents=True, exist_ok=True)  # pode sobrar um .bat preso por antivírus de uma vez anterior
    zf.extractall(staging)

    moved_old: list[str] = []
    moved_new: list[str] = []
    try:
        backup.mkdir(parents=True, exist_ok=True)
        for entry in list(repo_dir.iterdir()):
            if entry.name == ".git":
                continue
            try:
                os.replace(entry, backup / entry.name)
            except OSError:
                if not _optional(entry.name):
                    raise
                skipped.append(entry.name)
                continue
            moved_old.append(entry.name)
        for entry in list(staging.iterdir()):
            if entry.name in skipped:
                continue
            try:
                os.replace(entry, repo_dir / entry.name)
            except OSError:
                if not _optional(entry.name):
                    raise
                skipped.append(entry.name)
                continue
            moved_new.append(entry.name)
    except Exception as exc:  # noqa: BLE001 - qualquer falha desfaz a troca
        for name in moved_new:
            _remove(repo_dir / name)
        for name in moved_old:
            try:
                os.replace(backup / name, repo_dir / name)
            except OSError:
                pass
        shutil.rmtree(staging, ignore_errors=True)
        raise PackageError(f"não foi possível trocar os arquivos ({exc}); a versão anterior foi mantida") from exc

    shutil.rmtree(backup, ignore_errors=True)
    shutil.rmtree(staging, ignore_errors=True)
    return skipped


def _remove(path: Path) -> None:
    if path.is_dir():
        shutil.rmtree(path, ignore_errors=True)
    else:
        try:
            path.unlink()
        except OSError:
            pass


# ---------------------------------------------------------------- Regente
def _post(http, base_url: str, route: str, body: dict, timeout: int):
    try:
        return http.post(f"{base_url.rstrip('/')}{API_PREFIX}/{route}", json=body, timeout=timeout)
    except requests.RequestException as exc:
        raise PackageError(f"Regente não respondeu ({type(exc).__name__})") from exc


def update(repo_dir: Path, runtime_dir: Path, base_url: str, uuid: str, token: str, http=requests, log=print) -> str:
    """Devolve ``"igual"`` ou ``"atualizado"``; levanta PackageError quando é para usar o Git."""
    body = {"uuid": uuid, "token": token}
    response = _post(http, base_url, "info", body, INFO_TIMEOUT)
    if response.status_code != 200:
        raise PackageError(f"info respondeu {response.status_code}")
    try:
        info = response.json()
        commit = str(info["commit"]).strip().lower()
        sha256 = str(info["sha256"]).strip().lower()
    except (ValueError, KeyError, TypeError) as exc:
        raise PackageError("resposta do info inválida") from exc

    marker = read_marker(runtime_dir)
    if marker and marker["commit"] == commit and (repo_dir / "app").is_dir():
        log(f"Código já está no commit publicado ({commit[:7]}).")
        return "igual"

    log(f"Baixando o pacote do Regente (commit {commit[:7]})...")
    response = _post(http, base_url, "download", body, DOWNLOAD_TIMEOUT)
    if response.status_code != 200:
        raise PackageError(f"download respondeu {response.status_code}")
    zf = check_zip(response.content, sha256)

    try:
        pack_marker = json.loads(zf.read(PACKAGE_MARKER))
    except ValueError as exc:
        raise PackageError("marcador do pacote inválido") from exc
    if str(pack_marker.get("commit", "")).lower() != commit:
        raise PackageError("o commit do pacote não é o informado")

    skipped = apply_package(repo_dir, zf)
    if skipped:
        log(f"AVISO: não troquei {', '.join(skipped)} (bloqueado por antivírus/EDR); não é usado pelo launcher Python.")
    try:
        write_marker(runtime_dir, commit, pack_marker.get("commits"))
    except OSError as exc:
        log(f"AVISO: não gravei o marcador do commit ({exc}); o pacote será baixado de novo no próximo ciclo.")
    log(f"Código atualizado pelo pacote. Versão {commit[:7]}")
    return "atualizado"


def main() -> int:
    from app.core.config_models import AuthData, RunnerData
    from app.core.constants import AUTH_FILE, RUNNER_FILE, RUNTIME_DIR
    from app.core.json_store import load_model

    repo_dir = Path(__file__).resolve().parents[2]
    try:
        auth = load_model(AUTH_FILE, AuthData)
        runner = load_model(RUNNER_FILE, RunnerData)
        if not auth or not runner:
            raise PackageError("worker ainda não configurado")
        result = update(repo_dir, RUNTIME_DIR, auth.base_url, runner.uuid, runner.runner_token)
    except PackageError as exc:
        print(f"[PACOTE] Não usei o pacote: {exc}. Usando o Git.", flush=True)
        return EXIT_USE_GIT
    except Exception as exc:  # noqa: BLE001 - nunca derruba o launcher
        print(f"[PACOTE] Erro inesperado ({type(exc).__name__}): {exc}. Usando o Git.", flush=True)
        return EXIT_USE_GIT
    return EXIT_UPDATED if result == "atualizado" else EXIT_OK


if __name__ == "__main__":
    sys.exit(main())
