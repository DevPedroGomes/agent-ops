"""What happens to a reservation when the call, the code around it or the
backend fails."""

from __future__ import annotations

import asyncio
from collections.abc import Iterator

import pytest

from pennyguard import (
    Budget,
    BudgetExceeded,
    Event,
    Guard,
    GuardUnavailable,
    MemoryStore,
    Pricing,
    SyncGuard,
)
from tests.conftest import Clock
from tests.support import (
    BrokenStore,
    D,
    HTTPException,
    HttpxStyleError,
    OpenAIError,
    ProviderError,
    anthropic_response,
    kinds,
    make,
    spent,
)


class TestContextManager:
    @pytest.mark.parametrize(
        "error", [ProviderError(529), ProviderError(400), OpenAIError(429)]
    )
    def test_an_sdk_error_status_releases(
        self, store: MemoryStore, clock: Clock, events: list[Event], error: Exception
    ) -> None:
        guard = make(store, clock, events)
        with pytest.raises(type(error)), guard.reserve(3):
            raise error
        assert spent(guard) == {"global": D(0)}
        assert events[-1].kind == "released"

    @pytest.mark.parametrize(
        "error",
        [
            # Your own code, after the paid reply.
            HTTPException(422),
            HttpxStyleError(500),
            # The SDK retried first: the attempt before may have been billed.
            ProviderError(429, retries=1),
            # An error event mid-stream comes with the stream's 200 status.
            ProviderError(200),
        ],
    )
    def test_an_error_status_that_does_not_prove_the_call_was_free(
        self, store: MemoryStore, clock: Clock, events: list[Event], error: Exception
    ) -> None:
        guard = make(store, clock, events)
        with pytest.raises(type(error)), guard.reserve(3):
            raise error
        assert spent(guard) == {"global": D(3)}
        assert events[-1].kind == "unsettled"

    @pytest.mark.parametrize(
        "error", [TimeoutError(), ConnectionResetError(), KeyError("bug")]
    )
    def test_any_other_exception_keeps_the_estimate(
        self, store: MemoryStore, clock: Clock, events: list[Event], error: Exception
    ) -> None:
        # The provider may already have billed: a timeout after the request
        # was sent, a stream cut halfway, a bug after the reply.
        guard = make(store, clock, events)
        with pytest.raises(type(error)), guard.reserve(3):
            raise error
        assert spent(guard) == {"global": D(3)}
        assert events[-1].kind == "unsettled"
        assert events[-1].error is error

    def test_a_client_that_disconnects_mid_stream_still_pays(
        self, store: MemoryStore, clock: Clock, events: list[Event]
    ) -> None:
        guard = make(store, clock, events)

        def stream() -> Iterator[str]:
            with guard.reserve(3) as reservation:
                yield from ("a", "b", "c")
                reservation.settle(1)

        for _ in range(3):
            tokens = stream()
            next(tokens)
            tokens.close()  # GeneratorExit inside the block
        assert spent(guard) == {"global": D(9)}

    def test_cancellation_keeps_the_estimate_without_io(
        self, store: MemoryStore, clock: Clock, events: list[Event]
    ) -> None:
        guard = Guard(store, [Budget("global", 10)], clock=clock)

        async def scenario() -> None:
            async def handler() -> None:
                async with await guard.reserve(3):
                    await asyncio.sleep(10)

            task = asyncio.create_task(handler())
            await asyncio.sleep(0)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
            assert (await guard.status())[0].spent_usd == D(3)

        asyncio.run(scenario())

    def test_an_exception_after_settle_keeps_the_charge(
        self, store: MemoryStore, clock: Clock, events: list[Event]
    ) -> None:
        guard = make(store, clock, events)

        def handler() -> None:
            with guard.reserve(3) as reservation:
                reservation.settle(1)
                raise KeyError("bug in post-processing")

        with pytest.raises(KeyError):
            handler()
        assert spent(guard) == {"global": D(1)}

    def test_leaving_without_settle_keeps_the_estimate(
        self, store: MemoryStore, clock: Clock, events: list[Event]
    ) -> None:
        guard = make(store, clock, events)
        with guard.reserve(3):
            pass
        assert spent(guard) == {"global": D(3)}
        assert events[-1].kind == "unsettled"
        assert events[-1].amount_usd == D(3)


