import re
from collections import UserList, defaultdict
from collections.abc import Callable, Mapping
from contextlib import contextmanager
from types import GenericAlias
from typing import Generic, Protocol, TypeVar, get_args
from typing import List as TypingList

import pytest
from typing_extensions import TypeVar as ExtendedTypeVar

from clean_ioc import (
    BoundaryAlias,
    ContainerBuilder,
    ContainerBuildError,
    Expose,
    Provider,
    ScopeBuilder,
    Tag,
    Use,
    derive,
    generic_arg,
    prefer,
    select,
)
from clean_ioc import component_filters as cf

T = TypeVar("T")


class Storage:
    pass


class Manager:
    def __init__(self, storage: Storage):
        self.storage = storage


class Service:
    def __init__(self, manager: Manager):
        self.manager = manager


@pytest.fixture(params=["build", "verify"])
def mode(request):
    return request.param


@contextmanager
def composed(builder, mode):
    if mode == "verify":
        with builder.verify() as report:
            report.assert_valid()
            with report.create_runtime() as runtime:
                yield runtime
    else:
        with builder.build() as runtime:
            yield runtime


def assert_failure(builder, mode, calls, *, count=2):
    expected_code = "ambiguous-selection" if count else "missing-component"
    if mode == "build":
        with pytest.raises(ContainerBuildError) as caught:
            builder.build()
        assert caught.value.code == expected_code
        message = str(caught.value)
    else:
        with builder.verify() as report:
            assert not report.is_valid
            messages = [str(issue) for issue in report.errors if issue.code == expected_code]
            assert messages, report.to_text()
            message = messages[0]
    assert "Manager" in message and "'storage'" in message and "Storage" in message
    if count:
        assert re.search(rf"\b{count}\b", message), message
    assert calls == []


def register_store(builder, calls, *, fallback=False, **kwargs):
    store = Storage()

    def factory() -> Storage:
        calls.append(store)
        return store

    register = builder.register_fallback if fallback else builder.register
    register(Storage, factory=factory, **kwargs)
    return store


def register_manager(builder, **options):
    builder.register(Manager, arguments={"storage": select(cf.with_name(None), require_one=True, **options)})


class StorageViews:
    def __init__(self, contract: Storage, implementation: Storage):
        self.contract = contract
        self.implementation = implementation


def expose_storage_views(builder, contract, implementation, *, reverse):
    source_keys = (("contract", contract), ("implementation", implementation))
    boundary = builder.create_boundary(
        "feature",
        exposes=tuple(
            Expose(key, alias=BoundaryAlias(Storage, tags=(Tag(label),)))
            for label, key in (reversed(source_keys) if reverse else source_keys)
        ),
    )
    builder.register(
        StorageViews, arguments={label: select(cf.has_tag(label), require_one=True) for label, _ in source_keys}
    )
    return boundary


def test_ordinary_scalar_selector_keeps_last_registration_wins(mode):
    calls = []
    builder = ContainerBuilder()
    register_store(builder, calls)
    last = register_store(builder, calls)
    builder.register(Manager, arguments={"storage": select(cf.with_name(None))})

    if mode == "verify":
        with builder.verify() as report:
            assert report.is_valid
            assert any(issue.code == "ambiguous-selection" for issue in report.warnings)
            with report.create_runtime() as runtime:
                assert calls == []
                assert runtime.resolve(Manager).storage is last
    else:
        with builder.build() as runtime:
            assert calls == []
            assert runtime.resolve(Manager).storage is last
    assert calls == [last]


@pytest.mark.parametrize("alternative", ["none", "named", "fallback", "fallback-only"])
def test_strict_selection_resolves_only_the_eligible_factory(mode, alternative):
    calls = []
    builder = ContainerBuilder()
    expected = register_store(builder, calls, fallback=alternative == "fallback-only")
    if alternative == "named":
        register_store(builder, calls, name="alternative")
    elif alternative == "fallback":
        register_store(builder, calls, fallback=True)
    register_manager(builder)

    with composed(builder, mode) as runtime:
        assert calls == []
        assert runtime.resolve(Manager).storage is expected
        assert calls == [expected]


@pytest.mark.parametrize("order", [("application", "default"), ("default", "application")])
@pytest.mark.parametrize("fallback", [False, True])
def test_strict_selection_rejects_both_registration_orders(mode, order, fallback):
    calls = []
    builder = ContainerBuilder()
    for label in order:
        register_store(builder, calls, tags=[Tag(label)], fallback=fallback)
    register_manager(builder)
    assert_failure(builder, mode, calls)


def test_strict_selection_with_no_matching_registration_preserves_missing_diagnostic(mode):
    calls = []
    builder = ContainerBuilder()
    register_store(builder, calls, name="ineligible")
    register_manager(builder)
    assert_failure(builder, mode, calls, count=0)


@pytest.mark.parametrize("tied", [False, True])
@pytest.mark.parametrize("ranking", ["precedence", "consumer-preference", "registration-preference"])
def test_strict_selection_counts_only_the_top_ranked_stores(mode, ranking, tied):
    calls = []
    builder = ContainerBuilder()
    consumer_options = {}
    if ranking == "precedence":
        winning_options = {"parent_precedence": 10}
    elif ranking == "consumer-preference":
        winning_options = {"tags": [Tag("preferred")]}
        consumer_options["prefer"] = prefer(cf.has_tag("preferred"))
    else:
        winning_options = {"prefer": prefer(cf.all_components)}
    winner = register_store(builder, calls, **winning_options)
    if tied:
        register_store(builder, calls, **winning_options)
    register_store(builder, calls)
    register_manager(builder, **consumer_options)

    if tied:
        assert_failure(builder, mode, calls)
    else:
        with composed(builder, mode) as runtime:
            assert calls == []
            assert runtime.resolve(Manager).storage is winner
            assert calls == [winner]


@pytest.mark.parametrize("duplicate", [False, True])
def test_inherited_manager_uses_store_from_its_own_scope(mode, duplicate):
    calls = []
    builder = ContainerBuilder()
    parent_store = register_store(builder, calls)
    register_manager(builder)
    composition = builder.retain_composition()
    with builder.build() as parent:
        child = ScopeBuilder(parent, composition=composition)
        override = register_store(child, calls)
        if duplicate:
            register_store(child, calls)
            assert_failure(child, mode, calls)
        else:
            with composed(child, mode) as scope:
                assert calls == []
                assert scope.resolve(Manager).storage is override
                assert parent.resolve(Manager).storage is parent_store
                assert calls == [override, parent_store]


