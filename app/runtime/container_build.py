"""
Build da imagem do robô por versão (fatia 3f do plano de containers). Só Linux, só com o modo container ligado.

- O código vem de um clone de trabalho em ``BASE/builds/<bot>/src`` (mesma autenticação do instalador do worker) e o
  contexto do build sai de ``git archive`` do commit pedido: sem ``.git`` e sem token dentro da imagem.
- Tag = commit + hash do requirements + versão do Maestro + id da imagem base. Mudou qualquer um, é outra imagem;
  imagem já existente nunca é refeita.
- O modo container recusa ``auto_update``: a versão fixa (commit) é a imagem.
- Um build por vez no processo. Imagens antigas do mesmo bot são limpas sem tocar nas que algum container usa.

Nada disso é chamado no Windows nem com o modo desligado.
"""

from __future__ import annotations

import hashlib
import os
import shutil
import subprocess
import tarfile
import threading
from io import BytesIO
from pathlib import Path

from app.core.constants import BASE_DIR
from app.core.exceptions import BotInstallError
from app.core.log_masking import mask_url_credentials
from app.core.paths import resolve_inside
from app.runtime import container_runtime
from app.sync import bot_installer
from app.sync.maestro_install import MAESTRO_SOURCE_DIR, maestro_version

BUILD_ENV = "ORKAFLOW_CONTAINER_BUILD"  # "1" liga o build por versão (além do ORKAFLOW_EXECUTOR=container)
BASE_IMAGE_ENV = "ORKAFLOW_CONTAINER_BASE_IMAGE"
DEFAULT_BASE_IMAGE = "docker.io/library/python:3.12-slim"
BUILDS_DIR = BASE_DIR / "builds"
BUILD_TIMEOUT_SECONDS = 1800
KEEP_IMAGES_PER_BOT = 3
IMAGE_REPO = "localhost/orka-bot"

_build_lock = threading.Lock()


def build_enabled() -> bool:
    return container_runtime.container_mode_enabled() and os.environ.get(BUILD_ENV, "").strip() == "1"


def base_image() -> str:
    return os.environ.get(BASE_IMAGE_ENV, "").strip() or DEFAULT_BASE_IMAGE


def _engine_run(args: list[str], timeout: int = 120, check: bool = False) -> subprocess.CompletedProcess:
    return subprocess.run(
        [container_runtime.engine(), *args],
        capture_output=True, text=True, shell=False, check=check, timeout=timeout,
    )


def base_image_id(image: str) -> str:
    """Id da imagem base; baixa se ainda não existe localmente."""
    result = _engine_run(["image", "inspect", "--format", "{{.Id}}", image])
    if result.returncode != 0:
        pulled = _engine_run(["pull", "-q", image], timeout=BUILD_TIMEOUT_SECONDS)
        if pulled.returncode != 0:
            raise BotInstallError(f"Não foi possível obter a imagem base {image}: {(pulled.stderr or '').strip()[:300]}")
        result = _engine_run(["image", "inspect", "--format", "{{.Id}}", image])
    if result.returncode != 0:
        raise BotInstallError(f"Imagem base {image} indisponível.")
    return result.stdout.strip()


def file_hash(path: Path | None) -> str:
    if path is None or not path.is_file():
        return "none"
    return hashlib.sha256(path.read_bytes()).hexdigest()[:8]


def image_tag(bot_id: str, commit: str, requirements_hash: str, maestro_ver: str | None, base_id: str) -> str:
    base_short = base_id.replace("sha256:", "")[:8]
    maestro = (maestro_ver or "x").replace("+", "_")
    return f"{IMAGE_REPO}-{bot_id}:{commit[:12]}-{requirements_hash}-m{maestro}-{base_short}"


def image_exists(tag: str) -> bool:
    return _engine_run(["image", "exists", tag]).returncode == 0


