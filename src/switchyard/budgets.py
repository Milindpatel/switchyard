"""Team budgets: daily and monthly caps in US dollars, enforced before each call.

A call reserves what it could cost at most (its estimated prompt plus its output cap, at the
model's prices) against each budget that applies, in one Lua script, so concurrent calls on any
number of replicas can't all slip past the same last dollar. When the answer is done, the
reservation is settled to the real cost. The only overspend possible is a call whose real cost
beats its reservation: a prompt longer than its estimate, or a provider writing past max_tokens.
Reservations themselves never take a budget past its cap.

Counters live in Redis in millionths of a dollar. The database's usage table is the durable
record: after a Redis restart, a missing counter is seeded from it before it is used.
"""

import logging
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from decimal import ROUND_CEILING, Decimal

from redis.asyncio import Redis
from redis.exceptions import RedisError
from starlette.concurrency import run_in_threadpool

from switchyard.errors import GatewayError
from switchyard.keys import Caller, KeyStore
from switchyard.metrics import Metrics
from switchyard.pricing import PriceTable
from switchyard.tokens import TokenUsage

log = logging.getLogger("switchyard.budgets")

MICRO = Decimal(1_000_000)

RESERVE = """
local amount = tonumber(ARGV[#ARGV])
for i = 1, #KEYS do
  local limit = tonumber(ARGV[2 * i - 1])
  local spent = tonumber(redis.call('GET', KEYS[i]) or '0')
  if spent + amount > limit then return {0, i, spent} end
end
local out = {1, 0, 0}
for i = 1, #KEYS do
  out[#out + 1] = redis.call('INCRBY', KEYS[i], amount)
  if redis.call('TTL', KEYS[i]) < 0 then redis.call('EXPIRE', KEYS[i], tonumber(ARGV[2 * i])) end
end
return out
"""


def micro(amount: Decimal) -> int:
    return int((amount * MICRO).to_integral_value(rounding=ROUND_CEILING))


def dollars(value: int) -> Decimal:
    return Decimal(value) / MICRO


@dataclass(frozen=True)
class Budget:
    period: str  # "daily" or "monthly"
    key: str
    limit: Decimal
    start: datetime
    resets: datetime

    @property
    def ttl(self) -> int:
        # Keep the counter a day past the reset, then let Redis drop it.
        return int((self.resets - datetime.now(UTC)).total_seconds()) + 86_400


def budgets_for(caller: Caller, at: datetime, prefix: str = "sy:budget") -> list[Budget]:
    day = at.replace(hour=0, minute=0, second=0, microsecond=0)
    month = day.replace(day=1)
    next_month = (month + timedelta(days=32)).replace(day=1)
    team = f"{prefix}:team:{caller.team_id}"
    out = []
    if caller.daily_budget is not None:
        key = f"{team}:day:{day.date().isoformat()}"
        out.append(Budget("daily", key, caller.daily_budget, day, day + timedelta(days=1)))
    if caller.monthly_budget is not None:
        key = f"{team}:month:{month.strftime('%Y-%m')}"
        out.append(Budget("monthly", key, caller.monthly_budget, month, next_month))
    return out


@dataclass
class Reservation:
    guard: "BudgetGuard | None" = None
    caller: Caller | None = None
    budgets: list[Budget] = field(default_factory=list)
    amount: int = 0  # millionths of a dollar
    headers: dict[str, str] = field(default_factory=dict)
    in_redis: bool = False
    done: bool = False

    async def settle(self, cost: Decimal | None) -> None:
        """Replace the reservation with the real cost. None keeps the reservation as charged,
        for a call whose cost can't be known (a stream that broke part way)."""
        if self.done:
            return
        self.done = True
        if self.guard is None or not self.in_redis or cost is None:
            return
        delta = micro(cost) - self.amount
        if delta:
            await self.guard.adjust(self, delta)


