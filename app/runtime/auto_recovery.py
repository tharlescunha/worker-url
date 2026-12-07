"""Recuperação automática de máquina travada (M2): tela congelada medida no próprio worker. DESLIGADA por padrão.

O caso: a SRVVM824 ficou congelada por mais de 1 hora com o sinal de vida normal; o painel nem sabia. O backend já avisa quando o
print não muda (tela parada há 15 min). Aqui o worker mede o mesmo, localmente, e pode agir, em etapas, SÓ se a máquina deixar:

  1. Avisar (já existe, no backend, por webhook).
  2. Reiniciar o Windows, só com `restart_windows: true` neste arquivo (opção por máquina), nunca antes de `frozen_minutes`,
     com no máximo `max_restarts_per_day` reinícios e `cooldown_hours` entre eles. O aviso sai para o painel antes, e o
     reinício tem 120 s de carência (`shutdown /a` cancela).

Por que não "reiniciar o worker" como etapa: o worker está vivo quando a tela congela; reiniciá-lo não destrava a sessão do Windows.
E o robô travado já é derrubado pelo limite de inatividade da task (e agora pelo Job Object, M1).

A tela só é medida enquanto o worker tira prints (durante uma task); sem print recente não se afirma nada. O relógio da barra de
tarefas muda a cada minuto, então tela realmente igual por 30 min é congelamento, não robô quieto.

Arquivo: CONFIG_DIR/auto_recovery.json (fora do git; criado desligado na primeira leitura).
"""
from __future__ import annotations

import json
import subprocess
import threading
import time
from datetime import datetime
from pathlib import Path

from app.core.constants import CONFIG_DIR, RUNTIME_DIR

CONFIG_FILE = CONFIG_DIR / "auto_recovery.json"
STATE_FILE = RUNTIME_DIR / "auto_recovery_state.json"

DEFAULT_CONFIG = {
    "_ajuda": (
        "Recuperação automática de máquina com a tela congelada. Tudo desligado por padrão. "
        "enabled=true liga a detecção; restart_windows=true permite reiniciar o Windows depois de frozen_minutes com a tela "
        "igual (no máximo max_restarts_per_day por dia e cooldown_hours entre reinícios)."
    ),
    "enabled": False,
    "restart_windows": False,
    "frozen_minutes": 30,
    "cooldown_hours": 6,
    "max_restarts_per_day": 1,
}
MIN_FROZEN_MINUTES = 15  # o painel avisa com 15; reiniciar antes disso nunca
SAMPLE_MAX_AGE_SECONDS = 120  # print mais velho que isso = sem medição
RESTART_DELAY_SECONDS = 120


class FrozenScreenTracker:
    """Guarda o resumo do último print e desde quando ele não muda. Alimentado pelo ScreenshotReporter."""

    def __init__(self, clock=time.time) -> None:
        self._clock = clock
        self._lock = threading.Lock()
        self._digest: str | None = None
        self._since = 0.0
        self._last_seen = 0.0

    def observe(self, digest: str) -> None:
        now = self._clock()
        with self._lock:
            # Mudou, ou ficou sem medir por um tempo (entre uma task e outra): recomeça a contagem do zero.
            if digest != self._digest or now - self._last_seen > SAMPLE_MAX_AGE_SECONDS:
                self._digest = digest
                self._since = now
            self._last_seen = now

    def frozen_seconds(self) -> float | None:
        """Há quantos segundos a tela não muda; None sem print recente (não dá para afirmar nada)."""
        now = self._clock()
        with self._lock:
            if self._digest is None or now - self._last_seen > SAMPLE_MAX_AGE_SECONDS:
                return None
            return max(0.0, now - self._since)

    def reset(self) -> None:
        with self._lock:
            self._digest = None
            self._since = 0.0
            self._last_seen = 0.0


tracker = FrozenScreenTracker()


