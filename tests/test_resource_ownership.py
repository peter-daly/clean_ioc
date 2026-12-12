"""Acceptance coverage for compiled resource ownership proofs."""

import asyncio
import gc
import json
import weakref
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager, contextmanager

import pytest

from clean_ioc import (
    ContainerBuilder,
    GraphManifest,
    Instrumentation,
    ResolutionContext,
    ResolutionProfiler,
    RuntimeOwnerKind,
    Scope,
    ScopeBuilder,
    ScopeClosedError,
    all_components,
)
from clean_ioc.cli import main
from clean_ioc.component_filters import with_name
from tests.verification_helpers import present


def test_ownership_report_proves_each_lifespan_and_transient_promotion():
    class TransientResource:
        pass

    class ResolutionResource:
        pass

    class ScopedResource:
        pass

    class SingletonResource:
        pass

    class PromotedResource:
        pass

    class SingletonHost:
        def __init__(self, resource: PromotedResource):
            self.resource = resource

    def resource_factory(service_type):
        @contextmanager
        def factory():
            yield service_type()

        return factory

    builder = ContainerBuilder()
    for service_type, lifespan in (
        (TransientResource, "transient"),
        (ResolutionResource, "per_resolution"),
        (ScopedResource, "scoped"),
        (SingletonResource, "singleton"),
    ):
        builder.register(service_type, factory=resource_factory(service_type), lifespan=lifespan)
    builder.register(PromotedResource, factory=resource_factory(PromotedResource), lifespan="transient")
    builder.register(SingletonHost, lifespan="singleton")
    container_analysis = builder.verify()
    _container = container_analysis.create_runtime()

    report = present(container_analysis.graph).ownership_report()
    assert report is present(container_analysis.graph).ownership_report()
    assert report.is_valid
    by_type = {record.component.service_type: record for record in report.records if record.component.parent is None}
    assert (by_type[TransientResource].cache_owner, by_type[TransientResource].cleanup_owner) == (
        RuntimeOwnerKind.none,
        RuntimeOwnerKind.scope,
    )
    assert (by_type[ResolutionResource].cache_owner, by_type[ResolutionResource].cleanup_owner) == (
        RuntimeOwnerKind.resolution,
        RuntimeOwnerKind.scope,
    )
    assert (by_type[ScopedResource].cache_owner, by_type[ScopedResource].cleanup_owner) == (
        RuntimeOwnerKind.scope,
        RuntimeOwnerKind.scope,
    )
    assert (by_type[SingletonResource].cache_owner, by_type[SingletonResource].cleanup_owner) == (
        RuntimeOwnerKind.singleton,
        RuntimeOwnerKind.singleton,
    )
    promoted = next(
        record
        for record in report.records
        if record.component.service_type is PromotedResource
        and record.component.parent is not None
        and record.component.parent.service_type is SingletonHost
    )
    assert promoted.cleanup_owner is RuntimeOwnerKind.singleton
    assert promoted.owner_component is not None
    assert promoted.owner_component.service_type is SingletonHost


def test_transient_cleanup_follows_inherited_root_singleton_owner_from_overlay_descendant():
    class Resource:
        pass

    class SingletonHost:
        def __init__(self, resource: Resource):
            self.resource = resource

    events: list[str] = []

    @contextmanager
    def resource_factory():
        events.append("enter")
        try:
            yield Resource()
        finally:
            events.append("exit")

    builder = ContainerBuilder()
    builder.register(Resource, factory=resource_factory, lifespan="transient")
    builder.register(SingletonHost, lifespan="singleton")
    container_composition = builder.retain_composition()
    container = builder.build()
    overlay_builder = ScopeBuilder(container, composition=container_composition)

    class OverlayMarker:
        pass

    overlay_builder.register(OverlayMarker)
    overlay = overlay_builder.build()
    nested = overlay.new_scope()

    nested.resolve(SingletonHost)
    nested._close()
    overlay._close()
    assert events == ["enter"]
    container._close()
    assert events == ["enter", "exit"]


