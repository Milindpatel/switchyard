"""Teams and gateway keys: create, list, revoke, and check a key on each request.

Callers never hold a provider key. They hold a gateway key that maps to a team, and the team
and the key decide which models they may use. Rate limits and budgets (milestones 4 and 5)
hang off the same team.
"""

import hashlib
import secrets
from collections import defaultdict
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from decimal import Decimal

from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, joinedload, sessionmaker

from switchyard.db import ApiKey, Team, UsageEvent, make_engine, migrate, now

KEY_PREFIX = "sy-"
VISIBLE_CHARS = 8  # after "sy-": enough to tell keys apart, far too few to guess the rest
LAST_USED_RESOLUTION = timedelta(minutes=1)  # don't write to the database on every request


def hash_key(raw: str) -> str:
    # A plain SHA-256 is right here: the key is 256 random bits, so there is nothing for a
    # slow password hash to protect against, and every request pays for the lookup.
    return hashlib.sha256(raw.encode()).hexdigest()


def new_key() -> str:
    return KEY_PREFIX + secrets.token_urlsafe(32)


def visible_prefix(raw: str) -> str:
    return raw[: len(KEY_PREFIX) + VISIBLE_CHARS]


def narrow(team: list[str] | None, key: list[str] | None) -> frozenset[str] | None:
    """The models a key may use: the team's list, cut down by the key's own list."""
    if team is None and key is None:
        return None
    if team is None:
        return frozenset(key or ())
    if key is None:
        return frozenset(team)
    return frozenset(team) & frozenset(key)


@dataclass(frozen=True)
class Caller:
    team_id: int
    team: str
    key_id: int
    key_prefix: str
    allowed_models: frozenset[str] | None
    # Per-minute limits. None means no limit at that level.
    team_rpm: int | None = None
    team_tpm: int | None = None
    key_rpm: int | None = None
    key_tpm: int | None = None
    # Team spending caps in US dollars; None means no cap.
    daily_budget: Decimal | None = None
    monthly_budget: Decimal | None = None
    budget_alert_percent: int | None = None
    expires_at: datetime | None = None

    def may_use(self, model: str) -> bool:
        return self.allowed_models is None or model in self.allowed_models


class NotFound(LookupError):
    pass


