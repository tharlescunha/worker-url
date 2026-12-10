from __future__ import annotations

import hashlib
import shutil
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

from app.core.config_models import BotRegistryItem
from app.core.constants import BOTS_DIR, VENVS_DIR
from app.core.exceptions import BotInstallError
from app.core.log_masking import mask_url_credentials
from app.core import osplatform
from app.core.paths import resolve_inside
from app.sync.git_auth import auth_args, stored_url, unsafe_url_reason
from app.sync.maestro_install import ensure_maestro_in_venv


ProgressCallback = Callable[[str], None]

DEFAULT_COMMAND_TIMEOUT_SECONDS = 300


@dataclass
class InstallResult:
    local_path: str
    venv_path: str
    installed_commit: str | None
    requirements_hash: str | None
    message: str


def install_or_update_bot(
    bot: BotRegistryItem,
    progress_callback: ProgressCallback | None = None,
) -> InstallResult:
    bot_label = _bot_label(bot)
    _notify(progress_callback, f"Preparando bot {bot_label}.")

    source_url = _resolve_source_url(bot)
    bot_dir, venv_dir = resolve_bot_install_paths(bot)

    _notify(
        progress_callback,
        f"Pastas do bot {bot_label}: repo={bot_dir} venv={venv_dir}",
    )

    _ensure_git_available()
    _notify(progress_callback, "Git encontrado no PATH.")

    _prepare_repository(
        bot_dir=bot_dir,
        source_url=source_url,
        progress_callback=progress_callback,
        bot_label=bot_label,
    )
    _checkout_expected_revision(
        bot=bot,
        bot_dir=bot_dir,
        progress_callback=progress_callback,
        bot_label=bot_label,
    )
    _sync_submodules(
        bot_dir,
        progress_callback=progress_callback,
        bot_label=bot_label,
        auth_url=source_url,
    )

    installed_commit = _get_current_commit(bot_dir)
    _notify(
        progress_callback,
        f"Commit atual do bot {bot_label}: {installed_commit or 'desconhecido'}",
    )

    venv_python = _ensure_venv(
        venv_dir,
        progress_callback=progress_callback,
        bot_label=bot_label,
    )
    requirements_hash = _install_requirements(
        bot=bot,
        bot_dir=bot_dir,
        venv_python=venv_python,
        progress_callback=progress_callback,
        bot_label=bot_label,
    )
    # Biblioteca do robô (maestro): cópia local, nunca falha a instalação do bot.
    ensure_maestro_in_venv(venv_dir, progress_callback=progress_callback, bot_label=bot_label)

    message = (
        f"Bot preparado com sucesso. "
        f"repo={bot_dir} venv={venv_dir} commit={installed_commit or 'desconhecido'}"
    )
    _notify(progress_callback, message)

    return InstallResult(
        local_path=str(bot_dir),
        venv_path=str(venv_dir),
        installed_commit=installed_commit,
        requirements_hash=requirements_hash,
        message=message,
    )


def resolve_bot_install_paths(bot: BotRegistryItem) -> tuple[Path, Path]:
    folder_name = _safe_folder_name(bot.name or f"bot_{bot.bot_id}")
    return BOTS_DIR / folder_name, VENVS_DIR / folder_name


def needs_install(bot: BotRegistryItem) -> bool:
    """
    Decide se o bot precisa ser (re)preparado.

    Bot com auto_update ligado NÃO valida versão/commit esperados: ele sempre
    acompanha a branch (git pull forçado antes de cada execução), então só
    importa se já existe instalação local íntegra.
    """
    if not bot.local_path or not bot.venv_path:
        return True

    expected_bot_dir, expected_venv_dir = resolve_bot_install_paths(bot)

    if Path(bot.local_path) != expected_bot_dir:
        return True

    if Path(bot.venv_path) != expected_venv_dir:
        return True

    if not expected_bot_dir.exists() or not _venv_python(expected_venv_dir).exists():
        return True

    if bot.last_install_status in ("error", "not_installed", "outdated"):
        return True

    if bot.auto_update:
        return False

    if bot.installed_version != bot.expected_version:
        return True

    if bot.expected_commit and bot.installed_commit != bot.expected_commit:
        return True

    return False


def install_retry_allowed(bot: BotRegistryItem, now) -> bool:
    """False enquanto o bot estiver no intervalo de espera após falha de instalação."""
    return not (bot.next_install_retry_at and now < bot.next_install_retry_at)


def register_install_failure(bot: BotRegistryItem, now) -> None:
    from datetime import timedelta

    bot.install_failures = (bot.install_failures or 0) + 1
    minutes = min(5 * (2 ** (bot.install_failures - 1)), 120)
    bot.next_install_retry_at = now + timedelta(minutes=minutes)