def test_transient_cleanup_follows_overlay_singleton_owner_from_nested_scope():
    class Resource:
        pass

    class OverlayHost:
        def __init__(self, resource: Resource):
            self.resource = resource

    events: list[str] = []

    @contextmanager
    def resource_factory():
        events.append("enter")
        try:
            yield Resource()
        finally:
            events.append("exit")

    root_builder = ContainerBuilder()
    root_composition = root_builder.retain_composition()
    root = root_builder.build()
    builder = ScopeBuilder(root, composition=root_composition)
    builder.register(Resource, factory=resource_factory, lifespan="transient")
    builder.register(OverlayHost, lifespan="singleton")
    overlay = builder.build()
    nested = overlay.new_scope()

    nested.resolve(OverlayHost)
    nested._close()
    root._close()
    assert events == ["enter"]
    overlay._close()
    assert events == ["enter", "exit"]


@pytest.mark.parametrize("observed", [False, True])
def test_sibling_and_nested_overlays_keep_their_own_singleton_lifetimes(observed):
    class RootSingleton:
        pass

    class LocalSingleton:
        pass

    class RequestState:
        pass

    closed = []

    def make_overlay(parent, composition, label):
        @contextmanager
        def resource():
            try:
                yield LocalSingleton()
            finally:
                closed.append(label)

        builder = ScopeBuilder(parent, composition=composition)
        builder.register(LocalSingleton, factory=resource, lifespan="singleton", name=label)
        overlay_composition = builder.retain_composition()
        return builder.build(), overlay_composition

    builder = ContainerBuilder().set_provider_roots(())
    builder.register(RootSingleton, lifespan="singleton")
    builder.register(RequestState, lifespan="scoped")
    composition = builder.retain_composition()
    instrumentation = Instrumentation(ResolutionProfiler(sample_durations=0)) if observed else None
    with builder.build(instrumentation=instrumentation) as root, root.new_scope() as parent:
        root_singleton = root.resolve(RootSingleton)
        state = parent.resolve(RequestState)
        with parent.new_scope() as existing_child:
            left, left_composition = make_overlay(parent, composition, "left")
            right, _ = make_overlay(parent, composition, "right")
            with right, right.new_scope() as right_child:
                right_value = right_child.resolve(LocalSingleton, filter=with_name("right"))
                with left, left.new_scope() as left_child:
                    left_value = left_child.resolve(LocalSingleton, filter=with_name("left"))
                    nested, _ = make_overlay(left, left_composition, "nested")
                    with nested, nested.new_scope() as nested_child:
                        nested_value = nested_child.resolve(LocalSingleton, filter=with_name("nested"))
                        assert len({left_value, right_value, nested_value}) == 3
                        assert all(
                            child.resolve(RootSingleton) is root_singleton
                            for child in (left_child, right_child, nested_child)
                        )
                        assert set(nested.resolve(list[LocalSingleton], filter=all_components)) == {
                            left_value,
                            nested_value,
                        }
                    assert closed == ["nested"]
                    assert left.resolve(list[LocalSingleton], filter=all_components) == [left_value]
                left.__exit__()
                assert closed == ["nested", "left"]
                assert right.resolve(list[LocalSingleton], filter=all_components) == [right_value]
                assert existing_child.resolve(RequestState) is state
                left_ref, nested_ref = weakref.ref(left), weakref.ref(nested)
                del left, left_child, nested, nested_child
                gc.collect()
                assert left_ref() is None and nested_ref() is None
            assert closed == ["nested", "left", "right"]


def test_scoped_component_owns_transient_cleanup_at_scope_boundary():
    class Resource:
        pass

    class Repository:
        def __init__(self, resource: Resource):
            self.resource = resource

    events: list[str] = []

    @contextmanager
    def resource_factory():
        events.append("enter")
        try:
            yield Resource()
        finally:
            events.append("exit")

    builder = ContainerBuilder()
    builder.register(Resource, factory=resource_factory, lifespan="transient")
    builder.register(Repository, lifespan="scoped")
    container = builder.build()

    with container.new_scope() as scope:
        scope.resolve(Repository)
        assert events == ["enter"]
    assert events == ["enter", "exit"]


@pytest.mark.asyncio
async def test_async_transient_cleanup_is_promoted_to_singleton_owner():
    class Resource:
        pass

    class Host:
        def __init__(self, resource: Resource):
            self.resource = resource

    events: list[str] = []

    @asynccontextmanager
    async def resource_factory():
        events.append("enter")
        try:
            yield Resource()
        finally:
            events.append("exit")

    builder = ContainerBuilder()
    builder.register(Resource, factory=resource_factory, lifespan="transient")
    builder.register(Host, lifespan="singleton")
    container = builder.build()
    child = container.new_scope()
    await child.resolve_async(Host)
    await child._close_async()
    assert events == ["enter"]
    await container._close_async()
    assert events == ["enter", "exit"]


