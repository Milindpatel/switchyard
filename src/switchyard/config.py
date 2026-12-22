"""Settings, read from environment variables prefixed with SWITCHYARD_.

Lists are JSON in the environment, for example SWITCHYARD_OPENAI_MODELS='["gpt-4.1-mini"]'.
A provider is turned on by listing the models it should serve.
"""

from pydantic import Field, SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="SWITCHYARD_", extra="ignore")

    request_timeout_s: float = Field(default=120.0, gt=0)

    # Traces go over OTLP/HTTP here, e.g. http://jaeger:4318. Unset turns tracing off.
    otlp_endpoint: str | None = None
    # Distinct team names kept as a metrics label; the rest are counted as "other".
    metrics_max_teams: int = Field(default=200, ge=1)

    # Aliases such as "fast" or "smart", each an ordered list of provider/model targets (TOML).
    routes_file: str | None = None
    # Tries on one target before moving to the next (2 = one retry), and in all for a request.
    retry_attempts_per_target: int = Field(default=2, ge=1)
    retry_max_attempts: int = Field(default=4, ge=1)
    retry_backoff_ms: int = Field(default=100, ge=0)
    # A stream that hasn't sent its first event by then is abandoned and tried elsewhere.
    first_byte_timeout_s: float = Field(default=30.0, gt=0)
    # Failures in a row that open a provider's circuit, and how long it stays open.
    breaker_failure_threshold: int = Field(default=5, ge=1)
    breaker_open_s: float = Field(default=30.0, gt=0)

    # Every /v1 call needs a gateway key. Turn off only for local experiments.
    require_keys: bool = True
    database_url: str = "sqlite:///./switchyard.db"
    database_pool_size: int = Field(default=20, ge=1)
    # How long the gateway remembers who a key belongs to. A busy key then costs one database
    # lookup per period, not one per request; revoking a key, or changing a team's limits or
    # budget, takes up to this long to apply. 0 looks every key up on every request.
    key_cache_s: float = Field(default=5.0, ge=0)

    # Rate limits live in Redis. Redis is only contacted for a team or key that has a limit.
    redis_url: str | None = "redis://localhost:6379/0"
    # If Redis is down: true lets requests through (and logs it), false refuses them with 503.
    rate_limit_fail_open: bool = True
    # Connections to Redis per gateway process. A burst waits for one, up to the timeout.
    redis_max_connections: int = Field(default=100, ge=1)
    redis_timeout_s: float = Field(default=1.0, gt=0)
    redis_pool_timeout_s: float = Field(default=10.0, gt=0)

    # USD per million tokens for each model (TOML). Unset uses the bundled file, which prices
    # only the offline models.
    prices_file: str | None = None
    # Output reserved against a budget when a call sets no max_tokens.
    budget_default_output_tokens: int = Field(default=1024, ge=1)

    # Offline provider, on by default. Set SWITCHYARD_FAKE_MODELS='[]' to turn it off.
    fake_models: list[str] = Field(default_factory=lambda: ["fake-small", "fake-large"])
    fake_latency_ms: int = Field(default=0, ge=0)
    # 0 never fails. N > 0 makes every Nth call fail with a 503, so failures are repeatable.
    fake_fail_every: int = Field(default=0, ge=0)
    # 0 never fails. N > 0 breaks every streamed answer after N chunks.
    fake_fail_after_chunks: int = Field(default=0, ge=0)
    # A script of faults for the next calls, e.g. '["timeout","500","ok","midstream"]'.
    fake_faults: list[str] = Field(default_factory=list)

    openai_api_key: SecretStr | None = None
    openai_base_url: str = "https://api.openai.com/v1"
    openai_models: list[str] = Field(default_factory=list)

    anthropic_api_key: SecretStr | None = None
    anthropic_base_url: str = "https://api.anthropic.com"
    anthropic_models: list[str] = Field(default_factory=list)
    # Anthropic requires max_tokens; OpenAI-format callers often leave it out.
    anthropic_default_max_tokens: int = Field(default=4096, ge=1)

    # Ollama's OpenAI-compatible endpoint. Needs no key.
    ollama_base_url: str = "http://localhost:11434/v1"
    ollama_models: list[str] = Field(default_factory=list)
