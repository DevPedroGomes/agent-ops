"""Helpers and doubles shared by the guard tests."""

from __future__ import annotations

import asyncio
from collections.abc import Sequence
from decimal import Decimal
from types import SimpleNamespace as NS
from typing import Any

from pennyguard import (
    Budget,
    Event,
    MemoryStore,
    SyncGuard,
)
from pennyguard.stores.base import Counter, ReserveOutcome
from tests.conftest import Clock

D = Decimal


def make(
    store: MemoryStore,
    clock: Clock,
    events: list[Event],
    *budgets: Budget,
    **options: Any,
) -> SyncGuard:
    return SyncGuard(
        store,
        budgets or [Budget("global", 10)],
        project="test",
        clock=clock,
        on_event=events.append,
        **options,
    )


def spent(guard: SyncGuard, **scope: str) -> dict[str, Decimal]:
    return {
        (s.budget if s.scope is None else f"{s.budget}:{s.scope}"): s.spent_usd
        for s in guard.status(**scope)
    }


def kinds(events: list[Event]) -> list[str]:
    return [e.kind for e in events]


def anthropic_response(model: str = "model-a", input_tokens: int = 1_000) -> NS:
    return NS(model=model, usage=NS(input_tokens=input_tokens, output_tokens=200))


class APIStatusError(Exception):
    """Stands in for the SDKs' status error, which is matched by class name
    and package. ``retries`` is what the SDK puts in the retry-count header
    of the attempt that failed."""

    def __init__(
        self, status_code: int, retries: int = 0, headers: dict[str, str] | None = None
    ) -> None:
        super().__init__(f"HTTP {status_code}")
        self.status_code = status_code
        self.request = NS(headers={"x-stainless-retry-count": str(retries)})
        # retry-after-ms 0 keeps retry tests from sleeping.
        self.response = NS(
            status_code=status_code,
            headers={"retry-after-ms": "0"} if headers is None else headers,
        )


APIStatusError.__module__ = "anthropic._exceptions"


class ProviderError(APIStatusError):
    """Like ``anthropic.InternalServerError``: a subclass of the status error."""


class OpenAIError(APIStatusError):
    pass


OpenAIError.__module__ = "openai._exceptions"


class APIConnectionError(Exception):
    """Stands in for the SDKs' connection error, the base of their timeouts."""


APIConnectionError.__module__ = "anthropic._exceptions"


class HTTPException(Exception):
    """Shaped like FastAPI's: an HTTP status, but raised by your own code."""

    def __init__(self, status_code: int) -> None:
        super().__init__(f"HTTP {status_code}")
        self.status_code = status_code


class HttpxStyleError(Exception):
    """Like httpx.HTTPStatusError from a webhook call after the reply."""

    def __init__(self, status_code: int) -> None:
        super().__init__(f"HTTP {status_code}")
        self.response = NS(status_code=status_code)


class BrokenStore:
    """A store whose backend is down, or whose replies get lost.

    ``lose_reserve_reply`` runs the reservation and then raises, the way a
    client sees a timeout that arrives after the server already ran the
    script.
    """

    def __init__(
        self,
        fail_settle: bool = True,
        fail_reserve: bool = True,
        lose_reserve_reply: bool = False,
    ) -> None:
        self.inner = MemoryStore()
        self.fail_settle = fail_settle
        self.fail_reserve = fail_reserve
        self.lose_reserve_reply = lose_reserve_reply

    def reserve(
        self,
        kill_key: str,
        op_key: str,
        counters: Sequence[Counter],
        amount: int,
        hold_ttl: int,
    ) -> ReserveOutcome:
        if self.lose_reserve_reply:
            self.inner.reserve(kill_key, op_key, counters, amount, hold_ttl)
            raise TimeoutError("reply lost")
        if self.fail_reserve:
            raise ConnectionError("redis down")
        return self.inner.reserve(kill_key, op_key, counters, amount, hold_ttl)

    def settle(
        self, op_key: str, counters: Sequence[Counter], target: int, keep_ttl: int
    ) -> None:
        if self.fail_settle:
            raise ConnectionError("redis down")
        self.inner.settle(op_key, counters, target, keep_ttl)

    def read(self, keys: Sequence[str]) -> list[int]:
        raise ConnectionError("redis down")

    def set_kill(self, kill_key: str, reason: str | None) -> None:
        raise ConnectionError("redis down")

    def get_kill(self, kill_key: str) -> str | None:
        raise ConnectionError("redis down")


class GatedStore:
    """An async store whose writes wait for a gate, so a test can cancel the
    caller while one is in flight. ``reserve`` runs the script before it
    waits, the way a reply can be lost after the server already charged."""

    def __init__(self) -> None:
        self.inner = MemoryStore()
        self.gate: asyncio.Event | None = None

    async def _wait(self) -> None:
        if self.gate is not None:
            await self.gate.wait()

    async def reserve(
        self,
        kill_key: str,
        op_key: str,
        counters: Sequence[Counter],
        amount: int,
        hold_ttl: int,
    ) -> ReserveOutcome:
        outcome = self.inner.reserve(kill_key, op_key, counters, amount, hold_ttl)
        await self._wait()
        return outcome

    async def settle(
        self, op_key: str, counters: Sequence[Counter], target: int, keep_ttl: int
    ) -> None:
        await self._wait()
        self.inner.settle(op_key, counters, target, keep_ttl)

    async def read(self, keys: Sequence[str]) -> list[int]:
        return self.inner.read(keys)

    async def set_kill(self, kill_key: str, reason: str | None) -> None:
        self.inner.set_kill(kill_key, reason)

    async def get_kill(self, kill_key: str) -> str | None:
        return self.inner.get_kill(kill_key)


async def drain() -> None:
    for _ in range(10):
        await asyncio.sleep(0)
