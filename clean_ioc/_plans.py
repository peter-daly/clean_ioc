"""Compiled plan records, execution projection, and registration discovery."""

from __future__ import annotations

import types
from collections import defaultdict, deque
from collections.abc import Callable, Iterable, Iterator, Mapping
from dataclasses import dataclass, field, fields, replace
from typing import Any
from uuid import uuid4

from . import _legacy as legacy

# The compiler and concrete steps still live together. Keep the module available
# for runtime type hints and resolve its members only when traversing a plan.
from . import container as _container
from ._blueprint import (
    _Blueprint,
    _clone_registry,
    _Layer,
    _PreConfigurationState,
    _SlotInput,
    _ValidationRuleDefinition,
)
from ._decorator_templates import RegistrationInfo
from .components import Component, ComponentActivation, ComponentKind, _ComponentGraph
from .generic_utils import constructor_type
from .selection_census import DefinitionReference
from .tooling import (
    BuildIssue,
    CandidateDecision,
    CompilationExplanation,
    CompiledGraph,
    DefinitionOrigin,
    GenericBindingExplanation,
    GraphRoot,
    ParameterExplanation,
    VerificationReport,
    _CandidateRecord,
    _DecoratorExplanation,
    _RemappedDecoratorExplanation,
)
from .warmup import WarmupPlanInfo


@dataclass(frozen=True, slots=True)
class _RootPlan:
    component: Component
    step: _container._Step
    is_fallback: bool = False


@dataclass(frozen=True, slots=True)
class _OccurrenceLayers(Mapping[int, str]):
    graph: _ComponentGraph
    origins: Mapping[int, DefinitionOrigin]

    def __getitem__(self, key: int) -> str:
        view = self.graph.view_source(key)
        return self.origins[key if view is None else view[1]].layer

    def __iter__(self) -> Iterator[int]:
        return iter(self.origins)

    def __len__(self) -> int:
        return len(self.origins)


@dataclass(frozen=True, slots=True)
class _ExecutionPlan:
    graph: _ComponentGraph
    roots: dict[Any, tuple[_RootPlan, ...]]
    default_roots: dict[Any, _RootPlan]
    default_root_groups: dict[Any, tuple[_RootPlan, ...]]
    build_args: Mapping[str, Any]
    provider_roots: Mapping[Any, tuple[_RootPlan, ...]] = field(default_factory=dict)
    managed_provider_roots: Mapping[Any, tuple[_RootPlan, ...]] = field(default_factory=dict)
    warmup_steps: Mapping[str, tuple[_RootPlan, ...]] = field(default_factory=lambda: types.MappingProxyType({}))
    warmup_infos: tuple[WarmupPlanInfo, ...] = ()
    warmup_fingerprint: str = ""
    selected_registrations: tuple[RegistrationInfo, ...] = ()
    slots: frozenset[tuple[Any, str | None]] = frozenset()
    slot_inputs: tuple[_SlotInput, ...] = ()
    required_container_slots: tuple[_SlotInput, ...] = ()
    ensured_import_modules: tuple[str, ...] = ()
    identity: str = field(default_factory=lambda: str(uuid4()))


@dataclass(frozen=True, slots=True)
class _PlanSet(_ExecutionPlan):
    _blueprint: _Blueprint | None = None
    diagnostics: bool = False
    explain_metadata: bool = True
    unreachable_checked: bool = True
    unreachable_issue_offset: int = 0
    fallback_ids: frozenset[str] = frozenset()
    compiled_graph: CompiledGraph | None = None
    build_report: VerificationReport | None = None
    compiler_issues: tuple[BuildIssue, ...] = ()
    root_candidates: Mapping[Any, tuple[_CandidateRecord, ...]] = field(default_factory=dict)
    occurrence_explanations: Mapping[int, CompilationExplanation] = field(default_factory=dict)
    occurrence_origins: Mapping[int, DefinitionOrigin] = field(default_factory=dict)
    decorator_explanations: Mapping[int, _DecoratorExplanation] = field(default_factory=dict)
    parameter_explanations: Mapping[int, Mapping[str, ParameterExplanation]] = field(default_factory=dict)
    generic_explanations: Mapping[int, GenericBindingExplanation] = field(default_factory=dict)
    occurrence_layers: Mapping[int, str] = field(default_factory=dict)
    architecture_roots: tuple[tuple[str | None, Any, _RootPlan], ...] = ()
    area_root_candidates: Mapping[str, Mapping[Any, tuple[_CandidateRecord, ...]]] = field(default_factory=dict)
    census_sources: Mapping[str, str] = field(default_factory=dict)
    census_definitions: tuple[DefinitionReference, ...] = ()
    census_ids: Mapping[str, str] = field(default_factory=dict)
    validation_rules: tuple[_ValidationRuleDefinition, ...] = ()

    @property
    def blueprint(self) -> _Blueprint:
        blueprint = self._blueprint
        if blueprint is None:
            raise RuntimeError("This private analysis plan has no captured composition")
        return blueprint


