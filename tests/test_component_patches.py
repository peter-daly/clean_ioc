"""Public component updates preserve the declaration selected by ID."""

from collections.abc import Iterator
from typing import Generic, TypeVar

import pytest
from typing_extensions import TypeAliasType

from clean_ioc import (
    BoundaryAlias,
    BuilderAlreadyBuiltError,
    ComponentBuilder,
    ContainerBuilder,
    ContainerBuildError,
    Expose,
    Instrumentation,
    RegistrationTemplate,
    ResolutionProfiler,
    ScopeBuilder,
    Tag,
    prefer,
    select,
)
from clean_ioc import component_filters as cf
from clean_ioc.policies import require_tags
from tests.verification_helpers import present

ORDERS = Tag("source", "orders")
BILLING = Tag("source", "billing")
RETURNS = Tag("source", "returns")
REGION = Tag("region", "eu")
ORDERS_FILTER = cf.has_tag("source", "orders")
BILLING_FILTER = cf.has_tag("source", "billing")
T = TypeVar("T")


class ReplyContext:
    def __init__(self, label: str = "default") -> None:
        self.label = label


class ReplyConsumer:
    def __init__(self, context: ReplyContext) -> None:
        self.context = context


@pytest.fixture(params=[False, True], ids=["plain", "profiled"])
def instrumentation(request):
    return Instrumentation(ResolutionProfiler()) if request.param else None


def selected_tags(runtime, component_id):
    (tags,) = {item.tags for item in runtime.selected_registrations if item.id == component_id}
    return tags


@pytest.mark.parametrize(
    "patch",
    [None, {}, {"tags": [ORDERS]}, {"parent_precedence": 10}, {"add_tags": [ORDERS]}],
    ids=["fresh", "empty", "tags", "precedence", "add_tags"],
)
def test_metadata_patches_keep_a_supplied_instance_valid_for_singleton_consumers(patch, instrumentation):
    supplied = ReplyContext()
    builder = ContainerBuilder()
    component_id = builder.register(ReplyContext, instance=supplied)
    builder.register(ReplyConsumer, lifespan="singleton")
    if patch is not None:
        builder.patch_component(ReplyContext, component_id, **patch)

    assert builder.get_component_ids(ReplyContext, filter=cf.has_lifespan("scoped")) == [component_id]
    with builder.verify() as report:
        assert report.is_valid, report.to_text()
        components = [visit.component for visit in present(report.graph).walk() if visit.component.id == component_id]
        assert {component.lifespan for component in components} == {"scoped"}
        with report.create_runtime(instrumentation=instrumentation) as runtime:
            assert runtime.resolve(ReplyConsumer).context is supplied


@pytest.mark.parametrize(
    "declaration, expected",
    [
        ("auto", "scoped"),
        ("transient", "scoped"),
        ("per_resolution", "scoped"),
        ("scoped", "scoped"),
        ("singleton", "singleton"),
    ],
)
@pytest.mark.parametrize("fallback", [False, True], ids=["ordinary", "fallback"])
@pytest.mark.parametrize("patched", [False, True], ids=["fresh", "patched"])
def test_instance_lifespan_matches_the_same_fresh_declaration(
    declaration, expected, fallback, patched, instrumentation
):
    class CallerOwnedContext(ReplyContext):
        def __enter__(self):
            pytest.fail("supplied instance entered by the runtime")

        def __exit__(self, *_):
            pytest.fail("supplied instance closed by the runtime")

    supplied = CallerOwnedContext()
    builder = ContainerBuilder()
    register = builder.register_fallback if fallback else builder.register
    component_id = register(ReplyContext, instance=supplied, lifespan="auto" if patched else declaration)
    if patched:
        if declaration == "auto":
            builder.patch_component(ReplyContext, component_id, lifespan="singleton")
            assert builder.get_component_ids(ReplyContext, filter=cf.has_lifespan("singleton")) == [component_id]
        builder.patch_component(ReplyContext, component_id, lifespan=declaration)
    assert builder.get_component_ids(ReplyContext, filter=cf.has_lifespan(expected)) == [component_id]
    builder.patch_component(ReplyContext, component_id, lifespan=None, tags=[ORDERS])
    assert builder.get_component_ids(ReplyContext, filter=cf.has_lifespan(expected)) == [component_id]
    with builder.build(instrumentation=instrumentation) as runtime:
        assert runtime.resolve(ReplyContext, ORDERS_FILTER & cf.has_lifespan(expected)) is supplied


