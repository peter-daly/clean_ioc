"""Composition declarations, visibility lookups, and reusable snapshots."""

from __future__ import annotations

import concurrent.futures
import threading
import types
import typing
from collections import defaultdict, deque
from collections.abc import Callable, Hashable, Iterable, Mapping
from dataclasses import dataclass, field, fields
from typing import Any, cast, get_args, get_origin

from . import _legacy as legacy
from . import registration_patterns as patterns
from ._decorator_templates import (
    _DecoratorTemplateDefinition,
    _GeneratedDecoratorDefinition,
    _TemplateSourceSelection,
)
from ._origins import _SYNTHETIC_ORIGIN, _Origin, _Source
from ._registration_templates import _GeneratedRegistration, _RegistrationTemplateDefinition
from .boundaries import Expose, Use
from .components import Component, ComponentFilter, LifespanPolicy, RootPolicy, ScopePolicy
from .generic_utils import _typevars_in
from .preferences import ComponentPreference
from .provider_maps import ProviderMapGroup
from .service_groups import ServiceGroup

# ValidationRule contains a forward reference to ValidationContext.
from .tooling import ValidationContext as ValidationContext
from .tooling import ValidationRule
from .type_aliases import normalize_type_alias
from .warmup import WarmupPlan


@dataclass(frozen=True, slots=True)
class _EntryPoint:
    service_type: Any
    filter: ComponentFilter
    origin: _Origin


@dataclass(frozen=True, slots=True)
class _DecoratorDefinition:
    id: str
    service_type: Any
    decorator_type: Any
    decorated_arg: str | None
    arguments: Mapping[str, Any]
    position: int
    order: int
    when: ComponentFilter
    name: str | None
    tags: tuple[legacy.Tag, ...]
    origin: _Origin


@dataclass(frozen=True, slots=True)
class _PreConfigurationDefinition:
    id: str
    service_types: tuple[Any, ...]
    configuration_fn: Callable[..., Any]
    arguments: Mapping[str, Any]
    order: int
    when: ComponentFilter
    continue_on_failure: bool
    origin: _Origin


@dataclass(frozen=True, slots=True)
class _PreConfigurationOutcome:
    error: BaseException | None = None


@dataclass(slots=True)
class _PreConfigurationState:
    completed: bool = False
    in_flight: concurrent.futures.Future[_PreConfigurationOutcome] | None = None
    lock: threading.Lock = field(default_factory=threading.Lock)

    def begin(self) -> tuple[concurrent.futures.Future[_PreConfigurationOutcome] | None, bool]:
        with self.lock:
            if self.completed:
                return None, False
            if self.in_flight is not None:
                return self.in_flight, False
            future: concurrent.futures.Future[_PreConfigurationOutcome] = concurrent.futures.Future()
            self.in_flight = future
            return future, True

    def finish(
        self,
        future: concurrent.futures.Future[_PreConfigurationOutcome],
        *,
        completed: bool = False,
        error: BaseException | None = None,
    ) -> None:
        with self.lock:
            if self.in_flight is future:
                self.completed = completed
                self.in_flight = None
        future.set_result(_PreConfigurationOutcome(error))


@dataclass(frozen=True, slots=True)
class _ValidationRuleDefinition:
    rule: ValidationRule
    origin: _Origin


@dataclass(frozen=True, slots=True)
class _ProviderMapDefinition:
    key: Callable[[Component], Hashable] | None
    component_filter: ComponentFilter
    group: ProviderMapGroup[Any, Any] | None = None


@dataclass(frozen=True, slots=True)
class _SlotInput:
    service_type: Any
    scope: typing.Literal["container", "scoped"]
    name: str | None
    tags: tuple[legacy.Tag, ...]
    binding: str | None

    @property
    def key(self) -> tuple[Any, ...]:
        return ("binding", self.binding) if self.binding is not None else ("implicit", self.service_type, self.name)

    @property
    def description(self) -> str:
        return f"{self.service_type!r} named {self.name!r} binding {self.binding!r}"


@dataclass(frozen=True, slots=True)
class _SlotDefinition(_SlotInput):
    when: ComponentFilter | None
    origin: _Origin

    def runtime_input(self) -> _SlotInput:
        return _SlotInput(self.service_type, self.scope, self.name, self.tags, self.binding)


