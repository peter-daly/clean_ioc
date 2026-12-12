"""Prepare composition aliases, visibility, and templates before plan compilation."""

from __future__ import annotations

import copy
import inspect
import re
import types
from collections import defaultdict, deque
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import fields, replace
from typing import (
    Any,
    TypeVar,
    cast,
    get_args,
    get_origin,
)
from uuid import UUID, uuid5

from . import _legacy as legacy

# Resolve builders and the compiler at call time. Preparation phase hooks
# also use these bindings so evidence probes can wrap them through container.
from . import container as _container
from . import registration_patterns as patterns
from ._activation import _classify_factory
from ._blueprint import (
    _Blueprint,
    _BoundaryBlueprint,
    _clone_registry,
    _collection_request,
    _decorator_service_matches,
    _EntryPoint,
    _Layer,
    _public_service_matches,
    _SlotDefinition,
    _VisibilityTarget,
)
from ._decorator_templates import (
    DecoratorTemplate,
    RegistrationInfo,
    _DecoratorTemplateDefinition,
    _GeneratedDecoratorDefinition,
    _TemplateExpansion,
    _TemplateSourceSelection,
)
from ._dependencies import _Dependency, _set_up_dependencies
from ._plans import _GraphExplanationSidecars
from ._registration_templates import (
    RegistrationTemplate,
    _GeneratedRegistration,
    _RegistrationTemplateDefinition,
    _RegistrationTemplateSource,
)
from .boundaries import BoundaryAlias, Expose, Use
from .compilation_budget import _BudgetState
from .compilation_profile import CompilationProfiler, safe_definition
from .component_filters import with_id
from .components import (
    Component,
    ComponentActivation,
    ComponentFilter,
    ComponentKind,
    _ComponentDraft,
    _ComponentGraph,
)
from .container import (
    _ANALYSIS_STATE,
    _EMPTY_BUILD_ARGS,
    _EXPANDING_TEMPLATE_OWNERS,
    ContainerBuildError,
    _analysis_active,
    _CompilationInputs,
    _CompiledPreConfiguration,
    _component_lifespan,
    _composition_type,
    _declared_entry_point_labels,
    _ProvidedStep,
    _provider_request,
    _registration_activation,
    _RegistrationStep,
    _RegistrationTemplateSourceGraphError,
    _safe_error_message,
    _TemplateExpansionReentryError,
    _unsupported_factory_type_parameters,
    _warmup_build_error,
)
from .generic_utils import _typevars_in, constructor_type
from .generic_utils import resolve_typevar_bindings as _resolve_factory_typevars
from .providers import (
    AsyncManagedProvider,
    AsyncProvider,
    ManagedProvider,
    Provider,
)
from .tooling import (
    BuildIssue,
    CompilationAttempt,
    FailureEvidence,
    IssueSeverity,
    PartialGraph,
    VerificationReport,
    qualified_name,
)
from .type_aliases import TypeAliasNormalizationError, alias_label, is_new_type
from .warmup import WarmupTarget


def _normalize_dependency_aliases(dependencies: dict[str, _Dependency]) -> None:
    for dependency in dependencies.values():
        dependency.service_type = _container.normalize_type_alias(dependency.service_type)
        origin = get_origin(dependency.service_type)
        dependency.generic_collection_type = dependency.GENERIC_COLLECTION_MAPPINGS.get(origin)


def _normalize_layer_aliases(layer: _Layer) -> _Layer:
    registry = _clone_registry(layer.registry)
    normalized_registrations: dict[Any, deque[legacy._Registration]] = defaultdict(deque)
    registration_copies: dict[int, legacy._Registration] = {}
    for key, registrations in layer.registry._registrations.items():
        canonical_key = _container.normalize_type_alias(key)
        for source_registration in registrations:
            registration = registration_copies.get(id(source_registration))
            if registration is None:
                registration = copy.copy(source_registration)
                registration.dependencies = {
                    name: copy.copy(dependency) for name, dependency in source_registration.dependencies.items()
                }
                registration_copies[id(source_registration)] = registration
                canonical_service = _container.normalize_type_alias(registration.service_type)
                if registration.id in layer.pattern_ids:
                    try:
                        patterns.validate_pattern(canonical_service)
                        if get_origin(canonical_service) in _Dependency.GENERIC_COLLECTION_MAPPINGS or get_origin(
                            canonical_service
                        ) in (Provider, AsyncProvider, ManagedProvider, AsyncManagedProvider):
                            raise patterns.PatternError(
                                "Synthetic collection and provider requests cannot be outer registration patterns"
                            )
                        annotations = tuple(
                            _container.normalize_type_alias(dep.service_type)
                            for dep in registration.dependencies.values()
                        )
                        patterns.factory_bindings(canonical_service, canonical_service, annotations)
                        if any(_unsupported_factory_type_parameters(annotation) for annotation in annotations):
                            raise patterns.PatternError("Pattern factory dependencies support TypeVar parameters only")
                    except patterns.PatternError as error:
                        raise ContainerBuildError(
                            str(error), code=error.code, path=(qualified_name(canonical_service),)
                        ) from error
                if registration.id in layer.provider_maps:
                    key_type, provider_type = get_args(canonical_service)
                    target_type = get_args(provider_type)[0]
                    if (
                        _typevars_in(canonical_service)
                        or getattr(key_type, "__parameters__", ())
                        or getattr(target_type, "__parameters__", ())
                        or registration.dependencies
                    ):
                        raise ContainerBuildError(
                            "Provider maps require closed key and target types, " "and no argument overrides",
                            code="provider-map-invalid-declaration",
                            path=(qualified_name(canonical_service),),
                        )
                    if _analysis_active() and registration.lifespan != legacy.Lifespan.transient:
                        _container._analysis_issue(
                            ContainerBuildError(
                                "Provider map policy requires transient lifespan",
                                code="provider-map-invalid-declaration",
                                path=(qualified_name(canonical_service),),
                            )
                        )
                canonical_implementation = _container.normalize_type_alias(registration.implementation)
                if canonical_implementation is not registration.implementation:
                    settings = {name: dependency.settings for name, dependency in registration.dependencies.items()}
                    registration.implementation = canonical_implementation
                    registration.activator_class = _classify_factory(canonical_implementation)
                    registration.dependencies = _set_up_dependencies(canonical_implementation, settings)
                registration.service_type = canonical_service
                registration._generic_mapping = None
                _normalize_dependency_aliases(registration.dependencies)
                if _analysis_active():
                    _container._verify_check(
                        _container._validate_service_groups,
                        canonical_service,
                        layer.service_groups.get(registration.id, ()),
                        code="service-group-incompatible",
                        origin=layer.registration_origins.get(registration.id),
                        path=(qualified_name(canonical_service),),
                    )
                if _analysis_active():
                    for group in layer.contributions.get(registration.id, ()):
                        if _analysis_active() and (
                            not _service_definition_matches(canonical_service, _composition_type(group.service_type))
                        ):
                            _container._analysis_issue(
                                ContainerBuildError(
                                    "Registration service is incompatible with its provider map contribution group",
                                    code="provider-map-group-incompatible",
                                    path=(qualified_name(canonical_service),),
                                )
                            )
            normalized_registrations[canonical_key].append(registration)
    registry._registrations = defaultdict(deque, normalized_registrations)
    slots = frozenset((_container.normalize_type_alias(service_type), name) for service_type, name in layer.slots)
    return replace(
        layer,
        registry=registry,
        factory_specializations={
            component_id: _container.normalize_type_alias(value)
            for component_id, value in layer.factory_specializations.items()
        },
        decorators=tuple(
            replace(
                definition,
                service_type=_container.normalize_type_alias(definition.service_type),
                decorator_type=_container.normalize_type_alias(definition.decorator_type),
            )
            for definition in layer.decorators
        ),
        registration_templates=tuple(
            replace(definition, for_each=_container.normalize_type_alias(definition.for_each))
            for definition in layer.registration_templates
        ),
        decorator_templates=tuple(
            replace(definition, for_each=_container.normalize_type_alias(definition.for_each))
            for definition in layer.decorator_templates
        ),
        pre_configurations=tuple(
            replace(
                definition,
                service_types=tuple(_container.normalize_type_alias(value) for value in definition.service_types),
            )
            for definition in layer.pre_configurations
        ),
        slots=slots,
        slot_declarations=tuple(
            replace(slot, service_type=_container.normalize_type_alias(slot.service_type))
            for slot in layer.slot_declarations
        ),
        entrypoints=tuple(
            replace(entrypoint, service_type=_container.normalize_type_alias(entrypoint.service_type))
            for entrypoint in layer.entrypoints
        ),
    )


def _slot_declaration_error(
    code: str,
    message: str,
    slot: _SlotDefinition,
    other: _SlotDefinition | tuple[_SlotDefinition, ...] | None = None,
    *,
    path: tuple[str, ...] | None = None,
) -> ContainerBuildError:
    declarations = (slot, *other) if isinstance(other, tuple) else (slot,) if other is None else (other, slot)
    details = "; ".join(
        f"{item.description} target {item.scope!r} at {_container._source_evidence(item.origin.location)}"
        for item in declarations
    )
    path = path or (qualified_name(slot.service_type),)
    return ContainerBuildError(
        f"{message}: {details}",
        code=code,
        path=path,
        evidence=tuple(
            FailureEvidence(
                "slot",
                qualified_name(item.service_type),
                message,
                source_location=_container._source_evidence(item.origin.location),
                witness=path,
            )
            for item in declarations
        ),
    )


