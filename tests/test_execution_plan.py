"""Direct execution finalization, detached analysis projection and owner lifetimes."""

import gc
import weakref
from collections.abc import AsyncIterator, Iterator, Mapping
from contextlib import AsyncExitStack, ExitStack, asynccontextmanager, contextmanager
from dataclasses import fields
from typing import Generic, TypeVar, get_type_hints

import pytest

import clean_ioc.container as compiler
from clean_ioc import (
    BuilderAlreadyBuiltError,
    CompilationBudget,
    CompilationProfiler,
    ContainerBuilder,
    ContainerBuildError,
    Expose,
    Instrumentation,
    Provider,
    ProviderMapGroup,
    ResolutionProfiler,
    ScopeBuilder,
    ScopeClosedError,
    Tag,
    VerificationRuntimeUnavailableError,
    WarmupPlan,
    WarmupTarget,
    _activation,
    _plans,
)
from tests.verification_helpers import present


class Leaf:
    pass


class Service:
    def __init__(self, leaf: Leaf):
        self.leaf = leaf


def builder():
    result = ContainerBuilder().set_provider_roots(())
    result.register(Leaf, lifespan="singleton", root_policy="dependency_only")
    result.register(Service)
    return result


def forbid(*args, **kwargs):
    raise AssertionError("An analysis owner or finalizer was constructed during execution")


@pytest.mark.parametrize("operation", ["build", "verify"])
def test_builders_declare_and_preview_before_creating_runtime_owners(monkeypatch, operation):
    item = TypeVar("item")

    class Handler(Generic[item]):
        pass

    class LeafHandler(Handler[Leaf]):
        def __init__(self, label: str = ""):
            self.label = label

    class Endpoint:
        def __init__(self, handler: Handler[Leaf]):
            self.handler = handler

    created_owners = []
    init_owner = compiler._RuntimeOwner.__init__

    def record_owner(owner):
        init_owner(owner)
        created_owners.append(owner)

    monkeypatch.setattr(compiler._RuntimeOwner, "__init__", record_owner)

    source = ContainerBuilder().set_provider_roots(())
    composition = source.retain_composition()
    leaf = Leaf()
    leaf_id = source.register(Leaf, instance=leaf)
    boundary = source.create_boundary("private", exposes=(Expose(Endpoint),))
    endpoint_id = boundary.register(Endpoint)
    boundary.register_subclasses(Handler)
    handler_id = boundary.get_component_id(Handler[Leaf])
    assert handler_id is not None
    assert boundary.get_component_ids(LeafHandler) == [handler_id]
    boundary.patch_component(Handler[Leaf], handler_id, arguments={"label": "patched"})
    assert source.get_component_ids(Endpoint) == [endpoint_id]
    assert not source.has_component(Handler[Leaf])
    assert created_owners == []

    with ExitStack() as stack:

        def compile_runtime(builder):
            if operation == "verify":
                owner_count = len(created_owners)
                report = stack.enter_context(builder.verify())
                assert report.is_valid, report.to_text()
                assert len(created_owners) == owner_count
                return report.create_runtime()
            return stack.enter_context(builder.build())

        parent = compile_runtime(source)
        assert {component.id for component in parent.components} == {leaf_id, endpoint_id}
        assert {record.id for record in parent.selected_registrations} == {leaf_id, endpoint_id, handler_id}
        handler = parent.resolve(Endpoint).handler
        assert isinstance(handler, LeafHandler)
        assert handler.label == "patched"
        assert source._registration_store is boundary._registration_store is None

        overlay = ScopeBuilder(parent, composition=composition).set_provider_roots(())
        service_id = overlay.register(Service)
        assert overlay.get_component_ids(Leaf) == [leaf_id]
        assert created_owners == [parent]
        child = compile_runtime(overlay)
        assert created_owners == [parent, child]
        assert {component.id for component in child.components} == {leaf_id, endpoint_id, service_id}
        assert {record.id for record in child.selected_registrations} == {leaf_id, endpoint_id, handler_id, service_id}
        assert child.resolve(Service).leaf is parent.resolve(Leaf) is leaf
        inherited_handler = child.resolve(Endpoint).handler
        assert isinstance(inherited_handler, LeafHandler)
        assert inherited_handler.label == "patched"
        assert overlay._registration_store is None


