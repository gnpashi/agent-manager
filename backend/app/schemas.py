from datetime import datetime

from pydantic import BaseModel, Field

from . import crypto
from .models import Agent, Event


class LoginIn(BaseModel):
    username: str
    password: str


class AgentCreate(BaseModel):  # telegram_token "" = web chat only
    name: str = Field(min_length=3, max_length=32)
    description: str = ""
    provider: str
    model: str
    api_key: str = ""
    api_base: str = ""
    telegram_token: str = ""
    allow_from: list[str] = []
    exec_enabled: bool = False
    mem_limit: str | None = Field(default=None, pattern=r"^\d+[mg]$")
    cpus: float | None = Field(default=None, gt=0, le=4)


class AgentUpdate(BaseModel):
    description: str | None = None
    provider: str | None = None
    model: str | None = None
    api_key: str | None = None
    api_base: str | None = None
    telegram_token: str | None = None
    allow_from: list[str] | None = None
    exec_enabled: bool | None = None
    openrouter_management_key: str | None = None  # None = keep, "" = remove
    remove_telegram: bool = False


class BatchItem(BaseModel):
    line: int | None = None
    name: str = ""
    telegram_token: str = ""


class BatchIn(BaseModel):
    dry_run: bool = False
    template_agent_id: str | None = None
    provider: str | None = None
    model: str | None = None
    api_key: str = ""
    api_base: str | None = None
    allow_from: list[str] | None = None
    exec_enabled: bool | None = None
    mem_limit: str | None = Field(default=None, pattern=r"^\d+[mg]$")
    cpus: float | None = Field(default=None, gt=0, le=4)
    description: str = ""
    name_prefix: str = Field(default="agent", pattern=r"^[a-z][a-z0-9-]{0,20}$")
    copy_persona: bool = False
    copy_memory: bool = False
    items: list[BatchItem] = Field(max_length=50)


class DuplicateIn(BaseModel):
    name: str
    telegram_token: str = ""
    api_key: str = ""
    copy_persona: bool = True
    copy_memory: bool = False


class UpgradeIn(BaseModel):
    image: str | None = None


class PersonaIn(BaseModel):
    content: str


class AlertSettingsIn(BaseModel):
    token: str | None = None  # None = keep, "" = clear
    chat_id: str | None = None
    enabled: bool | None = None


class AgentOut(BaseModel):
    id: str
    name: str
    description: str
    status: str
    status_detail: str
    image: str
    provider: str
    model: str
    api_base: str
    telegram_bot_username: str
    allow_from: list[str]
    exec_enabled: bool
    mem_limit: str
    cpus: float
    api_key_masked: str
    telegram_token_masked: str
    has_openrouter_management_key: bool = False
    telegram_enabled: bool = False
    chat_enabled: bool = False
    self_publish: bool = False
    python: bool = False
    created_at: datetime
    updated_at: datetime

    @classmethod
    def of(cls, a: Agent) -> "AgentOut":
        secrets = {s.kind: crypto.decrypt(s.value_encrypted) for s in a.secrets}
        return cls(
            id=a.id,
            name=a.name,
            description=a.description,
            status=a.status,
            status_detail=a.status_detail,
            image=a.image,
            provider=a.provider,
            model=a.model,
            api_base=a.api_base,
            telegram_bot_username=a.telegram_bot_username,
            allow_from=a.allow_from,
            exec_enabled=a.exec_enabled,
            mem_limit=a.mem_limit,
            cpus=a.cpus,
            api_key_masked=crypto.mask(secrets.get("llm_api_key", "")) if secrets.get("llm_api_key") else "",
            telegram_token_masked=crypto.mask(secrets.get("telegram_token", "")) if secrets.get("telegram_token") else "",
            has_openrouter_management_key=bool(secrets.get("openrouter_mgmt_key")),
            telegram_enabled=bool(secrets.get("telegram_token")),
            chat_enabled=bool(secrets.get("pico_token")),
            self_publish=bool(secrets.get("mcp_token")) and not secrets.get("flag_no_publish"),
            python=bool(secrets.get("mcp_token")) and bool(secrets.get("flag_python")),
            created_at=a.created_at,
            updated_at=a.updated_at,
        )


class EventOut(BaseModel):
    id: int
    agent_id: str | None
    agent_name: str
    action: str
    details: str
    created_at: datetime

    @classmethod
    def of(cls, e: Event) -> "EventOut":
        return cls.model_validate(e, from_attributes=True)