def _validate_slot_declarations(blueprint: _Blueprint) -> None:
    bindings: dict[tuple[Any, ...], _SlotDefinition] = {}
    unconditional: list[_SlotDefinition] = []
    declarations = tuple(
        slot
        for layer in (*blueprint.layers, *(boundary.layer for boundary in blueprint.boundaries))
        for slot in layer.slot_declarations
    )
    for slot in declarations:
        if slot.scope == "container" and slot.origin.layer == "overlay":
            raise _slot_declaration_error(
                "overlay-container-slot-unsupported",
                "Container slots must be declared on the root ContainerBuilder; "
                "ScopeBuilder overlays may only add scoped slots",
                slot,
            )
        previous = bindings.get(slot.key)
        if previous is not None:
            if previous.service_type != slot.service_type or previous.scope != slot.scope:
                raise _slot_declaration_error(
                    "slot-binding-incompatible",
                    "Incompatible slot binding; service type and target must agree",
                    slot,
                    previous,
                )
            if slot.binding is None:
                raise _slot_declaration_error(
                    "duplicate-slot",
                    "Duplicate implicit slot identity; use an explicit shared binding for views",
                    slot,
                    previous,
                )
        if slot.when is None:
            identical = next(
                (
                    other
                    for other in unconditional
                    if other.key == slot.key and other.name == slot.name and other.tags == slot.tags
                ),
                None,
            )
            if identical is not None:
                raise _slot_declaration_error("duplicate-slot", "Duplicate slot view", slot, identical)
            unconditional.append(slot)
        bindings.setdefault(slot.key, slot)
    implicit = {(slot.service_type, slot.name): slot for slot in declarations if slot.binding is None}
    for slot in declarations:
        if slot.binding is not None and (slot.service_type, slot.name) in implicit:
            raise _slot_declaration_error(
                "slot-implicit-binding-conflict",
                "Implicit slot identity conflicts with explicit binding; give each input an explicit binding",
                slot,
                implicit[slot.service_type, slot.name],
            )


def _normalize_blueprint_aliases(blueprint: _Blueprint) -> _Blueprint:
    layers = tuple(_normalize_layer_aliases(layer) for layer in blueprint.layers)
    boundaries = tuple(
        replace(
            boundary,
            layer=_normalize_layer_aliases(boundary.layer),
            uses=tuple(
                replace(use, service_type=_container.normalize_type_alias(use.service_type)) for use in boundary.uses
            ),
            exposes=tuple(
                replace(
                    expose,
                    service_type=_container.normalize_type_alias(expose.service_type),
                    alias=(
                        expose.alias
                        if not isinstance(expose.alias, BoundaryAlias)
                        else replace(
                            expose.alias, service_type=_container.normalize_type_alias(expose.alias.service_type)
                        )
                    ),
                )
                for expose in boundary.exposes
            ),
        )
        for boundary in blueprint.boundaries
    )
    normalized = replace(blueprint, layers=layers, boundaries=boundaries)
    _validate_slot_declarations(normalized)
    return normalized


def _blueprint_alias_errors(blueprint: _Blueprint) -> tuple[TypeAliasNormalizationError, ...]:
    errors: list[TypeAliasNormalizationError] = []
    values: list[Any] = []
    layers = (*blueprint.layers, *(boundary.layer for boundary in blueprint.boundaries))
    for layer in layers:
        values.extend(layer.registry._registrations)
        for registrations in layer.registry._registrations.values():
            for registration in registrations:
                values.extend((registration.service_type, registration.implementation))
                values.extend(dependency.service_type for dependency in registration.dependencies.values())
        values.extend(layer.factory_specializations.values())
        values.extend(group.service_type for groups in layer.service_groups.values() for group in groups)
        for definition in layer.decorators:
            values.extend((definition.service_type, definition.decorator_type))
        values.extend(definition.for_each for definition in layer.decorator_templates)
        values.extend(definition.for_each for definition in layer.registration_templates)
        for definition in layer.pre_configurations:
            values.extend(definition.service_types)
        values.extend(service_type for service_type, _ in layer.slots)
        values.extend(entrypoint.service_type for entrypoint in layer.entrypoints)
    for boundary in blueprint.boundaries:
        values.extend(use.service_type for use in boundary.uses)
        values.extend(expose.service_type for expose in boundary.exposes)
        values.extend(
            expose.alias.service_type for expose in boundary.exposes if isinstance(expose.alias, BoundaryAlias)
        )
    for value in values:
        try:
            _container.normalize_type_alias(value)
        except TypeAliasNormalizationError as error:
            errors.append(error)
    unique = {(error.code, alias_label(error.alias)): error for error in errors}
    return tuple(unique.values())


def _alias_error_report(errors: Iterable[TypeAliasNormalizationError]) -> VerificationReport:
    return VerificationReport(
        tuple(
            BuildIssue(
                code=error.code,
                severity=IssueSeverity.error,
                message=f"Type alias normalization failed [{error.code}].",
                root=None,
                path=(alias_label(error.alias),),
            )
            for error in errors
        ),
        checked_roots=0,
    )


_BOUNDARY_NAME = re.compile(r"^[a-z][a-z0-9_-]*$")


_UNCHANGED_COMPONENT_NAME = object()


def _service_definition_matches(definition: Any, request: Any) -> bool:
    if definition == request:
        return True
    request_origin = get_origin(request)
    if request_origin is None:
        return False
    if definition == request_origin:
        return True
    return get_origin(definition) == request_origin and bool(_typevars_in(definition))


def _tag_sort_key(tag: legacy.Tag) -> tuple[str, bool, str]:
    return (tag.name, tag.value is not None, tag.value or "")


def _exposure_target(
    boundary: str,
    exposure: Expose,
    registration: legacy._Registration,
) -> _VisibilityTarget:
    alias = exposure.alias
    public_tags = tuple(registration.tags) if alias is None else tuple(alias.tags)
    return _VisibilityTarget(
        boundary,
        exposure.service_type if alias is None else alias.service_type,
        registration.id,
        registration.name if alias is None else alias.name,
        public_tags,
        source_service_type=exposure.service_type,
        source_name=registration.name,
        source_tags=tuple(registration.tags),
    )


def _source_request_for_visibility(target: _VisibilityTarget, public_request: Any) -> Any:
    """Map a closed public alias request back onto its source declaration."""

    source = target.source_service_type
    if source is None or target.service_type == public_request:
        return source or public_request
    public_variables = patterns.variables(target.service_type)
    if not public_variables:
        return source
    bindings = patterns.match(target.service_type, public_request)
    if bindings is None:
        raise ContainerBuildError(
            "A boundary alias cannot map the public request onto its source service",
            code="boundary-alias-incompatible",
            path=(qualified_name(target.service_type), qualified_name(public_request)),
        )
    by_name = {variable.__name__: value for variable, value in bindings.items()}
    source_variables = patterns.variables(source)
    if len(source_variables) == len(public_variables):
        for source_variable, public_variable in zip(source_variables, public_variables, strict=True):
            by_name.setdefault(source_variable.__name__, bindings[public_variable])
    resolved = _resolve_factory_typevars(source, by_name)
    if _typevars_in(resolved):
        raise ContainerBuildError(
            "A boundary alias leaves source service TypeVars unresolved",
            code="boundary-alias-incompatible",
            path=(qualified_name(target.service_type), qualified_name(source)),
        )
    return resolved


def _boundary_component(
    registration: legacy._Registration,
    *,
    service_type: Any,
    build_args: Mapping[str, Any],
    boundary: str | None,
    name: str | None | object = _UNCHANGED_COMPONENT_NAME,
    tags: tuple[legacy.Tag, ...] | None = None,
    budget_state: _BudgetState | None = None,
) -> Component:
    """Create metadata-only input for an Expose/Use selection predicate."""

    if budget_state is not None:
        budget_state.occurrence("boundary preparation", depth=1, path=(safe_definition(service_type),))
    graph = _container._ComponentGraph()
    component = graph.add(
        _ComponentDraft(
            id=registration.id,
            occurrence_id=1,
            service_type=service_type,
            implementation=registration.implementation,
            implementation_type=_container.normalize_implementation_type(registration.implementation, service_type),
            lifespan=_component_lifespan(registration.lifespan),
            name=registration.name if name is _UNCHANGED_COMPONENT_NAME else cast(str | None, name),
            tags=tuple(registration.tags) if tags is None else tags,
            build_args=build_args,
            kind=ComponentKind.registration,
            activation=_registration_activation(registration),
            boundary=boundary,
        )
    )
    graph.freeze()
    return component