@pytest.mark.parametrize("operation", ["build", "verify"])
@pytest.mark.parametrize("observed", [False, True])
@pytest.mark.parametrize("async_factories", [False, True])
async def test_compiled_factory_strategies_activate_and_finalize_the_pipeline(
    monkeypatch, operation, observed, async_factories
):
    events = []

    class Dependency:
        def __init__(self):
            events.append("constructor")

    class Value:
        pass

    class Product:
        pass

    def value() -> Value:
        events.append("factory")
        return Value()

    async def async_value() -> Value:
        return value()

    def product(dependency: Dependency, supplied: Value) -> Iterator[Product]:
        assert isinstance(dependency, Dependency)
        assert isinstance(supplied, Value)
        events.append("product enter")
        yield Product()
        events.append("product exit")

    async def async_product(dependency: Dependency, supplied: Value) -> AsyncIterator[Product]:
        with contextmanager(product)(dependency, supplied) as result:
            yield result

    def decorate(inner: Product) -> Iterator[Product]:
        events.append("decorator enter")
        yield inner
        events.append("decorator exit")

    async def async_decorate(inner: Product) -> AsyncIterator[Product]:
        with contextmanager(decorate)(inner) as result:
            yield result

    @contextmanager
    def configure() -> Iterator[None]:
        events.append("configure enter")
        yield
        events.append("configure exit")

    finalizer_contexts = []
    add_finalizer = compiler._RuntimeResolutionContext.add_finalizer

    def record_finalizer(context, owner, finalizer):
        add_finalizer(context, owner, finalizer)
        finalizer_contexts.append(context)

    monkeypatch.setattr(compiler._RuntimeResolutionContext, "add_finalizer", record_finalizer)

    source = ContainerBuilder().set_provider_roots(())
    source.register(Dependency, lifespan="scoped")
    source.register(Value, factory=async_value if async_factories else value, lifespan="scoped")
    source.register(Product, factory=async_product if async_factories else product, lifespan="scoped")
    source.register_decorator(
        Product, asynccontextmanager(async_decorate) if async_factories else contextmanager(decorate)
    )
    source.pre_configure(Product, configure)
    instrumentation = Instrumentation(ResolutionProfiler()) if observed else None

    activation_events = ["configure enter", "constructor", "factory", "product enter", "decorator enter"]
    async with AsyncExitStack() as stack:
        if operation == "verify":
            report = stack.enter_context(source.verify())
            report.assert_valid()
            runtime = report.create_runtime(instrumentation=instrumentation)
        else:
            runtime = source.build(instrumentation=instrumentation)
        await stack.enter_async_context(runtime)
        assert events == []
        assert finalizer_contexts == []
        step = runtime._plan.default_roots[Product].step
        assert isinstance(step, compiler._RegistrationStep)
        expected = _activation.AsyncGeneratorActivator if async_factories else _activation.GeneratorActivator
        assert step.registration.activator_class is expected
        assert step.decorators[0].source.activator_class is _activation.FactoryActivator
        assert step.pre_configurations[0].activator_class is _activation.FactoryActivator

        body_error = ValueError("scope body")
        with pytest.raises(ValueError) as caught:
            async with runtime.new_scope() as child:
                if async_factories:
                    with pytest.raises(RuntimeError, match="requires resolve_async"):
                        child.resolve(Product)
                    assert events == []
                    resolved = await child.resolve_async(Product)
                    assert await child.resolve_async(Product) is resolved
                else:
                    resolved = child.resolve(Product)
                    assert child.resolve(Product) is resolved
                assert isinstance(resolved, Product)
                assert events == activation_events
                configure_context, product_context, decorator_context = finalizer_contexts
                assert configure_context is product_context is decorator_context
                assert product_context.scope is child
                assert not product_context.active
                raise body_error
        assert caught.value is body_error
        assert events == [*activation_events, "decorator exit", "product exit"]
    assert events == [*activation_events, "decorator exit", "product exit", "configure exit"]


