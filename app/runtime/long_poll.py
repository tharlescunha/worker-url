"""D4: espera longa opcional na busca de task, só com a chave ligada (config/long_poll.json, criada desligada).

Ligada, o worker pede ao backend `wait_seconds` na busca de task, mas só quando está **ocioso** (nenhuma task rodando) e
só na primeira busca de cada ciclo, para não atrasar o acompanhamento de tasks em andamento. O backend também precisa ter
`LONG_POLL_MAX_SECONDS` > 0; se não tiver, responde na hora e nada muda. Qualquer problema na leitura = desligada.
"""
from __future__ import annotations

import json
from pathlib import Path

from app.core.constants import CONFIG_DIR, DEFAULT_HTTP_TIMEOUT

LONG_POLL_FILE = CONFIG_DIR / "long_poll.json"
DEFAULT_WAIT_SECONDS = 15
# Folga para o tempo limite da requisição (DEFAULT_HTTP_TIMEOUT): a espera nunca pode estourá-lo.
MAX_WAIT_SECONDS = max(0, DEFAULT_HTTP_TIMEOUT - 10)


def wait_seconds(path: Path | None = None) -> int:
    """0 = desligado. Arquivo ausente é criado desligado; só `enabled: true` liga."""
    path = path or LONG_POLL_FILE
    try:
        if not path.exists():
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(
                json.dumps(
                    {
                        "_ajuda": "enabled=true faz o worker esperar até wait_seconds por uma task nova (só quando ocioso). "
                        "O backend precisa ter LONG_POLL_MAX_SECONDS ligado. Ligar uma máquina por vez.",
                        "enabled": False,
                        "wait_seconds": DEFAULT_WAIT_SECONDS,
                    },
                    indent=4,
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )
            return 0
        data = json.loads(path.read_text(encoding="utf-8"))
        if data.get("enabled") is not True:
            return 0
        return max(0, min(int(data.get("wait_seconds", DEFAULT_WAIT_SECONDS)), MAX_WAIT_SECONDS))
    except Exception:  # noqa: BLE001
        return 0
