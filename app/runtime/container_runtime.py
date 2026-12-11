"""
Execução de robôs em container (Podman/Docker), só no Linux e só quando ligada.

Fatias 3a/3b do plano (docs/PLANO_CONTAINERS_DE_EXECUCAO.md no backend): o container roda uma imagem pronta
(cadastrada à mão em CONFIG_DIR/container_images.json), com uma pasta por execução montada no MESMO caminho
absoluto dentro e fora (``in/`` somente leitura, ``out/`` com escrita). Assim as variáveis ORKAFLOW_* e os caminhos
do Maestro valem sem tradução.

Nada aqui roda no Windows: ``spec_for_bot`` devolve None e o executor segue o caminho de sempre.

Formato de container_images.json::

    {"<bot_id>": {"image": "localhost/meu-bot:abc123", "workdir": "/app", "python": "python",
                  "memory": "2g", "cpus": "1", "pids": 512}}
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import threading
from dataclasses import dataclass
from pathlib import Path

from app.core.constants import CONFIG_DIR, TMP_DIR
from app.core.osplatform import IS_WINDOWS

EXECUTOR_ENV = "ORKAFLOW_EXECUTOR"  # "container" liga o modo (definido na unit do serviço)
ENGINE_ENV = "ORKAFLOW_CONTAINER_ENGINE"  # padrão: podman
IMAGES_FILE = CONFIG_DIR / "container_images.json"

DEFAULT_MEMORY = "2g"
DEFAULT_CPUS = "1"
DEFAULT_PIDS = 512  # conta threads; o Chromium usa centenas
LABEL_PREFIX = "orkaflow"

# Variáveis do worker que o cliente do engine precisa (Podman rootless usa XDG_RUNTIME_DIR). Nada além disso herda.
_CLIENT_ENV_NAMES = ("PATH", "HOME", "XDG_RUNTIME_DIR", "DBUS_SESSION_BUS_ADDRESS", "LANG", "LC_ALL", "TMPDIR")


_registry_lock = threading.Lock()
_by_pid: dict[int, str] = {}  # pid do cliente do engine -> nome do container


@dataclass(frozen=True)
class ContainerSpec:
    image: str
    workdir: str = "/app"
    python: str = "python"
    memory: str = DEFAULT_MEMORY
    cpus: str = DEFAULT_CPUS
    pids: int = DEFAULT_PIDS


SECRET_DIR_ENV = "ORKAFLOW_SECRET_DIR"
DEFAULT_SECRET_DIR = "/dev/shm/orkaflow-run"
_TMPFS_TYPES = ("tmpfs", "ramfs")


def _filesystem_type(path: Path, mounts_text: str) -> str | None:
    """Tipo do sistema de arquivos onde `path` mora, pelo ponto de montagem mais específico de /proc/mounts."""
    best_len, best_type = -1, None
    target = Path(path).as_posix()
    for line in mounts_text.splitlines():
        parts = line.split()
        if len(parts) < 3:
            continue
        mount_point = parts[1].replace("\\040", " ")
        if target == mount_point or target.startswith(mount_point.rstrip("/") + "/") or mount_point == "/":
            if len(mount_point) > best_len:
                best_len, best_type = len(mount_point), parts[2]
    return best_type


def secret_base(mounts_text: str | None = None) -> Path | None:
    """Pasta em RAM (tmpfs) para o que tem segredo (task.json com a senha, fila). None = não há como garantir RAM:
    quem chama cai no disco, como era antes, e avisa. Só Linux."""
    if IS_WINDOWS:
        return None
    candidate = Path(os.environ.get(SECRET_DIR_ENV, "").strip() or DEFAULT_SECRET_DIR)
    try:
        candidate.mkdir(parents=True, exist_ok=True)
        os.chmod(candidate, 0o700)
        if mounts_text is None:
            mounts_text = Path("/proc/mounts").read_text(encoding="utf-8", errors="replace")
        if _filesystem_type(candidate.resolve(), mounts_text) not in _TMPFS_TYPES:
            return None
        probe = candidate / ".probe"
        probe.write_text("ok", encoding="utf-8")
        probe.unlink()
        return candidate
    except OSError:
        return None


@dataclass(frozen=True)
class RunDir:
    """Pasta da execução: ``in/`` (task, fila, sinal de parada; o robô só lê) e ``out/`` (resultado, anexos).

    Com ``secret_root`` (tmpfs), ``in/`` mora na RAM: a senha da task nunca encosta no disco do servidor."""

    root: Path
    secret_root: Path | None = None

    @property
    def in_dir(self) -> Path:
        return (self.secret_root or self.root) / "in"

    @property
    def out_dir(self) -> Path:
        return self.root / "out"

    @property
    def cidfile(self) -> Path:
        """Arquivo onde o engine grava o id do container (fora de in/ e out/: o robô não o vê)."""
        return self.root / "cid"

    @classmethod
    def create(cls, task_id: int, base: Path | None = None, secret_base_dir: Path | None = None) -> "RunDir":
        root = (base or TMP_DIR) / "run" / f"task_{task_id}"
        if root.exists():
            shutil.rmtree(root, ignore_errors=True)
        secret_root = None
        if secret_base_dir is not None:
            secret_root = Path(secret_base_dir) / f"task_{task_id}"
            if secret_root.exists():
                shutil.rmtree(secret_root, ignore_errors=True)
        run = cls(root, secret_root)
        run.in_dir.mkdir(parents=True, exist_ok=True)
        if secret_root is not None:
            os.chmod(run.in_dir, 0o700)
        run.out_dir.mkdir(parents=True, exist_ok=True)
        return run

    def adopt(self, source: Path, name: str) -> Path:
        """Move um arquivo já escrito pelo worker para ``in/`` e devolve o novo caminho."""
        target = self.in_dir / name
        try:
            os.replace(source, target)
        except OSError:  # outro sistema de arquivos (ex.: disco -> tmpfs): copia e apaga
            shutil.move(str(source), str(target))
        return target

    def remove(self) -> None:
        shutil.rmtree(self.root, ignore_errors=True)
        if self.secret_root is not None:
            shutil.rmtree(self.secret_root, ignore_errors=True)


def container_mode_enabled() -> bool:
    return (not IS_WINDOWS) and os.environ.get(EXECUTOR_ENV, "").strip().lower() == "container"


def engine() -> str:
    return os.environ.get(ENGINE_ENV, "").strip() or "podman"


def _load_images(path: Path | None = None) -> dict:
    try:
        data = json.loads((path or IMAGES_FILE).read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def spec_for_bot(bot, images_file: Path | None = None) -> ContainerSpec | None:
    """Spec do container do bot, ou None (Windows, modo desligado ou bot sem imagem cadastrada)."""
    if not container_mode_enabled():
        return None
    entry = _load_images(images_file).get(str(getattr(bot, "bot_id", "")))
    if not isinstance(entry, dict) or not str(entry.get("image") or "").strip():
        return None
    return ContainerSpec(
        image=str(entry["image"]).strip(),
        workdir=str(entry.get("workdir") or "/app"),
        python=str(entry.get("python") or "python"),
        memory=str(entry.get("memory") or DEFAULT_MEMORY),
        cpus=str(entry.get("cpus") or DEFAULT_CPUS),
        pids=int(entry.get("pids") or DEFAULT_PIDS),
    )


def container_name(runner_uuid: str, task_id: int) -> str:
    return f"orka-{str(runner_uuid)[:8]}-{int(task_id)}"


def build_run_command(
    *,
    spec: ContainerSpec,
    name: str,
    run: RunDir,
    runner_uuid: str,
    task_id: int,
    env_names: list[str],
    command: list[str],
    engine_name: str | None = None,
) -> list[str]:
    """Linha de comando do ``podman run``. Valores de variáveis NUNCA entram aqui: ``-e NOME`` herda do cliente."""
    cmd = [
        engine_name or engine(),
        "run",
        "--rm",
        "--name", name,
        "--cidfile", str(run.cidfile),
        "--label", f"{LABEL_PREFIX}.runner={runner_uuid}",
        "--label", f"{LABEL_PREFIX}.task={int(task_id)}",
        "--init",
        "--userns=keep-id",
        "--cap-drop=ALL",
        "--security-opt=no-new-privileges",
        "--read-only",
        "--tmpfs", "/tmp:rw,mode=1777",
        "--shm-size=1g",
        "--log-driver=none",
        f"--memory={spec.memory}",
        f"--cpus={spec.cpus}",
        f"--pids-limit={spec.pids}",
        "-v", f"{run.in_dir}:{run.in_dir}:ro",
        "-v", f"{run.out_dir}:{run.out_dir}:rw",
        "-w", spec.workdir,
        "-e", "HOME=/tmp",
        "-e", "PYTHONUNBUFFERED=1",
    ]
    for env_name in sorted(set(env_names)):
        cmd += ["-e", env_name]  # sem "=valor": o engine lê do ambiente do cliente
    cmd.append(spec.image)
    cmd += command
    return cmd


def client_env(container_env: dict[str, str]) -> dict[str, str]:
    """Ambiente do processo cliente: só o que o engine precisa + o que será repassado ao container."""
    env = {name: os.environ[name] for name in _CLIENT_ENV_NAMES if name in os.environ}
    env.update(container_env)
    return env


def kill_container(name: str, engine_name: str | None = None) -> None:
    """SIGKILL imediato, sem carência: para quando cada segundo custa (disco enchendo). Nunca levanta."""
    try:
        subprocess.run(
            [engine_name or engine(), "kill", "-s", "KILL", name],
            capture_output=True, text=True, shell=False, check=False, timeout=30,
        )
    except Exception:  # noqa: BLE001
        pass


def remove_container(name: str, engine_name: str | None = None) -> None:
    """Destrói o container (qualquer estado). Nunca levanta."""
    try:
        subprocess.run(
            [engine_name or engine(), "rm", "-f", "-t", "5", name],
            capture_output=True,
            text=True,
            shell=False,
            check=False,
            timeout=30,
        )
    except Exception:  # noqa: BLE001
        pass


def container_gone(name: str, engine_name: str | None = None) -> bool:
    """True só com certeza de que o container não existe mais (`container exists` sai com 1). Erro ou dúvida = False:
    quem pergunta não deve liberar um usuário de serviço com o container possivelmente vivo."""
    try:
        result = subprocess.run(
            [engine_name or engine(), "container", "exists", name],
            capture_output=True,
            text=True,
            shell=False,
            check=False,
            timeout=60,
        )
    except Exception:  # noqa: BLE001
        return False
    return result.returncode == 1


def register(pid: int, name: str) -> None:
    with _registry_lock:
        _by_pid[int(pid)] = name


def unregister(pid: int) -> None:
    with _registry_lock:
        _by_pid.pop(int(pid), None)


def is_container(pid: int) -> bool:
    with _registry_lock:
        return int(pid) in _by_pid


def stop_for_pid(pid: int, grace_seconds: int = 10) -> bool:
    """Segundo tempo da parada: SIGTERM ao container (o --init repassa ao robô) e, passada a carência, SIGKILL.

    Devolve True se o pid era de um container. Nunca levanta.
    """
    with _registry_lock:
        name = _by_pid.get(int(pid))
    if not name:
        return False
    try:
        subprocess.run(
            [engine(), "stop", "-t", str(int(grace_seconds)), name],
            capture_output=True, text=True, shell=False, check=False, timeout=grace_seconds + 30,
        )
    except Exception:  # noqa: BLE001
        pass
    remove_container(name)
    return True


def list_orphans(runner_uuid: str, engine_name: str | None = None) -> list[str]:
    """Containers deste runner que sobraram (worker reiniciado no meio de uma task)."""
    try:
        result = subprocess.run(
            [engine_name or engine(), "ps", "-a", "--filter", f"label={LABEL_PREFIX}.runner={runner_uuid}",
             "--format", "{{.Names}}"],
            capture_output=True, text=True, shell=False, check=False, timeout=60,
        )
    except Exception:  # noqa: BLE001
        return []
    if result.returncode != 0:
        return []
    return [line.strip() for line in result.stdout.splitlines() if line.strip()]


def reconcile_on_startup(runner_uuid: str, logger, base: Path | None = None) -> list[str]:
    """Antes do primeiro ``next``: para (com carência) e destrói os containers órfãos deste runner e apaga as pastas
    de execução. Só mexe no que tem o label do runner. O backend já recoloca na fila a task dos órfãos."""
    removed: list[str] = []
    for name in list_orphans(runner_uuid):
        try:
            subprocess.run([engine(), "stop", "-t", "10", name], capture_output=True, text=True, shell=False,
                           check=False, timeout=60)
        except Exception:  # noqa: BLE001
            pass
        remove_container(name)
        removed.append(name)
        logger.warning("Container órfão destruído na partida | nome=%s", name)
    run_root = (base or TMP_DIR) / "run"
    if run_root.exists():
        for child in run_root.iterdir():
            shutil.rmtree(child, ignore_errors=True)
    return removed


# --- Telemetria por container (cgroup v2 do próprio container) -----------------------------------------------

CGROUP_ROOT = Path("/sys/fs/cgroup")


def cgroup_dir_from_cid(cidfile: Path, root: Path | None = None) -> Path | None:
    """Acha o cgroup pelo id do container (sem chamar o engine, que no início do container pode levar dezenas de
    segundos). Rootless: .../libpod-<id>.scope; rootful: .../libpod-<id>.scope em system.slice."""
    try:
        cid = cidfile.read_text(encoding="utf-8").strip()
    except OSError:
        return None
    if not cid or not all(c in "0123456789abcdef" for c in cid.lower()):
        return None
    base = root or CGROUP_ROOT
    for pattern in (f"user.slice/user-*.slice/user@*.service/user.slice/libpod-{cid}.scope",
                    f"machine.slice/libpod-{cid}.scope", f"system.slice/libpod-{cid}.scope",
                    f"**/libpod-{cid}.scope"):
        for match in base.glob(pattern):
            if match.is_dir():
                return match
    return None


def cgroup_dir(name: str) -> Path | None:
    """Pasta cgroup do container pelo engine (plano B; pode demorar). Vazia até o container começar a rodar."""
    try:
        result = subprocess.run(
            [engine(), "inspect", "-f", "{{.State.CgroupPath}}", name],
            capture_output=True, text=True, shell=False, check=False, timeout=120,
        )
    except Exception:  # noqa: BLE001
        return None
    path = (result.stdout or "").strip()
    if result.returncode != 0 or not path.startswith("/"):
        return None
    candidate = CGROUP_ROOT / path.lstrip("/")
    return candidate if candidate.is_dir() else None


def read_cgroup_sample(cgroup: Path) -> dict:
    """Uso atual do container: memória (bytes), pico de memória e CPU acumulada (microssegundos). Campo ausente = None."""
    sample: dict = {"memory_bytes": None, "memory_peak_bytes": None, "cpu_usec": None}
    for key, filename in (("memory_bytes", "memory.current"), ("memory_peak_bytes", "memory.peak")):
        try:
            sample[key] = int((cgroup / filename).read_text(encoding="utf-8").strip())
        except (OSError, ValueError):
            pass
    try:
        for line in (cgroup / "cpu.stat").read_text(encoding="utf-8").splitlines():
            if line.startswith("usage_usec "):
                sample["cpu_usec"] = int(line.split()[1])
    except (OSError, ValueError):
        pass
    return sample


def cpu_percent(previous_usec: int, current_usec: int, elapsed_seconds: float) -> float:
    """100 = um núcleo inteiro ocupado (mesma convenção do podman stats)."""
    if elapsed_seconds <= 0 or current_usec < previous_usec:
        return 0.0
    return round((current_usec - previous_usec) / (elapsed_seconds * 1_000_000) * 100, 3)