@dataclass(frozen=True, slots=True)
class _GraphExplanationSidecars:
    """Frozen explanation records indexed by their owning component graph."""

    occurrence: Mapping[int, CompilationExplanation]
    decorators: Mapping[int, _DecoratorExplanation]
    origins: Mapping[int, DefinitionOrigin]
    parameters: Mapping[int, Mapping[str, ParameterExplanation]]
    generics: Mapping[int, GenericBindingExplanation]
    fallback_ids: frozenset[str]


class _ExplanationCloneContext:
    """Share immutable diagnostics only for the same actual occurrence remapping."""

    def __init__(self) -> None:
        self.targets: dict[int, tuple[CompilationExplanation, tuple[int, ...]]] = {}
        self.remapped: dict[tuple[int, tuple[int, ...]], CompilationExplanation] = {}
        self.decorator_remapped: dict[tuple[int, int, tuple[str, ...]], _RemappedDecoratorExplanation] = {}

    def remap(self, explanation: CompilationExplanation, mapping: Mapping[int, Component]) -> CompilationExplanation:
        identity = id(explanation)
        captured = self.targets.get(identity)
        if captured is None:
            targets = tuple(
                sorted(
                    {
                        decision.template.target_occurrence_id
                        for decision in (*explanation.selected, *explanation.rejected)
                        if decision.template is not None
                    }
                )
            )
            # Retain the source object so its identity cannot be recycled.
            self.targets[identity] = explanation, targets
        else:
            _, targets = captured
        if not targets:
            return explanation
        remapping = tuple(mapping[target].occurrence_id if target in mapping else target for target in targets)
        if remapping == targets:
            return explanation
        key = identity, remapping
        cached = self.remapped.get(key)
        if cached is not None:
            return cached

        def remap_decision(decision: CandidateDecision) -> CandidateDecision:
            fact = decision.template
            target = None if fact is None else mapping.get(fact.target_occurrence_id)
            if fact is None or target is None or target.occurrence_id == fact.target_occurrence_id:
                return decision
            return replace(decision, template=replace(fact, target_occurrence_id=target.occurrence_id))

        result = replace(
            explanation,
            selected=tuple(map(remap_decision, explanation.selected)),
            rejected=tuple(map(remap_decision, explanation.rejected)),
        )
        self.remapped[key] = result
        return result

    def remap_decorators(
        self, explanation: _DecoratorExplanation, mapping: Mapping[int, Component]
    ) -> _DecoratorExplanation:
        if isinstance(explanation, _RemappedDecoratorExplanation):
            source = explanation.source
            current_target = explanation.target_occurrence_id
        else:
            source = explanation
            identity = id(source)
            captured = self.targets.get(identity)
            if captured is None:
                targets = tuple(
                    sorted(
                        {
                            decision.template.target_occurrence_id
                            for decision in (*source.selected, *source.rejected)
                            if decision.template is not None
                        }
                    )
                )
                self.targets[identity] = source, targets
            else:
                _, targets = captured
            # Other evidence can have several targets; retain its eager semantics.
            if len(targets) != 1:
                return self.remap(source, mapping)
            current_target = targets[0]
        target = mapping.get(current_target)
        if target is None or target.occurrence_id == current_target:
            return explanation
        key = id(source), target.occurrence_id, explanation.path
        cached = self.decorator_remapped.get(key)
        if cached is None:
            cached = _RemappedDecoratorExplanation(source, target.occurrence_id, explanation.path)
            self.decorator_remapped[key] = cached
        return cached