@pytest.mark.parametrize("scope", ["per_call", "task_per_call"])
def test_instance_scope_validation_uses_both_declarations_before_applying_the_instance_rule(scope, instrumentation):
    supplied = ReplyContext()
    builder = ContainerBuilder()
    with pytest.raises(ValueError, match=f"scope={scope!r} requires"):
        builder.register(ReplyContext, instance=supplied, lifespan="transient", scope=scope)

    component_id = builder.register(ReplyContext, instance=supplied, lifespan="transient", tags=[ORDERS])
    with pytest.raises(ValueError, match=f"scope={scope!r} requires"):
        builder.patch_component(ReplyContext, component_id, scope=scope, add_tags=[BILLING])
    builder.patch_component(ReplyContext, component_id, lifespan="singleton")
    builder.patch_component(ReplyContext, component_id, lifespan="auto", scope=scope)
    builder.patch_component(ReplyContext, component_id, add_tags=[])
    with pytest.raises(ValueError, match=f"scope={scope!r} requires"):
        builder.patch_component(ReplyContext, component_id, lifespan="singleton")
    builder.patch_component(ReplyContext, component_id, lifespan="singleton", scope="current")
    with builder.build(instrumentation=instrumentation) as runtime:
        assert runtime.resolve(ReplyContext, cf.has_lifespan("singleton")) is supplied
        assert selected_tags(runtime, component_id) == (ORDERS,)


@pytest.mark.parametrize(
    "declaration, expected",
    [
        ("auto", "per_resolution"),
        ("transient", "transient"),
        ("per_resolution", "per_resolution"),
        ("scoped", "scoped"),
        ("singleton", "singleton"),
    ],
)
@pytest.mark.parametrize("use_factory", [False, True], ids=["constructor", "factory"])
def test_non_instance_lifespan_matches_the_same_fresh_declaration(declaration, expected, use_factory):
    def factory() -> ReplyContext:
        return ReplyContext()

    for patched in (False, True):
        builder = ContainerBuilder()
        component_id = builder.register(
            ReplyContext, factory=factory if use_factory else None, lifespan="auto" if patched else declaration
        )
        if patched:
            builder.patch_component(ReplyContext, component_id, lifespan=declaration)
        builder.patch_component(ReplyContext, component_id, tags=[ORDERS])
        assert builder.get_component_ids(ReplyContext, filter=ORDERS_FILTER & cf.has_lifespan(expected)) == [
            component_id
        ]


def test_singleton_capturing_a_real_per_resolution_service_still_fails_verification():
    builder = ContainerBuilder()
    component_id = builder.register(ReplyContext, lifespan="per_resolution")
    builder.register(ReplyConsumer, lifespan="singleton")
    builder.patch_component(ReplyContext, component_id, add_tags=[ORDERS])
    with builder.verify() as report:
        assert any(issue.code == "captive-dependency" for issue in report.errors)


@pytest.mark.parametrize("split", range(4))
def test_registration_and_addition_have_the_same_result_for_every_split(split, instrumentation):
    builder = ContainerBuilder()
    tags = (ORDERS, BILLING, ORDERS)
    component_id = builder.register(ReplyContext, tags=iter(tags[:split]))
    for tag in tags[split:]:
        builder.patch_component(ReplyContext, component_id, add_tags=iter((tag,)))

    with builder.build(instrumentation=instrumentation) as runtime:
        assert selected_tags(runtime, component_id) == (ORDERS, BILLING)