def load_config(path: Path = CONFIG_FILE) -> dict:
    """Lê a configuração; cria o arquivo desligado se não existir. Qualquer problema devolve o padrão (desligado)."""
    try:
        if not path.exists():
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(json.dumps(DEFAULT_CONFIG, indent=4, ensure_ascii=False), encoding="utf-8")
            return dict(DEFAULT_CONFIG)
        raw = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            return dict(DEFAULT_CONFIG)
        config = dict(DEFAULT_CONFIG)
        config["enabled"] = raw.get("enabled") is True
        config["restart_windows"] = raw.get("restart_windows") is True
        config["frozen_minutes"] = max(MIN_FROZEN_MINUTES, int(raw.get("frozen_minutes", 30)))
        config["cooldown_hours"] = max(1, int(raw.get("cooldown_hours", 6)))
        config["max_restarts_per_day"] = max(0, int(raw.get("max_restarts_per_day", 1)))
        return config
    except Exception:  # noqa: BLE001
        return dict(DEFAULT_CONFIG)


def _read_state(path: Path = STATE_FILE) -> list[float]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return [float(v) for v in data.get("restarts", [])]
    except Exception:  # noqa: BLE001
        return []


def _write_state(restarts: list[float], path: Path = STATE_FILE) -> None:
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({"restarts": restarts[-20:]}), encoding="utf-8")
    except Exception:  # noqa: BLE001
        pass


def decide(config: dict, frozen_seconds: float | None, restarts: list[float], now: float | None = None) -> str:
    """Devolve a ação: "none" ou "restart_windows". Função pura, fácil de testar."""
    now = time.time() if now is None else now
    if not config.get("enabled") or not config.get("restart_windows"):
        return "none"
    if frozen_seconds is None or frozen_seconds < config["frozen_minutes"] * 60:
        return "none"
    if config["max_restarts_per_day"] <= 0:
        return "none"
    recent_day = [t for t in restarts if now - t < 24 * 3600]
    if len(recent_day) >= config["max_restarts_per_day"]:
        return "none"
    if restarts and now - max(restarts) < config["cooldown_hours"] * 3600:
        return "none"
    return "restart_windows"


def _run_shutdown(minutes_frozen: int) -> bool:
    result = subprocess.run(
        ["shutdown", "/r", "/t", str(RESTART_DELAY_SECONDS), "/c", f"Regente: tela congelada há {minutes_frozen} min"],
        capture_output=True,
        text=True,
        shell=False,
        check=False,
    )
    return result.returncode == 0


def check(events, logger, *, config: dict | None = None, tracker_obj: FrozenScreenTracker | None = None, run_shutdown=_run_shutdown) -> str:
    """Chamada pelo laço principal do worker. Nunca levanta. Devolve a ação tomada ("none" ou "restart_windows")."""
    try:
        config = config or load_config()
        if not config.get("enabled"):
            return "none"
        frozen = (tracker_obj or tracker).frozen_seconds()
        restarts = _read_state()
        if decide(config, frozen, restarts) != "restart_windows":
            return "none"

        minutes = int((frozen or 0) // 60)
        message = (
            f"Tela congelada há {minutes} min: o worker vai reiniciar o Windows em {RESTART_DELAY_SECONDS}s "
            "(recuperação automática ligada nesta máquina)."
        )
        logger.warning(message)
        try:
            events.report("auto_restart", message, reason="screen_frozen", dedupe=False)
        except Exception:  # noqa: BLE001
            pass
        # Grava antes de reiniciar: se o comando falhar a meio, não tenta de novo em loop.
        _write_state([*restarts, time.time()])
        if run_shutdown(minutes):
            return "restart_windows"
        logger.error("Comando de reinício do Windows falhou; nada foi reiniciado.")
        return "none"
    except Exception:  # noqa: BLE001
        try:
            logger.exception("Falha na recuperação automática (ignorada)")
        except Exception:  # noqa: BLE001
            pass
        return "none"


def describe(now: datetime | None = None) -> str:
    """Texto curto para o log de partida: se a recuperação automática está ligada."""
    config = load_config()
    if not config["enabled"]:
        return "recuperacao automatica desligada"
    return (
        f"recuperacao automatica ligada (reiniciar Windows: {'sim' if config['restart_windows'] else 'nao'}, "
        f"tela igual por {config['frozen_minutes']} min)"
    )