def register_install_success(bot: BotRegistryItem) -> None:
    bot.install_failures = 0
    bot.next_install_retry_at = None


def _notify(progress_callback: ProgressCallback | None, message: str) -> None:
    if progress_callback:
        progress_callback(message)


def _bot_label(bot: BotRegistryItem) -> str:
    name = (bot.name or "").strip()
    if name:
        return f"{name} ({bot.bot_id})"
    return f"bot_{bot.bot_id}"


def _safe_folder_name(value: str) -> str:
    invalid_chars = '<>:"/\\|?*'
    cleaned = "".join(
        "_" if char in invalid_chars or ord(char) < 32 else char
        for char in value.strip()
    )
    cleaned = " ".join(cleaned.split()).strip(" .")

    if not cleaned:
        cleaned = "bot"

    reserved_names = {
        "CON",
        "PRN",
        "AUX",
        "NUL",
        "COM1",
        "COM2",
        "COM3",
        "COM4",
        "COM5",
        "COM6",
        "COM7",
        "COM8",
        "COM9",
        "LPT1",
        "LPT2",
        "LPT3",
        "LPT4",
        "LPT5",
        "LPT6",
        "LPT7",
        "LPT8",
        "LPT9",
    }
    if cleaned.upper() in reserved_names:
        cleaned = f"{cleaned}_bot"

    return cleaned[:120].strip(" .") or "bot"


def _resolve_source_url(bot: BotRegistryItem) -> str:
    source_type = (bot.source_type or "").strip().lower()

    if source_type in ("git", "") and bot.repository_url:
        return bot.repository_url

    if bot.repository_url:
        return bot.repository_url

    raise BotInstallError(
        f"Bot {bot.bot_id} sem repository_url para instalação via Git."
    )


def _ensure_git_available() -> None:
    if shutil.which("git") is None:
        raise BotInstallError("Git não encontrado no PATH da máquina.")


def _prepare_repository(
    bot_dir: Path,
    source_url: str,
    progress_callback: ProgressCallback | None = None,
    bot_label: str = "bot",
) -> None:
    reason = unsafe_url_reason(source_url)
    if reason:
        raise BotInstallError(f"Endereco do repositorio recusado para o bot {bot_label}: {reason}.")

    if not bot_dir.exists():
        bot_dir.parent.mkdir(parents=True, exist_ok=True)
        _notify(progress_callback, f"Clonando repositorio do bot {bot_label}.")
        _run_command(
            ["git", "clone", "--recursive", "--", stored_url(source_url), str(bot_dir)],
            cwd=None,
            error_prefix=f"Falha ao clonar repositório {source_url}",
            auth_url=source_url,
        )
        return

    if not (bot_dir / ".git").exists():
        raise BotInstallError(
            f"A pasta do bot existe mas não é um repositório Git válido: {bot_dir}"
        )

    _notify(progress_callback, f"Atualizando remote origin do bot {bot_label}.")
    _run_command(
        ["git", "remote", "set-url", "origin", "--", stored_url(source_url)],
        cwd=bot_dir,
        error_prefix="Falha ao atualizar remote origin",
    )

    _notify(progress_callback, f"Buscando atualizacoes do bot {bot_label}.")
    _run_command(
        ["git", "fetch", "--all", "--tags", "--prune"],
        cwd=bot_dir,
        error_prefix="Falha ao fazer git fetch",
        auth_url=source_url,
    )


