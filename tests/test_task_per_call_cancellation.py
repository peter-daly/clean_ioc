"""Cancellation must join each operation task, including its resource teardown."""

import asyncio
from collections.abc import AsyncIterator

import pytest

from clean_ioc import ContainerBuilder, Instrumentation, ResolutionProfiler


class Resource:
    pass


async def test_eager_invocation_already_closing_when_caller_is_cancelled() -> None:
    eager = getattr(asyncio, "eager_task_factory", None)
    if eager is None:
        pytest.skip("Eager task factories require Python 3.12+")
    release = asyncio.Event()
    events = []

    class Service:
        async def read(self) -> int:
            return 42

    async def service() -> AsyncIterator[Service]:
        yield Service()
        events.append("closing")
        await release.wait()
        events.append("closed")

    builder = ContainerBuilder()
    builder.register(Service, factory=service, scope="task_per_call")
    async with builder.build() as container:
        loop = asyncio.get_running_loop()
        previous = loop.get_task_factory()
        loop.set_task_factory(eager)
        try:
            caller = asyncio.create_task(container.resolve(Service).read())
        finally:
            loop.set_task_factory(previous)
        try:
            assert events == ["closing"]
            caller.cancel("first")
            await asyncio.sleep(0)
            assert not caller.done()
        finally:
            release.set()
            with pytest.raises(asyncio.CancelledError, match="first"):
                await caller
        assert events == ["closing", "closed"]


@pytest.mark.parametrize("observed", [False, True])
@pytest.mark.parametrize(
    ("phase", "fail_cleanup"),
    [
        ("activation", False),
        ("method", False),
        ("suppressed", False),
        ("teardown", False),
        ("method", True),
        ("teardown", True),
    ],
)
async def test_cancellation_waits_for_uninterrupted_teardown(phase: str, fail_cleanup: bool, observed: bool) -> None:
    blocked = asyncio.Event()
    closing = asyncio.Event()
    release = asyncio.Event()
    cleanup = RuntimeError("cleanup") if fail_cleanup else None
    events = []
    workers = []

    async def resource() -> AsyncIterator[Resource]:
        workers.append(asyncio.current_task())
        try:
            yield Resource()
        finally:
            assert asyncio.current_task() is workers[0]
            closing.set()
            await release.wait()
            events.append("closed")
            if cleanup:
                raise cleanup

    class Service:
        async def process(self) -> None:
            events.append("called")
            if phase != "teardown":
                blocked.set()
                try:
                    await release.wait()
                except asyncio.CancelledError:
                    if phase != "suppressed":
                        raise
                    events.append("suppressed")

    async def activate(resource: Resource) -> Service:
        if phase == "activation":
            blocked.set()
            await release.wait()
        return Service()

    builder = ContainerBuilder()
    builder.register(Resource, factory=resource, lifespan="scoped")
    builder.register(Service, factory=activate, scope="task_per_call")
    instrumentation = Instrumentation(ResolutionProfiler(sample_durations=0)) if observed else None
    async with builder.build(instrumentation=instrumentation) as container:
        caller = asyncio.create_task(container.resolve(Service).process())
        try:
            if phase != "teardown":
                await asyncio.wait_for(blocked.wait(), timeout=5)
                caller.cancel()
            await asyncio.wait_for(closing.wait(), timeout=5)
            for _ in range(2):
                caller.cancel()
                await asyncio.sleep(0)
                assert not caller.done()
        finally:
            release.set()
            with pytest.raises(asyncio.CancelledError) as cancelled:
                await caller
        assert cancelled.value.__cause__ is cleanup
        assert len(workers) == 1 and workers[0] is not caller and workers[0].done()
        expected = [] if phase == "activation" else ["called"]
        if phase == "suppressed":
            expected.append("suppressed")
        assert events == [*expected, "closed"]