def _compiled_boundary_component(
    blueprint: _Blueprint,
    registration: legacy._Registration,
    layer: _Layer,
    *,
    service_type: Any,
    build_args: Mapping[str, Any],
    compilation_inputs: _CompilationInputs | None = None,
    name: str | None | object = _UNCHANGED_COMPONENT_NAME,
    tags: tuple[legacy.Tag, ...] | None = None,
    public_service_type: Any | None = None,
) -> Component:
    """Compile one metadata occurrence so structural filters see its subtree."""

    inputs = compilation_inputs or {}
    compiler = _container._Compiler(
        blueprint,
        build_args=build_args,
        anchored_singletons=inputs.get("anchored_singleton_steps"),
        anchored_pre_configurations=inputs.get("anchored_pre_configuration_steps"),
        anchored_owner_tokens=inputs.get("anchored_owner_tokens", frozenset()),
        inherited_graph_sidecars=inputs.get("inherited_graph_sidecars", types.MappingProxyType({})),
        budget_state=inputs.get("budget_state"),
        profile_phase="boundary preparation",
        diagnostics=inputs.get("diagnostics", False),
        explain_metadata=inputs.get("explain_metadata", True),
        provider_roots=inputs.get("provider_roots"),
    )
    compiler._area = blueprint.registration_area(layer)
    if registration.id in layer.pattern_ids:
        registration = compiler._specialize_registration(registration, layer, service_type)
    component, _ = compiler._compile_registration(
        registration,
        layer,
        parent=None,
        argument=None,
        requested_service_type=service_type,
        origin=blueprint.registration_origin(registration.id, layer),
    )
    # A parent anchor may have first been published through a boundary alias.
    # Selection inspects the original definition before applying this contract's
    # public identity, without changing the anchor or its selected dependencies.
    record = cast(_ComponentDraft, compiler.graph.record(component.occurrence_id))
    record.service_type = service_type
    record.name = registration.name
    record.tags = tuple(registration.tags)
    if name is not _UNCHANGED_COMPONENT_NAME:
        cast(_ComponentDraft, compiler.graph.record(component.occurrence_id)).name = cast(str | None, name)
    if tags is not None:
        cast(_ComponentDraft, compiler.graph.record(component.occurrence_id)).tags = tags
    if public_service_type is not None:
        cast(_ComponentDraft, compiler.graph.record(component.occurrence_id)).service_type = public_service_type
    compiler.graph.freeze()
    return component


def _boundary_registrations(
    blueprint: _Blueprint,
    layers: tuple[_Layer, ...],
    service_type: Any,
) -> list[tuple[legacy._Registration, _Layer]]:
    candidates = blueprint._registrations_in(layers, service_type)
    if not candidates:
        available = []
        if any(layer.pattern_ids for layer in layers):
            available = [
                candidate
                for layer in layers
                for component_id in reversed(layer.pattern_ids)
                if (candidate := blueprint.registration_definition(component_id)) is not None
                and get_origin(candidate[0].service_type) == get_origin(service_type)
            ]
        candidates = _winning_patterns(available, service_type)
    if not candidates and get_origin(service_type) is not None:
        candidates = blueprint._registrations_in(layers, get_origin(service_type))
    return candidates


def _winning_patterns(
    available: list[tuple[legacy._Registration, _Layer]], service_type: Any
) -> list[tuple[legacy._Registration, _Layer]]:
    if not available:
        return []
    try:
        patterns.validate_structure(service_type, symbolic=False)
        matching = [item for item in available if patterns.match(item[0].service_type, service_type) is not None]
        winners = [
            item
            for item in matching
            if not any(patterns.more_specific(other[0].service_type, item[0].service_type) for other in matching)
        ]
        if winners and any(
            patterns.match(winners[0][0].service_type, item[0].service_type) is None
            or patterns.match(item[0].service_type, winners[0][0].service_type) is None
            for item in winners[1:]
        ):
            raise patterns.PatternError(
                "Incomparable registration patterns match the same closed request", "pattern-ambiguous"
            )
        return winners
    except patterns.PatternError as error:
        raise ContainerBuildError(str(error), code=error.code, path=(qualified_name(service_type),)) from error


def _select_boundary_registrations(
    blueprint: _Blueprint,
    layers: tuple[_Layer, ...],
    service_type: Any,
    filter: ComponentFilter,
    *,
    build_args: Mapping[str, Any],
    boundary: str | None,
    code: str,
    compilation_inputs: _CompilationInputs | None = None,
) -> list[tuple[legacy._Registration, _Layer]]:
    selected: list[tuple[legacy._Registration, _Layer]] = []
    for registration, layer in _boundary_registrations(blueprint, layers, service_type):
        try:
            component = _compiled_boundary_component(
                blueprint,
                registration,
                layer,
                service_type=service_type,
                build_args=build_args,
                compilation_inputs=compilation_inputs,
            )
        except ContainerBuildError:
            # Whole-container compilation reports invalid candidate subtrees with
            # their complete decision history. Metadata-only selection here
            # keeps boundary validation from masking that better diagnostic.
            component = _boundary_component(
                registration,
                service_type=service_type,
                build_args=build_args,
                boundary=blueprint.registration_area(layer),
                budget_state=(compilation_inputs or {}).get("budget_state"),
            )
        try:
            matched = _preparation_filter(filter, component, compilation_inputs, "boundary preparation")
        except MemoryError:
            raise
        except Exception as error:
            raise ContainerBuildError(
                f"Boundary filter {_container._filter_description(filter)} raised {type(error).__name__}",
                code=code,
                path=((boundary,) if boundary is not None else ()),
            ) from error
        if matched:
            selected.append((registration, layer))
    return selected


def _preparation_filter(callback: Any, component: Component, inputs: _CompilationInputs | None, phase: str):
    state = (inputs or {}).get("budget_state")
    if state is not None:
        state.admit("preparation_operations", phase, path=(safe_definition(component.service_type),))
    result = callback(component)
    if state is not None:
        state.check()
    return result


def _boundary_cycle(boundaries: tuple[_BoundaryBlueprint, ...]) -> tuple[str, ...] | None:
    graph = {
        boundary.name: tuple(use.source for use in boundary.uses if use.source is not None) for boundary in boundaries
    }
    visited: set[str] = set()
    active: list[str] = []

    def visit(name: str) -> tuple[str, ...] | None:
        if name in active:
            index = active.index(name)
            return (*active[index:], name)
        if name in visited:
            return None
        active.append(name)
        for dependency in graph.get(name, ()):
            cycle = visit(dependency)
            if cycle is not None:
                return cycle
        active.pop()
        visited.add(name)
        return None

    for name in graph:
        cycle = visit(name)
        if cycle is not None:
            return cycle
    return None