def _checkout_expected_revision(
    bot: BotRegistryItem,
    bot_dir: Path,
    progress_callback: ProgressCallback | None = None,
    bot_label: str = "bot",
) -> None:
    # auto_update acompanha a branch; ignora o commit/versão esperados.
    expected_commit = "" if bot.auto_update else (bot.expected_commit or "").strip()
    branch = (bot.branch or "").strip()

    if expected_commit:
        _notify(
            progress_callback,
            f"Fazendo checkout do commit esperado do bot {bot_label}.",
        )
        _run_command(
            ["git", "checkout", "--force", expected_commit],
            cwd=bot_dir,
            error_prefix=f"Falha ao fazer checkout do commit {expected_commit}",
        )
        _force_clean_worktree(
            bot_dir,
            target_ref=expected_commit,
            progress_callback=progress_callback,
            bot_label=bot_label,
        )
        return

    if branch:
        _notify(progress_callback, f"Fazendo checkout da branch {branch} do bot {bot_label}.")
        _run_command(
            ["git", "fetch", "origin", branch],
            cwd=bot_dir,
            error_prefix=f"Falha ao buscar branch {branch}",
            auth_url=bot.repository_url,
        )

        _notify(progress_callback, f"Buscando branch {branch} do bot {bot_label}.")
        _run_command(
            ["git", "checkout", "-B", branch, f"origin/{branch}"],
            cwd=bot_dir,
            error_prefix=f"Falha ao recriar branch local {branch}",
        )

        _notify(progress_callback, f"Alinhando branch {branch} do bot {bot_label}.")
        _run_command(
            ["git", "reset", "--hard", f"origin/{branch}"],
            cwd=bot_dir,
            error_prefix=f"Falha ao resetar branch {branch}",
        )

        _notify(progress_callback, f"Limpando arquivos locais do bot {bot_label}.")
        _run_command(
            ["git", "clean", "-fd"],
            cwd=bot_dir,
            error_prefix=f"Falha ao limpar arquivos locais da branch {branch}",
        )
        return

    default_branch = _resolve_remote_default_branch(bot_dir, auth_url=bot.repository_url)
    _notify(progress_callback, f"Forcando branch padrao {default_branch} do bot {bot_label}.")
    _run_command(
        ["git", "checkout", "-B", default_branch, f"origin/{default_branch}"],
        cwd=bot_dir,
        error_prefix=f"Falha ao recriar branch local {default_branch}",
    )
    _run_command(
        ["git", "reset", "--hard", f"origin/{default_branch}"],
        cwd=bot_dir,
        error_prefix=f"Falha ao resetar branch {default_branch}",
    )
    _run_command(
        ["git", "clean", "-fd"],
        cwd=bot_dir,
        error_prefix=f"Falha ao limpar arquivos locais da branch {default_branch}",
    )
    return


def _force_clean_worktree(
    bot_dir: Path,
    target_ref: str,
    progress_callback: ProgressCallback | None = None,
    bot_label: str = "bot",
) -> None:
    _notify(progress_callback, f"Resetando bot {bot_label} para {target_ref}.")
    _run_command(
        ["git", "reset", "--hard", target_ref],
        cwd=bot_dir,
        error_prefix=f"Falha ao resetar repositorio para {target_ref}",
    )

    _notify(progress_callback, f"Removendo alteracoes e arquivos locais do bot {bot_label}.")
    _run_command(
        ["git", "clean", "-fd"],
        cwd=bot_dir,
        error_prefix="Falha ao limpar arquivos locais do repositorio",
    )


def _resolve_remote_default_branch(bot_dir: Path, auth_url: str | None = None) -> str:
    try:
        result = _run_command(
            ["git", "symbolic-ref", "--short", "refs/remotes/origin/HEAD"],
            cwd=bot_dir,
            error_prefix="Falha ao identificar branch padrao remota",
        )
    except BotInstallError:
        _run_command(
            ["git", "remote", "set-head", "origin", "--auto"],
            cwd=bot_dir,
            error_prefix="Falha ao atualizar referencia origin/HEAD",
            auth_url=auth_url,
        )
        result = _run_command(
            ["git", "symbolic-ref", "--short", "refs/remotes/origin/HEAD"],
            cwd=bot_dir,
            error_prefix="Falha ao identificar branch padrao remota",
        )
    ref = (result.stdout or "").strip()
    if ref.startswith("origin/"):
        ref = ref.split("/", 1)[1]

    if not ref:
        raise BotInstallError("Branch padrao remota nao identificada para o bot.")

    return ref


def _sync_submodules(
    bot_dir: Path,
    progress_callback: ProgressCallback | None = None,
    bot_label: str = "bot",
    auth_url: str | None = None,
) -> None:
    gitmodules = bot_dir / ".gitmodules"
    if not gitmodules.exists():
        return

    _notify(progress_callback, f"Sincronizando submodules do bot {bot_label}.")
    _run_command(
        ["git", "submodule", "sync", "--recursive"],
        cwd=bot_dir,
        error_prefix="Falha ao sincronizar submodules",
    )

    _run_command(
        ["git", "submodule", "update", "--init", "--recursive", "--force"],
        cwd=bot_dir,
        error_prefix="Falha ao atualizar submodules",
        auth_url=auth_url,
    )


def git_pull_for_auto_update(
    bot_dir: Path,
    branch: str | None = None,
    progress_callback: ProgressCallback | None = None,
    source_url: str | None = None,
) -> str | None:
    """Faz fetch + reset para o HEAD remoto e retorna o novo commit hash."""
    if not bot_dir.exists() or not (bot_dir / ".git").exists():
        return None

    _ensure_git_available()

    _run_command(
        ["git", "fetch", "--all", "--tags", "--prune"],
        cwd=bot_dir,
        error_prefix="auto_update: falha ao buscar atualizacoes",
        auth_url=source_url,
    )

    target_branch = branch or _resolve_remote_default_branch(bot_dir, auth_url=source_url)

    _run_command(
        ["git", "checkout", "-B", target_branch, f"origin/{target_branch}"],
        cwd=bot_dir,
        error_prefix=f"auto_update: falha ao fazer checkout da branch {target_branch}",
    )
    _run_command(
        ["git", "reset", "--hard", f"origin/{target_branch}"],
        cwd=bot_dir,
        error_prefix=f"auto_update: falha ao resetar para origin/{target_branch}",
    )

    _notify(progress_callback, f"auto_update: branch {target_branch} atualizada.")
    return _get_current_commit(bot_dir)