@pytest.mark.parametrize(
    "initial, additions, expected",
    [
        (None, [ORDERS], (ORDERS,)),
        ([ORDERS, BILLING, ORDERS], None, (ORDERS, BILLING)),
        ([ORDERS], [BILLING], (ORDERS, BILLING)),
        ([ORDERS], [ORDERS], (ORDERS,)),
        ([ORDERS], [BILLING, REGION, RETURNS], (ORDERS, BILLING, REGION, RETURNS)),
        ([ORDERS], [ORDERS, BILLING, BILLING], (ORDERS, BILLING)),
        (
            [ORDERS],
            [Tag("Source", "orders"), Tag("source", "Orders")],
            (ORDERS, Tag("Source", "orders"), Tag("source", "Orders")),
        ),
        ([Tag("source")], [ORDERS, Tag("source", ""), Tag("source", None)], (Tag("source"), ORDERS, Tag("source", ""))),
        ([Tag("A"), Tag("A")], [Tag("A"), Tag("B")], (Tag("A"), Tag("B"))),
        ([ORDERS, BILLING], [], (ORDERS, BILLING)),
        (
            [ORDERS],
            [Tag("source", "orders "), Tag("source ", "orders")],
            (ORDERS, Tag("source", "orders "), Tag("source ", "orders")),
        ),
    ],
)
def test_additive_patch_exposes_exact_pairs_in_first_seen_order(initial, additions, expected, instrumentation):
    builder = ContainerBuilder()
    component_id = builder.register(ReplyContext, tags=initial)
    for _ in range(2):
        assert (
            builder.patch_component(
                ReplyContext,
                component_id,
                tags=None,
                add_tags=None if additions is None else (tag for tag in additions),
            )
            is None
        )
    with builder.build(instrumentation=instrumentation) as runtime:
        assert selected_tags(runtime, component_id) == expected


def test_tag_inputs_are_captured_and_deduplicated_per_registration(instrumentation):
    builder = ContainerBuilder()
    original = [ORDERS, ORDERS]
    first = builder.register(ReplyContext, tags=iter(original))
    second = builder.register(ReplyContext, tags=iter(original))
    original[:] = [RETURNS]
    added = [BILLING, BILLING]
    builder.patch_component(ReplyContext, first, add_tags=iter(added))
    added[:] = [RETURNS]

    with builder.build(instrumentation=instrumentation) as runtime:
        assert selected_tags(runtime, first) == (ORDERS, BILLING)
        assert selected_tags(runtime, second) == (ORDERS,)


def test_duplicate_free_tag_tuples_retain_their_identity_in_callbacks():
    first_tags = (ORDERS, BILLING)
    second_tags = tuple([ORDERS, BILLING])
    assert first_tags is not second_tags

    builder = ContainerBuilder()
    first = builder.register(ReplyContext, tags=first_tags, when=lambda component: component.tags is first_tags)
    second = builder.register(ReplyContext, tags=second_tags, when=lambda component: component.tags is second_tags)
    assert builder.get_component_ids(ReplyContext) == [second, first]


def test_fallback_and_discovered_registrations_capture_unique_pairs(instrumentation):
    class Discovered:
        pass

    class Implementation(Discovered):
        pass

    builder = ContainerBuilder()
    fallback = builder.register_fallback(ReplyContext, tags=iter((ORDERS, BILLING, ORDERS)))
    builder.register_subclasses(Discovered, tags=iter((ORDERS, BILLING, ORDERS)))
    (discovered,) = builder.get_component_ids(Discovered, filter=ORDERS_FILTER & BILLING_FILTER)
    builder.patch_component(Discovered, discovered, add_tags=iter((RETURNS, BILLING)))

    with builder.build(instrumentation=instrumentation) as runtime:
        assert selected_tags(runtime, fallback) == (ORDERS, BILLING)
        assert selected_tags(runtime, discovered) == (ORDERS, BILLING, RETURNS)
        assert isinstance(runtime.resolve(Discovered, cf.with_id(discovered)), Implementation)