class KeyStore:
    def __init__(self, database_url: str, pool_size: int = 20) -> None:
        self.engine = make_engine(database_url, pool_size)
        migrate(self.engine)
        self._session = sessionmaker(self.engine, expire_on_commit=False)

    def session(self) -> Session:
        return self._session()

    # ---- teams ---------------------------------------------------------------------------

    def create_team(
        self,
        name: str,
        models: list[str] | None = None,
        *,
        rpm: int | None = None,
        tpm: int | None = None,
    ) -> Team:
        team = Team(name=name, allowed_models=models, rpm=rpm, tpm=tpm)
        with self.session() as s:
            s.add(team)
            try:
                s.commit()
            except IntegrityError:
                raise ValueError(f"a team named {name!r} already exists") from None
        return team

    def set_team_models(self, name: str, models: list[str] | None) -> Team:
        with self.session() as s:
            team = self._team(s, name)
            team.allowed_models = models
            s.commit()
            return team

    def set_team_limits(self, name: str, *, rpm: int | None, tpm: int | None) -> Team:
        """Set both limits exactly; None removes a limit."""
        with self.session() as s:
            team = self._team(s, name)
            team.rpm, team.tpm = rpm, tpm
            s.commit()
            return team

    def set_team_budget(
        self,
        name: str,
        *,
        daily: Decimal | None,
        monthly: Decimal | None,
        alert_percent: int | None,
    ) -> Team:
        """Set all three exactly; None removes a cap or the alert."""
        with self.session() as s:
            team = self._team(s, name)
            team.daily_budget_usd, team.monthly_budget_usd = daily, monthly
            team.budget_alert_percent = alert_percent
            s.commit()
            return team

    def get_team(self, name: str) -> Team:
        with self.session() as s:
            return self._team(s, name)

    def list_teams(self) -> list[Team]:
        with self.session() as s:
            return list(s.scalars(select(Team).order_by(Team.name)))

    @staticmethod
    def _team(s: Session, name: str) -> Team:
        team = s.scalar(select(Team).where(Team.name == name))
        if team is None:
            raise NotFound(f"no team named {name!r}")
        return team

    # ---- keys ----------------------------------------------------------------------------

    def create_key(
        self,
        team: str,
        *,
        name: str = "",
        models: list[str] | None = None,
        expires_in: timedelta | None = None,
        rpm: int | None = None,
        tpm: int | None = None,
    ) -> tuple[str, ApiKey]:
        """Return the new key and its record. The key is never retrievable again."""
        with self.session() as s:
            owner = self._team(s, team)
            for _ in range(5):  # a prefix clash is astronomically unlikely; retry anyway
                raw = new_key()
                record = ApiKey(
                    team_id=owner.id,
                    name=name,
                    prefix=visible_prefix(raw),
                    key_hash=hash_key(raw),
                    allowed_models=models,
                    expires_at=now() + expires_in if expires_in else None,
                    rpm=rpm,
                    tpm=tpm,
                )
                s.add(record)
                try:
                    s.commit()
                except IntegrityError:
                    s.rollback()
                    continue
                return raw, record
        raise RuntimeError("could not create a unique key")

    def list_keys(self, team: str | None = None) -> list[ApiKey]:
        with self.session() as s:
            query = select(ApiKey).options(joinedload(ApiKey.team)).order_by(ApiKey.id)
            if team is not None:
                query = query.where(ApiKey.team_id == self._team(s, team).id)
            return list(s.scalars(query))

    def get_key(self, prefix: str) -> ApiKey:
        with self.session() as s:
            return self._key(s, prefix)

    def set_key_limits(self, prefix: str, *, rpm: int | None, tpm: int | None) -> ApiKey:
        """Set both limits exactly; None removes a limit."""
        with self.session() as s:
            record = self._key(s, prefix)
            record.rpm, record.tpm = rpm, tpm
            s.commit()
            return record

    @staticmethod
    def _key(s: Session, prefix: str) -> ApiKey:
        record = s.scalar(select(ApiKey).where(ApiKey.prefix == prefix))
        if record is None:
            raise NotFound(f"no key starting {prefix!r}")
        return record

    def revoke(self, prefix: str) -> ApiKey:
        with self.session() as s:
            record = self._key(s, prefix)
            if record.revoked_at is None:
                record.revoked_at = now()
                s.commit()
            return record

    # ---- spend -------------------------------------------------------------------------

    def record_usage(self, event: UsageEvent) -> None:
        with self.session() as s:
            s.add(event)
            s.commit()

    def spend_since(self, team_id: int, start: datetime) -> Decimal:
        """Priced spend from `start` until now. Seeds the Redis counters after a restart."""
        with self.session() as s:
            total = s.scalar(
                select(func.coalesce(func.sum(UsageEvent.cost_usd), 0)).where(
                    UsageEvent.team_id == team_id, UsageEvent.at >= start
                )
            )
        return Decimal(str(total or 0))

    def spend_report(self, since: datetime, team: str | None = None) -> list["SpendRow"]:
        """Spend per UTC day, team and model, newest day first."""
        with self.session() as s:
            query = (
                select(UsageEvent, Team.name)
                .join(Team, Team.id == UsageEvent.team_id)
                .where(UsageEvent.at >= since)
            )
            if team is not None:
                query = query.where(UsageEvent.team_id == self._team(s, team).id)
            rows = s.execute(query).all()
        groups: dict[tuple[date, str, str], SpendRow] = defaultdict(SpendRow.empty)
        for event, team_name in rows:
            row = groups[(event.at.date(), team_name, event.model)]
            row.day, row.team, row.model = event.at.date(), team_name, event.model
            row.calls += 1
            row.tokens += event.prompt_tokens + event.completion_tokens
            if event.cost_usd is None:
                row.unpriced_calls += 1
            else:
                row.cost += event.cost_usd
        return sorted(groups.values(), key=lambda r: (-r.day.toordinal(), r.team, r.model))

    # ---- per request ---------------------------------------------------------------------

    def authenticate(self, raw: str, at: datetime | None = None) -> Caller | None:
        """The caller behind a key, or None if the key is unknown, revoked or expired.

        The three cases look the same from outside, so a caller can't probe which keys exist.
        """
        if not raw.startswith(KEY_PREFIX):
            return None
        at = at or now()
        with self.session() as s:
            record = s.scalar(
                select(ApiKey)
                .options(joinedload(ApiKey.team))
                .where(ApiKey.key_hash == hash_key(raw))
            )
            if record is None or record.revoked_at is not None:
                return None
            if record.expires_at is not None and record.expires_at <= at:
                return None
            if record.last_used_at is None or at - record.last_used_at >= LAST_USED_RESOLUTION:
                record.last_used_at = at
                s.commit()
            return Caller(
                team_id=record.team.id,
                team=record.team.name,
                key_id=record.id,
                key_prefix=record.prefix,
                allowed_models=narrow(record.team.allowed_models, record.allowed_models),
                team_rpm=record.team.rpm,
                team_tpm=record.team.tpm,
                key_rpm=record.rpm,
                key_tpm=record.tpm,
                daily_budget=record.team.daily_budget_usd,
                monthly_budget=record.team.monthly_budget_usd,
                budget_alert_percent=record.team.budget_alert_percent,
                expires_at=record.expires_at,
            )


@dataclass
class SpendRow:
    day: date
    team: str
    model: str
    calls: int = 0
    tokens: int = 0
    cost: Decimal = Decimal(0)
    unpriced_calls: int = 0

    @classmethod
    def empty(cls) -> "SpendRow":
        return cls(day=date.min, team="", model="")