@pytest.mark.parametrize("ranking", ["precedence", "preference"])
def test_parent_store_can_win_an_explicit_ranking_before_scope_breaks_the_tie(mode, ranking):
    calls = []
    root = ContainerBuilder()
    expected = register_store(
        root, calls, tags=[Tag("preferred")], parent_precedence=10 if ranking == "precedence" else 0
    )
    composition = root.retain_composition()
    with root.build() as parent:
        child = ScopeBuilder(parent, composition=composition)
        register_store(child, calls)
        register_manager(child, prefer=prefer(cf.has_tag("preferred")) if ranking == "preference" else None)
        with composed(child, mode) as runtime:
            assert calls == []
            assert runtime.resolve(Manager).storage is expected
            assert calls == [expected]


@pytest.mark.parametrize("overrides", [0, 1, 2])
def test_first_manager_in_deepest_scope_checks_nearest_eligible_layer(mode, overrides):
    calls = []
    root = ContainerBuilder()
    register_store(root, calls)
    root_composition = root.retain_composition()
    with root.build() as container:
        middle = ScopeBuilder(container, composition=root_composition)
        expected = register_store(middle, calls)
        middle_composition = middle.retain_composition()
        with middle.build() as parent:
            child = ScopeBuilder(parent, composition=middle_composition)
            register_manager(child)
            for _ in range(overrides):
                expected = register_store(child, calls)
            if overrides == 2:
                assert_failure(child, mode, calls)
            else:
                with composed(child, mode) as scope:
                    assert calls == []
                    assert scope.resolve(Manager).storage is expected
                    assert calls == [expected]


@pytest.mark.parametrize("use_root,duplicate", [(False, False), (False, True), (True, False)])
def test_private_manager_reached_through_exposure_counts_visible_stores(mode, use_root, duplicate):
    calls = []
    builder = ContainerBuilder()
    register_store(builder, calls)
    boundary = builder.create_boundary(
        "feature", uses=(Use.root(Storage),) if use_root else (), exposes=(Expose(Service),)
    )
    expected = register_store(boundary, calls)
    if duplicate:
        register_store(boundary, calls)
    boundary.register(Manager, root_policy="dependency_only", arguments={"storage": select(require_one=True)})
    boundary.register(Service)

    if use_root or duplicate:
        assert_failure(builder, mode, calls)
    else:
        with composed(builder, mode) as runtime:
            assert calls == []
            assert runtime.resolve(Service).manager.storage is expected
            assert calls == [expected]


@pytest.mark.parametrize("as_instance", [False, True])
def test_two_boundary_aliases_of_one_store_are_one_registration(mode, as_instance):
    calls = []
    builder = ContainerBuilder()
    boundary = builder.create_boundary(
        "feature",
        exposes=(
            Expose(Storage, alias=BoundaryAlias(Storage, tags=(Tag("first"),))),
            Expose(Storage, alias=BoundaryAlias(Storage, tags=(Tag("second"),))),
        ),
    )
    if as_instance:
        expected = Storage()
        boundary.register(Storage, instance=expected)
    else:
        expected = register_store(boundary, calls)
    register_manager(builder)

    with composed(builder, mode) as runtime:
        assert calls == []
        assert runtime.resolve(Manager).storage is expected
        assert calls == ([] if as_instance else [expected])


@pytest.mark.parametrize("keys", ["implementation", "union", "generic-union"])
def test_equivalent_source_keys_count_once(mode, keys):
    class Contract:
        pass

    class Store(Contract):
        pass

    if keys == "implementation":
        first, second = Contract, Store
    elif keys == "union":
        first, second = int | str, str | int
    else:
        first, second = frozenset[int | str], frozenset[str | int]
    builder = ContainerBuilder()
    boundary = builder.create_boundary(
        "feature",
        exposes=tuple(
            Expose(key, alias=BoundaryAlias(Storage, tags=(Tag(label),)))
            for key, label in ((first, "first"), (second, "second"))
        ),
    )
    expected = frozenset({"value"}) if keys == "generic-union" else "value"
    if keys == "implementation":
        boundary.register(Contract, Store, lifespan="singleton")
    else:
        boundary.register(first, instance=expected)
    register_manager(builder)

    with composed(builder, mode) as runtime:
        store = runtime.resolve(Manager).storage
        if keys == "implementation":
            assert isinstance(store, Store)
        else:
            assert store is expected


def test_distinct_source_keys_without_typevar_bindings_compete(mode):
    class Contract:
        pass

    class Store(Contract, list):
        def __init__(self):
            super().__init__()

    builder = ContainerBuilder()
    boundary = builder.create_boundary(
        "feature",
        exposes=(
            Expose(Contract, alias=BoundaryAlias(Storage, tags=(Tag("contract"),))),
            Expose(Store[int], alias=BoundaryAlias(Storage, tags=(Tag("int"),))),
            Expose(Store[str], alias=BoundaryAlias(Storage, tags=(Tag("str"),))),
        ),
    )
    boundary.register(Contract, Store)
    register_manager(builder)

    assert_failure(builder, mode, [], count=3)