@dataclass(frozen=True, slots=True)
class _Layer:
    registry: legacy._Registry
    internal_ids: frozenset[str]
    owner_token: str
    registration_when: dict[str, ComponentFilter]
    registration_preferences: Mapping[str, ComponentPreference | None]
    registration_parent_precedence: Mapping[str, int]
    registration_policies: Mapping[str, tuple[LifespanPolicy, ScopePolicy]]
    root_policies: Mapping[str, RootPolicy]
    candidate_when: Mapping[str, ComponentFilter]
    registration_origins: dict[str, _Origin]
    factory_ids: frozenset[str]
    factory_specializations: dict[str, object]
    decorators: tuple[_DecoratorDefinition, ...]
    removed_decorator_ids: frozenset[str]
    pre_configurations: tuple[_PreConfigurationDefinition, ...]
    pre_configuration_states: dict[str, _PreConfigurationState]
    slots: frozenset[tuple[Any, str | None]]
    slot_declarations: tuple[_SlotDefinition, ...]
    entrypoints: tuple[_EntryPoint, ...]
    validation_rules: tuple[_ValidationRuleDefinition, ...]
    provider_maps: Mapping[str, _ProviderMapDefinition]
    contributions: Mapping[str, Mapping[ProviderMapGroup[Any, Any], Hashable]]
    service_groups: Mapping[str, frozenset[ServiceGroup]]
    pattern_ids: tuple[str, ...]
    ensured_import_modules: tuple[str, ...]
    decorator_templates: tuple[_DecoratorTemplateDefinition, ...] = ()
    decorator_declaration_ids: tuple[str, ...] = ()
    removed_template_ids: frozenset[str] = frozenset()
    instance_implementation_types: Mapping[str, Any] = field(default_factory=lambda: types.MappingProxyType({}))
    registration_templates: tuple[_RegistrationTemplateDefinition, ...] = ()
    removed_registration_template_ids: frozenset[str] = frozenset()
    generated_registrations: Mapping[str, _GeneratedRegistration] = field(default_factory=dict)
    fallback_ids: frozenset[str] = frozenset()
    warmup_declarations: tuple[tuple[WarmupPlan, _Source | None], ...] = ()


@dataclass(frozen=True, slots=True)
class _VisibilityTarget:
    source: str | None
    service_type: Any
    registration_id: str | None
    name: str | None
    tags: tuple[legacy.Tag, ...]
    source_service_type: Any | None = None
    source_name: str | None = None
    source_tags: tuple[legacy.Tag, ...] = ()
    slot: bool = False
    slot_binding: str | None = None


@dataclass(frozen=True, slots=True)
class _BoundaryBlueprint:
    name: str
    layer: _Layer
    uses: tuple[Use, ...]
    exposes: tuple[Expose, ...]
    root_layer_offset: int = 0
    resolved_uses: tuple[_VisibilityTarget, ...] = ()
    resolved_exposes: tuple[_VisibilityTarget, ...] = ()


def _collection_request(service_type: Any) -> tuple[type, Any] | None:
    if isinstance(service_type, type):
        return None
    origin = get_origin(service_type)
    collection_type = legacy.Dependency.GENERIC_COLLECTION_MAPPINGS.get(origin)
    arguments = get_args(service_type)
    if collection_type is None or not arguments:
        return None
    return collection_type, arguments[0]


def _decorator_service_matches(rule_service_type: Any, service_type: Any) -> bool:
    if rule_service_type == service_type:
        return True
    service_origin = get_origin(service_type)
    if service_origin is None:
        return False
    if rule_service_type == service_origin:
        return True
    return get_origin(rule_service_type) == service_origin and bool(_typevars_in(rule_service_type))


def _public_service_matches(definition: Any, request: Any) -> bool:
    """Match a public contract structurally rather than by generic origin alone."""

    if definition == request:
        return True
    request_origin = get_origin(request)
    if request_origin is not None and definition == request_origin:
        return True
    if not patterns.variables(definition):
        return False
    try:
        return patterns.match(definition, request) is not None
    except patterns.PatternError:
        return False


