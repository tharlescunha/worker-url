"""AU2: caixa de saída do fim de task.

Se o robô terminou com sucesso mas a rede/servidor falhou ao avisar o orquestrador, o aviso (finish_task) fica guardado
em disco e é reenviado a cada batimento até ser aceito. Assim uma queda de rede no último segundo não vira "erro" numa
task que na verdade deu certo. Recusa explícita do backend (HTTP 4xx) NÃO fica na caixa: o backend decidiu.
Desligue com ORKAFLOW_FINISH_OUTBOX=0.
"""
from __future__ import annotations

import json
import logging
import os
import re
import time
from pathlib import Path

from app.core.constants import RUNTIME_DIR
from app.core.exceptions import ApiRequestError, AuthenticationError, ForbiddenError

logger = logging.getLogger("orkaflow.outbox")

OUTBOX_DIR = RUNTIME_DIR / "outbox"
MAX_AGE_SECONDS = 3 * 24 * 3600
# 408 (tempo esgotado), 425 e 429 (limite de chamadas) são passageiros: o fim fica guardado e é reenviado.
_REJECTED = re.compile(r"^HTTP 4(?!08|25|29)\d\d")


def enabled() -> bool:
    return os.environ.get("ORKAFLOW_FINISH_OUTBOX", "1").strip().lower() not in ("0", "false", "no", "off")


def should_queue(exc: BaseException) -> bool:
    """Falha de rede ou 5xx: vale guardar. Recusa 4xx, 401 e 403: o backend respondeu, não adianta reenviar igual."""
    if isinstance(exc, (ForbiddenError, AuthenticationError)):
        return False
    if isinstance(exc, ApiRequestError):
        return not _REJECTED.match(str(exc))
    return False


def _file(task_id: int, directory: Path | None = None) -> Path:
    return (directory or OUTBOX_DIR) / f"finish_{int(task_id)}.json"


def enqueue(task_id: int, payload: dict, directory: Path | None = None) -> bool:
    """Guarda o aviso de fim (sem uuid/token: esses entram só no envio). Nunca levanta."""
    try:
        target = _file(task_id, directory)
        target.parent.mkdir(parents=True, exist_ok=True)
        clean = {k: v for k, v in payload.items() if k not in ("uuid", "token")}
        if isinstance(clean.get("final_message"), str):
            clean["final_message"] = clean["final_message"][:4000]  # não guarda traceback gigante em disco
        tmp = target.with_suffix(".tmp")
        tmp.write_text(
            json.dumps({"task_id": int(task_id), "queued_at": time.time(), "payload": clean}, ensure_ascii=False),
            encoding="utf-8",
        )
        os.replace(tmp, target)
        return True
    except Exception:  # noqa: BLE001
        logger.warning("Não foi possível guardar o fim da task %s na caixa de saída.", task_id, exc_info=True)
        return False


def pending(directory: Path | None = None) -> int:
    try:
        return len(list((directory or OUTBOX_DIR).glob("finish_*.json")))
    except Exception:  # noqa: BLE001
        return 0


def flush(send, directory: Path | None = None, log=None, max_sends: int = 1) -> int:
    """Reenvia o que está guardado, no máximo `max_sends` por chamada (o envio roda na thread do batimento e um servidor
    lento não pode atrasar o batimento). `send(task_id, payload)` levanta se falhar. Devolve quantos foram aceitos. Nunca levanta."""
    log = log or logger
    done = 0
    attempts = 0
    try:
        files = sorted((directory or OUTBOX_DIR).glob("finish_*.json"))
    except Exception:  # noqa: BLE001
        return 0
    for path in files:
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            task_id = int(data["task_id"])
            if time.time() - float(data.get("queued_at") or 0) > MAX_AGE_SECONDS:
                path.unlink(missing_ok=True)
                log.warning("Fim da task %s descartado da caixa de saída (mais de 3 dias).", task_id)
                continue
            if attempts >= max_sends:
                break
            attempts += 1
            try:
                send(task_id, data["payload"])
            except Exception as exc:  # noqa: BLE001
                if should_queue(exc) or isinstance(exc, AuthenticationError):
                    break  # sem rede ou token em renovação: guarda e tenta no próximo batimento (sem insistir nos outros)
                log.warning("Backend recusou o fim da task %s guardado (%s); descartado.", task_id, exc)
            path.unlink(missing_ok=True)
            done += 1
            log.info("Fim da task %s reenviado da caixa de saída.", task_id)
        except Exception:  # noqa: BLE001
            log.debug("Arquivo ilegível na caixa de saída: %s", path, exc_info=True)
            try:
                path.unlink(missing_ok=True)
            except Exception:  # noqa: BLE001
                pass
    return done