def _graph_explanation_sidecars(plan: _PlanSet) -> _GraphExplanationSidecars:
    return _GraphExplanationSidecars(
        plan.occurrence_explanations,
        plan.decorator_explanations,
        plan.occurrence_origins,
        plan.parameter_explanations,
        plan.generic_explanations,
        plan.fallback_ids,
    )


@dataclass(frozen=True, slots=True, eq=False)
class _RuntimeRegistration:
    id: str
    service_type: Any
    implementation: Any
    activator_class: type[legacy.Activator]
    lifespan: legacy.Lifespan


@dataclass(frozen=True, slots=True)
class _RuntimePreConfigurationDefinition:
    id: str
    configuration_fn: Callable[..., Any]
    continue_on_failure: bool


def _release_execution_composition(plan: _ExecutionPlan) -> None:
    """Trim fresh executable carriers without changing steps or ancestor plans.

    Carrier identity is not cache identity; IDs and owner tokens are unchanged.
    Keeping each step itself also preserves instrumentation's calling-edge IDs.
    Composition retained for overlays has its original, separate definitions.
    """
    pending: list[Any] = [
        plan.roots,
        plan.provider_roots,
        plan.managed_provider_roots,
        plan.warmup_steps,
        plan.architecture_roots if isinstance(plan, _PlanSet) and plan._blueprint is not None else (),
    ]
    seen: set[int] = set()
    registrations: dict[int, _RuntimeRegistration] = {}
    configurations: dict[int, _RuntimePreConfigurationDefinition] = {}
    executable = (
        _RootPlan,
        _container._Step,
        _container._CompiledDependency,
        _container._CompiledDecorator,
        _container._CompiledPreConfiguration,
        _container._CompiledResolutionRequest,
    )
    while pending:
        value = pending.pop()
        identity = id(value)
        if identity in seen:
            continue
        seen.add(identity)
        if type(value) in (tuple, list):
            pending.extend(value)
        elif type(value) in (dict, types.MappingProxyType):
            pending.extend(value.values())
        elif issubclass(type(value), executable):
            component = getattr(value, "component", None)
            if component is not None and component._graph is plan.graph:
                if isinstance(value, _container._RegistrationStep) and isinstance(
                    value.registration, legacy._Registration
                ):
                    source = value.registration
                    reduced = registrations.get(id(source))
                    if reduced is None:
                        reduced = _RuntimeRegistration(
                            source.id,
                            source.service_type,
                            source.implementation,
                            source.activator_class,
                            source.lifespan,
                        )
                        registrations[id(source)] = reduced
                    object.__setattr__(value, "registration", reduced)
                elif isinstance(value, _container._CompiledDecorator):
                    object.__setattr__(value, "source", replace(value.source, definition=None, dependencies={}))
                elif isinstance(value, _container._CompiledPreConfiguration):
                    definition = value.definition
                    reduced_configuration = configurations.get(id(definition))
                    if reduced_configuration is None:
                        reduced_configuration = _RuntimePreConfigurationDefinition(
                            definition.id, definition.configuration_fn, definition.continue_on_failure
                        )
                        configurations[id(definition)] = reduced_configuration
                    value.definition = reduced_configuration
            pending.extend(
                getattr(value, item.name)
                for item in fields(value)
                if not (isinstance(value, _container._ValueStep) and item.name == "value")
            )


