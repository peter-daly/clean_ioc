import asyncio
from contextvars import ContextVar
from typing import Any

import pytest

from clean_ioc import ContainerBuilder, Instrumentation, ResolutionProfiler, ScopeBuilder, ScopeClosedError
from clean_ioc.ext.asgi import (
    ASGIBundle,
    ASGIConnection,
    ASGIIntegrationError,
    CleanIocMiddleware,
    RequestHeaderReader,
    ResponseHeaderWriter,
    get_scope,
)


def _http_scope(path: str, *, method: str = "GET", headers=()) -> dict[str, Any]:
    return {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": method,
        "scheme": "http",
        "path": path,
        "raw_path": path.encode("ascii"),
        "query_string": b"",
        "headers": list(headers),
        "server": ("testserver", 80),
        "client": ("testclient", 50000),
        "root_path": "",
    }


async def _request(app, path: str, *, method: str = "GET", headers=()) -> list[dict[str, Any]]:
    messages: list[dict[str, Any]] = []

    async def receive():
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send(message):
        messages.append(dict(message))

    await app(_http_scope(path, method=method, headers=headers), receive, send)
    return messages


class _LifespanSession:
    def __init__(self, app):
        self.app = app
        self.received: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
        self.sent: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
        self.task: asyncio.Task | None = None

    async def start(self) -> None:
        async def run():
            await self.app(
                {"type": "lifespan", "asgi": {"version": "3.0"}, "state": {}},
                self.received.get,
                self.sent.put,
            )

        self.task = asyncio.create_task(run())
        await self.received.put({"type": "lifespan.startup"})
        assert await self.sent.get() == {"type": "lifespan.startup.complete"}

    async def stop(self) -> None:
        assert self.task is not None
        await self.received.put({"type": "lifespan.shutdown"})
        assert await self.sent.get() == {"type": "lifespan.shutdown.complete"}
        await self.task


def test_asgi_bundle_runs_once_and_declares_framework_independent_boundary_types():
    builder = ContainerBuilder()
    builder.apply_bundle(ASGIBundle())
    builder.apply_bundle(ASGIBundle())
    container = builder.build()

    assert container.has_scope_slot(ASGIConnection)
    assert container.has_scope_slot(ResponseHeaderWriter)
    assert container.has_component(RequestHeaderReader)
    assert len([component for component in container.components if component.service_type is RequestHeaderReader]) == 1


@pytest.mark.asyncio
async def test_middleware_provides_unique_operation_scopes_and_header_adapters():
    scope_ids: list[str] = []

    class BoundaryService:
        def __init__(
            self,
            connection: ASGIConnection,
            request_headers: RequestHeaderReader,
            response_headers: ResponseHeaderWriter,
        ):
            self.connection = connection
            self.request_headers = request_headers
            self.response_headers = response_headers

    builder = ContainerBuilder()
    builder.apply_bundle(ASGIBundle())
    builder.register(BoundaryService)
    container = builder.build()

    async def endpoint(scope, receive, send):
        operation_scope = get_scope(scope)
        scope_ids.append(operation_scope.id)
        service = await operation_scope.resolve_async(BoundaryService)
        assert service.connection.scope is scope
        service.response_headers.write("X-Request-ID", service.request_headers.read("X-Request-ID"))
        await send({"type": "http.response.start", "status": 204, "headers": []})
        await send({"type": "http.response.body", "body": b""})

    app = CleanIocMiddleware(endpoint, root_scope=container)
    first = await _request(app, "/", headers=[(b"x-request-id", b"first")])
    second = await _request(app, "/", headers=[(b"x-request-id", b"second")])

    assert scope_ids[0] != scope_ids[1]
    assert (b"x-request-id", b"first") in first[0]["headers"]
    assert (b"x-request-id", b"second") in second[0]["headers"]


