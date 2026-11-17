import uuid
from datetime import datetime, timezone

from sqlalchemy import JSON, Boolean, DateTime, Float, ForeignKey, Index, Integer, String, Text, TypeDecorator, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column, relationship

from .db import Base


def _now() -> datetime:
    return datetime.now(timezone.utc)


class UTCDateTime(TypeDecorator):
    """Times are stored in UTC. SQLite drops the zone, so values come back
    "naive" and the API would send them without a zone; browsers then read
    them as local time (two hours off in Israel). Always return UTC-aware."""

    impl = DateTime(timezone=True)
    cache_ok = True

    def process_bind_param(self, value, dialect):
        if value is not None and value.tzinfo is not None:
            value = value.astimezone(timezone.utc)
        return value

    def process_result_value(self, value, dialect):
        if value is not None and value.tzinfo is None:
            value = value.replace(tzinfo=timezone.utc)
        return value


class AgentStatus:
    CREATING = "creating"
    RUNNING = "running"
    STARTING = "starting"
    STOPPED = "stopped"
    ERROR = "error"
    DELETING = "deleting"


class Agent(Base):
    __tablename__ = "agents"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=lambda: str(uuid.uuid4()))
    name: Mapped[str] = mapped_column(String(64), unique=True)
    description: Mapped[str] = mapped_column(Text, default="")
    status: Mapped[str] = mapped_column(String(16), default=AgentStatus.CREATING)
    status_detail: Mapped[str] = mapped_column(Text, default="")

    image: Mapped[str] = mapped_column(String(255))
    container_id: Mapped[str | None] = mapped_column(String(80), nullable=True)
    volume_name: Mapped[str] = mapped_column(String(128))

    provider: Mapped[str] = mapped_column(String(32))
    model: Mapped[str] = mapped_column(String(128))
    api_base: Mapped[str] = mapped_column(String(255), default="")

    telegram_bot_username: Mapped[str] = mapped_column(String(64), default="")
    telegram_token_hash: Mapped[str] = mapped_column(String(64), unique=True)
    allow_from: Mapped[list] = mapped_column(JSON, default=list)

    exec_enabled: Mapped[bool] = mapped_column(Boolean, default=False)
    mem_limit: Mapped[str] = mapped_column(String(16))
    cpus: Mapped[float] = mapped_column(Float)

    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=_now)
    updated_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=_now, onupdate=_now)

    secrets: Mapped[list["AgentSecret"]] = relationship(
        back_populates="agent", cascade="all, delete-orphan", lazy="selectin"
    )


class AgentSecret(Base):
    __tablename__ = "agent_secrets"

    agent_id: Mapped[str] = mapped_column(ForeignKey("agents.id", ondelete="CASCADE"), primary_key=True)
    kind: Mapped[str] = mapped_column(String(32), primary_key=True)  # llm_api_key | telegram_token
    value_encrypted: Mapped[str] = mapped_column(Text)

    agent: Mapped[Agent] = relationship(back_populates="secrets")


class Event(Base):
    """Audit log. Not tied by FK so entries survive agent deletion."""

    __tablename__ = "events"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    agent_id: Mapped[str | None] = mapped_column(String(36), nullable=True, index=True)
    agent_name: Mapped[str] = mapped_column(String(64), default="")
    action: Mapped[str] = mapped_column(String(32))
    details: Mapped[str] = mapped_column(Text, default="")
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=_now)


class AppSetting(Base):
    """Small key/value store for settings edited from the UI (e.g. alerts)."""

    __tablename__ = "app_settings"

    key: Mapped[str] = mapped_column(String(64), primary_key=True)
    value: Mapped[str] = mapped_column(Text, default="")


class ChatMessage(Base):
    """Web chat transcript, recorded by the manager as it relays the pico channel
    (so history survives page reloads and devices, and replies that arrive while
    the browser is away are kept)."""

    __tablename__ = "chat_messages"
    __table_args__ = (
        UniqueConstraint("agent_id", "message_id", name="uq_chat_agent_msg"),
        # Opening a conversation reads its newest messages.
        Index("ix_chat_agent_session_id", "agent_id", "session_id", "id"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    agent_id: Mapped[str] = mapped_column(String(36), index=True)
    session_id: Mapped[str] = mapped_column(String(64), index=True)
    message_id: Mapped[str] = mapped_column(String(64))
    role: Mapped[str] = mapped_column(String(8))  # user | agent | system
    kind: Mapped[str] = mapped_column(String(16), default="")  # "" | thought | tool_calls | error
    content: Mapped[str] = mapped_column(Text, default="")
    attachments: Mapped[list] = mapped_column(JSON, default=list)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=_now)
    updated_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=_now, onupdate=_now)