def test_declaration_order_and_lookup_keys_survive_inspection_and_build():
    class Contract:
        pass

    class Implementation(Contract):
        pass

    source = ContainerBuilder().set_provider_roots(())
    implementation_id = source.register(Contract, Implementation)
    factory_id = source.register(Contract, factory=Implementation)
    instance = Implementation()
    instance_id = source.register(Contract, instance=instance)
    assert source.get_component_ids(Contract) == [instance_id, factory_id, implementation_id]
    assert source.get_component_ids(Implementation) == [implementation_id]
    source.patch_component(Contract, implementation_id, tags=(Tag("source", "patched"),))

    with source.build() as runtime:
        assert runtime.resolve(Contract) is instance
        assert runtime.resolve(Implementation) is not instance
        assert [component.id for component in runtime.components if component.service_type is Contract] == [
            instance_id,
            factory_id,
            implementation_id,
        ]
        implementation = next(component for component in runtime.components if component.service_type is Implementation)
        assert implementation.id == implementation_id
        assert implementation.tags == (Tag("source", "patched"),)


@pytest.mark.parametrize("rules", [False, True])
@pytest.mark.parametrize("profile", [False, True])
def test_ordinary_build_does_not_construct_rich_plan_graph_report_or_finalize(monkeypatch, rules, profile):
    source = builder()
    source.create_boundary("private").register(bytes, instance=b"private")
    if rules:
        source.add_validation_rule(forbid)
    for cls in (compiler._PlanSet, compiler.CompiledGraph, compiler.VerificationReport):
        monkeypatch.setattr(cls, "__init__", forbid)
    monkeypatch.setattr(_plans, "_graph_roots", forbid)
    for name in ("_finalize_plan", "_compile_with_report", "_census_inventory"):
        monkeypatch.setattr(compiler, name, forbid)
    with source.build(profile=CompilationProfiler() if profile else None) as runtime:
        assert type(runtime._plan) is compiler._ExecutionPlan
        assert isinstance(runtime.resolve(Service).leaf, Leaf)
        with runtime.new_scope() as scope:
            assert scope._plan is runtime._plan
            assert scope.resolve(Service).leaf is runtime.resolve(Service).leaf
        assert not {"compiled_graph", "build_report", "_blueprint", "validation_rules", "root_candidates"} & {
            field.name for field in fields(runtime._plan)
        }


def test_plan_type_hints_resolve():
    assert get_type_hints(_plans._RootPlan)["step"] is compiler._Step
    assert get_type_hints(_plans._ExecutionPlan)["required_container_slots"] == tuple[compiler._SlotInput, ...]
    assert get_type_hints(_plans._PlanSet)["compiled_graph"] == compiler.CompiledGraph | None


def test_selected_catalogue_includes_private_map_decorator_and_deferred_targets():
    item = TypeVar("item")

    class Handler:
        pass

    class ClosedHandler(Handler, Generic[item]):
        pass

    class Wrapper:
        def __init__(self, inner: Handler, leaf: Leaf):
            self.inner, self.leaf = inner, leaf

    class Dispatcher:
        def __init__(self, handlers: Mapping[str, Provider[Handler]]):
            self.handlers = handlers

    group = ProviderMapGroup("handlers", str, Handler)
    source = ContainerBuilder().set_provider_roots(())
    boundary = source.create_boundary("private", exposes=(Expose(Dispatcher),))
    selected = boundary.register(
        Handler,
        ClosedHandler[int],
        name="chosen",
        tags=[Tag("kind", "selected")],
        root_policy="dependency_only",
        contributes={group: "chosen"},
    )
    unused = boundary.register(Handler, ClosedHandler[str], root_policy="dependency_only")
    leaf = boundary.register(Leaf, root_policy="dependency_only")
    wrapper = boundary.register_decorator(Handler, Wrapper, decorated_arg="inner")
    boundary.register_provider_map(group, root_policy="dependency_only")
    boundary.register(Dispatcher)
    with source.build() as runtime:
        catalogue = runtime.selected_registrations
        ids = {record.id for record in catalogue}
        assert {selected, leaf, wrapper} <= ids
        assert unused not in ids
        info = next(record for record in catalogue if record.id == selected)
        assert info.implementation_type == ClosedHandler[int]
        assert info.name == "chosen"
        assert info.tags == (Tag("kind", "selected"),)
        assert not runtime.has_component(Handler)
        target = runtime.resolve(Dispatcher).handlers["chosen"]()
        assert isinstance(target, Wrapper)
        assert isinstance(target.inner, ClosedHandler)
        assert isinstance(target.leaf, Leaf)


