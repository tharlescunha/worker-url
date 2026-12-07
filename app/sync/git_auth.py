"""S9: token do Git (PAT) fora do `.git/config` dos robôs, só com a chave ligada (config/git_auth.json).

- Desligada (padrão, criada desligada): tudo como sempre (URL com `usuario:token@` no clone e no `remote`).
- Ligada: o endereço guardado no repositório (`remote origin`) fica **sem** o token e cada comando de rede do Git (clone,
  fetch, submódulos) recebe o token por cabeçalho de autenticação só naquele comando, restrito ao host do repositório
  (`http.<host>.extraheader`). Repositórios já clonados perdem o token do `.git/config` na próxima atualização do bot.
- URL sem senha (ou de outro tipo, como ssh) segue como está. Qualquer problema ao montar o cabeçalho: usa a URL original.

Limites: o token continua em `bots_registry.json` (a URL do bot vem do backend) e fica visível na linha de comando do `git`
enquanto ele roda (argumento `-c`); o ganho é não ficar gravado dentro de cada pasta de robô, que os robôs e backups leem.
"""
from __future__ import annotations

import base64
import json
import logging
import re
from pathlib import Path
from urllib.parse import unquote, urlsplit, urlunsplit

from app.core.constants import CONFIG_DIR

logger = logging.getLogger(__name__)

GIT_AUTH_FILE = CONFIG_DIR / "git_auth.json"


def header_auth_enabled(path: Path | None = None) -> bool:
    """Só `{"enabled": true}` liga. Arquivo ausente é criado desligado; qualquer problema na leitura = desligado."""
    path = path or GIT_AUTH_FILE
    try:
        if not path.exists():
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(
                json.dumps(
                    {
                        "_ajuda": "enabled=true tira o token do Git do .git/config dos robôs e o passa por cabeçalho em cada "
                        "comando de rede. Ligar uma máquina por vez e conferir uma atualização de bot.",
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


_TRANSPORT_RE = re.compile(r"^[A-Za-z0-9+.-]+::")


def unsafe_url_reason(url: str | None) -> str | None:
    """Motivo pelo qual o endereco do Git nao pode ir para a linha de comando; None se esta tudo bem.

    Recusa o que o Git leria como opcao (comeca com `-`, ex.: `--upload-pack=...`), caracteres de controle ou espaco, e
    transportes auxiliares (`ext::`, `fd::`) que executam comandos."""
    value = (url or "").strip()
    if not value:
        return "endereco vazio"
    if value.startswith("-"):
        return "endereco comecando com '-' (seria lido como opcao do Git)"
    if any(ord(c) < 33 for c in value):
        return "endereco com espaco ou caractere de controle"
    if _TRANSPORT_RE.match(value):
        return "transporte do Git nao permitido"
    return None


def _credentials(url: str | None) -> tuple[str, str, str] | None:
    """(url sem credenciais, usuário, token) quando a URL http(s) tem `usuario:token@`; senão None."""
    if not url:
        return None
    try:
        parts = urlsplit(url)
        if parts.scheme not in ("http", "https") or not parts.hostname or not parts.password:
            return None
        netloc = parts.hostname + (f":{parts.port}" if parts.port else "")
        clean = urlunsplit((parts.scheme, netloc, parts.path, parts.query, parts.fragment))
        return clean, unquote(parts.username or ""), unquote(parts.password)
    except Exception:  # noqa: BLE001
        return None


def stored_url(url: str, enabled: bool | None = None) -> str:
    """Endereço a gravar no repositório: sem o token com a chave ligada; igual ao recebido com ela desligada."""
    enabled = header_auth_enabled() if enabled is None else enabled
    creds = _credentials(url) if enabled else None
    return creds[0] if creds else url


def auth_args(url: str | None, enabled: bool | None = None) -> list[str]:
    """Argumentos `-c` do Git com o cabeçalho de autenticação deste host; vazio quando não se aplica."""
    enabled = header_auth_enabled() if enabled is None else enabled
    creds = _credentials(url) if enabled else None
    if not creds:
        return []
    clean, user, token = creds
    try:
        parts = urlsplit(clean)
        scope = f"{parts.scheme}://{parts.netloc}/"
        basic = base64.b64encode(f"{user}:{token}".encode("utf-8")).decode("ascii")
        return ["-c", f"http.{scope}.extraheader=Authorization: Basic {basic}"]
    except Exception:  # noqa: BLE001
        logger.warning("Não foi possível montar o cabeçalho de autenticação do Git; usando a URL original.")
        return []
