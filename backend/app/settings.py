from functools import lru_cache

from pydantic import field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    # Admin login. Generate the hash with: python -m app.hash_password
    admin_username: str = "admin"
    admin_password_hash: str

    # Signs the session cookie.
    session_secret: str
    # Fernet key that encrypts agent secrets at rest.
    # Generate with: python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"
    secrets_key: str

    database_url: str = "sqlite:///./data/agent-manager.db"
    secure_cookies: bool = True
    session_max_age: int = 60 * 60 * 12

    # Agent containers
    picoclaw_image: str = "ghcr.io/sipeed/picoclaw:v0.3.1"
    agent_network: str = "picoclaw-agents"
    # Internal network (no internet) the manager uses to reach each agent's chat port.
    chat_network: str = "picoclaw-chat"
    # Where files the agents send in chat are kept (PicoClaw deletes its copy after ~30 min).
    chat_files_dir: str = "./data/chat-files"
    chat_upload_max_mb: int = 25
    max_agents: int = 15
    agent_mem_limit: str = "128m"
    agent_cpus: float = 0.5
    agent_pids_limit: int = 256
    agent_start_timeout: int = 45
    # The agents' clock (the time they see, reminders, scheduled tasks). A
    # region name, so summer/winter time switch by themselves.
    agent_timezone: str = "Asia/Jerusalem"
    # Most tool calls an agent may make while answering one message.
    agent_max_tool_iterations: int = 200
    # How many conversations an agent answers at the same time (PicoClaw: 1).
    agent_max_parallel_turns: int = 3

    # Telegram bot token validation via getMe
    telegram_api_base: str = "https://api.telegram.org"
    validate_telegram: bool = True

    # Serve the whole site under a sub-path, e.g. "/manager". Empty = site root.
    base_path: str = ""

    # Backups (encrypted with SECRETS_KEY). In Docker this lives in the app-data volume.
    backup_dir: str = "./data/backups"
    backups_enabled: bool = True
    backup_hour_utc: int = 3
    backup_keep: int = 14
    backup_max_upload_mb: int = 2048

    # OpenRouter balance skill for agents that use OpenRouter
    openrouter_api_base: str = "https://openrouter.ai/api/v1"
    balance_interval: int = 300

    # MCP tools the manager offers its agents (reached over the chat network).
    agent_mcp_url: str = "http://agent-manager:8000/internal/mcp"

    # Public user portal (app.portal_main, its own port)
    portal_base_path: str = ""
    portal_title: str = "Chat"

    # Python for agents: each run in a throw-away container that sees only the
    # agent's workspace (not its keys). The image is built on first use.
    sandbox_image: str = ""  # a prebuilt image to use instead of building one
    sandbox_base_image: str = "python:3.12-slim"
    sandbox_ca_file: str = ""  # extra CA certificate for pip behind a TLS-inspecting proxy
    sandbox_memory: str = "512m"
    sandbox_cpus: float = 1.0
    sandbox_timeout: int = 60
    sandbox_max_timeout: int = 300
    sandbox_network: bool = True  # internet for the code (downloads, APIs)

    # Voice messages in chat: transcribed with Groq's Whisper (key set in Settings).
    groq_api_base: str = "https://api.groq.com/openai/v1"
    transcribe_model: str = "whisper-large-v3"
    voice_max_mb: int = 20

    # Web Push (notifications when an agent answers). The keys are generated
    # once and kept in the database. Push services want a contact address.
    push_contact: str = "mailto:admin@example.com"
    # Only these push services are ever contacted (a browser supplies the URL).
    push_hosts: str = "fcm.googleapis.com,updates.push.services.mozilla.com,web.push.apple.com,*.push.apple.com,*.notify.windows.com"

    # Publishing agent websites to Netlify
    netlify_api_base: str = "https://api.netlify.com/api/v1"
    site_max_mb: int = 100
    site_max_files: int = 5000
    site_verify: bool = True  # after publishing, check the home page is served as HTML

    reconcile_interval: int = 30
    frontend_dist: str = "../frontend/dist"

    @field_validator("agent_timezone")
    @classmethod
    def _tz(cls, v: str) -> str:
        from zoneinfo import ZoneInfo

        v = v.strip() or "UTC"
        try:
            ZoneInfo(v)
        except Exception:  # noqa: BLE001
            raise ValueError(f"Unknown time zone {v!r}; use a name like Asia/Jerusalem") from None
        return v

    @field_validator("base_path", "portal_base_path")
    @classmethod
    def _norm_base(cls, v: str) -> str:
        v = v.strip().strip("/")
        if v and not all(c.isalnum() or c in "-_/" for c in v):
            raise ValueError("BASE_PATH may only contain letters, digits, '-', '_' and '/'")
        return f"/{v}" if v else ""


@lru_cache
def get_settings() -> Settings:
    return Settings()
