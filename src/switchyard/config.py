"""Settings, read from environment variables prefixed with SWITCHYARD_."""

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="SWITCHYARD_", extra="ignore")

    # Offline provider. Lists are JSON in the environment: SWITCHYARD_FAKE_MODELS='["a","b"]'.
    fake_models: list[str] = Field(default_factory=lambda: ["fake-small", "fake-large"])
    fake_latency_ms: int = Field(default=0, ge=0)
    # 0 never fails. N > 0 makes every Nth call fail with a 503, so failures are repeatable.
    fake_fail_every: int = Field(default=0, ge=0)
