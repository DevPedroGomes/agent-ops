"""The async guard, and cancellation in flight."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace as NS

import pytest

from pennyguard import (
    Budget,
    BudgetExceeded,
    Event,
    Guard,
    GuardKilled,
    MemoryStore,
    Pricing,
    SyncGuard,
)
from tests.conftest import Clock
from tests.support import (
    D,
    GatedStore,
    ProviderError,
    anthropic_response,
    drain,
    kinds,
)


class TestAsyncGuard:
    def test_the_same_flow_async(
        self, store: MemoryStore, clock: Clock, events: list[Event], pricing: Pricing
    ) -> None:
        guard = Guard(
            store,
            [Budget("global", 10), Budget("tenant", 3, per="tenant")],
            clock=clock,
            pricing=pricing,
            on_event=events.append,
        )

        async def scenario() -> None:
            reservation = await guard.reserve(2, tenant="acme")
            assert await reservation.settle(1) == D(1)
            with pytest.raises(BudgetExceeded):
                await guard.reserve(3, tenant="acme")
            with pytest.raises(ProviderError):
                async with await guard.reserve(1, tenant="acme"):
                    raise ProviderError(503)
            async with await guard.reserve(1, tenant="acme") as held:
                await held.settle_response(anthropic_response())

            async def model_call() -> NS:
                return anthropic_response()

            await guard.call(model_call, estimate_usd=1, tenant="acme")

            async def failing_call() -> NS:
                raise ProviderError(500)

            with pytest.raises(ProviderError):
                await guard.call(failing_call, estimate_usd=1, tenant="acme")
            statuses = {s.budget: s for s in await guard.status(tenant="acme")}
            assert statuses["tenant"].spent_usd == D("1.004")
            assert statuses["tenant"].remaining_usd == D("1.996")
            await guard.kill("stop")
            assert await guard.killed() == "stop"
            with pytest.raises(GuardKilled):
                await guard.reserve(0, tenant="acme")
            await guard.resume()
            unsettled = await guard.reserve(1, tenant="acme")
            async with unsettled:
                pass
            assert unsettled.state == "settled"
            # 2.004 spent: the unsettled reservation kept its estimate.
            await (await guard.reserve("0.5", tenant="acme")).release()

        asyncio.run(scenario())
        assert "released" in kinds(events)
        assert "unsettled" in kinds(events)

    def test_store_types_are_checked(self, store: MemoryStore) -> None:
        from pennyguard import AsyncRedisStore, RedisStore

        class SyncScript:
            def __call__(self, keys: list[str], args: list[int]) -> list[int]:
                return [1]

        class AsyncScript:
            async def __call__(self, keys: list[str], args: list[int]) -> list[int]:
                return [1]

        sync_client = NS(register_script=lambda script: SyncScript())
        async_client = NS(register_script=lambda script: AsyncScript())
        with pytest.raises(TypeError, match="SyncGuard"):
            Guard(RedisStore(sync_client), [Budget("g", 1)])
        with pytest.raises(TypeError, match="Guard with AsyncRedisStore"):
            SyncGuard(AsyncRedisStore(async_client), [Budget("g", 1)])
        # The client itself is checked too: a redis.asyncio client behind
        # RedisStore would return unawaited coroutines and charge nothing.
        with pytest.raises(TypeError, match="AsyncRedisStore"):
            RedisStore(async_client)
        with pytest.raises(TypeError, match="RedisStore"):
            AsyncRedisStore(sync_client)
        Guard(store, [Budget("g", 1)])
        SyncGuard(store, [Budget("g", 1)])

    def test_real_redis_clients_are_checked(self) -> None:
        redis = pytest.importorskip("redis")
        redis_asyncio = pytest.importorskip("redis.asyncio")
        from pennyguard import AsyncRedisStore, RedisStore

        with pytest.raises(TypeError):
            RedisStore(redis_asyncio.Redis())
        with pytest.raises(TypeError):
            AsyncRedisStore(redis.Redis())


class TestCancellation:
    """An ASGI server cancels the request task when the client disconnects."""

    def test_a_settle_cancelled_in_flight_still_lands(
        self, clock: Clock, events: list[Event]
    ) -> None:
        store = GatedStore()
        guard = Guard(store, [Budget("g", 10)], clock=clock, on_event=events.append)

        async def scenario() -> list[int]:
            held = await guard.reserve(1)
            store.gate = asyncio.Event()
            task = asyncio.create_task(held.settle(4))
            await drain()
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
            store.gate.set()
            await drain()
            return store.inner.read([held._counters[0].key])

        # The call cost $4 against a $1 estimate: all of it is recorded.
        assert asyncio.run(scenario()) == [4_000_000]
        assert kinds(events) == ["reserved", "settled"]

    def test_a_release_cancelled_in_flight_still_refunds(
        self, clock: Clock, events: list[Event]
    ) -> None:
        store = GatedStore()
        guard = Guard(store, [Budget("g", 10)], clock=clock)

        async def scenario() -> list[int]:
            held = await guard.reserve(3)
            store.gate = asyncio.Event()
            task = asyncio.create_task(held.release())
            await drain()
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
            store.gate.set()
            await drain()
            return store.inner.read([held._counters[0].key])

        assert asyncio.run(scenario()) == [0]

    def test_a_reserve_cancelled_after_the_script_ran_is_refunded(
        self, clock: Clock
    ) -> None:
        store = GatedStore()
        guard = Guard(store, [Budget("g", 10)], clock=clock)
        key = guard._core.plan({}).counters[0].key

        async def scenario() -> list[int]:
            store.gate = asyncio.Event()
            task = asyncio.create_task(guard.reserve(3))
            await drain()
            assert store.inner.read([key]) == [3_000_000]
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
            store.gate.set()
            await drain()
            return store.inner.read([key])

        assert asyncio.run(scenario()) == [0]