def _prepare_boundary_visibility(
    blueprint: _Blueprint,
    *,
    build_args: Mapping[str, Any],
    compilation_inputs: _CompilationInputs | None = None,
    defer_missing: bool = False,
) -> _Blueprint:
    """Validate and resolve every visibility declaration before plan compilation."""

    if not blueprint.boundaries:
        return blueprint
    names: set[str] = set()
    for boundary in blueprint.boundaries:
        if not isinstance(boundary.name, str) or boundary.name == "root":
            raise ContainerBuildError(
                f"Invalid boundary name {boundary.name!r}; use ^[a-z][a-z0-9_-]*$ and do not use 'root'",
                code="boundary-invalid-name",
                path=(str(boundary.name),),
            )
        if boundary.name in names:
            code = "overlay-boundary-reopened" if boundary.root_layer_offset else "boundary-duplicate-name"
            raise ContainerBuildError(
                f"Boundary {boundary.name!r} is already installed and cannot be reopened",
                code=code,
                path=(boundary.name,),
            )
        names.add(boundary.name)
        if boundary.layer.slots:
            raise ContainerBuildError(
                f"Boundary {boundary.name!r} declares a private scope slot; private slots are not supported",
                code="boundary-scope-slot-unsupported",
                path=(boundary.name,),
            )
        if not all(isinstance(item, Expose) for item in boundary.exposes):
            raise TypeError("Boundary exposes must contain Expose declarations")
        if not all(isinstance(item, Use) for item in boundary.uses):
            raise TypeError("Boundary uses must contain Use declarations")
        if any(
            exposure.alias is not None and not isinstance(exposure.alias, BoundaryAlias)
            for exposure in boundary.exposes
        ):
            raise TypeError("Expose alias must be a BoundaryAlias or None")
        if any(
            exposure.alias is not None and exposure.alias.name is not None and not isinstance(exposure.alias.name, str)
            for exposure in boundary.exposes
        ):
            raise TypeError("BoundaryAlias name must be a string or None")
        if any(
            exposure.alias is not None
            and (
                not isinstance(exposure.alias.tags, tuple)
                or not all(isinstance(tag, legacy.Tag) for tag in exposure.alias.tags)
            )
            for exposure in boundary.exposes
        ):
            raise TypeError("BoundaryAlias tags must be a tuple of Tag values")
        if _analysis_active() and not _BOUNDARY_NAME.fullmatch(boundary.name):
            _container._analysis_issue(
                ContainerBuildError("Invalid boundary name style", code="boundary-invalid-name", path=(boundary.name,))
            )
        for exposure in boundary.exposes:
            if not _analysis_active() or exposure.alias is None:
                continue
            source_variables = patterns.variables(exposure.service_type)
            public_variables = patterns.variables(exposure.alias.service_type)
            if _analysis_active() and (len(source_variables) != len(public_variables)):
                _container._analysis_issue(
                    ContainerBuildError(
                        "BoundaryAlias generic variables must map one-to-one between source and public services",
                        code="boundary-alias-incompatible",
                        path=(
                            boundary.name,
                            qualified_name(exposure.service_type),
                            qualified_name(exposure.alias.service_type),
                        ),
                    )
                )
    blueprint = replace(
        blueprint,
        boundaries=tuple(sorted(blueprint.boundaries, key=lambda item: item.name)),
    )
    cycle = _container._boundary_cycle(blueprint.boundaries) if _analysis_active() else None
    if _analysis_active() and (cycle is not None):
        _container._analysis_issue(
            ContainerBuildError(
                f"Boundary use cycle: {' -> '.join(cycle)}",
                code="boundary-use-cycle",
                path=cycle,
            )
        )

    # Give structural boundary filters a complete, conservative visibility
    # view. The exact one-component selections below replace these candidates
    # before normal compilation, so provisional visibility never reaches a
    # runtime plan.
    provisional_exposures: list[_BoundaryBlueprint] = []
    for boundary in blueprint.boundaries:
        targets = tuple(
            _exposure_target(boundary.name, exposure, registration)
            for exposure in boundary.exposes
            for registration, _ in _boundary_registrations(blueprint, (boundary.layer,), exposure.service_type)
        )
        provisional_exposures.append(replace(boundary, resolved_exposes=targets))
    blueprint = replace(blueprint, boundaries=tuple(provisional_exposures))

    provisional_uses: list[_BoundaryBlueprint] = []
    for boundary in blueprint.boundaries:
        targets: list[_VisibilityTarget] = []
        for use in boundary.uses:
            if use.source is None:
                source_layers = blueprint._root_layers_for(boundary)
                targets.extend(
                    _VisibilityTarget(
                        None,
                        use.service_type,
                        registration.id,
                        registration.name,
                        tuple(registration.tags),
                    )
                    for registration, _ in _boundary_registrations(blueprint, source_layers, use.service_type)
                )
                targets.extend(
                    _VisibilityTarget(
                        None, slot.service_type, None, slot.name, slot.tags, slot=True, slot_binding=slot.binding
                    )
                    for layer in source_layers
                    for slot in layer.slot_declarations
                    if slot.service_type == use.service_type
                )
            else:
                source = blueprint.boundary(use.source)
                if source is not None:
                    targets.extend(
                        replace(target, source=source.name)
                        for target in source.resolved_exposes
                        if _public_service_matches(target.service_type, use.service_type)
                    )
        provisional_uses.append(replace(boundary, resolved_uses=tuple(targets)))
    blueprint = replace(blueprint, boundaries=tuple(provisional_uses))

    resolved: list[_BoundaryBlueprint] = []
    # Exposures are local-only, so all can be resolved before any Use.
    for boundary in blueprint.boundaries:
        targets: list[_VisibilityTarget] = []
        public_identities: dict[tuple[Any, str | None, tuple[legacy.Tag, ...]], str | None] = {}
        for exposure in boundary.exposes:
            matches = _select_boundary_registrations(
                blueprint,
                (boundary.layer,),
                exposure.service_type,
                exposure.filter,
                build_args=build_args,
                boundary=boundary.name,
                code="boundary-expose-not-found",
                compilation_inputs=compilation_inputs,
            )
            if not matches:
                if defer_missing:
                    continue
                # A matching import is a prohibited re-export rather than an absent local definition.
                imported = any(
                    _service_definition_matches(use.service_type, exposure.service_type) for use in boundary.uses
                )
                raise ContainerBuildError(
                    (
                        f"Boundary {boundary.name!r} cannot re-export used {exposure.service_type!r}"
                        if imported
                        else (
                            f"Boundary {boundary.name!r} exposes {exposure.service_type!r}, "
                            "but no local component matches"
                        )
                    ),
                    code=("boundary-reexport-unsupported" if imported else "boundary-expose-not-found"),
                    path=(boundary.name, qualified_name(exposure.service_type)),
                )
            if len(matches) != 1:
                raise ContainerBuildError(
                    f"Boundary {boundary.name!r} exposure for {exposure.service_type!r} "
                    f"matches {len(matches)} components",
                    code="boundary-expose-ambiguous",
                    path=(boundary.name, qualified_name(exposure.service_type)),
                )
            registration, _ = matches[0]
            target = _exposure_target(boundary.name, exposure, registration)
            public_identity = (
                target.service_type,
                target.name,
                tuple(sorted(target.tags, key=_container._tag_sort_key)),
            )
            if public_identity in public_identities and public_identities[public_identity] != target.registration_id:
                raise ContainerBuildError(
                    f"Boundary {boundary.name!r} declares the same public exposure identity more than once",
                    code="boundary-expose-ambiguous",
                    path=(boundary.name, qualified_name(target.service_type)),
                )
            if public_identity in public_identities:
                if _analysis_active():
                    _container._analysis_issue(
                        ContainerBuildError(
                            "Duplicate exposure of the same component",
                            code="boundary-expose-duplicate",
                            path=(boundary.name,),
                        )
                    )
                continue
            public_identities[public_identity] = target.registration_id
            targets.append(target)
        resolved.append(replace(boundary, resolved_exposes=tuple(targets)))
    blueprint = replace(blueprint, boundaries=tuple(resolved))

    completed: list[_BoundaryBlueprint] = []
    for boundary in blueprint.boundaries:
        targets: list[_VisibilityTarget] = []
        selected_keys: set[tuple[Any, ...]] = set()
        for use in boundary.uses:
            if use.source is None:
                source_layers = blueprint._root_layers_for(boundary)
                matches = _select_boundary_registrations(
                    blueprint,
                    source_layers,
                    use.service_type,
                    use.filter,
                    build_args=build_args,
                    boundary=boundary.name,
                    code="boundary-use-not-found",
                    compilation_inputs=compilation_inputs,
                )
                slot_matches: list[_SlotDefinition] = []
                for layer in () if matches else source_layers:
                    for slot in layer.slot_declarations:
                        slot_type, name = slot.service_type, slot.name
                        if slot_type != use.service_type:
                            continue
                        if slot.when is not None:
                            raise ContainerBuildError(
                                f"Boundary {boundary.name!r} cannot import conditional slot {slot.description}",
                                code="boundary-conditional-slot-unsupported",
                                path=(boundary.name, qualified_name(slot_type)),
                            )
                        state = (compilation_inputs or {}).get("budget_state")
                        if state is not None:
                            state.occurrence("boundary preparation", depth=1, path=(safe_definition(slot_type),))
                        slot_component = _container._ComponentGraph()
                        component = slot_component.add(
                            _ComponentDraft(
                                id=f"slot:{slot_type!r}:{name}",
                                occurrence_id=1,
                                service_type=slot_type,
                                implementation=_ProvidedStep,
                                implementation_type=_ProvidedStep,
                                lifespan="singleton" if slot.scope == "container" else "scoped",
                                name=name,
                                tags=slot.tags,
                                build_args=build_args,
                                kind=ComponentKind.scope_slot,
                                activation=ComponentActivation.supplied,
                                slot_binding=slot.binding,
                            )
                        )
                        if _preparation_filter(use.filter, component, compilation_inputs, "boundary preparation"):
                            if not any(other.key == slot.key for other in slot_matches):
                                slot_matches.append(slot)
                if len(matches) + len(slot_matches) == 0:
                    if defer_missing:
                        continue
                    raise ContainerBuildError(
                        f"Boundary {boundary.name!r} uses root {use.service_type!r}, but no root component matches",
                        code="boundary-use-not-found",
                        path=(boundary.name, "root", qualified_name(use.service_type)),
                    )
                if len(matches) + len(slot_matches) != 1:
                    raise ContainerBuildError(
                        f"Boundary {boundary.name!r} use of root {use.service_type!r} matches multiple components",
                        code="boundary-use-ambiguous",
                        path=(boundary.name, "root", qualified_name(use.service_type)),
                    )
                if matches:
                    registration, _ = matches[0]
                    target = _VisibilityTarget(
                        None, use.service_type, registration.id, registration.name, tuple(registration.tags)
                    )
                else:
                    slot = slot_matches[0]
                    target = _VisibilityTarget(
                        None, slot.service_type, None, slot.name, slot.tags, slot=True, slot_binding=slot.binding
                    )
            else:
                source = blueprint.boundary(use.source)
                if source is None or source.root_layer_offset < boundary.root_layer_offset:
                    raise ContainerBuildError(
                        f"Boundary {boundary.name!r} uses unknown source boundary {use.source!r}",
                        code="boundary-use-source-not-found",
                        path=(boundary.name, use.source),
                    )
                exposure_targets = [
                    target
                    for target in source.resolved_exposes
                    if _public_service_matches(target.service_type, use.service_type)
                ]
                selected: list[_VisibilityTarget] = []
                for target in exposure_targets:
                    definition = blueprint.registration_definition(cast(str, target.registration_id))
                    if definition is None:
                        continue
                    registration, layer = definition
                    try:
                        source_request = _source_request_for_visibility(target, use.service_type)
                        component = _compiled_boundary_component(
                            blueprint,
                            registration,
                            layer,
                            service_type=source_request,
                            build_args=build_args,
                            name=target.name,
                            tags=target.tags,
                            public_service_type=use.service_type,
                            compilation_inputs=compilation_inputs,
                        )
                    except ContainerBuildError:
                        component = _boundary_component(
                            registration,
                            service_type=use.service_type,
                            build_args=build_args,
                            boundary=blueprint.registration_area(layer),
                            name=target.name,
                            tags=target.tags,
                            budget_state=(compilation_inputs or {}).get("budget_state"),
                        )
                    if _preparation_filter(use.filter, component, compilation_inputs, "boundary preparation"):
                        selected.append(target)
                if not selected:
                    if defer_missing:
                        continue
                    local_private = bool(_boundary_registrations(blueprint, (source.layer,), use.service_type))
                    message = (
                        f"Boundary {source.name!r} has matching private components; expose one before "
                        f"boundary {boundary.name!r} can use it"
                        if local_private
                        else (
                            f"Boundary {boundary.name!r} use of {use.service_type!r} "
                            f"from {source.name!r} was not found"
                        )
                    )
                    raise ContainerBuildError(
                        message,
                        code="boundary-use-not-found",
                        path=(boundary.name, source.name, qualified_name(use.service_type)),
                    )
                if len(selected) != 1:
                    raise ContainerBuildError(
                        f"Boundary {boundary.name!r} use of {use.service_type!r} from {source.name!r} is ambiguous",
                        code="boundary-use-ambiguous",
                        path=(boundary.name, source.name, qualified_name(use.service_type)),
                    )
                selected_target = selected[0]
                target = replace(selected_target, source=source.name)
            key = (
                target.source,
                target.registration_id or target.name,
                target.service_type,
                target.name,
                target.tags,
                target.slot,
                target.slot_binding,
            )
            if key in selected_keys:
                _container._analysis_issue(
                    ContainerBuildError(
                        f"Boundary {boundary.name!r} uses the same component more than once",
                        code="boundary-use-ambiguous",
                        path=(boundary.name, qualified_name(use.service_type)),
                    )
                )
                continue
            selected_keys.add(key)
            targets.append(target)
        completed.append(replace(boundary, resolved_uses=tuple(targets)))
    blueprint = replace(blueprint, boundaries=tuple(completed))

    if _analysis_active():
        for area, layers in (
            (None, blueprint.layers),
            *((boundary.name, (boundary.layer,)) for boundary in blueprint.boundaries),
        ):
            for layer in layers:
                decorated_types = tuple(decorator.service_type for decorator in layer.decorators)
                configured_types = tuple(
                    target for configuration in layer.pre_configurations for target in configuration.service_types
                )
                for target_type in (*decorated_types, *configured_types):
                    local_match = any(
                        _decorator_service_matches(target_type, service_type)
                        for service_type in blueprint.service_types(area)
                    )
                    if local_match:
                        continue
                    visible_targets = (
                        (target for boundary in blueprint.boundaries for target in boundary.resolved_exposes)
                        if area is None
                        else (
                            target
                            for target in cast(_BoundaryBlueprint, blueprint.boundary(area)).resolved_uses
                            if not target.slot
                        )
                    )
                    if any(_decorator_service_matches(target_type, target.service_type) for target in visible_targets):
                        label = "root" if area is None else f"boundary {area!r}"
                        _container._analysis_issue(
                            ContainerBuildError(
                                f"A decorator or pre-configuration in {label} "
                                "targets only a component across a boundary",
                                code="boundary-cross-boundary-decoration",
                                path=(("root",) if area is None else (area, qualified_name(target_type))),
                            )
                        )
    return blueprint


