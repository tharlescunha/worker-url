"""
Pool de credenciais no worker: pedir um usuário livre, manter a posse viva e confirmar o fim.

O robô não pede nada: a automação declara ``dados_acesso: {"credential_pool": <id ou sistema>, "itens": {...}}`` e o
worker reserva uma credencial livre no backend, entrega os valores pelo mesmo caminho de sempre (arquivo da task, nunca
variável de ambiente) e, ao terminar, confirma ao backend que o container foi DESTRUÍDO. Só depois dessa confirmação o
usuário volta a ficar livre na hora; sem ela, o backend espera o prazo antes de liberar.

Nada aqui registra, imprime ou devolve valor de credencial: só ids.
"""

from __future__ import annotations

import os
import threading
import time

DEFAULT_WAIT_SECONDS = 300
POLL_SECONDS = 5
RENEW_EVERY_SECONDS = 60


class PoolUnavailableError(RuntimeError):
    """Nenhum usuário livre no pool dentro do tempo de espera."""


def wait_seconds() -> int:
    try:
        return max(0, int(os.environ.get("ORKAFLOW_POOL_WAIT_SECONDS", DEFAULT_WAIT_SECONDS)))
    except ValueError:
        return DEFAULT_WAIT_SECONDS


def acquire(api, task_id: int, pool, logger, *, wait: int | None = None, sleep=time.sleep, clock=time.monotonic) -> int:
    """Reserva uma credencial livre. ``pool`` é o id numérico do pool ou o nome do sistema. Espera um usuário vagar
    até ``wait`` segundos (sem segurar nada enquanto espera); depois falha com mensagem clara."""
    kwargs: dict = {"task_id": int(task_id)}
    if isinstance(pool, bool) or pool is None or pool == "":
        raise ValueError("credential_pool vazio em dados_acesso.")
    if isinstance(pool, int) or (isinstance(pool, str) and pool.strip().isdigit()):
        kwargs["pool_id"] = int(pool)
    else:
        kwargs["system"] = str(pool).strip()

    limit = wait_seconds() if wait is None else wait
    started = clock()
    warned = False
    while True:
        response = api.acquire_pool_credential(**kwargs)
        if response.get("found") and response.get("credential_id"):
            logger.warning(
                "Pool de credenciais: usuário reservado | task_id=%s credential_id=%s", task_id, response["credential_id"]
            )
            return int(response["credential_id"])
        if clock() - started >= limit:
            raise PoolUnavailableError(
                f"Nenhum usuário livre no pool de credenciais ({pool}) depois de {limit} s de espera."
            )
        if not warned:
            logger.warning("Pool de credenciais sem usuário livre agora; aguardando | task_id=%s pool=%s", task_id, pool)
            warned = True
        sleep(POLL_SECONDS)


class LeaseKeeper:
    """Renova a posse enquanto a task roda. Falha de rede não derruba nada: o backend tem o prazo da posse."""

    def __init__(self, api, task_id: int, logger, interval_seconds: float = RENEW_EVERY_SECONDS) -> None:
        self.api = api
        self.task_id = task_id
        self.logger = logger
        self.interval_seconds = interval_seconds
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self.renewed = 0

    def start(self) -> None:
        self._thread = threading.Thread(target=self._run, daemon=True, name=f"pool-lease-{self.task_id}")
        self._thread.start()

    def _run(self) -> None:
        while not self._stop.wait(self.interval_seconds):
            try:
                self.api.renew_pool_lease(self.task_id)
                self.renewed += 1
            except Exception as exc:  # noqa: BLE001
                self.logger.warning("Não foi possível renovar a posse da credencial | task_id=%s erro=%s", self.task_id, exc)

    def stop(self) -> None:
        self._stop.set()
        if self._thread and self._thread.is_alive():
            self._thread.join(timeout=3)


def confirm_released(api, task_id: int, logger, *, container_gone: bool) -> bool:
    """Avisa o backend que o container acabou. Só confirma com certeza de que ele não existe mais; na dúvida não
    confirma e o backend libera pelo prazo. Nunca levanta."""
    if not container_gone:
        logger.warning(
            "Container ainda pode estar vivo: a posse da credencial NÃO foi confirmada | task_id=%s", task_id
        )
        return False
    try:
        api.confirm_pool_released(task_id)
        return True
    except Exception as exc:  # noqa: BLE001
        logger.warning("Não foi possível confirmar a liberação da credencial | task_id=%s erro=%s", task_id, exc)
        return False
