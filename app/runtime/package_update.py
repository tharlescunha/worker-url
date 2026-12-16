"""Atualização do código do worker pelo pacote (.zip) entregue pelo Regente (dez/2026).

O launcher chama este módulo antes de abrir o worker (``python -m app.runtime.package_update``):
- pergunta ao Regente qual commit está publicado (``/worker/package/info``);
- se for o mesmo do marcador local, não baixa nada;
- se for outro, baixa o .zip, confere o sha256 e os nomes dos arquivos, grava só os arquivos que mudaram;
- grava o marcador ``runtime/package_commit.json`` (commit e número de commits, usados no painel).

Código de saída: 0 = código já estava em dia; 10 = código trocado agora; 2 = não deu (chave desligada, Regente fora do ar, hash errado...) e o launcher
usa o Git como sempre. Nunca deixa a pasta do worker pela metade: o que já foi gravado é desfeito se algo falhar.
A pasta ``.git`` nunca é tocada e só os arquivos diferentes são gravados.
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
import time
import zipfile
from dataclasses import dataclass, field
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
    files = data.get("files")
    return {"commit": commit, "commits": data.get("commits"), "files": files if isinstance(files, list) else None}


def write_marker(runtime_dir: Path, commit: str, commits, files: list[str] | None = None) -> None:
    runtime_dir.mkdir(parents=True, exist_ok=True)
    marker_file(runtime_dir).write_text(
        json.dumps({"commit": commit, "commits": commits, "files": files}), encoding="utf-8"
    )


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


# ---------------------------------------------------------------- troca por diferença
PAUSE_AFTER_FILES = 20  # acima disso (só na primeira vez) uma pausa curta entre arquivos, para não parecer rajada
PAUSE_SECONDS = 0.02


@dataclass
class ApplyResult:
    changed: int = 0
    same: int = 0
    removed: int = 0
    skipped: list[str] = field(default_factory=list)  # .bat/.cmd bloqueados na hora de trocar
    not_created: list[str] = field(default_factory=list)  # .bat/.cmd que não existiam e por isso não foram criados


def _optional(name: str) -> bool:
    """.bat/.cmd não são necessários no launcher Python e antivírus/EDR (Check Point) costumam bloqueá-los."""
    return name.lower().endswith((".bat", ".cmd"))


def _same_content(disk: bytes, new: bytes) -> bool:
    """Igual, ou igual a menos do fim de linha (checkout do Git no Windows usa CRLF; o pacote vem com LF)."""
    if disk == new:
        return True
    if b"\x00" in disk[:4096] or b"\x00" in new[:4096]:
        return False  # binário: só vale byte a byte
    return disk.replace(b"\r\n", b"\n") == new.replace(b"\r\n", b"\n")


def _write_replacing(dest: Path, data: bytes) -> None:
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_name(dest.name + ".novo-tmp")
    try:
        tmp.write_bytes(data)
        os.replace(tmp, dest)
    finally:
        try:
            tmp.unlink()
        except OSError:
            pass


def apply_package(repo_dir: Path, zf: zipfile.ZipFile, previous_files: list[str] | None = None, sleep=time.sleep) -> ApplyResult:
    """Grava só os arquivos do pacote que são diferentes dos do disco; se falhar, desfaz o que já gravou.

    - Arquivo igual (inclusive só no fim de linha) não é tocado.
    - Arquivo que estava na lista do pacote anterior (``previous_files``) e saiu do pacote é apagado. Sem a lista
      (primeira vez) nada é apagado.
    - A pasta .git e arquivos fora do pacote nunca são tocados.
    - .bat/.cmd só são atualizados se já existirem (nunca são criados); se não puderem ser trocados ficam como
      estavam (``skipped``). Qualquer outra falha desfaz tudo.
    """
    result = ApplyResult()
    wanted: set[str] = set()
    changes: list[tuple[str, bytes]] = []
    for info in zf.infolist():
        if info.filename.endswith("/"):
            continue
        wanted.add(info.filename)
        new = zf.read(info)
        dest = repo_dir / info.filename
        try:
            if dest.is_file() and _same_content(dest.read_bytes(), new):
                result.same += 1
                continue
        except OSError:
            pass  # não deu para ler: trata como diferente
        if _optional(info.filename) and not dest.exists():
            # Nunca cria .bat/.cmd: o launcher Python não os usa e o EDR apaga (e reage a) arquivos .bat recém-criados.
            result.not_created.append(info.filename)
            continue
        changes.append((info.filename, new))

    stale = [name for name in (previous_files or []) if name not in wanted and (repo_dir / name).is_file()]

    journal: list[tuple[Path, bytes | None]] = []  # (arquivo, conteúdo antigo ou None se era novo)
    try:
        for index, (name, new) in enumerate(changes):
            dest = repo_dir / name
            try:
                old = dest.read_bytes() if dest.is_file() else None
            except OSError:
                old = None
            try:
                _write_replacing(dest, new)
            except OSError:
                if not _optional(name):
                    raise
                result.skipped.append(name)
                continue
            journal.append((dest, old))
            result.changed += 1
            if len(changes) > PAUSE_AFTER_FILES and index < len(changes) - 1:
                sleep(PAUSE_SECONDS)
        for name in stale:
            dest = repo_dir / name
            try:
                old = dest.read_bytes()
                dest.unlink()
            except OSError:
                if not _optional(name):
                    result.skipped.append(name)  # sobra um arquivo velho; não é motivo para desfazer
                continue
            journal.append((dest, old))
            result.removed += 1
    except Exception as exc:  # noqa: BLE001 - qualquer falha desfaz o que já foi gravado
        for dest, old in reversed(journal):
            try:
                if old is None:
                    dest.unlink()
                else:
                    _write_replacing(dest, old)
            except OSError:
                pass
        raise PackageError(f"não foi possível trocar os arquivos ({exc}); a versão anterior foi mantida") from exc
    return result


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

    result = apply_package(repo_dir, zf, (marker or {}).get("files"))
    log(f"Arquivos: {result.changed} trocados, {result.same} iguais, {result.removed} removidos.")
    if result.not_created:
        log(f"{len(result.not_created)} arquivo(s) .bat/.cmd não criados (o launcher Python não os usa).")
    if result.skipped:
        log(f"AVISO: não troquei {', '.join(result.skipped)} (bloqueado por antivírus/EDR).")
    try:
        files = sorted(i.filename for i in zf.infolist() if not i.filename.endswith("/"))
        write_marker(runtime_dir, commit, pack_marker.get("commits"), files)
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