@pytest.mark.asyncio
@pytest.mark.parametrize("observed", [False, True])
async def test_concurrent_async_root_activation_uses_each_compiled_singleton_owner(observed):
    class Service:
        pass

    events: list[str] = []

    def service_factory(label):
        @asynccontextmanager
        async def factory():
            events.append(f"enter:{label}")
            try:
                yield Service()
            finally:
                events.append(f"exit:{label}")

        return factory

    root_builder = ContainerBuilder()
    root_builder.register(Service, factory=service_factory("root"), lifespan="singleton", name="root")
    root_composition = root_builder.retain_composition()
    instrumentation = Instrumentation(ResolutionProfiler(sample_durations=0)) if observed else None
    root = root_builder.build(instrumentation=instrumentation)
    overlay_builder = ScopeBuilder(root, composition=root_composition)
    overlay_builder.register(Service, factory=service_factory("overlay"), lifespan="singleton", name="overlay")
    overlay = overlay_builder.build()
    child = overlay.new_scope()

    services = await child.resolve_async(list[Service], filter=all_components)
    assert len(services) == 2
    await child._close_async()
    await overlay._close_async()
    assert "exit:overlay" in events
    assert "exit:root" not in events
    await root._close_async()
    assert events[-1] == "exit:root"
    await overlay._close_async()
    await root._close_async()
    assert events.count("exit:overlay") == events.count("exit:root") == 1


@pytest.mark.parametrize(
    ("dependency", "lifespan", "code"),
    (
        (ResolutionContext, "scoped", "captive-resolution-context"),
        (ResolutionContext, "singleton", "captive-resolution-context"),
        (Scope, "singleton", "captive-runtime-scope"),
    ),
)
def test_runtime_context_capture_has_specific_diagnostic(dependency, lifespan, code):
    class Service:
        def __init__(self, runtime: dependency):
            self.runtime = runtime

    builder = ContainerBuilder()
    builder.register(Service, lifespan=lifespan)

    raised_analysis = builder.verify()
    assert not raised_analysis.is_valid

    report = raised_analysis
    assert report is not None
    issue = report.errors[0]
    assert issue.code == code
    assert issue.path[0].endswith("Service")
    assert issue.path[-1].endswith(dependency.__name__)


@pytest.mark.parametrize(
    ("context_type", "lifespan", "code"),
    [(ResolutionContext, "scoped", "captive-resolution-context"), (Scope, "singleton", "captive-runtime-scope")],
)
def test_runtime_context_matching_accepts_equal_annotation_types(context_type, lifespan, code):
    class ContextAliasType(type):
        def __eq__(cls, other):
            return other is cls or other is context_type

        def __hash__(cls):
            return hash(context_type)

    class ContextAlias(metaclass=ContextAliasType):
        pass

    class Service:
        def __init__(self, context: ContextAlias):
            self.context = context

    builder = ContainerBuilder()
    builder.register(Service, lifespan="transient")
    with builder.build() as container, container.new_scope() as scope:
        injected = scope.resolve(Service).context
        if context_type is Scope:
            assert injected is scope
        else:
            assert isinstance(injected, ResolutionContext)

    builder = ContainerBuilder()
    builder.register(Service, lifespan=lifespan)
    with builder.verify() as report:
        assert [issue.code for issue in report.errors] == [code]


@pytest.mark.parametrize("edge", ("transient", "decorator", "collection", "pre_configuration"))
def test_resolution_context_capture_is_transitively_validated_across_edges(edge):
    class ContextUser:
        def __init__(self, context: ResolutionContext):
            self.context = context

    class Service:
        pass

    builder = ContainerBuilder()
    if edge == "transient":

        class Host(Service):
            def __init__(self, user: ContextUser):
                self.user = user

        builder.register(ContextUser, lifespan="transient")
        builder.register(Service, Host, lifespan="singleton")
    elif edge == "decorator":

        class Decorator(Service):
            def __init__(self, child: Service, context: ResolutionContext):
                self.child = child
                self.context = context

        builder.register(Service, lifespan="scoped")
        builder.register_decorator(Service, Decorator, decorated_arg="child")
    elif edge == "collection":

        class Host(Service):
            def __init__(self, users: list[ContextUser]):
                self.users = users

        builder.register(ContextUser, lifespan="transient")
        builder.register(Service, Host, lifespan="singleton")
    else:

        def configure(context: ResolutionContext) -> None:
            del context

        builder.register(Service, lifespan="transient")
        builder.pre_configure(Service, configure)

    raised_analysis = builder.verify()
    assert not raised_analysis.is_valid
    report = raised_analysis
    assert report is not None
    assert report.errors[0].code == "captive-resolution-context"


