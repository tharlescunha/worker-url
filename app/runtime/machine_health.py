"""UX7: o que o worker informa sobre a máquina no batimento (disco, chaves ligadas, início). Nunca levanta."""
from __future__ import annotations

import shutil
from datetime import datetime, timezone

from app.core.constants import BASE_DIR
from app.runtime import outbox

_STARTED_AT = datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def snapshot() -> dict:
    out: dict = {"worker_started_at": _STARTED_AT}
    try:
        usage = shutil.disk_usage(BASE_DIR if BASE_DIR.exists() else (BASE_DIR.anchor or "."))
        out["disk_free_gb"] = round(usage.free / 1024**3, 1)
        out["disk_total_gb"] = round(usage.total / 1024**3, 1)
    except Exception:  # noqa: BLE001
        pass
    flags = []
    if outbox.enabled():
        flags.append("caixa_de_saida")
        waiting = outbox.pending()
        if waiting:
            flags.append(f"fim_pendente_{waiting}")
    out["optional_flags"] = ",".join(flags)
    return out
