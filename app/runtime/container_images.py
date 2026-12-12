"""
Imagens de robô já montadas neste servidor (aba "Imagens prontas" do painel).

O worker lista as imagens com o rótulo ``orkaflow.bot`` (as que ele mesmo construiu), informa ao Regente e apaga
as que o painel pediu. Só metadado: tag, bot, commit, tamanho e datas. Nunca apaga imagem que algum container usa
e só apaga tag que está na própria lista de imagens de robô (o painel não escolhe um nome livre do engine).
"""

from __future__ import annotations

import json
import threading
from datetime import datetime, timezone

from app.runtime import container_build

IMAGES_INTERVAL_SECONDS = 60.0

_used_lock = threading.Lock()
_last_used: dict[str, str] = {}


def note_used(image: str | None) -> None:
    """Marca o uso agora (chamado quando um container é iniciado com a imagem)."""
    if not image:
        return
    with _used_lock:
        _last_used[str(image)] = datetime.now(timezone.utc).isoformat()


def _used_images() -> set[str]:
    result = container_build._engine_run(["ps", "-a", "--format", "{{.Image}}"])  # noqa: SLF001
    if result.returncode != 0:
        return set()
    return {line.strip() for line in result.stdout.splitlines() if line.strip()}


def _to_int(value) -> int | None:
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def list_images() -> list[dict]:
    """Imagens de robô do servidor, no formato que o Regente espera. Lista vazia se o engine não responder."""
    listing = container_build._engine_run(  # noqa: SLF001
        ["images", "--filter", "label=orkaflow.bot", "--format", "json"]
    )
    if listing.returncode != 0:
        return []
    try:
        data = json.loads(listing.stdout or "[]")
    except ValueError:
        return []
    used = _used_images()
    with _used_lock:
        last_used = dict(_last_used)
    items: list[dict] = []
    for entry in data if isinstance(data, list) else []:
        labels = entry.get("Labels") or {}
        names = [n for n in (entry.get("Names") or []) if n]
        tag = names[0] if names else None
        if not tag:
            continue
        created = _to_int(entry.get("Created"))
        size = _to_int(entry.get("Size"))
        item = {
            "tag": tag[:300],
            "in_use": any(tag in u or u in tag for u in used),
        }
        bot_id = _to_int(labels.get("orkaflow.bot"))
        if bot_id and bot_id > 0:
            item["bot_id"] = bot_id
        if labels.get("orkaflow.commit"):
            item["commit_hash"] = str(labels["orkaflow.commit"])[:64]
        if size is not None and size >= 0:
            item["size_mb"] = round(size / (1024 * 1024), 1)
        if created:
            item["built_at"] = datetime.fromtimestamp(created, timezone.utc).isoformat()
        if tag in last_used:
            item["last_used_at"] = last_used[tag]
        items.append(item)
    return items


def remove_requested(tags: list[str], known: list[dict] | None = None) -> list[str]:
    """Apaga as tags pedidas pelo painel. Devolve as apagadas. Recusa o que não é imagem de robô daqui ou está em uso."""
    known_items = known if known is not None else list_images()
    allowed = {item["tag"]: item for item in known_items}
    removed: list[str] = []
    for tag in tags:
        item = allowed.get(tag)
        if item is None or item.get("in_use"):
            continue
        if container_build._engine_run(["rmi", tag]).returncode == 0:  # noqa: SLF001
            removed.append(tag)
    return removed