def test_runtime_contexts_remain_valid_for_short_lived_components():
    class Target:
        pass

    class ResolutionLocal:
        def __init__(self, context: ResolutionContext):
            self.context = context
            self.target = context.resolve(Target)

    class ScopedLocal:
        def __init__(self, scope: Scope):
            self.scope = scope

    builder = ContainerBuilder()
    builder.register(Target, lifespan="transient")
    builder.register(ResolutionLocal, lifespan="per_resolution")
    builder.register(ScopedLocal, lifespan="scoped")
    container = builder.build()
    scope = container.new_scope()

    resolution_local = scope.resolve(ResolutionLocal)
    assert isinstance(resolution_local.target, Target)
    with pytest.raises(ScopeClosedError):
        resolution_local.context.resolve(Target)
    assert scope.resolve(ScopedLocal).scope is scope


def test_cleanup_attempts_every_finalizer_and_aggregates_in_finalization_order():
    class First:
        pass

    class Second:
        pass

    events: list[str] = []

    def failing_factory(service_type, label):
        def factory():
            try:
                yield service_type()
            finally:
                events.append(label)
                raise ValueError(label)

        return factory

    builder = ContainerBuilder()
    builder.register(First, factory=failing_factory(First, "first"), lifespan="scoped")
    builder.register(Second, factory=failing_factory(Second, "second"), lifespan="scoped")
    scope = builder.build().new_scope()
    scope.resolve(First)
    scope.resolve(Second)

    with pytest.raises(ExceptionGroup) as raised:
        scope._close()
    assert events == ["second", "first"]
    assert [str(error) for error in raised.value.exceptions] == ["second", "first"]
    scope._close()


def test_one_cleanup_failure_is_reraised_unchanged():
    class Resource:
        pass

    failure = ValueError("same object")

    def resource_factory():
        try:
            yield Resource()
        finally:
            raise failure

    builder = ContainerBuilder()
    builder.register(Resource, factory=resource_factory, lifespan="scoped")
    scope = builder.build().new_scope()
    scope.resolve(Resource)

    with pytest.raises(ValueError) as raised:
        scope._close()
    assert raised.value is failure


@pytest.mark.asyncio
async def test_async_cleanup_attempts_every_finalizer_and_aggregates():
    class First:
        pass

    class Second:
        pass

    events: list[str] = []

    def failing_factory(service_type, label):
        @asynccontextmanager
        async def factory():
            try:
                yield service_type()
            finally:
                await asyncio.sleep(0)
                events.append(label)
                raise ValueError(label)

        return factory

    builder = ContainerBuilder()
    builder.register(First, factory=failing_factory(First, "first"), lifespan="scoped")
    builder.register(Second, factory=failing_factory(Second, "second"), lifespan="scoped")
    scope = builder.build().new_scope()
    await scope.resolve_async(First)
    await scope.resolve_async(Second)

    with pytest.raises(ExceptionGroup) as raised:
        await scope._close_async()
    assert events == ["second", "first"]
    assert [str(error) for error in raised.value.exceptions] == ["second", "first"]


@pytest.mark.asyncio
async def test_sync_close_reports_async_cleanup_and_continues_sync_cleanup():
    class SyncResource:
        pass

    class AsyncResource:
        pass

    events: list[str] = []

    @contextmanager
    def sync_factory():
        try:
            yield SyncResource()
        finally:
            events.append("sync")

    @asynccontextmanager
    async def async_factory():
        try:
            yield AsyncResource()
        finally:
            events.append("async")

    builder = ContainerBuilder()
    builder.register(SyncResource, factory=sync_factory, lifespan="scoped")
    builder.register(AsyncResource, factory=async_factory, lifespan="scoped")
    scope = builder.build().new_scope()
    scope.resolve(SyncResource)
    await scope.resolve_async(AsyncResource)

    with pytest.raises(RuntimeError, match="Async finalizer requires async context management"):
        scope._close()
    assert events == ["sync"]


