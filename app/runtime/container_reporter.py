"""Informa ao Regente quais containers estão vivos neste servidor (aba Containers do painel).

Só metadado (nome, imagem, task, estado, CPU e memória): nada de segredo, comando ou log. É melhor esforço: se o aviso
falhar, a execução segue igual; o Regente deriva "sem sinal" sozinho quando o worker cala.
"""
from __future__ import annotations

import threading
import time
from datetime import datetime, timezone

from app.runtime import container_images

REPORT_INTERVAL_SECONDS = 15.0


class ContainerRegistry:
    """Containers que este worker iniciou e ainda não destruiu. Seguro entre threads."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._live: dict[str, dict] = {}
        self._gone: list[dict] = []  # destruídos desde o último aviso

    def add(self, name: str, task_id: int | None, image: str | None, sampler=None) -> None:
        container_images.note_used(image)
        with self._lock:
            self._live[name] = {
                "name": name, "task_id": task_id, "image": image,
                "started_at": datetime.now(timezone.utc).isoformat(), "sampler": sampler,
            }

    def remove(self, name: str) -> None:
        with self._lock:
            entry = self._live.pop(name, None)
            if entry is not None:
                entry = dict(entry)
                entry["removed"] = True
                self._gone.append(entry)

    def snapshot(self) -> tuple[list[dict], list[dict]]:
        """(vivos, destruídos desde o último snapshot). Os destruídos saem da fila ao serem lidos."""
        with self._lock:
            live = [dict(item) for item in self._live.values()]
            gone, self._gone = self._gone, []
        return live, gone


REGISTRY = ContainerRegistry()


def _item(entry: dict, state: str) -> dict:
    cpu = memory = None
    sampler = entry.get("sampler")
    if sampler is not None and state != "removed":
        try:
            cpu, memory = sampler()
        except Exception:  # noqa: BLE001
            cpu = memory = None
    item = {"name": entry["name"], "state": state, "started_at": entry["started_at"]}
    if entry.get("task_id"):
        item["task_id"] = int(entry["task_id"])
    if entry.get("image"):
        item["image"] = str(entry["image"])[:300]
    if cpu is not None:
        item["cpu_percent"] = round(float(cpu), 1)
    if memory is not None:
        item["memory_mb"] = round(float(memory), 1)
    return item


def build_report(registry: ContainerRegistry = REGISTRY) -> list[dict]:
    live, gone = registry.snapshot()
    return [_item(e, "running") for e in live] + [_item(e, "removed") for e in gone]


class ContainerReporter(threading.Thread):
    """Avisa a cada 15 s (só quando há o que dizer) e uma vez na partida, para o Regente dar por destruído o que sobrou."""

    def __init__(self, api, logger, registry: ContainerRegistry = REGISTRY, interval: float = REPORT_INTERVAL_SECONDS) -> None:
        super().__init__(name="container-reporter", daemon=True)
        self.api, self.logger, self.registry, self.interval = api, logger, registry, interval
        self._stop_event = threading.Event()
        self._images_seen = False

    def stop(self) -> None:
        self._stop_event.set()

    def report_once(self, replace: bool = False) -> bool:
        items = build_report(self.registry)
        if not items and not replace:
            return True
        try:
            self.api.report_containers(items, replace=replace)
            return True
        except Exception as exc:  # noqa: BLE001
            self.logger.debug("Aviso de containers não enviado: %s", exc)
            # Não perde o "destruído": volta para a fila e tenta no próximo ciclo.
            for item in items:
                if item.get("state") == "removed":
                    self.registry._gone.append({"name": item["name"], "task_id": item.get("task_id"),
                                                "image": item.get("image"), "started_at": item["started_at"],
                                                "removed": True})
            return False

    def report_images_once(self) -> bool:
        """Informa as imagens de robô do servidor e apaga as que o painel pediu. Melhor esforço: nunca levanta."""
        try:
            images = container_images.list_images()
            if not images and not self._images_seen:
                return True  # servidor sem imagem de robô e nada informado antes: nada a dizer
            response = self.api.report_container_images(images) or {}
            self._images_seen = True
            to_remove = [t for t in (response.get("remove") or []) if isinstance(t, str)]
            if to_remove:
                removed = container_images.remove_requested(to_remove, known=images)
                if removed:
                    self.logger.info("Imagens removidas a pedido do painel: %s", ", ".join(removed))
                    self.api.report_container_images(container_images.list_images())
            return True
        except Exception as exc:  # noqa: BLE001
            self.logger.debug("Aviso de imagens não enviado: %s", exc)
            return False

    def run(self) -> None:
        self.report_once(replace=True)  # partida: o que o Regente tinha como vivo e não existe mais
        self.report_images_once()
        last_images = time.monotonic()
        while not self._stop_event.wait(self.interval):
            self.report_once()
            if time.monotonic() - last_images >= container_images.IMAGES_INTERVAL_SECONDS:
                last_images = time.monotonic()
                self.report_images_once()
        self.report_once()  # último aviso: destruídos pendentes