def _retain_runtime_graph(plan: _ExecutionPlan, *, include_architecture: bool = False) -> None:
    """Freeze only the successful plan's required runtime records."""
    if plan.graph._reduced:
        return
    architecture = (
        plan.architecture_roots
        if isinstance(plan, _PlanSet) and (include_architecture or plan._blueprint is not None)
        else ()
    )
    pending: list[Any] = [plan.roots, plan.provider_roots, plan.managed_provider_roots, plan.warmup_steps, architecture]
    seen_objects: set[int] = set()
    seeds: list[int] = []
    executable = (
        _RootPlan,
        _container._Step,
        _container._CompiledDependency,
        _container._CompiledDecorator,
        _container._CompiledPreConfiguration,
        _container._CompiledResolutionRequest,
    )
    while pending:
        value = pending.pop()
        identity = id(value)
        if identity in seen_objects:
            continue
        seen_objects.add(identity)
        if type(value) is Component:
            if value._graph is plan.graph:
                seeds.append(value.occurrence_id)
        elif type(value) in (tuple, list):
            pending.extend(value)
        elif type(value) in (dict, types.MappingProxyType):
            pending.extend(value.values())
        elif issubclass(type(value), executable):
            pending.extend(
                getattr(value, item.name)
                for item in fields(value)
                if not (isinstance(value, _container._ValueStep) and item.name == "value")
            )

    # This identity index is no longer needed once all component seeds are known.
    seen_objects.clear()

    # Filters may inspect ancestors and siblings as well as descendants. Follow
    # every captured relationship, including provider projections' physical
    # sources and their contextual parent. No callback or application value is
    # evaluated by this pass.
    live: set[int] = set()
    seen_occurrences: set[int] = set()
    while seeds:
        occurrence = seeds.pop()
        if occurrence in seen_occurrences:
            continue
        seen_occurrences.add(occurrence)
        view = plan.graph.view_source(occurrence)
        if view is None:
            live.add(occurrence)
        else:
            context, source = view
            seeds.extend((source, context.parent))
        record = plan.graph.record(occurrence)
        seeds.extend((*record.dependency_ids, *record.decorator_ids, *record.pre_configuration_ids))
        seeds.extend(
            target for target in (record.parent_id, record.owner_id, record.decorated_id) if target is not None
        )
    # Only physical IDs are needed for freezing; release the traversal index first.
    seen_occurrences.clear()
    if plan.graph._records is None:
        drafts = plan.graph._drafts
        plan.graph._drafts = {occurrence: drafts.pop(occurrence) for occurrence in live}
        live.clear()
        plan.graph.freeze()
    else:
        records = plan.graph._records
        plan.graph._records = {occurrence: records[occurrence] for occurrence in live}
    plan.graph._reduced = not include_architecture


def _project_execution_plan(plan: _ExecutionPlan, *, clone_graph: bool = False) -> _ExecutionPlan:
    """Copy library-owned executable carriers, preserving all opaque application values.

    Only this plan's graph and preconfiguration state are projected. Parent graphs
    and their singleton/preconfiguration steps remain the actual borrowed anchors.
    """
    graph = plan.graph
    if clone_graph:
        graph = _container._ComponentGraph()
        graph._views = list(plan.graph._views)
        if plan.graph._records is None:
            graph._drafts = dict(plan.graph._drafts)
        else:
            graph._records = dict(plan.graph._records)
    memo: dict[int, Any] = {}
    states: dict[int, _PreConfigurationState] = {}
    executable = (
        _RootPlan,
        _container._Step,
        _container._CompiledDependency,
        _container._CompiledDecorator,
        _container._CompiledPreConfiguration,
        _container._CompiledResolutionRequest,
    )

    def project(value: Any) -> Any:
        if isinstance(value, Component):
            return Component(graph, value.occurrence_id) if value._graph is plan.graph else value
        if (
            isinstance(value, (_container._RegistrationStep, _container._CompiledPreConfiguration))
            and value.component._graph is not plan.graph
        ):
            return value
        identity = id(value)
        if identity in memo:
            return memo[identity]
        if isinstance(value, executable):
            result = replace(value)
            memo[identity] = result
            for item in fields(value):
                if item.name not in {
                    "component",
                    "step",
                    "target",
                    "dependencies",
                    "pre_configurations",
                    "decorators",
                    "members",
                    "resolution_requests",
                    "state",
                }:
                    continue
                original = getattr(value, item.name)
                if isinstance(value, _container._CompiledPreConfiguration) and item.name == "state":
                    replacement = states.get(id(original))
                    if replacement is None:
                        replacement = states[id(original)] = _PreConfigurationState()
                else:
                    replacement = project(original)
                object.__setattr__(result, item.name, replacement)
            return result
        if type(value) is tuple:
            result = tuple(project(item) for item in value)
            memo[identity] = result
            return result
        if type(value) in (dict, types.MappingProxyType):
            result = {key: project(item) for key, item in value.items()}
            memo[identity] = result
            return result
        return value

    values: dict[str, Any] = {item.name: getattr(plan, item.name) for item in fields(_ExecutionPlan)}
    values["graph"] = graph
    for name in (
        "roots",
        "default_roots",
        "default_root_groups",
        "provider_roots",
        "managed_provider_roots",
        "warmup_steps",
    ):
        values[name] = project(values[name])
    values["required_container_slots"] = _required_container_slots(plan)
    projected = _ExecutionPlan(**values)
    if clone_graph:
        _retain_runtime_graph(projected)
    _release_execution_composition(projected)
    if not projected.selected_registrations:
        projected = replace(projected, selected_registrations=_selected_registration_catalogue(projected))
    return projected