def _get_current_commit(bot_dir: Path) -> str | None:
    result = _run_command(
        ["git", "rev-parse", "HEAD"],
        cwd=bot_dir,
        error_prefix="Falha ao obter commit atual",
    )
    commit = (result.stdout or "").strip()
    return commit or None


def _ensure_venv(
    venv_dir: Path,
    progress_callback: ProgressCallback | None = None,
    bot_label: str = "bot",
) -> Path:
    venv_python = _venv_python(venv_dir)

    created = False

    if not venv_python.exists():
        venv_dir.parent.mkdir(parents=True, exist_ok=True)
        _notify(progress_callback, f"Criando venv do bot {bot_label}.")
        _run_command(
            [sys.executable, "-m", "venv", str(venv_dir)],
            cwd=None,
            error_prefix=f"Falha ao criar venv do bot em {venv_dir}",
        )
        created = True

    if not venv_python.exists():
        raise BotInstallError(f"Venv criada, mas python não encontrado em {venv_python}")

    if created:
        # Só atualiza o pip na criação da venv; nas demais vezes evita rede à toa.
        _notify(progress_callback, f"Atualizando pip da venv do bot {bot_label}.")
        try:
            _run_command(
                [str(venv_python), "-m", "pip", "install", "--upgrade", "pip"],
                cwd=None,
                error_prefix="Falha ao atualizar pip da venv",
            )
        except BotInstallError as exc:
            _notify(progress_callback, f"Aviso: {exc}")

    return venv_python


def _install_requirements(
    bot: BotRegistryItem,
    bot_dir: Path,
    venv_python: Path,
    progress_callback: ProgressCallback | None = None,
    bot_label: str = "bot",
) -> str | None:
    requirements_name = (bot.requirements_file or "requirements.txt").strip()
    try:
        requirements_path = resolve_inside(bot_dir, requirements_name, "Requirements do bot")
    except ValueError as exc:
        raise BotInstallError(f"Bot {bot.bot_id}: {exc}") from exc

    if not requirements_path.exists():
        _notify(
            progress_callback,
            f"Requirements nao encontrado para o bot {bot_label}: {requirements_name}",
        )
        return None

    _notify(progress_callback, f"Instalando requirements do bot {bot_label}.")
    _run_command(
        [str(venv_python), "-m", "pip", "install", "-r", str(requirements_path)],
        cwd=bot_dir,
        error_prefix=f"Falha ao instalar requirements do bot {bot.bot_id}",
    )

    return _sha256_file(requirements_path)


def _sha256_file(file_path: Path) -> str:
    sha = hashlib.sha256()
    with file_path.open("rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            sha.update(chunk)
    return sha.hexdigest()


def _venv_python(venv_dir: Path) -> Path:
    return osplatform.venv_python(venv_dir)


def _run_command(
    command: list[str],
    cwd: Path | None,
    error_prefix: str,
    timeout_seconds: int = DEFAULT_COMMAND_TIMEOUT_SECONDS,
    auth_url: str | None = None,
) -> subprocess.CompletedProcess:
    # A mensagem de erro vai para log, task e painel: nunca com o token da URL de clone.
    error_prefix = mask_url_credentials(error_prefix)
    # S9: com a chave git_auth ligada, o token entra por cabeçalho só neste comando (sem chave: nada muda).
    if auth_url and command and command[0] == "git":
        command = ["git", *auth_args(auth_url), *command[1:]]
    try:
        result = subprocess.run(
            command,
            cwd=str(cwd) if cwd else None,
            capture_output=True,
            text=True,
            shell=False,
            check=False,
            timeout=timeout_seconds,
        )
    except subprocess.TimeoutExpired as exc:
        # Sem encadear a causa: a linha de comando (com o cabecalho de autenticacao) nao deve ir parar no traceback.
        raise BotInstallError(
            f"{error_prefix}: comando excedeu {timeout_seconds}s e foi encerrado."
        ) from None
    except Exception as exc:
        raise BotInstallError(f"{error_prefix}: {mask_url_credentials(str(exc))}") from exc

    if result.returncode != 0:
        stdout = (result.stdout or "").strip()
        stderr = (result.stderr or "").strip()
        detail = stderr or stdout or "sem detalhes"
        raise BotInstallError(f"{error_prefix}: {mask_url_credentials(detail)}")

    return result