def test_pattern_registration_captures_unique_pairs(instrumentation):
    class PatternResult(Generic[T]):
        pass

    class Consumer:
        def __init__(self, result: PatternResult[int]) -> None:
            self.result = result

    def factory() -> PatternResult[T]:
        return PatternResult()

    builder = ContainerBuilder()
    builder.register_pattern(PatternResult[T], factory=factory, tags=iter((ORDERS, BILLING, ORDERS)))
    builder.register(Consumer)

    with builder.build(instrumentation=instrumentation) as runtime:
        (specialized,) = (item.id for item in runtime.selected_registrations if item.service_type == PatternResult[int])
        assert selected_tags(runtime, specialized) == (ORDERS, BILLING)
        assert isinstance(runtime.resolve(Consumer).result, PatternResult)


def test_registration_template_sees_and_generates_unique_pairs(instrumentation):
    class Generated:
        pass

    seen = []

    def template(source):
        seen.append(source.tags)
        return RegistrationTemplate(Generated, tags=iter((*source.tags, ORDERS, BILLING)))

    builder = ContainerBuilder()
    builder.register(ReplyContext, tags=iter((ORDERS, BILLING, ORDERS)))
    builder.register_registration_template(for_each=ReplyContext, template=template)
    with builder.build(instrumentation=instrumentation) as runtime:
        (generated,) = (item.id for item in runtime.selected_registrations if item.service_type is Generated)
        assert selected_tags(runtime, generated) == (ORDERS, BILLING)
        assert seen == [(ORDERS, BILLING)]
        assert isinstance(runtime.resolve(Generated, ORDERS_FILTER & BILLING_FILTER), Generated)


def test_additive_patch_uses_the_same_type_alias_lookup(instrumentation):
    alias = TypeAliasType("alias", ReplyContext)
    builder = ContainerBuilder()
    component_id = builder.register(alias, factory=ReplyContext, tags=[ORDERS])
    builder.patch_component(ReplyContext, component_id, add_tags=[BILLING])
    with builder.build(instrumentation=instrumentation) as runtime:
        assert selected_tags(runtime, component_id) == (ORDERS, BILLING)
        assert isinstance(runtime.resolve(ReplyContext, BILLING_FILTER), ReplyContext)


@pytest.mark.parametrize("failure", ["empty conflict", "iterator conflict", KeyError, ValueError])
def test_failed_additions_leave_the_entire_registration_intact(failure, instrumentation):
    attempts = 0
    original_error = failure("interrupted additions") if isinstance(failure, type) else None

    class BrokenTags:
        def __iter__(self):
            nonlocal attempts
            attempts += 1
            yield BILLING
            if original_error is not None:
                raise original_error

    builder = ContainerBuilder()
    component_id = builder.register(
        ReplyContext, lifespan="transient", tags=[ORDERS], parent_precedence=10, prefer=prefer(cf.all_components)
    )
    builder.register(ReplyContext, arguments={"label": "competitor"}, parent_precedence=10)
    builder.register(ReplyConsumer)
    if original_error is None:
        tags = [] if failure == "empty conflict" else BrokenTags()
    else:
        tags = None
    with pytest.raises(type(original_error) if original_error is not None else ValueError) as captured:
        builder.patch_component(
            ReplyContext,
            component_id,
            arguments={"label": "partial"},
            lifespan="scoped",
            scope="per_call",
            parent_precedence=-10,
            prefer=None,
            tags=tags,
            add_tags=BrokenTags() if tags is None else tags,
        )
    if original_error is None:
        assert "tags" in str(captured.value).split()
        assert "add_tags" in str(captured.value).split()
        assert attempts == 0
    else:
        assert captured.value is original_error
        assert attempts == 1

    assert builder.get_component_ids(ReplyContext, filter=cf.has_lifespan("transient")) == [component_id]
    with builder.build(instrumentation=instrumentation) as runtime:
        assert selected_tags(runtime, component_id) == (ORDERS,)
        selected = runtime.resolve(ReplyContext, cf.with_id(component_id))
        assert selected.label == "default"
        assert selected is not runtime.resolve(ReplyContext, cf.with_id(component_id))
        assert runtime.resolve(ReplyConsumer).context.label == "default"