def _required_container_slots(plan: _ExecutionPlan) -> tuple[_SlotInput, ...]:
    if not any(slot.scope == "container" for slot in plan.slot_inputs):
        return ()
    required: dict[tuple[Any, ...], _SlotInput] = {}
    managed_types = (_container.ResolutionContext, legacy.CurrentGraph)
    task_types = (*managed_types, _container.Scope, legacy.Scope, legacy.Resolver, legacy.ScopeCreator)
    pending: list[tuple[Any, tuple[type, ...]]] = [(plan.roots, ()), (plan.provider_roots, ()), (plan.warmup_steps, ())]
    seen: set[tuple[int, tuple[type, ...]]] = set()
    carriers = (
        _RootPlan,
        _container._Step,
        _container._CompiledDependency,
        _container._CompiledDecorator,
        _container._CompiledPreConfiguration,
        _container._CompiledResolutionRequest,
    )
    while pending:
        value, lookup_types = pending.pop()
        identity = (id(value), lookup_types)
        if identity in seen:
            continue
        seen.add(identity)
        if isinstance(value, _container._ProvidedStep):
            if value.slot.scope == "container":
                required.setdefault(value.slot.key, value.slot)
        elif isinstance(value, _container._ManagedProviderStep):
            pending.append((value.target, managed_types))
        elif isinstance(value, _container._PerCallStep):
            pending.append((value.target, task_types if value.task_per_call else ()))
        elif type(value) in (tuple, list):
            pending.extend((item, lookup_types) for item in value)
        elif type(value) in (dict, types.MappingProxyType):
            pending.extend((item, lookup_types) for item in value.values())
        elif isinstance(value, carriers) and not isinstance(value, _container._ValueStep):
            if isinstance(value, _container._ScopeStep) and value.requested_type in lookup_types:
                # Dynamic lookups can activate already-compiled roots
                # through these adapters. Unreachable conservative adapters,
                # including architecture-only private roots, are not inputs.
                pending.append((plan.managed_provider_roots, lookup_types))
            pending.extend((getattr(value, item.name), lookup_types) for item in fields(value))
    return tuple(sorted(required.values(), key=lambda slot: slot.description))


def _finalize_execution(plan: _ExecutionPlan) -> _ExecutionPlan:
    selected = _selected_registration_catalogue(plan)
    _retain_runtime_graph(plan)
    _release_execution_composition(plan)
    return replace(plan, selected_registrations=selected, required_container_slots=_required_container_slots(plan))


def _reduce_explanation_metadata(plan: _ExecutionPlan) -> _ExecutionPlan:
    """Release successful-build evidence, retaining all executable relationships.

    Run once, after validation, warmup planning and observation. Only the new
    plan's primary graph is changed; inherited execution graphs belong to their
    ancestors. Application-owned callback snapshots are outside this ownership.
    """
    if not isinstance(plan, _PlanSet) or plan.explain_metadata:
        return plan
    architecture = plan.architecture_roots if isinstance(plan, _PlanSet) and plan._blueprint is not None else ()
    _retain_runtime_graph(plan)
    _release_execution_composition(plan)

    graph = plan.compiled_graph
    if graph is not None:
        # Includes escaped boundary-local and pre-warmup views of this build.
        graph._inspection_lifetime.expire()
    empty = types.MappingProxyType({})
    blueprint = plan._blueprint
    # Overlays start from layers and re-expand templates. The completed
    # expansion's source-inspection graphs and generated decorator candidates
    # are not composition inputs for that next build.
    if blueprint is not None:
        blueprint = replace(blueprint, template_selections=(), generated_decorators=())
    return replace(
        plan,
        _blueprint=blueprint,
        compiled_graph=None,
        build_report=None,
        compiler_issues=(),
        root_candidates=empty,
        area_root_candidates=empty,
        occurrence_explanations=empty,
        occurrence_origins=empty,
        occurrence_layers=empty,
        decorator_explanations=empty,
        parameter_explanations=empty,
        generic_explanations=empty,
        census_sources=empty,
        census_definitions=(),
        census_ids=empty,
        validation_rules=(),
        architecture_roots=architecture,
        fallback_ids=plan.fallback_ids if blueprint is not None else frozenset(),
    )


