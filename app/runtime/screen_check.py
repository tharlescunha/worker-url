"""M3: checagem de resolução e escala da tela antes de uma task foreground (robôs por imagem dependem de coordenadas).

Padrão: nada configurado = só registra a tela atual no log da task (informação), sem avisar nem bloquear.
Com `config/screen_requirements.json` (fora do git, criado vazio na primeira leitura), a máquina declara o que espera:
  expected_width / expected_height / expected_scale_percent  (null = não confere)
  block: false (padrão) só avisa (log da task + evento); true falha a task cedo com mensagem clara.
A sessão bloqueada/desconectada já é avisada por `_warn_if_foreground_session_unavailable`.
Nunca levanta por falha técnica da leitura: se não conseguir medir, não acusa problema.
"""
from __future__ import annotations

import ctypes
import json
import sys
from dataclasses import dataclass
from pathlib import Path

from app.core.constants import CONFIG_DIR

CONFIG_FILE = CONFIG_DIR / "screen_requirements.json"

DEFAULT_CONFIG = {
    "_ajuda": (
        "Requisitos de tela desta máquina para robôs foreground. Valores null não são conferidos. "
        "block=true faz a task falhar cedo se a tela não bater; false só avisa."
    ),
    "expected_width": None,
    "expected_height": None,
    "expected_scale_percent": None,
    "block": False,
}


@dataclass(frozen=True)
class ScreenInfo:
    width: int
    height: int
    scale_percent: int | None

    def describe(self) -> str:
        scale = f"{self.scale_percent}%" if self.scale_percent else "?"
        return f"{self.width}x{self.height}, escala {scale}"


def read_screen_info() -> ScreenInfo | None:
    """Resolução física do monitor principal e escala do Windows. None se não der para medir."""
    if sys.platform != "win32":
        return None
    try:
        import mss

        with mss.mss() as sct:
            monitor = sct.monitors[1]
            width, height = int(monitor["width"]), int(monitor["height"])
        scale = None
        try:
            percent = int(ctypes.windll.shcore.GetScaleFactorForDevice(0))  # 0 = monitor principal
            scale = percent if percent > 0 else None
        except Exception:  # noqa: BLE001
            scale = None
        return ScreenInfo(width, height, scale)
    except Exception:  # noqa: BLE001
        return None


def _as_int(value) -> int | None:
    try:
        return None if value is None or isinstance(value, bool) else int(value)
    except (TypeError, ValueError):
        return None


def load_config(path: Path = CONFIG_FILE) -> dict:
    try:
        if not path.exists():
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(json.dumps(DEFAULT_CONFIG, indent=4, ensure_ascii=False), encoding="utf-8")
            return dict(DEFAULT_CONFIG)
        raw = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            return dict(DEFAULT_CONFIG)
        return {
            "expected_width": _as_int(raw.get("expected_width")),
            "expected_height": _as_int(raw.get("expected_height")),
            "expected_scale_percent": _as_int(raw.get("expected_scale_percent")),
            "block": raw.get("block") is True,
        }
    except Exception:  # noqa: BLE001
        return dict(DEFAULT_CONFIG)


def find_problems(config: dict, info: ScreenInfo | None) -> list[str]:
    """Lista de divergências em texto claro; vazia se tudo bate, nada configurado ou sem medição."""
    if info is None:
        return []
    problems: list[str] = []
    ew, eh = config.get("expected_width"), config.get("expected_height")
    if ew is not None and info.width != ew or eh is not None and info.height != eh:
        problems.append(f"resolução {info.width}x{info.height} (esperado {ew or '?'}x{eh or '?'})")
    es = config.get("expected_scale_percent")
    if es is not None and info.scale_percent is not None and info.scale_percent != es:
        problems.append(f"escala {info.scale_percent}% (esperado {es}%)")
    return problems