class TestCall:
    def test_settles_from_the_response(
        self, store: MemoryStore, clock: Clock, events: list[Event], pricing: Pricing
    ) -> None:
        guard = make(store, clock, events, pricing=pricing)
        response = guard.call(
            lambda: anthropic_response(), estimate_usd=1, tags={"feature": "chat"}
        )
        assert response.model == "model-a"
        assert spent(guard) == {"global": D("0.002")}
        assert events[-1].kind == "settled"
        assert events[-1].tags == {"feature": "chat"}

    def test_releases_when_the_provider_answers_with_an_error(
        self, store: MemoryStore, clock: Clock, events: list[Event], pricing: Pricing
    ) -> None:
        guard = make(store, clock, events, pricing=pricing)

        def overloaded() -> None:
            raise ProviderError(529)

        with pytest.raises(ProviderError):
            guard.call(overloaded, estimate_usd=1)
        assert spent(guard) == {"global": D(0)}

    def test_keeps_the_estimate_when_the_call_may_have_been_billed(
        self, store: MemoryStore, clock: Clock, events: list[Event], pricing: Pricing
    ) -> None:
        guard = make(store, clock, events, pricing=pricing)

        def timed_out() -> None:
            raise TimeoutError

        with pytest.raises(TimeoutError):
            guard.call(timed_out, estimate_usd=1)
        assert spent(guard) == {"global": D(1)}
        assert events[-1].kind == "unsettled"

    def test_needs_pricing_before_the_call_runs(
        self, store: MemoryStore, clock: Clock, events: list[Event]
    ) -> None:
        guard = make(store, clock, events)
        ran = []
        with pytest.raises(ValueError, match="pricing"):
            guard.call(lambda: ran.append(1), estimate_usd=1)
        assert ran == []
        assert spent(guard) == {"global": D(0)}

    def test_refused_calls_never_run(
        self, store: MemoryStore, clock: Clock, events: list[Event], pricing: Pricing
    ) -> None:
        guard = make(store, clock, events, pricing=pricing)
        ran = []
        with pytest.raises(BudgetExceeded):
            guard.call(lambda: ran.append(1), estimate_usd=11)
        assert ran == []


class TestBackendFailure:
    def test_an_unreadable_budget_refuses(
        self, clock: Clock, events: list[Event]
    ) -> None:
        guard = SyncGuard(
            BrokenStore(), [Budget("g", 1)], clock=clock, on_event=events.append
        )
        with pytest.raises(GuardUnavailable):
            guard.reserve(1)
        assert kinds(events) == ["unavailable"]
        assert events[0].error is not None
        for read in (guard.status, guard.killed, guard.resume):
            with pytest.raises(GuardUnavailable):
                read()
        with pytest.raises(GuardUnavailable):
            guard.kill("x")

    def test_fail_open_allows_and_records_the_full_cost_later(
        self, clock: Clock, events: list[Event]
    ) -> None:
        store = BrokenStore(fail_settle=False)
        guard = SyncGuard(
            store,
            [Budget("g", 1)],
            clock=clock,
            fail_open=True,
            on_event=events.append,
        )
        reservation = guard.reserve(1)
        assert reservation.charged_usd == D(0)
        # Allowed without a check: not a refusal, and not silent either.
        assert kinds(events) == ["unchecked"]
        assert events[0].amount_usd == D(1)
        reservation.settle("0.4")
        store.fail_reserve = False
        with pytest.raises(BudgetExceeded):
            guard.reserve("0.7")

    def test_a_lost_reply_is_refunded_when_the_call_is_refused(
        self, clock: Clock, events: list[Event]
    ) -> None:
        store = BrokenStore(fail_settle=False, lose_reserve_reply=True)
        guard = SyncGuard(store, [Budget("g", 5)], clock=clock)
        with pytest.raises(GuardUnavailable):
            guard.reserve(1)
        assert store.inner.read([guard._core.plan({}).counters[0].key]) == [0]

    def test_a_lost_reply_with_fail_open_settles_to_the_real_cost(
        self, clock: Clock, events: list[Event]
    ) -> None:
        # The script charged $1 but the client never learned it. Settling
        # must land on the real cost, not on the cost plus the lost $1.
        store = BrokenStore(fail_settle=False, lose_reserve_reply=True)
        guard = SyncGuard(store, [Budget("g", 5)], clock=clock, fail_open=True)
        guard.reserve(1).settle("0.2")
        store.lose_reserve_reply = False
        store.fail_reserve = False
        key = guard._core.plan({}).counters[0].key
        assert store.inner.read([key]) == [200_000]

    def test_settle_and_release_never_raise_on_backend_errors(
        self, clock: Clock, events: list[Event]
    ) -> None:
        store = BrokenStore(fail_reserve=False)
        guard = SyncGuard(store, [Budget("g", 5)], clock=clock, on_event=events.append)
        guard.reserve(1).settle(2)
        guard.reserve(1).release()
        assert kinds(events) == ["reserved", "store_error", "reserved", "store_error"]

    def test_a_failing_event_hook_is_contained(
        self, store: MemoryStore, clock: Clock
    ) -> None:
        def hook(event: Event) -> None:
            raise RuntimeError("telemetry broke")

        guard = SyncGuard(store, [Budget("g", 5)], clock=clock, on_event=hook)
        guard.reserve(1).settle(1)