def test_closed_scope_rejects_runtime_operations_and_saved_resolution_context():
    class Service:
        def __init__(self, context: ResolutionContext):
            self.context = context

    class Request:
        pass

    builder = ContainerBuilder()
    builder.declare_slot(Request, target="scoped")
    builder.register(Service, lifespan="transient")
    composition = builder.retain_composition()
    scope = builder.build().new_scope().provide(Request, Request())
    context = scope.resolve(Service).context
    scope._close()

    operations = (
        lambda: scope.resolve(Service),
        lambda: asyncio.run(scope.resolve_async(Service)),
        lambda: scope.provide(Request, Request()),
        scope.new_scope,
        lambda: ScopeBuilder(scope, composition=composition),
        lambda: context.resolve(Service),
        lambda: asyncio.run(context.resolve_async(Service)),
    )
    for operation in operations:
        with pytest.raises(ScopeClosedError):
            operation()
    scope._close()


@pytest.mark.parametrize("observed", [False, True])
def test_parent_close_does_not_close_an_independent_child_scope(observed):
    class Service:
        pass

    container = ContainerBuilder()
    container.register(Service, lifespan="transient")
    instrumentation = Instrumentation(ResolutionProfiler(sample_durations=0)) if observed else None
    with container.build(instrumentation=instrumentation) as parent, parent.new_scope() as child:
        parent.__exit__()
        assert isinstance(child.resolve(Service), Service)


def test_concurrent_singleton_activation_registers_one_promoted_finalizer():
    class Resource:
        pass

    class Host:
        def __init__(self, resource: Resource):
            self.resource = resource

    events: list[str] = []

    @contextmanager
    def resource_factory():
        events.append("enter")
        try:
            yield Resource()
        finally:
            events.append("exit")

    builder = ContainerBuilder()
    builder.register(Resource, factory=resource_factory, lifespan="transient")
    builder.register(Host, lifespan="singleton")
    container = builder.build()
    children = [container.new_scope() for _ in range(8)]
    with ThreadPoolExecutor(max_workers=8) as executor:
        values = list(executor.map(lambda scope: scope.resolve(Host), children))
    assert all(value is values[0] for value in values)
    assert events == ["enter"]
    container._close()
    assert events == ["enter", "exit"]


def test_manifest_serializes_ownership_deterministically_without_a_version():
    class Service:
        pass

    graph = ContainerBuilder()
    graph.register(Service, lifespan="singleton")
    container_analysis = graph.verify()
    _container = container_analysis.create_runtime()
    manifest = present(container_analysis.graph).manifest()
    equivalent = ContainerBuilder()
    equivalent.register(Service, lifespan="singleton")
    equivalent_container_analysis = equivalent.verify()
    _equivalent_container = equivalent_container_analysis.create_runtime()
    assert (
        present(container_analysis.graph).ownership_report().to_json()
        == present(equivalent_container_analysis.graph).ownership_report().to_json()
    )
    current = manifest.to_dict()
    assert "schema_version" not in current
    assert current["roots"][0]["cache_owner"] == "singleton"
    assert current["roots"][0]["cleanup_owner"] == "singleton"
    assert current["roots"][0]["owner_path"] is None

    baseline = GraphManifest.from_json(present(equivalent_container_analysis.graph).manifest().to_json())
    assert baseline.to_dict() == current
    assert baseline.fingerprint == manifest.fingerprint
    assert manifest.diff(baseline).is_empty


def test_reports_and_manifests_are_redacted_and_cli_renders_ownership(capsys):
    class Secret:
        pass

    class Service:
        def __init__(self, secret: Secret):
            self.secret = secret

    builder = ContainerBuilder()
    secret_id = builder.register(Secret, instance=Secret())
    service_id = builder.register(Service, arguments={"secret": "top-secret"})
    container_analysis = builder.verify(build_args={"credential": "do-not-serialize"})
    _container = container_analysis.create_runtime()

    rendered = present(container_analysis.graph).ownership_report().to_json()
    manifest = present(container_analysis.graph).manifest().to_json()
    for forbidden in (
        "top-secret",
        "credential",
        "do-not-serialize",
        "owner_token",
        "finalizer",
        secret_id,
        service_id,
    ):
        assert forbidden not in rendered
        assert forbidden not in manifest

    assert main(["ownership", "tests.tooling_targets:valid_builder", "--format", "json"]) == 0
    output = json.loads(capsys.readouterr().out)
    assert output["valid"] is True
    assert output["records"]
