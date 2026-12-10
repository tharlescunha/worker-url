# app\core\json_store.py


"""
Funções para salvar e carregar JSON.
"""

import json
from pathlib import Path
from typing import Type, TypeVar

from pydantic import BaseModel

T = TypeVar("T", bound=BaseModel)


def save_model(file_path: Path, model: BaseModel) -> None:
    file_path.parent.mkdir(parents=True, exist_ok=True)
    data = model.model_dump(mode="json")
    if "runner_token" in data and "token_hash" in data:  # runner.json (S3: token protegido só com a chave ligada)
        from app.core.token_protection import encode_token, protection_enabled

        enabled = protection_enabled()
        for key in ("runner_token", "runner_token_next"):
            if data.get(key):
                data[key] = encode_token(data[key], enabled)
    content = json.dumps(data, indent=4, ensure_ascii=False)
    import os
    import threading
    import time

    # Nome unico por processo e thread: duas gravacoes simultaneas do mesmo arquivo nao se atropelam.
    tmp_path = file_path.with_suffix(f"{file_path.suffix}.{os.getpid()}.{threading.get_ident()}.tmp")
    try:
        tmp_path.write_text(content, encoding="utf-8")
        if os.name != "nt":
            # Fora do Windows não há DPAPI: tokens (auth.json, runner.json) ficam só para o dono do processo.
            os.chmod(tmp_path, 0o600)
        # Atomic replace — garante que arquivo nunca fica corrompido a meio escrita
        # No Windows o destino pode estar momentaneamente em uso (outra gravacao, antivirus): repete algumas vezes.
        for attempt in range(8):
            try:
                os.replace(tmp_path, file_path)
                break
            except PermissionError:
                if attempt == 7:
                    raise
                time.sleep(0.02 * (attempt + 1))
    except Exception:
        try:
            tmp_path.unlink()
        except OSError:
            pass
        raise


def load_model(file_path: Path, model_type: Type[T]) -> T | None:
    if not file_path.exists():
        return None

    raw = json.loads(file_path.read_text(encoding="utf-8"))
    return model_type.model_validate(raw)

def load_json(path: Path) -> dict:
    if not path.exists():
        return {}

    with open(path, "r", encoding="utf-8") as f:
        return json.load(f)