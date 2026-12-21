"""Everything the gateway counts around one call: rate limits, budget, and the usage record.

`start` takes from the rate limiter and reserves against the budget before the provider is
called. Exactly one of `finish`, `refund` or `keep` closes the ticket afterwards.
"""

from dataclasses import dataclass
from decimal import Decimal

from starlette.concurrency import run_in_threadpool

from switchyard.budgets import BudgetGuard, Reservation
from switchyard.db import UsageEvent
from switchyard.keys import Caller, KeyStore
from switchyard.limits import Permit, RateLimiter
from switchyard.pricing import PriceTable
from switchyard.tokens import TokenUsage


@dataclass
class Ticket:
    meter: "Meter"
    caller: Caller | None
    provider: str
    model: str
    permit: Permit
    reservation: Reservation

    @property
    def headers(self) -> dict[str, str]:
        return {**self.permit.headers, **self.reservation.headers}

    async def finish(self, usage: TokenUsage, answered: str | None) -> Decimal | None:
        """The call completed: settle limits and budget to the real usage, and record it."""
        answered = answered or self.model
        cost = self.meter.prices.cost(usage, answered=answered, asked=self.model)
        await self.permit.settle(usage.total)
        await self.reservation.settle(cost if cost is not None else Decimal(0))
        store = self.meter.store
        if self.caller is not None and store is not None:
            event = UsageEvent(
                team_id=self.caller.team_id,
                key_id=self.caller.key_id,
                model=answered,
                provider=self.provider,
                prompt_tokens=usage.prompt,
                completion_tokens=usage.completion,
                cache_read_tokens=usage.cache_read,
                cache_write_tokens=usage.cache_write,
                cost_usd=cost,
            )
            await run_in_threadpool(store.record_usage, event)
        return cost

    async def refund(self) -> None:
        """The call failed before the provider did any work: give everything back."""
        await self.permit.settle(0)
        await self.reservation.settle(Decimal(0))

    async def keep(self) -> None:
        """The call's real usage can't be known (a stream broke part way): keep the
        estimates as charged, which errs on the side of the budget."""
        await self.permit.settle(self.permit.reserved)
        await self.reservation.settle(None)


class Meter:
    def __init__(
        self,
        limiter: RateLimiter,
        budgets: BudgetGuard,
        prices: PriceTable,
        store: KeyStore | None,
    ) -> None:
        self.limiter = limiter
        self.budgets = budgets
        self.prices = prices
        self.store = store

    async def start(
        self,
        caller: Caller | None,
        provider: str,
        model: str,
        prompt_estimate: int,
        output_cap: int | None,
    ) -> Ticket:
        permit = await self.limiter.acquire(caller, prompt_estimate)
        try:
            reservation = await self.budgets.reserve(caller, model, prompt_estimate, output_cap)
        except BaseException:
            await permit.settle(0)
            raise
        return Ticket(self, caller, provider, model, permit, reservation)