@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize(
    ("implementation_argument", "strict", "fixed_argument"),
    [(int, True, None), (str, True, None), (str, False, None), (str, True, int), (int, True, str)],
)
def test_nominal_pep585_views_use_positional_bindings(mode, reverse, implementation_argument, strict, fixed_argument):
    calls = []

    class Port(UserList):
        def __init__(self, arguments: tuple):
            super().__init__()
            self.arguments = arguments
            calls.append(self)

    class Store(Port):
        pass

    class FixedStore(Port[fixed_argument]):  # ty: ignore[not-subscriptable]
        pass

    implementation = Store if fixed_argument is None else FixedStore
    # These classes inherit runtime subscripting without declaring a TypeVar.
    contract_key = Port[int]  # ty: ignore[not-subscriptable]
    implementation_key = implementation[implementation_argument]  # ty: ignore[not-subscriptable]
    builder = ContainerBuilder()
    boundary = expose_storage_views(builder, contract_key, implementation_key, reverse=reverse)
    boundary.register(
        Port,
        implementation,
        arguments={"arguments": derive(lambda ctx: get_args(ctx.component.service_type))},
        lifespan="singleton" if implementation_argument is int else "transient",
    )
    if strict:
        register_manager(builder)
        if implementation_argument is str or fixed_argument is str:
            assert_failure(builder, mode, calls)
            return

    with composed(builder, mode) as runtime:
        assert calls == []
        selected = runtime.resolve(Manager).storage if strict else None
        views = runtime.resolve(StorageViews)
        assert views.contract.arguments == (int,)
        assert views.implementation.arguments == (implementation_argument,)
        if strict:
            assert selected is views.contract is views.implementation
            assert calls == [views.contract]
        else:
            assert calls == [views.contract, views.implementation]


@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize(
    ("base", "contract_value", "implementation_value", "strict", "ambiguous"),
    [
        ("bare", int, int, True, False),
        ("bare", int, bool, True, True),
        ("bare", int, bool, False, False),
        ("fixed", int, int, True, False),
        ("equal paths", int, int, True, False),
        ("fixed", bool, bool, True, True),
        ("conflicting", int, int, True, True),
    ],
)
def test_dict_and_defaultdict_views_use_positional_bindings(
    mode, reverse, base, contract_value, implementation_value, strict, ambiguous
):
    calls = []

    class Fixed(defaultdict[str, int]):
        pass

    class Other(defaultdict[str, bool]):
        pass

    class Same(defaultdict[str, int]):
        pass

    class EqualPaths(Fixed, Same):
        pass

    class Conflicting(Fixed, Other):  # ty: ignore[invalid-generic-class]
        pass

    bases = {"bare": defaultdict, "fixed": Fixed, "equal paths": EqualPaths, "conflicting": Conflicting}

    class Store(bases[base]):  # ty: ignore[unsupported-base]
        def __init__(self, arguments: tuple):
            super().__init__()
            self.arguments = arguments
            calls.append(self)

    builder = ContainerBuilder()
    boundary = expose_storage_views(
        builder, dict[str, contract_value], Store[str, implementation_value], reverse=reverse
    )
    boundary.register(
        dict,
        Store,
        arguments={"arguments": derive(lambda ctx: get_args(ctx.component.service_type))},
        lifespan="singleton" if strict else "transient",
    )
    if strict:
        register_manager(builder)
        if ambiguous:
            assert_failure(builder, mode, calls)
            return

    with composed(builder, mode) as runtime:
        assert calls == []
        views = runtime.resolve(StorageViews)
        assert views.contract.arguments == (str, contract_value)
        assert views.implementation.arguments == (str, implementation_value)
        if strict:
            assert runtime.resolve(Manager).storage is views.contract is views.implementation
            assert calls == [views.contract]
        else:
            assert calls == [views.contract, views.implementation]


@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize("contract_key", [dict[str, int], dict[str, bool], dict])
def test_bare_implementation_view_keeps_inherited_positional_bindings(mode, reverse, contract_key):
    calls = []

    class Store(defaultdict[str, int]):
        def __init__(self):
            super().__init__()
            calls.append(self)

    builder = ContainerBuilder()
    boundary = expose_storage_views(builder, contract_key, Store, reverse=reverse)
    boundary.register(dict, Store, lifespan="singleton")
    register_manager(builder)

    if contract_key != dict[str, int]:
        assert_failure(builder, mode, calls)
        return

    with composed(builder, mode) as runtime:
        assert calls == []
        views = runtime.resolve(StorageViews)
        assert runtime.resolve(Manager).storage is views.contract is views.implementation
        assert calls == [views.contract]


@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize("strict", [False, True])
@pytest.mark.parametrize("nominal", [False, True])
def test_implementation_view_keeps_fixed_positions_outside_the_contract_hierarchy(mode, reverse, strict, nominal):
    calls = []

    class Contract:
        pass

    class Store(dict[str, int]):
        def __init__(self, arguments: tuple):
            super().__init__()
            self.arguments = arguments
            calls.append(self)

    class NominalStore(Contract, Store):
        pass

    def source_arguments(ctx):
        request = ctx.component.service_type
        return get_args(request) or tuple(
            argument for base in getattr(request, "__orig_bases__", ()) for argument in get_args(base)
        )

    contract = Contract if nominal else Mapping[str, object]
    implementation = NominalStore if nominal else Store
    builder = ContainerBuilder()
    boundary = expose_storage_views(builder, contract, implementation, reverse=reverse)
    boundary.register(contract, implementation, arguments={"arguments": derive(source_arguments)}, lifespan="transient")
    if strict:
        register_manager(builder)
        assert_failure(builder, mode, calls)
        return

    with composed(builder, mode) as runtime:
        assert calls == []
        views = runtime.resolve(StorageViews)
        assert views.contract.arguments == (() if nominal else (str, object))
        assert views.implementation.arguments == (str, int)
        assert calls == [views.contract, views.implementation]


@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize(("bare", "different_family"), [(False, False), (True, False), (False, True)])
@pytest.mark.parametrize("value_type", [int, bool])
def test_custom_alias_views_keep_inherited_positional_bindings(mode, reverse, bare, different_family, value_type):
    calls = []

    class Alias(GenericAlias):
        def __eq__(self, other):
            return type(self) is type(other) and super().__eq__(other)

        __hash__ = GenericAlias.__hash__

    class Port(dict):
        @classmethod
        def __class_getitem__(cls, arguments):
            return Alias(cls, arguments)

    class Bridge(Port):
        pass

    class Fixed(Bridge[str, int]):
        pass

    class Store(Fixed):
        def __init__(self):
            super().__init__()
            calls.append(self)

    class OtherAlias(Alias):
        pass

    class OtherStore(Store):
        @classmethod
        def __class_getitem__(cls, arguments):
            return OtherAlias(cls, arguments)

    builder = ContainerBuilder()
    implementation = OtherStore if different_family else Store
    implementation_key = implementation if bare else implementation[str, value_type]
    boundary = expose_storage_views(builder, Port[str, value_type], implementation_key, reverse=reverse)
    boundary.register(Port, implementation, lifespan="singleton")
    register_manager(builder)

    if value_type is bool or different_family:
        assert_failure(builder, mode, calls)
        return

    with composed(builder, mode) as runtime:
        assert calls == []
        views = runtime.resolve(StorageViews)
        assert runtime.resolve(Manager).storage is views.contract is views.implementation
        assert calls == [views.contract]