def test_warmup_binding_needs_no_rich_graph_and_never_activates_implicitly(monkeypatch):
    calls = []
    source = builder()
    source.pre_configure(Service, lambda: calls.append("configure"))
    source.add_warmup_plan(WarmupPlan("start", [WarmupTarget(Service), WarmupTarget(Service)]))
    monkeypatch.setattr(compiler.CompiledGraph, "__init__", forbid)
    monkeypatch.setattr(compiler, "_finalize_plan", forbid)
    with source.build() as runtime:
        assert calls == []
        report = runtime.warmup("start")
        assert report.is_valid
        assert calls == ["configure"]


def test_analysis_projection_outlives_rich_result_without_retaining_it():
    source = builder()
    result = source.verify()
    graph = weakref.ref(result.graph)
    result_ref = weakref.ref(result)
    runtime = result.create_runtime()
    assert runtime._plan.graph is not result.graph.roots[0].component._graph
    assert runtime.components[0].dependencies[0].parent.occurrence_id == runtime.components[0].occurrence_id
    assert runtime.components[0].dependencies[0].parent._graph is runtime._plan.graph
    del result
    gc.collect()
    assert result_ref() is None
    assert graph() is None
    assert isinstance(runtime.resolve(Service).leaf, Leaf)
    runtime.__exit__(None, None, None)


def test_each_analysis_runtime_has_independent_singleton_and_shared_local_preconfiguration_state():
    calls = []

    class Other:
        pass

    source = builder()
    source.register(Other)
    source.pre_configure((Service, Other), lambda: calls.append("configure"))
    with source.verify() as result:
        first, second = result.create_runtime(), result.create_runtime()
        assert calls == []
        assert first.resolve(Service).leaf is not second.resolve(Service).leaf
        assert calls == ["configure", "configure"]
        first.resolve(Other)
        second.resolve(Other)
        with first.new_scope() as child:
            child.resolve(Service)
            child.resolve(Other)
        assert calls == ["configure", "configure"]
        assert first._plan.graph is second._plan.graph is result._runtime._plan.graph


def test_scope_analysis_borrows_actual_parent_owners_and_keeps_child_state_independent():
    calls, closed = [], []

    class Child:
        def __init__(self, leaf: Leaf):
            self.leaf = leaf

    @contextmanager
    def leaf():
        try:
            yield Leaf()
        finally:
            closed.append("parent")

    source = ContainerBuilder().set_provider_roots(())
    source.register(Leaf, factory=leaf, lifespan="singleton")
    source.pre_configure(Leaf, lambda: calls.append("parent"))
    with source.verify() as parent_result:
        parent = parent_result.create_runtime()
        overlay = ScopeBuilder(parent, composition=present(parent_result.composition))
        overlay.set_provider_roots(())
        overlay.register(Child, lifespan="scoped")
        overlay.pre_configure(Child, lambda: calls.append("child"))
        with overlay.verify() as result:
            assert calls == []
            first, second = result.create_runtime(), result.create_runtime()
            one, two = first.resolve(Child), second.resolve(Child)
            assert one is not two
            assert one.leaf is two.leaf is parent.resolve(Leaf)
            assert calls == ["child", "parent", "child"]
            assert closed == []
        assert not parent._closed
        assert closed == []
    assert closed == ["parent"]