class PublishedSite(Base):
    """An agent's website on Netlify (one Netlify site per agent)."""

    __tablename__ = "published_sites"

    agent_id: Mapped[str] = mapped_column(ForeignKey("agents.id", ondelete="CASCADE"), primary_key=True)
    netlify_site_id: Mapped[str] = mapped_column(String(64))
    site_name: Mapped[str] = mapped_column(String(64))
    url: Mapped[str] = mapped_column(String(255))
    admin_url: Mapped[str] = mapped_column(String(255), default="")
    last_deploy_id: Mapped[str] = mapped_column(String(64), default="")
    files: Mapped[int] = mapped_column(Integer, default=0)
    bytes: Mapped[int] = mapped_column(Integer, default=0)
    published_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=_now)


class UserStatus:
    PENDING = "pending"
    APPROVED = "approved"
    DISABLED = "disabled"


class User(Base):
    """End users of the public portal: they sign up with email + password, the
    admin approves them and assigns one agent; they only get its chat."""

    __tablename__ = "users"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=lambda: str(uuid.uuid4()))
    email: Mapped[str] = mapped_column(String(254), unique=True, index=True)
    name: Mapped[str] = mapped_column(String(100), default="")
    password_hash: Mapped[str] = mapped_column(String(255))
    status: Mapped[str] = mapped_column(String(16), default=UserStatus.PENDING)
    # One user per agent: unique; cleared if the agent is deleted.
    agent_id: Mapped[str | None] = mapped_column(
        ForeignKey("agents.id", ondelete="SET NULL"), unique=True, nullable=True
    )
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=_now)
    approved_at: Mapped[datetime | None] = mapped_column(UTCDateTime(), nullable=True)
    last_login_at: Mapped[datetime | None] = mapped_column(UTCDateTime(), nullable=True)


class ChatSessionMeta(Base):
    """Per-conversation settings; for now a title the user chose (otherwise the
    first message is the title)."""

    __tablename__ = "chat_sessions"

    agent_id: Mapped[str] = mapped_column(ForeignKey("agents.id", ondelete="CASCADE"), primary_key=True)
    session_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    title: Mapped[str] = mapped_column(String(120), default="")


class PushSubscription(Base):
    """A browser/phone that asked to be notified when an agent answers.
    owner is "admin" or "user:<user id>"."""

    __tablename__ = "push_subscriptions"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    owner: Mapped[str] = mapped_column(String(48), index=True)
    endpoint: Mapped[str] = mapped_column(String(1024), unique=True)
    p256dh: Mapped[str] = mapped_column(String(128))
    auth: Mapped[str] = mapped_column(String(64))
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=_now)


class AgentOwner(Base):
    """Which portal user an agent belongs to. A user can have several agents;
    an agent has at most one user. (Replaces users.agent_id, which allowed one.)"""

    __tablename__ = "agent_owners"

    agent_id: Mapped[str] = mapped_column(ForeignKey("agents.id", ondelete="CASCADE"), primary_key=True)
    user_id: Mapped[str] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)


class Invite(Base):
    """A sign-up link that approves the new user and creates their agent with
    settings chosen in advance. Usable for `max_agents` sign-ups, until
    `expires_at`; after that the portal falls back to a normal sign-up."""

    __tablename__ = "invites"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=lambda: str(uuid.uuid4()))
    token: Mapped[str] = mapped_column(String(64), unique=True, index=True)
    label: Mapped[str] = mapped_column(String(100), default="")
    max_agents: Mapped[int] = mapped_column(Integer, default=1)
    used: Mapped[int] = mapped_column(Integer, default=0)
    expires_at: Mapped[datetime | None] = mapped_column(UTCDateTime(), nullable=True)
    disabled: Mapped[bool] = mapped_column(Boolean, default=False)
    # provider, model, api_base, mem_limit, cpus, exec_enabled, self_publish,
    # name_prefix, welcome, starters
    settings: Mapped[dict] = mapped_column(JSON, default=dict)
    api_key_encrypted: Mapped[str] = mapped_column(Text, default="")
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=_now)


class AssistantMessage(Base):
    """The admin's conversation with the manager assistant (in the admin app).
    `action` holds a change the assistant asked to make, waiting for the
    admin's confirmation: {id, tool, args, summary, status, result}."""

    __tablename__ = "assistant_messages"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    role: Mapped[str] = mapped_column(String(16))  # user | assistant | tool
    content: Mapped[str] = mapped_column(Text, default="")
    tool_calls: Mapped[list | None] = mapped_column(JSON, nullable=True)
    tool_call_id: Mapped[str] = mapped_column(String(80), default="")
    action: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=_now)