class LabeledAlias(GenericAlias):
    def __new__(cls, origin, arguments, label=None):
        alias = super().__new__(cls, origin, arguments)
        object.__setattr__(alias, "label", label)
        return alias

    def __eq__(self, other):
        if type(self) is not type(other):
            return False
        return super().__eq__(other) and label_of(self) == label_of(other)

    def __hash__(self):
        return hash((super().__hash__(), label_of(self)))


def label_of(key):
    return object.__getattribute__(key, "label") if isinstance(key, LabeledAlias) else None


@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize(
    ("views", "strict"),
    [
        ("different labels", True),
        ("different labels", False),
        ("same label", True),
        ("reconstructible label", True),
        ("reconstruction raises", True),
    ],
)
def test_positional_alias_round_trip_preserves_instance_equality_state(mode, reverse, strict, views):
    calls = []

    class Port:
        @classmethod
        def __class_getitem__(cls, arguments):
            if views == "reconstruction raises":
                raise RuntimeError("Use explicitly labeled views")
            return LabeledAlias(cls, arguments)

    class Store(Port):
        def __init__(self, label: str | None):
            self.label = label
            calls.append(self)

    if views == "reconstructible label":
        first, second = Port[str, int], Store[str, int]
    else:
        first = LabeledAlias(Store, (str, int), "first")
        second = LabeledAlias(Store, (str, int), "first" if views == "same label" else "second")
    builder = ContainerBuilder()
    boundary = expose_storage_views(builder, first, second, reverse=reverse)
    boundary.register(
        Port,
        Store,
        arguments={"label": derive(lambda ctx: label_of(ctx.component.service_type))},
        lifespan="singleton" if strict else "transient",
    )
    if strict:
        register_manager(builder)
        if views in ("different labels", "reconstruction raises"):
            assert_failure(builder, mode, calls)
            return

    with composed(builder, mode) as runtime:
        assert calls == []
        tagged = runtime.resolve(StorageViews)
        assert tagged.contract.label == label_of(first)
        assert tagged.implementation.label == label_of(second)
        if strict:
            assert runtime.resolve(Manager).storage is tagged.contract is tagged.implementation
            assert calls == [tagged.contract]
        else:
            assert calls == [tagged.contract, tagged.implementation]


@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize("implementation_view", [False, True])
@pytest.mark.parametrize(("second_label", "strict"), [("first", True), ("second", True), ("second", False)])
def test_explicit_alias_with_no_arguments_keeps_its_native_identity(
    mode, reverse, implementation_view, second_label, strict
):
    calls = []
    Item = ExtendedTypeVar("Item", default=int)

    class Port(Generic[Item]):
        @classmethod
        def __class_getitem__(cls, arguments):
            return LabeledAlias(cls, arguments)

    class Store(Port[Item], Generic[Item]):
        def __init__(self, label: str | None):
            self.label = label
            calls.append(self)

    source = Store if implementation_view else Port
    builder = ContainerBuilder()
    boundary = expose_storage_views(
        builder, LabeledAlias(source, (), "first"), LabeledAlias(source, (), second_label), reverse=reverse
    )
    boundary.register(
        Port,
        Store,
        arguments={"label": derive(lambda ctx: label_of(ctx.component.service_type))},
        lifespan="singleton" if strict else "transient",
    )
    if strict:
        register_manager(builder)
        if second_label != "first":
            assert_failure(builder, mode, calls)
            return

    with composed(builder, mode) as runtime:
        assert calls == []
        tagged = runtime.resolve(StorageViews)
        assert tagged.contract.label == "first"
        assert tagged.implementation.label == second_label
        if strict:
            assert runtime.resolve(Manager).storage is tagged.contract is tagged.implementation
            assert calls == [tagged.contract]
        else:
            assert calls == [tagged.contract, tagged.implementation]


@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize("strict", [False, True])
def test_default_spellout_requires_the_reconstructed_positions_to_match(mode, reverse, strict):
    calls = []
    Item = ExtendedTypeVar("Item", default=int)

    class Port(Generic[Item]):
        @classmethod
        def __class_getitem__(cls, argument):
            return GenericAlias(cls, (str,))

        def __init__(self, value: type):
            self.value = value
            calls.append(self)

    def source_argument(ctx):
        explicit = get_args(ctx.component.service_type)
        return explicit[0] if explicit else ctx.component.generic_mapping[Item]

    builder = ContainerBuilder()
    boundary = expose_storage_views(builder, Port, Port[str], reverse=reverse)
    boundary.register(Port, arguments={"value": derive(source_argument)}, lifespan="transient")
    if strict:
        register_manager(builder)
        assert_failure(builder, mode, calls)
        return

    with composed(builder, mode) as runtime:
        assert calls == []
        tagged = runtime.resolve(StorageViews)
        assert tagged.contract.value is int
        assert tagged.implementation.value is str
        assert calls == [tagged.contract, tagged.implementation]


@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize(("both_unpacked", "strict"), [(False, True), (False, False), (True, True)])
def test_unpacked_native_alias_keeps_its_native_identity(mode, reverse, both_unpacked, strict):
    calls = []

    class Port(dict):
        pass

    class Store(Port):
        def __init__(self, unpacked: bool):
            super().__init__()
            self.unpacked = unpacked
            calls.append(self)

    args = (str, int)
    ordinary = GenericAlias(Store, args)
    first = next(iter(ordinary))
    second = next(iter(GenericAlias(Store, args))) if both_unpacked else ordinary
    builder = ContainerBuilder()
    boundary = expose_storage_views(builder, first, second, reverse=reverse)
    boundary.register(
        Port,
        Store,
        arguments={"unpacked": derive(lambda ctx: getattr(ctx.component.service_type, "__unpacked__", False))},
        lifespan="singleton" if strict else "transient",
    )
    if strict:
        register_manager(builder)
        if not both_unpacked:
            assert_failure(builder, mode, calls)
            return

    with composed(builder, mode) as runtime:
        assert calls == []
        tagged = runtime.resolve(StorageViews)
        assert tagged.contract.unpacked is True
        assert tagged.implementation.unpacked is both_unpacked
        if strict:
            assert runtime.resolve(Manager).storage is tagged.contract is tagged.implementation
            assert calls == [tagged.contract]
        else:
            assert calls == [tagged.contract, tagged.implementation]