def test_completed_execution_survives_inspection_only_boundary_failure():
    class Missing:
        pass

    class Broken:
        def __init__(self, missing: Missing):
            pass

    source = builder()
    source.create_boundary("private").register(Broken)
    source.add_validation_rule(forbid)
    with source.verify() as result:
        assert result.emission_complete
        assert not result.complete
        assert result.graph is None
        assert result.partial_graph is not None
        assert [outcome.status for outcome in result.rule_outcomes] == ["unavailable"]
        assert Broken not in {entry.service_type for entry in result.selected_registrations}
        with result.create_runtime() as runtime:
            assert isinstance(runtime.resolve(Service).leaf, Leaf)
            assert not runtime.has_component(Broken)


def test_primary_emission_failure_cannot_be_replaced_by_diagnostic_retry():
    calls = []

    def select(component):
        calls.append(component)
        if len(calls) == 1:
            raise ValueError("first attempt")
        return True

    source = ContainerBuilder().set_provider_roots(())
    source.register(Leaf, when=select)
    result = source.verify()
    assert not result.emission_complete
    assert present(result.partial_graph).inconsistent_retries
    with pytest.raises(VerificationRuntimeUnavailableError):
        result.create_runtime()


def test_runtime_creation_and_report_reads_do_not_replay_selection_or_warmup_filters():
    calls = []
    source = ContainerBuilder().set_provider_roots(())
    source.register(Leaf, when=lambda component: calls.append("selection") or True)
    source.add_warmup_plan(WarmupPlan("start", [WarmupTarget(Leaf, filter=lambda c: calls.append("warmup") or True)]))
    result = source.verify()
    captured = tuple(calls)
    assert captured.count("warmup") == 1
    for _ in range(2):
        result.to_json()
        result.to_text()
        with result.create_runtime() as runtime:
            runtime.resolve(Leaf)
    assert tuple(calls) == captured
    result.close()


@pytest.mark.parametrize("operation", ["build", "verify"])
def test_consumed_builder_and_retained_boundary_release_declaration_callbacks(operation):
    class Rule:
        def __call__(self, context):
            return ()

    source = builder()
    boundary = source.create_boundary("private")
    rule = Rule()
    reference = weakref.ref(rule)
    source.add_validation_rule(rule)
    boundary.add_validation_rule(rule)
    del rule
    result = getattr(source, operation)()
    if operation == "verify":
        result.close()
        del result
    gc.collect()
    assert reference() is None
    assert source._registration_store is None
    assert boundary._registration_store is None
    assert source._boundaries == []
    with pytest.raises(BuilderAlreadyBuiltError):
        boundary.register(bytes)


@pytest.mark.parametrize("failure", ["wiring", "budget", "cancel"])
def test_failed_admitted_build_releases_declarations_and_never_allocates_a_report(monkeypatch, failure):
    class Payload:
        pass

    source = builder()
    boundary = source.create_boundary("private")
    payload = Payload()
    reference = weakref.ref(payload)
    boundary.register(Payload, instance=payload)
    del payload
    monkeypatch.setattr(compiler.CompiledGraph, "__init__", forbid)
    monkeypatch.setattr(compiler.VerificationReport, "__init__", forbid)
    if failure == "wiring":

        class Missing:
            pass

        class Broken:
            def __init__(self, missing: Missing):
                pass

        source.register(Broken)
        expected, options = ContainerBuildError, {}
    elif failure == "budget":
        expected, options = ContainerBuildError, {"budget": CompilationBudget(graph_occurrences=0)}
    else:

        def cancel(*args, **kwargs):
            raise KeyboardInterrupt()

        monkeypatch.setattr(compiler._Compiler, "compile_execution", cancel)
        expected, options = KeyboardInterrupt, {}
    with pytest.raises(expected) as caught:
        source.build(**options)
    if isinstance(caught.value, ContainerBuildError):
        assert caught.value.report is None
        assert caught.value.compiled_graph is None
    # Tracebacks are legitimate independent owners; release that test-owned error.
    del caught
    gc.collect()
    assert reference() is None
    assert source._registration_store is boundary._registration_store is None
    with pytest.raises(BuilderAlreadyBuiltError):
        source.verify()