def _iter_registration_steps(step: _container._Step) -> Iterable[_container._RegistrationStep]:
    if isinstance(step, _container._ObservedCallSiteStep):
        yield from _iter_registration_steps(step.target)
        return
    if isinstance(step, _container._PerCallStep):
        yield from _iter_registration_steps(step.target)
        return
    if isinstance(step, _container._RegistrationStep):
        yield step
        for dependency in step.dependencies:
            yield from _iter_registration_steps(dependency.step)
        for configuration in step.pre_configurations:
            for dependency in configuration.dependencies:
                yield from _iter_registration_steps(dependency.step)
        for decorator in step.decorators:
            for dependency in decorator.dependencies:
                yield from _iter_registration_steps(dependency.step)
        return
    if isinstance(step, _container._CollectionStep):
        for member in step.members:
            yield from _iter_registration_steps(member)
        return
    if isinstance(step, _container._ProviderStep):
        yield from _iter_registration_steps(step.target)


def _anchored_singletons(
    plan: _ExecutionPlan,
) -> dict[tuple[str, tuple[Any, ...]], _container._RegistrationStep]:
    anchored: dict[tuple[str, tuple[Any, ...]], _container._RegistrationStep] = {}
    all_plans = (
        tuple(root for _, _, root in plan.architecture_roots)
        if isinstance(plan, _PlanSet) and plan.architecture_roots
        else tuple(
            root
            for groups in (plan.roots, plan.provider_roots, plan.managed_provider_roots, plan.warmup_steps)
            for plans in groups.values()
            for root in plans
        )
    )
    for root in all_plans:
        for step in _iter_registration_steps(root.step):
            if step.registration.lifespan == legacy.Lifespan.singleton:
                anchored.setdefault(
                    (step.registration.id, _container._runtime_type_key(step.source_service_type)),
                    step,
                )
    return anchored


def _anchored_pre_configurations(plan: _ExecutionPlan) -> dict[str, _container._CompiledPreConfiguration]:
    anchored: dict[str, _container._CompiledPreConfiguration] = {}
    all_plans = (
        tuple(root for _, _, root in plan.architecture_roots)
        if isinstance(plan, _PlanSet) and plan.architecture_roots
        else tuple(
            root
            for groups in (plan.roots, plan.provider_roots, plan.managed_provider_roots, plan.warmup_steps)
            for plans in groups.values()
            for root in plans
        )
    )
    for root in all_plans:
        for step in _iter_registration_steps(root.step):
            for configuration in step.pre_configurations:
                anchored.setdefault(configuration.definition.id, configuration)
    return anchored


def _graph_roots(plan: _PlanSet) -> tuple[GraphRoot, ...]:
    if plan.architecture_roots:
        public = {
            (root.component._graph, root.component.occurrence_id)
            for plans in (plan.roots, plan.provider_roots)
            for group in plans.values()
            for root in group
        }
        return tuple(
            GraphRoot(
                service_type,
                root.component,
                area,
                resolvable=area is None and (root.component._graph, root.component.occurrence_id) in public,
            )
            for area, service_type, root in plan.architecture_roots
        )
    return tuple(
        GraphRoot(service_type, root.component) for service_type, roots in plan.roots.items() for root in roots
    )