@dataclass(frozen=True, slots=True)
class _Blueprint:
    layers: tuple[_Layer, ...]
    boundaries: tuple[_BoundaryBlueprint, ...] = ()
    generated_decorators: tuple[_GeneratedDecoratorDefinition, ...] = ()
    template_selections: tuple[_TemplateSourceSelection, ...] = ()

    @property
    def slots(self) -> frozenset[tuple[Any, str | None]]:
        return frozenset(slot for layer in self.layers for slot in layer.slots)

    @property
    def entrypoints(self) -> tuple[_EntryPoint, ...]:
        return tuple(entrypoint for layer in self.layers for entrypoint in layer.entrypoints)

    @property
    def validation_rules(self) -> tuple[_ValidationRuleDefinition, ...]:
        root = tuple(rule for layer in reversed(self.layers) for rule in layer.validation_rules)
        local = tuple(rule for boundary in self.boundaries for rule in boundary.layer.validation_rules)
        return (*root, *local)

    def boundary(self, name: str) -> _BoundaryBlueprint | None:
        return next((boundary for boundary in self.boundaries if boundary.name == name), None)

    def registration_area(self, layer: _Layer) -> str | None:
        return next((boundary.name for boundary in self.boundaries if boundary.layer is layer), None)

    def _root_layers_for(self, boundary: _BoundaryBlueprint) -> tuple[_Layer, ...]:
        return self.layers[boundary.root_layer_offset :]

    @staticmethod
    def _registrations_in(layers: Iterable[_Layer], service_type: Any) -> list[tuple[legacy._Registration, _Layer]]:
        found: list[tuple[legacy._Registration, _Layer]] = []
        seen: set[str] = set()
        for layer in layers:
            for registration in layer.registry.get_registrations(service_type):
                if registration.id in layer.internal_ids or registration.id in seen:
                    continue
                seen.add(registration.id)
                found.append((registration, layer))
        return found

    def local_registrations(self, area: str | None, service_type: Any) -> list[tuple[legacy._Registration, _Layer]]:
        layers: tuple[_Layer, ...]
        if area is None:
            layers = self.layers
        else:
            boundary = self.boundary(area)
            layers = () if boundary is None else (boundary.layer,)
        return self._registrations_in(layers, service_type)

    def registrations(self, service_type: Any, area: str | None = None) -> list[tuple[legacy._Registration, _Layer]]:
        found = self.local_registrations(area, service_type)
        seen = {registration.id for registration, _ in found}
        found.extend(
            (registration, layer)
            for registration, layer, _ in self.visible_registrations(service_type, area)
            if registration.id not in seen
        )
        return found

    def visible_registrations(
        self, service_type: Any, area: str | None = None
    ) -> list[tuple[legacy._Registration, _Layer, _VisibilityTarget]]:
        visible_targets: Iterable[_VisibilityTarget]
        if area is None:
            visible_targets = (
                target
                for boundary in self.boundaries
                for target in boundary.resolved_exposes
                if target.registration_id is not None and _public_service_matches(target.service_type, service_type)
            )
        else:
            boundary = self.boundary(area)
            visible_targets = (
                ()
                if boundary is None
                else (
                    target
                    for target in boundary.resolved_uses
                    if not target.slot
                    and target.registration_id is not None
                    and _public_service_matches(target.service_type, service_type)
                )
            )
        found: list[tuple[legacy._Registration, _Layer, _VisibilityTarget]] = []
        for target in visible_targets:
            component_id = cast(str, target.registration_id)
            candidate = self.registration_definition(component_id)
            if candidate is not None:
                found.append((*candidate, target))
        return found

    def registration_definition(self, component_id: str) -> tuple[legacy._Registration, _Layer] | None:
        for layer in (*self.layers, *(boundary.layer for boundary in self.boundaries)):
            for registrations in layer.registry._registrations.values():
                for registration in registrations:
                    if registration.id == component_id and registration.id not in layer.internal_ids:
                        return registration, layer
        return None

    def visibility_targets(
        self, area: str | None, component_id: str, service_type: Any
    ) -> tuple[_VisibilityTarget, ...]:
        targets: Iterable[_VisibilityTarget]
        if area is None:
            targets = (target for boundary in self.boundaries for target in boundary.resolved_exposes)
        else:
            boundary = self.boundary(area)
            targets = () if boundary is None else boundary.resolved_uses
        return tuple(
            target
            for target in targets
            if not target.slot
            and target.registration_id == component_id
            and _public_service_matches(target.service_type, service_type)
        )

    def visibility_reason(self, area: str | None, component_id: str, layer: _Layer) -> tuple[str, str]:
        definition_area = self.registration_area(layer)
        if definition_area == area:
            if area is None:
                return "", "The registration is visible in root composition"
            return "selected-local", "The registration is defined in the current composition area"
        if area is None:
            return "selected-exposure", f"The component is exposed by boundary {definition_area!r}"
        return "selected-use", f"Boundary {area!r} explicitly uses the component from {definition_area or 'root'!r}"

    def registration_origin(self, registration_id: str, layer: _Layer) -> _Origin:
        return layer.registration_origins.get(registration_id, _SYNTHETIC_ORIGIN)

    @property
    def slot_inputs(self) -> tuple[_SlotInput, ...]:
        return tuple(slot.runtime_input() for layer in self.layers for slot in layer.slot_declarations)

    def slot_definitions(self, service_type: Any, area: str | None = None) -> tuple[_SlotDefinition, ...]:
        if area is None:
            return tuple(
                slot for layer in self.layers for slot in layer.slot_declarations if slot.service_type == service_type
            )
        boundary = self.boundary(area)
        if boundary is None:
            return ()
        return tuple(
            slot
            for target in boundary.resolved_uses
            if target.slot and target.service_type == service_type
            for layer in self._root_layers_for(boundary)
            for slot in layer.slot_declarations
            if slot.service_type == service_type
            and slot.name == target.name
            and slot.binding == target.slot_binding
            and slot.tags == target.tags
        )

    def decorators(self, service_type: Any, area: str | None = None) -> list[tuple[_DecoratorDefinition, _Layer]]:
        found: list[tuple[_DecoratorDefinition, _Layer, int]] = []
        removed: set[str] = set()
        seen: set[str] = set()
        layers = (
            self.layers
            if area is None
            else (() if self.boundary(area) is None else (cast(_BoundaryBlueprint, self.boundary(area)).layer,))
        )
        for layer_index, layer in enumerate(layers):
            removed.update(layer.removed_decorator_ids)
            for decorator in layer.decorators:
                if decorator.id in removed or decorator.id in seen:
                    continue
                if not _decorator_service_matches(decorator.service_type, service_type):
                    continue
                seen.add(decorator.id)
                found.append((decorator, layer, layer_index))

        # Runtime activation proceeds from the core outwards. Higher positions
        # therefore appear later, while equal positions retain declaration order
        # from outside to inside by activating newer definitions first.
        found.sort(key=lambda item: (item[0].position, item[2], -item[0].order))
        return [(decorator, layer) for decorator, layer, _ in found]

    def decorator_definition(self, service_type: Any, decorator_id: str) -> _DecoratorDefinition | None:
        return next(
            (definition for definition, _ in self.decorators(service_type, None) if definition.id == decorator_id),
            None,
        )

    def pre_configurations(
        self, service_type: Any, area: str | None = None
    ) -> list[tuple[_PreConfigurationDefinition, _Layer]]:
        layers = (
            self.layers
            if area is None
            else (() if self.boundary(area) is None else (cast(_BoundaryBlueprint, self.boundary(area)).layer,))
        )
        return [
            (configuration, layer)
            # Parent builders existed before their overlays, so initializer
            # declaration order proceeds from the root layer outwards.
            for layer in reversed(layers)
            for configuration in sorted(layer.pre_configurations, key=lambda item: item.order)
            if any(_decorator_service_matches(target, service_type) for target in configuration.service_types)
        ]

    def service_types(self, area: str | None = None) -> tuple[Any, ...]:
        values: list[Any] = []
        layers = (
            self.layers
            if area is None
            else (() if self.boundary(area) is None else (cast(_BoundaryBlueprint, self.boundary(area)).layer,))
        )
        for layer in layers:
            for service_type, registrations in layer.registry._registrations.items():
                if any(registration.id not in layer.internal_ids for registration in registrations):
                    values.append(service_type)
        return tuple(dict.fromkeys(values))

    def root_service_types(self) -> tuple[Any, ...]:
        values = list(self.service_types(None))
        values.extend(
            normalize_type_alias(target.service_type)
            for layer in self.layers
            for declaration, _ in layer.warmup_declarations
            for target in declaration.targets
        )
        values.extend(target.service_type for boundary in self.boundaries for target in boundary.resolved_exposes)
        values.extend(
            (_collection_request(entrypoint.service_type) or (None, entrypoint.service_type))[1]
            for entrypoint in self.entrypoints
        )
        values.extend(
            (_collection_request(entrypoint.service_type) or (None, entrypoint.service_type))[1]
            for boundary in self.boundaries
            for entrypoint in boundary.layer.entrypoints
        )
        return tuple(dict.fromkeys(values))