class BudgetGuard:
    def __init__(
        self,
        redis: Redis | None,
        store: KeyStore | None,
        prices: PriceTable,
        *,
        default_output_tokens: int = 1024,
    ) -> None:
        self.redis = redis
        self.store = store
        self.prices = prices
        self.default_output_tokens = default_output_tokens
        self._reserve = redis.register_script(RESERVE) if redis is not None else None
        self.metrics: Metrics | None = None

    async def reserve(
        self,
        caller: Caller | None,
        models: str | Sequence[str],
        prompt_estimate: int,
        output_cap: int | None,
    ) -> Reservation:
        """Reserve the most the call could cost. With failover any model on the route might
        answer, so the reservation is priced at the dearest of them."""
        if caller is None:
            return Reservation()
        budgets = budgets_for(caller, datetime.now(UTC))
        if not budgets:
            return Reservation()
        worst = TokenUsage(
            prompt=prompt_estimate, completion=output_cap or self.default_output_tokens
        )
        costs = []
        for model in [models] if isinstance(models, str) else models:
            price = self.prices.get(model)
            if price is None:
                raise GatewayError(
                    400,
                    f"The model {model!r} has no price in the gateway's price table, so team "
                    f"{caller.team}'s budget can't be enforced for it. Add it to the price file.",
                    code="model_not_priced",
                    param="model",
                )
            costs.append(price.cost(worst))
        amount = micro(max(costs))

        try:
            if self._reserve is None:
                raise RedisError("no Redis URL is configured")
            await self._seed(caller, budgets)
            result = await self._reserve(
                keys=[b.key for b in budgets],
                args=[v for b in budgets for v in (micro(b.limit), b.ttl)] + [amount],
            )
        except RedisError as exc:
            if self.metrics is not None:
                self.metrics.limiter_unavailable.labels("budgets").inc()
            log.warning("budget counters unavailable, checking the database instead: %s", exc)
            await self._check_database(caller, budgets)
            return Reservation(caller=caller, budgets=budgets)

        if int(result[0]) == 0:
            budget = budgets[int(result[1]) - 1]
            raise over_budget(caller, budget, dollars(int(result[2])))
        totals = [int(v) for v in result[3:]]
        headers = {}
        for budget, total in zip(budgets, totals, strict=True):
            if self.metrics is not None and budget.limit > 0:
                used = float(dollars(total) / budget.limit)
                self.metrics.budget_used.labels(self.metrics.team(caller.team), budget.period).set(
                    used
                )
            left = max(Decimal(0), budget.limit - dollars(total))
            headers[f"x-switchyard-budget-remaining-{budget.period}"] = f"{left:.2f}"
        return Reservation(self, caller, budgets, amount, headers, in_redis=True)

    async def adjust(self, reservation: Reservation, delta: int) -> None:
        if self.redis is None:
            return
        try:
            async with self.redis.pipeline(transaction=True) as pipe:
                for budget in reservation.budgets:
                    pipe.incrby(budget.key, delta)
                totals = await pipe.execute()
        except RedisError as exc:
            log.warning("could not settle a budget reservation: %s", exc)
            return
        await self._maybe_alert(reservation, [int(t) for t in totals])

    async def _seed(self, caller: Caller, budgets: list[Budget]) -> None:
        """A counter missing from Redis (first call of the period, or Redis was restarted) starts
        from what the database says was spent, never from zero."""
        assert self.redis is not None
        missing = [
            b for b, there in zip(budgets, await self._exists(budgets), strict=True) if not there
        ]
        for budget in missing:
            spent = Decimal(0)
            if self.store is not None:
                spent = await run_in_threadpool(
                    self.store.spend_since, caller.team_id, budget.start
                )
            await self.redis.set(budget.key, micro(spent), nx=True, ex=budget.ttl)

    async def _exists(self, budgets: list[Budget]) -> list[bool]:
        assert self.redis is not None
        async with self.redis.pipeline(transaction=False) as pipe:
            for budget in budgets:
                pipe.exists(budget.key)
            return [bool(v) for v in await pipe.execute()]

    async def _check_database(self, caller: Caller, budgets: list[Budget]) -> None:
        """Without Redis, refuse a team already at its cap and let the rest through. Calls in
        flight during the outage aren't counted until they land in the database."""
        if self.store is None:
            return
        for budget in budgets:
            spent = await run_in_threadpool(self.store.spend_since, caller.team_id, budget.start)
            if spent >= budget.limit:
                raise over_budget(caller, budget, spent)

    async def _maybe_alert(self, reservation: Reservation, totals: list[int]) -> None:
        caller = reservation.caller
        if caller is None or caller.budget_alert_percent is None or self.redis is None:
            return
        for budget, total in zip(reservation.budgets, totals, strict=True):
            threshold = budget.limit * caller.budget_alert_percent / 100
            if dollars(total) < threshold:
                continue
            # Once per budget period, however many replicas see it.
            if await self.redis.set(f"{budget.key}:alerted", 1, nx=True, ex=budget.ttl):
                log.warning(
                    "team %s has spent $%.2f of its $%.2f %s budget (alert at %d%%)",
                    caller.team,
                    dollars(total),
                    budget.limit,
                    budget.period,
                    caller.budget_alert_percent,
                )


def over_budget(caller: Caller, budget: Budget, spent: Decimal) -> GatewayError:
    return GatewayError(
        402,
        f"Team {caller.team} has reached its {budget.period} budget of ${budget.limit:.2f} "
        f"(${spent:.2f} spent or reserved). It resets at "
        f"{budget.resets.strftime('%Y-%m-%d %H:%M')} UTC.",
        type="insufficient_quota",
        code="budget_exceeded",
    )