def _registration_template_definitions(
    blueprint: _Blueprint,
) -> tuple[tuple[_RegistrationTemplateDefinition, _Layer, str | None], ...]:
    found: list[tuple[_RegistrationTemplateDefinition, _Layer, str | None]] = []
    seen: set[str] = set()
    removed: set[str] = set()
    for layer in blueprint.layers:
        removed.update(layer.removed_registration_template_ids)
        for definition in sorted(layer.registration_templates, key=lambda item: item.order):
            if definition.id not in seen and definition.id not in removed:
                found.append((definition, layer, None))
                seen.add(definition.id)
    for boundary in blueprint.boundaries:
        for definition in sorted(boundary.layer.registration_templates, key=lambda item: item.order):
            if definition.id not in boundary.layer.removed_registration_template_ids:
                found.append((definition, boundary.layer, boundary.name))
    return tuple(found)


def _template_definitions(blueprint: _Blueprint) -> tuple[tuple[_DecoratorTemplateDefinition, _Layer, str | None], ...]:
    found: list[tuple[_DecoratorTemplateDefinition, _Layer, str | None]] = []
    seen: set[str] = set()
    removed: set[str] = set()
    for layer in blueprint.layers:
        removed.update(layer.removed_template_ids)
        for definition in sorted(layer.decorator_templates, key=lambda item: item.order):
            if definition.id not in seen and definition.id not in removed:
                found.append((definition, layer, None))
                seen.add(definition.id)
    for boundary in blueprint.boundaries:
        for definition in sorted(boundary.layer.decorator_templates, key=lambda item: item.order):
            if definition.id not in boundary.layer.removed_template_ids:
                found.append((definition, boundary.layer, boundary.name))
    return tuple(found)


def _source_registration_info(registration: legacy._Registration, layer: _Layer) -> RegistrationInfo:
    implementation = layer.instance_implementation_types.get(registration.id)
    if implementation is None and constructor_type(registration.implementation) is not None:
        implementation = registration.implementation
    elif implementation is None and not registration.is_instance:
        annotation = _container._factory_result_annotation(registration.implementation)
        if (
            annotation is not inspect.Signature.empty
            and annotation is not Any
            and constructor_type(annotation) is not None
        ):
            implementation = annotation
    return RegistrationInfo(
        id=registration.id,
        service_type=registration.service_type,
        implementation_type=implementation,
        name=registration.name,
        tags=tuple(registration.tags),
    )


def _source_binding_labels(source: RegistrationInfo) -> tuple[tuple[str, str], ...]:
    """Capture inherited static source substitutions without retaining user values."""
    implementation = source.implementation_type
    constructor = get_origin(implementation) or implementation
    if not isinstance(constructor, type):
        return ()
    labels: dict[str, str] = {}
    for member in constructor.__mro__:
        for base in (member, *getattr(member, "__orig_bases__", ())):
            origin = get_origin(base) or base
            parameters = getattr(origin, "__parameters__", ())
            if not parameters:
                continue
            try:
                bindings = source.implementation_bindings(origin)
            except (TypeError, ValueError):
                continue
            if bindings is None:
                continue
            for variable, value in bindings.items():
                labels[_container._generic_binding_label(origin, variable)] = qualified_name(value)
    return tuple(sorted(labels.items()))


def _generic_binding_label(base: Any, variable: TypeVar) -> str:
    """Use declaring generic identity and position if names are repeated."""
    origin = get_origin(base) or base
    parameters = getattr(origin, "__parameters__", ())
    name = variable.__name__
    if sum(parameter.__name__ == name for parameter in parameters) > 1:
        index = next(index for index, parameter in enumerate(parameters, 1) if parameter is variable)
        name = f"{name}#{index}"
    return f"{qualified_name(origin)}.{name}"


def _template_sources(blueprint: _Blueprint, key: Any, area: str | None) -> list[tuple[legacy._Registration, _Layer]]:
    visible = blueprint.registrations(key, area)
    # Lookup order is newest-first; decorator source order is declaration order.
    # Preserve layer/visibility precedence, then use the snapshot's insertion
    # ordered origins (explicit declarations followed by discovery materialization).
    layer_order: dict[int, int] = {}
    declaration_order: dict[int, dict[str, int]] = {}
    for _, layer in visible:
        if id(layer) not in layer_order:
            layer_order[id(layer)] = len(layer_order)
            declaration_order[id(layer)] = {key: index for index, key in enumerate(layer.registration_origins)}
    return sorted(
        visible,
        key=lambda item: (
            layer_order[id(item[1])],
            declaration_order[id(item[1])].get(item[0].id, len(declaration_order[id(item[1])])),
        ),
    )


def _remove_generated_registrations(layer: _Layer, removed: set[str]) -> _Layer:
    if not removed:
        return layer
    registry = _clone_registry(layer.registry)
    registry._registrations = defaultdict(
        deque,
        {
            key: deque(item for item in values if item.id not in removed)
            for key, values in registry._registrations.items()
        },
    )
    updates = {
        name: {key: value for key, value in getattr(layer, name).items() if key not in removed}
        for name in (
            "registration_when",
            "registration_preferences",
            "registration_parent_precedence",
            "registration_policies",
            "root_policies",
            "candidate_when",
            "registration_origins",
            "factory_specializations",
            "contributions",
            "service_groups",
            "instance_implementation_types",
            "generated_registrations",
        )
    }
    return replace(
        layer,
        registry=registry,
        factory_ids=layer.factory_ids - removed,
        entrypoints=tuple(item for item in layer.entrypoints if item.origin.definition_id not in removed),
        **updates,
    )


def _materialize_registration_template(
    layer: _Layer,
    definition: _RegistrationTemplateDefinition,
    declaration_layer: _Layer,
    source: RegistrationInfo,
    specification: RegistrationTemplate,
    generated_id: str,
) -> _Layer:
    # Reuse ordinary registration validation and metadata preparation on a
    # disposable builder. No callback can access this private composition.
    builder = _container._GeneratedRegistrationBuilder(definition.origin)
    temporary_id = builder.register(**{item.name: getattr(specification, item.name) for item in fields(specification)})
    generated = builder._layer()
    registry = _clone_registry(layer.registry)
    for key, registrations in generated.registry._registrations.items():
        for registration in reversed(registrations):
            if registration.id == temporary_id:
                registration.id = generated_id
                registry._registrations[key].appendleft(registration)
            elif registration.id == generated_id:
                registry._registrations[key].appendleft(registration)
    updates = {}
    for name in (
        "registration_when",
        "registration_preferences",
        "registration_parent_precedence",
        "registration_policies",
        "root_policies",
        "candidate_when",
        "registration_origins",
        "factory_specializations",
        "contributions",
        "service_groups",
        "instance_implementation_types",
    ):
        merged = dict(getattr(layer, name))
        addition = getattr(generated, name)
        if temporary_id in addition:
            merged[generated_id] = addition[temporary_id]
        updates[name] = merged
    origin = replace(definition.origin, kind="generated-registration", definition_id=generated_id)
    updates["registration_origins"][generated_id] = origin
    entrypoints = layer.entrypoints
    if specification.root_policy == "entrypoint":
        entrypoints = (*entrypoints, _EntryPoint(specification.service_type, with_id(generated_id), origin))
    return replace(
        layer,
        registry=registry,
        entrypoints=entrypoints,
        factory_ids=layer.factory_ids | ({generated_id} if temporary_id in generated.factory_ids else set()),
        generated_registrations={
            **layer.generated_registrations,
            generated_id: _GeneratedRegistration(definition.id, source.id, declaration_layer.owner_token),
        },
        **updates,
    )


