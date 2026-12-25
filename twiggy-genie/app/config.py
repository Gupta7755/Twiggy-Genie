"""Settings and limits. Values come from environment variables or .env."""

from pathlib import Path

from pydantic import SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict

ROOT = Path(__file__).resolve().parent.parent
DATA_DIR = ROOT / "data" / "twiggy_genie_data" / "twiggy_genie_v1"


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=ROOT / ".env", env_file_encoding="utf-8", extra="ignore"
    )

    # Databases. SecretStr keeps passwords out of logs and error messages.
    database_url: SecretStr  # Postgres, required
    mongo_url: SecretStr = SecretStr("")  # empty = off
    mongo_db: str = "twiggy"
    redis_url: SecretStr = SecretStr("")  # empty = off

    # Web
    public_host: str = "localhost:8000"
    cookie_secure: bool = True

    # Model provider
    llm_base_url: str = ""
    llm_api_key: SecretStr = SecretStr("")
    llm_model: str = ""

    # Order rules
    second_yes_above_inr: int = 2000  # exactly 2000 passes
    confirmation_minutes: int = 10
    max_quantity: int = 20  # schema.sql enforces the same limit

    # Token lifetimes
    eval_token_days: int = 7
    agent_token_minutes: int = 15

    # Agent
    max_agent_steps: int = 8

    # Timeouts and pool size
    db_pool_size: int = 10
    db_timeout_seconds: float = 10
    trace_keep_days: int = 30


settings = Settings()
