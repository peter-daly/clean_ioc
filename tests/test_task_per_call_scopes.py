"""A task-per-call handle owns one task for activation, execution and cleanup."""

import asyncio
import inspect
from collections.abc import AsyncIterator
from contextvars import ContextVar
from typing import Protocol

import pytest

from clean_ioc import (
    AsyncProvider,
    ComponentKind,
    ContainerBuilder,
    ContainerBuildError,
    Instrumentation,
    Provider,
    ResolutionProfiler,
    Scope,
    ScopeBuilder,
    ScopeClosedError,
)
from tests.verification_helpers import present


@pytest.mark.parametrize("mixed", [False, True])
def test_sync_operations_fail_at_build(mixed: bool) -> None:
    class Sync:
        def read(self) -> int:
            return 1

    class Mixed(Sync):
        async def __call__(self) -> int:
            return 2

    builder = ContainerBuilder()
    builder.register(Mixed if mixed else Sync, scope="task_per_call")
    with pytest.raises(ContainerBuildError, match="task_per_call.*async"):
        builder.build()


@pytest.mark.parametrize("lifespan", ["singleton", "per_resolution", "transient"])
def test_only_scoped_targets_are_allowed(lifespan) -> None:
    with pytest.raises(ValueError, match="task_per_call"):
        ContainerBuilder().register(object, lifespan=lifespan, scope="task_per_call")


@pytest.mark.parametrize("decorator", [False, True])
def test_verify_rejects_synchronous_implementation_or_decorator(decorator: bool) -> None:
    class Service:
        async def read(self) -> int:
            return 1

    class Sync:
        def read(self) -> int:
            return 2

    class Wrapper(Sync):
        def __init__(self, inner: Service):
            self.inner = inner

    builder = ContainerBuilder()
    component_id = builder.register(Service, Service if decorator else Sync)  # ty: ignore[invalid-argument-type]
    builder.patch_component(Service, component_id, scope="task_per_call")
    if decorator:
        builder.register_decorator(Service, Wrapper)
    with builder.verify() as report:
        assert not report.is_valid
        assert "per-call-method-mode" in report.to_text()


@pytest.mark.parametrize("observed", [False, True])
async def test_collections_decorators_and_cleanup_share_the_invocation_task(observed: bool) -> None:
    depth = ContextVar[int]("depth")
    depth.set(0)
    tasks = []
    closed = []

    class Resource:
        pass

    async def resource() -> AsyncIterator[Resource]:
        tasks.append(asyncio.current_task())
        token = depth.set(depth.get() + 1)
        try:
            yield Resource()
        finally:
            await asyncio.sleep(0)
            tasks.append(asyncio.current_task())
            closed.append(depth.get())
            depth.reset(token)

    class Service(Protocol):
        async def process(self, value: str, *, suffix: str) -> str: ...

    class Impl:
        def __init__(self, resources: list[Resource], provider: AsyncProvider[list[Resource]], scope: Scope):
            tasks.append(asyncio.current_task())
            assert len(resources) == depth.get() == 2
            self.provider = provider
            self.scope = scope

        async def process(self, value: str, *, suffix: str) -> str:
            tasks.append(asyncio.current_task())
            assert len(await self.provider()) == 2
            assert len(await self.scope.resolve_async(list[Resource])) == 2
            assert depth.get() == 6
            return value + suffix

    class Wrapper:
        def __init__(self, inner: Service):
            tasks.append(asyncio.current_task())
            self.inner = inner

        async def process(self, value: str, *, suffix: str) -> str:
            tasks.append(asyncio.current_task())
            return await self.inner.process(value, suffix=suffix)

    builder = ContainerBuilder()
    for _ in range(2):
        builder.register(Resource, factory=resource, lifespan="transient")
    builder.register(Service, Impl, scope="task_per_call")
    builder.register_decorator(Service, Wrapper)
    profiler = ResolutionProfiler(sample_durations=0)
    with builder.verify() as analysis:
        graph = present(analysis.graph)
        root = next(root for root in graph.roots if root.requested_type is Service)
        assert root.component.kind is ComponentKind.per_call_handle
        assert root.component.lifespan == "scoped"
        assert root.component.scope_policy == "task_per_call"
        assert any(node.get("scope_policy") == "task_per_call" for node in graph.manifest().to_dict()["roots"])
        report = graph.activation_report(Service)
        assert any(item.phase == "deferred" for item in report.potential_acquisitions)
        async with analysis.create_runtime(
            instrumentation=Instrumentation(profiler) if observed else None
        ) as container:
            handle = container.resolve(Service)
            assert inspect.iscoroutinefunction(handle.process)
            assert tasks == []
            assert await handle.process("hello", suffix="!") == "hello!"
            assert closed == [6, 5, 4, 3, 2, 1]
            assert depth.get() == 0
            assert tasks[0] is not None and tasks[0] is not asyncio.current_task()
            assert all(task is tasks[0] for task in tasks)
            assert tasks[0].done()
    if observed:
        assert any(r.path.startswith("per-call request ") and r.completed == 1 for r in profiler.report().records)