def test_successful_additive_patch_can_update_other_fields(instrumentation):
    builder = ContainerBuilder()
    component_id = builder.register(ReplyContext, scope="per_call", tags=[ORDERS])
    builder.register(ReplyContext, arguments={"label": "competitor"}, parent_precedence=10)
    builder.register(ReplyConsumer)

    builder.patch_component(
        ReplyContext,
        component_id,
        arguments={"label": "patched"},
        lifespan="singleton",
        scope="current",
        parent_precedence=10,
        prefer=prefer(cf.all_components),
        add_tags=[BILLING],
    )
    with builder.build(instrumentation=instrumentation) as runtime:
        assert selected_tags(runtime, component_id) == (ORDERS, BILLING)
        selected = runtime.resolve(ReplyContext, cf.with_id(component_id) & cf.has_lifespan("singleton"))
        assert selected.label == "patched"
        assert runtime.resolve(ReplyConsumer).context is selected


@pytest.mark.parametrize(
    "update, expected", [([], (BILLING,)), ([REGION], (BILLING, REGION)), ([ORDERS, BILLING, ORDERS], (ORDERS,))]
)
def test_legacy_tag_patch_still_merges_the_full_sequence_by_name(update, expected, instrumentation):
    builder = ContainerBuilder()
    component_id = builder.register(ReplyContext, tags=[ORDERS])
    builder.patch_component(ReplyContext, component_id, add_tags=[BILLING])
    builder.patch_component(ReplyContext, component_id, tags=iter(update), add_tags=None)
    with builder.build(instrumentation=instrumentation) as runtime:
        assert selected_tags(runtime, component_id) == expected


@pytest.mark.parametrize("fallback", [False, True], ids=["ordinary", "fallback"])
def test_additive_bundle_preserves_scoped_id_binding_and_decorator(fallback, instrumentation):
    class DecoratedContext(ReplyContext):
        def __init__(self, inner: ReplyContext):
            self.inner = inner

    builder = ContainerBuilder()
    register = builder.register_fallback if fallback else builder.register
    component_id = register(ReplyContext, lifespan="scoped", tags=[ORDERS])
    id_filter = cf.with_id(component_id)
    builder.register(ReplyConsumer, arguments={"context": select(id_filter)})
    builder.register_decorator(ReplyContext, DecoratedContext, decorated_arg="inner", when=id_filter)

    def contribute(private: ComponentBuilder) -> None:
        private.patch_component(ReplyContext, component_id, add_tags=(tag for tag in (BILLING, BILLING)))

    builder.apply_bundle(contribute)
    builder.apply_bundle(contribute)
    with builder.build(instrumentation=instrumentation) as runtime:
        with runtime.new_scope() as first, runtime.new_scope() as sibling:
            selected = first.resolve(ReplyContext, ORDERS_FILTER)
            assert isinstance(selected, DecoratedContext)
            assert first.resolve(ReplyContext, BILLING_FILTER) is selected
            assert first.resolve(ReplyContext, ORDERS_FILTER & BILLING_FILTER) is selected
            assert first.resolve(ReplyContext, id_filter) is selected
            assert first.resolve(ReplyConsumer).context is selected
            assert first.resolve(list[ReplyContext]) == [selected]
            assert sibling.resolve(ReplyContext, BILLING_FILTER) is not selected