@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize(
    ("contract_signature", "implementation_signature"),
    [
        (([], int), ([], int)),
        (([int], int), ([int], int)),
        (([int, str], int), ([int, str], int)),
        ((Ellipsis, int), (Ellipsis, int)),
        (([int], int), ([str], int)),
        (([int], int), ([int], bool)),
        (([], int), (Ellipsis, int)),
    ],
)
def test_callable_views_use_their_full_signature(mode, reverse, contract_signature, implementation_signature):
    calls = []

    class Handler(Callable):
        def __init__(self, arguments: tuple):
            self.arguments = arguments
            calls.append(self)

        def __call__(self, *values):
            return values

    class Store(Handler):
        pass

    contract_key = Handler[contract_signature]
    implementation_key = Store[implementation_signature]
    builder = ContainerBuilder()
    boundary = expose_storage_views(builder, contract_key, implementation_key, reverse=reverse)
    boundary.register(
        Handler,
        Store,
        arguments={"arguments": derive(lambda ctx: get_args(ctx.component.service_type))},
        lifespan="singleton",
    )
    register_manager(builder)
    if contract_signature != implementation_signature:
        assert_failure(builder, mode, calls)
        return

    with composed(builder, mode) as runtime:
        assert calls == []
        views = runtime.resolve(StorageViews)
        assert runtime.resolve(Manager).storage is views.contract is views.implementation
        assert views.contract.arguments == get_args(contract_key)
        assert calls == [views.contract]


@pytest.mark.parametrize("view", ["unbound", "structural", "conflicting"])
def test_closed_registration_and_plain_implementation_views_require_matching_bindings(mode, view):
    class Contract(Generic[T]):
        pass

    class Unbound(Contract):
        pass

    class Conflicting(Contract[str]):
        pass

    class GenericPort(Protocol[T]):
        pass

    class Port(GenericPort[int], Protocol):
        pass

    class Structural(GenericPort[int]):
        def __init__(self, value: type):
            self.value = value

    implementations = {
        "unbound": Unbound,
        "structural": Structural,
        "conflicting": Conflicting,
    }
    service_key = Port if view == "structural" else Contract[int]
    implementation_key = implementations[view]
    builder = ContainerBuilder()
    boundary = builder.create_boundary(
        "feature",
        exposes=(
            Expose(service_key, alias=BoundaryAlias(Storage, tags=(Tag("contract"),))),
            Expose(implementation_key, alias=BoundaryAlias(Storage, tags=(Tag("implementation"),))),
        ),
    )
    arguments = {"value": generic_arg(T)} if view == "structural" else {}
    boundary.register(service_key, implementation_key, arguments=arguments, lifespan="singleton")
    register_manager(builder)

    if view == "structural":
        with composed(builder, mode) as runtime:
            store = runtime.resolve(Manager).storage
            assert isinstance(store, implementation_key)
            assert store.value is int
    else:
        assert_failure(builder, mode, [])


@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize("selection", ["contract", "implementation", "both"])
@pytest.mark.parametrize("view", ["plain-audited", "generic-audited", "duck-typed"])
def test_source_views_with_distinct_derived_bindings_compete(mode, reverse, selection, view):
    calls = []
    u = TypeVar("u")

    class Contract(Generic[T]):
        pass

    class Audit(Generic[u]):
        pass

    class Store:
        def __init__(self, value: object):
            self.value = value
            calls.append(self)

    class AuditedStore(Contract[int], Audit[str], Store):
        pass

    class GenericAuditedStore(Contract[T], Audit[str], Store, Generic[T]):
        pass

    if view == "duck-typed":
        service, implementation, implementation_key = Contract[int], Store, Store
        variable, contract_value, implementation_value = T, int, None
    elif view == "plain-audited":
        service, implementation, implementation_key = Contract[int], AuditedStore, AuditedStore
        variable, contract_value, implementation_value = u, None, str
    else:
        service, implementation, implementation_key = Contract, GenericAuditedStore, GenericAuditedStore[int]
        variable, contract_value, implementation_value = u, None, str
    source_keys = (("contract", Contract[int]), ("implementation", implementation_key))
    builder = ContainerBuilder()
    boundary = builder.create_boundary(
        "feature",
        exposes=tuple(
            Expose(key, alias=BoundaryAlias(Storage, tags=(Tag(label),)))
            for label, key in (reversed(source_keys) if reverse else source_keys)
        ),
    )
    boundary.register(
        service, implementation, arguments={"value": derive(lambda ctx: ctx.component.generic_mapping.get(variable))}
    )
    if selection == "both":
        register_manager(builder)
        assert_failure(builder, mode, calls)
    else:
        builder.register(Manager, arguments={"storage": select(cf.has_tag(selection), require_one=True)})
        with composed(builder, mode) as runtime:
            assert calls == []
            store = runtime.resolve(Manager).storage
            assert store.value is (contract_value if selection == "contract" else implementation_value)
            assert calls == [store]


