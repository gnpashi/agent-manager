"""Builds the PicoClaw config.json for an agent.

Targets PicoClaw config schema version 3 (PicoClaw v0.3.x). PicoClaw overlays
this file on top of its built-in defaults, so only the fields we care about are
written. Secrets are written inline, which v3 accepts (see upstream
config/config.example.json). The file lives only in the agent's own volume.
"""

import json
from dataclasses import dataclass, field

CONFIG_VERSION = 3
GATEWAY_PORT = 18790
MODEL_ALIAS = "default"

# Protocols PicoClaw accepts as the "<protocol>/" model prefix (subset we expose).
PROVIDERS: dict[str, dict] = {
    "deepseek": {"label": "DeepSeek", "default_model": "deepseek-chat"},
    "openai": {"label": "OpenAI", "default_model": "gpt-5.4"},
    "anthropic": {"label": "Anthropic", "default_model": "claude-sonnet-4.6"},
    "openrouter": {"label": "OpenRouter", "default_model": "openai/gpt-5.4"},
    "gemini": {"label": "Google Gemini", "default_model": "gemini-2.5-flash"},
    "groq": {"label": "Groq", "default_model": "llama-3.3-70b-versatile"},
    "mistral": {"label": "Mistral", "default_model": "mistral-large-latest"},
    "ollama": {"label": "Ollama (self-hosted)", "default_model": "llama3.2"},
}


@dataclass
class AgentConfigInput:
    provider: str
    model: str
    api_key: str
    telegram_token: str  # "" = no Telegram bot (web chat only)
    allow_from: list[str]
    api_base: str = ""
    exec_enabled: bool = False
    pico_token: str = ""  # enables the built-in "pico" WebSocket channel used by the web chat
    mcp_url: str = ""  # Agent Manager's MCP server (publish_website tool); "" = off
    mcp_token: str = ""
    max_tool_iterations: int = 200
    max_parallel_turns: int = 3
    extra_tools: dict = field(default_factory=dict)


def normalize_allow_entry(value: str) -> str:
    """PicoClaw matches a bare value against the numeric Telegram user ID and an
    "@name" value against the username, so usernames must keep their "@"."""
    v = str(value).strip()
    if not v or v == "*" or v.startswith("@") or v.lstrip("-").isdigit() or ":" in v or "|" in v:
        return v
    return "@" + v


def build_config(cfg: AgentConfigInput) -> dict:
    if cfg.provider not in PROVIDERS:
        raise ValueError(f"Unsupported provider: {cfg.provider}")

    model_entry: dict = {
        "model_name": MODEL_ALIAS,
        "model": f"{cfg.provider}/{cfg.model}",
        "api_keys": [cfg.api_key] if cfg.api_key else [],
    }
    if cfg.api_base:
        model_entry["api_base"] = cfg.api_base

    tools: dict = {"exec": {"enabled": cfg.exec_enabled}, **cfg.extra_tools}
    if cfg.mcp_url and cfg.mcp_token:
        tools["mcp"] = {
            "enabled": True,
            "servers": {
                "agent-manager": {
                    "enabled": True,
                    "type": "http",  # streamable HTTP, request/response (no standalone SSE)
                    "url": cfg.mcp_url,
                    "headers": {"Authorization": f"Bearer {cfg.mcp_token}"},
                }
            },
        }

    channels: dict = {}
    if cfg.telegram_token:
        channels["telegram"] = {
            "enabled": True,
            "type": "telegram",
            "allow_from": [e for e in (normalize_allow_entry(x) for x in cfg.allow_from) if e],
            "settings": {
                "token": cfg.telegram_token,
                "streaming": {"enabled": True},
            },
        }
    if cfg.pico_token:
        # Reached only by the manager over the internal chat network, with this token.
        channels["pico"] = {
            "enabled": True,
            "type": "pico",
            "allow_from": ["*"],
            "settings": {
                "token": cfg.pico_token,
                "allow_token_query": False,
                "allow_origins": [],
                "streaming": {"enabled": True},
                "ping_interval": 30,
                "read_timeout": 90,
                "max_connections": 20,
            },
        }

    return {
        "version": CONFIG_VERSION,
        "agents": {
            "defaults": {
                "workspace": "~/.picoclaw/workspace",
                "restrict_to_workspace": True,
                "model_name": MODEL_ALIAS,
                "max_tool_iterations": cfg.max_tool_iterations,
                "max_parallel_turns": cfg.max_parallel_turns,
            }
        },
        "model_list": [model_entry],
        "channel_list": channels,
        "tools": tools,
        "gateway": {
            "host": "0.0.0.0",
            "port": GATEWAY_PORT,
            "hot_reload": False,
            # Warnings and errors only: at "info" PicoClaw logs parts of answers
            # and tool calls, and the admin must not see conversations.
            "log_level": "warn",
        },
    }


def render_config(cfg: AgentConfigInput) -> bytes:
    return json.dumps(build_config(cfg), indent=2).encode()