def _registration_template_source(
    blueprint: _Blueprint,
    registration: legacy._Registration,
    layer: _Layer,
    source: RegistrationInfo,
    inputs: _CompilationInputs,
    profile: CompilationProfiler | None,
) -> _RegistrationTemplateSource:
    budget_state = inputs.get("budget_state")
    if budget_state is not None:
        budget_state.occurrence(
            "registration-template expansion",
            depth=1,
            path=(safe_definition(registration.service_type),),
            origin=blueprint.registration_origin(registration.id, layer),
        )
    graph = _container._ComponentGraph()
    implementation_type = (
        constructor_type(source.implementation_type) if source.implementation_type is not None else None
    ) or _container.normalize_implementation_type(registration.implementation, registration.service_type)
    metadata = graph.add(
        _ComponentDraft(
            id=source.id,
            occurrence_id=1,
            service_type=registration.service_type,
            declared_service_type=registration.declared_service_type,
            implementation=registration.implementation,
            implementation_type=implementation_type,
            lifespan=_component_lifespan(registration.lifespan),
            name=source.name,
            tags=source.tags,
            build_args=inputs.get("build_args", _EMPTY_BUILD_ARGS),
            kind=ComponentKind.registration,
            activation=_registration_activation(registration),
            boundary=blueprint.registration_area(layer),
        )
    )
    graph.freeze()

    def inspect_source() -> Component:
        compiler = _container._Compiler(
            blueprint,
            build_args=inputs.get("build_args", _EMPTY_BUILD_ARGS),
            anchored_singletons=inputs.get("anchored_singleton_steps"),
            anchored_pre_configurations=inputs.get("anchored_pre_configuration_steps"),
            anchored_owner_tokens=inputs.get("anchored_owner_tokens", frozenset()),
            inherited_graph_sidecars=inputs.get("inherited_graph_sidecars", types.MappingProxyType({})),
            budget_state=inputs.get("budget_state"),
            profile=profile,
            profile_phase="registration-template expansion",
            profile_attempt="template source inspection",
            diagnostics=inputs.get("diagnostics", False),
            explain_metadata=inputs.get("explain_metadata", True),
            provider_roots=inputs.get("provider_roots"),
        )
        try:
            return compiler._compile_source_core(registration.id, registration.service_type)
        except ContainerBuildError as error:
            raise _RegistrationTemplateSourceGraphError(error.path) from error

    return _RegistrationTemplateSource(metadata, inspect_source)


def _expand_registration_templates(
    blueprint: _Blueprint,
    inputs: _CompilationInputs,
    *,
    profile: CompilationProfiler | None = None,
) -> _Blueprint:
    if not any(
        layer.registration_templates or layer.generated_registrations
        for layer in (*blueprint.layers, *(boundary.layer for boundary in blueprint.boundaries))
    ):
        return blueprint
    definitions = _container._registration_template_definitions(blueprint)
    active = {definition.id: layer.owner_token for definition, layer, _ in definitions}

    def retain(layer: _Layer) -> _Layer:
        return _remove_generated_registrations(
            layer,
            {
                key
                for key, item in layer.generated_registrations.items()
                if active.get(item.template_id) != item.declaration_owner_token
            },
        )

    blueprint = replace(
        blueprint,
        layers=tuple(retain(layer) for layer in blueprint.layers),
        boundaries=tuple(replace(boundary, layer=retain(boundary.layer)) for boundary in blueprint.boundaries),
    )
    # Generated outputs never become sources, including outputs inherited from
    # a parent plan. Every declaration sees the same finite source inventory.
    source_blueprint = replace(
        blueprint,
        layers=tuple(
            _remove_generated_registrations(layer, set(layer.generated_registrations)) for layer in blueprint.layers
        ),
        boundaries=tuple(
            replace(
                boundary,
                layer=_remove_generated_registrations(boundary.layer, set(boundary.layer.generated_registrations)),
            )
            for boundary in blueprint.boundaries
        ),
    )
    source_blueprint = _container._prepare_boundary_visibility(
        _container._normalize_blueprint_aliases(source_blueprint),
        build_args=inputs.get("build_args", _EMPTY_BUILD_ARGS),
        compilation_inputs=inputs,
        defer_missing=True,
    )
    definitions = _container._registration_template_definitions(source_blueprint)
    layers = list(blueprint.layers)
    boundaries = {boundary.name: boundary for boundary in blueprint.boundaries}
    existing = {
        key
        for layer in (*layers, *(boundary.layer for boundary in blueprint.boundaries))
        for key in layer.generated_registrations
    }
    owners = frozenset(layer.owner_token for layer in (*layers, *(b.layer for b in blueprint.boundaries)))
    running = _EXPANDING_TEMPLATE_OWNERS.get()
    if owners & running:
        raise _TemplateExpansionReentryError()
    token = _EXPANDING_TEMPLATE_OWNERS.set(running | owners)
    capture_evidence = inputs.get("diagnostics", False) or inputs.get("explain_metadata", True)
    selections: Sequence[_TemplateSourceSelection] = [] if capture_evidence else ()
    try:
        for definition, declaration_layer, area in definitions:
            key = definition.for_each
            if getattr(key, "__parameters__", ()) or _typevars_in(key):
                raise ContainerBuildError(
                    "Registration templates require an exact closed source service key",
                    code="template-source-open-generic",
                    path=(definition.id, qualified_name(key)),
                )
            seen: set[str] = set()
            for registration, source_layer in _template_sources(source_blueprint, key, area):
                if registration.id in seen:
                    continue
                if registration.service_type != key and not source_blueprint.visibility_targets(
                    area, registration.id, key
                ):
                    continue
                if getattr(registration.service_type, "__parameters__", ()) or _typevars_in(registration.service_type):
                    continue
                seen.add(registration.id)
                phase = "source metadata"
                state = inputs.get("budget_state")
                if state is not None:
                    state.admit("preparation_operations", "registration-template expansion", origin=definition.origin)
                try:
                    source = _source_registration_info(registration, source_layer)
                    inspection = _registration_template_source(
                        source_blueprint, registration, source_layer, source, inputs, profile
                    )
                    phase = "source filter"
                    candidate_id = str(uuid5(UUID(definition.id), f"{declaration_layer.owner_token}:{source.id}"))
                    # Inherited outputs are frozen ordinary registrations; a
                    # changed overlay context cannot silently replace them.
                    inherited_boundary = area is not None and boundaries[area].root_layer_offset > 0
                    try:
                        selected = candidate_id in existing or (
                            not inherited_boundary
                            and bool(
                                _preparation_filter(
                                    definition.source_filter, inspection, inputs, "registration-template expansion"
                                )
                            )
                        )
                    finally:
                        core = inspection.finish_inspection()
                    generated_id = None
                    if selected:
                        generated_id = candidate_id
                        if generated_id not in existing:
                            phase = "template factory"
                            if state is not None:
                                state.output(
                                    "registration-template expansion",
                                    path=(safe_definition(key),),
                                    origin=definition.origin,
                                )
                            specification = definition.template(source)
                            if state is not None:
                                state.check()
                            if not isinstance(specification, RegistrationTemplate):
                                if inspect.iscoroutine(specification):
                                    specification.close()
                                raise TypeError("Template factories must return a RegistrationTemplate synchronously")
                            phase = "generated registration"
                            if area is None:
                                layers[0] = _materialize_registration_template(
                                    layers[0],
                                    definition,
                                    declaration_layer,
                                    source,
                                    specification,
                                    generated_id,
                                )
                            else:
                                boundary = boundaries[area]
                                boundaries[area] = replace(
                                    boundary,
                                    layer=_materialize_registration_template(
                                        boundary.layer,
                                        definition,
                                        declaration_layer,
                                        source,
                                        specification,
                                        generated_id,
                                    ),
                                )
                    if capture_evidence:
                        cast(list[_TemplateSourceSelection], selections).append(
                            _TemplateSourceSelection(
                                template_id=definition.id,
                                source=source,
                                component=core,
                                selected=selected,
                                source_order=len(seen) - 1,
                                declaration_area=area,
                                source_area=source_blueprint.registration_area(source_layer),
                                generated_id=generated_id,
                                source_filter_description=_container._filter_description(definition.source_filter),
                                source_bindings=_container._source_binding_labels(source),
                                origin=definition.origin,
                            )
                        )
                except MemoryError:
                    raise
                except Exception as error:
                    callback = (
                        phase in ("source filter", "template factory")
                        and type(error) is not _RegistrationTemplateSourceGraphError
                    )
                    detail = f"{phase} raised {type(error).__name__}" if callback else _safe_error_message(error)
                    raise ContainerBuildError(
                        f"Registration template {definition.id} source {registration.id}: {detail}",
                        code=(
                            "template-expansion-reentry"
                            if type(error) is _TemplateExpansionReentryError
                            else "template-expansion"
                            if callback
                            else error.code
                            if isinstance(error, ContainerBuildError) and error.code
                            else "template-expansion"
                        ),
                        path=(
                            definition.id,
                            registration.id,
                            *(error.path if isinstance(error, ContainerBuildError) and not callback else ()),
                        ),
                    ) from error
        return replace(
            blueprint,
            layers=tuple(layers),
            boundaries=tuple(boundaries.values()),
            template_selections=tuple(selections),
        )
    finally:
        _EXPANDING_TEMPLATE_OWNERS.reset(token)