@dataclass(frozen=True, slots=True)
class _CapturedDependency:
    values: tuple[tuple[str, Any], ...]
    settings: tuple[tuple[str, Any], ...]

    @classmethod
    def capture(cls, dependency: legacy.Dependency) -> _CapturedDependency:
        return cls(
            tuple((name, getattr(dependency, name)) for name in legacy.Dependency.__slots__ if name != "settings"),
            tuple((item.name, getattr(dependency.settings, item.name)) for item in fields(dependency.settings)),
        )

    def restore(self) -> legacy.Dependency:
        dependency = object.__new__(legacy.Dependency)
        for name, value in self.values:
            setattr(dependency, name, value)
        dependency.settings = legacy.DependencySettings(**dict(self.settings))
        return dependency


@dataclass(frozen=True, slots=True)
class _CapturedRegistration:
    values: tuple[tuple[str, Any], ...]
    dependencies: tuple[tuple[str, _CapturedDependency], ...]

    @classmethod
    def capture(cls, registration: legacy._Registration) -> _CapturedRegistration:
        return cls(
            tuple(
                (name, getattr(registration, name))
                for name in legacy._Registration.__slots__
                if name not in ("dependencies", "_generic_mapping")
            ),
            tuple((name, _CapturedDependency.capture(value)) for name, value in registration.dependencies.items()),
        )

    def restore(self) -> legacy._Registration:
        registration = object.__new__(legacy._Registration)
        for name, value in self.values:
            setattr(registration, name, value)
        registration.dependencies = {name: value.restore() for name, value in self.dependencies}
        registration._generic_mapping = None
        return registration