def test_build_wraps_foreign_rich_error_without_mutating_it():
    foreign = builder().verify()
    error = ContainerBuildError(report=foreign, compiled_graph=foreign.graph)
    original_report = error.report

    def fail(component):
        raise error

    source = ContainerBuilder().set_provider_roots(())
    source.register(Leaf, when=fail)
    with pytest.raises(ContainerBuildError) as caught:
        source.build()
    assert caught.value is not error
    assert caught.value.report is None
    assert error.report is original_report
    assert error.compiled_graph is foreign.graph


def test_opaque_instance_and_derived_value_identity_survive_builder_release():
    instance, payload = Leaf(), {"opaque": object()}
    source = ContainerBuilder().set_provider_roots(())
    source.register(Leaf, instance=instance)
    source.register(Service, arguments={"leaf": payload})
    with source.verify() as result:
        for _ in range(2):
            runtime = result.create_runtime()
            assert runtime.resolve(Leaf) is instance
            assert runtime.resolve(Service).leaf is payload


def test_closed_parent_is_pre_admission_and_scope_failure_consumes_once():
    with builder().verify() as result:
        parent = result.create_runtime()
        source = ScopeBuilder(parent, composition=present(result.composition))
        source.set_provider_roots(())
        parent.__exit__(None, None, None)
        with pytest.raises(ScopeClosedError):
            source.build()
        assert not source._built


def test_result_cleanup_preserves_one_failure_identity_and_reverse_runtime_order():
    events = []
    error = ValueError("cleanup")
    result = builder().verify()
    first, second = result.create_runtime(), result.create_runtime()
    first._add_finalizer(lambda: events.append("first"))

    def close_second():
        events.append("second")
        raise error

    second._add_finalizer(close_second)
    with pytest.raises(ValueError) as caught:
        result.close()
    assert caught.value is error
    assert events == ["second", "first"]
    result.close()
    with pytest.raises(RuntimeError, match="closed"):
        result.create_runtime()


@pytest.mark.asyncio
async def test_result_async_cleanup_and_fatal_error_aggregation():
    events = []
    result = builder().verify()
    first, second = result.create_runtime(), result.create_runtime()

    async def close_first():
        events.append("first")
        raise ValueError("first")

    async def close_second():
        events.append("second")
        raise KeyboardInterrupt("second")

    first._add_finalizer(close_first)
    second._add_finalizer(close_second)
    with pytest.raises(BaseExceptionGroup) as caught:
        await result.aclose()
    assert events == ["second", "first"]
    assert [type(error) for error in caught.value.exceptions] == [KeyboardInterrupt, ValueError]


@pytest.mark.asyncio
async def test_result_sync_close_preserves_async_cleanup_error():
    @asynccontextmanager
    async def resource():
        yield Leaf()

    source = ContainerBuilder().set_provider_roots(())
    source.register(Leaf, factory=resource, lifespan="singleton")
    result = source.verify()
    await result.create_runtime().resolve_async(Leaf)
    with pytest.raises(RuntimeError, match="Async finalizer"):
        result.close()


def test_projection_preserves_provider_map_key_table_without_hashing_opaque_keys():
    hashing_allowed = True

    class Key:
        def __hash__(self):
            assert hashing_allowed, "Runtime projection must not rebuild the frozen key table"
            return 17

    class Dispatcher:
        def __init__(self, handlers: Mapping[Key, Provider[Leaf]]):
            self.handlers = handlers

    key = Key()
    source = ContainerBuilder().set_provider_roots(())
    source.register(Leaf, root_policy="dependency_only")
    source.register_provider_map(Leaf, key=lambda component: key, key_type=Key, root_policy="dependency_only")
    source.register(Dispatcher)
    with source.verify() as result:
        hashing_allowed = False
        for _ in range(2):
            runtime = result.create_runtime()
            handlers = runtime.resolve(Dispatcher).handlers
            assert next(iter(handlers)) is key