def _check_registration_template_sources(blueprint: _Blueprint) -> None:
    """Expansion must not change the visibility that determined its sources."""
    for definition, _, area in _container._registration_template_definitions(blueprint):
        before = {item.source.id for item in blueprint.template_selections if item.template_id == definition.id}
        after = {
            registration.id
            for registration, layer in _template_sources(blueprint, definition.for_each, area)
            if registration.id not in layer.generated_registrations
            and not getattr(registration.service_type, "__parameters__", ())
            and not _typevars_in(registration.service_type)
            and (
                registration.service_type == definition.for_each
                or blueprint.visibility_targets(area, registration.id, definition.for_each)
            )
        }
        if before != after:
            _container._analysis_issue(
                ContainerBuildError(
                    "Registration template expansion changed source visibility",
                    code="template-source-visibility-changed",
                    path=(definition.id,),
                )
            )


def _expand_decorator_templates(
    blueprint: _Blueprint,
    *,
    build_args: Mapping[str, Any] = _EMPTY_BUILD_ARGS,
    anchored_singleton_steps: dict[tuple[str, tuple[Any, ...]], _RegistrationStep] | None = None,
    anchored_pre_configuration_steps: dict[str, _CompiledPreConfiguration] | None = None,
    anchored_owner_tokens: frozenset[str] = frozenset(),
    inherited_graph_sidecars: Mapping[_ComponentGraph, _GraphExplanationSidecars] = types.MappingProxyType({}),
    profile: CompilationProfiler | None = None,
    budget_state: _BudgetState | None = None,
    diagnostics: bool = False,
    explain_metadata: bool = True,
    provider_roots: tuple[Any, ...] | None = None,
) -> _TemplateExpansion:
    """Expand a normalized, visibility-prepared snapshot once, without target activation.

    Call outside diagnostic root retries. Every source gets a disposable compiler;
    neither its steps nor generated candidates are appended to original layers.
    """
    owners = frozenset(layer.owner_token for layer in (*blueprint.layers, *(b.layer for b in blueprint.boundaries)))
    active = _EXPANDING_TEMPLATE_OWNERS.get()
    if owners & active:
        raise _TemplateExpansionReentryError()
    token = _EXPANDING_TEMPLATE_OWNERS.set(active | owners)
    candidates: list[_GeneratedDecoratorDefinition] = []
    selections: Sequence[_TemplateSourceSelection] = [] if diagnostics or explain_metadata else ()
    try:
        for definition, declaration_layer, area in _container._template_definitions(blueprint):
            key = definition.for_each
            if getattr(key, "__parameters__", ()) or _typevars_in(key):
                raise ContainerBuildError(
                    "Decorator templates require an exact closed source service key",
                    code="template-source-open-generic",
                    path=(definition.id, qualified_name(key)),
                )
            seen: set[str] = set()
            source_order = 0
            for registration, layer in _template_sources(blueprint, key, area):
                if registration.id in seen:
                    continue
                # An implementation lookup key is not a source service declaration.
                # Explicit boundary aliases still retain the original source key.
                if registration.service_type != key and not blueprint.visibility_targets(area, registration.id, key):
                    continue
                if getattr(registration.service_type, "__parameters__", ()) or _typevars_in(registration.service_type):
                    continue
                seen.add(registration.id)
                source_area = blueprint.registration_area(layer)
                phase = "source compilation"
                if budget_state is not None:
                    budget_state.admit(
                        "preparation_operations", "decorator-template expansion", origin=definition.origin
                    )
                try:
                    source_compiler = _container._Compiler(
                        blueprint,
                        build_args=build_args,
                        anchored_singletons=anchored_singleton_steps,
                        anchored_pre_configurations=anchored_pre_configuration_steps,
                        anchored_owner_tokens=anchored_owner_tokens,
                        inherited_graph_sidecars=inherited_graph_sidecars,
                        budget_state=budget_state,
                        profile=profile,
                        profile_phase="decorator-template expansion",
                        profile_attempt="template source inspection",
                        diagnostics=diagnostics,
                        explain_metadata=explain_metadata,
                        provider_roots=provider_roots,
                    )
                    if profile is None:
                        core = source_compiler._compile_source_core(registration.id, registration.service_type)
                    else:
                        profile.count("template source inspections")
                        core = profile.call(
                            "decorator-template expansion",
                            "template source inspection",
                            source_compiler._compile_source_core,
                            registration.id,
                            registration.service_type,
                            attempt="template source inspection",
                            definition=safe_definition(registration.implementation),
                        )
                    phase = "source filter"
                    if budget_state is not None:
                        budget_state.admit(
                            "preparation_operations", "decorator-template expansion", origin=definition.origin
                        )
                    if profile is None:
                        selected = bool(definition.source_filter(core))
                    else:
                        profile.count("template source filter calls")
                        selected = bool(
                            profile.call(
                                "decorator-template expansion",
                                "template source filter",
                                definition.source_filter,
                                core,
                                attempt="template source inspection",
                                definition=safe_definition(definition.source_filter),
                            )
                        )
                    if budget_state is not None:
                        budget_state.check()
                    phase = "source metadata"
                    source = _source_registration_info(registration, layer)
                    source_bindings = (
                        _container._source_binding_labels(source) if diagnostics or explain_metadata else ()
                    )
                    generated_id = None
                    if selected:
                        phase = "template factory"
                        if budget_state is not None:
                            budget_state.output(
                                "decorator-template expansion",
                                path=(safe_definition(key),),
                                origin=definition.origin,
                            )
                        if profile is None:
                            specification = definition.template(source)
                        else:
                            profile.count("template factory calls")
                            specification = profile.call(
                                "decorator-template expansion",
                                "template factory",
                                definition.template,
                                source,
                                attempt="template source inspection",
                                definition=safe_definition(definition.template),
                            )
                        if budget_state is not None:
                            budget_state.check()
                        if not isinstance(specification, DecoratorTemplate):
                            if inspect.iscoroutine(specification):
                                specification.close()
                            raise TypeError("Template factories must return a DecoratorTemplate synchronously")
                        generated_id = str(uuid5(UUID(definition.id), registration.id))
                        candidates.append(
                            _GeneratedDecoratorDefinition(
                                id=generated_id,
                                declaration=definition,
                                source=source,
                                specification=specification,
                                source_order=source_order,
                                declaration_area=area,
                                declaration_owner_token=declaration_layer.owner_token,
                                source_area=source_area,
                                source_owner_token=layer.owner_token,
                                source_bindings=source_bindings,
                            )
                        )
                    if diagnostics or explain_metadata:
                        cast(list[_TemplateSourceSelection], selections).append(
                            _TemplateSourceSelection(
                                template_id=definition.id,
                                source=source,
                                component=core,
                                selected=selected,
                                source_order=source_order,
                                declaration_area=area,
                                source_area=source_area,
                                generated_id=generated_id,
                                source_filter_description=_container._filter_description(definition.source_filter),
                                source_bindings=source_bindings,
                                origin=definition.origin,
                            )
                        )
                except MemoryError:
                    raise
                except Exception as error:
                    callback_failure = phase in ("source filter", "template factory")
                    code = (
                        "template-expansion-reentry"
                        if callback_failure and type(error) is _TemplateExpansionReentryError
                        else "template-expansion"
                        if callback_failure
                        else error.code
                        if isinstance(error, ContainerBuildError) and error.code
                        else "template-expansion"
                    )
                    path = () if callback_failure else error.path if isinstance(error, ContainerBuildError) else ()
                    detail = (
                        f"Source filter {_container._filter_description(definition.source_filter)} "
                        f"raised {type(error).__name__}"
                        if phase == "source filter"
                        else f"Template factory raised {type(error).__name__}"
                        if phase == "template factory"
                        else _safe_error_message(error)
                    )
                    raise ContainerBuildError(
                        f"Template {definition.id} source {registration.id}: {detail}",
                        code=code,
                        path=(definition.id, registration.id, *path),
                    ) from error
                source_order += 1
        return _TemplateExpansion(blueprint, tuple(candidates), tuple(selections), build_args)
    finally:
        _EXPANDING_TEMPLATE_OWNERS.reset(token)


def _check_template_boundary_visibility(
    initial_prepared: _Blueprint,
    expanded_normalized: _Blueprint,
    *,
    build_args: Mapping[str, Any] = _EMPTY_BUILD_ARGS,
    candidates: tuple[_GeneratedDecoratorDefinition, ...] = (),
    compilation_inputs: _CompilationInputs | None = None,
) -> _Blueprint:
    """One consistency check; the caller must supply complete generated semantics.

    The expanded snapshot includes actual group/derived candidates so structural
    boundary filters see the same generated semantics as runtime compilation.
    """
    provenance = tuple(f"{item.declaration.id}:{item.source.id}" for item in candidates)
    try:
        checked = _container._prepare_boundary_visibility(
            expanded_normalized, build_args=build_args, compilation_inputs=compilation_inputs
        )
    except ContainerBuildError as error:
        _container._analysis_issue(
            ContainerBuildError(
                f"Template expansion invalidated boundary visibility: {_safe_error_message(error)}",
                code="template-visibility-cycle",
                path=(*error.path, *provenance),
            )
        )
        checked = expanded_normalized
    initial = {boundary.name: boundary for boundary in initial_prepared.boundaries}
    changed = tuple(
        boundary.name
        for boundary in checked.boundaries
        if boundary.name not in initial
        or (boundary.resolved_uses, boundary.resolved_exposes)
        != (initial[boundary.name].resolved_uses, initial[boundary.name].resolved_exposes)
    )
    missing = tuple(name for name in initial if checked.boundary(name) is None)
    if _analysis_active() and (changed or missing):
        _container._analysis_issue(
            ContainerBuildError(
                "Template expansion changed boundary visibility",
                code="template-visibility-cycle",
                path=(*changed, *missing, *provenance),
            )
        )
    # Preserve the agreed visibility with the expanded layers, not stale layers
    # from the initial prepared snapshot.
    return replace(
        expanded_normalized,
        boundaries=tuple(
            replace(
                boundary,
                resolved_uses=initial[boundary.name].resolved_uses,
                resolved_exposes=initial[boundary.name].resolved_exposes,
            )
            for boundary in checked.boundaries
        ),
    )