@dataclass(frozen=True, slots=True)
class _CapturedLayer:
    values: tuple[tuple[str, Any], ...]
    registrations: tuple[tuple[Any, tuple[_CapturedRegistration, ...]], ...]
    pre_configuration_ids: tuple[str, ...]

    @classmethod
    def capture(cls, layer: _Layer) -> _CapturedLayer:
        memo: dict[int, _CapturedRegistration] = {}
        registrations = []
        for service, sources in layer.registry._registrations.items():
            captured = []
            for source in sources:
                if id(source) not in memo:
                    memo[id(source)] = _CapturedRegistration.capture(source)
                captured.append(memo[id(source)])
            registrations.append((service, tuple(captured)))
        values = []
        for item in fields(layer):
            if item.name in ("registry", "pre_configuration_states"):
                continue
            value = getattr(layer, item.name)
            if isinstance(value, Mapping):
                # Only declaration maps are copied. Their values (including fixed
                # values, map keys and callback closures) remain opaque referents.
                value = types.MappingProxyType(dict(value))
            values.append((item.name, value))
        return cls(tuple(values), tuple(registrations), tuple(layer.pre_configuration_states))

    def restore(self) -> _Layer:
        registry = legacy._Registry()
        memo: dict[int, legacy._Registration] = {}
        for service, sources in self.registrations:
            for source in sources:
                if id(source) not in memo:
                    memo[id(source)] = source.restore()
                registry._registrations[service].append(memo[id(source)])
        return _Layer(
            **dict(self.values),
            registry=registry,
            pre_configuration_states={key: _PreConfigurationState() for key in self.pre_configuration_ids},
        )


@dataclass(frozen=True, slots=True)
class _CapturedComposition:
    layers: tuple[_CapturedLayer, ...]
    boundaries: tuple[tuple[tuple[tuple[str, Any], ...], _CapturedLayer], ...]
    build_args: Mapping[str, Any]

    @classmethod
    def capture(cls, blueprint: _Blueprint, build_args: Mapping[str, Any]) -> _CapturedComposition:
        return cls(
            tuple(_CapturedLayer.capture(layer) for layer in blueprint.layers),
            tuple(
                (
                    tuple(
                        (item.name, getattr(boundary, item.name)) for item in fields(boundary) if item.name != "layer"
                    ),
                    _CapturedLayer.capture(boundary.layer),
                )
                for boundary in blueprint.boundaries
            ),
            types.MappingProxyType(dict(build_args)),
        )

    def restore(self) -> _Blueprint:
        return _Blueprint(
            tuple(layer.restore() for layer in self.layers),
            tuple(_BoundaryBlueprint(**dict(values), layer=layer.restore()) for values, layer in self.boundaries),
        )


def _clone_registry(source: legacy._Registry) -> legacy._Registry:
    """Clone registry containers while retaining immutable composition objects."""

    target = legacy._Registry()
    target._registrations = defaultdict(
        deque,
        {service_type: deque(registrations) for service_type, registrations in source._registrations.items()},
    )
    target._decorators = defaultdict(legacy._DecoratorStore)
    for service_type, decorators in source._decorators.items():
        store = legacy._DecoratorStore()
        store._decorators = list(decorators._decorators)
        store.next_index = decorators.next_index
        target._decorators[service_type] = store
    return target