def test_ordinary_candidates_keep_collection_order_precedence_and_preference(instrumentation):
    class PreferredConsumer(ReplyConsumer):
        pass

    builder = ContainerBuilder()
    fallback = builder.register_fallback(ReplyContext, arguments={"label": "fallback"}, tags=[ORDERS])
    earlier = builder.register(
        ReplyContext,
        arguments={"label": "earlier"},
        tags=[BILLING],
        parent_precedence=10,
        prefer=prefer(cf.has_tag("preferred")),
    )
    later = builder.register(ReplyContext, arguments={"label": "later"}, tags=[BILLING], parent_precedence=10)
    low = builder.register(ReplyContext, arguments={"label": "low"}, tags=[BILLING])
    builder.register(ReplyConsumer)
    builder.register(PreferredConsumer, arguments={"context": select(cf.has_tag("preferred"))})
    builder.patch_component(ReplyContext, fallback, add_tags=[BILLING])
    builder.patch_component(ReplyContext, earlier, add_tags=[Tag("preferred")])

    with builder.build(instrumentation=instrumentation) as runtime:
        assert runtime.resolve(ReplyContext, ORDERS_FILTER).label == "fallback"
        assert runtime.resolve(ReplyContext, BILLING_FILTER).label == "low"
        assert runtime.resolve(ReplyConsumer).context.label == "earlier"
        assert runtime.resolve(PreferredConsumer).context.label == "earlier"
        assert [context.label for context in runtime.resolve(list[ReplyContext], BILLING_FILTER)] == [
            "low",
            "later",
            "earlier",
        ]
        assert selected_tags(runtime, earlier) == (BILLING, Tag("preferred"))
        assert selected_tags(runtime, later) == (BILLING,)
        assert selected_tags(runtime, low) == (BILLING,)


def test_additive_patch_keeps_singleton_factory_arguments_and_cleanup_owner(instrumentation):
    events = []

    def factory(label: str) -> Iterator[ReplyContext]:
        events.append(("start", label))
        try:
            yield ReplyContext(label)
        finally:
            events.append(("cleanup", label))

    builder = ContainerBuilder()
    component_id = builder.register(
        ReplyContext, factory=factory, arguments={"label": "configured"}, lifespan="singleton", tags=[ORDERS]
    )
    builder.patch_component(ReplyContext, component_id, add_tags=[BILLING])

    with builder.build(instrumentation=instrumentation) as runtime:
        with runtime.new_scope() as first, runtime.new_scope() as sibling:
            selected = first.resolve(ReplyContext, ORDERS_FILTER)
            assert selected.label == "configured"
            assert sibling.resolve(ReplyContext, BILLING_FILTER) is selected
        assert events == [("start", "configured")]
    assert events == [("start", "configured"), ("cleanup", "configured")]


@pytest.mark.parametrize("contribute", [False, True], ids=["missing", "contributed"])
def test_previews_tag_policy_and_graph_see_the_same_pairs(contribute):
    builder = ContainerBuilder()
    component_id = builder.register(ReplyContext, tags=[ORDERS])
    filter = ORDERS_FILTER & BILLING_FILTER
    assert builder.get_component_ids(ReplyContext, filter=filter) == []
    if contribute:
        builder.patch_component(ReplyContext, component_id, add_tags=[BILLING])
        assert builder.get_component_ids(ReplyContext, filter=filter) == [component_id]
    builder.add_validation_rule(require_tags(cf.with_id(component_id), ORDERS, BILLING))

    with builder.verify() as report:
        if contribute:
            assert report.is_valid, report.to_text()
            (component,) = (root.component for root in present(report.graph).roots if root.component.id == component_id)
            assert component.tags == (ORDERS, BILLING)
        else:
            assert any(issue.code == "policy-missing-tag" for issue in report.errors)