async def test_failed_collection_acquisition_stops_before_starting_another_member() -> None:
    events = []

    class Member:
        pass

    async def member() -> AsyncIterator[Member]:
        events.append("starting")
        if len(events) == 2:
            raise ValueError("second member")
        yield Member()
        events.append("closed")

    class Service:
        def __init__(self, members: list[Member]):
            self.members = members

        async def read(self) -> int:
            return len(self.members)

    builder = ContainerBuilder()
    for _ in range(3):
        builder.register(Member, factory=member, lifespan="scoped")
    builder.register(Service, scope="task_per_call")
    async with builder.build() as container:
        with pytest.raises(ValueError, match="second member"):
            await container.resolve(Service).read()
        assert events == ["starting", "starting", "closed"]


async def test_callable_inherits_slots_but_never_reuses_warmed_state(monkeypatch) -> None:
    class Request:
        pass

    class State:
        pass

    activations = []

    class Operation:
        def __init__(self, request: Request, left: State, right: State):
            assert left is right
            activations.append((request, left, asyncio.current_task()))

        async def __call__(self, value: int) -> int:
            return value + 1

    builder = ContainerBuilder()
    builder.declare_slot(Request, target="scoped")
    builder.register(State, lifespan="scoped")
    builder.register(Operation, lifespan="scoped", scope="task_per_call")
    async with builder.build() as container:
        async with container.new_scope() as child:
            request = Request()
            child.provide(Request, request)
            warmed = child.resolve(State)
            operation = await child.resolve_async(Operation)
            assert not activations
            monkeypatch.setattr(ContainerBuilder, "build", lambda *_a, **_kw: pytest.fail("recompiled"))
            assert await operation(1) == 2
            assert await operation(2) == 3
            (first_request, first_state, first_task), (second_request, second_state, second_task) = activations
            assert first_request is second_request is request
            assert len({warmed, first_state, second_state}) == 3
            assert first_task is not second_task
        with pytest.raises(ScopeClosedError):
            await operation(3)


async def test_overlay_direct_handle_and_singleton_provider_keep_their_owners() -> None:
    class Label:
        pass

    class Operation:
        def __init__(self, label: Label):
            self.label = label

        async def read(self) -> Label:
            return self.label

    class Consumer:
        def __init__(self, operation: Operation, provider: Provider[Operation]):
            self.operation = operation
            self.provider = provider

    root, local = Label(), Label()
    builder = ContainerBuilder()
    builder.register(Label, instance=root)
    builder.register(Operation, scope="task_per_call")
    builder.register(Consumer, lifespan="singleton")
    composition = builder.retain_composition()
    async with builder.build() as container:
        overlay_builder = ScopeBuilder(container, composition=composition)
        overlay_builder.register(Label, instance=local)
        async with overlay_builder.build() as overlay:
            direct = overlay.resolve(Operation)
            consumer = overlay.resolve(Consumer)
            assert await direct.read() is local
            assert await consumer.operation.read() is root
        assert await consumer.operation.read() is root
        assert await consumer.provider().read() is root
        with pytest.raises(ScopeClosedError):
            await direct.read()


@pytest.mark.parametrize("bound", [False, True])
async def test_decorated_target_cannot_escape(bound: bool) -> None:
    class Service(Protocol):
        async def export(self) -> object: ...

    class Impl:
        async def export(self) -> object:
            return self.export if bound else self

    class Wrapper:
        def __init__(self, inner: Service):
            self.inner = inner

        async def export(self) -> object:
            return await self.inner.export()

    builder = ContainerBuilder()
    builder.register(Service, Impl, scope="task_per_call")
    builder.register_decorator(Service, Wrapper)
    async with builder.build() as container:
        with pytest.raises(RuntimeError, match="scoped target or bound method"):
            await container.resolve(Service).export()


async def test_active_calls_finish_their_own_cleanup_after_owner_closes() -> None:
    closing = asyncio.Event()
    release = asyncio.Event()
    closed = []

    class Service:
        async def read(self) -> int:
            return 42

    async def service() -> AsyncIterator[Service]:
        instance = Service()
        yield instance
        closing.set()
        await release.wait()
        closed.append(instance)

    builder = ContainerBuilder()
    builder.register(Service, factory=service, scope="task_per_call")
    async with builder.build() as container:
        async with container.new_scope() as owner:
            handle = owner.resolve(Service)
            call = asyncio.create_task(handle.read())
            await asyncio.wait_for(closing.wait(), timeout=5)
        try:
            assert not call.done()
            with pytest.raises(ScopeClosedError):
                await handle.read()
        finally:
            release.set()
            assert await call == 42
        assert len(closed) == 1