def _prune_orphan_registrations(plan: _PlanSet) -> _PlanSet:
    """Drop dependency-only definitions absent from the retained root trees."""

    blueprint = plan.blueprint
    layers = (*blueprint.layers, *(boundary.layer for boundary in blueprint.boundaries))
    if not any("dependency_only" in layer.root_policies.values() for layer in layers):
        return plan
    retained = {
        plan.census_sources.get(component.id, component.id)
        for root in _graph_roots(plan)
        for component in _component_tree(root.component)
    }
    # Explicit boundary contracts retain their selected definitions even when
    # no current root activates them; overlays may consume an exposure later.
    retained.update(
        target.registration_id
        for boundary in plan.blueprint.boundaries
        for target in (*boundary.resolved_exposes, *boundary.resolved_uses)
        if target.registration_id is not None
    )

    def prune_layer(layer: _Layer) -> _Layer:
        orphan_ids = {
            component_id
            for component_id, policy in layer.root_policies.items()
            if policy == "dependency_only" and component_id not in retained
        }
        if not orphan_ids:
            return layer
        registry = _clone_registry(layer.registry)
        registry._registrations = defaultdict(
            deque,
            {
                service: kept
                for service, registrations in registry._registrations.items()
                if (kept := deque(item for item in registrations if item.id not in orphan_ids))
            },
        )

        def without(mapping: Mapping[str, Any]) -> dict[str, Any]:
            return {key: value for key, value in mapping.items() if key not in orphan_ids}

        return replace(
            layer,
            registry=registry,
            registration_when=without(layer.registration_when),
            candidate_when=types.MappingProxyType(without(layer.candidate_when)),
            registration_preferences=types.MappingProxyType(without(layer.registration_preferences)),
            registration_parent_precedence=types.MappingProxyType(without(layer.registration_parent_precedence)),
            registration_policies=types.MappingProxyType(without(layer.registration_policies)),
            root_policies=types.MappingProxyType(without(layer.root_policies)),
            registration_origins=without(layer.registration_origins),
            factory_ids=layer.factory_ids - orphan_ids,
            factory_specializations=without(layer.factory_specializations),
            provider_maps=types.MappingProxyType(without(layer.provider_maps)),
            contributions=types.MappingProxyType(without(layer.contributions)),
            service_groups=without(layer.service_groups),
            pattern_ids=tuple(item for item in layer.pattern_ids if item not in orphan_ids),
            fallback_ids=layer.fallback_ids - orphan_ids,
            instance_implementation_types=types.MappingProxyType(without(layer.instance_implementation_types)),
        )

    return replace(
        plan,
        _blueprint=replace(
            blueprint,
            layers=tuple(prune_layer(layer) for layer in blueprint.layers),
            boundaries=tuple(replace(boundary, layer=prune_layer(boundary.layer)) for boundary in blueprint.boundaries),
        ),
    )


def _component_tree(component: Component) -> Iterable[Component]:
    yield component
    for child in component.dependencies:
        yield from _component_tree(child)
    for configuration in component.pre_configurations:
        yield from _component_tree(configuration)
    for decorator in component.decorators:
        yield from _component_tree(decorator)


def _selected_registration_catalogue(plan: _ExecutionPlan) -> tuple[RegistrationInfo, ...]:
    """Capture selected metadata without retaining occurrences or compiling discovery roots."""
    roots = (
        root.component
        for groups in (plan.roots, plan.provider_roots, plan.managed_provider_roots, plan.warmup_steps)
        for plans in groups.values()
        for root in plans
    )
    visited: dict[_ComponentGraph, set[int]] = {}
    selected: dict[tuple[str, tuple[Any, ...]], RegistrationInfo] = {}
    pending = list(reversed(tuple(roots)))
    while pending:
        component = pending.pop()
        graph = component._graph
        occurrence = component.occurrence_id
        # Provider views change parents, not the selected subtree or registration
        # metadata. Traverse their source once instead of expanding every view.
        while (view := graph.view_source(occurrence)) is not None:
            occurrence = view[1]
        occurrences = visited.get(graph)
        if occurrences is None:
            occurrences = visited[graph] = set()
        if occurrence in occurrences:
            continue
        occurrences.add(occurrence)
        component = Component(graph, occurrence)
        pending.extend(reversed((*component.dependencies, *component.pre_configurations, *component.decorators)))
        if component.kind not in (ComponentKind.registration, ComponentKind.decorator):
            continue
        registration_key = (component.id, _container._runtime_type_key(component.service_type))
        if registration_key in selected:
            continue
        implementation = component.implementation
        if constructor_type(implementation) is None:
            if component.activation is ComponentActivation.instance:
                implementation = component.implementation_type
            else:
                try:
                    implementation = _container._factory_result_annotation(implementation)
                except MemoryError:
                    raise
                except Exception:
                    # Discovery is optional static evidence, not additional
                    # activation validation. Uninspectable factories remain valid.
                    implementation = None
                if constructor_type(implementation) is None:
                    implementation = None
        selected[registration_key] = RegistrationInfo(
            id=component.id,
            service_type=component.service_type,
            implementation_type=implementation,
            name=component.name,
            tags=component.tags,
        )
    return tuple(selected.values())
