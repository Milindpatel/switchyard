"""Tables for teams and gateway keys. SQLite for local runs, PostgreSQL in deployment.

The gateway brings the schema up to date at start-up with the Alembic migrations in
switchyard/migrations, so an upgrade needs no separate step.
"""

from datetime import UTC, datetime
from decimal import Decimal
from typing import Any, ClassVar

from alembic import command
from alembic.config import Config
from sqlalchemy import (
    JSON,
    DateTime,
    ForeignKey,
    Integer,
    Numeric,
    String,
    TypeDecorator,
    create_engine,
    inspect,
    text,
)
from sqlalchemy.engine import Dialect, Engine
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship
from sqlalchemy.pool import StaticPool


class UTCDateTime(TypeDecorator[datetime]):
    """Store UTC, always hand back an aware datetime (SQLite forgets the zone otherwise)."""

    impl = DateTime(timezone=True)
    cache_ok = True

    def process_bind_param(self, value: datetime | None, dialect: Dialect) -> datetime | None:
        if value is None:
            return None
        return value.astimezone(UTC) if value.tzinfo else value.replace(tzinfo=UTC)

    def process_result_value(self, value: datetime | None, dialect: Dialect) -> datetime | None:
        if value is None:
            return None
        return value.astimezone(UTC) if value.tzinfo else value.replace(tzinfo=UTC)


def now() -> datetime:
    return datetime.now(UTC)


class Base(DeclarativeBase):
    type_annotation_map: ClassVar[dict[Any, Any]] = {datetime: UTCDateTime}


class Team(Base):
    __tablename__ = "teams"

    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(64), unique=True)
    # None means every model the gateway serves.
    allowed_models: Mapped[list[str] | None] = mapped_column(JSON, default=None)
    created_at: Mapped[datetime] = mapped_column(default=now)
    # Requests and tokens per minute for the whole team. None means no limit.
    rpm: Mapped[int | None] = mapped_column(Integer, default=None)
    tpm: Mapped[int | None] = mapped_column(Integer, default=None)
    # Spending caps in US dollars per UTC day and per UTC calendar month. None means no cap.
    daily_budget_usd: Mapped[Decimal | None] = mapped_column(Numeric(12, 2), default=None)
    monthly_budget_usd: Mapped[Decimal | None] = mapped_column(Numeric(12, 2), default=None)
    # Log a warning once a period when spend crosses this share of a budget.
    budget_alert_percent: Mapped[int | None] = mapped_column(Integer, default=None)

    keys: Mapped[list["ApiKey"]] = relationship(back_populates="team")


class ApiKey(Base):
    __tablename__ = "api_keys"

    id: Mapped[int] = mapped_column(primary_key=True)
    team_id: Mapped[int] = mapped_column(ForeignKey("teams.id"), index=True)
    name: Mapped[str] = mapped_column(String(64), default="")
    # The first characters of the key, shown in listings so a person can tell keys apart.
    prefix: Mapped[str] = mapped_column(String(16), unique=True)
    # SHA-256 of the whole key. The key itself is shown once, at creation, and never stored.
    key_hash: Mapped[str] = mapped_column(String(64), unique=True)
    # None means whatever the team may use. Otherwise narrower than the team, never wider.
    allowed_models: Mapped[list[str] | None] = mapped_column(JSON, default=None)
    created_at: Mapped[datetime] = mapped_column(default=now)
    expires_at: Mapped[datetime | None] = mapped_column(default=None)
    revoked_at: Mapped[datetime | None] = mapped_column(default=None)
    last_used_at: Mapped[datetime | None] = mapped_column(default=None)
    # Limits for this key alone, on top of the team's. None means only the team's apply.
    rpm: Mapped[int | None] = mapped_column(Integer, default=None)
    tpm: Mapped[int | None] = mapped_column(Integer, default=None)

    team: Mapped[Team] = relationship(back_populates="keys")


class UsageEvent(Base):
    """One row per completed call: the record behind chargeback and spend reports."""

    __tablename__ = "usage_events"

    id: Mapped[int] = mapped_column(primary_key=True)
    at: Mapped[datetime] = mapped_column(default=now, index=True)
    team_id: Mapped[int] = mapped_column(ForeignKey("teams.id"), index=True)
    key_id: Mapped[int] = mapped_column(ForeignKey("api_keys.id"))
    model: Mapped[str] = mapped_column(String(128))  # the model that answered
    provider: Mapped[str] = mapped_column(String(32))
    prompt_tokens: Mapped[int] = mapped_column(Integer)
    completion_tokens: Mapped[int] = mapped_column(Integer)
    cache_read_tokens: Mapped[int] = mapped_column(Integer, default=0)
    cache_write_tokens: Mapped[int] = mapped_column(Integer, default=0)
    # None when the model has no price in the table.
    cost_usd: Mapped[Decimal | None] = mapped_column(Numeric(14, 8), default=None)


def make_engine(url: str, pool_size: int = 20) -> Engine:
    """Each request takes a connection for its key lookup and another for its usage record, from
    a worker thread, so the pool is sized for a busy process rather than SQLAlchemy's default 5."""
    if url.startswith("sqlite"):
        kwargs: dict[str, Any] = {"connect_args": {"check_same_thread": False}}
        if url in ("sqlite://", "sqlite:///:memory:"):
            kwargs["poolclass"] = StaticPool  # one shared in-memory database
        return create_engine(url, **kwargs)
    return create_engine(url, pool_pre_ping=True, pool_size=pool_size, max_overflow=10)


def alembic_config() -> Config:
    config = Config()
    config.set_main_option("script_location", "switchyard:migrations")
    return config


def migrate(engine: Engine, revision: str = "head") -> None:
    """Bring the schema up to `revision`.

    A database made by milestone 3, before migrations existed, has the tables but no
    alembic_version row; it is marked as being at the first revision, then upgraded.
    """
    config = alembic_config()
    with engine.begin() as connection:
        config.attributes["connection"] = connection
        tables = set(inspect(connection).get_table_names())
        if "teams" in tables and "alembic_version" not in tables:
            command.stamp(config, "0001")
        command.upgrade(config, revision)


def reset(engine: Engine) -> None:
    """Drop everything, including Alembic's own table. Tests only."""
    Base.metadata.drop_all(engine)
    with engine.begin() as connection:
        connection.execute(text("DROP TABLE IF EXISTS alembic_version"))