@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize("closed", [False, True])
def test_protocol_and_unrelated_generic_implementation_share_a_specialization(mode, reverse, closed):
    calls = []

    class Port(Protocol[T]):
        def get(self) -> T: ...

    class Store(Generic[T]):
        def __init__(self, value: type[T]):
            self.value = value
            calls.append(self)

        def get(self) -> T:
            return self.value()

    class Views:
        def __init__(self, contract: Storage, implementation: Storage):
            self.contract = contract
            self.implementation = implementation

    source_keys = (("contract", Port[int]), ("implementation", Store[int]))
    builder = ContainerBuilder()
    boundary = builder.create_boundary(
        "feature",
        exposes=tuple(
            Expose(key, alias=BoundaryAlias(Storage, tags=(Tag(label),)))
            for label, key in (reversed(source_keys) if reverse else source_keys)
        ),
    )
    boundary.register(
        Port[int] if closed else Port,  # ty: ignore[invalid-argument-type]
        Store,
        arguments={"value": generic_arg(T)},
        lifespan="singleton",
    )
    register_manager(builder)
    builder.register(Views, arguments={label: select(cf.has_tag(label), require_one=True) for label, _ in source_keys})

    with composed(builder, mode) as runtime:
        assert calls == []
        store = runtime.resolve(Manager).storage
        views = runtime.resolve(Views)
        assert store is views.contract is views.implementation
        assert store.value is int
        assert calls == [store]


@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize(
    "binding", ["symbolic", "bare-service", "bare-implementation", "dependent-default", "different"]
)
def test_bare_generic_implementation_and_service_share_effective_bindings(mode, reverse, binding):
    calls = []
    Item = ExtendedTypeVar("Item", default=int)
    Related = ExtendedTypeVar("Related", default=Item)

    class Values:
        def __init__(self, value: object, related: object = None):
            self.value = value
            self.related = related
            calls.append(self)

    class Contract(Generic[T]):
        pass

    class Store(Contract[T], Values, Generic[T]):
        pass

    class DefaultedContract(Generic[Item]):
        pass

    class DefaultedStore(DefaultedContract[Item], Values, Generic[Item]):
        pass

    class DependentContract(Generic[Item, Related]):
        pass

    class DependentStore(DependentContract[Item, Related], Values, Generic[Item, Related]):
        pass

    class Views:
        def __init__(self, contract: Storage, implementation: Storage):
            self.contract = contract
            self.implementation = implementation

    if binding == "symbolic":
        service, service_key, implementation = Contract, Contract, Store
        implementation_key = Store
        arguments = {"value": generic_arg(T)}
        expected = (T, None)
    elif binding == "dependent-default":
        service, service_key, implementation = DependentContract, DependentContract[int, int], DependentStore
        implementation_key = DependentStore
        arguments = {"value": generic_arg(Item), "related": generic_arg(Related)}
        expected = (int, int)
    else:
        service, implementation = DefaultedContract, DefaultedStore
        service_key = {
            "bare-service": DefaultedContract,
            "bare-implementation": DefaultedContract[int],
            "different": DefaultedContract[str],
        }[binding]
        implementation_key = DefaultedStore[int] if binding == "bare-service" else DefaultedStore
        arguments = {"value": generic_arg(Item)}
        expected = None if binding == "different" else (int, None)
    source_keys = (("contract", service_key), ("implementation", implementation_key))
    builder = ContainerBuilder()
    boundary = builder.create_boundary(
        "feature",
        exposes=tuple(
            Expose(key, alias=BoundaryAlias(Storage, tags=(Tag(label),)))
            for label, key in (reversed(source_keys) if reverse else source_keys)
        ),
    )
    boundary.register(service, implementation, arguments=arguments, lifespan="singleton")
    register_manager(builder)
    if expected is None:
        assert_failure(builder, mode, calls)
        return
    builder.register(Views, arguments={label: select(cf.has_tag(label), require_one=True) for label, _ in source_keys})

    with composed(builder, mode) as runtime:
        assert calls == []
        store = runtime.resolve(Manager).storage
        views = runtime.resolve(Views)
        assert store is views.contract is views.implementation
        assert (store.value, store.related) == expected
        assert calls == [store]


@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize("strict", [False, True])
def test_typing_and_builtin_aliases_keep_distinct_generic_bindings(mode, reverse, strict):
    class Store(Generic[T]):
        def __init__(self, value: type):
            self.value = value

    class Views:
        def __init__(self, first: Storage, second: Storage):
            self.first = first
            self.second = second

    source_keys = (("builtin", Store[list[int]]), ("typing", Store[TypingList[int]]))
    builder = ContainerBuilder()
    boundary = builder.create_boundary(
        "feature",
        exposes=tuple(
            Expose(key, alias=BoundaryAlias(Storage, tags=(Tag(label),)))
            for label, key in (reversed(source_keys) if reverse else source_keys)
        ),
    )
    boundary.register(Store, arguments={"value": generic_arg(T)}, lifespan="transient")
    if strict:
        register_manager(builder)
        assert_failure(builder, mode, [])
    else:
        builder.register(
            Views,
            arguments={"first": select(cf.has_tag("builtin")), "second": select(cf.has_tag("typing"))},
        )
        with composed(builder, mode) as runtime:
            views = runtime.resolve(Views)
            assert views.first.value == list[int]
            assert views.second.value == TypingList[int]


@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize(
    ("view", "selection", "expected"),
    [
        ("matching", "both", (int, str, None)),
        ("different", "both", None),
        ("additional", "both", None),
        ("additional", "contract", (int, str, None)),
        ("additional", "implementation", (int, str, str)),
    ],
)
def test_reordered_implementation_view_requires_equivalent_bindings(mode, reverse, view, selection, expected):
    calls = []
    u = TypeVar("u")
    a = TypeVar("a")
    b = TypeVar("b")

    class Contract(Generic[T, u]):
        pass

    class Values:
        def __init__(self, first: type, second: type, extra: object):
            self.first = first
            self.second = second
            self.extra = extra
            calls.append(self)

    class Store(Contract[T, u], Values, Generic[u, T]):
        pass

    class ExtendedStore(Contract[b, a], Values, Generic[a, b]):
        pass

    implementation = ExtendedStore if view == "additional" else Store
    implementation_key = implementation[int, str] if view == "different" else implementation[str, int]
    source_keys = (("contract", Contract[int, str]), ("implementation", implementation_key))
    builder = ContainerBuilder()
    boundary = builder.create_boundary(
        "feature",
        exposes=tuple(
            Expose(key, alias=BoundaryAlias(Storage, tags=(Tag(label),)))
            for label, key in (reversed(source_keys) if reverse else source_keys)
        ),
    )
    boundary.register(
        Contract,
        implementation,
        arguments={
            "first": generic_arg(T),
            "second": generic_arg(u),
            "extra": derive(lambda ctx: ctx.component.generic_mapping.get(a)),
        },
    )
    if selection == "both":
        register_manager(builder)
    else:
        builder.register(Manager, arguments={"storage": select(cf.has_tag(selection), require_one=True)})
    if expected is None:
        assert_failure(builder, mode, calls)
    else:
        with composed(builder, mode) as runtime:
            assert calls == []
            store = runtime.resolve(Manager).storage
            assert (store.first, store.second, store.extra) == expected
            assert calls == [store]