def make_context(src_repo: Path, commit: str, dest: Path, base: str, requirements: str | None) -> Path:
    """Monta o contexto: bot/ (git archive do commit), maestro/ e a Containerfile."""
    if dest.exists():
        shutil.rmtree(dest, ignore_errors=True)
    bot_dir = dest / "bot"
    bot_dir.mkdir(parents=True)
    archive = subprocess.run(
        ["git", "archive", "--format=tar", commit],
        cwd=str(src_repo), capture_output=True, shell=False, check=False, timeout=300,
    )
    if archive.returncode != 0:
        raise BotInstallError(f"git archive falhou para {commit[:12]}: {mask_url_credentials(archive.stderr.decode('utf-8', 'replace'))[:300]}")
    with tarfile.open(fileobj=BytesIO(archive.stdout)) as tar:
        tar.extractall(bot_dir, filter="data")  # recusa caminhos absolutos, .. e links para fora

    maestro_src = MAESTRO_SOURCE_DIR / "maestro"
    if (maestro_src / "__init__.py").exists():
        shutil.copytree(maestro_src, dest / "maestro", ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
    else:
        (dest / "maestro").mkdir()

    lines = [
        f"FROM {base}",
        "ENV PYTHONUNBUFFERED=1 PYTHONPATH=/opt/orka-lib",
        "COPY maestro /opt/orka-lib/maestro",
        "WORKDIR /app",
        "COPY bot /app",
    ]
    if requirements:
        lines.append(f'RUN pip install --no-cache-dir -r "{requirements}"')
    (dest / "Containerfile").write_text("\n".join(lines) + "\n", encoding="utf-8")
    return dest


def _bot_src_dir(bot_id: str) -> Path:
    return BUILDS_DIR / str(bot_id) / "src"


def ensure_image(bot, progress=None) -> str:
    """Garante a imagem da versão (commit) do bot e devolve a tag. Levanta BotInstallError em qualquer problema."""
    note = progress or (lambda _m: None)
    if getattr(bot, "auto_update", False):
        raise BotInstallError("O modo container não aceita auto_update: fixe a versão (commit) do bot.")
    commit = (getattr(bot, "expected_commit", None) or "").strip()
    if not commit:
        raise BotInstallError("O modo container precisa de uma versão com commit definido para construir a imagem.")
    requirements = (getattr(bot, "requirements_file", None) or "").strip() or None
    if requirements:
        resolve_inside(Path("/ctx"), requirements, "Requirements do bot")

    base = base_image()
    base_id = base_image_id(base)

    with _build_lock:
        src = _bot_src_dir(bot.bot_id)
        source_url = bot_installer._resolve_source_url(bot)  # noqa: SLF001 (mesma regra e mesma autenticação do instalador)
        bot_installer._ensure_git_available()  # noqa: SLF001
        bot_installer._prepare_repository(bot_dir=src, source_url=source_url, bot_label=str(bot.name))  # noqa: SLF001

        req_hash = "none"
        if requirements:
            show = subprocess.run(
                ["git", "show", f"{commit}:{requirements}"], cwd=str(src), capture_output=True, shell=False, check=False, timeout=60
            )
            req_hash = hashlib.sha256(show.stdout).hexdigest()[:8] if show.returncode == 0 else "missing"

        tag = image_tag(str(bot.bot_id), commit, req_hash, maestro_version(), base_id)
        if image_exists(tag):
            note(f"Imagem {tag} já existe.")
            return tag

        note(f"Construindo a imagem {tag}...")
        ctx = make_context(src, commit, BUILDS_DIR / str(bot.bot_id) / "ctx", base, requirements)
        result = subprocess.run(
            [container_runtime.engine(), "build", "-q", "-t", tag,
             "--label", f"orkaflow.bot={bot.bot_id}", "--label", f"orkaflow.commit={commit}",
             "--memory", "2g", str(ctx)],
            capture_output=True, text=True, shell=False, check=False, timeout=BUILD_TIMEOUT_SECONDS,
        )
        shutil.rmtree(ctx, ignore_errors=True)
        if result.returncode != 0:
            detail = mask_url_credentials((result.stderr or result.stdout or "sem detalhes").strip())
            raise BotInstallError(f"Falha ao construir a imagem do bot: {detail[-600:]}")
        note(f"Imagem {tag} pronta.")
        prune_old_images(str(bot.bot_id), keep_tag=tag)
        return tag


def prune_old_images(bot_id: str, keep_tag: str, keep: int = KEEP_IMAGES_PER_BOT) -> list[str]:
    """Mantém as ``keep`` imagens mais recentes do bot (para voltar de versão) e nunca apaga a que algum container usa."""
    listing = _engine_run(
        ["images", "--filter", f"label=orkaflow.bot={bot_id}", "--format", "{{.CreatedAt}}|{{.Repository}}:{{.Tag}}"]
    )
    if listing.returncode != 0:
        return []
    entries = sorted((line.split("|", 1) for line in listing.stdout.splitlines() if "|" in line), reverse=True)
    used = _engine_run(["ps", "-a", "--format", "{{.Image}}"]).stdout.split()
    removed: list[str] = []
    for position, (_created, tag) in enumerate(entries):
        if position < keep or tag == keep_tag or any(tag in u or u in tag for u in used):
            continue
        if _engine_run(["rmi", tag]).returncode == 0:
            removed.append(tag)
    return removed
