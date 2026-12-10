from pathlib import Path

from app.core.constants import (
    APP_DIR,
    BASE_DIR,
    BOTS_DIR,
    CONFIG_DIR,
    LOGS_DIR,
    RUNTIME_DIR,
    TMP_DIR,
    TOOLS_DIR,
    VENVS_DIR,
)
from app.core.osplatform import IS_WINDOWS


REQUIRED_DIRS = [
    BASE_DIR,
    APP_DIR,
    BOTS_DIR,
    CONFIG_DIR,
    LOGS_DIR,
    RUNTIME_DIR,
    TMP_DIR,
    TOOLS_DIR,
    VENVS_DIR,
]


def create_worker_structure() -> list[Path]:
    created: list[Path] = []

    for path in REQUIRED_DIRS:
        if not path.exists():
            path.mkdir(parents=True, exist_ok=True)
            created.append(path)
        else:
            path.mkdir(parents=True, exist_ok=True)

    return created


def ensure_base_structure() -> list[Path]:
    return create_worker_structure()


def ensure_tmp_dir() -> Path:
    TMP_DIR.mkdir(parents=True, exist_ok=True)
    return TMP_DIR


def ensure_logs_dir() -> Path:
    LOGS_DIR.mkdir(parents=True, exist_ok=True)
    return LOGS_DIR


def ensure_bots_dir() -> Path:
    BOTS_DIR.mkdir(parents=True, exist_ok=True)
    return BOTS_DIR


def ensure_venvs_dir() -> Path:
    VENVS_DIR.mkdir(parents=True, exist_ok=True)
    return VENVS_DIR


def resolve_inside(base: Path, relative: str, what: str = "caminho") -> Path:
    """Junta ``relative`` a ``base`` e garante que o resultado fica dentro de ``base``.

    O backend indica o entrypoint e o requirements de cada robô. Um valor com ``..`` ou caminho absoluto faria o
    worker executar (ou instalar) um arquivo fora da pasta do robô. Caminho normal (``main.py``, ``src/main.py``)
    não muda em nada; só o que escapa da pasta é recusado.
    """
    if not IS_WINDOWS:
        # O backend e quem cadastra o robô usam "src\main.py". No Windows a barra invertida já é separador; no Linux
        # ela seria um caractere de nome de arquivo e "..\x.py" passaria como se estivesse dentro da pasta.
        relative = str(relative).replace("\\", "/")
    base_resolved = Path(base).resolve()
    candidate = (base_resolved / relative).resolve()
    try:
        candidate.relative_to(base_resolved)
    except ValueError:
        raise ValueError(f"{what} fora da pasta do robô: {relative}") from None
    return candidate