def test_generic_implementation_view_keeps_independent_bindings(mode):
    u = TypeVar("u")

    class Store(PrivateStorage[T], Generic[T, u]):
        def __init__(self, value: type):
            self.value = value

    builder = ContainerBuilder()
    boundary = builder.create_boundary(
        "feature",
        exposes=(
            Expose(Store[int, str], alias=BoundaryAlias(Storage, tags=(Tag("text"),))),
            Expose(Store[int, bool], alias=BoundaryAlias(Storage, tags=(Tag("flag"),))),
        ),
    )
    boundary.register(PrivateStorage, Store, arguments={"value": generic_arg(u)})
    register_manager(builder)

    assert_failure(builder, mode, [])


def test_generic_implementation_view_keeps_distinct_argument_bindings(mode):
    T = TypeVar("T")

    class Store(PrivateStorage[list[T]], Generic[T]):
        def __init__(self, value: type):
            self.value = value

    builder = ContainerBuilder()
    boundary = builder.create_boundary(
        "feature",
        exposes=(
            Expose(PrivateStorage[list[int]], alias=BoundaryAlias(Storage, tags=(Tag("contract"),))),
            Expose(Store[int], alias=BoundaryAlias(Storage, tags=(Tag("implementation"),))),
        ),
    )
    boundary.register(PrivateStorage, Store, arguments={"value": generic_arg(T)})
    register_manager(builder)

    assert_failure(builder, mode, [])


def test_strict_collection_selection_injects_all_matching_members_in_order(mode):
    class Collection:
        def __init__(self, stores: list[Storage]):
            self.stores = stores

    calls = []
    builder = ContainerBuilder()
    first = register_store(builder, calls, tags=[Tag("included")])
    register_store(builder, calls)
    second = register_store(builder, calls, tags=[Tag("included")])
    builder.register(Collection, arguments={"stores": select(cf.has_tag("included"), require_one=True)})

    with composed(builder, mode) as runtime:
        assert calls == []
        assert runtime.resolve(Collection).stores == [second, first]
        assert calls == [second, first]


def test_provider_keeps_its_ambiguity_rule_across_scopes(mode):
    class Deferred:
        def __init__(self, storage: Provider[Storage]):
            self.storage = storage

    calls = []
    root = ContainerBuilder()
    register_store(root, calls)
    composition = root.retain_composition()
    with root.build() as parent:
        direct = ScopeBuilder(parent, composition=composition)
        expected = register_store(direct, calls)
        register_manager(direct)
        with composed(direct, mode) as runtime:
            assert calls == []
            assert runtime.resolve(Manager).storage is expected

        calls.clear()
        deferred = ScopeBuilder(parent, composition=composition)
        register_store(deferred, calls)
        deferred.register(Deferred, arguments={"storage": select(require_one=True)})
        if mode == "build":
            with pytest.raises(ContainerBuildError) as caught:
                deferred.build()
            assert caught.value.code == "provider-ambiguous-component"
        else:
            with deferred.verify() as report:
                assert {issue.code for issue in report.errors} == {"provider-ambiguous-component"}, report.to_text()
        assert calls == []


@pytest.mark.parametrize("activation", ["constructor", "factory", "fallback"])
@pytest.mark.parametrize("specializations", [(int, str), (str, int)])
def test_boundary_aliases_of_distinct_specializations_compete(mode, activation, specializations):
    class GenericStorage(Generic[T]):
        def __init__(self, value_type: type):
            self.value_type = value_type

    builder = ContainerBuilder()
    source = builder.create_boundary(
        "feature",
        exposes=tuple(
            Expose(GenericStorage[value_type], alias=BoundaryAlias(Storage, tags=(Tag(value_type.__name__),)))
            for value_type in specializations
        ),
    )
    arguments = {"value_type": generic_arg(T)}
    if activation == "factory":
        source.register(GenericStorage, factory=GenericStorage, arguments=arguments, lifespan="transient")
    elif activation == "fallback":
        source.register_fallback(GenericStorage, arguments=arguments, lifespan="transient")
    else:
        source.register(GenericStorage, arguments=arguments, lifespan="transient")
    register_manager(builder)

    assert_failure(builder, mode, [])


def test_preview_does_not_hide_duplicates_added_later(mode):
    calls = []
    root = ContainerBuilder()
    register_store(root, calls)
    composition = root.retain_composition()
    with root.build() as parent:
        child = ScopeBuilder(parent, composition=composition)
        register_store(child, calls)
        register_manager(child)
        assert child.has_component(Manager)
        register_store(child, calls)
        assert_failure(child, mode, calls)


@pytest.mark.parametrize("tier", ["ordinary", "fallback", "fallback-with-precedence", "fallback-with-preference"])
def test_strict_generic_selection_respects_exact_match_and_fallback_preferences(mode, tier):
    class GenericStorage(Generic[T]):
        pass

    class Consumer:
        def __init__(self, storage: GenericStorage[int]):
            self.storage = storage

    builder = ContainerBuilder()
    exact = GenericStorage[int]()
    general = GenericStorage()
    register = builder.register if tier == "ordinary" else builder.register_fallback
    register(GenericStorage[int], factory=lambda: exact)
    register(
        GenericStorage,
        factory=lambda: general,
        tags=[Tag("general")],
        parent_precedence=10 if tier == "fallback-with-precedence" else 0,
    )
    preference = prefer(cf.has_tag("general")) if tier == "fallback-with-preference" else None
    builder.register(Consumer, arguments={"storage": select(require_one=True, prefer=preference)})
    expected = exact if tier in ("ordinary", "fallback") else general
    with composed(builder, mode) as runtime:
        assert runtime.resolve(Consumer).storage is expected


