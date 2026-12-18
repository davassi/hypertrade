"""Process-level eToro settings, independent from the Hyperliquid daemon."""

from pathlib import Path
from typing import Literal

from pydantic import Field, SecretStr, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from .models import Identifier


class Settings(BaseSettings):
    # No implicit loading of the Hyperliquid checkout's .env file.
    model_config = SettingsConfigDict(
        env_prefix="HYPERTRADE_ETORO_", frozen=True, hide_input_in_errors=True
    )
    mode: Literal["paper", "read_only", "demo"] = "paper"
    port: int = Field(default=6490, ge=1, le=65535)
    tokens: dict[Identifier, SecretStr] = Field(
        default_factory=dict, min_length=1, validate_default=True
    )
    api_key: SecretStr | None = None
    user_key: SecretStr | None = None
    db_path: Path | None = None
    entries_enabled: bool = True
    allow_2x: bool = False

    @property
    def database(self) -> Path:
        family = "paper" if self.mode == "paper" else "demo"
        return self.db_path or Path(f"hypertrade_etoro_{family}.db")

    @model_validator(mode="after")
    def check_configuration(self):
        if str(self.database) in {".", ":memory:"} or self.database.is_dir():
            raise ValueError("A dedicated persistent eToro database file is required")
        if self.mode != "paper" and not (self.api_key and self.user_key):
            raise ValueError("Both eToro Demo keys are required for network access")
        tokens = [secret.get_secret_value() for secret in self.tokens.values()]
        if any(len(token) < 32 for token in tokens):
            raise ValueError("Each bot token must have at least 32 characters")
        values = tokens + [
            key.get_secret_value() for key in (self.api_key, self.user_key) if key is not None
        ]
        if len(set(values)) != len(values) or any(
            not value or not value.isascii() or not value.isprintable() or " " in value
            for value in values
        ):
            raise ValueError("Use distinct non-empty printable ASCII credentials without spaces")
        return self