def _validate_warmup_declarations(blueprint: _Blueprint) -> None:
    names: set[str] = set()
    for layer in blueprint.layers:
        for declaration, source in layer.warmup_declarations:
            name = declaration.name
            if not isinstance(name, str) or not name.strip():
                raise _warmup_build_error("warmup-invalid-target", "warmup declaration", source)
            if name in names:
                raise _warmup_build_error("warmup-duplicate-plan", "warmup declaration", source, plan=name)
            names.add(name)
            for target in declaration.targets:
                if (
                    not isinstance(target, WarmupTarget)
                    or not callable(target.filter)
                    or inspect.iscoroutinefunction(target.filter)
                    or inspect.iscoroutinefunction(getattr(target.filter, "__call__", None))
                ):
                    raise _warmup_build_error("warmup-invalid-target", "warmup target", source, plan=name)
                key = target.service_type
                try:
                    key = _container.normalize_type_alias(key)
                    hash(key)
                    invalid = (
                        not (isinstance(key, type) or get_origin(key) is not None or is_new_type(key))
                        or bool(_typevars_in(key))
                        or bool(getattr(key, "__parameters__", ()))
                        or _collection_request(key) is not None
                        or _provider_request(key) is not None
                    )
                except MemoryError:
                    raise
                except Exception:
                    invalid = True
                if invalid:
                    raise _warmup_build_error(
                        "warmup-invalid-target",
                        qualified_name(key)
                        if isinstance(key, type) or get_origin(key) is not None or is_new_type(key)
                        else qualified_name(type(target.service_type)),
                        source,
                        plan=name,
                    )


def _materialize_blueprint_origins(blueprint: _Blueprint) -> _Blueprint:
    """Format original declaration facts once, only for an inspection owner."""

    def materialize_layer(layer: _Layer) -> _Layer:
        def records(values):
            return tuple(replace(value, origin=_container._origin_evidence(value.origin)) for value in values)

        return replace(
            layer,
            registration_origins={
                key: _container._origin_evidence(value) for key, value in layer.registration_origins.items()
            },
            slot_declarations=tuple(
                replace(slot, origin=_container._origin_evidence(slot.origin)) for slot in layer.slot_declarations
            ),
            decorators=records(layer.decorators),
            pre_configurations=records(layer.pre_configurations),
            entrypoints=records(layer.entrypoints),
            validation_rules=records(layer.validation_rules),
            decorator_templates=records(layer.decorator_templates),
            registration_templates=records(layer.registration_templates),
            warmup_declarations=tuple(
                (plan, _container._source_evidence(source)) for plan, source in layer.warmup_declarations
            ),
        )

    return replace(
        blueprint,
        layers=tuple(materialize_layer(layer) for layer in blueprint.layers),
        boundaries=tuple(
            replace(boundary, layer=materialize_layer(boundary.layer)) for boundary in blueprint.boundaries
        ),
    )


def _prepare_compilation(
    blueprint: _Blueprint,
    *,
    build_args: Mapping[str, Any] = _EMPTY_BUILD_ARGS,
    anchored_singleton_steps: dict[tuple[str, tuple[Any, ...]], _RegistrationStep] | None = None,
    anchored_pre_configuration_steps: dict[str, _CompiledPreConfiguration] | None = None,
    anchored_owner_tokens: frozenset[str] = frozenset(),
    inherited_graph_sidecars: Mapping[_ComponentGraph, _GraphExplanationSidecars] = types.MappingProxyType({}),
    profile: CompilationProfiler | None = None,
    budget_state: _BudgetState | None = None,
    diagnostics: bool = False,
    explain_metadata: bool = True,
    provider_roots: tuple[Any, ...] | None = None,
) -> tuple[_Blueprint, _CompilationInputs]:
    if diagnostics or explain_metadata:
        blueprint = _materialize_blueprint_origins(blueprint)
    compilation_inputs: _CompilationInputs = {
        "build_args": build_args,
        "budget_state": budget_state,
        "anchored_owner_tokens": anchored_owner_tokens,
        "inherited_graph_sidecars": inherited_graph_sidecars,
        "diagnostics": diagnostics,
        "explain_metadata": explain_metadata,
        "provider_roots": provider_roots,
    }
    if anchored_singleton_steps is not None:
        compilation_inputs["anchored_singleton_steps"] = anchored_singleton_steps
    if anchored_pre_configuration_steps is not None:
        compilation_inputs["anchored_pre_configuration_steps"] = anchored_pre_configuration_steps
    _validate_warmup_declarations(blueprint)
    entry_points = _declared_entry_point_labels(blueprint) if _analysis_active() else ()
    analysis = _ANALYSIS_STATE.get()
    if analysis is not None:
        analysis.definitions = blueprint.validation_rules
        for error in _container._blueprint_alias_errors(blueprint):
            analysis.issues.extend(_container._alias_error_report((error,)).issues)
    try:
        if any(layer.registration_templates for layer in (*blueprint.layers, *(b.layer for b in blueprint.boundaries))):
            blueprint = (
                _container._expand_registration_templates(blueprint, compilation_inputs)
                if profile is None
                else profile.call(
                    "registration-template expansion",
                    "phase",
                    _container._expand_registration_templates,
                    blueprint,
                    compilation_inputs,
                    profile=profile,
                )
            )
        if profile is None:
            blueprint = _container._normalize_blueprint_aliases(blueprint)
            blueprint = _container._prepare_boundary_visibility(
                blueprint, build_args=build_args, compilation_inputs=compilation_inputs
            )
        else:
            blueprint = profile.call(
                "alias and boundary preparation", "phase", _container._normalize_blueprint_aliases, blueprint
            )
            blueprint = profile.call(
                "alias and boundary preparation",
                "phase",
                _container._prepare_boundary_visibility,
                blueprint,
                build_args=build_args,
                compilation_inputs=compilation_inputs,
            )
        if _analysis_active():
            _container._verify_check(_container._check_registration_template_sources, blueprint)
        if profile is None:
            expansion = _container._expand_decorator_templates(
                blueprint,
                build_args=build_args,
                anchored_singleton_steps=anchored_singleton_steps,
                anchored_pre_configuration_steps=anchored_pre_configuration_steps,
                anchored_owner_tokens=anchored_owner_tokens,
                inherited_graph_sidecars=inherited_graph_sidecars,
                diagnostics=diagnostics,
                explain_metadata=explain_metadata,
                provider_roots=provider_roots,
                budget_state=budget_state,
            )
        else:
            expansion = profile.call(
                "decorator-template expansion",
                "phase",
                _container._expand_decorator_templates,
                blueprint,
                build_args=build_args,
                anchored_singleton_steps=anchored_singleton_steps,
                anchored_pre_configuration_steps=anchored_pre_configuration_steps,
                anchored_owner_tokens=anchored_owner_tokens,
                inherited_graph_sidecars=inherited_graph_sidecars,
                diagnostics=diagnostics,
                explain_metadata=explain_metadata,
                provider_roots=provider_roots,
                budget_state=budget_state,
                profile=profile,
            )
        expanded = replace(
            blueprint,
            generated_decorators=expansion.candidates,
            template_selections=(*blueprint.template_selections, *expansion.selections),
        )
        if expansion.candidates and _analysis_active():

            def check_expanded() -> _Blueprint:
                return _container._check_template_boundary_visibility(
                    blueprint,
                    _container._normalize_blueprint_aliases(expanded),
                    build_args=build_args,
                    candidates=expansion.candidates,
                    compilation_inputs=compilation_inputs,
                )

            blueprint = (
                check_expanded()
                if profile is None
                else profile.call("alias and boundary preparation", "phase", check_expanded)
            )
        else:
            blueprint = expanded
    except TypeAliasNormalizationError as error:
        if not _analysis_active():
            raise ContainerBuildError(
                "Type alias cannot be bound", code=error.code, path=(alias_label(error.alias),)
            ) from None
        report = _container._alias_error_report((error,))
        census_definitions, census_ids = (
            _container._census_inventory(blueprint) if diagnostics else ((), types.MappingProxyType({}))
        )
        raise ContainerBuildError(
            report=report,
            entry_points=entry_points,
            partial_graph=(
                PartialGraph(
                    (CompilationAttempt(None, issue_code=report.errors[0].code, witness_path=report.errors[0].path),)
                )
                if diagnostics
                else None
            ),
            census_definitions=census_definitions,
            census_ids=census_ids,
            diagnostics_enabled=diagnostics,
        ) from error
    except ContainerBuildError as error:
        if not _analysis_active():
            raise
        issue = BuildIssue(
            code=error.code or "compile-error",
            severity=IssueSeverity.error,
            message=_safe_error_message(error),
            root=(error.path[0] if error.path else None),
            path=error.path,
        )
        report = VerificationReport((issue,), checked_roots=0)
        census_definitions, census_ids = (
            _container._census_inventory(blueprint) if diagnostics else ((), types.MappingProxyType({}))
        )
        raise ContainerBuildError(
            report=report,
            entry_points=entry_points,
            partial_graph=(
                PartialGraph((CompilationAttempt(None, issue_code=issue.code, witness_path=issue.path),))
                if diagnostics
                else None
            ),
            evidence=error.evidence,
            census_definitions=census_definitions,
            census_ids=census_ids,
            diagnostics_enabled=diagnostics,
        ) from error
    return blueprint, compilation_inputs