def test_exact_fallback_precedes_open_fallback_found_by_implementation_type(mode):
    class GenericStorage(Storage, Generic[T]):
        pass

    class Consumer:
        def __init__(self, storage: GenericStorage[int]):
            self.storage = storage

    builder = ContainerBuilder()
    exact = GenericStorage[int]()
    builder.register_fallback(GenericStorage[int], factory=lambda: exact)
    builder.register_fallback(Storage, GenericStorage)
    builder.register(Consumer, arguments={"storage": select(require_one=True)})

    with composed(builder, mode) as runtime:
        assert runtime.resolve(Consumer).storage is exact


@pytest.mark.parametrize("strict, duplicate", [(False, False), (True, False), (True, True)])
def test_inherited_root_registration_precedes_child_boundary_exposure(mode, strict, duplicate):
    calls = []
    root = ContainerBuilder()
    expected = register_store(root, calls)
    if duplicate:
        register_store(root, calls)
    composition = root.retain_composition()
    with root.build() as parent:
        child = ScopeBuilder(parent, composition=composition)
        boundary = child.create_boundary("feature", exposes=(Expose(Storage),))
        register_store(boundary, calls)
        child.register(Manager, arguments={"storage": select(require_one=strict)})

        if duplicate:
            assert_failure(child, mode, calls)
        else:
            with composed(child, mode) as runtime:
                assert calls == []
                assert runtime.resolve(Manager).storage is expected
                assert calls == [expected]


class PublicStorage(Generic[T]):
    pass


class PrivateStorage(Generic[T]):
    pass


class GenericManager:
    def __init__(self, storage: PublicStorage[int]):
        self.storage = storage


@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize("through_use", [False, True])
def test_public_generic_contract_does_not_inherit_private_pattern_priority(mode, reverse, through_use):
    class PatternStorage(Generic[T]):
        pass

    builder = ContainerBuilder()
    pattern_name, open_name = ("beta", "alpha") if reverse else ("alpha", "beta")
    public = PublicStorage[T]
    pattern = builder.create_boundary(
        pattern_name, exposes=(Expose(PatternStorage[list[T]], alias=BoundaryAlias(public)),)
    )
    pattern.register_pattern(PatternStorage[list[T]], factory=PatternStorage)
    ordinary = builder.create_boundary(open_name, exposes=(Expose(PrivateStorage[T], alias=BoundaryAlias(public)),))
    ordinary.register(PrivateStorage, factory=PrivateStorage)
    consumer = (
        builder.create_boundary(
            "consumer",
            uses=tuple(Use(name, public) for name in ("alpha", "beta")),
            exposes=(Expose(GenericManager),),
        )
        if through_use
        else builder
    )
    consumer.register(GenericManager, arguments={"storage": select(require_one=True)})

    assert_failure(builder, mode, [])


def test_distinct_public_contracts_can_admit_the_same_specialization(mode):
    u = TypeVar("u")
    builder = ContainerBuilder()
    source = builder.create_boundary(
        "feature",
        exposes=(
            Expose(PrivateStorage[T], alias=BoundaryAlias(PublicStorage[T])),
            Expose(PrivateStorage[u], alias=BoundaryAlias(PublicStorage[u])),
        ),
    )
    expected = PrivateStorage[int]()
    source.register(PrivateStorage, factory=lambda: expected)
    builder.register(GenericManager, arguments={"storage": select(require_one=True)})

    with composed(builder, mode) as runtime:
        assert runtime.resolve(GenericManager).storage is expected


@pytest.mark.parametrize("through_use", [False, True])
@pytest.mark.parametrize(
    "local_open, exposed_open, fallback, strict",
    [
        (False, True, False, False),
        (False, True, False, True),
        (False, True, True, False),
        (False, True, True, True),
        (True, False, True, False),
        (True, False, True, True),
        (True, True, True, True),
    ],
)
def test_generic_boundary_selection_uses_the_winners_public_tier(
    mode, through_use, local_open, exposed_open, fallback, strict
):
    builder = ContainerBuilder()
    if fallback:
        public = PublicStorage[T] if exposed_open else PublicStorage[int]
        private = PrivateStorage[T] if exposed_open else PrivateStorage[int]
        source = builder.create_boundary("source", exposes=(Expose(private, alias=BoundaryAlias(public)),))
        source.register_fallback(PrivateStorage, factory=PrivateStorage)
    else:
        public = PublicStorage
        source = builder.create_boundary("source", exposes=(Expose(public),))
        source.register(PublicStorage, factory=PublicStorage)

    consumer = (
        builder.create_boundary("consumer", uses=(Use("source", public),), exposes=(Expose(GenericManager),))
        if through_use
        else builder
    )
    expected = PublicStorage[int]()
    register = consumer.register_fallback if fallback else consumer.register
    register(PublicStorage if local_open else PublicStorage[int], factory=lambda: expected)
    consumer.register(GenericManager, arguments={"storage": select(require_one=strict)})

    if local_open and exposed_open:
        assert_failure(builder, mode, [])
    else:
        with composed(builder, mode) as runtime:
            assert runtime.resolve(GenericManager).storage is expected


@pytest.mark.parametrize("local_broad, exposed_broad", [(False, False), (False, True), (True, False), (True, True)])
def test_strict_generic_boundary_counts_patterns_of_the_same_specificity(mode, local_broad, exposed_broad):
    class PatternManager:
        def __init__(self, storage: PublicStorage[list[int]]):
            self.storage = storage

    builder = ContainerBuilder()
    expected = PublicStorage[list[int]]()
    builder.register_pattern(PublicStorage[T] if local_broad else PublicStorage[list[T]], factory=lambda: expected)
    u = TypeVar("u")
    private = PrivateStorage[u] if exposed_broad else PrivateStorage[list[u]]
    public = PublicStorage[u] if exposed_broad else PublicStorage[list[u]]
    source = builder.create_boundary("source", exposes=(Expose(private, alias=BoundaryAlias(public)),))
    source.register_pattern(private, factory=PrivateStorage)
    builder.register(PatternManager, arguments={"storage": select(require_one=True)})

    if not (local_broad or exposed_broad):
        assert_failure(builder, mode, [])
    else:
        with composed(builder, mode) as runtime:
            assert runtime.resolve(PatternManager).storage is expected
