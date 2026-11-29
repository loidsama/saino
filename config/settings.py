from __future__ import annotations

from functools import lru_cache
from pathlib import Path
from typing import Literal

from pydantic import Field, SecretStr, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


BASE_DIR = Path(__file__).resolve().parent.parent
DEFAULT_ARK_BASE_URL = "https://ark.cn-beijing.volces.com/api/v3"
DEFAULT_MODEL_NAME = "doubao-seed-2-0-pro-260215"


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=BASE_DIR / ".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    app_name: str = "Saino"
    database_path: Path = Field(default=BASE_DIR / "db" / "saino.db", alias="DATABASE_PATH")
    data_raw_dir: Path = Field(default=BASE_DIR / "data" / "raw", alias="DATA_RAW_DIR")

    # Model configuration mode:
    # - "ui" (default): credentials live strictly in process memory via the UI/API management endpoint;
    #   startup, deletion, and restart NEVER fall back to .env or OS environment variables.
    # - "env": legacy deployment mode explicitly enabled by operator; credentials come from environment/.env.
    llm_config_mode: Literal["ui", "env"] = Field(default="ui", alias="LLM_CONFIG_MODE")

    ark_api_key: SecretStr = Field(default=SecretStr(""), alias="ARK_API_KEY")
    ark_base_url: str = Field(default=DEFAULT_ARK_BASE_URL, alias="ARK_BASE_URL")
    model_name: str = Field(default=DEFAULT_MODEL_NAME, alias="MODEL_NAME")
    ark_timeout_seconds: int = Field(default=30, alias="ARK_TIMEOUT_SECONDS")
    ark_max_retries: int = Field(default=1, alias="ARK_MAX_RETRIES")

    # Optional operator token for admin endpoints (in addition to loopback/origin/header checks).
    saino_admin_token: SecretStr = Field(default=SecretStr(""), alias="SAINO_ADMIN_TOKEN")

    # MCP Streamable HTTP client configuration (independent from model credentials).
    mcp_enabled: bool = Field(default=False, alias="MCP_ENABLED")
    mcp_server_name: str = Field(default="supplemental_research", alias="MCP_SERVER_NAME")
    mcp_server_url: str = Field(default="", alias="MCP_SERVER_URL")
    mcp_allowed_tools: str = Field(default="", alias="MCP_ALLOWED_TOOLS")
    mcp_timeout_seconds: float = Field(default=8.0, alias="MCP_TIMEOUT_SECONDS")
    mcp_auth_token: SecretStr = Field(default=SecretStr(""), alias="MCP_AUTH_TOKEN")
    mcp_target_aspects: str = Field(default="", alias="MCP_TARGET_ASPECTS")

    log_level: str = Field(default="INFO", alias="LOG_LEVEL")
    api_host: str = Field(default="127.0.0.1", alias="API_HOST")
    api_port: int = Field(default=8000, alias="API_PORT")

    @field_validator("llm_config_mode", mode="before")
    @classmethod
    def _normalize_llm_mode(cls, value: object) -> str:
        text = str(value or "ui").strip().lower()
        return text if text in {"ui", "env"} else "ui"

    def parsed_mcp_allowed_tools(self) -> list[str]:
        return [item.strip() for item in (self.mcp_allowed_tools or "").split(",") if item.strip()]

    def parsed_mcp_target_aspects(self) -> list[str]:
        return [item.strip() for item in (self.mcp_target_aspects or "").split(",") if item.strip()]


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    return Settings()


def reset_settings_cache() -> None:
    get_settings.cache_clear()
    try:
        from services.credential_store import sync_credential_manager_with_settings

        sync_credential_manager_with_settings()
    except ImportError:
        pass
