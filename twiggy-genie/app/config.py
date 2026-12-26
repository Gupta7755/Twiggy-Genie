"""Settings and limits. Values come from environment variables or .env."""

from pathlib import Path

from pydantic import AliasChoices, Field, SecretStr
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
    # Render sets RENDER_EXTERNAL_HOSTNAME itself, so PUBLIC_HOST can be left out there.
    public_host: str = Field(
        "localhost:8000", validation_alias=AliasChoices("PUBLIC_HOST", "RENDER_EXTERNAL_HOSTNAME")
    )
    cookie_secure: bool = True

    # Model provider
    llm_base_url: str = ""
    llm_api_key: SecretStr = SecretStr("")
    llm_model: str = ""

    # Order rules
    second_yes_above_inr: int = 2000  # exactly 2000 passes
    confirmation_minutes: int = 10
    max_quantity: int = 20  # schema.sql enforces the same limit
    travel_speed_kmh: float = Field(20, gt=0)  # our assumption: the dataset gives no speed

    # Order simulator. 1 = real time; 15 delivers a 30-minute order in 2 minutes.
    simulator_speed: float = Field(1, gt=0)
    simulator_seconds: float = Field(3, gt=0)  # time between checks

    # Requests allowed per minute
    login_per_minute: int = 10
    chat_per_minute: int = 20

    # Test users allowed per minute, from one address and from everyone together.
    # An address can be faked with X-Forwarded-For; the total cannot be avoided.
    eval_tokens_per_minute: int = 120
    eval_tokens_per_minute_total: int = 600

    # Token lifetimes
    eval_token_days: int = 7
    agent_token_minutes: int = 15
    session_days: int = 30

    # Agent
    max_agent_steps: int = 8
    history_turns: int = 6  # earlier turns the model can see
    llm_timeout_seconds: float = 45

    # Timeouts and pool size
    db_pool_size: int = 10
    db_timeout_seconds: float = 10
    trace_keep_days: int = 30


settings = Settings()