@pytest.mark.asyncio
async def test_operation_and_scope_exit_run_inline_through_the_complete_response():
    events: list[str] = []
    binding = ContextVar("binding", default="caller")
    caller_task = asyncio.current_task()

    class Resource:
        pass

    async def resource_factory():
        events.append("created")
        try:
            yield Resource()
        finally:
            assert asyncio.current_task() is caller_task
            assert binding.get() == "sent"
            events.append("closed")

    builder = ContainerBuilder()
    builder.register(Resource, factory=resource_factory, lifespan="scoped")
    container = builder.build()

    async def endpoint(scope, receive, send):
        assert asyncio.current_task() is caller_task
        assert binding.get() == "caller"
        resource = await get_scope(scope).resolve_async(Resource)
        assert isinstance(resource, Resource)
        await send({"type": "http.response.start", "status": 204, "headers": []})
        await send({"type": "http.response.body", "body": b""})
        assert events == ["created"]

    app = CleanIocMiddleware(endpoint, root_scope=container)

    async def outer(scope, receive, send):
        async def wrapped_send(message):
            assert asyncio.current_task() is caller_task
            binding.set("sent")
            await send(message)

        await app(scope, receive, wrapped_send)
        assert binding.get() == "sent"

    await _request(outer, "/")

    assert events == ["created", "closed"]


@pytest.mark.parametrize("cancel", [False, True], ids=["endpoint-error", "endpoint-cancellation"])
async def test_operation_scope_unwinds_on_endpoint_error_or_cancellation(cancel):
    reached_endpoint = asyncio.Event()
    blocked = asyncio.Event()
    events: list[str] = []
    error = ValueError("endpoint failed")

    class Resource:
        pass

    async def resource_factory():
        try:
            yield Resource()
        finally:
            await asyncio.sleep(0)
            events.append("closed")

    async def endpoint(scope, receive, send):
        await get_scope(scope).resolve_async(Resource)
        if cancel:
            reached_endpoint.set()
            try:
                await blocked.wait()
            except asyncio.CancelledError:
                events.append("cancelled")
                raise
        raise error

    builder = ContainerBuilder()
    builder.register(Resource, factory=resource_factory, lifespan="scoped")
    async with builder.build() as container:
        app = CleanIocMiddleware(endpoint, root_scope=container)
        if cancel:
            request = asyncio.create_task(_request(app, "/"))
            try:
                await asyncio.wait_for(reached_endpoint.wait(), timeout=5)
            finally:
                request.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await request
            assert events == ["cancelled", "closed"]
        else:
            with pytest.raises(ValueError) as raised:
                await _request(app, "/")
            assert raised.value is error
            assert events == ["closed"]


@pytest.mark.asyncio
async def test_lifespan_owns_root_singletons_until_shutdown():
    events: list[str] = []

    class SingletonResource:
        pass

    async def singleton_factory():
        events.append("created")
        try:
            yield SingletonResource()
        finally:
            events.append("closed")

    builder = ContainerBuilder()
    builder.register(SingletonResource, factory=singleton_factory, lifespan="singleton")
    container = builder.build()

    async def endpoint(scope, receive, send):
        await get_scope(scope).resolve_async(SingletonResource)
        await send({"type": "http.response.start", "status": 204, "headers": []})
        await send({"type": "http.response.body", "body": b""})

    async def lifespan_aware_app(scope, receive, send):
        if scope["type"] == "lifespan":
            while True:
                message = await receive()
                if message["type"] == "lifespan.startup":
                    await send({"type": "lifespan.startup.complete"})
                elif message["type"] == "lifespan.shutdown":
                    await send({"type": "lifespan.shutdown.complete"})
                    return
        else:
            await endpoint(scope, receive, send)

    app = CleanIocMiddleware(lifespan_aware_app, root_scope=container)
    lifespan = _LifespanSession(app)
    await lifespan.start()
    await _request(app, "/")

    assert events == ["created"]

    await lifespan.stop()

    assert events == ["created", "closed"]
    with pytest.raises(ScopeClosedError):
        container.new_scope()


def test_get_scope_rejects_an_unwrapped_application():
    with pytest.raises(ASGIIntegrationError, match="Clean IoC operation scope"):
        get_scope(_http_scope("/"))