@pytest.mark.parametrize("phase", ["activation", "method"])
@pytest.mark.parametrize("cancel", [False, True])
async def test_invocation_and_teardown_failures_are_both_preserved(phase: str, cancel: bool) -> None:
    failure = ValueError(phase)
    first = RuntimeError("first cleanup")
    second = RuntimeError("second cleanup")
    ready = asyncio.Event()

    class Dependency:
        pass

    async def dependency() -> AsyncIterator[Dependency]:
        try:
            yield Dependency()
        finally:
            raise second

    async def resource(dependency: Dependency) -> AsyncIterator[Resource]:
        try:
            yield Resource()
        finally:
            raise first

    async def fail() -> None:
        if cancel:
            ready.set()
            try:
                await asyncio.wait_for(asyncio.Event().wait(), timeout=5)
            except asyncio.CancelledError:
                raise failure from None
        raise failure

    class Service:
        async def process(self) -> None:
            await fail()

    async def activate(resource: Resource) -> Service:
        if phase == "activation":
            await fail()
        return Service()

    builder = ContainerBuilder()
    builder.register(Dependency, factory=dependency, lifespan="scoped")
    builder.register(Resource, factory=resource, lifespan="scoped")
    builder.register(Service, factory=activate, scope="task_per_call")
    async with builder.build() as container:
        caller = asyncio.create_task(container.resolve(Service).process())
        if cancel:
            await asyncio.wait_for(ready.wait(), timeout=5)
            caller.cancel()
            with pytest.raises(asyncio.CancelledError) as cancelled:
                await caller
            group = cancelled.value.__cause__
        else:
            with pytest.raises(ExceptionGroup) as raised:
                await caller
            group = raised.value
        assert isinstance(group, ExceptionGroup)
        invocation, disposal = group.exceptions
        assert invocation is failure
        assert isinstance(disposal, ExceptionGroup)
        assert disposal.exceptions == (first, second)


@pytest.mark.parametrize("self_cancel", [False, True])
@pytest.mark.parametrize("fail_cleanup", [False, True])
async def test_nested_cancellation_joins_tasks_inside_out(self_cancel: bool, fail_cleanup: bool) -> None:
    ready = asyncio.Event()
    workers = []
    closed = []
    failures = [RuntimeError("inner"), RuntimeError("outer")]

    async def resource() -> AsyncIterator[Resource]:
        worker = asyncio.current_task()
        assert worker is not None
        workers.append(worker)
        try:
            yield Resource()
        finally:
            await asyncio.sleep(0)
            assert asyncio.current_task() is worker
            closed.append(worker)
            if fail_cleanup:
                raise failures[len(closed) - 1]

    class Inner:
        def __init__(self, resource: Resource):
            pass

        async def process(self) -> None:
            ready.set()
            if self_cancel:
                workers[-1].cancel()
            await asyncio.wait_for(asyncio.Event().wait(), timeout=5)

    class Outer:
        def __init__(self, resource: Resource, inner: Inner):
            self.inner = inner

        async def dispatch(self) -> None:
            await self.inner.process()

    builder = ContainerBuilder()
    builder.register(Resource, factory=resource, lifespan="scoped")
    builder.register(Inner, scope="task_per_call")
    builder.register(Outer, scope="task_per_call")
    async with builder.build() as container:
        caller = asyncio.create_task(container.resolve(Outer).dispatch())
        await asyncio.wait_for(ready.wait(), timeout=5)
        if not self_cancel:
            caller.cancel()
        with pytest.raises(asyncio.CancelledError) as cancelled:
            await caller
        if fail_cleanup:
            cause = cancelled.value.__cause__
            assert isinstance(cause, ExceptionGroup)
            assert cause.exceptions == tuple(failures)
        assert caller.cancelling() == (0 if self_cancel else 1)
        outer, inner = workers
        assert len({caller, outer, inner}) == 3
        assert closed == [inner, outer]
        assert inner.done() and outer.done()


@pytest.mark.parametrize("cancel", [False, True])
async def test_failure_racing_caller_cancellation_is_retrieved(cancel: bool) -> None:
    failure = RuntimeError("child failed")

    class Service:
        async def process(self) -> None:
            if cancel:
                caller.cancel()
            raise failure

    builder = ContainerBuilder()
    builder.register(Service, scope="task_per_call")
    async with builder.build() as container:
        caller = asyncio.create_task(container.resolve(Service).process())
        if cancel:
            with pytest.raises(asyncio.CancelledError) as cancelled:
                await caller
            assert cancelled.value.__cause__ is failure
        else:
            with pytest.raises(RuntimeError) as raised:
                await caller
            assert raised.value is failure
