"""
Models dos arquivos locais do worker.
"""

from datetime import datetime

from pydantic import BaseModel, Field, field_validator

from app.core.token_protection import decode_token


class AuthData(BaseModel):
    base_url: str
    login: str
    encrypted_access_token: str
    encrypted_refresh_token: str | None = None
    token_type: str = "bearer"
    encryption: str = "dpapi_machine"
    saved_at: datetime | None = None


class RunnerConfigData(BaseModel):
    # Máximo de tasks BACKGROUND simultâneas (foreground é sempre 1 por vez
    # e roda junto com as de background). Teto aplicado em constants.
    max_concurrency: int = Field(default=1, ge=1)
    polling_interval: int = Field(default=10, ge=1)

    auto_update_bots: bool = True
    install_all_bots_on_register: bool = False
    maintenance_mode: bool = False


class RunnerData(BaseModel):
    id: int
    uuid: str
    name: str
    label: str
    host_name: str
    ip: str
    os_name: str
    os_version: str
    cpu_arch: str
    memory_total: int

    access_remote: bool = False
    enabled: bool = True
    status: str = "offline"

    token_hash: str = ""
    runner_token: str
    # S10: token novo gerado e guardado antes de ser promovido (troca pedida pelo painel). Normalmente vazio.
    runner_token_next: str | None = None

    created_at: datetime | None = None
    updated_at: datetime | None = None
    last_heartbeat: datetime | None = None

    config: RunnerConfigData = Field(default_factory=RunnerConfigData)

    @field_validator("runner_token", "runner_token_next", mode="before")
    @classmethod
    def _read_protected_token(cls, value):
        # S3: no arquivo pode estar `dpapi:...` (chave protect_token.json ligada); em memória é sempre o token puro.
        return decode_token(value)


class BotRegistryItem(BaseModel):
    bot_id: str
    bot_version_id: int | None = None
    name: str = ""

    technology: str | None = None
    source_type: str | None = None

    repository_url: str | None = None
    artifact_path: str | None = None
    branch: str | None = None
    entrypoint: str | None = None
    requirements_file: str | None = None
    timeout_default: int | None = None
    checksum: str | None = None

    expected_version: str | None = None
    expected_commit: str | None = None

    local_path: str = ""
    venv_path: str = ""
    installed_version: str | None = None
    installed_commit: str | None = None

    last_sync_at: datetime | None = None
    requirements_hash: str | None = None
    last_install_status: str | None = None
    last_install_message: str | None = None
    linked: bool = True

    execution_mode: str = "background"
    auto_update: bool = False
    # Robô antigo lê o caminho do JSON da task em sys.argv[1]; com maestro não precisa (out/2026).
    reads_task_file_arg: bool = True

    # Backoff de instalação: evita reinstalar a cada ciclo um bot que falha sempre.
    install_failures: int = 0
    next_install_retry_at: datetime | None = None


class BotsRegistry(BaseModel):
    bots: list[BotRegistryItem] = Field(default_factory=list)
    