def test_scope_failure_consumes_builder_and_retained_boundary_and_preserves_parent():
    class Missing:
        pass

    class Broken:
        def __init__(self, missing: Missing):
            pass

    with builder().verify() as result:
        parent = result.create_runtime()
        source = ScopeBuilder(parent, composition=present(result.composition))
        boundary = source.create_boundary("child")
        source.register(Broken)
        with pytest.raises(ContainerBuildError):
            source.build()
        assert source._registration_store is boundary._registration_store is None
        with pytest.raises(BuilderAlreadyBuiltError):
            source.build()
        with pytest.raises(BuilderAlreadyBuiltError):
            boundary.register(Leaf)
        assert isinstance(parent.resolve(Service).leaf, Leaf)


def test_caller_owned_component_snapshot_preserves_opaque_identity_and_relationships():
    saved = []
    source = builder()

    def observe(component):
        saved.append(compiler._undecorated_component_view(component))
        return True

    source.register(Service, when=observe)
    with source.build() as runtime:
        assert source._registration_store is None
        for component in saved:
            dependency = component.dependencies[0]
            assert dependency.parent.occurrence_id == component.occurrence_id
            assert dependency.implementation is Leaf
            assert dependency.parent._graph is component._graph
        assert isinstance(runtime.resolve(Service).leaf, Leaf)


@pytest.mark.parametrize("operation", ["build", "verify"])
def test_optional_observer_preserves_execution_without_rich_runtime_ownership(operation):
    from clean_ioc import Instrumentation, ResolutionProfiler

    source = builder()
    source.add_warmup_plan(WarmupPlan("start", [WarmupTarget(Service)]))
    profiler = ResolutionProfiler(sample_durations=0)
    instrumentation = Instrumentation(profiler)
    if operation == "build":
        result = None
        runtime = source.build(instrumentation=instrumentation)
    else:
        result = source.verify()
        runtime = result.create_runtime(instrumentation=instrumentation)
    with runtime:
        assert type(runtime._plan) is compiler._ExecutionPlan
        assert runtime.warmup("start").is_valid
        assert isinstance(runtime.resolve(Service).leaf, Leaf)
        assert any(record.attempts for record in profiler.report().records)
    if result is not None:
        result.close()


def test_local_failure_does_not_freeze_discarded_graph_or_retry_callbacks(monkeypatch):
    calls = []

    def fail(component):
        calls.append(component)
        raise ValueError("failed once")

    source = ContainerBuilder().set_provider_roots(())
    source.register(Leaf, when=fail)
    monkeypatch.setattr(compiler._ComponentGraph, "freeze", forbid)
    monkeypatch.setattr(compiler, "_error_report", forbid)
    with pytest.raises(ContainerBuildError) as caught:
        source.build()
    assert len(calls) == 1
    assert caught.value.report is None
    assert caught.value.partial_graph is None


def test_concurrent_pre_admission_callers_cannot_start_two_compilations(monkeypatch):
    import threading

    source = builder()
    ready = threading.Barrier(2)
    compiling = threading.Event()
    other_finished = threading.Event()
    original_inputs = source._effective_build_args
    original_compile = compiler._Compiler.compile_execution
    outcomes = []
    calls = []

    def inputs(values):
        result = original_inputs(values)
        if not source._compiling:
            ready.wait(timeout=3)
        return result

    def compile_once(self):
        calls.append("compile")
        compiling.set()
        assert other_finished.wait(timeout=3)
        return original_compile(self)

    def run():
        try:
            outcomes.append(source.build())
        except BuilderAlreadyBuiltError as error:
            outcomes.append(error)
            other_finished.set()

    monkeypatch.setattr(source, "_effective_build_args", inputs)
    monkeypatch.setattr(compiler._Compiler, "compile_execution", compile_once)
    first, second = threading.Thread(target=run), threading.Thread(target=run)
    first.start()
    second.start()
    assert compiling.wait(timeout=3)
    first.join(timeout=3)
    second.join(timeout=3)
    assert not first.is_alive() and not second.is_alive()
    assert calls == ["compile"]
    assert sum(isinstance(outcome, BuilderAlreadyBuiltError) for outcome in outcomes) == 1
    runtime = next(outcome for outcome in outcomes if not isinstance(outcome, BuilderAlreadyBuiltError))
    assert isinstance(runtime.resolve(Service).leaf, Leaf)
    runtime.__exit__(None, None, None)