@pytest.mark.parametrize("scope_type", ["http", "websocket"])
@pytest.mark.parametrize("observed", [False, True])
async def test_operation_isolates_warmed_scoped_cache_but_inherits_inputs_and_singletons(scope_type, observed):
    class Input:
        pass

    class Singleton:
        pass

    class Resource:
        def __init__(self, value: Input, singleton: Singleton):
            self.value = value
            self.singleton = singleton

    closed: list[Resource] = []
    operations: list[Resource] = []

    async def resource_factory(value: Input, singleton: Singleton):
        resource = Resource(value, singleton)
        try:
            yield resource
        finally:
            closed.append(resource)

    builder = ContainerBuilder()
    builder.declare_slot(Input, target="container")
    builder.register(Singleton, lifespan="singleton")
    builder.register(Resource, factory=resource_factory, lifespan="scoped")
    profiler = ResolutionProfiler() if observed else None
    value = Input()

    async def endpoint(scope, receive, send):
        operation = get_scope(scope)
        resource = await operation.resolve_async(Resource)
        assert await operation.resolve_async(Resource) is resource
        async with operation.new_scope() as nested:
            assert await nested.resolve_async(Resource) is resource
        assert resource.value is value
        assert resource.singleton is root.singleton
        operations.append(resource)
        if scope_type == "websocket":
            assert await receive() == {"type": "websocket.connect"}
            await send({"type": "websocket.accept"})
            await send({"type": "websocket.close", "code": 1000})
        else:
            await send({"type": "http.response.start", "status": 204, "headers": []})
            await send({"type": "http.response.body", "body": b""})

    async def receive():
        return {"type": "websocket.connect"}

    messages: list[dict[str, Any]] = []

    async def send(message):
        messages.append(dict(message))

    async with builder.build(instrumentation=Instrumentation(profiler) if profiler else None) as container:
        container.provide(Input, value)
        root = await container.resolve_async(Resource)
        async with container.new_scope() as ordinary:
            assert await ordinary.resolve_async(Resource) is root

        app = CleanIocMiddleware(endpoint, root_scope=container)
        for _ in range(2):
            if scope_type == "websocket":
                await app({"type": "websocket"}, receive, send)
                assert messages == [{"type": "websocket.accept"}, {"type": "websocket.close", "code": 1000}]
                messages.clear()
            else:
                assert (await _request(app, "/"))[0]["status"] == 204
            assert closed == operations

        assert operations[0] is not root
        assert operations[1] is not root
        assert operations[0] is not operations[1]
        if profiler:
            assert any(record.kind == "request" and record.completed >= 3 for record in profiler.report().records)

    assert closed == [*operations, root]


async def test_operation_under_warmed_overlay_child_preserves_resource_owners():
    class RootService:
        pass

    class OverlayService:
        pass

    class CallerInput:
        pass

    class Resource:
        pass

    closed: list[Resource | RootService | OverlayService] = []
    requested: list[Resource] = []

    def root_service_factory():
        service = RootService()
        try:
            yield service
        finally:
            closed.append(service)

    def overlay_service_factory():
        service = OverlayService()
        try:
            yield service
        finally:
            closed.append(service)

    def resource_factory():
        resource = Resource()
        try:
            yield resource
        finally:
            closed.append(resource)

    builder = ContainerBuilder()
    builder.register(RootService, factory=root_service_factory, lifespan="singleton")
    builder.declare_slot(CallerInput, target="scoped")
    composition = builder.retain_composition()
    with builder.build() as container:
        root_service = container.resolve(RootService)
        overlay_builder = ScopeBuilder(container, composition=composition)
        overlay_builder.register(OverlayService, factory=overlay_service_factory, lifespan="singleton")
        overlay_builder.register(Resource, factory=resource_factory, lifespan="scoped")
        with overlay_builder.build() as overlay:
            overlay_service = overlay.resolve(OverlayService)
            with overlay.new_scope() as parent:
                supplied = CallerInput()
                parent.provide(CallerInput, supplied)
                startup_resource = parent.resolve(Resource)

                async def endpoint(scope, receive, send):
                    operation = get_scope(scope)
                    assert operation.resolve(RootService) is root_service
                    assert operation.resolve(OverlayService) is overlay_service
                    assert operation.resolve(CallerInput) is supplied
                    resource = operation.resolve(Resource)
                    assert resource is not startup_resource
                    requested.append(resource)
                    with operation.new_scope() as nested:
                        assert nested.resolve(Resource) is resource
                    assert closed == []
                    await send({"type": "http.response.start", "status": 204, "headers": []})
                    await send({"type": "http.response.body", "body": b""})

                await _request(CleanIocMiddleware(endpoint, root_scope=parent), "/")
                assert len(requested) == 1
                assert closed == requested
                assert parent.resolve(Resource) is startup_resource
            assert closed == [*requested, startup_resource]
        assert closed == [*requested, startup_resource, overlay_service]
    assert closed == [*requested, startup_resource, overlay_service, root_service]