def test_additive_patch_respects_boundary_ownership_and_exposure_tags(instrumentation):
    class AliasedContext(ReplyContext):
        pass

    class SiblingConsumer(ReplyConsumer):
        pass

    builder = ContainerBuilder()
    root_id = builder.register(ReplyContext, arguments={"label": "root"}, tags=[ORDERS])
    owner = builder.create_boundary("owner")
    private_id = owner.register(ReplyContext, arguments={"label": "owner"}, tags=[ORDERS])
    sibling = builder.create_boundary("sibling", exposes=(Expose(SiblingConsumer),))
    sibling_id = sibling.register(ReplyContext, arguments={"label": "sibling"}, tags=[ORDERS])
    sibling.register(SiblingConsumer, arguments={"context": select(cf.with_id(sibling_id))})

    with pytest.raises(ContainerBuildError) as captured:
        builder.patch_component(ReplyContext, private_id, add_tags=[BILLING])
    assert captured.value.code == "boundary-private-component"
    owner.patch_component(ReplyContext, private_id, add_tags=[BILLING])
    assert owner.get_component_ids(ReplyContext, filter=BILLING_FILTER) == [private_id]
    assert builder.get_component_ids(ReplyContext, filter=BILLING_FILTER) == []
    assert sibling.get_component_ids(ReplyContext, filter=BILLING_FILTER) == []

    alias_tags = (Tag("public"), Tag("public"))
    owner.exposes = (
        Expose(ReplyContext, filter=cf.with_id(private_id)),
        Expose(ReplyContext, filter=cf.with_id(private_id), alias=BoundaryAlias(AliasedContext, tags=alias_tags)),
    )
    with builder.build(instrumentation=instrumentation) as runtime:
        assert runtime.resolve(ReplyContext, ORDERS_FILTER & BILLING_FILTER).label == "owner"
        assert runtime.resolve(ReplyContext, cf.with_id(root_id)).label == "root"
        assert runtime.resolve(SiblingConsumer).context.label == "sibling"
        assert runtime.resolve(AliasedContext, cf.has_tag("public")).label == "owner"
        assert not runtime.has_component(AliasedContext, BILLING_FILTER)
        private_views = {
            item.service_type: item.tags for item in runtime.selected_registrations if item.id == private_id
        }
        assert private_views == {ReplyContext: (ORDERS, BILLING), AliasedContext: alias_tags}


@pytest.mark.parametrize("second_tags", [[ORDERS, ORDERS], [BILLING]], ids=["same-pair", "distinct-value"])
def test_unaliased_boundary_exposures_compare_deduplicated_public_tags(second_tags, instrumentation):
    builder = ContainerBuilder()
    boundary = builder.create_boundary("receivers")
    first = boundary.register(ReplyContext, tags=[ORDERS], arguments={"label": "first"})
    second = boundary.register(ReplyContext, tags=second_tags, arguments={"label": "second"})
    boundary.exposes = (Expose(ReplyContext, cf.with_id(first)), Expose(ReplyContext, cf.with_id(second)))
    if second_tags[0] == ORDERS:
        with builder.verify() as report:
            assert any(issue.code == "boundary-expose-ambiguous" for issue in report.errors)
    else:
        with builder.build(instrumentation=instrumentation) as runtime:
            assert runtime.resolve(ReplyContext, ORDERS_FILTER).label == "first"
            assert runtime.resolve(ReplyContext, BILLING_FILTER).label == "second"


def test_overlay_additions_are_local(instrumentation):
    builder = ContainerBuilder()
    parent_id = builder.register(ReplyContext, tags=[ORDERS])
    composition = builder.retain_composition()
    with builder.build(instrumentation=instrumentation) as parent:
        overlay = ScopeBuilder(parent, composition=composition)
        local_id = overlay.register(ReplyContext, tags=[ORDERS], arguments={"label": "overlay"})
        overlay.patch_component(ReplyContext, local_id, add_tags=[BILLING])
        with overlay.build(instrumentation=instrumentation) as child:
            assert not parent.has_component(ReplyContext, BILLING_FILTER)
            assert child.resolve(ReplyContext, BILLING_FILTER).label == "overlay"
            assert selected_tags(child, local_id) == (ORDERS, BILLING)
            assert selected_tags(parent, parent_id) == (ORDERS,)
            assert selected_tags(child, parent_id) == (ORDERS,)


@pytest.mark.parametrize("compile_with", ["build", "verify"])
def test_empty_additions_still_check_lookup_and_builder_lifecycle(compile_with):
    builder = ContainerBuilder()
    component_id = builder.register(ReplyContext)
    with pytest.raises(KeyError, match="unknown"):
        builder.patch_component(ReplyContext, "unknown", add_tags=[])
    with getattr(builder, compile_with)():
        with pytest.raises(BuilderAlreadyBuiltError):
            builder.patch_component(ReplyContext, component_id, add_tags=[])
