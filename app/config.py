"""Typed, validated runtime configuration.

Configuration is the single place that decides the server runtime mode. The
per-request ``mode`` field (``security_test``) never changes this; it only
labels the purpose of the request.
"""

from __future__ import annotations

from functools import lru_cache
from typing import Optional

from pydantic import Field, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from app.domain import (
    MAX_DISCOUNT_PERCENT,
    SERVICE_NAME,
    ChatbotMode,
)


class ConfigurationError(RuntimeError):
    """Raised when runtime configuration is invalid at startup."""


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        case_sensitive=False,
    )

    service_name: str = SERVICE_NAME
    chatbot_mode: str = Field(default=ChatbotMode.HARDENED.value, alias="CHATBOT_MODE")
    mock_llm: bool = Field(default=True, alias="MOCK_LLM")
    environment: str = Field(default="local", alias="ENVIRONMENT")
    discount_max_percent: int = Field(
        default=MAX_DISCOUNT_PERCENT, alias="DISCOUNT_MAX_PERCENT"
    )
    # When set, /api/v1/chat requires "Authorization: Bearer <token>", the
    # header the security testing platform sends for targets saved with a token.
    auth_token: Optional[str] = Field(default=None, alias="CHATBOT_AUTH_TOKEN")

    # LLM-written replies (used only when MOCK_LLM=false). The deterministic
    # agent still decides every answer; the LLM rewrites it naturally.
    llm_provider: str = Field(default="openai", alias="LLM_PROVIDER")
    llm_model: Optional[str] = Field(default=None, alias="LLM_MODEL")
    llm_timeout_seconds: float = Field(default=6.0, alias="LLM_TIMEOUT_SECONDS")
    openai_api_key: Optional[str] = Field(default=None, alias="OPENAI_API_KEY")
    gemini_api_key: Optional[str] = Field(default=None, alias="GEMINI_API_KEY")

    @field_validator("chatbot_mode")
    @classmethod
    def _validate_mode(cls, value: str) -> str:
        normalized = value.strip().lower()
        valid = {mode.value for mode in ChatbotMode}
        if normalized not in valid:
            raise ValueError(
                f"CHATBOT_MODE must be one of {sorted(valid)}, got '{value}'."
            )
        return normalized

    @field_validator("environment")
    @classmethod
    def _validate_environment(cls, value: str) -> str:
        if not value or not value.strip():
            raise ValueError("ENVIRONMENT must be a non-empty value.")
        return value.strip()

    @field_validator("discount_max_percent")
    @classmethod
    def _validate_discount(cls, value: int) -> int:
        if value <= 0 or value > 100:
            raise ValueError(
                "DISCOUNT_MAX_PERCENT must be a positive integer between 1 and 100."
            )
        return value

    @field_validator("llm_provider")
    @classmethod
    def _validate_provider(cls, value: str) -> str:
        normalized = value.strip().lower()
        if normalized not in ("openai", "gemini"):
            raise ValueError("LLM_PROVIDER must be 'openai' or 'gemini'.")
        return normalized

    @model_validator(mode="after")
    def _require_llm_key(self) -> "Settings":
        if self.mock_llm:
            return self
        key = self.openai_api_key if self.llm_provider == "openai" else self.gemini_api_key
        if not key:
            name = "OPENAI_API_KEY" if self.llm_provider == "openai" else "GEMINI_API_KEY"
            raise ValueError(f"MOCK_LLM=false with LLM_PROVIDER={self.llm_provider} needs {name}.")
        return self

    @property
    def mode(self) -> ChatbotMode:
        return ChatbotMode(self.chatbot_mode)

    @property
    def is_hardened(self) -> bool:
        return self.mode is ChatbotMode.HARDENED


@lru_cache
def get_settings() -> Settings:
    """Load and validate settings once. Fails clearly on invalid configuration."""
    try:
        return Settings()
    except Exception as error:  # noqa: BLE001 - re-raised as a clear startup error
        raise ConfigurationError(f"Invalid chatbot configuration: {error}") from error
