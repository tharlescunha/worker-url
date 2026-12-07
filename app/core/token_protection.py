"""S3: `runner_token` protegido por DPAPI no runner.json, só com a chave ligada (config/protect_token.json).

- Desligada (padrão, criada desligada): o arquivo continua exatamente como sempre (token em texto).
- Ligada: ao gravar o runner.json, o token vai como `dpapi:<base64>` (mesma proteção do auth.json: vinculada à máquina,
  então o arquivo copiado/enviado/guardado em backup não serve em outra máquina).
- A leitura entende os dois formatos sempre, com a chave ligada ou não. Desligar a chave regrava em texto na próxima
  gravação do arquivo.
- Falha ao proteger (DPAPI indisponível): grava em texto e segue; nunca deixa a máquina sem autenticar.

Limites (ver docs): não protege contra quem roda como o mesmo usuário/máquina (inclusive os robôs) nem contra
administrador local; um worker de versão ANTERIOR não lê o formato protegido (para voltar a versão, desligue a chave e
espere a regravação, ou registre a máquina de novo).
"""
from __future__ import annotations

import json
import logging
from pathlib import Path

from app.core.constants import CONFIG_DIR

logger = logging.getLogger(__name__)

PREFIX = "dpapi:"
TOKEN_PROTECTION_FILE = CONFIG_DIR / "protect_token.json"


def protection_enabled(path: Path | None = None) -> bool:
    """Só `{"enabled": true}` liga. Arquivo ausente é criado desligado; qualquer problema na leitura = desligado."""
    path = path or TOKEN_PROTECTION_FILE
    try:
        if not path.exists():
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(
                json.dumps(
                    {
                        "_ajuda": "enabled=true grava o token da máquina (runner.json) protegido por DPAPI. "
                        "Ligar uma máquina por vez; um worker de versão anterior não lê o formato protegido.",
                        "enabled": False,
                    },
                    indent=4,
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )
            return False
        return json.loads(path.read_text(encoding="utf-8")).get("enabled") is True
    except Exception:  # noqa: BLE001
        return False


def decode_token(value: str) -> str:
    """Texto puro volta como está; `dpapi:...` é descriptografado. Erro de DPAPI sobe com mensagem clara."""
    if not isinstance(value, str) or not value.startswith(PREFIX):
        return value
    from app.core.security import unprotect_text

    try:
        return unprotect_text(value[len(PREFIX):])
    except Exception as exc:  # noqa: BLE001
        raise ValueError(
            "Não foi possível ler o token protegido da máquina (runner.json). Ele só abre na máquina e no Windows "
            "em que foi gravado. Registre a máquina de novo ou volte o token em texto."
        ) from exc


def encode_token(value: str, enabled: bool) -> str:
    """Com a chave ligada devolve `dpapi:...`; com ela desligada, ou se a proteção falhar, devolve o texto."""
    if not enabled or not value or value.startswith(PREFIX):
        return value
    try:
        from app.core.security import protect_text

        return PREFIX + protect_text(value)
    except Exception:  # noqa: BLE001
        logger.warning("Não foi possível proteger o token da máquina; gravado em texto.")
        return value
