"""Build-time composition and graph-free runtime for Clean IoC."""

from __future__ import annotations

import abc
import ast
import asyncio
import concurrent.futures
import copy as copy
import importlib
import inspect
import logging
import pkgutil
import re as re
import threading
import types
import typing
import weakref
from collections import defaultdict
from collections import deque as deque
from collections.abc import (
    AsyncGenerator,
    AsyncIterator,
    Callable,
    Generator,
    Hashable,
    Iterable,
    Iterator,
    Mapping,
)
from collections.abc import Sequence as Sequence
from contextvars import ContextVar
from dataclasses import dataclass, field, fields, replace
from functools import partial
from functools import wraps as wraps
from typing import Any, TypeVar, cast, get_args, get_origin, overload
from uuid import UUID, uuid4, uuid5

from typetoolbox.generics import GenericTypeMap, get_generic_mapping
from typing_extensions import NoDefault, TypeAliasType, TypeForm
from typing_extensions import Protocol as ExtensionsProtocol
from typing_extensions import Self as ExtensionsSelf

from . import _legacy as legacy
from . import _plans
from . import registration_patterns as patterns
from ._blueprint import (
    _Blueprint,
    _BoundaryBlueprint,
    _CapturedComposition,
    _clone_registry,
    _collection_request,
    _DecoratorDefinition,
    _EntryPoint,
    _Layer,
    _PreConfigurationDefinition,
    _PreConfigurationState,
    _ProviderMapDefinition,
    _SlotDefinition,
    _SlotInput,
    _ValidationRuleDefinition,
)
from ._blueprint import (
    _CapturedDependency as _CapturedDependency,
)
from ._blueprint import (
    _CapturedLayer as _CapturedLayer,
)
from ._blueprint import (
    _CapturedRegistration as _CapturedRegistration,
)
from ._blueprint import (
    _PreConfigurationOutcome as _PreConfigurationOutcome,
)
from ._decorator_templates import (
    DecoratorTemplate,
    RegistrationInfo,
    _DecoratorTemplateDefinition,
    _TemplateExpansion,
)
from ._decorator_templates import (
    _TemplateSourceSelection as _TemplateSourceSelection,
)
from ._factory_validation import factory_result_compatibility as factory_result_compatibility
from ._legacy_configuration import default_parameter_value_factory as default_parameter_value_factory
from ._origins import _SYNTHETIC_ORIGIN as _SYNTHETIC_ORIGIN
from ._origins import (
    _DeclarationOrigin,
    _Origin,
    _Source,
    _source_evidence,
    _source_reference,
    _synthetic_origin,
)
from ._origins import (
    _origin_evidence as _origin_evidence,
)
from ._origins import _SourceReference as _SourceReference
from ._plans import _anchored_pre_configurations as _anchored_pre_configurations
from ._plans import _anchored_singletons as _anchored_singletons
from ._plans import (
    _ExecutionPlan,
    _GraphExplanationSidecars,
    _PlanSet,
    _RootPlan,
    _RuntimePreConfigurationDefinition,
    _RuntimeRegistration,
)
from ._plans import (
    _ExplanationCloneContext as _ExplanationCloneContext,
)
from ._plans import _iter_registration_steps as _iter_registration_steps
from ._plans import (
    _OccurrenceLayers as _OccurrenceLayers,
)
from ._plans import _release_execution_composition as _release_execution_composition
from ._plans import _retain_runtime_graph as _retain_runtime_graph
from ._plans import _selected_registration_catalogue as _selected_registration_catalogue
from ._registration_templates import (
    RegistrationTemplate,
    _RegistrationTemplateDefinition,
)
from ._service_targets import _select_service_target as _select_service_target
from .arguments import INJECT as INJECT
from .arguments import (
    REMOVE,
    _DerivedArgument,
    _FixedArgument,
    _SelectArgument,
)
from .arguments import ParameterContext as ParameterContext
from .boundaries import BoundaryAlias as BoundaryAlias
from .boundaries import Expose, Use
from .compilation_budget import CompilationBudget, _BudgetState, _BudgetStop
from .compilation_profile import CompilationProfiler
from .compilation_profile import safe_definition as safe_definition
from .component_filters import with_id
from .components import (
    BundleRunScope,
    Component,
    ComponentActivation,
    ComponentBuilder,
    ComponentFilter,
    ComponentKind,
    Lifespan,
    LifespanPolicy,
    RootPolicy,
    RuntimeOwnerKind,
    ScopePolicy,
    _ComponentGraph,
    all_components,
    default_component_filter,
)
from .components import (
    _undecorated_component_view as _undecorated_component_view,
)
from .components import (
    normalize_implementation_type as normalize_implementation_type,
)
from .generic_utils import (
    _bind_typevar_identities,
    _positional_specializations,
    _project_service_type,
    _rebase_positional_alias,
    _rebuild_type,
    _resolve_typevar_identities,
    _same_generic_key,
    _typevar_identities,
    _typevars_in,
    constructor_type,
)
from .generic_utils import resolve_typevar_bindings as _resolve_factory_typevars
from .instrumentation import _TIMED, Instrumentation, ResolutionProfiler
from .preferences import ComponentPreference, _validate_preference
from .provider_maps import ProviderMapGroup
from .providers import AsyncManagedProvider, AsyncProvider, ManagedProvider, Provider
from .selection_census import DefinitionReference
from .sentinels import Undefined, _Undefined
from .service_groups import DerivedServices as DerivedServices
from .service_groups import ServiceGroup
from .tooling import (
    BuildIssue,
    BuildTriage,
    CompilationExplanation,
    CompiledGraph,
    FailureEvidence,
    IssueSeverity,
    PartialGraph,
    PartialState,
    ValidationRule,
    VerificationReport,
    VerificationRuleOutcome,
    VerificationStageOutcome,
    _InspectionLifetime,
    qualified_name,
)
from .tooling import (
    CandidateDecision as CandidateDecision,
)
from .tooling import (
    CompilationAttempt as CompilationAttempt,
)
from .tooling import (
    DecisionOutcome as DecisionOutcome,
)
from .tooling import (
    DefinitionOrigin as DefinitionOrigin,
)
from .tooling import (
    GenericBindingExplanation as GenericBindingExplanation,
)
from .tooling import (
    GraphRoot as GraphRoot,
)
from .tooling import (
    ParameterExplanation as ParameterExplanation,
)
from .tooling import PartialEdge as PartialEdge
from .tooling import PartialNode as PartialNode
from .tooling import PreferenceStageDecision as PreferenceStageDecision
from .tooling import SourceLocation as SourceLocation
from .tooling import (
    TemplateDecision as TemplateDecision,
)
from .tooling import (
    TemplateSourceDecision as TemplateSourceDecision,
)
from .tooling import (
    ValidationContext as ValidationContext,
)
from .tooling import (
    _CandidateRecord as _CandidateRecord,
)
from .tooling import (
    _RemappedDecoratorExplanation as _RemappedDecoratorExplanation,
)
from .type_aliases import TypeAliasNormalizationError, is_new_type, normalize_type_alias
from .type_aliases import alias_label as alias_label
from .warmup import WarmupPlan, WarmupPlanInfo, WarmupReport, WarmupResult, WarmupTargetInfo
from .warmup import WarmupTarget as WarmupTarget

TService = TypeVar("TService")
K = TypeVar("K")

logger = logging.getLogger(__name__)

_EMPTY_BUILD_ARGS: Mapping[str, Any] = types.MappingProxyType({})
_EXPANDING_TEMPLATE_OWNERS: ContextVar[frozenset[str]] = ContextVar("template_expansion_owners", default=frozenset())
_BUILD_INSPECTION_LIFETIME: ContextVar[_InspectionLifetime | None] = ContextVar(
    "build_inspection_lifetime", default=None
)


def _composition_type(value: Any) -> Any:
    """Canonicalize an available alias while retaining unresolved declarations for build."""

    try:
        return normalize_type_alias(value)
    except TypeAliasNormalizationError:
        return value


def _group_type_has_unresolved(annotation: Any) -> bool:
    if isinstance(annotation, TypeVar) or annotation is Any:
        return True
    if isinstance(annotation, (list, tuple)):
        return any(_group_type_has_unresolved(item) for item in annotation)
    return any(_group_type_has_unresolved(item) for item in get_args(annotation))


def _known_group_type_conflict(projected: Any, contract: Any) -> bool:
    """Reject concrete conflicts while leaving TypeVar constraints for M03."""
    if isinstance(projected, TypeVar) or isinstance(contract, TypeVar) or projected is Any or contract is Any:
        return False
    if projected == contract:
        return False
    if isinstance(projected, (list, tuple)) or isinstance(contract, (list, tuple)):
        if type(projected) is not type(contract) or len(projected) != len(contract):
            return True
        return any(_known_group_type_conflict(actual, required) for actual, required in zip(projected, contract))
    projected_origin, contract_origin = get_origin(projected), get_origin(contract)
    union_origins = (typing.Union, types.UnionType)
    if projected_origin in union_origins or contract_origin in union_origins:
        if _group_type_has_unresolved(projected) or _group_type_has_unresolved(contract):
            projected_members = get_args(projected) if projected_origin in union_origins else (projected,)
            contract_members = get_args(contract) if contract_origin in union_origins else (contract,)
            return any(
                all(_known_group_type_conflict(member, candidate) for candidate in contract_members)
                for member in projected_members
            ) or any(
                all(_known_group_type_conflict(candidate, member) for candidate in projected_members)
                for member in contract_members
            )
    if contract_origin is None:
        return (projected_origin or projected) != contract
    if projected_origin != contract_origin:
        return True
    projected_args, contract_args = get_args(projected), get_args(contract)
    if not contract_args:
        return False if contract_origin is not None else projected != contract
    if len(projected_args) != len(contract_args):
        return True
    return any(_known_group_type_conflict(actual, required) for actual, required in zip(projected_args, contract_args))


def _validate_service_groups(service_type: Any, groups: Iterable[ServiceGroup]) -> None:
    for group in groups:
        contract = _composition_type(group.service_type)
        if isinstance(contract, TypeAliasType):
            # An unresolved forward alias is checked after build-time normalization.
            continue
        try:
            projected = _project_service_type(service_type, contract)
        except TypeAliasNormalizationError:
            continue
        except ValueError as error:
            raise TypeError(
                f"Registration service {qualified_name(service_type)} has conflicting projections for "
                f"service group {group.name!r} targeting {qualified_name(contract)}"
            ) from error
        if projected is None or _known_group_type_conflict(projected, contract):
            raise TypeError(
                f"Registration service {qualified_name(service_type)} is incompatible with "
                f"service group {group.name!r} targeting {qualified_name(contract)}"
            )


def _materialize_service_groups(groups: Iterable[ServiceGroup]) -> frozenset[ServiceGroup]:
    unique: dict[ServiceGroup, None] = {}
    for group in groups:
        if not isinstance(group, ServiceGroup):
            raise TypeError("groups must contain ServiceGroup instances")
        unique[group] = None
    return frozenset(unique)


def _filter_description(filter: ComponentFilter) -> str:
    description = getattr(filter, "__clean_ioc_description__", None)
    if isinstance(description, str) and description:
        return description
    name = getattr(filter, "__qualname__", None) or getattr(filter, "__name__", None)
    if not isinstance(name, str) or name == "<lambda>":
        return "<anonymous-filter>"
    module = getattr(filter, "__module__", None)
    return name if module in (None, "builtins") else f"{module}.{name}"


_LEGACY_LIFESPANS: dict[Lifespan, legacy.Lifespan] = {
    "transient": legacy.Lifespan.transient,
    "per_resolution": legacy.Lifespan.per_resolution,
    "scoped": legacy.Lifespan.scoped,
    "singleton": legacy.Lifespan.singleton,
}


def _legacy_lifespan(lifespan: Lifespan) -> legacy.Lifespan:
    try:
        return _LEGACY_LIFESPANS[lifespan]
    except (KeyError, TypeError) as error:
        allowed = ", ".join(repr(value) for value in _LEGACY_LIFESPANS)
        raise ValueError(f"lifespan must be one of {allowed}; got {lifespan!r}") from error


def _component_lifespan(lifespan: legacy.Lifespan) -> Lifespan:
    return lifespan.name


def _component_policy(lifespan: LifespanPolicy, scope: ScopePolicy) -> legacy.Lifespan:
    if scope not in ("current", "per_call", "task_per_call"):
        raise ValueError(f"scope must be 'current', 'per_call' or 'task_per_call'; got {scope!r}")
    if lifespan == "auto":
        return legacy.Lifespan.scoped if scope != "current" else legacy.Lifespan.per_resolution
    concrete = _legacy_lifespan(lifespan)
    if scope != "current" and concrete is not legacy.Lifespan.scoped:
        raise ValueError(f"scope={scope!r} requires lifespan='auto' or 'scoped'")
    return concrete


def _normalize_build_args(build_args: Mapping[str, Any] | None) -> Mapping[str, Any]:
    if build_args is None:
        return _EMPTY_BUILD_ARGS
    if not isinstance(build_args, Mapping):
        raise TypeError("build_args must be a mapping with string keys")
    values = dict(build_args)
    invalid_keys = [key for key in values if not isinstance(key, str)]
    if invalid_keys:
        rendered = ", ".join(repr(key) for key in invalid_keys)
        raise TypeError(f"build_args keys must be strings; got {rendered}")
    if not values:
        return _EMPTY_BUILD_ARGS
    return types.MappingProxyType(values)


def _merge_build_args(
    inherited: Mapping[str, Any],
    overrides: Mapping[str, Any] | None,
) -> Mapping[str, Any]:
    normalized = _normalize_build_args(overrides)
    if not normalized:
        return inherited
    values = dict(inherited)
    values.update(normalized)
    return types.MappingProxyType(values)


def _arguments_to_dependency_config(
    arguments: Mapping[str, Any] | None,
    *,
    allow_remove: bool = False,
) -> legacy.DependencyConfig:
    """Adapt V2 argument policies to the private signature parser."""

    configured: legacy.DependencyConfig = {}
    for name, argument in (arguments or {}).items():
        if argument is REMOVE:
            if not allow_remove:
                raise ValueError("REMOVE is only valid when patching arguments")
            configured[name] = legacy.RemoveDependencySetting
        elif isinstance(argument, _SelectArgument):
            configured[name] = legacy.DependencySettings(
                value_factory=cast(Any, argument),
                filter=argument.filter,
            )
        elif isinstance(argument, _DerivedArgument):
            configured[name] = legacy.DependencySettings(value_factory=cast(Any, argument))
        else:
            configured[name] = legacy.DependencySettings(value_factory=cast(Any, _FixedArgument(argument)))
    return configured


def _validate_dependency_names(
    implementation: Any,
    dependencies: Mapping[str, legacy.Dependency],
) -> None:
    """Reject configured names that activation cannot pass to the callable."""

    if not dependencies:
        return
    try:
        parameters = inspect.signature(constructor_type(implementation) or implementation).parameters
    except (TypeError, ValueError):
        return
    if any(parameter.kind is inspect.Parameter.VAR_KEYWORD for parameter in parameters.values()):
        return
    unknown = sorted(set(dependencies) - set(parameters))
    if unknown:
        names = ", ".join(repr(name) for name in unknown)
        raise ContainerBuildError(
            f"{qualified_name(implementation)} has no argument named {names}",
            code="invalid-argument",
        )


@dataclass(slots=True)
class _AnalysisState:
    issues: list[BuildIssue] = field(default_factory=list)
    rule_outcomes: list[VerificationRuleOutcome] = field(default_factory=list)
    evidence: dict[int, FailureEvidence | None] = field(default_factory=dict)
    unknown_checks: list[str] = field(default_factory=list)
    failed_checks: list[str] = field(default_factory=list)
    definitions: tuple[_ValidationRuleDefinition, ...] = ()
    graph: CompiledGraph | None = None
    plan: _ExecutionPlan | None = None
    composition: Composition | None = None


_ANALYSIS_STATE: ContextVar[_AnalysisState | None] = ContextVar("clean_ioc_analysis", default=None)


def _analysis_active() -> bool:
    return _ANALYSIS_STATE.get() is not None


class BuilderAlreadyBuiltError(RuntimeError):
    pass


class ContainerBuildError(RuntimeError):
    """Raised when a component plan cannot be compiled."""

    def __init__(
        self,
        message: str | None = None,
        *,
        report: VerificationReport | None = None,
        code: str | None = None,
        path: tuple[str, ...] = (),
        explanations: tuple[CompilationExplanation, ...] = (),
        compiled_graph: CompiledGraph | None = None,
        partial_graph: PartialGraph | None = None,
        evidence: tuple[FailureEvidence | None, ...] = (),
        entry_points: tuple[tuple[str | None, str], ...] | None = None,
        issue_boundaries: tuple[str | None, ...] | None = None,
        census_definitions: tuple[DefinitionReference, ...] = (),
        census_ids: Mapping[str, str] = types.MappingProxyType({}),
        census_sources: Mapping[str, str] = types.MappingProxyType({}),
        census_attempts: tuple[tuple[str, str, PartialState, str | None], ...] = (),
        diagnostics_enabled: bool = True,
    ):
        self._inspection_lifetime = _BUILD_INSPECTION_LIFETIME.get()
        self.diagnostics_enabled = diagnostics_enabled
        self.code = code
        self.path = path
        self.explanations = explanations or (() if report is None else report._explanations)
        self.compiled_graph = (
            compiled_graph if compiled_graph is not None else (None if report is None else report._graph)
        )
        self.partial_graph = partial_graph
        self.evidence = evidence or (() if report is None else report._evidence)
        self.report = (
            None
            if report is None
            else replace(report, _graph=self.compiled_graph, _explanations=self.explanations, _evidence=self.evidence)
        )
        self.entry_points = entry_points
        self.issue_boundaries = issue_boundaries
        self._census_definitions = census_definitions
        self._census_ids = census_ids
        self._census_sources = census_sources
        self._census_attempts = census_attempts
        super().__init__(message or (report.to_text() if report is not None else "Container build failed"))

    def to_sarif(self, *, indent: int | None = 2) -> str:
        """Render captured build findings and source evidence as SARIF."""

        report = self.report or VerificationReport(
            (BuildIssue(self.code or "compile-error", IssueSeverity.error, "Compilation failed.", path=self.path),)
        )
        return report.to_sarif(
            graph=self.compiled_graph,
            explanations=self.explanations,
            evidence=self.evidence,
            indent=indent,
        )

    def triage_report(self) -> BuildTriage:
        """Summarize captured failures without retrying compilation."""
        report = self.report or VerificationReport(
            (
                BuildIssue(
                    self.code or "compile-error",
                    IssueSeverity.error,
                    "Compilation failed.",
                    path=self.path,
                ),
            )
        )
        facts = list(self.evidence)
        if self.partial_graph is not None and self.partial_graph.inconsistent_retries and self.partial_graph.attempts:
            primary = self.partial_graph.attempts[0]
            if any(
                (attempt.boundary, attempt.root) == (primary.boundary, primary.root)
                and (
                    attempt.succeeded
                    or (attempt.issue_code, attempt.witness_path) != (primary.issue_code, primary.witness_path)
                )
                for attempt in self.partial_graph.attempts[1:]
            ):
                for index, issue in enumerate(report.issues[: len(facts)]):
                    fact = facts[index]
                    if (fact is not None and (fact.boundary, issue.root) == (primary.boundary, primary.root)) or (
                        issue.root is None and fact is not None and fact.attempt_ref == "attempt:1"
                    ):
                        facts[index] = None
        return BuildTriage.from_report(
            report,
            evidence=facts,
            partial_graph=self.partial_graph,
            entry_points=self.entry_points,
            issue_boundaries=self.issue_boundaries,
        )

    def selection_census(self):
        """Return a lower-bound census of the recorded failed-build attempt."""

        from .selection_census import failed_selection_census

        if not self.diagnostics_enabled:
            raise ValueError("diagnostics-disabled: use verify() to inspect captured compiler evidence")
        return failed_selection_census(self)


def _budget_build_error(
    stop: _BudgetStop,
    state: _BudgetState | None,
    blueprint: _Blueprint | None,
    diagnostics: bool,
) -> ContainerBuildError:
    fact = stop.fact
    message = (
        f"Compilation budget {fact.kind} exhausted in {fact.phase}: "
        f"maximum {fact.maximum}, admitted {fact.admitted}, refused next {fact.attempted}. "
        "Further compilation and diagnostic recovery were omitted."
    )
    issue = BuildIssue(
        "compilation-budget-exceeded",
        IssueSeverity.error,
        message,
        root=stop.path[0] if stop.path else None,
        path=stop.path,
        budget=fact,
    )
    origin = stop.origin
    evidence = FailureEvidence(
        "budget",
        issue.root or "composition",
        fact.kind,
        boundary=None if origin is None else origin.boundary,
        layer=None if origin is None else origin.layer,
        source_location=_source_evidence(None if origin is None else origin.location),
        witness=stop.path,
        identity=(fact.kind, fact.maximum, fact.phase),
    )
    issues = list(stop.issues)
    facts = list(stop.evidence)
    if state is not None:
        for finding in (*state.preparation_findings, *state.findings):
            if finding not in issues:
                issues.append(finding)
                facts.append(state.finding_evidence.get(id(finding)))
    attempts = list(stop.attempts)
    if stop.original is not None:
        original = stop.original
        if isinstance(original, ContainerBuildError) and original.report is not None:
            originals = original.report.issues
            original_facts = original.evidence
        else:
            path = original.path if isinstance(original, ContainerBuildError) else ()
            originals = (
                BuildIssue(
                    _build_error_code(original),
                    IssueSeverity.error,
                    _safe_error_message(original),
                    root=path[0] if path else None,
                    path=path,
                ),
            )
            original_facts = original.evidence if isinstance(original, ContainerBuildError) else ()
        for index, finding in reversed(tuple(enumerate(originals))):
            if finding not in issues:
                issues.insert(0, finding)
                facts.insert(0, original_facts[index] if index < len(original_facts) else None)
        if diagnostics and state is not None and state.primary is not None:
            attempts.insert(0, state.primary.partial_attempt(original))
    elif diagnostics and stop.compiler is not None:
        # Convert only the compiler-owned signal; no callback is replayed.
        attempts.append(stop.compiler.partial_attempt(ContainerBuildError(message, code=issue.code, path=stop.path)))
    issues = [
        replace(finding, message="A validation rule failed before compilation was stopped by its budget.")
        if state is not None and id(finding) in state.callback_errors
        else finding
        for finding in issues
    ]
    issues.append(issue)
    facts.append(evidence)
    started = 0 if state is None else state.usage["diagnostic_attempts"]
    total_roots = stop.total_roots
    if blueprint is not None and not total_roots:
        total_roots = sum(
            not bool(getattr(key, "__parameters__", ()))
            for keys in (
                blueprint.root_service_types(),
                *(blueprint.service_types(b.name) for b in blueprint.boundaries),
            )
            for key in keys
        )
    primary_count = 1 if state is not None and state.primary is not None else 0
    partial = (
        None
        if not diagnostics
        else PartialGraph(
            tuple(attempts),
            truncated=True,
            total_attempts=primary_count + started if state is None else state.compilation_attempts,
            retained_attempts=len(attempts),
            omitted_attempts=max(
                0, (primary_count + started if state is None else state.compilation_attempts) - len(attempts)
            ),
            total_roots=total_roots,
            retained_roots=min(started, len(stop.attempts)),
            omitted_roots=max(0, total_roots - min(started, len(stop.attempts))),
        )
    )
    return ContainerBuildError(
        report=VerificationReport(tuple(issues), checked_roots=started),
        code=issue.code,
        path=stop.path,
        partial_graph=partial,
        diagnostics_enabled=diagnostics,
        evidence=tuple(facts),
        entry_points=None if blueprint is None else _declared_entry_point_labels(blueprint),
        explanations=(
            () if not diagnostics or state is None or state.primary is None else tuple(state.primary.decision_history)
        ),
    )


def _budget_callback(
    callback: Any,
    state: _BudgetState,
    phase: str,
    origin: _Origin | None = None,
    *,
    path: tuple[str, ...] = (),
):
    """Compile-only callback adapter. Runtime call sites retain their original callbacks."""

    def invoke(*args: Any, **kwargs: Any):
        state.admit("preparation_operations", phase, origin=origin, path=path)
        result = callback(*args, **kwargs)
        state.check()
        return result

    if _analysis_active():
        setattr(invoke, "__clean_ioc_description__", _filter_description(callback))
    return invoke


class _TemplateExpansionReentryError(ContainerBuildError):
    """Compiler-owned callback reentry guard with fixed diagnostic content."""

    def __init__(self) -> None:
        super().__init__("Template expansion cannot reenter its composition", code="template-expansion-reentry")


class _RegistrationTemplateSourceGraphError(ContainerBuildError):
    def __init__(self, path: tuple[str, ...]) -> None:
        super().__init__(
            "A registration-template source_filter requested a dependency graph that cannot compile before expansion; "
            "select sources by registration metadata and put contextual dependency conditions "
            "in RegistrationTemplate.when",
            code="registration-template-source-graph",
            path=path,
        )


class CannotResolveError(LookupError):
    """Raised when no compiled root matches a resolution request."""

    def __init__(self, service_type: Any):
        self.service_type = service_type
        super().__init__(f"No compiled component matches {service_type!r}")


class UndeclaredScopeSlotError(ContainerBuildError):
    pass


class ScopeProvisionError(RuntimeError):
    pass


class ScopeClosedError(RuntimeError):
    """Raised when an operation targets a scope whose ownership boundary is closed."""


class ProviderScopeClosedError(ScopeClosedError):
    """Raised when a provider is called after its bound scope has closed."""


class ResolutionContext:
    """Resolve an already-compiled component inside the current object graph."""

    __slots__ = ("_context", "_requests")

    def __init__(
        self,
        context: _RuntimeResolutionContext,
        requests: tuple[_CompiledResolutionRequest, ...] = (),
    ) -> None:
        self._context = context
        self._requests = requests

    def _request(self, service_type: Any, filter: ComponentFilter) -> _CompiledResolutionRequest | None:
        for item in self._requests:
            if item.request.service_type == service_type and item.request.filter is filter:
                return item
        canonical_type = normalize_type_alias(service_type)
        if canonical_type is service_type:
            return None
        return next(
            (
                item
                for item in self._requests
                if item.request.service_type == canonical_type and item.request.filter is filter
            ),
            None,
        )

    def resolve(
        self,
        service_type: TypeForm[TService],
        filter: ComponentFilter = default_component_filter,
    ) -> TService:
        self._context.ensure_active()
        request = self._request(service_type, filter)
        if request is not None:
            return cast(TService, request.step.resolve(self._context))
        return cast(TService, self._context.resolve_root(service_type, filter))

    async def resolve_async(
        self,
        service_type: TypeForm[TService],
        filter: ComponentFilter = default_component_filter,
    ) -> TService:
        self._context.ensure_active()
        request = self._request(service_type, filter)
        if request is not None:
            return cast(TService, await request.step.resolve_async(self._context))
        return cast(TService, await self._context.resolve_root_async(service_type, filter))


_RESOLUTION_REQUESTS_ATTRIBUTE = "__clean_ioc_resolution_requests__"
_ACTIVATION_LOCAL_CONTEXT_ATTRIBUTE = "__clean_ioc_activation_local_resolution_context__"


@dataclass(frozen=True, slots=True)
class _ResolutionRequest:
    service_type: Any
    filter: ComponentFilter
    resolve_async: bool


def _provider_map_factory() -> None:
    """Registration marker; the compiler replaces activation with a map step."""

    raise RuntimeError("Provider maps require a compiled activation step")


def _missing_activation_factory() -> Any:
    """Storage marker for a nominal declaration with no supported constructor."""
    raise RuntimeError("The compiler must bind an explicit activation source")


def _validate_parent_precedence(value: int) -> None:
    if isinstance(value, bool) or not isinstance(value, int):
        raise TypeError("parent_precedence must be an integer, excluding bool")


class _DecoratorUnset:
    __slots__ = ()

    def __repr__(self) -> str:
        return "UNCHANGED"


_DECORATOR_UNSET = _DecoratorUnset()
_SCOPE_UNSET = object()
_IMPLEMENTATION_TYPE_UNSET = object()


@dataclass(frozen=True, slots=True, weakref_slot=True, init=False, eq=False, repr=False)
class Composition:
    """External immutable declarations for overlays of a matching live runtime.

    Obtain with ``builder.retain_composition()`` before compilation, or through
    ``analysis.composition``. Pending handles cannot build overlays. Application
    values and callbacks retain their identity; this handle owns no resources.
    """

    _snapshot: _CapturedComposition | None
    _identity: str | None

    def __init__(self) -> None:
        object.__setattr__(self, "_snapshot", None)
        object.__setattr__(self, "_identity", None)

    @property
    def is_ready(self) -> bool:
        return self._snapshot is not None

    def _seal(self, blueprint: _Blueprint, identity: str, build_args: Mapping[str, Any]) -> None:
        if self.is_ready:
            raise RuntimeError("Composition is already sealed")
        snapshot = _CapturedComposition.capture(blueprint, build_args)
        object.__setattr__(self, "_snapshot", snapshot)
        object.__setattr__(self, "_identity", identity)

    def _for_parent(self, parent: Scope) -> _Blueprint:
        parent._ensure_open()
        if self._snapshot is None:
            raise RuntimeError("Composition has no complete emitted composition")
        if self._identity != parent._plan.identity:
            raise ValueError("Composition does not match the parent runtime's owner lineage")
        return self._snapshot.restore()


_NO_TYPEVAR_DEFAULT = object()


def _runtime_type_key(value: Any) -> tuple[Any, ...]:
    """Return a process-stable structural key for a closed runtime type."""

    origin = get_origin(value)
    if origin is not None:
        return ("generic", id(origin), tuple(_runtime_type_key(argument) for argument in get_args(value)))
    if isinstance(value, TypeVar):
        return ("typevar", id(value))
    if isinstance(value, (list, tuple)):
        return ("sequence", type(value).__name__, tuple(_runtime_type_key(item) for item in value))
    if value is None or isinstance(value, (bool, bytes, int, str)):
        return ("literal", type(value).__module__, type(value).__qualname__, repr(value))
    return ("object", id(value))


def _specialized_component_id(component_id: str, service_type: Any) -> str:
    """Derive the same closed-template ID in every compiler in this process."""

    try:
        namespace = UUID(component_id)
    except ValueError:
        namespace = UUID(int=0)
    return str(uuid5(namespace, repr((component_id, _runtime_type_key(service_type)))))


def _unsupported_factory_type_parameters(annotation: Any) -> tuple[str, ...]:
    parameter_types = tuple(
        cast(type, parameter_type)
        for parameter_type in (getattr(typing, "ParamSpec", None), getattr(typing, "TypeVarTuple", None))
        if parameter_type is not None
    )
    found: set[str] = set()

    def visit(value: Any) -> None:
        parameter = value if isinstance(value, parameter_types) else get_origin(value)
        if isinstance(parameter, parameter_types):
            found.add(f"{type(parameter).__name__} {parameter.__name__}")
            return
        if isinstance(value, (list, tuple)):
            for item in value:
                visit(item)
            return
        for item in get_args(value):
            visit(item)

    visit(annotation)
    return tuple(sorted(found))


def _merge_factory_binding(
    bindings: dict[str, Any],
    typevar: TypeVar,
    value: Any,
    *,
    factory: Callable[..., Any],
    service_type: Any,
) -> None:
    value = _resolve_factory_typevars(value, bindings)
    if isinstance(value, TypeVar) and value.__name__ == typevar.__name__:
        return
    name = typevar.__name__
    existing = bindings.get(name, _NO_TYPEVAR_DEFAULT)
    if existing is _NO_TYPEVAR_DEFAULT:
        bindings[name] = value
        return
    existing = _resolve_factory_typevars(existing, bindings, resolving=frozenset({name}))
    if existing != value:
        raise ContainerBuildError(
            f"Conflicting TypeVar {name!r} for factory {qualified_name(factory)} while compiling "
            f"{qualified_name(service_type)}: incompatible resolved bindings"
        )


def _infer_factory_bindings(
    pattern: Any,
    concrete: Any,
    bindings: dict[str, Any],
    typevars: dict[str, TypeVar],
    *,
    factory: Callable[..., Any],
    service_type: Any,
) -> None:
    if isinstance(pattern, TypeVar):
        if pattern.__name__ in typevars:
            _merge_factory_binding(
                bindings,
                pattern,
                concrete,
                factory=factory,
                service_type=service_type,
            )
        return
    pattern_origin = get_origin(pattern)
    concrete_origin = get_origin(concrete)
    pattern_arguments = get_args(pattern)
    concrete_arguments = get_args(concrete)
    if pattern_origin is None or concrete_origin is None or pattern_origin != concrete_origin:
        return
    if len(pattern_arguments) != len(concrete_arguments):
        return
    for pattern_argument, concrete_argument in zip(pattern_arguments, concrete_arguments, strict=True):
        _infer_factory_bindings(
            pattern_argument,
            concrete_argument,
            bindings,
            typevars,
            factory=factory,
            service_type=service_type,
        )


def _factory_result_annotation(factory: Callable[..., Any]) -> Any:
    target = factory
    while isinstance(target, partial):
        target = target.func
    if not inspect.isroutine(target) and constructor_type(target) is None:
        target = target.__call__
    try:
        annotation = typing.get_type_hints(target).get("return", inspect.Signature.empty)
    except (NameError, TypeError):
        annotation = inspect.signature(factory).return_annotation
    if annotation is not inspect.Signature.empty:
        try:
            annotation = normalize_type_alias(annotation)
        except TypeAliasNormalizationError as error:
            if _analysis_active():
                _analysis_issue(ContainerBuildError("Factory result alias could not be verified", code=error.code))
    target = inspect.unwrap(target)
    if inspect.isgeneratorfunction(target) or inspect.isasyncgenfunction(target):
        arguments = get_args(annotation)
        annotation = arguments[0] if arguments else inspect.Signature.empty
    return annotation


def _specialized_factory_dependencies(
    registration: legacy._Registration,
    service_type: Any,
    explicit_specialization: object | None,
    *,
    capture_annotations: bool = True,
) -> tuple[dict[str, legacy.Dependency], tuple[tuple[str, Any, Any], ...], Any]:
    factory = cast(Callable[..., Any], registration.implementation)
    annotations = tuple(dependency.service_type for dependency in registration.dependencies.values())
    unsupported = sorted(
        {item for annotation in annotations for item in _unsupported_factory_type_parameters(annotation)}
    )
    if unsupported:
        raise ContainerBuildError("Unsupported generic factory dependency parameters: " + ", ".join(unsupported))
    typevars = {item.__name__: item for annotation in annotations for item in _typevars_in(annotation)}
    if not typevars and not _analysis_active():
        return registration.dependencies, (), inspect.Signature.empty
    result_annotation = _factory_result_annotation(factory)
    result_typevars = {item.__name__: item for item in _typevars_in(result_annotation)} if _analysis_active() else {}
    if _analysis_active() and _unsupported_factory_type_parameters(result_annotation):
        _analysis_issue(
            ContainerBuildError("Unsupported return-only factory type parameters", code="factory-return-type-unknown")
        )
    bindings: dict[str, Any] = {}
    service_mapping = GenericTypeMap(service_type)
    for name, typevar in typevars.items():
        mapped = service_mapping.get(name, _NO_TYPEVAR_DEFAULT)
        if mapped is not _NO_TYPEVAR_DEFAULT:
            _merge_factory_binding(
                bindings,
                typevar,
                mapped,
                factory=factory,
                service_type=service_type,
            )

    if typevars and result_annotation is not inspect.Signature.empty:
        _infer_factory_bindings(
            result_annotation,
            service_type,
            bindings,
            typevars,
            factory=factory,
            service_type=service_type,
        )

    explicit_mapping: GenericTypeMap | dict[str, Any] = {}
    if explicit_specialization is not None:
        try:
            explicit_mapping = get_generic_mapping(explicit_specialization)
        except (TypeError, ValueError) as error:
            raise ContainerBuildError(
                f"Invalid factory_specialization for factory {qualified_name(factory)}"
            ) from error
        for name, typevar in typevars.items():
            mapped = explicit_mapping.get(name, _NO_TYPEVAR_DEFAULT)
            if mapped is not _NO_TYPEVAR_DEFAULT:
                _merge_factory_binding(
                    bindings,
                    typevar,
                    mapped,
                    factory=factory,
                    service_type=service_type,
                )

    no_default = getattr(typing, "NoDefault", _NO_TYPEVAR_DEFAULT)
    for name, typevar in typevars.items():
        if name in bindings:
            continue
        default = getattr(typevar, "__default__", _NO_TYPEVAR_DEFAULT)
        if default is _NO_TYPEVAR_DEFAULT or default is no_default:
            continue
        _merge_factory_binding(
            bindings,
            typevar,
            _resolve_factory_typevars(default, bindings),
            factory=factory,
            service_type=service_type,
        )

    unresolved = sorted(
        name for name, typevar in typevars.items() if _typevars_in(_resolve_factory_typevars(typevar, bindings))
    )
    if unresolved:
        names = ", ".join(unresolved)
        raise ContainerBuildError(
            f"Unable to resolve TypeVar(s) {names} for factory {qualified_name(factory)} while compiling "
            f"{qualified_name(service_type)}; "
            "register a closed generic service or pass factory_specialization="
        )

    if _analysis_active():
        result_bindings = dict(bindings)
        for name, typevar in result_typevars.items():
            if name in typevars:
                continue
            for mapping in (service_mapping, explicit_mapping):
                mapped = mapping.get(name, _NO_TYPEVAR_DEFAULT)
                if mapped is not _NO_TYPEVAR_DEFAULT:
                    _verify_check(
                        _merge_factory_binding,
                        result_bindings,
                        typevar,
                        mapped,
                        factory=factory,
                        service_type=service_type,
                        code="factory-return-type-binding",
                    )
        _verify_check(
            _infer_factory_bindings,
            result_annotation,
            service_type,
            result_bindings,
            result_typevars,
            factory=factory,
            service_type=service_type,
            code="factory-return-type-binding",
        )
        for name, typevar in result_typevars.items():
            default = getattr(typevar, "__default__", _NO_TYPEVAR_DEFAULT)
            if name not in result_bindings and default is not _NO_TYPEVAR_DEFAULT and default is not no_default:
                _verify_check(
                    _merge_factory_binding,
                    result_bindings,
                    typevar,
                    _resolve_factory_typevars(default, result_bindings),
                    factory=factory,
                    service_type=service_type,
                    code="factory-return-type-binding",
                )
        unresolved_result = [
            name
            for name, variable in result_typevars.items()
            if _typevars_in(_resolve_factory_typevars(variable, result_bindings))
        ]
        if unresolved_result:
            _analysis_issue(
                ContainerBuildError(
                    "Unresolved return-only factory TypeVar(s): " + ", ".join(unresolved_result),
                    code="factory-return-type-unresolved",
                )
            )
        result_annotation = _resolve_factory_typevars(result_annotation, result_bindings)
    if not typevars:
        return registration.dependencies, (), result_annotation
    dependencies: dict[str, legacy.Dependency] = {}
    annotations: list[tuple[str, Any, Any]] = []
    for name, dependency in registration.dependencies.items():
        before = dependency.declared_service_type
        after = _resolve_factory_typevars(dependency.service_type, bindings)
        specialized = legacy.Dependency(
            name=dependency.name,
            parent_implementation=factory,
            service_type=after,
            settings=dependency.settings,
            default_value=dependency.default_value,
        )
        specialized.declared_service_type = _resolve_factory_typevars(dependency.declared_service_type, bindings)
        dependencies[name] = specialized
        if capture_annotations:
            annotations.append((name, before, after))
    return dependencies, tuple(annotations), _resolve_factory_typevars(result_annotation, bindings)


def _specialized_fallback_dependencies(
    registration: legacy._Registration, service_type: Any, *, capture_annotations: bool = True
) -> tuple[dict[str, legacy.Dependency], tuple[tuple[str, Any, Any], ...]]:
    implementation = registration.implementation
    if not getattr(implementation, "__parameters__", ()):
        return registration.dependencies, ()
    source = get_origin(service_type)
    projected = legacy.try_to_map_generic_args_to_specialization(source, implementation)
    if projected is source:
        parameters = getattr(source, "__parameters__", ())
        projected = source[parameters] if parameters else source
    try:
        bindings = patterns.factory_bindings(
            projected, service_type, tuple(d.service_type for d in registration.dependencies.values())
        )
    except patterns.PatternError as error:
        raise ContainerBuildError(str(error), code="invalid-generic-specialization") from error
    dependencies: dict[str, legacy.Dependency] = {}
    annotations: list[tuple[str, Any, Any]] = []
    for name, dependency in registration.dependencies.items():
        after = _resolve_factory_typevars(dependency.service_type, bindings)
        specialized = legacy.Dependency(
            name=name,
            parent_implementation=implementation,
            service_type=after,
            settings=dependency.settings,
            default_value=dependency.default_value,
        )
        specialized.declared_service_type = after
        dependencies[name] = specialized
        if capture_annotations:
            annotations.append((name, dependency.declared_service_type, after))
    return dependencies, tuple(annotations)


def _index_registration(registry: legacy._Registry, registration: legacy._Registration) -> None:
    registry._registrations[registration.service_type].appendleft(registration)
    registry._registrations[cast(type, registration.implementation)].appendleft(registration)


def _create_discovered_registration(
    *,
    service_type: Any,
    implementation_type: type,
    lifespan: legacy.Lifespan,
    name: str | None,
    tags: tuple[legacy.Tag, ...],
) -> legacy._Registration:
    registry = legacy._Registry()
    component_id = registry.register_implementation(
        service_type=service_type,
        implementation=implementation_type,
        lifespan=lifespan,
        name=name,
        dependency_config={},
        tags=tags,
        parent_node_filter=legacy.default_parent_node_filter,
    ).id
    return next(
        registration for registration in registry.get_registrations(service_type) if registration.id == component_id
    )


def _unique_subclasses(base_type: type, filter: Callable[[type], bool]) -> tuple[type, ...]:
    found: list[type] = []
    seen: set[int] = set()
    for subclass in legacy.get_subclasses(base_type, filter=filter):
        identity = id(subclass)
        if identity in seen:
            continue
        seen.add(identity)
        found.append(subclass)
    return tuple(found)


def _module_imports(value: str | Iterable[str]) -> tuple[str, ...]:
    modules = (value,) if isinstance(value, str) else tuple(value)
    if any(not isinstance(module, str) or not module for module in modules):
        raise TypeError("ensure_import_modules must be a module name or an iterable of module names")
    return tuple(dict.fromkeys(modules))


def _ensure_discovery_imports(
    rules: Iterable[_RegistrationDiscovery], budget_state: _BudgetState | None = None
) -> tuple[str, ...]:
    ensured: list[str] = []
    seen: set[str] = set()
    traversed_packages: set[str] = set()

    def ensure(module_name: str, origin: _Origin) -> types.ModuleType:
        if budget_state is not None:
            budget_state.admit("preparation_operations", "discovery imports", origin=origin)
        module = importlib.import_module(module_name)
        if module.__name__ not in seen:
            seen.add(module.__name__)
            ensured.append(module.__name__)
        return module

    for rule in rules:
        for module_name in rule.ensure_import_modules:
            module = ensure(module_name, rule.origin)
            if not rule.include_children or module.__name__ in traversed_packages:
                continue
            traversed_packages.add(module.__name__)
            package_path = getattr(module, "__path__", None)
            if package_path is None:
                continue
            walker = iter(pkgutil.walk_packages(package_path, prefix=f"{module.__name__}."))
            child_names = []
            while True:
                if budget_state is not None:
                    budget_state.admit("preparation_operations", "discovery module enumeration", origin=rule.origin)
                try:
                    module_info = next(walker)
                except StopIteration:
                    break
                child_names.append(module_info.name)
            child_names.sort()
            for child_name in child_names:
                ensure(child_name, rule.origin)
    return tuple(ensured)


@dataclass(slots=True)
class _RegistrationDiscovery:
    base_type: type
    generic: bool
    ensure_import_modules: tuple[str, ...]
    include_children: bool
    lifespan: legacy.Lifespan
    lifespan_policy: LifespanPolicy
    scope_policy: ScopePolicy
    subclass_type_filter: Callable[[type], bool]
    name: str | None
    tags: tuple[legacy.Tag, ...]
    when: ComponentFilter
    parent_precedence: int
    prefer: ComponentPreference | None
    groups: frozenset[ServiceGroup]
    origin: _Origin
    registrations: dict[int, tuple[type, legacy._Registration]] = field(default_factory=dict)

    def _filter(self, subclass: type) -> bool:
        if inspect.isabstract(subclass) or not self.subclass_type_filter(subclass):
            return False
        return not self.generic or not subclass.__name__.startswith("__DecoratedGeneric__")

    def _registration_for(self, subclass: type, service_type: Any) -> legacy._Registration:
        cached = self.registrations.get(id(subclass))
        if cached is not None and cached[0] is subclass:
            return cached[1]
        registration = _create_discovered_registration(
            service_type=service_type,
            implementation_type=subclass,
            lifespan=self.lifespan,
            name=self.name,
            tags=self.tags,
        )
        self.registrations[id(subclass)] = (subclass, registration)
        return registration

    def materialize(
        self,
        registry: legacy._Registry,
        registration_when: dict[str, ComponentFilter],
        registration_preferences: dict[str, ComponentPreference | None],
        registration_parent_precedence: dict[str, int],
        registration_policies: dict[str, tuple[LifespanPolicy, ScopePolicy]],
        registration_origins: dict[str, _Origin],
        service_groups: dict[str, frozenset[ServiceGroup]],
        budget_state: _BudgetState | None = None,
    ) -> None:
        candidates: list[tuple[type, Any]] = []
        filter = (
            self._filter
            if budget_state is None
            else _budget_callback(self._filter, budget_state, "subclass discovery", self.origin)
        )
        for subclass in _unique_subclasses(self.base_type, filter):
            service_type: Any = self.base_type
            if self.generic:
                service_type = legacy.Container._get_target_generic_base(self.base_type, subclass)
                if service_type is None:
                    continue
            candidates.append((subclass, service_type))
        for subclass, service_type in candidates:
            registration = self._registration_for(subclass, service_type)
            _index_registration(registry, registration)
            registration_preferences.setdefault(registration.id, self.prefer)
            registration_parent_precedence.setdefault(registration.id, self.parent_precedence)
            registration_when[registration.id] = self.when
            registration_policies.setdefault(registration.id, (self.lifespan_policy, self.scope_policy))
            service_groups[registration.id] = self.groups
            registration_origins[registration.id] = replace(
                self.origin,
                definition_id=registration.id,
            )

    def find_registration(self, service_type: Any, component_id: str) -> legacy._Registration | None:
        candidates = (item[1] for item in self.registrations.values())
        for registration in candidates:
            if registration.service_type == service_type and registration.id == component_id:
                return registration
        return None


@dataclass(frozen=True, slots=True)
class _CompiledDependency:
    name: str
    step: _Step


class _Step:
    __slots__ = ("__weakref__",)

    sync_supported = True

    def resolve(self, context: _RuntimeResolutionContext) -> Any:
        raise NotImplementedError

    async def resolve_async(self, context: _RuntimeResolutionContext) -> Any:
        raise NotImplementedError


@dataclass(frozen=True, slots=True)
class _CleanupOwnerDescriptor:
    """Private executable owner selected by compilation."""

    kind: RuntimeOwnerKind
    owner_token: str | None = None


_NO_CLEANUP_OWNER = _CleanupOwnerDescriptor(RuntimeOwnerKind.none)
_SCOPE_CLEANUP_OWNER = _CleanupOwnerDescriptor(RuntimeOwnerKind.scope)


@dataclass(frozen=True, slots=True)
class _ActivationContext:
    """Bind one immutable cleanup decision to one user-code activation."""

    runtime: _RuntimeResolutionContext
    cleanup_owner: _CleanupOwnerDescriptor

    def add_finalizer(self, lifespan: legacy.Lifespan, finalizer: Callable[..., Any]) -> None:
        del lifespan
        self.runtime.add_finalizer(self.cleanup_owner, finalizer)


@dataclass(frozen=True, slots=True)
class _CompiledResolutionRequest:
    request: _ResolutionRequest
    step: _Step
    component: Component


_CACHE_MISS = object()
_EMPTY_DEPENDENCIES: dict[str, Any] = {}
_RUNTIME_ID_LOCK = threading.Lock()
_FINALIZER_PROFILE_KEY: ContextVar[tuple[str, str] | None] = ContextVar("clean_ioc_finalizer_profile_key", default=None)
_CALLING_PROFILE_KEY: ContextVar[tuple[int, tuple[str, str]] | None] = ContextVar(
    "clean_ioc_calling_profile_key", default=None
)


@dataclass(frozen=True, slots=True)
class _ValueStep(_Step):
    value: Any

    def resolve(self, context: _RuntimeResolutionContext) -> Any:
        return self.value

    async def resolve_async(self, context: _RuntimeResolutionContext) -> Any:
        return self.value


@dataclass(frozen=True, slots=True)
class _ProvidedStep(_Step):
    slot: _SlotInput

    def resolve(self, context: _RuntimeResolutionContext) -> Any:
        return context.scope._find_provision(self.slot)

    async def resolve_async(self, context: _RuntimeResolutionContext) -> Any:
        return self.resolve(context)


@dataclass(frozen=True, slots=True)
class _ScopeStep(_Step):
    requested_type: Any
    resolution_requests: tuple[_CompiledResolutionRequest, ...] = ()

    def resolve(self, context: _RuntimeResolutionContext) -> Any:
        if self.requested_type is Container:
            return context.scope.container
        if self.requested_type in (ResolutionContext, legacy.CurrentGraph):
            return ResolutionContext(context, self.resolution_requests)
        return context.scope

    async def resolve_async(self, context: _RuntimeResolutionContext) -> Any:
        return self.resolve(context)


@dataclass(frozen=True, slots=True)
class _CollectionStep(_Step):
    collection_type: type
    members: tuple[_Step, ...]
    sync_supported: bool

    def resolve(self, context: _RuntimeResolutionContext) -> Any:
        return self.collection_type(member.resolve(context) for member in self.members)

    async def resolve_async(self, context: _RuntimeResolutionContext) -> Any:
        values = await asyncio.gather(*(member.resolve_async(context) for member in self.members))
        return self.collection_type(values)


async def _managed_collection_values(calls: Iterable[Any]) -> list[Any]:
    # Initial acquisition is sequential. Separate acquisitions remain concurrent.
    # Lazy iteration creates no sibling activation to race failure cleanup, and
    # preserves one resolution cache/activation stack for repeated dependency edges.
    return [await call for call in calls]


class _ManagedCollectionStep(_CollectionStep):
    __slots__ = ()

    async def resolve_async(self, context: _RuntimeResolutionContext) -> Any:
        values = await _managed_collection_values(member.resolve_async(context) for member in self.members)
        return self.collection_type(values)


def _managed_target_step(step: _Step, memo: dict[int, _Step] | None = None) -> _Step:
    """Freeze managed collection failure semantics, including nested dependencies."""
    memo = {} if memo is None else memo
    if id(step) in memo:
        return memo[id(step)]

    def dependency(item: _CompiledDependency) -> _CompiledDependency:
        target = _managed_target_step(item.step, memo)
        return item if target is item.step else replace(item, step=target)

    result = step
    if isinstance(step, _CollectionStep):
        result = _ManagedCollectionStep(
            step.collection_type,
            tuple(_managed_target_step(member, memo) for member in step.members),
            step.sync_supported,
        )
    elif isinstance(step, _RegistrationStep):
        dependencies = tuple(dependency(item) for item in step.dependencies)
        configurations = tuple(
            replace(item, dependencies=tuple(dependency(dep) for dep in item.dependencies))
            for item in step.pre_configurations
        )
        decorators = tuple(
            replace(item, dependencies=tuple(dependency(dep) for dep in item.dependencies)) for item in step.decorators
        )
        if any(left is not right for left, right in zip(dependencies, step.dependencies, strict=True)) or any(
            any(a is not b for a, b in zip(left.dependencies, right.dependencies, strict=True))
            for left, right in zip(
                (*configurations, *decorators), (*step.pre_configurations, *step.decorators), strict=True
            )
        ):
            result = replace(step, dependencies=dependencies, pre_configurations=configurations, decorators=decorators)
    elif isinstance(step, _ScopeStep) and step.resolution_requests:
        result = replace(
            step,
            resolution_requests=tuple(
                replace(item, step=_managed_target_step(item.step, memo)) for item in step.resolution_requests
            ),
        )
    elif isinstance(step, _ProviderStep):
        target = _managed_target_step(step.target, memo)
        if isinstance(step, _ManagedProviderStep):
            result = replace(step, target=target) if target is not step.target else step
        else:
            result = _ContextProviderStep(step.mode, target, step.bound_owner_token, step.sync_supported)
    memo[id(step)] = result
    return result


class _FrozenProvider:
    """Private runtime implementation of :class:`Provider`."""

    __slots__ = ("_scope", "_step")

    def __init__(self, scope: Scope, step: _Step) -> None:
        self._scope = scope
        self._step = step

    def __call__(self) -> Any:
        scope = self._scope
        step = self._step
        try:
            scope._ensure_open()
        except ScopeClosedError as error:
            raise ProviderScopeClosedError("The provider's bound scope is closed") from error
        if not step.sync_supported:
            raise RuntimeError("The provider target requires AsyncProvider")
        if type(step) is _SingletonRegistrationStep:
            owner = scope._owners[step.owner_token]
            if owner._closed:
                owner._ensure_owner_open()
            value = owner._singletons.get(step.registration.id, _CACHE_MISS)
            if value is not _CACHE_MISS:
                return value
        elif type(step) is _ScopedRegistrationStep:
            found, value = scope._find_scoped(step.registration.id)
            if found:
                return value
        context = _RuntimeResolutionContext(scope)
        try:
            return step.resolve(context)
        finally:
            context.finish()


class _FrozenAsyncProvider:
    """Private runtime implementation of :class:`AsyncProvider`."""

    __slots__ = ("_scope", "_step")

    def __init__(self, scope: Scope, step: _Step) -> None:
        self._scope = scope
        self._step = step

    async def __call__(self) -> Any:
        scope = self._scope
        step = self._step
        try:
            scope._ensure_open()
        except ScopeClosedError as error:
            raise ProviderScopeClosedError("The provider's bound scope is closed") from error
        if type(step) is _SingletonRegistrationStep:
            owner = scope._owners[step.owner_token]
            if owner._closed:
                owner._ensure_owner_open()
            value = owner._singletons.get(step.registration.id, _CACHE_MISS)
            if value is not _CACHE_MISS:
                return value
        elif type(step) is _ScopedRegistrationStep:
            found, value = scope._find_scoped(step.registration.id)
            if found:
                return value
        context = _RuntimeResolutionContext(scope)
        try:
            return await step.resolve_async(context)
        finally:
            context.finish()


@dataclass(frozen=True, slots=True)
class _ProviderStep(_Step):
    mode: str
    target: _Step
    bound_owner_token: str | None = None
    sync_supported: bool = True

    def _bound_scope(self, context: _RuntimeResolutionContext) -> Scope:
        if self.bound_owner_token is None:
            return context.scope
        owner = context.scope._owners[self.bound_owner_token]
        if not isinstance(owner, Scope):
            raise RuntimeError("A provider singleton owner must also be a scope")
        return owner

    def resolve(self, context: _RuntimeResolutionContext) -> Any:
        scope = self._bound_scope(context)
        if self.mode == "sync":
            return _FrozenProvider(scope, self.target)
        return _FrozenAsyncProvider(scope, self.target)

    async def resolve_async(self, context: _RuntimeResolutionContext) -> Any:
        return self.resolve(context)


class _FrozenContextProvider:
    """Ordinary provider API within an acquisition, with safe frozen targets."""

    __slots__ = ("_scope", "_step", "_mode", "_profile_key")

    def __init__(self, scope: Scope, step: _Step, mode: str, profile_key: tuple[str, str] | None = None) -> None:
        self._scope, self._step, self._mode, self._profile_key = scope, step, mode, profile_key

    def _context(self) -> _RuntimeResolutionContext:
        try:
            self._scope._ensure_open()
        except ScopeClosedError as error:
            raise ProviderScopeClosedError("The provider's bound scope is closed") from error
        return (
            _ManagedResolutionContext(self._scope)
            if self._profile_key is None
            else _ObservedManagedResolutionContext(self._scope)
        )

    def _resolve(self) -> Any:
        context = self._context()
        try:
            if not self._step.sync_supported:
                raise RuntimeError("The provider target requires AsyncProvider")
            return self._step.resolve(context)
        finally:
            context.finish()

    async def _resolve_async(self) -> Any:
        context = self._context()
        try:
            return await self._step.resolve_async(context)
        finally:
            context.finish()

    def __call__(self) -> Any:
        if self._mode == "async":
            return (
                self._resolve_async()
                if self._profile_key is None
                else _observed_call_async(self._scope._profiler, self._profile_key, self._resolve_async)
            )
        return (
            self._resolve()
            if self._profile_key is None
            else _observed_call(self._scope._profiler, self._profile_key, self._resolve)
        )


class _ContextProviderStep(_ProviderStep):
    __slots__ = ()

    def resolve(self, context: _RuntimeResolutionContext) -> Any:
        return _FrozenContextProvider(self._bound_scope(context), self.target, self.mode)


class _ObservedContextProviderStep(_ContextProviderStep):
    __slots__ = ("_profile_key",)

    def resolve(self, context: _RuntimeResolutionContext) -> Any:
        return _FrozenContextProvider(self._bound_scope(context), self.target, self.mode, _profile_key(self))


class _ManagedAcquisition:
    """Single-use acquisition. No scope or context exists before entry."""

    __slots__ = ("_owner", "_step", "_used", "_scope", "_profile_key", "_cleanup_sync_supported")

    def __init__(
        self, owner: Scope, step: _Step, profile_key: tuple[str, str] | None = None, cleanup_sync_supported: bool = True
    ) -> None:
        self._cleanup_sync_supported = cleanup_sync_supported
        self._owner = owner
        self._step = step
        self._used = False
        self._scope: Scope | None = None
        self._profile_key = profile_key

    def _begin(self) -> Scope:
        if self._used:
            raise RuntimeError("A managed provider context manager is single-use")
        self._used = True
        owner = self._owner
        try:
            owner._ensure_open()
        except ScopeClosedError as error:
            raise ProviderScopeClosedError("The provider's bound scope is closed") from error
        scope_class = Scope if self._profile_key is None else _ObservedScope
        scope = scope_class(
            owner._plan, container=owner.container, parent=owner, owners=owner._owners, inherit_scoped=False
        )
        if self._profile_key is not None:
            cast(_ObservedScope, scope)._install_observation(
                owner._profiler,
                owner._profile_fingerprint,
                cast(_ObservedScope, owner)._request_labels,
                owner._profile_paths,
            )
        scope._start_resolution()
        self._scope = scope
        return scope

    def _resolve(self, scope: Scope) -> Any:
        context = (
            _ManagedResolutionContext(scope) if self._profile_key is None else _ObservedManagedResolutionContext(scope)
        )
        try:
            if not self._step.sync_supported or not self._cleanup_sync_supported:
                raise RuntimeError("The managed provider target requires AsyncManagedProvider")
            return self._step.resolve(context)
        finally:
            context.finish()

    async def _resolve_async(self, scope: Scope) -> Any:
        context = (
            _ManagedResolutionContext(scope) if self._profile_key is None else _ObservedManagedResolutionContext(scope)
        )
        try:
            return await self._step.resolve_async(context)
        finally:
            context.finish()

    def __enter__(self) -> Any:
        scope = self._begin()
        try:
            if self._profile_key is None:
                return self._resolve(scope)
            return _observed_call(self._owner._profiler, self._profile_key, lambda: self._resolve(scope))
        except BaseException:
            self.__exit__()
            raise

    def __exit__(self, *_: Any) -> None:
        scope, self._scope = self._scope, None
        if scope is not None:
            scope._close()


class _AsyncManagedAcquisition(_ManagedAcquisition):
    __slots__ = ()

    def __enter__(self) -> Any:
        raise TypeError("AsyncManagedProvider requires async with")

    async def __aenter__(self) -> Any:
        scope = self._begin()
        try:
            if self._profile_key is None:
                return await self._resolve_async(scope)
            return await _observed_call_async(
                self._owner._profiler, self._profile_key, lambda: self._resolve_async(scope)
            )
        except BaseException:
            await self.__aexit__()
            raise

    async def __aexit__(self, *_: Any) -> None:
        scope, self._scope = self._scope, None
        if scope is not None:
            await scope._close_async()


class _FrozenManagedProvider:
    __slots__ = ("_scope", "_step", "_mode", "_profile_key", "_cleanup_sync_supported")

    def __init__(
        self,
        scope: Scope,
        step: _Step,
        mode: str,
        profile_key: tuple[str, str] | None = None,
        cleanup_sync_supported: bool = True,
    ) -> None:
        self._cleanup_sync_supported = cleanup_sync_supported
        self._scope = scope
        self._step = step
        self._mode = mode
        self._profile_key = profile_key

    def __call__(self) -> Any:
        manager_type = _ManagedAcquisition if self._mode == "sync" else _AsyncManagedAcquisition
        return manager_type(self._scope, self._step, self._profile_key, self._cleanup_sync_supported)


@dataclass(frozen=True, slots=True)
class _ManagedProviderStep(_ProviderStep):
    cleanup_sync_supported: bool = True

    def resolve(self, context: _RuntimeResolutionContext) -> Any:
        return _FrozenManagedProvider(
            self._bound_scope(context), self.target, self.mode, cleanup_sync_supported=self.cleanup_sync_supported
        )


class _ObservedManagedProviderStep(_ManagedProviderStep):
    __slots__ = ("_profile_key",)

    def resolve(self, context: _RuntimeResolutionContext) -> Any:
        return _FrozenManagedProvider(
            self._bound_scope(context), self.target, self.mode, _profile_key(self), self.cleanup_sync_supported
        )


def _per_call_methods(service_type: Any) -> tuple[tuple[str, Callable[..., Any], bool], ...]:
    contract = get_origin(service_type) or service_type
    if not isinstance(contract, type):
        raise ContainerBuildError(
            f"Per-call service {qualified_name(service_type)} must be a class, Protocol, or ABC",
            code="per-call-unsupported-contract",
        )
    if type(contract) not in (type, abc.ABCMeta, type(typing.Protocol), type(ExtensionsProtocol)):
        raise ContainerBuildError(
            f"Per-call service {qualified_name(service_type)} has a custom metaclass",
            code="per-call-unsupported-contract",
        )
    for base in contract.__mro__:
        if base in (object, typing.Protocol, ExtensionsProtocol, typing.Generic, abc.ABC):
            continue
        for name in ("__new__", "__init_subclass__"):
            if name in base.__dict__:
                raise ContainerBuildError(
                    f"Per-call service {qualified_name(service_type)} has unsupported {name!r} hook",
                    code="per-call-unsupported-contract",
                )
    members: dict[str, Any] = {}
    annotations: dict[str, Any] = {}
    for base in reversed(contract.__mro__):
        if base in (object, typing.Protocol, ExtensionsProtocol, typing.Generic, abc.ABC):
            continue
        declared_annotations = getattr(base, "__annotations__", {})
        for name in base.__dict__:
            if name not in declared_annotations:
                annotations.pop(name, None)
        annotations.update(declared_annotations)
        members.update(base.__dict__)
    for name in ("_per_call_scope", "_per_call_target"):
        if name in members or name in annotations:
            raise ContainerBuildError(
                f"Per-call service {qualified_name(service_type)} uses reserved handle member {name!r}",
                code="per-call-unsupported-member",
            )
    for name, annotation in annotations.items():
        if not name.startswith("_") and not _per_call_classvar_annotation(annotation):
            raise ContainerBuildError(
                f"Per-call service {qualified_name(service_type)} declares public instance data {name!r}",
                code="per-call-unsupported-member",
            )
    supported_specials = frozenset(
        (
            "__init__",
            "__call__",
            "__repr__",
            "__str__",
            "__eq__",
            "__hash__",
            "__class_getitem__",
            "__subclasshook__",
            "__annotate_func__",
            "__replace__",
        )
    )
    class_metadata = frozenset(
        (
            "__module__",
            "__doc__",
            "__qualname__",
            "__annotations__",
            "__annotate__",
            "__dict__",
            "__weakref__",
            "__slots__",
            "__match_args__",
            "__orig_bases__",
            "__parameters__",
            "__type_params__",
            "__dataclass_fields__",
            "__dataclass_params__",
            "__abstractmethods__",
            "__isabstractmethod__",
            "__firstlineno__",
            "__static_attributes__",
            "__annotations_cache__",
            "__protocol_attrs__",
            "__non_callable_proto_members__",
        )
    )
    for name in members:
        if name.startswith("__") and name.endswith("__") and name not in supported_specials | class_metadata:
            raise ContainerBuildError(
                f"Per-call service {qualified_name(service_type)} has unsupported special method {name!r}",
                code="per-call-unsupported-member",
            )
    methods: list[tuple[str, Callable[..., Any], bool]] = []
    for name, member in members.items():
        if name.startswith("_") and name != "__call__":
            continue
        if name in annotations and _per_call_classvar_annotation(annotations[name]):
            continue
        if isinstance(member, property):
            raise ContainerBuildError(
                f"Per-call service {qualified_name(service_type)} declares property {name!r}",
                code="per-call-unsupported-member",
            )
        if isinstance(member, (staticmethod, classmethod)):
            raise ContainerBuildError(
                f"Per-call service {qualified_name(service_type)} declares static/class operation {name!r}",
                code="per-call-unsupported-member",
            )
        if not inspect.isfunction(member):
            if hasattr(member, "__get__"):
                raise ContainerBuildError(
                    f"Per-call service {qualified_name(service_type)} declares descriptor {name!r}",
                    code="per-call-unsupported-member",
                )
            continue
        if _analysis_active():
            if inspect.isgeneratorfunction(member) or inspect.isasyncgenfunction(member):
                _analysis_issue(
                    ContainerBuildError(
                        f"Per-call service {qualified_name(service_type)} declares generator operation {name!r}",
                        code="per-call-unsupported-member",
                    )
                )
            if _per_call_stream_annotation(inspect.signature(member).return_annotation):
                _analysis_issue(
                    ContainerBuildError(
                        f"Per-call service {qualified_name(service_type)} declares stream result for {name!r}",
                        code="per-call-unsupported-member",
                    )
                )
            if _per_call_fluent_annotation(inspect.signature(member).return_annotation, contract):
                _analysis_issue(
                    ContainerBuildError(
                        f"Per-call service {qualified_name(service_type)} declares a scoped target result for {name!r}",
                        code="per-call-unsupported-member",
                    )
                )
        methods.append((name, member, inspect.iscoroutinefunction(member)))
    if _analysis_active() and not methods:
        _analysis_issue(
            ContainerBuildError(
                f"Per-call service {qualified_name(service_type)} has no public instance methods",
                code="per-call-unsupported-contract",
            )
        )
    return tuple(methods)


def _per_call_classvar_annotation(annotation: Any) -> bool:
    if annotation is typing.ClassVar or get_origin(annotation) is typing.ClassVar:
        return True
    if isinstance(annotation, typing.ForwardRef):
        annotation = annotation.__forward_arg__
    if not isinstance(annotation, str):
        return False
    node = _per_call_annotation_expression(annotation)
    if node is None:
        return False
    if isinstance(node, ast.Subscript):
        node = node.value
    return isinstance(node, (ast.Name, ast.Attribute)) and (
        (node.id if isinstance(node, ast.Name) else node.attr) == "ClassVar"
    )


def _per_call_annotation_expression(expression: str) -> ast.expr | None:
    """Parse an annotation spelling, unwrapping only outer quoted forward refs."""

    for _ in range(4):
        try:
            node = ast.parse(expression, mode="eval").body
        except SyntaxError:
            return None
        if not isinstance(node, ast.Constant) or not isinstance(node.value, str):
            return node
        expression = node.value
    return None


def _per_call_fluent_expression(expression: str, contract_name: str) -> bool:
    """Recognize direct Self/service returns, never nested Callable or Literal payloads."""

    root = _per_call_annotation_expression(expression)
    if root is None:
        return False

    def name_of(node: ast.expr) -> str | None:
        if isinstance(node, ast.Name):
            return node.id
        if isinstance(node, ast.Attribute):
            return node.attr
        return None

    def fluent(node: ast.expr) -> bool:
        if isinstance(node, ast.Subscript):
            name = name_of(node.value)
            if name == "Annotated":
                first = node.slice.elts[0] if isinstance(node.slice, ast.Tuple) else node.slice
                return fluent(first)
            if name in ("Union", "Optional"):
                return fluent(node.slice)
            return name == contract_name
        if isinstance(node, (ast.Name, ast.Attribute)):
            return name_of(node) in ("Self", contract_name)
        if isinstance(node, (ast.Tuple, ast.List)):
            return any(fluent(child) for child in node.elts)
        if isinstance(node, ast.BinOp) and isinstance(node.op, ast.BitOr):
            return fluent(node.left) or fluent(node.right)
        return False

    return fluent(root)


def _per_call_fluent_annotation(annotation: Any, contract: type) -> bool:
    if annotation is inspect.Signature.empty:
        return False
    if isinstance(annotation, TypeAliasType):
        try:
            annotation = normalize_type_alias(annotation)
        except TypeAliasNormalizationError:
            return False
    if isinstance(annotation, typing.ForwardRef):
        annotation = annotation.__forward_arg__
    if isinstance(annotation, str):
        return _per_call_fluent_expression(annotation, contract.__name__)
    origin = get_origin(annotation) or annotation
    if origin in (typing.Self, ExtensionsSelf, contract):
        return True
    if origin is typing.Annotated:
        return _per_call_fluent_annotation(get_args(annotation)[0], contract)
    if origin in (typing.Union, types.UnionType):
        return any(_per_call_fluent_annotation(argument, contract) for argument in get_args(annotation))
    return False


_PER_CALL_STREAM_ORIGINS = frozenset((Iterator, Generator, AsyncIterator, AsyncGenerator))
_PER_CALL_STREAM_NAMES = frozenset(("Iterator", "Generator", "AsyncIterator", "AsyncGenerator"))


def _per_call_stream_expression(expression: str) -> bool:
    """Inspect string annotations without treating Literal values or metadata as types."""

    try:
        root = ast.parse(expression, mode="eval").body
    except SyntaxError:
        return False

    def name_of(node: ast.expr) -> str | None:
        if isinstance(node, ast.Name):
            return node.id
        if isinstance(node, ast.Attribute):
            return node.attr
        return None

    def contains_stream(node: ast.expr) -> bool:
        if isinstance(node, ast.Subscript):
            name = name_of(node.value)
            if name == "Literal":
                return False
            if name == "Annotated":
                first = node.slice.elts[0] if isinstance(node.slice, ast.Tuple) else node.slice
                return contains_stream(first)
            if name in ("Union", "Optional"):
                return contains_stream(node.slice)
            return name in _PER_CALL_STREAM_NAMES
        if isinstance(node, (ast.Name, ast.Attribute)):
            return name_of(node) in _PER_CALL_STREAM_NAMES
        if isinstance(node, (ast.Tuple, ast.List)):
            return any(contains_stream(child) for child in node.elts)
        if isinstance(node, ast.BinOp) and isinstance(node.op, ast.BitOr):
            return contains_stream(node.left) or contains_stream(node.right)
        return False

    return contains_stream(root)


def _per_call_stream_annotation(annotation: Any) -> bool:
    if annotation is inspect.Signature.empty:
        return False
    if isinstance(annotation, TypeAliasType):
        try:
            annotation = normalize_type_alias(annotation)
        except TypeAliasNormalizationError:
            return False
    if isinstance(annotation, typing.ForwardRef):
        annotation = annotation.__forward_arg__
    if isinstance(annotation, str):
        return _per_call_stream_expression(annotation)
    origin = get_origin(annotation) or annotation
    if origin is typing.Literal:
        return False
    if origin is typing.Annotated:
        return _per_call_stream_annotation(get_args(annotation)[0])
    if origin in (typing.Union, types.UnionType):
        return any(_per_call_stream_annotation(argument) for argument in get_args(annotation))
    if isinstance(origin, type) and origin in _PER_CALL_STREAM_ORIGINS:
        return True
    return False


def _checked_per_call_result(result: Any, service_type: Any, name: str, targets: list[Any]) -> Any:
    bound_receiver = (
        result.__self__
        if (inspect.ismethod(result) or inspect.isbuiltin(result) or inspect.ismethodwrapper(result))
        else None
    )
    if any(result is target or bound_receiver is target for target in targets):
        raise RuntimeError(
            f"Per-call {qualified_name(service_type)}.{name} returned its scoped target or bound method "
            "after the invocation scope"
        )
    if inspect.isawaitable(result):
        if inspect.iscoroutine(result):
            result.close()
        raise RuntimeError(
            f"Per-call {qualified_name(service_type)}.{name} returned an awaitable that would outlive its scope"
        )
    if isinstance(result, (Iterator, AsyncIterator)):
        close = getattr(result, "close", None)
        if callable(close):
            close()
        raise RuntimeError(
            f"Per-call {qualified_name(service_type)}.{name} returned an iterator that would outlive its scope"
        )
    return result


async def _run_task_per_call(invoke: Callable[[Scope], typing.Awaitable[Any]], owner: Scope) -> Any:
    invocation: Scope | None = None

    async def run() -> Any:
        nonlocal invocation
        invocation = _per_call_scope(owner, task_per_call=True)
        try:
            result = await invoke(invocation)
        except BaseException as error:
            try:
                await invocation._close_async()
            except BaseException as cleanup:
                if isinstance(error, asyncio.CancelledError):
                    if error.__cause__ is not None:
                        raise error from BaseExceptionGroup(
                            "Task-per-call cancellation and cleanup failures", [error.__cause__, cleanup]
                        )
                    raise error from cleanup
                raise BaseExceptionGroup("Task-per-call invocation and cleanup failed", [error, cleanup]) from None
            raise
        await invocation._close_async()
        return result

    operation = run()
    try:
        task = asyncio.create_task(operation)
    except BaseException:
        operation.close()
        raise
    cancellation = None
    # Waiting on a set keeps cancellation of this waiter from cancelling cleanup.
    while not task.done():
        try:
            await asyncio.wait({task})
        except asyncio.CancelledError as error:
            if cancellation is None:
                cancellation = error
                if invocation is None or not invocation._closed:
                    task.cancel(*error.args)

    if cancellation is None:
        return task.result()
    try:
        task.result()
    except asyncio.CancelledError as error:
        raise cancellation from error.__cause__
    except BaseException as error:
        raise cancellation from error
    raise cancellation


def _per_call_scope(owner: Scope, *, task_per_call: bool = False) -> Scope:
    owner._ensure_open()
    observed = isinstance(owner, _ObservedScopeMixin)
    if task_per_call:
        invocation_class = _ObservedTaskPerCallScope if observed else _TaskPerCallScope
    else:
        invocation_class = _ObservedScope if observed else Scope
    invocation = invocation_class(
        owner._plan, container=owner.container, parent=owner, owners=owner._owners, inherit_scoped=False
    )
    if observed:
        cast(_ObservedScopeMixin, invocation)._install_observation(
            owner._profiler, owner._profile_fingerprint, owner._request_labels, owner._profile_paths
        )
    return invocation


def _per_call_proxy_type(
    service_type: Any, methods: tuple[tuple[str, Callable[..., Any], bool], ...], task_per_call: bool
) -> type:
    contract = get_origin(service_type) or service_type

    def init(self: Any, scope: Scope, target: _RegistrationStep) -> None:
        self._per_call_scope = scope
        self._per_call_target = target

    def replace(self: Any, /, **_changes: Any) -> Any:
        raise NotImplementedError("Per-call handles cannot replace scoped target state")

    namespace: dict[str, Any] = {
        "__slots__": ("_per_call_scope", "_per_call_target"),
        "__init__": init,
        "__repr__": object.__repr__,
        "__str__": object.__str__,
        "__eq__": object.__eq__,
        "__hash__": object.__hash__,
        "__replace__": replace,
    }

    context_type, observed_context_type = (
        (_TaskPerCallResolutionContext, _ObservedTaskPerCallResolutionContext)
        if task_per_call
        else (_PerCallResolutionContext, _ObservedPerCallResolutionContext)
    )

    def make_forward(name: str, source: Callable[..., Any], asynchronous: bool) -> Callable[..., Any]:
        if asynchronous:

            async def forward(self: Any, /, *args: Any, **kwargs: Any) -> Any:
                owner = self._per_call_scope
                observed = isinstance(owner, _ObservedScopeMixin)

                async def invoke(invocation: Scope) -> Any:
                    invocation._start_resolution()
                    context = (observed_context_type if observed else context_type)(invocation)
                    try:
                        if observed:
                            target_key = _profile_key(self._per_call_target)
                            request_key = (target_key[0], "per-call request " + target_key[1])
                            target = await _observed_call_async(
                                owner._profiler,
                                request_key,
                                lambda: self._per_call_target.resolve_async(context),
                            )
                        else:
                            target = await self._per_call_target.resolve_async(context)
                        result = await getattr(target, name)(*args, **kwargs)
                        return _checked_per_call_result(result, service_type, name, context.captured_targets)
                    finally:
                        context.finish()

                if task_per_call:
                    return await _run_task_per_call(invoke, owner)
                async with _per_call_scope(owner) as invocation:
                    return await invoke(invocation)

        else:

            def forward(self: Any, /, *args: Any, **kwargs: Any) -> Any:
                owner = self._per_call_scope
                observed = isinstance(owner, _ObservedScopeMixin)
                invocation = _per_call_scope(owner)
                with invocation:
                    invocation._start_resolution()
                    context = (observed_context_type if observed else context_type)(invocation)
                    try:
                        if observed:
                            target_key = _profile_key(self._per_call_target)
                            request_key = (target_key[0], "per-call request " + target_key[1])
                            target = _observed_call(
                                owner._profiler, request_key, lambda: self._per_call_target.resolve(context)
                            )
                        else:
                            target = self._per_call_target.resolve(context)
                        result = getattr(target, name)(*args, **kwargs)
                        return _checked_per_call_result(result, service_type, name, context.captured_targets)
                    finally:
                        context.finish()

        forward.__name__ = name
        forward.__qualname__ = f"PerCall{contract.__name__}.{name}"
        setattr(forward, "__signature__", inspect.signature(source))
        return forward

    for name, source, asynchronous in methods:
        namespace[name] = make_forward(name, source, asynchronous)

    def private_stub(member_name: str, asynchronous: bool) -> Callable[..., Any]:
        message = f"Per-call handle cannot invoke private abstract member {member_name!r}"
        if asynchronous:

            async def stub(*_args: Any, **_kwargs: Any) -> Any:
                raise NotImplementedError(message)

        else:

            def stub(*_args: Any, **_kwargs: Any) -> Any:
                raise NotImplementedError(message)

        stub.__name__ = member_name
        return stub

    for name in getattr(contract, "__abstractmethods__", ()):
        if name.startswith("__") and name.endswith("__") and name not in ("__init__", "__call__"):
            raise ContainerBuildError(
                f"Per-call service {qualified_name(service_type)} has unsupported abstract special method {name!r}",
                code="per-call-unsupported-member",
            )
        if name in namespace:
            continue
        if not name.startswith("_"):
            raise ContainerBuildError(
                f"Per-call service {qualified_name(service_type)} has unsupported public abstract member {name!r}",
                code="per-call-unsupported-member",
            )
        member = inspect.getattr_static(contract, name)
        if isinstance(member, property):
            namespace[name] = property(
                private_stub(name, False) if member.fget is not None else None,
                private_stub(name, False) if member.fset is not None else None,
                private_stub(name, False) if member.fdel is not None else None,
            )
        elif isinstance(member, staticmethod):
            namespace[name] = staticmethod(private_stub(name, inspect.iscoroutinefunction(member.__func__)))
        elif isinstance(member, classmethod):
            namespace[name] = classmethod(private_stub(name, inspect.iscoroutinefunction(member.__func__)))
        elif inspect.isfunction(member):
            namespace[name] = private_stub(name, inspect.iscoroutinefunction(member))
        else:
            raise ContainerBuildError(
                f"Per-call service {qualified_name(service_type)} has unsupported private abstract descriptor {name!r}",
                code="per-call-unsupported-member",
            )
    try:
        return type(f"PerCall{contract.__name__}", (contract,), namespace)
    except TypeError as error:
        raise ContainerBuildError(
            f"Per-call service {qualified_name(service_type)} cannot be forwarded: {error}",
            code="per-call-unsupported-contract",
        ) from error


def _validate_per_call_implementation(
    implementation: Any,
    service_type: Any,
    methods: tuple[tuple[str, Callable[..., Any], bool], ...],
) -> None:
    implementation_type = constructor_type(implementation)
    if implementation_type is None:
        try:
            annotation = inspect.signature(implementation).return_annotation
        except (TypeError, ValueError):
            annotation = inspect.Signature.empty
        candidate = None if annotation is inspect.Signature.empty else get_origin(annotation) or annotation
        implementation_type = candidate if isinstance(candidate, type) else None
    if implementation_type is None:
        return
    for name, _, asynchronous in methods:
        try:
            member = inspect.getattr_static(implementation_type, name)
        except AttributeError:
            try:
                dynamic_lookup = inspect.getattr_static(implementation_type, "__getattr__")
            except AttributeError:
                dynamic_lookup = None
            if inspect.isfunction(dynamic_lookup):
                continue
            _analysis_issue(
                ContainerBuildError(
                    f"Per-call implementation {qualified_name(implementation_type)} has no operation {name!r} "
                    f"required by {qualified_name(service_type)}",
                    code="per-call-unsupported-member",
                )
            )
            continue
        if (
            isinstance(member, (staticmethod, classmethod))
            or not inspect.isfunction(member)
            or inspect.isgeneratorfunction(member)
            or inspect.isasyncgenfunction(member)
            or _per_call_stream_annotation(inspect.signature(member).return_annotation)
        ):
            _analysis_issue(
                ContainerBuildError(
                    f"Per-call implementation {qualified_name(implementation_type)} has unsupported operation {name!r}",
                    code="per-call-unsupported-member",
                )
            )
            continue
        if inspect.iscoroutinefunction(member) != asynchronous:
            _analysis_issue(
                ContainerBuildError(
                    f"Per-call implementation {qualified_name(implementation_type)}.{name} has a different "
                    f"async mode from {qualified_name(service_type)}",
                    code="per-call-method-mode",
                )
            )
        if _per_call_fluent_annotation(inspect.signature(member).return_annotation, implementation_type):
            _analysis_issue(
                ContainerBuildError(
                    f"Per-call implementation {qualified_name(implementation_type)} declares a scoped target result "
                    f"for {name!r}",
                    code="per-call-unsupported-member",
                )
            )


@dataclass(frozen=True, slots=True)
class _PerCallStep(_Step):
    proxy_type: type
    target: _RegistrationStep
    bound_owner_token: str | None = None
    task_per_call: bool = False

    def resolve(self, context: _RuntimeResolutionContext) -> Any:
        owner = context.scope if self.bound_owner_token is None else context.scope._owners[self.bound_owner_token]
        if not isinstance(owner, Scope):
            raise RuntimeError("A per-call owner must be a scope")
        owner._ensure_open()
        return self.proxy_type(owner, self.target)

    async def resolve_async(self, context: _RuntimeResolutionContext) -> Any:
        return self.resolve(context)


@dataclass(slots=True)
class _CompiledPreConfiguration:
    definition: _PreConfigurationDefinition | _RuntimePreConfigurationDefinition
    activator_class: type[legacy.Activator]
    dependencies: tuple[_CompiledDependency, ...]
    component: Component
    state: _PreConfigurationState
    owner_token: str
    cleanup_owner: _CleanupOwnerDescriptor
    sync_supported: bool

    def run(self, context: _RuntimeResolutionContext) -> None:
        future, builder = self.state.begin()
        if future is None:
            return
        if not builder:
            outcome = future.result()
            if outcome.error is not None:
                raise outcome.error
            return
        try:
            values = (
                {dependency.name: dependency.step.resolve(context) for dependency in self.dependencies}
                if self.dependencies
                else _EMPTY_DEPENDENCIES
            )
        except BaseException as error:
            self.state.finish(future, error=error)
            raise
        try:
            self.activator_class.activate(
                self.definition.configuration_fn,
                values,
                cast(Any, _ActivationContext(context, self.cleanup_owner)),
                legacy.Lifespan.singleton,
            )
        except Exception as error:
            if not self.definition.continue_on_failure:
                self.state.finish(future, error=error)
                raise
            logger.exception("Failed to run pre-configuration %r", self.definition.configuration_fn)
            self.state.finish(future, completed=True)
        except BaseException as error:
            self.state.finish(future, error=error)
            raise
        else:
            self.state.finish(future, completed=True)

    async def run_async(self, context: _RuntimeResolutionContext) -> None:
        future, builder = self.state.begin()
        if future is None:
            return
        if not builder:
            outcome = await asyncio.shield(asyncio.wrap_future(future))
            if outcome.error is not None:
                raise outcome.error
            return
        try:
            values = (
                {dependency.name: await dependency.step.resolve_async(context) for dependency in self.dependencies}
                if self.dependencies
                else _EMPTY_DEPENDENCIES
            )
        except BaseException as error:
            self.state.finish(future, error=error)
            raise
        try:
            await self.activator_class.activate_async(
                self.definition.configuration_fn,
                values,
                cast(Any, _ActivationContext(context, self.cleanup_owner)),
                legacy.Lifespan.singleton,
            )
        except Exception as error:
            if not self.definition.continue_on_failure:
                self.state.finish(future, error=error)
                raise
            logger.exception("Failed to run pre-configuration %r", self.definition.configuration_fn)
            self.state.finish(future, completed=True)
        except BaseException as error:
            self.state.finish(future, error=error)
            raise
        else:
            self.state.finish(future, completed=True)


@dataclass(frozen=True, slots=True)
class _DecoratorActivation:
    definition: _DecoratorDefinition | None
    implementation: type | Callable[..., Any]
    activator_class: type[legacy.Activator]
    decorated_arg: str
    dependencies: dict[str, legacy.Dependency]


def _decorated_dependency_matches(annotation: Any, service_type: Any) -> bool:
    annotation = normalize_type_alias(annotation)
    service_type = normalize_type_alias(service_type)
    if annotation == service_type:
        return True
    annotation_origin = get_origin(annotation)
    service_origin = get_origin(service_type)
    return annotation_origin is not None and annotation_origin == service_origin and bool(_typevars_in(annotation))


def _specialize_decorator_implementation(
    decorator_type: Any,
    bindings: dict[str, Any],
) -> Any:
    if not isinstance(decorator_type, type):
        return decorator_type
    parameters = tuple(getattr(decorator_type, "__parameters__", ()))
    if not parameters:
        return decorator_type
    arguments = tuple(_resolve_factory_typevars(parameter, bindings) for parameter in parameters)
    unresolved = [
        parameter.__name__ for parameter, value in zip(parameters, arguments, strict=True) if _typevars_in(value)
    ]
    if unresolved:
        raise ContainerBuildError(f"Unable to resolve decorator TypeVar(s) {', '.join(unresolved)}")
    specialization = cast(Any, decorator_type)[arguments[0] if len(arguments) == 1 else arguments]
    return legacy.create_generic_decorator_type(specialization)


def _decorator_result_matches_service(result_type: Any, service_type: Any) -> bool:
    if result_type is not inspect.Signature.empty:
        result_type = normalize_type_alias(result_type)
    service_type = normalize_type_alias(service_type)
    if result_type in (Any, inspect.Signature.empty) or result_type == service_type:
        return True
    result_origin = get_origin(result_type) or result_type
    service_origin = get_origin(service_type) or service_type
    if not isinstance(result_origin, type) or not isinstance(service_origin, type):
        return False
    try:
        return issubclass(result_origin, service_origin)
    except TypeError:
        return False


def _materialize_decorator(
    definition: _DecoratorDefinition,
    service_type: Any,
    implementation_type: type,
    *,
    path: tuple[str, ...] = (),
) -> _DecoratorActivation:
    label = qualified_name(definition.decorator_type)
    source: type | Callable[..., Any] = definition.decorator_type
    if isinstance(source, type) and GenericTypeMap(source).is_mapping_generic():
        projected = legacy.try_to_map_generic_args_to_specialization(source, implementation_type)
        if GenericTypeMap(projected).is_mapping_specialized():
            source = legacy.create_generic_decorator_type(cast(type, projected))
    try:
        dependencies = legacy._set_up_dependencies(
            source,
            cast(Any, _arguments_to_dependency_config(definition.arguments)),
        )
        if _analysis_active():
            _verify_check(
                _validate_dependency_names,
                source,
                dependencies,
                origin=definition.origin,
                path=path,
                code="invalid-decorator",
            )
    except MemoryError:
        raise
    except (TypeError, ValueError, NameError) as error:
        raise ContainerBuildError(
            f"Decorator {label} has an invalid signature: {error}",
            code="invalid-decorator",
        ) from error

    if definition.decorated_arg is not None:
        if definition.decorated_arg not in dependencies:
            if _analysis_active():
                _analysis_issue(
                    ContainerBuildError(
                        f"Decorator {label} has no argument named {definition.decorated_arg!r}",
                        code="invalid-decorator",
                    ),
                    origin=definition.origin,
                    path=path,
                )
            dependencies[definition.decorated_arg] = legacy.Dependency(
                definition.decorated_arg, source, service_type, legacy.DependencySettings(), legacy.EMPTY
            )
        decorated_arg = definition.decorated_arg
    else:
        candidates = [
            name
            for name, dependency in dependencies.items()
            if _decorated_dependency_matches(dependency.service_type, service_type)
        ]
        if not candidates:
            raise ContainerBuildError(
                f"Decorator {label} has no argument for {qualified_name(service_type)}; set decorated_arg= explicitly",
                code="invalid-decorator",
            )
        if len(candidates) > 1:
            names = ", ".join(candidates)
            raise ContainerBuildError(
                f"Decorator {label} has multiple arguments for {qualified_name(service_type)} ({names}); "
                "set decorated_arg= explicitly",
                code="invalid-decorator",
            )
        decorated_arg = candidates[0]

    explicit_annotation_matches = True
    if _analysis_active() and definition.decorated_arg is not None:
        explicit_annotation_matches = _decorated_dependency_matches(
            dependencies[decorated_arg].service_type, service_type
        )
        if not explicit_annotation_matches and source is not definition.decorator_type:
            # Implementation projection can replace a bounded TypeVar with its
            # broad bound. Audit the authored generic contract in that case.
            try:
                declared_dependencies = legacy._set_up_dependencies(definition.decorator_type, {})
            except MemoryError:
                raise
            except Exception as error:
                raise ContainerBuildError(
                    f"Decorator {label} authored signature inspection failed: {type(error).__name__}",
                    code="invalid-decorator",
                ) from error
            declared = declared_dependencies.get(decorated_arg)
            explicit_annotation_matches = declared is not None and _decorated_dependency_matches(
                declared.service_type, service_type
            )
    if not explicit_annotation_matches:
        _analysis_issue(
            ContainerBuildError(
                "Explicit decorated argument annotation is incompatible with the service", code="invalid-decorator"
            ),
            origin=definition.origin,
            path=path,
        )
    decorated_dependency = dependencies.pop(decorated_arg)
    annotations = (
        *tuple(dependency.service_type for dependency in dependencies.values()),
        *getattr(source, "__parameters__", ()),
    )
    typevars = {item.__name__: item for annotation in annotations for item in _typevars_in(annotation)}
    bindings: dict[str, Any] = {}
    try:
        _infer_factory_bindings(
            decorated_dependency.service_type,
            service_type,
            bindings,
            typevars,
            factory=definition.decorator_type,
            service_type=service_type,
        )
    except ContainerBuildError as error:
        raise ContainerBuildError(
            f"Decorator {label} has conflicting generic bindings for {qualified_name(service_type)}: {error}",
            code="invalid-decorator",
        ) from error

    no_default = getattr(typing, "NoDefault", _NO_TYPEVAR_DEFAULT)
    for name, typevar in typevars.items():
        if name in bindings:
            continue
        default = getattr(typevar, "__default__", _NO_TYPEVAR_DEFAULT)
        if default is _NO_TYPEVAR_DEFAULT or default is no_default:
            continue
        _merge_factory_binding(
            bindings,
            typevar,
            _resolve_factory_typevars(default, bindings),
            factory=source,
            service_type=service_type,
        )

    unresolved = sorted(
        name for name, typevar in typevars.items() if _typevars_in(_resolve_factory_typevars(typevar, bindings))
    )
    if unresolved:
        raise ContainerBuildError(
            f"Decorator {label} cannot resolve TypeVar(s) {', '.join(unresolved)} for "
            f"{qualified_name(service_type)}",
            code="invalid-decorator",
        )

    try:
        implementation = _specialize_decorator_implementation(source, bindings)
    except (ContainerBuildError, TypeError) as error:
        raise ContainerBuildError(
            f"Decorator {label} cannot be specialized for {qualified_name(service_type)}: {error}",
            code="invalid-decorator",
        ) from error

    if _analysis_active() and not isinstance(source, type):
        result_type = _resolve_factory_typevars(_factory_result_annotation(source), bindings)
        if _analysis_active() and (not _decorator_result_matches_service(result_type, service_type)):
            _analysis_issue(
                ContainerBuildError(
                    f"Decorator {label} returns {qualified_name(result_type)}, which is not compatible with "
                    f"{qualified_name(service_type)}",
                    code="invalid-decorator",
                ),
                origin=definition.origin,
                path=path,
            )

    specialized_dependencies = {
        name: legacy.Dependency(
            name=dependency.name,
            parent_implementation=implementation,
            service_type=_resolve_factory_typevars(dependency.service_type, bindings),
            settings=dependency.settings,
            default_value=dependency.default_value,
        )
        for name, dependency in dependencies.items()
    }
    return _DecoratorActivation(
        definition=definition,
        implementation=implementation,
        activator_class=legacy._Registry._get_activator_class(implementation),
        decorated_arg=decorated_arg,
        dependencies=specialized_dependencies,
    )


class _GeneratedDecoratorValidationError(ValueError):
    """A fixed compiler-authored decorator validation message."""


def _resolve_decorator_defaults(
    variables: Iterable[TypeVar],
    bindings: dict[TypeVar, Any],
) -> dict[TypeVar, Any]:
    """Resolve dependent defaults in their identity graph, independently of order.

    Only default edges recurse. Inheritance substitutions intentionally remain
    single-edge operations, because T -> list[T] crosses two declaration scopes.
    """
    resolved = dict(bindings)
    visiting: set[TypeVar] = set()
    no_default = getattr(typing, "NoDefault", _NO_TYPEVAR_DEFAULT)

    def resolve(variable: TypeVar) -> Any:
        if variable in resolved:
            return resolved[variable]
        if variable in visiting:
            raise _GeneratedDecoratorValidationError(f"Cyclic decorator TypeVar default for {variable.__name__}")
        default = getattr(variable, "__default__", _NO_TYPEVAR_DEFAULT)
        if default is _NO_TYPEVAR_DEFAULT or default is no_default or default is NoDefault:
            return variable
        visiting.add(variable)
        try:
            dependencies = {item: resolve(item) for item in _typevar_identities(default)}
            resolved[variable] = _resolve_typevar_identities(default, dependencies)
            return resolved[variable]
        finally:
            visiting.remove(variable)

    for variable in variables:
        resolve(variable)
    return resolved


def _materialize_generated_decorator(
    definition: _DecoratorDefinition, *, path: tuple[str, ...] = ()
) -> _DecoratorActivation:
    """Bind the decorated contract independently of source specialization.

    Read original signature annotations before legacy Dependency's name-based
    generic inference. Only this generated path uses identity-keyed substitution;
    ordinary decorators retain their established materialization behavior.
    """
    source = definition.decorator_type
    origin = constructor_type(source)
    signature_source = origin or source
    label = qualified_name(source)
    try:
        try:
            infos = legacy._get_arg_info(signature_source)
        except MemoryError:
            raise
        except Exception as error:
            raise ContainerBuildError(
                f"Decorator {label} signature inspection failed: {type(error).__name__}",
                code="invalid-decorator",
            ) from error
        settings = _arguments_to_dependency_config(definition.arguments)
        # Dependency performs legacy inference for a class parent. A neutral
        # callable retains the exact annotation until our identity binding below.
        dependencies = {
            name: legacy.Dependency(
                name,
                _materialize_generated_decorator,
                info.arg_type,
                settings.get(name, legacy.DependencySettings()),
                info.default_value,
            )
            for name, info in infos.items()
        }
        for name in settings.keys() - dependencies.keys():
            dependencies[name] = legacy.Dependency(
                name,
                _materialize_generated_decorator,
                Any,
                settings[name],
                legacy.EMPTY,
            )
        if _analysis_active():
            _verify_check(
                _validate_dependency_names,
                signature_source,
                dependencies,
                code="invalid-decorator",
                origin=definition.origin,
                path=path,
            )
        annotation_bindings: dict[TypeVar, Any] = {}
        implementation_arguments: tuple[Any, ...] = ()
        if origin is not None:
            # Constructor annotations belong to the class defining __init__, not
            # every class in the MRO. A reused TypeVar can mean T in this class
            # and list[T] in its base; those scopes must never be flattened.
            annotation_owner = next(base for base in origin.__mro__ if "__init__" in vars(base))
            projection = _project_service_type(source, annotation_owner)
            if projection is not None:
                annotation_bindings = dict(
                    zip(
                        getattr(annotation_owner, "__parameters__", ()),
                        get_args(projection),
                    )
                )
            own_projection = _project_service_type(source, origin)
            implementation_arguments = get_args(own_projection)
        annotations = {
            name: _resolve_typevar_identities(dependency.service_type, annotation_bindings)
            for name, dependency in dependencies.items()
        }
        decorated_arg = definition.decorated_arg
        if decorated_arg is None:
            candidates = [
                name
                for name, annotation in annotations.items()
                if _decorated_dependency_matches(annotation, definition.service_type)
                and _bind_typevar_identities(annotation, definition.service_type) is not None
            ]
            if len(candidates) != 1:
                raise _GeneratedDecoratorValidationError(
                    "Expected one decorated argument; set decorated_arg= explicitly"
                )
            decorated_arg = candidates[0]
        if decorated_arg not in dependencies:
            if _analysis_active():
                _analysis_issue(
                    ContainerBuildError(f"No decorated argument named {decorated_arg!r}", code="invalid-decorator"),
                    origin=definition.origin,
                    path=path,
                )
            dependencies[decorated_arg] = legacy.Dependency(
                decorated_arg, signature_source, definition.service_type, legacy.DependencySettings(), legacy.EMPTY
            )
            annotations[decorated_arg] = definition.service_type
        bindings = _bind_typevar_identities(annotations[decorated_arg], definition.service_type)
        if bindings is None:
            if _analysis_active():
                _analysis_issue(
                    ContainerBuildError(
                        "Decorated argument conflicts with the projected target contract", code="invalid-decorator"
                    ),
                    origin=definition.origin,
                    path=path,
                )
            bindings = {}
        bindings = _resolve_decorator_defaults(
            (
                variable
                for annotation in (*annotations.values(), *implementation_arguments)
                for variable in _typevar_identities(annotation)
            ),
            bindings,
        )
        resolved = {name: _resolve_typevar_identities(annotation, bindings) for name, annotation in annotations.items()}
        unresolved = {
            variable
            for name, annotation in resolved.items()
            if name != decorated_arg
            for variable in _typevar_identities(annotation)
        }
        if unresolved:
            raise _GeneratedDecoratorValidationError(
                f"Unresolved decorator TypeVar(s): {', '.join(sorted(v.__name__ for v in unresolved))}"
            )
        implementation = signature_source
        if origin is not None:
            parameters = getattr(origin, "__parameters__", ())
            if parameters:
                arguments = tuple(
                    _resolve_typevar_identities(argument, bindings) for argument in implementation_arguments
                )
                if any(_typevar_identities(argument) for argument in arguments):
                    raise _GeneratedDecoratorValidationError("Unresolved decorator implementation parameters")
                alias = cast(Any, origin)[arguments[0] if len(arguments) == 1 else arguments]
                implementation = legacy.create_generic_decorator_type(alias)
        elif _analysis_active():
            result_type = _resolve_typevar_identities(_factory_result_annotation(source), bindings)
            if result_type not in (Any, inspect.Signature.empty):
                result_projection = _project_service_type(result_type, definition.service_type)
                if _analysis_active() and (
                    result_projection is None
                    or _typevar_identities(result_projection)
                    or _bind_typevar_identities(result_projection, definition.service_type) is None
                ):
                    _analysis_issue(
                        ContainerBuildError(
                            "Decorator result is incompatible with the projected target contract",
                            code="invalid-decorator",
                        ),
                        origin=definition.origin,
                        path=path,
                    )
        dependencies.pop(decorated_arg)
        specialized = {}
        for name, dependency in dependencies.items():
            item = legacy.Dependency(
                name,
                _materialize_generated_decorator,
                resolved[name],
                dependency.settings,
                dependency.default_value,
            )
            item.parent_implementation = implementation
            item.declared_service_type = dependency.declared_service_type
            specialized[name] = item
        return _DecoratorActivation(
            definition,
            implementation,
            legacy._Registry._get_activator_class(implementation),
            decorated_arg,
            specialized,
        )
    except MemoryError:
        raise
    except (TypeError, ValueError, NameError) as error:
        detail = error.args[0] if type(error) is _GeneratedDecoratorValidationError else type(error).__name__
        raise ContainerBuildError(
            f"Decorator {label} cannot satisfy {qualified_name(definition.service_type)}: {detail}",
            code="invalid-decorator",
        ) from error


@dataclass(frozen=True, slots=True)
class _CompiledDecorator:
    source: _DecoratorActivation
    dependencies: tuple[_CompiledDependency, ...]
    component: Component
    cleanup_owner: _CleanupOwnerDescriptor
    sync_supported: bool

    def decorate(self, value: Any, context: _RuntimeResolutionContext, lifespan: legacy.Lifespan) -> Any:
        dependencies = {dependency.name: dependency.step.resolve(context) for dependency in self.dependencies}
        dependencies[self.source.decorated_arg] = value
        return self.source.activator_class.activate(
            self.source.implementation,
            dependencies,
            cast(Any, _ActivationContext(context, self.cleanup_owner)),
            lifespan,
        )

    async def decorate_async(
        self,
        value: Any,
        context: _RuntimeResolutionContext,
        lifespan: legacy.Lifespan,
    ) -> Any:
        dependencies = {
            dependency.name: await dependency.step.resolve_async(context) for dependency in self.dependencies
        }
        dependencies[self.source.decorated_arg] = value
        return await self.source.activator_class.activate_async(
            self.source.implementation,
            dependencies,
            cast(Any, _ActivationContext(context, self.cleanup_owner)),
            lifespan,
        )


@dataclass(frozen=True, slots=True)
class _RegistrationStep(_Step):
    registration: legacy._Registration | _RuntimeRegistration
    source_service_type: Any
    owner_token: str
    component: Component
    dependencies: tuple[_CompiledDependency, ...]
    pre_configurations: tuple[_CompiledPreConfiguration, ...]
    decorators: tuple[_CompiledDecorator, ...]
    cleanup_owner: _CleanupOwnerDescriptor
    sync_supported: bool

    def _activate(self, context: _RuntimeResolutionContext) -> Any:
        for configuration in self.pre_configurations:
            configuration.run(context)
        values = (
            {dependency.name: dependency.step.resolve(context) for dependency in self.dependencies}
            if self.dependencies
            else _EMPTY_DEPENDENCIES
        )
        instance = self.registration.activator_class.activate(
            self.registration.implementation,
            values,
            cast(Any, _ActivationContext(context, self.cleanup_owner)),
            self.registration.lifespan,
        )
        for decorator in self.decorators:
            instance = decorator.decorate(instance, context, self.registration.lifespan)
        return instance

    async def _activate_async(self, context: _RuntimeResolutionContext) -> Any:
        for configuration in self.pre_configurations:
            await configuration.run_async(context)
        values = (
            {dependency.name: await dependency.step.resolve_async(context) for dependency in self.dependencies}
            if self.dependencies
            else _EMPTY_DEPENDENCIES
        )
        instance = await self.registration.activator_class.activate_async(
            self.registration.implementation,
            values,
            cast(Any, _ActivationContext(context, self.cleanup_owner)),
            self.registration.lifespan,
        )
        for decorator in self.decorators:
            instance = await decorator.decorate_async(instance, context, self.registration.lifespan)
        return instance

    def resolve(self, context: _RuntimeResolutionContext) -> Any:
        raise NotImplementedError

    async def resolve_async(self, context: _RuntimeResolutionContext) -> Any:
        raise NotImplementedError


class _TransientRegistrationStep(_RegistrationStep):
    __slots__ = ()

    def resolve(self, context: _RuntimeResolutionContext) -> Any:
        context.assert_allowed(self)
        context.registration_stack.append(self)
        try:
            return self._activate(context)
        finally:
            context.registration_stack.pop()

    async def resolve_async(self, context: _RuntimeResolutionContext) -> Any:
        context.assert_allowed(self)
        context.registration_stack.append(self)
        try:
            return await self._activate_async(context)
        finally:
            context.registration_stack.pop()


class _FrozenProviderMap(Mapping):
    """Share frozen key topology, keeping scope-bound handles local to acquisition."""

    __slots__ = ("_indices", "_providers")

    def __init__(self, indices: Mapping[Hashable, int], providers: tuple[Any, ...]) -> None:
        self._indices = indices
        self._providers = providers

    def __getitem__(self, key: Hashable) -> Any:
        return self._providers[self._indices[key]]

    def __iter__(self) -> Iterator[Hashable]:
        return iter(self._indices)

    def __len__(self) -> int:
        return len(self._indices)


@dataclass(frozen=True, slots=True)
class _ProviderMapStep(_TransientRegistrationStep):
    key_indices: Mapping[Hashable, int] = field(kw_only=True)

    def _activate(self, context: _RuntimeResolutionContext) -> Any:
        for configuration in self.pre_configurations:
            configuration.run(context)
        instance = _FrozenProviderMap(
            self.key_indices, tuple(dependency.step.resolve(context) for dependency in self.dependencies)
        )
        for decorator in self.decorators:
            instance = decorator.decorate(instance, context, self.registration.lifespan)
        return instance

    async def _activate_async(self, context: _RuntimeResolutionContext) -> Any:
        for configuration in self.pre_configurations:
            await configuration.run_async(context)
        instance = _FrozenProviderMap(
            self.key_indices, tuple(dependency.step.resolve(context) for dependency in self.dependencies)
        )
        for decorator in self.decorators:
            instance = await decorator.decorate_async(instance, context, self.registration.lifespan)
        return instance


class _PerResolutionRegistrationStep(_RegistrationStep):
    __slots__ = ()

    def resolve(self, context: _RuntimeResolutionContext) -> Any:
        key = self.registration.id
        value = context.resolution_cache.get(key, _CACHE_MISS)
        if value is not _CACHE_MISS:
            return value
        context.assert_allowed(self)
        context.registration_stack.append(self)
        try:
            value = self._activate(context)
            context.resolution_cache[key] = value
            return value
        finally:
            context.registration_stack.pop()

    async def resolve_async(self, context: _RuntimeResolutionContext) -> Any:
        key = self.registration.id
        value = context.resolution_cache.get(key, _CACHE_MISS)
        if value is not _CACHE_MISS:
            return value
        context.assert_allowed(self)
        context.registration_stack.append(self)
        try:
            value = await self._activate_async(context)
            context.resolution_cache[key] = value
            return value
        finally:
            context.registration_stack.pop()


class _ScopedRegistrationStep(_RegistrationStep):
    __slots__ = ()

    def resolve(self, context: _RuntimeResolutionContext) -> Any:
        key = self.registration.id
        found, value = context.scope._find_scoped(key)
        if found:
            return value
        future, builder = context.scope._coordinator.begin(key)
        if not builder:
            outcome = future.result()
            if outcome.error is not None:
                raise outcome.error
            found, value = context.scope._find_scoped(key)
            if not found:
                raise RuntimeError(f"Component {key} completed without a cached value")
            return value
        try:
            context.assert_allowed(self)
            context.registration_stack.append(self)
            try:
                value = self._activate(context)
                context.scope._scoped[key] = value
            finally:
                context.registration_stack.pop()
        except BaseException as error:
            context.scope._coordinator.finish(key, future, error)
            raise
        context.scope._coordinator.finish(key, future)
        return value

    async def resolve_async(self, context: _RuntimeResolutionContext) -> Any:
        key = self.registration.id
        found, value = context.scope._find_scoped(key)
        if found:
            return value
        future, builder = context.scope._coordinator.begin(key)
        if not builder:
            outcome = await asyncio.shield(asyncio.wrap_future(future))
            if outcome.error is not None:
                raise outcome.error
            found, value = context.scope._find_scoped(key)
            if not found:
                raise RuntimeError(f"Component {key} completed without a cached value")
            return value
        try:
            context.assert_allowed(self)
            context.registration_stack.append(self)
            try:
                value = await self._activate_async(context)
                context.scope._scoped[key] = value
            finally:
                context.registration_stack.pop()
        except BaseException as error:
            context.scope._coordinator.finish(key, future, error)
            raise
        context.scope._coordinator.finish(key, future)
        return value


class _PerCallTargetRegistrationStep(_ScopedRegistrationStep):
    """Record only the target pipeline whose instances must not escape a call."""

    __slots__ = ()

    def _activate(self, context: _RuntimeResolutionContext) -> Any:
        captured = cast(_PerCallResolutionContext, context).captured_targets
        for configuration in self.pre_configurations:
            configuration.run(context)
        values = (
            {dependency.name: dependency.step.resolve(context) for dependency in self.dependencies}
            if self.dependencies
            else _EMPTY_DEPENDENCIES
        )
        instance = self.registration.activator_class.activate(
            self.registration.implementation,
            values,
            cast(Any, _ActivationContext(context, self.cleanup_owner)),
            self.registration.lifespan,
        )
        captured.append(instance)
        for decorator in self.decorators:
            instance = decorator.decorate(instance, context, self.registration.lifespan)
            captured.append(instance)
        return instance

    async def _activate_async(self, context: _RuntimeResolutionContext) -> Any:
        captured = cast(_PerCallResolutionContext, context).captured_targets
        for configuration in self.pre_configurations:
            await configuration.run_async(context)
        values = (
            {dependency.name: await dependency.step.resolve_async(context) for dependency in self.dependencies}
            if self.dependencies
            else _EMPTY_DEPENDENCIES
        )
        instance = await self.registration.activator_class.activate_async(
            self.registration.implementation,
            values,
            cast(Any, _ActivationContext(context, self.cleanup_owner)),
            self.registration.lifespan,
        )
        captured.append(instance)
        for decorator in self.decorators:
            instance = await decorator.decorate_async(instance, context, self.registration.lifespan)
            captured.append(instance)
        return instance


class _SingletonRegistrationStep(_RegistrationStep):
    __slots__ = ()

    def resolve(self, context: _RuntimeResolutionContext) -> Any:
        key = self.registration.id
        owner = context.scope._owners[self.owner_token]
        owner._ensure_owner_open()
        value = owner._singletons.get(key, _CACHE_MISS)
        if value is not _CACHE_MISS:
            return value
        future, builder = owner._coordinator.begin(key)
        if not builder:
            outcome = future.result()
            if outcome.error is not None:
                raise outcome.error
            value = owner._singletons.get(key, _CACHE_MISS)
            if value is _CACHE_MISS:
                raise RuntimeError(f"Component {key} completed without a cached value")
            return value
        try:
            context.assert_allowed(self)
            context.registration_stack.append(self)
            try:
                value = self._activate(context)
                owner._singletons[key] = value
            finally:
                context.registration_stack.pop()
        except BaseException as error:
            owner._coordinator.finish(key, future, error)
            raise
        owner._coordinator.finish(key, future)
        return value

    async def resolve_async(self, context: _RuntimeResolutionContext) -> Any:
        key = self.registration.id
        owner = context.scope._owners[self.owner_token]
        owner._ensure_owner_open()
        value = owner._singletons.get(key, _CACHE_MISS)
        if value is not _CACHE_MISS:
            return value
        future, builder = owner._coordinator.begin(key)
        if not builder:
            outcome = await asyncio.shield(asyncio.wrap_future(future))
            if outcome.error is not None:
                raise outcome.error
            value = owner._singletons.get(key, _CACHE_MISS)
            if value is _CACHE_MISS:
                raise RuntimeError(f"Component {key} completed without a cached value")
            return value
        try:
            context.assert_allowed(self)
            context.registration_stack.append(self)
            try:
                value = await self._activate_async(context)
                owner._singletons[key] = value
            finally:
                context.registration_stack.pop()
        except BaseException as error:
            owner._coordinator.finish(key, future, error)
            raise
        owner._coordinator.finish(key, future)
        return value


_REGISTRATION_STEP_TYPES: dict[legacy.Lifespan, type[_RegistrationStep]] = {
    legacy.Lifespan.transient: _TransientRegistrationStep,
    legacy.Lifespan.per_resolution: _PerResolutionRegistrationStep,
    legacy.Lifespan.scoped: _ScopedRegistrationStep,
    legacy.Lifespan.singleton: _SingletonRegistrationStep,
}


def _profile_key(step: Any) -> tuple[str, str]:
    return cast(tuple[str, str], step._profile_key)


def _cache_profile_key(step: _RegistrationStep, context: _RuntimeResolutionContext) -> tuple[str, str]:
    caller = _CALLING_PROFILE_KEY.get()
    if caller is not None and caller[0] == id(step):
        return caller[1]
    owner_key = _profile_key(step)
    if step.registration.id in context.scope._profiler._ambiguous.get(context.scope._profile_fingerprint, frozenset()):
        return owner_key[0], owner_key[1] + " [cache caller unresolved]"
    return owner_key


class _ObservedRegistrationMixin:
    """Only compiled observed steps enter these methods."""

    __slots__ = ()

    def _activate(self, context: _RuntimeResolutionContext) -> Any:
        step = cast(_RegistrationStep, self)
        profiler = context.scope._profiler
        key = _profile_key(self)
        profiler._safe_record(key, "attempts")
        whole = profiler._safe_clock()
        try:
            for configuration in step.pre_configurations:
                configuration.run(context)
            start = profiler._safe_clock()
            values = (
                {dependency.name: dependency.step.resolve(context) for dependency in step.dependencies}
                if step.dependencies
                else _EMPTY_DEPENDENCIES
            )
            profiler._safe_duration(key, "dependencies", start)
            start = profiler._safe_clock()
            token = _FINALIZER_PROFILE_KEY.set(key)
            try:
                instance = step.registration.activator_class.activate(
                    step.registration.implementation,
                    values,
                    cast(Any, _ActivationContext(context, step.cleanup_owner)),
                    step.registration.lifespan,
                )
            finally:
                _FINALIZER_PROFILE_KEY.reset(token)
                profiler._safe_duration(key, "body", start)
            if isinstance(step, _PerCallTargetRegistrationStep):
                cast(_PerCallResolutionContext, context).captured_targets.append(instance)
            for decorator in step.decorators:
                instance = decorator.decorate(instance, context, step.registration.lifespan)
                if isinstance(step, _PerCallTargetRegistrationStep):
                    cast(_PerCallResolutionContext, context).captured_targets.append(instance)
            profiler._safe_record(key, "completed")
            return instance
        except BaseException as error:
            profiler._safe_record(key, "cancelled" if isinstance(error, asyncio.CancelledError) else "failed")
            raise
        finally:
            profiler._safe_duration(key, "activation", whole)

    async def _activate_async(self, context: _RuntimeResolutionContext) -> Any:
        step = cast(_RegistrationStep, self)
        profiler = context.scope._profiler
        key = _profile_key(self)
        profiler._safe_record(key, "attempts")
        whole = profiler._safe_clock()
        try:
            for configuration in step.pre_configurations:
                await configuration.run_async(context)
            start = profiler._safe_clock()
            values = (
                {dependency.name: await dependency.step.resolve_async(context) for dependency in step.dependencies}
                if step.dependencies
                else _EMPTY_DEPENDENCIES
            )
            profiler._safe_duration(key, "dependencies", start)
            start = profiler._safe_clock()
            token = _FINALIZER_PROFILE_KEY.set(key)
            try:
                instance = await step.registration.activator_class.activate_async(
                    step.registration.implementation,
                    values,
                    cast(Any, _ActivationContext(context, step.cleanup_owner)),
                    step.registration.lifespan,
                )
            finally:
                _FINALIZER_PROFILE_KEY.reset(token)
                profiler._safe_duration(key, "body", start)
            if isinstance(step, _PerCallTargetRegistrationStep):
                cast(_PerCallResolutionContext, context).captured_targets.append(instance)
            for decorator in step.decorators:
                instance = await decorator.decorate_async(instance, context, step.registration.lifespan)
                if isinstance(step, _PerCallTargetRegistrationStep):
                    cast(_PerCallResolutionContext, context).captured_targets.append(instance)
            profiler._safe_record(key, "completed")
            return instance
        except BaseException as error:
            profiler._safe_record(key, "cancelled" if isinstance(error, asyncio.CancelledError) else "failed")
            raise
        finally:
            profiler._safe_duration(key, "activation", whole)


class _ObservedTransientStep(_ObservedRegistrationMixin, _TransientRegistrationStep):
    __slots__ = ("_profile_key",)


class _ObservedProviderMapStep(_ObservedRegistrationMixin, _ProviderMapStep):
    __slots__ = ("_profile_key",)

    def _activate(self, context: _RuntimeResolutionContext) -> Any:
        profiler = context.scope._profiler
        key = _profile_key(self)
        profiler._safe_record(key, "attempts")
        start = profiler._safe_clock()
        try:
            result = _ProviderMapStep._activate(self, context)
            profiler._safe_record(key, "completed")
            return result
        except BaseException as error:
            profiler._safe_record(key, "cancelled" if isinstance(error, asyncio.CancelledError) else "failed")
            raise
        finally:
            profiler._safe_duration(key, "activation", start)

    async def _activate_async(self, context: _RuntimeResolutionContext) -> Any:
        profiler = context.scope._profiler
        key = _profile_key(self)
        profiler._safe_record(key, "attempts")
        start = profiler._safe_clock()
        try:
            result = await _ProviderMapStep._activate_async(self, context)
            profiler._safe_record(key, "completed")
            return result
        except BaseException as error:
            profiler._safe_record(key, "cancelled" if isinstance(error, asyncio.CancelledError) else "failed")
            raise
        finally:
            profiler._safe_duration(key, "activation", start)


class _ObservedPerResolutionStep(_ObservedRegistrationMixin, _PerResolutionRegistrationStep):
    __slots__ = ("_profile_key",)

    def resolve(self, context: _RuntimeResolutionContext) -> Any:
        profiler = context.scope._profiler
        profiler._safe_record(
            _cache_profile_key(self, context),
            "cache_hits" if self.registration.id in context.resolution_cache else "cache_misses",
        )
        return super().resolve(context)

    async def resolve_async(self, context: _RuntimeResolutionContext) -> Any:
        profiler = context.scope._profiler
        profiler._safe_record(
            _cache_profile_key(self, context),
            "cache_hits" if self.registration.id in context.resolution_cache else "cache_misses",
        )
        return await super().resolve_async(context)


class _ObservedScopedCacheMixin:
    __slots__ = ()

    registration: legacy._Registration

    def resolve(self, context: _RuntimeResolutionContext) -> Any:
        return _observed_cached_resolve(cast(_RegistrationStep, self), context, scoped=True)

    async def resolve_async(self, context: _RuntimeResolutionContext) -> Any:
        return await _observed_cached_resolve_async(cast(_RegistrationStep, self), context, scoped=True)


class _ObservedScopedStep(_ObservedScopedCacheMixin, _ObservedRegistrationMixin, _ScopedRegistrationStep):
    __slots__ = ("_profile_key",)


class _ObservedPerCallTargetStep(_ObservedScopedCacheMixin, _ObservedRegistrationMixin, _PerCallTargetRegistrationStep):
    __slots__ = ("_profile_key",)


class _ObservedSingletonStep(_ObservedRegistrationMixin, _SingletonRegistrationStep):
    __slots__ = ("_profile_key",)

    def resolve(self, context: _RuntimeResolutionContext) -> Any:
        return _observed_cached_resolve(self, context, scoped=False)

    async def resolve_async(self, context: _RuntimeResolutionContext) -> Any:
        return await _observed_cached_resolve_async(self, context, scoped=False)


def _observed_cached_resolve(step: _RegistrationStep, context: _RuntimeResolutionContext, *, scoped: bool) -> Any:
    profiler = context.scope._profiler
    metric_key = _cache_profile_key(step, context)
    key = step.registration.id
    owner = context.scope if scoped else context.scope._owners[step.owner_token]
    if not scoped:
        owner._ensure_owner_open()
    if scoped:
        found, value = context.scope._find_scoped(key)
    else:
        value = owner._singletons.get(key, _CACHE_MISS)
        found = value is not _CACHE_MISS
    if found:
        profiler._safe_record(metric_key, "cache_hits")
        return value
    profiler._safe_record(metric_key, "cache_misses")
    future, builder = owner._coordinator.begin(key)
    if not builder:
        profiler._safe_record(metric_key, "cache_waits")
        start = profiler._safe_clock()
        try:
            outcome = future.result()
            if outcome.error is not None:
                raise outcome.error
            if scoped:
                found, value = context.scope._find_scoped(key)
            else:
                value = owner._singletons.get(key, _CACHE_MISS)
                found = value is not _CACHE_MISS
            if not found:
                raise RuntimeError(f"Component {key} completed without a cached value")
            return value
        finally:
            profiler._safe_duration(metric_key, "wait", start)
    try:
        context.assert_allowed(step)
        context.registration_stack.append(step)
        try:
            value = step._activate(context)
            if scoped:
                context.scope._scoped[key] = value
            else:
                owner._singletons[key] = value
        finally:
            context.registration_stack.pop()
    except BaseException as error:
        owner._coordinator.finish(key, future, error)
        raise
    owner._coordinator.finish(key, future)
    return value


async def _observed_cached_resolve_async(
    step: _RegistrationStep, context: _RuntimeResolutionContext, *, scoped: bool
) -> Any:
    profiler = context.scope._profiler
    metric_key = _cache_profile_key(step, context)
    key = step.registration.id
    owner = context.scope if scoped else context.scope._owners[step.owner_token]
    if not scoped:
        owner._ensure_owner_open()
    if scoped:
        found, value = context.scope._find_scoped(key)
    else:
        value = owner._singletons.get(key, _CACHE_MISS)
        found = value is not _CACHE_MISS
    if found:
        profiler._safe_record(metric_key, "cache_hits")
        return value
    profiler._safe_record(metric_key, "cache_misses")
    future, builder = owner._coordinator.begin(key)
    if not builder:
        profiler._safe_record(metric_key, "cache_waits")
        start = profiler._safe_clock()
        try:
            outcome = await asyncio.shield(asyncio.wrap_future(future))
            if outcome.error is not None:
                raise outcome.error
            if scoped:
                found, value = context.scope._find_scoped(key)
            else:
                value = owner._singletons.get(key, _CACHE_MISS)
                found = value is not _CACHE_MISS
            if not found:
                raise RuntimeError(f"Component {key} completed without a cached value")
            return value
        finally:
            profiler._safe_duration(metric_key, "wait", start)
    try:
        context.assert_allowed(step)
        context.registration_stack.append(step)
        try:
            value = await step._activate_async(context)
            if scoped:
                context.scope._scoped[key] = value
            else:
                owner._singletons[key] = value
        finally:
            context.registration_stack.pop()
    except BaseException as error:
        owner._coordinator.finish(key, future, error)
        raise
    owner._coordinator.finish(key, future)
    return value


_OBSERVED_STEP_TYPES: dict[type, type] = {
    _TransientRegistrationStep: _ObservedTransientStep,
    _ProviderMapStep: _ObservedProviderMapStep,
    _PerResolutionRegistrationStep: _ObservedPerResolutionStep,
    _ScopedRegistrationStep: _ObservedScopedStep,
    _PerCallTargetRegistrationStep: _ObservedPerCallTargetStep,
    _SingletonRegistrationStep: _ObservedSingletonStep,
}


@dataclass(frozen=True, slots=True)
class _ObservedCallSiteStep(_Step):
    """Bind one compiled call edge while preserving the shared executable step."""

    target: _Step
    caller_key: tuple[str, str]
    sync_supported: bool

    @property
    def _profile_key(self) -> tuple[str, str]:
        return _profile_key(self.target)

    def resolve(self, context: _RuntimeResolutionContext) -> Any:
        token = _CALLING_PROFILE_KEY.set((id(self.target), self.caller_key))
        try:
            return self.target.resolve(context)
        finally:
            _CALLING_PROFILE_KEY.reset(token)

    async def resolve_async(self, context: _RuntimeResolutionContext) -> Any:
        token = _CALLING_PROFILE_KEY.set((id(self.target), self.caller_key))
        try:
            return await self.target.resolve_async(context)
        finally:
            _CALLING_PROFILE_KEY.reset(token)


def _root_slot_input(plan: _RootPlan) -> _SlotInput | None:
    step = plan.step
    while isinstance(step, (_ProviderStep, _ObservedCallSiteStep)):
        step = step.target
    return step.slot if isinstance(step, _ProvidedStep) else None


def _preferred_root_plans(plans: Iterable[_RootPlan]) -> tuple[_RootPlan, ...]:
    matching = tuple(plans)
    registrations = tuple(plan for plan in matching if _root_slot_input(plan) is None)
    if registrations:
        ordinary = tuple(plan for plan in registrations if not plan.is_fallback)
        return ordinary or registrations
    bindings: dict[tuple[Any, ...], _RootPlan] = {}
    for plan in matching:
        bindings.setdefault(cast(_SlotInput, _root_slot_input(plan)).key, plan)
    return tuple(bindings.values())


def _check_overlay_container_inputs(plan: _ExecutionPlan, parent: Scope | None) -> None:
    if parent is None or not parent.container._container_inputs_sealed:
        return
    missing = [
        slot.description
        for slot in _plans._required_container_slots(plan)
        if slot.key not in parent.container._provisions
    ]
    if missing:
        raise ContainerBuildError(
            "Overlay requires unprovided sealed container slots: " + "; ".join(missing),
            code="overlay-missing-container-slot",
        )


def _requires_async(activator_class: type, implementation: Any) -> bool:
    if activator_class in (legacy.AsyncFactoryActivator, legacy.AsyncGeneratorActivator):
        return True
    wrapped = getattr(implementation, "__wrapped__", None)
    return wrapped is not None and (inspect.iscoroutinefunction(wrapped) or inspect.isasyncgenfunction(wrapped))


def _registration_activation(registration: legacy._Registration) -> ComponentActivation:
    if registration.is_instance:
        return ComponentActivation.instance
    if constructor_type(registration.implementation) is not None:
        return ComponentActivation.constructor
    return ComponentActivation.factory


def _callable_activation(implementation: Any) -> ComponentActivation:
    return (
        ComponentActivation.constructor if constructor_type(implementation) is not None else ComponentActivation.factory
    )


def _manages_cleanup(activator_class: type, implementation: Any) -> bool:
    if activator_class in (legacy.GeneratorActivator, legacy.AsyncGeneratorActivator):
        return True
    wrapped = getattr(implementation, "__wrapped__", None)
    return wrapped is not None and (inspect.isgeneratorfunction(wrapped) or inspect.isasyncgenfunction(wrapped))


def _provider_request(annotation: Any) -> tuple[typing.Literal["sync", "async"], Any | None] | None:
    """Return a provider's invocation mode and target without accepting lookalikes."""

    origin = get_origin(annotation)
    provider_type = annotation if origin is None else origin
    if provider_type not in (Provider, AsyncProvider, ManagedProvider, AsyncManagedProvider):
        return None
    arguments = get_args(annotation)
    target = arguments[0] if len(arguments) == 1 else None
    return ("sync" if provider_type in (Provider, ManagedProvider) else "async"), target


def _managed_async_cleanup(component: Component) -> bool:
    """Known acquisition-owned async cleanup, including ordinary deferred providers."""
    if component.kind in (ComponentKind.managed_provider, ComponentKind.per_call_handle):
        return False
    if component.requires_async and component.manages_cleanup and component.cleanup_owner is RuntimeOwnerKind.scope:
        return True
    return any(
        _managed_async_cleanup(child)
        for child in (*component.dependencies, *component.pre_configurations, *component.decorators)
    )


def _is_managed_provider(annotation: Any) -> bool:
    return (get_origin(annotation) or annotation) in (ManagedProvider, AsyncManagedProvider)


def _provider_target_collection(target: Any) -> tuple[type, Any] | None:
    origin = get_origin(target)
    arguments = get_args(target)
    if origin not in (list, tuple, set) or not arguments:
        return None
    if origin is tuple and (len(arguments) != 2 or arguments[1] is not Ellipsis):
        return None
    if origin in (list, set) and len(arguments) != 1:
        return None
    return origin, arguments[0]


@dataclass(frozen=True, slots=True)
class _CompilerFrame:
    label: Any
    lifespan: legacy.Lifespan
    owner_token: str
    kind: ComponentKind
    component: Component


@dataclass(frozen=True, slots=True)
class _EligibilityPreview:
    id: str
    service_type: Any
    name: str | None
    tags: tuple[legacy.Tag, ...]
    parent: Component | None

    @property
    def generic_mapping(self) -> GenericTypeMap:
        return GenericTypeMap(self.service_type)

    def has_tag(self, name: str, value: str | None = None) -> bool:
        return any(tag.name == name and (value is None or tag.value == value) for tag in self.tags)


@dataclass(frozen=True, slots=True)
class _CompiledCandidate:
    component: Component
    step: _Step
    origin: _Origin
    eligible: bool
    reason_codes: tuple[str, ...]
    reason: str
    source_registration_id: str | None = None
    source_layer: _Layer | None = None
    parent_precedence: int | None = None
    preference: ComponentPreference | None = None
    preference_view: tuple[Any, str | None, tuple[legacy.Tag, ...]] | None = None
    is_fallback: bool = False


_ScalarDefinitionTier = typing.Literal["exact", "pattern", "open"]


@dataclass(frozen=True, slots=True)
class _ScalarCandidateDetails:
    definition: Any
    source_registration: legacy._Registration
    source_request: Any
    tier: _ScalarDefinitionTier


def _scalar_generic_binding(request: Any, bindings: GenericTypeMap) -> Any:
    """Spell omitted or defaulted generic arguments with their visible bindings."""
    alias_origin = get_origin(request)
    origin = alias_origin or request
    parameters = getattr(origin, "__parameters__", ())
    if not isinstance(parameters, tuple) or not parameters:
        return request
    if any(not isinstance(parameter, TypeVar) for parameter in parameters):
        return request
    effective = tuple(bindings.get(parameter, _NO_TYPEVAR_DEFAULT) for parameter in parameters)
    if any(value is _NO_TYPEVAR_DEFAULT for value in effective):
        return request
    arguments = get_args(request)
    if arguments == effective:
        return request
    if alias_origin is not None and (
        len(arguments) != len(parameters)
        or not _same_generic_key(request, _rebuild_type(origin, arguments))
        or any(
            argument != value
            and argument is not parameter
            and not (
                argument is getattr(parameter, "__default__", _NO_TYPEVAR_DEFAULT) and _typevar_identities(argument)
            )
            for argument, parameter, value in zip(arguments, parameters, effective, strict=True)
        )
    ):
        return request
    specialized = _rebuild_type(origin, effective)
    if (
        get_origin(specialized) is origin
        and get_args(specialized) == effective
        and (alias_origin is None or type(specialized) is type(request))
        and GenericTypeMap(specialized) == bindings
    ):
        return specialized
    return request


def _scalar_source_binding(registration: legacy._Registration, request: Any) -> Any:
    """Use a service key only when the conversion preserves the source specialization."""
    service = registration.service_type
    source = get_origin(request) or request
    contract = get_origin(service) or service
    if source is not contract and source is not constructor_type(registration.implementation):
        return request
    try:
        observed = GenericTypeMap(request)
        source_view = _scalar_generic_binding(request, observed)
        if source is contract:
            return source_view
        source_positions = _positional_specializations(source_view, observed)
        projection = _project_service_type(source_view, service, preserve_positional=True)
        binding = _scalar_generic_binding(service if projection is None else projection, observed)
        if GenericTypeMap(binding) != observed:
            return request
        service_positions = _positional_specializations(binding, observed)
        if projection is not None and (projected := service_positions.get(contract)) is not None:
            # A nominal path can carry the same positional specialization to
            # the contract. All other inherited positions must still match.
            for origin, positional in tuple(source_positions.items()):
                if (
                    origin is not contract
                    and contract in origin.__mro__
                    and _same_generic_key(_rebase_positional_alias(positional, contract), projected)
                ):
                    del source_positions[origin]
                    source_positions.setdefault(contract, projected)
        if source_positions.keys() != service_positions.keys() or any(
            not _same_generic_key(positional, service_positions[origin])
            for origin, positional in source_positions.items()
        ):
            return request
    except MemoryError:
        raise
    except Exception:
        # Optional proof can invoke a custom alias constructor or equality.
        return request
    return binding


def _scalar_definition_tier(definition: Any, service_type: Any, *, explicit_pattern: bool) -> _ScalarDefinitionTier:
    if definition == service_type:
        return "exact"
    arguments = get_args(definition)
    if not arguments:
        return "open"
    if explicit_pattern:
        return "pattern"
    # An open generic alias can spell its public key as Service[T]. Only
    # constraints, repeated variables, or concrete structure narrow its domain.
    if all(
        isinstance(argument, TypeVar) and not argument.__constraints__ and argument.__bound__ in (None, object)
        for argument in arguments
    ) and len(set(arguments)) == len(arguments):
        return "open"
    return "pattern"


def _frame_description(frame: _CompilerFrame, name: Callable[[Any], str] = qualified_name) -> str:
    label = name(frame.label)
    if frame.kind is ComponentKind.pre_configuration:
        return f"Pre-configuration {label}"
    owner = "Singleton" if frame.lifespan == legacy.Lifespan.singleton else "Scoped"
    return f"{owner} {label}"


@dataclass(frozen=True, slots=True)
class _InvariantSubplan:
    component: Component
    step: _Step
    # Retain the actual registrations, including unselected alternatives. Identity
    # keys must not be recycled, and a cache hit must not conceal a stack cycle.
    registrations: tuple[legacy._Registration, ...]


class _ActivationTemplateCache:
    """Retain opaque closures; weakly reuse only unobservable scalar carriers.

    One native dictionary preserves key lookup behavior for strong fallbacks.
    Weak callbacks accept only library-known keys and never hash a step/value.
    """

    def __init__(self) -> None:
        self._entries: dict[tuple[Any, ...], _RegistrationStep | weakref.ReferenceType[_RegistrationStep]] = {}
        self._reference = weakref.ref(self)

    def get(self, key: tuple[Any, ...]) -> _RegistrationStep | None:
        value: Any = self._entries.get(key)
        return value() if type(value) is weakref.ReferenceType else value

    def __setitem__(self, key: tuple[Any, ...], step: _RegistrationStep) -> None:
        if not _scalar_activation_closure(step) or not _activation_key_is_inert(key):
            self._entries[key] = step
            return
        owner = self._reference

        def remove(reference: weakref.ReferenceType[_RegistrationStep]) -> None:
            cache = owner()
            # Ignore a delayed callback if a newer entry replaced this key.
            if cache is not None and cache._entries.get(key) is reference:
                del cache._entries[key]

        self._entries[key] = weakref.ref(step, remove)


def _activation_key_is_inert(key: tuple[Any, ...]) -> bool:
    """Extra weakref-removal lookups must never execute application key methods."""
    # Literal/sequence keys contain display metadata, which callbacks can
    # change from application string subclasses to plain strings. Keep that
    # entire grammar strong, including keys whose current leaves look inert.
    if type(key) is not tuple or len(key) != 8 or not _activation_type_key_is_stable(key[2]):
        return False
    pending = [key]
    while pending:
        part = pending.pop()
        kind = type(part)
        if kind is tuple:
            pending.extend(part)
        elif kind is int or kind is str or kind is bool or part is None:
            continue
        elif part is _TransientRegistrationStep or part is _PerResolutionRegistrationStep:
            continue
        elif part is _ScopedRegistrationStep or part is _SingletonRegistrationStep:
            continue
        elif kind is _CleanupOwnerDescriptor:
            if not (
                part.kind is RuntimeOwnerKind.none
                or part.kind is RuntimeOwnerKind.scope
                or part.kind is RuntimeOwnerKind.singleton
            ):
                return False
            pending.append(part.owner_token)
        else:
            return False
    return True


def _activation_type_key_is_stable(key: Any) -> bool:
    """Accept only identity-based branches of the existing runtime type key."""
    pending = [key]
    while pending:
        part = pending.pop()
        if type(part) is not tuple or not part:
            return False
        tag = part[0]
        tag_type = type(tag)
        if tag_type is not str:
            return False
        if tag == "object" or tag == "typevar":
            identity_type = type(part[1]) if len(part) == 2 else None
            if identity_type is not int:
                return False
        elif tag == "generic":
            if len(part) != 3:
                return False
            identity_type, arguments_type = type(part[1]), type(part[2])
            if identity_type is not int or arguments_type is not tuple:
                return False
            pending.extend(part[2])
        else:
            return False
    return True


def _scalar_activation_closure(step: _Step) -> bool:
    """Inspect exact immutable library carriers, never application contents.

    No persistent eligibility memo: it would need its own identity/lifetime
    guards and could itself retain the closure this cache is intended to release.
    """
    pending = [step]
    seen: set[int] = set()
    while pending:
        current = pending.pop()
        identity = id(current)
        if identity in seen:
            continue
        seen.add(identity)
        kind = type(current)
        if kind is _ValueStep:
            value_type = type(cast(_ValueStep, current).value)
            if not (
                value_type is type(None)
                or value_type is bool
                or value_type is int
                or value_type is float
                or value_type is complex
                or value_type is str
                or value_type is bytes
            ):
                return False
        elif (
            kind is _TransientRegistrationStep
            or kind is _PerResolutionRegistrationStep
            or kind is _ScopedRegistrationStep
            or kind is _SingletonRegistrationStep
        ):
            current = cast(_RegistrationStep, current)
            if current.decorators or current.pre_configurations:
                return False
            pending.extend(item.step for item in current.dependencies)
        else:
            return False
    return True


_EMPTY_EVIDENCE: Mapping[Any, Any] = types.MappingProxyType({})
_EMPTY_OCCURRENCES: frozenset[int] = frozenset()
_EMPTY_IDS: frozenset[str] = frozenset()
_EMPTY_SERVICE_GROUPS: frozenset[ServiceGroup] = frozenset()


@dataclass(frozen=True, slots=True)
class _Outcome:
    error: BaseException | None = None


class _Coordinator:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._in_flight: dict[str, concurrent.futures.Future[_Outcome]] = {}

    def begin(self, key: str) -> tuple[concurrent.futures.Future[_Outcome], bool]:
        with self._lock:
            if key in self._in_flight:
                return self._in_flight[key], False
            future: concurrent.futures.Future[_Outcome] = concurrent.futures.Future()
            self._in_flight[key] = future
            return future, True

    def finish(
        self,
        key: str,
        future: concurrent.futures.Future[_Outcome],
        error: BaseException | None = None,
    ) -> None:
        with self._lock:
            if self._in_flight.get(key) is future:
                del self._in_flight[key]
        future.set_result(_Outcome(error))


class _RuntimeOwner:
    def __init__(self) -> None:
        self._singletons: dict[str, Any] = {}
        self._coordinator = _Coordinator()
        self._finalizers: list[Callable[..., Any]] = []
        self._closed = False
        self._close_lock = threading.Lock()

    def _ensure_owner_open(self) -> None:
        if self._closed:
            raise ScopeClosedError("The runtime ownership boundary is closed")

    def _add_finalizer(self, finalizer: Callable[..., Any]) -> None:
        with self._close_lock:
            self._ensure_owner_open()
            self._finalizers.append(finalizer)

    @staticmethod
    def _raise_cleanup_failures(failures: list[BaseException]) -> None:
        if not failures:
            return
        if len(failures) == 1:
            raise failures[0]
        if all(isinstance(error, Exception) for error in failures):
            raise ExceptionGroup("Multiple resource finalizers failed", cast(list[Exception], failures))
        raise BaseExceptionGroup("Multiple resource finalizers failed", failures)

    def _begin_close(self) -> tuple[Callable[..., Any], ...]:
        with self._close_lock:
            if self._closed:
                return ()
            self._closed = True
            finalizers = tuple(reversed(self._finalizers))
            self._finalizers.clear()
            return finalizers

    def _close(self) -> None:
        failures: list[BaseException] = []
        for finalizer in self._begin_close():
            try:
                result = finalizer()
                if inspect.isawaitable(result):
                    close = getattr(result, "close", None)
                    if callable(close):
                        close()
                    raise RuntimeError("Async finalizer requires async context management")
            except BaseException as error:
                failures.append(error)
        self._raise_cleanup_failures(failures)

    async def _close_async(self) -> None:
        failures: list[BaseException] = []
        for finalizer in self._begin_close():
            try:
                result = finalizer()
                if inspect.isawaitable(result):
                    await result
            except BaseException as error:
                failures.append(error)
        self._raise_cleanup_failures(failures)


def _provider_selection_component(component: Component) -> Component:
    """Expose the frozen target to filters, not the synthetic provider handle."""

    if component.kind not in (ComponentKind.provider, ComponentKind.managed_provider) or not component.dependencies:
        return component
    target = component.dependencies[0]
    return target if target.kind is not ComponentKind.collection else component


def _issue_failure_evidence(issue: BuildIssue) -> FailureEvidence:
    origin = issue._origin
    return FailureEvidence(
        "validation" if origin is not None and origin.kind == "validation-rule" else "compile",
        issue.root or "composition",
        issue.code,
        boundary=None if origin is None else origin.boundary,
        layer=None if origin is None else origin.layer,
        source_location=_source_evidence(None if origin is None else origin.location),
        witness=issue.path,
    )


def _build_error_code(error: BaseException) -> str:
    if isinstance(error, ContainerBuildError) and error.code is not None:
        return error.code
    # Exceptions from user filters, derivations, and factories may implement a
    # hostile __str__/__repr__.  Error classification must never execute it.
    return "compile-error"


def _safe_error_message(error: BaseException) -> str:
    """Return a stable message without inspecting arbitrary exception text."""
    if isinstance(error, ContainerBuildError) and error.args and isinstance(error.args[0], str):
        return error.args[0]
    return f"Compilation failed [{_build_error_code(error)}]."


def _static_instance_implementation_type(instance: Any) -> Any:
    """Read only genuine stored generic aliases, without invoking user attributes."""
    implementation_type = type(instance)
    alias = inspect.getattr_static(instance, "__orig_class__", None)
    # Inspect arbitrary metadata only after checking its concrete runtime type:
    # even isinstance/get_origin can consult an object's custom __class__.
    alias_type = type(alias)
    if alias_type is types.GenericAlias or alias_type is type(typing.List[int]):
        if get_origin(alias) is implementation_type:
            return alias
    return implementation_type


def _warmup_build_error(code: str, service: str, source: _Source | None, *, plan: str | None = None):
    if not _analysis_active():
        return ContainerBuildError("Warm-up target cannot be bound", code=code, path=(service,))
    if not _analysis_active():
        return ContainerBuildError("Invalid warm-up declaration.", code=code, path=(service,))
    issue = BuildIssue(
        code,
        IssueSeverity.error,
        "Warm-up declaration cannot select a unique resolvable singleton.",
        root=plan,
        path=(service,),
    )
    evidence = FailureEvidence(
        "warmup", service, "Invalid warm-up declaration.", source_location=_source_evidence(source)
    )
    return ContainerBuildError(report=VerificationReport((issue,), _evidence=(evidence,)), evidence=(evidence,))


def _warmup_async_cleanup(component: Component) -> bool:
    # Deferred acquisitions are outside the target's initialization boundary.
    if component.kind in (ComponentKind.provider, ComponentKind.managed_provider, ComponentKind.per_call_handle):
        return False
    if component.requires_async and component.manages_cleanup:
        return True
    return any(
        _warmup_async_cleanup(child)
        for child in (*component.dependencies, *component.pre_configurations, *component.decorators)
    )


def _compile_warmup_plans(
    plan: _ExecutionPlan, budget_state: _BudgetState | None = None, *, blueprint: _Blueprint
) -> _ExecutionPlan:
    if not any(layer.warmup_declarations for layer in blueprint.layers):
        return plan
    steps: dict[str, tuple[_RootPlan, ...]] = {}
    infos: list[WarmupPlanInfo] = []
    layer_ranks = {layer.owner_token: index for index, layer in enumerate(blueprint.layers)}
    layer_ranks.update({boundary.layer.owner_token: boundary.root_layer_offset for boundary in blueprint.boundaries})
    for layer in blueprint.layers:
        for declaration, source in layer.warmup_declarations:
            selected: list[_RootPlan] = []
            targets: list[WarmupTargetInfo] = []
            seen: set[tuple[Any, ...]] | None = set() if _analysis_active() else None
            for target in declaration.targets:
                service_type = normalize_type_alias(target.service_type)
                service = qualified_name(service_type)
                try:
                    filtered = []
                    for root in plan.roots.get(service_type, ()):
                        if budget_state is not None:
                            budget_state.admit(
                                "preparation_operations",
                                "warm-up compilation",
                                path=(service,),
                                origin=replace(_synthetic_origin(), location=source),
                            )
                        matched = target.filter(root.component)
                        if inspect.isawaitable(matched):
                            if inspect.iscoroutine(matched):
                                matched.close()
                            raise TypeError("Warm-up filters must be synchronous")
                        if matched:
                            filtered.append(root)
                    matches = _preferred_root_plans(filtered)
                except MemoryError:
                    raise
                except Exception:
                    raise _warmup_build_error("warmup-invalid-target", service, source, plan=declaration.name) from None
                if matches:
                    nearest = min(layer_ranks.get(getattr(root.step, "owner_token", None), 0) for root in matches)
                    matches = tuple(
                        root
                        for root in matches
                        if layer_ranks.get(getattr(root.step, "owner_token", None), 0) == nearest
                    )
                if not matches:
                    raise _warmup_build_error("warmup-missing-component", service, source, plan=declaration.name)
                if len(matches) != 1:
                    raise _warmup_build_error("warmup-ambiguous-component", service, source, plan=declaration.name)
                root = matches[0]
                if _analysis_active() and root.component.lifespan != "singleton":
                    _analysis_issue(
                        _warmup_build_error("warmup-non-singleton-target", service, source, plan=declaration.name)
                    )
                # Steps may contain unhashable fields; executable identity is internal only.
                if seen is not None:
                    identity = (getattr(root.step, "owner_token", None), root.component.id)
                    if identity in seen:
                        _analysis_issue(
                            _warmup_build_error("warmup-duplicate-target", service, source, plan=declaration.name)
                        )
                    seen.add(identity)
                selected.append(root)
                targets.append(
                    WarmupTargetInfo(
                        service,
                        qualified_name(root.component.implementation_type),
                        f"component:{root.component.occurrence_id}",
                        not root.step.sync_supported or _warmup_async_cleanup(root.component),
                        _source_evidence(source) if _analysis_active() else None,
                    )
                )
            steps[declaration.name] = tuple(selected)
            infos.append(WarmupPlanInfo(declaration.name, tuple(targets)))
    return replace(
        plan,
        warmup_steps=types.MappingProxyType(steps),
        warmup_infos=tuple(infos),
        warmup_fingerprint=plan.identity,
    )


def _declared_entry_point_labels(blueprint: _Blueprint) -> tuple[tuple[str | None, str], ...]:
    return tuple(
        dict.fromkeys(
            (
                *((None, qualified_name(entry.service_type)) for entry in blueprint.entrypoints),
                *(
                    (boundary.name, qualified_name(entry.service_type))
                    for boundary in blueprint.boundaries
                    for entry in boundary.layer.entrypoints
                ),
            )
        )
    )


def _compile_execution(
    blueprint: _Blueprint,
    *,
    composition: Composition | None = None,
    profile: CompilationProfiler | None = None,
    build_args: Mapping[str, Any] = _EMPTY_BUILD_ARGS,
    budget_state: _BudgetState | None = None,
    anchored_singleton_steps: dict[tuple[str, tuple[Any, ...]], _RegistrationStep] | None = None,
    anchored_pre_configuration_steps: dict[str, _CompiledPreConfiguration] | None = None,
    anchored_owner_tokens: frozenset[str] = frozenset(),
    inherited_graph_sidecars: Mapping[_ComponentGraph, _GraphExplanationSidecars] = types.MappingProxyType({}),
    provider_roots: tuple[Any, ...] | None = None,
) -> _ExecutionPlan:
    blueprint, _ = _prepare_compilation(
        blueprint,
        build_args=build_args,
        profile=profile,
        budget_state=budget_state,
        anchored_singleton_steps=anchored_singleton_steps,
        anchored_pre_configuration_steps=anchored_pre_configuration_steps,
        anchored_owner_tokens=anchored_owner_tokens,
        inherited_graph_sidecars=inherited_graph_sidecars,
        diagnostics=False,
        explain_metadata=False,
        provider_roots=provider_roots,
    )
    compiler = _Compiler(
        blueprint,
        build_args=build_args,
        profile=profile,
        budget_state=budget_state,
        anchored_singletons=anchored_singleton_steps,
        anchored_pre_configurations=anchored_pre_configuration_steps,
        anchored_owner_tokens=anchored_owner_tokens,
        inherited_graph_sidecars=inherited_graph_sidecars,
        diagnostics=False,
        explain_metadata=False,
        provider_roots=provider_roots,
    )
    try:
        plan = (
            compiler.compile_execution()
            if profile is None
            else profile.call("primary compilation", "phase", compiler.compile_execution, attempt="primary")
        )
        plan = _compile_warmup_plans(plan, budget_state, blueprint=blueprint)
        plan = (
            _plans._finalize_execution(plan)
            if profile is None
            else profile.call("runtime graph finalization", "graph freezing", _plans._finalize_execution, plan)
        )
        if composition is not None:
            composition._seal(blueprint, plan.identity, plan.build_args)
        return plan
    except MemoryError:
        raise
    except Exception as error:
        if isinstance(error, ContainerBuildError):
            raise ContainerBuildError(_safe_error_message(error), code=error.code, path=error.path) from None
        if getattr(compiler, "_callback_failure_path", ()):
            raise ContainerBuildError(
                _safe_error_message(error), code="compile-error", path=compiler._callback_failure_path
            ) from None
        raise


class _RuntimeResolutionContext:
    __slots__ = ("active", "resolution_cache", "registration_stack", "scope")

    def __init__(self, scope: Scope):
        self.scope = scope
        self.active = True
        self.resolution_cache: dict[str, Any] = {}
        self.registration_stack: list[_RegistrationStep] = []

    def ensure_active(self) -> None:
        self.scope._ensure_open()
        if not self.active:
            raise ScopeClosedError("This resolution context is no longer active")

    def finish(self) -> None:
        self.active = False
        self.resolution_cache.clear()

    def resolve_root(self, service_type: Any, filter: ComponentFilter) -> Any:
        collection = _collection_request(service_type)
        if collection is not None:
            return self._resolve_collection(service_type, collection, filter)
        plan = self.scope._select_root(service_type, filter)
        if not plan.step.sync_supported:
            raise RuntimeError(f"{service_type!r} requires resolve_async()")
        return plan.step.resolve(self)

    def _resolve_collection(self, service_type: Any, collection: tuple[type, Any], filter: ComponentFilter) -> Any:
        collection_type, element_type = collection
        plans = self.scope._select_roots(element_type, filter)
        if not all(plan.step.sync_supported for plan in plans):
            raise RuntimeError(f"{service_type!r} requires resolve_async()")
        return collection_type(plan.step.resolve(self) for plan in plans)

    async def resolve_root_async(self, service_type: Any, filter: ComponentFilter) -> Any:
        collection = _collection_request(service_type)
        if collection is not None:
            return await self._resolve_collection_async(collection, filter)
        return await self.scope._select_root(service_type, filter).step.resolve_async(self)

    async def _resolve_collection_async(self, collection: tuple[type, Any], filter: ComponentFilter) -> Any:
        collection_type, element_type = collection
        plans = self.scope._select_roots(element_type, filter)
        values = await asyncio.gather(*(plan.step.resolve_async(self) for plan in plans))
        return collection_type(values)

    def assert_allowed(self, step: _RegistrationStep) -> None:
        registration = step.registration
        for active in self.registration_stack:
            if active.registration is registration:
                raise RuntimeError(f"Circular component activation for {registration.service_type!r}")

    def add_finalizer(
        self,
        owner: _CleanupOwnerDescriptor,
        finalizer: Callable[..., Any],
    ) -> None:
        if owner.kind is RuntimeOwnerKind.scope:
            self.scope._add_finalizer(finalizer)
            return
        if owner.kind is RuntimeOwnerKind.singleton and owner.owner_token is not None:
            self.scope._owners[owner.owner_token]._add_finalizer(finalizer)
            return
        raise RuntimeError("unsafe-cleanup-owner: compiled activation has no cleanup owner")


class _ManagedResolutionContext(_RuntimeResolutionContext):
    __slots__ = ()

    def _provider_for_plan(self, original: _RootPlan, annotation: Any) -> Any:
        if _is_managed_provider(annotation):
            return original.step.resolve(self)
        mode, target = cast(tuple[str, Any], _provider_request(annotation))
        frozen = self.scope._plan.managed_provider_roots[AsyncManagedProvider[target]]
        selected = next(
            candidate
            for candidate in frozen
            if (
                _provider_target_collection(target) is not None
                or candidate.component.dependencies[0].id == original.component.dependencies[0].id
            )
        )
        profile_key = _profile_key(original.step) if isinstance(self, _ObservedResolutionContext) else None
        return _FrozenContextProvider(self.scope, cast(_ProviderStep, selected.step).target, mode, profile_key)

    def resolve_root(self, service_type: Any, filter: ComponentFilter) -> Any:
        canonical = normalize_type_alias(service_type)
        collection = _collection_request(canonical)
        if collection is not None and _provider_request(collection[1]) is not None:
            collection_type, element_type = collection
            plans = self.scope._select_roots(element_type, filter)
            return collection_type(self._provider_for_plan(plan, element_type) for plan in plans)
        provider = _provider_request(canonical)
        if provider is None or _is_managed_provider(canonical):
            return super().resolve_root(service_type, filter)
        return self._provider_for_plan(self.scope._select_root(canonical, filter), canonical)

    async def resolve_root_async(self, service_type: Any, filter: ComponentFilter) -> Any:
        # Existing ResolutionContext root lookup is permitted, but its selected
        # targets use managed variants frozen at build, including nested collections.
        collection = _collection_request(service_type)
        if collection is not None:
            collection_type, element_type = collection
            if _provider_request(normalize_type_alias(element_type)) is not None:
                return self.resolve_root(service_type, filter)
            plans = self.scope._select_roots(element_type, filter)
            canonical_element = normalize_type_alias(element_type)
            managed_plans = self.scope._plan.managed_provider_roots.get(AsyncManagedProvider[canonical_element], ())
            targets = tuple(
                next(
                    cast(_ProviderStep, candidate.step).target
                    for candidate in managed_plans
                    if candidate.component.dependencies[0].id == plan.component.id
                )
                for plan in plans
            )
            values = await _managed_collection_values(target.resolve_async(self) for target in targets)
            return collection_type(values)
        if _provider_request(normalize_type_alias(service_type)) is not None:
            return self.resolve_root(service_type, filter)
        canonical = normalize_type_alias(service_type)
        plan = self.scope._select_root(AsyncManagedProvider[canonical], filter, managed=True)
        return await cast(_ProviderStep, plan.step).target.resolve_async(self)


class _PerCallResolutionContext(_RuntimeResolutionContext):
    __slots__ = ("captured_targets",)

    def __init__(self, scope: Scope):
        super().__init__(scope)
        self.captured_targets: list[Any] = []


class _TaskPerCallResolutionContext(_ManagedResolutionContext, _PerCallResolutionContext):
    __slots__ = ()


class _ObservedFinalizerAwaitable:
    """Record both awaited cleanup and rejection by synchronous owner close."""

    __slots__ = ("_value", "_profiler", "_key", "_start", "_finished")

    def __init__(self, value: Any, profiler: ResolutionProfiler, key: tuple[str, str], start: int | None):
        self._value = value
        self._profiler = profiler
        self._key = key
        self._start = start
        self._finished = False

    def __await__(self) -> Any:
        async def run() -> Any:
            try:
                value = await self._value
                self._profiler._safe_record(self._key, "completed")
                return value
            except BaseException as error:
                self._profiler._safe_record(
                    self._key, "cancelled" if isinstance(error, asyncio.CancelledError) else "failed"
                )
                raise
            finally:
                self._finished = True
                self._profiler._safe_duration(self._key, "cleanup", self._start)

        return run().__await__()

    def close(self) -> None:
        try:
            close = getattr(self._value, "close", None)
            if callable(close):
                close()
        finally:
            if not self._finished:
                self._finished = True
                self._profiler._safe_record(self._key, "failed")
                self._profiler._safe_duration(self._key, "cleanup", self._start)


class _ObservedResolutionContext(_RuntimeResolutionContext):
    __slots__ = ()

    def _resolve_observed_plan(self, plan: _RootPlan) -> Any:
        path = self.scope._profile_paths.get(plan.component.occurrence_id)
        if path is None:
            return plan.step.resolve(self)
        token = _CALLING_PROFILE_KEY.set((id(plan.step), (self.scope._profile_fingerprint, path)))
        try:
            return plan.step.resolve(self)
        finally:
            _CALLING_PROFILE_KEY.reset(token)

    async def _resolve_observed_plan_async(self, plan: _RootPlan) -> Any:
        path = self.scope._profile_paths.get(plan.component.occurrence_id)
        if path is None:
            return await plan.step.resolve_async(self)
        token = _CALLING_PROFILE_KEY.set((id(plan.step), (self.scope._profile_fingerprint, path)))
        try:
            return await plan.step.resolve_async(self)
        finally:
            _CALLING_PROFILE_KEY.reset(token)

    def resolve_root(self, service_type: Any, filter: ComponentFilter) -> Any:
        collection = _collection_request(service_type)
        if collection is not None:
            collection_type, element_type = collection
            plans = self.scope._select_roots(element_type, filter)
            if not all(plan.step.sync_supported for plan in plans):
                raise RuntimeError(f"{service_type!r} requires resolve_async()")
            return collection_type(self._resolve_observed_plan(plan) for plan in plans)
        plan = self.scope._select_root(service_type, filter)
        if not plan.step.sync_supported:
            raise RuntimeError(f"{service_type!r} requires resolve_async()")
        return self._resolve_observed_plan(plan)

    async def resolve_root_async(self, service_type: Any, filter: ComponentFilter) -> Any:
        collection = _collection_request(service_type)
        if collection is not None:
            collection_type, element_type = collection
            plans = self.scope._select_roots(element_type, filter)
            values = await asyncio.gather(*(self._resolve_observed_plan_async(plan) for plan in plans))
            return collection_type(values)
        return await self._resolve_observed_plan_async(self.scope._select_root(service_type, filter))

    def add_finalizer(self, owner: _CleanupOwnerDescriptor, finalizer: Callable[..., Any]) -> None:
        profiler = self.scope._profiler
        key = _FINALIZER_PROFILE_KEY.get()
        if key is None:
            key = (
                _profile_key(self.registration_stack[-1])
                if self.registration_stack
                else (self.scope._profile_fingerprint, "<owner cleanup>")
            )
        cleanup_key = (key[0], key[1] + " [cleanup]")

        def wrapped() -> Any:
            profiler._safe_record(cleanup_key, "attempts")
            timed = profiler._safe_choose_timing()
            token = _TIMED.set(timed)
            start = profiler._safe_clock()
            async_result = False
            try:
                result = finalizer()
                if inspect.isawaitable(result):
                    async_result = True
                    return _ObservedFinalizerAwaitable(result, profiler, cleanup_key, start)
                profiler._safe_record(cleanup_key, "completed")
                return result
            except BaseException as error:
                profiler._safe_record(
                    cleanup_key, "cancelled" if isinstance(error, asyncio.CancelledError) else "failed"
                )
                raise
            finally:
                if not async_result:
                    profiler._safe_duration(cleanup_key, "cleanup", start)
                _TIMED.reset(token)

        super().add_finalizer(owner, wrapped)


class _ObservedManagedResolutionContext(_ManagedResolutionContext, _ObservedResolutionContext):
    __slots__ = ()


class _ObservedPerCallResolutionContext(_ObservedResolutionContext, _PerCallResolutionContext):
    __slots__ = ()


class _ObservedTaskPerCallResolutionContext(_TaskPerCallResolutionContext, _ObservedResolutionContext):
    __slots__ = ()


class Scope(_RuntimeOwner):
    """An immutable runtime scope backed by a compiled component plan."""

    _owners: Mapping[str, _RuntimeOwner]
    _profiler: ResolutionProfiler
    _profile_fingerprint: str
    _profile_paths: dict[int, str]

    def __init__(
        self,
        plan: _ExecutionPlan,
        *,
        container: Container,
        parent: Scope | None,
        owners: Mapping[str, _RuntimeOwner],
        owned_token: str | None = None,
        inherit_scoped: bool = True,
    ) -> None:
        super().__init__()
        self._id: str | None = None
        self._plan = plan
        self.container = container
        self.parent = parent
        # Owner maps are complete at construction and shared by ordinary descendants.
        if owned_token is not None:
            overlay_owners = dict(owners)
            overlay_owners[owned_token] = self
            owners = overlay_owners
        self._owners = owners
        self._owned_token = owned_token
        self._inherit_scoped = inherit_scoped
        self._scoped: dict[str, Any] = {}
        self._provisions: dict[tuple[Any, ...], Any] = {}
        self._resolution_started = False

    def _ensure_open(self) -> None:
        if self._closed:
            raise ScopeClosedError("This scope is closed")

    @property
    def id(self) -> str:
        identifier = self._id
        if identifier is None:
            with _RUNTIME_ID_LOCK:
                identifier = self._id
                if identifier is None:
                    identifier = str(uuid4())
                    self._id = identifier
        return identifier

    @property
    def components(self) -> tuple[Component, ...]:
        return tuple(plan.component for plans in self._plan.roots.values() for plan in plans)

    @property
    def selected_registrations(self) -> tuple[RegistrationInfo, ...]:
        """Frozen registrations reachable from this scope's executable plans.

        Includes dependency-only and deferred selections and decorators, with
        closed constructor types. Excludes synthetic components, rejected
        candidates, and unexposed architecture-only boundary roots. Entries are
        deduplicated by registration ID and visible canonical service type in
        root/dependency traversal order. Available independently of explanation
        metadata and scope-builder support. Reading never resolves or compiles.
        """
        return self._plan.selected_registrations

    @property
    def warmup_plans(self) -> tuple[WarmupPlanInfo, ...]:
        """Frozen startup intent; reading this does not initialize services."""
        return self._plan.warmup_infos

    def _warmup_plan(self, name: str) -> tuple[WarmupPlanInfo, tuple[_RootPlan, ...]]:
        self._ensure_open()
        roots = self._plan.warmup_steps[name]
        info = next(info for info in self._plan.warmup_infos if info.name == name)
        if not self._resolution_started:
            self._start_resolution()
        return info, roots

    def warmup(self, name: str) -> WarmupReport:
        """Explicitly initialize a named plan, aggregating ordinary failures."""
        info, roots = self._warmup_plan(name)
        fingerprint = self._plan.warmup_fingerprint
        if info.requires_async:
            return WarmupReport(
                name,
                fingerprint,
                tuple(
                    WarmupResult(
                        target, "not_executed", code="warmup-requires-async" if target.requires_async else None
                    )
                    for target in info.targets
                ),
            )
        results: list[WarmupResult] = []
        observed = isinstance(self, _ObservedScopeMixin)
        for root, target in zip(roots, info.targets, strict=True):
            context = _ObservedResolutionContext(self) if observed else _RuntimeResolutionContext(self)
            try:
                if observed:
                    _observed_call(
                        self._profiler,
                        cast(_ObservedScopeMixin, self)._request_key(root.component.service_type),
                        lambda: cast(_ObservedResolutionContext, context)._resolve_observed_plan(root),
                    )
                else:
                    root.step.resolve(context)
            except Exception as error:
                results.append(WarmupResult(target, "failed", qualified_name(type(error)), "warmup-activation-failed"))
            else:
                results.append(WarmupResult(target, "succeeded"))
            finally:
                context.finish()
        return WarmupReport(name, fingerprint, tuple(results))

    async def warmup_async(self, name: str) -> WarmupReport:
        """Await a named plan in declaration order using normal singleton owners."""
        info, roots = self._warmup_plan(name)
        fingerprint = self._plan.warmup_fingerprint
        results: list[WarmupResult] = []
        observed = isinstance(self, _ObservedScopeMixin)
        for root, target in zip(roots, info.targets, strict=True):
            context = _ObservedResolutionContext(self) if observed else _RuntimeResolutionContext(self)
            try:
                if observed:
                    await _observed_call_async(
                        self._profiler,
                        cast(_ObservedScopeMixin, self)._request_key(root.component.service_type),
                        lambda: cast(_ObservedResolutionContext, context)._resolve_observed_plan_async(root),
                    )
                else:
                    await root.step.resolve_async(context)
            except Exception as error:
                results.append(WarmupResult(target, "failed", qualified_name(type(error)), "warmup-activation-failed"))
            else:
                results.append(WarmupResult(target, "succeeded"))
            finally:
                context.finish()
        return WarmupReport(name, fingerprint, tuple(results))

    @property
    def build_args(self) -> Mapping[str, Any]:
        """Immutable user inputs supplied for this plan's compilation."""

        return self._plan.build_args

    @property
    def ensured_import_modules(self) -> tuple[str, ...]:
        """Concrete module names explicitly imported for subclass discovery."""

        return self._plan.ensured_import_modules

    def has_component(self, service_type: Any, filter: ComponentFilter = default_component_filter) -> bool:
        """Return whether the frozen plan contains a matching root component."""

        plans = self._plan.roots.get(service_type)
        if plans is None:
            plans = self._plan.provider_roots.get(service_type)
        if plans is None:
            canonical_type = normalize_type_alias(service_type)
            if canonical_type is service_type:
                return False
            return self.has_component(canonical_type, filter)
        return any(filter(_provider_selection_component(plan.component)) for plan in plans)

    def has_slot(self, service_type: Any, name: str | None = None, *, binding: str | None = None) -> bool:
        """Whether a matching declared input exists (without checking its value)."""
        canonical = (
            service_type
            if any(slot.service_type == service_type for slot in self._plan.slot_inputs)
            else normalize_type_alias(service_type)
        )
        return any(
            slot.service_type == canonical
            and ((binding is None and slot.name == name) or (binding is not None and slot.binding == binding))
            for slot in self._plan.slot_inputs
        )

    def has_scope_slot(self, service_type: Any, name: str | None = None) -> bool:
        """Whether a scoped input with this canonical type and name is declared."""
        canonical = (
            service_type
            if any(slot.service_type == service_type for slot in self._plan.slot_inputs)
            else normalize_type_alias(service_type)
        )
        return any(
            slot.service_type == canonical and slot.name == name and slot.scope == "scoped"
            for slot in self._plan.slot_inputs
        )

    def has_provision(self, service_type: Any, name: str | None = None, *, binding: str | None = None) -> bool:
        """Whether the uniquely identified input has a supplied local or inherited value."""
        if not self.has_slot(service_type, name, binding=binding):
            return False
        slot = self._slot_input(service_type, name, binding)
        try:
            self._find_provision(slot)
        except ScopeProvisionError:
            return False
        return True

    def _select_root(self, service_type: Any, filter: ComponentFilter, *, managed: bool = False) -> _RootPlan:
        self._ensure_open()
        if filter is default_component_filter and not managed:
            plan = self._plan.default_roots.get(service_type)
            if plan is not None:
                if not self._resolution_started:
                    self._start_resolution()
                return plan

        # The plan's keys are already canonical. Normalize only unknown spellings,
        # never a known key whose candidates were rejected by the caller's filter.
        plans = self._plan.managed_provider_roots.get(service_type) if managed else self._plan.roots.get(service_type)
        if plans is None and not managed:
            plans = self._plan.provider_roots.get(service_type)
        if plans is None and (service_type, None) not in self._plan.slots:
            canonical_type = normalize_type_alias(service_type)
            if canonical_type is not service_type:
                return self._select_root(canonical_type, filter, managed=managed)

        if not self._resolution_started:
            self._start_resolution()
        if plans is not None and filter is default_component_filter:
            plan = next((candidate for candidate in plans if candidate.component.name is None), None)
            if plan is not None:
                return plan
        elif plans is not None:
            for plan in plans:
                if _root_slot_input(plan) is None and filter(_provider_selection_component(plan.component)):
                    return plan
            matching = _preferred_root_plans(
                plan
                for plan in plans
                if _root_slot_input(plan) is not None and filter(_provider_selection_component(plan.component))
            )
            if len(matching) > 1:
                raise ScopeProvisionError(f"Ambiguous root slot selection for {service_type!r}")
            if matching:
                return matching[0]
        if (service_type, None) in self._plan.slots:
            raise ScopeProvisionError(f"Scope slot {service_type!r} has no provided value")
        raise CannotResolveError(service_type)

    def _select_roots(self, service_type: Any, filter: ComponentFilter) -> tuple[_RootPlan, ...]:
        self._ensure_open()
        if filter is default_component_filter:
            plans = self._plan.default_root_groups.get(service_type)
            if plans is not None:
                if not self._resolution_started:
                    self._start_resolution()
                return plans
            # Default collection selection does not synthesize groups of providers.
            if service_type in self._plan.provider_roots:
                if not self._resolution_started:
                    self._start_resolution()
                return ()
        else:
            plans = self._plan.roots.get(service_type)
            if plans is None:
                plans = self._plan.provider_roots.get(service_type)
            if plans is not None:
                if not self._resolution_started:
                    self._start_resolution()
                ordinary = tuple(
                    plan
                    for plan in plans
                    if not plan.is_fallback
                    and _root_slot_input(plan) is None
                    and filter(_provider_selection_component(plan.component))
                )
                if ordinary:
                    return ordinary
                fallback = tuple(
                    plan
                    for plan in plans
                    if plan.is_fallback
                    and _root_slot_input(plan) is None
                    and filter(_provider_selection_component(plan.component))
                )
                return fallback or _preferred_root_plans(
                    plan
                    for plan in plans
                    if _root_slot_input(plan) is not None and filter(_provider_selection_component(plan.component))
                )
        if (service_type, None) not in self._plan.slots:
            canonical_type = normalize_type_alias(service_type)
            if canonical_type is not service_type:
                return self._select_roots(canonical_type, filter)
        if not self._resolution_started:
            self._start_resolution()
        return ()

    def resolve(
        self,
        service_type: TypeForm[TService],
        filter: ComponentFilter = default_component_filter,
    ) -> TService:
        self._ensure_open()
        if isinstance(service_type, type) and filter is default_component_filter:
            if not self._resolution_started:
                self._start_resolution()
            plan = self._plan.default_roots.get(service_type)
            if plan is None:
                if (service_type, None) in self._plan.slots:
                    raise ScopeProvisionError(f"Scope slot {service_type!r} has no provided value")
                raise CannotResolveError(service_type)
        elif filter is not default_component_filter:
            context = _RuntimeResolutionContext(self)
            try:
                return cast(TService, context.resolve_root(service_type, filter))
            finally:
                context.finish()
        else:
            collection = _collection_request(service_type)
            if collection is not None:
                context = _RuntimeResolutionContext(self)
                try:
                    return cast(TService, context._resolve_collection(service_type, collection, filter))
                finally:
                    context.finish()
            plan = self._select_root(service_type, filter)
        step = plan.step
        if not step.sync_supported:
            raise RuntimeError(f"{service_type!r} requires resolve_async()")
        if type(step) is _SingletonRegistrationStep:
            owner = self._owners[step.owner_token]
            if owner._closed:
                owner._ensure_owner_open()
            value = owner._singletons.get(step.registration.id, _CACHE_MISS)
            if value is not _CACHE_MISS:
                return cast(TService, value)
        elif type(step) is _ScopedRegistrationStep:
            found, value = self._find_scoped(step.registration.id)
            if found:
                return cast(TService, value)
        context = _RuntimeResolutionContext(self)
        try:
            return cast(TService, step.resolve(context))
        finally:
            context.finish()

    async def resolve_async(
        self,
        service_type: TypeForm[TService],
        filter: ComponentFilter = default_component_filter,
    ) -> TService:
        self._ensure_open()
        if isinstance(service_type, type) and filter is default_component_filter:
            if not self._resolution_started:
                self._start_resolution()
            plan = self._plan.default_roots.get(service_type)
            if plan is None:
                if (service_type, None) in self._plan.slots:
                    raise ScopeProvisionError(f"Scope slot {service_type!r} has no provided value")
                raise CannotResolveError(service_type)
        elif filter is not default_component_filter:
            context = _RuntimeResolutionContext(self)
            try:
                return cast(TService, await context.resolve_root_async(service_type, filter))
            finally:
                context.finish()
        else:
            collection = _collection_request(service_type)
            if collection is not None:
                context = _RuntimeResolutionContext(self)
                try:
                    return cast(TService, await context._resolve_collection_async(collection, filter))
                finally:
                    context.finish()
            plan = self._select_root(service_type, filter)
        step = plan.step
        if type(step) is _SingletonRegistrationStep:
            owner = self._owners[step.owner_token]
            if owner._closed:
                owner._ensure_owner_open()
            value = owner._singletons.get(step.registration.id, _CACHE_MISS)
            if value is not _CACHE_MISS:
                return cast(TService, value)
        elif type(step) is _ScopedRegistrationStep:
            found, value = self._find_scoped(step.registration.id)
            if found:
                return cast(TService, value)
        context = _RuntimeResolutionContext(self)
        try:
            return cast(TService, await step.resolve_async(context))
        finally:
            context.finish()

    def _slot_input(self, service_type: Any, name: str | None, binding: str | None) -> _SlotInput:
        canonical = (
            service_type
            if any(slot.service_type == service_type for slot in self._plan.slot_inputs)
            else normalize_type_alias(service_type)
        )
        matches = {
            slot.key: slot
            for slot in self._plan.slot_inputs
            if slot.service_type == canonical
            and ((binding is None and slot.name == name) or (binding is not None and slot.binding == binding))
        }
        if not matches:
            raise UndeclaredScopeSlotError(f"No slot declared for {service_type!r} named {name!r} binding {binding!r}")
        if len(matches) != 1:
            raise ScopeProvisionError(
                f"Ambiguous provision for {service_type!r} named {name!r}; specify binding: "
                + ", ".join(repr(slot.binding) for slot in matches.values())
            )
        return next(iter(matches.values()))

    def check_ready(self) -> None:
        """Report all missing required container inputs without activating or sealing values."""
        self._ensure_open()
        missing = [
            slot.description
            for slot in self._plan.required_container_slots
            if slot.key not in self.container._provisions
        ]
        if missing:
            raise ScopeProvisionError("Missing required container slots: " + "; ".join(missing))

    def _start_resolution(self) -> None:
        if self._resolution_started:
            return
        self.check_ready()
        self.container._container_inputs_sealed = True
        self._resolution_started = True

    def provide(
        self,
        service_type: TypeForm[TService],
        value: TService,
        name: str | None = None,
        *,
        binding: str | None = None,
    ) -> Scope:
        self._ensure_open()
        slot = self._slot_input(service_type, name, binding)
        if slot.scope == "container" and self is not self.container:
            raise ScopeProvisionError(f"Container slot {slot.description} must be provided on its owning container")
        if self._resolution_started or (slot.scope == "container" and self.container._container_inputs_sealed):
            raise ScopeProvisionError(f"Slot provisions are locked after resolution begins: {slot.description}")
        if slot.key in self._provisions:
            raise ScopeProvisionError(f"Slot {slot.description} was already provided")
        self._provisions[slot.key] = value
        return self

    def _find_provision(self, slot: _SlotInput) -> Any:
        key = slot.key
        if slot.scope == "container":
            if key in self.container._provisions:
                return self.container._provisions[key]
        else:
            scope: Scope | None = self
            while scope is not None:
                if key in scope._provisions:
                    return scope._provisions[key]
                scope = scope.parent
        raise ScopeProvisionError(f"Slot {slot.description} has no provided value")

    def _find_scoped(self, component_id: str) -> tuple[bool, Any]:
        if component_id in self._scoped:
            return True, self._scoped[component_id]
        if self._inherit_scoped and self.parent is not None:
            return self.parent._find_scoped(component_id)
        return False, None

    def new_scope(self) -> Scope:
        self._ensure_open()
        return Scope(
            self._plan,
            container=self.container,
            parent=self,
            owners=self._owners,
        )

    def __enter__(self) -> Scope:
        self._ensure_open()
        return self

    def __exit__(self, *_: Any) -> None:
        self._close()

    async def __aenter__(self) -> Scope:
        self._ensure_open()
        return self

    async def __aexit__(self, *_: Any) -> None:
        await self._close_async()


class Container(Scope):
    """The immutable root runtime and owner of root singletons."""

    def __init__(self, plan: _ExecutionPlan, root_owner_token: str):
        _RuntimeOwner.__init__(self)
        self._id: str | None = None
        self._plan = plan
        self.container = self
        self.parent = None
        self._owners = {root_owner_token: self}
        self._container_inputs_sealed = False
        self._owned_token = root_owner_token
        self._inherit_scoped = False
        self._scoped = {}
        self._provisions = {}
        self._resolution_started = False

    def new_scope(self) -> Scope:
        self._ensure_open()
        return Scope(
            self._plan,
            container=self,
            parent=self,
            owners=self._owners,
        )


class _ObservedProvider(_FrozenProvider):
    __slots__ = ("_profiler", "_profile_key")
    _profiler: ResolutionProfiler
    _profile_key: tuple[str, str]

    def __call__(self) -> Any:
        def call() -> Any:
            try:
                self._scope._ensure_open()
            except ScopeClosedError as error:
                raise ProviderScopeClosedError("The provider's bound scope is closed") from error
            context = _ObservedResolutionContext(self._scope)
            try:
                if not self._step.sync_supported:
                    raise RuntimeError("The provider target requires AsyncProvider")
                return self._step.resolve(context)
            finally:
                context.finish()

        return _observed_call(self._profiler, self._profile_key, call)


class _ObservedAsyncProvider(_FrozenAsyncProvider):
    __slots__ = ("_profiler", "_profile_key")
    _profiler: ResolutionProfiler
    _profile_key: tuple[str, str]

    async def __call__(self) -> Any:
        async def call() -> Any:
            try:
                self._scope._ensure_open()
            except ScopeClosedError as error:
                raise ProviderScopeClosedError("The provider's bound scope is closed") from error
            context = _ObservedResolutionContext(self._scope)
            try:
                return await self._step.resolve_async(context)
            finally:
                context.finish()

        return await _observed_call_async(self._profiler, self._profile_key, call)


class _ObservedProviderStep(_ProviderStep):
    __slots__ = ("_profile_key",)

    def resolve(self, context: _RuntimeResolutionContext) -> Any:
        scope = self._bound_scope(context)
        if self.mode == "sync":
            provider = _ObservedProvider(scope, self.target)
        else:
            provider = _ObservedAsyncProvider(scope, self.target)
        provider._profiler = context.scope._profiler
        provider._profile_key = _profile_key(self)
        return provider


def _observed_call(profiler: ResolutionProfiler, key: tuple[str, str], call: Callable[[], Any]) -> Any:
    timed = profiler._safe_choose_timing()
    token = _TIMED.set(timed)
    profiler._safe_in_flight(1)
    profiler._safe_record(key, "attempts")
    start = profiler._safe_clock()
    try:
        result = call()
        profiler._safe_record(key, "completed")
        return result
    except BaseException as error:
        profiler._safe_record(key, "cancelled" if isinstance(error, asyncio.CancelledError) else "failed")
        raise
    finally:
        profiler._safe_duration(key, "request", start)
        profiler._safe_in_flight(-1)
        _TIMED.reset(token)


async def _observed_call_async(profiler: ResolutionProfiler, key: tuple[str, str], call: Callable[[], Any]) -> Any:
    timed = profiler._safe_choose_timing()
    token = _TIMED.set(timed)
    profiler._safe_in_flight(1)
    profiler._safe_record(key, "attempts")
    start = profiler._safe_clock()
    try:
        result = await call()
        profiler._safe_record(key, "completed")
        return result
    except BaseException as error:
        profiler._safe_record(key, "cancelled" if isinstance(error, asyncio.CancelledError) else "failed")
        raise
    finally:
        profiler._safe_duration(key, "request", start)
        profiler._safe_in_flight(-1)
        _TIMED.reset(token)


class _ObservedScopeMixin:
    _context_type = _ObservedResolutionContext
    _profiler: ResolutionProfiler
    _profile_fingerprint: str
    _request_labels: dict[Any, str]
    _profile_paths: dict[int, str]

    def _install_observation(
        self, profiler: ResolutionProfiler, fingerprint: str, labels: dict[Any, str], paths: dict[int, str]
    ) -> None:
        self._profiler = profiler
        self._profile_fingerprint = fingerprint
        self._request_labels = labels
        self._profile_paths = paths

    def _request_key(self, service_type: Any) -> tuple[str, str]:
        label = self._request_labels.get(service_type)
        if label is None:
            canonical = normalize_type_alias(service_type)
            if canonical is not service_type:
                label = self._request_labels.get(canonical)
        if label is None:
            collection = _collection_request(service_type)
            if collection is not None:
                label = self._request_labels.get((get_origin(service_type), normalize_type_alias(collection[1])))
        return self._profile_fingerprint, label or "<unresolved request>"

    def resolve(self, service_type: TypeForm[TService], filter: ComponentFilter = default_component_filter) -> TService:
        scope = cast(Scope, self)
        key = self._request_key(service_type)

        def call() -> TService:
            context = self._context_type(scope)
            try:
                return cast(TService, context.resolve_root(service_type, filter))
            finally:
                context.finish()

        return cast(TService, _observed_call(self._profiler, key, call))

    async def resolve_async(
        self, service_type: TypeForm[TService], filter: ComponentFilter = default_component_filter
    ) -> TService:
        scope = cast(Scope, self)
        key = self._request_key(service_type)

        async def call() -> TService:
            context = self._context_type(scope)
            try:
                return cast(TService, await context.resolve_root_async(service_type, filter))
            finally:
                context.finish()

        return cast(TService, await _observed_call_async(self._profiler, key, call))

    def new_scope(self) -> Scope:
        scope = cast(Scope, self)
        scope._ensure_open()
        child = _ObservedScope(scope._plan, container=scope.container, parent=scope, owners=scope._owners)
        child._install_observation(self._profiler, self._profile_fingerprint, self._request_labels, self._profile_paths)
        return child

    def _close(self) -> None:
        owner = cast(_RuntimeOwner, self)
        if owner._closed:
            return
        key = (self._profile_fingerprint, "<owner cleanup>")
        self._profiler._safe_record(key, "attempts")
        token = _TIMED.set(self._profiler._safe_choose_timing())
        start = self._profiler._safe_clock()
        try:
            _RuntimeOwner._close(owner)
            self._profiler._safe_record(key, "completed")
        except BaseException as error:
            self._profiler._safe_record(key, "cancelled" if isinstance(error, asyncio.CancelledError) else "failed")
            raise
        finally:
            self._profiler._safe_duration(key, "cleanup", start)
            _TIMED.reset(token)

    async def _close_async(self) -> None:
        owner = cast(_RuntimeOwner, self)
        if owner._closed:
            return
        key = (self._profile_fingerprint, "<owner cleanup>")
        self._profiler._safe_record(key, "attempts")
        token = _TIMED.set(self._profiler._safe_choose_timing())
        start = self._profiler._safe_clock()
        try:
            await _RuntimeOwner._close_async(owner)
            self._profiler._safe_record(key, "completed")
        except BaseException as error:
            self._profiler._safe_record(key, "cancelled" if isinstance(error, asyncio.CancelledError) else "failed")
            raise
        finally:
            self._profiler._safe_duration(key, "cleanup", start)
            _TIMED.reset(token)


class _ObservedScope(_ObservedScopeMixin, Scope):
    pass


class _TaskPerCallScope(Scope):
    """Dynamic lookups on an injected invocation scope also use frozen managed targets."""

    def resolve(self, service_type: TypeForm[TService], filter: ComponentFilter = default_component_filter) -> TService:
        context = _ManagedResolutionContext(self)
        try:
            return cast(TService, context.resolve_root(service_type, filter))
        finally:
            context.finish()

    async def resolve_async(
        self, service_type: TypeForm[TService], filter: ComponentFilter = default_component_filter
    ) -> TService:
        context = _ManagedResolutionContext(self)
        try:
            return cast(TService, await context.resolve_root_async(service_type, filter))
        finally:
            context.finish()


class _ObservedTaskPerCallScope(_ObservedScopeMixin, _TaskPerCallScope):
    _context_type = _ObservedManagedResolutionContext


class _ObservedContainer(_ObservedScopeMixin, Container):
    pass


class _ObservedDecorator(_CompiledDecorator):
    __slots__ = ("_profile_key",)

    def decorate(self, value: Any, context: _RuntimeResolutionContext, lifespan: legacy.Lifespan) -> Any:
        profiler = context.scope._profiler
        key = _profile_key(self)
        profiler._safe_record(key, "attempts")
        try:
            start = profiler._safe_clock()
            dependencies = {item.name: item.step.resolve(context) for item in self.dependencies}
            profiler._safe_duration(key, "dependencies", start)
            dependencies[self.source.decorated_arg] = value
            start = profiler._safe_clock()
            token = _FINALIZER_PROFILE_KEY.set(key)
            try:
                result = self.source.activator_class.activate(
                    self.source.implementation,
                    dependencies,
                    cast(Any, _ActivationContext(context, self.cleanup_owner)),
                    lifespan,
                )
            finally:
                _FINALIZER_PROFILE_KEY.reset(token)
                profiler._safe_duration(key, "body", start)
            profiler._safe_record(key, "completed")
            return result
        except BaseException as error:
            profiler._safe_record(key, "cancelled" if isinstance(error, asyncio.CancelledError) else "failed")
            raise

    async def decorate_async(self, value: Any, context: _RuntimeResolutionContext, lifespan: legacy.Lifespan) -> Any:
        profiler = context.scope._profiler
        key = _profile_key(self)
        profiler._safe_record(key, "attempts")
        try:
            start = profiler._safe_clock()
            dependencies = {item.name: await item.step.resolve_async(context) for item in self.dependencies}
            profiler._safe_duration(key, "dependencies", start)
            dependencies[self.source.decorated_arg] = value
            start = profiler._safe_clock()
            token = _FINALIZER_PROFILE_KEY.set(key)
            try:
                result = await self.source.activator_class.activate_async(
                    self.source.implementation,
                    dependencies,
                    cast(Any, _ActivationContext(context, self.cleanup_owner)),
                    lifespan,
                )
            finally:
                _FINALIZER_PROFILE_KEY.reset(token)
                profiler._safe_duration(key, "body", start)
            profiler._safe_record(key, "completed")
            return result
        except BaseException as error:
            profiler._safe_record(key, "cancelled" if isinstance(error, asyncio.CancelledError) else "failed")
            raise


class _ObservedPreConfiguration(_CompiledPreConfiguration):
    __slots__ = ("_profile_key", "_caller_key")
    _profile_key: tuple[str, str]
    _caller_key: tuple[str, str]

    def _cache_key(self, profiler: ResolutionProfiler) -> tuple[str, str]:
        caller = _CALLING_PROFILE_KEY.get()
        if caller is not None:
            key = (*caller[1], id(self.state))
            return profiler._pre_configuration_callers.get(key, self._caller_key)
        return self._caller_key

    def run(self, context: _RuntimeResolutionContext) -> None:
        profiler = context.scope._profiler
        key = _profile_key(self)
        caller_key = self._cache_key(profiler)
        future, builder = self.state.begin()
        if future is None:
            profiler._safe_record(caller_key, "cache_hits")
            return
        profiler._safe_record(caller_key, "cache_misses")
        if not builder:
            profiler._safe_record(caller_key, "cache_waits")
            start = profiler._safe_clock()
            try:
                outcome = future.result()
                if outcome.error is not None:
                    raise outcome.error
                return
            finally:
                profiler._safe_duration(caller_key, "wait", start)
        profiler._safe_record(key, "attempts")
        try:
            start = profiler._safe_clock()
            values = (
                {dependency.name: dependency.step.resolve(context) for dependency in self.dependencies}
                if self.dependencies
                else _EMPTY_DEPENDENCIES
            )
            profiler._safe_duration(key, "dependencies", start)
        except BaseException as error:
            self.state.finish(future, error=error)
            profiler._safe_record(key, "cancelled" if isinstance(error, asyncio.CancelledError) else "failed")
            raise
        start = profiler._safe_clock()
        token = _FINALIZER_PROFILE_KEY.set(key)
        try:
            self.activator_class.activate(
                self.definition.configuration_fn,
                values,
                cast(Any, _ActivationContext(context, self.cleanup_owner)),
                legacy.Lifespan.singleton,
            )
        except Exception as error:
            profiler._safe_record(key, "failed")
            if not self.definition.continue_on_failure:
                self.state.finish(future, error=error)
                raise
            logger.exception("Failed to run pre-configuration %r", self.definition.configuration_fn)
            self.state.finish(future, completed=True)
        except BaseException as error:
            profiler._safe_record(key, "cancelled" if isinstance(error, asyncio.CancelledError) else "failed")
            self.state.finish(future, error=error)
            raise
        else:
            profiler._safe_record(key, "completed")
            self.state.finish(future, completed=True)
        finally:
            _FINALIZER_PROFILE_KEY.reset(token)
            profiler._safe_duration(key, "pre_configuration", start)

    async def run_async(self, context: _RuntimeResolutionContext) -> None:
        profiler = context.scope._profiler
        key = _profile_key(self)
        caller_key = self._cache_key(profiler)
        future, builder = self.state.begin()
        if future is None:
            profiler._safe_record(caller_key, "cache_hits")
            return
        profiler._safe_record(caller_key, "cache_misses")
        if not builder:
            profiler._safe_record(caller_key, "cache_waits")
            start = profiler._safe_clock()
            try:
                outcome = await asyncio.shield(asyncio.wrap_future(future))
                if outcome.error is not None:
                    raise outcome.error
                return
            finally:
                profiler._safe_duration(caller_key, "wait", start)
        profiler._safe_record(key, "attempts")
        try:
            start = profiler._safe_clock()
            values = (
                {dependency.name: await dependency.step.resolve_async(context) for dependency in self.dependencies}
                if self.dependencies
                else _EMPTY_DEPENDENCIES
            )
            profiler._safe_duration(key, "dependencies", start)
        except BaseException as error:
            self.state.finish(future, error=error)
            profiler._safe_record(key, "cancelled" if isinstance(error, asyncio.CancelledError) else "failed")
            raise
        start = profiler._safe_clock()
        token = _FINALIZER_PROFILE_KEY.set(key)
        try:
            await self.activator_class.activate_async(
                self.definition.configuration_fn,
                values,
                cast(Any, _ActivationContext(context, self.cleanup_owner)),
                legacy.Lifespan.singleton,
            )
        except Exception as error:
            profiler._safe_record(key, "failed")
            if not self.definition.continue_on_failure:
                self.state.finish(future, error=error)
                raise
            logger.exception("Failed to run pre-configuration %r", self.definition.configuration_fn)
            self.state.finish(future, completed=True)
        except BaseException as error:
            profiler._safe_record(key, "cancelled" if isinstance(error, asyncio.CancelledError) else "failed")
            self.state.finish(future, error=error)
            raise
        else:
            profiler._safe_record(key, "completed")
            self.state.finish(future, completed=True)
        finally:
            _FINALIZER_PROFILE_KEY.reset(token)
            profiler._safe_duration(key, "pre_configuration", start)


def _observe_execution_plan(
    plan: _ExecutionPlan,
    instrumentation: Instrumentation,
    binding_token: str,
    parent_scope: Scope | None = None,
) -> tuple[_ExecutionPlan, str, dict[Any, str], dict[int, str]]:
    """Instrument emitted occurrences using process-local execution identities."""
    fingerprint = f"{plan.identity}/{uuid4()}"
    components: dict[int, Component] = {}
    pending = [
        root.component
        for groups in (plan.roots, plan.provider_roots, plan.managed_provider_roots, plan.warmup_steps)
        for roots in groups.values()
        for root in roots
    ]
    while pending:
        component = pending.pop()
        if component._graph is not plan.graph or component.occurrence_id in components:
            continue
        components[component.occurrence_id] = component
        pending.extend((*component.dependencies, *component.decorators, *component.pre_configurations))
    path_by_occurrence = {identity: f"component:{identity}" for identity in components}
    component_labels = {}
    for identity, component in components.items():
        label = qualified_name(component.service_type)
        if component.name is not None:
            label += f" [{component.name}]"
        if component.argument is not None:
            label += f" argument:{component.argument}"
        parent = component.parent
        if parent is not None:
            label += " parent:" + qualified_name(parent.service_type)
            if parent.argument is not None:
                label += f" argument:{parent.argument}"
        component_labels[path_by_occurrence[identity]] = label
    parent_graphs: dict[int, tuple[str, dict[int, str]]] = {}
    current_parent = parent_scope
    while current_parent is not None:
        if isinstance(current_parent, _ObservedScopeMixin):
            parent_graphs[id(current_parent._plan.graph)] = (
                current_parent._profile_fingerprint,
                current_parent._profile_paths,
            )
        current_parent = current_parent.parent

    def current_path(component: Component | None) -> str | None:
        if component is None or component._graph is not plan.graph:
            return None
        return path_by_occurrence.get(component.occurrence_id)

    def owner_key(component: Component, fallback: Component | None = None) -> tuple[str, str]:
        path = current_path(component)
        if path is not None:
            return fingerprint, path
        parent = parent_graphs.get(id(component._graph))
        if parent is not None:
            path = parent[1].get(component.occurrence_id)
            if path is not None:
                return parent[0], path
        path = current_path(fallback)
        return fingerprint, path or "<unresolved request>"

    # These groups describe actual executable cache ownership, not static graph
    # sharing analysis. IDs are local to this emitted plan and its owner lineage.
    sharing_by_path: dict[str, str] = {}
    registration_paths: dict[str, set[str]] = defaultdict(set)
    catalog: dict[str, tuple[str | None, str]] = {
        "<unresolved request>": (None, "request"),
        "<owner cleanup>": (None, "cleanup"),
        "<owner cleanup> [cleanup]": (None, "cleanup"),
    }
    for identity, component in components.items():
        path = path_by_occurrence[identity]
        registration_paths[component.id].add(path)
        catalog[path] = (component.id, component.kind.value)
        catalog[path + " [cleanup]"] = (component.id, "cleanup")
        catalog[path + " [cache caller unresolved]"] = (component.id, "cache consumer")
        catalog["per-call request " + path] = (None, "request")
    ambiguous_registrations = frozenset(
        registration for registration, paths in registration_paths.items() if len(paths) > 1
    )
    request_labels: dict[Any, str] = {}
    for service_type in (*plan.roots, *plan.provider_roots):
        label = "request " + qualified_name(service_type)
        request_labels[service_type] = label
        catalog[label] = (None, "request")
        for origin in legacy.Dependency.GENERIC_COLLECTION_MAPPINGS:
            collection_label = "request " + qualified_name(origin) + "[" + qualified_name(service_type) + "]"
            request_labels[(origin, service_type)] = collection_label
            catalog[collection_label] = (None, "request")
    memo: dict[Any, _Step] = {}
    configuration_callers: dict[tuple[str, str, int], tuple[str, str]] = {}

    def observe_edge(step: _Step, component: Component | None) -> _Step:
        target = observe(step, component)
        if component is None:
            return target
        path = current_path(component)
        if path is None:
            return target
        # The wrapper belongs to this occurrence; the executable registration
        # remains shared and keeps its own activation and finalizer identity.
        if isinstance(target, _ObservedCallSiteStep):
            target = target.target
        return _ObservedCallSiteStep(target, (fingerprint, path), target.sync_supported)

    def observed_dependencies(
        dependencies: tuple[_CompiledDependency, ...], component: Component
    ) -> tuple[_CompiledDependency, ...]:
        children = component.dependencies
        by_argument: dict[str, list[Component]] = defaultdict(list)
        for child in children:
            if child.argument is not None:
                by_argument[child.argument].append(child)
        used: set[int] = set()
        result: list[_CompiledDependency] = []
        for index, dependency in enumerate(dependencies):
            matches = by_argument.get(dependency.name, [])
            child = next((item for item in matches if item.occurrence_id not in used), None)
            # Provider-map entries use numbered dependency names; their graph
            # children are retained in the same order even when unnamed.
            if child is None and len(children) == len(dependencies):
                candidate = children[index]
                if candidate.occurrence_id not in used:
                    child = candidate
            if child is not None:
                used.add(child.occurrence_id)
            result.append(replace(dependency, step=observe_edge(dependency.step, child)))
        return tuple(result)

    def matching_child(children: tuple[Component, ...], source: Component) -> Component | None:
        return next((child for child in children if child.id == source.id), None)

    def observe(step: _Step, occurrence: Component | None = None) -> _Step:
        if isinstance(step, _RegistrationStep) and occurrence is not None:
            caller_path = current_path(occurrence)
            if caller_path is not None:
                for configuration in step.pre_configurations:
                    call_path = f"{caller_path}/configuration:{configuration.component.id}"
                    catalog[call_path] = (configuration.component.id, "pre_configuration")
                    component_labels[call_path] = "pre-configuration for " + component_labels[caller_path]
                    configuration_callers[(fingerprint, caller_path, id(configuration.state))] = (
                        fingerprint,
                        call_path,
                    )
        # Shared activation templates still need occurrence-specific observation.
        memo_key = (
            (id(step), occurrence.occurrence_id)
            if isinstance(step, _RegistrationStep) and occurrence is not None and step.component._graph is plan.graph
            else id(step)
        )
        if memo_key in memo:
            return memo[memo_key]
        if hasattr(step, "_profile_key"):
            memo[memo_key] = step
            return step
        if isinstance(step, _RegistrationStep):
            cls = _OBSERVED_STEP_TYPES.get(type(step))
            if cls is None:
                raise RuntimeError("Unsupported observed registration step")
            values = {item.name: getattr(step, item.name) for item in fields(step)}
            result = cls(**values)
            memo[memo_key] = result
            current_component = (
                occurrence if occurrence is not None and current_path(occurrence) is not None else step.component
            )
            path = current_path(current_component)
            if path is not None and step.registration.lifespan != legacy.Lifespan.transient:
                sharing_by_path[path] = (
                    f"owner:{step.owner_token}:{step.registration.lifespan.name}:{step.registration.id}"
                )
                sharing_by_path[path + " [cache caller unresolved]"] = sharing_by_path[path]
            object.__setattr__(result, "dependencies", observed_dependencies(step.dependencies, current_component))
            object.__setattr__(
                result,
                "pre_configurations",
                tuple(
                    observe_pre_configuration(
                        item,
                        matching_child(current_component.pre_configurations, item.component),
                    )
                    for item in step.pre_configurations
                ),
            )
            object.__setattr__(
                result,
                "decorators",
                tuple(
                    observe_decorator(item, matching_child(current_component.decorators, item.component))
                    for item in step.decorators
                ),
            )
            object.__setattr__(
                result,
                "_profile_key",
                owner_key(current_component if step.component._graph is plan.graph else step.component, occurrence),
            )
        elif isinstance(step, _ProviderStep):
            step_type = (
                _ObservedManagedProviderStep
                if isinstance(step, _ManagedProviderStep)
                else _ObservedContextProviderStep
                if isinstance(step, _ContextProviderStep)
                else _ObservedProviderStep
            )
            result = step_type(
                step.mode,
                step.target,
                step.bound_owner_token,
                step.sync_supported,
                **(
                    {"cleanup_sync_supported": step.cleanup_sync_supported}
                    if isinstance(step, _ManagedProviderStep)
                    else {}
                ),
            )
            memo[memo_key] = result
            target_component = (
                occurrence.dependencies[0] if occurrence is not None and occurrence.dependencies else None
            )
            object.__setattr__(result, "target", observe_edge(step.target, target_component))
            path = (
                path_by_occurrence.get(target_component.occurrence_id, "<unresolved request>")
                if target_component is not None
                else "<unresolved request>"
            )
            request_path = (
                "managed acquisition " if isinstance(step, _ManagedProviderStep) else "provider request "
            ) + path
            catalog.setdefault(request_path, (None, "request"))
            object.__setattr__(result, "_profile_key", (fingerprint, request_path))
        elif isinstance(step, _CollectionStep):
            result = replace(step)
            memo[memo_key] = result
            members = occurrence.dependencies if occurrence is not None else ()
            object.__setattr__(
                result,
                "members",
                tuple(
                    observe_edge(member, members[index] if index < len(members) else None)
                    for index, member in enumerate(step.members)
                ),
            )
        elif isinstance(step, _PerCallStep):
            result = replace(step)
            memo[memo_key] = result
            target_component = (
                occurrence.dependencies[0] if occurrence is not None and occurrence.dependencies else None
            )
            object.__setattr__(result, "target", observe_edge(step.target, target_component))
        elif isinstance(step, _ScopeStep):
            result = replace(step)
            memo[memo_key] = result
            object.__setattr__(
                result,
                "resolution_requests",
                tuple(
                    replace(request, step=observe_edge(request.step, request.component))
                    for request in step.resolution_requests
                ),
            )
        else:
            result = step
        memo[memo_key] = result
        return result

    def observe_decorator(decorator: _CompiledDecorator, occurrence: Component | None) -> _CompiledDecorator:
        values = {item.name: getattr(decorator, item.name) for item in fields(decorator)}
        current_component = (
            occurrence if occurrence is not None and current_path(occurrence) is not None else decorator.component
        )
        values["dependencies"] = observed_dependencies(decorator.dependencies, current_component)
        result = _ObservedDecorator(**values)
        object.__setattr__(result, "_profile_key", owner_key(decorator.component, occurrence))
        return result

    def observe_pre_configuration(
        configuration: _CompiledPreConfiguration,
        occurrence: Component | None,
    ) -> _CompiledPreConfiguration:
        values = {item.name: getattr(configuration, item.name) for item in fields(configuration)}
        current_component = (
            occurrence if occurrence is not None and current_path(occurrence) is not None else configuration.component
        )
        values["dependencies"] = observed_dependencies(configuration.dependencies, current_component)
        result = _ObservedPreConfiguration(**values)
        activation_key = owner_key(configuration.component, occurrence)
        current_occurrence_path = current_path(current_component)
        caller_key = (fingerprint, current_occurrence_path) if current_occurrence_path is not None else activation_key
        object.__setattr__(result, "_profile_key", activation_key)
        object.__setattr__(result, "_caller_key", caller_key)
        return result

    def roots(values: Mapping[Any, tuple[_RootPlan, ...]]) -> dict[Any, tuple[_RootPlan, ...]]:
        return {
            key: tuple(replace(root, step=observe(root.step, root.component)) for root in plans)
            for key, plans in values.items()
        }

    observed_roots = roots(plan.roots)
    observed_provider_roots = roots(plan.provider_roots)
    observed = replace(
        plan,
        roots=observed_roots,
        warmup_steps=types.MappingProxyType(roots(plan.warmup_steps)),
        provider_roots=observed_provider_roots,
        managed_provider_roots=roots(plan.managed_provider_roots),
        default_roots={
            key: next(
                item
                for item in observed_roots.get(key, observed_provider_roots.get(key, ()))
                if item.component.occurrence_id == value.component.occurrence_id
            )
            for key, value in plan.default_roots.items()
        },
        default_root_groups={
            key: tuple(
                next(
                    item for item in observed_roots[key] if item.component.occurrence_id == root.component.occurrence_id
                )
                for root in values
            )
            for key, values in plan.default_root_groups.items()
        },
    )
    instrumentation.profiler._bind(
        fingerprint,
        catalog,
        sharing_by_path,
        ambiguous_registrations,
        binding_token,
        component_labels,
        configuration_callers,
    )
    return observed, fingerprint, request_labels, path_by_occurrence


class _CompilationInputs(typing.TypedDict, total=False):
    diagnostics: bool
    explain_metadata: bool
    provider_roots: tuple[Any, ...] | None
    budget_state: _BudgetState | None
    build_args: Mapping[str, Any]
    anchored_singleton_steps: dict[tuple[str, tuple[Any, ...]], _RegistrationStep]
    anchored_pre_configuration_steps: dict[str, _CompiledPreConfiguration]
    anchored_owner_tokens: frozenset[str]
    inherited_graph_sidecars: Mapping[_ComponentGraph, _GraphExplanationSidecars]


# The builder method captures the report compiler as its default argument.
from ._verification import _analysis_factory_compatibility as _analysis_factory_compatibility  # noqa: E402
from ._verification import (  # noqa: E402
    _analysis_issue,
    _compile_with_report,
    _distinct_analysis_issues,
    _reduce_run_failure,
    _verify_check,
)
from ._verification import _census_inventory as _census_inventory  # noqa: E402
from ._verification import _error_report as _error_report  # noqa: E402
from ._verification import _finalize_plan as _finalize_plan  # noqa: E402
from ._verification import _run_validation_rules as _run_validation_rules  # noqa: E402
from ._verification import _unreachable_component_issues as _unreachable_component_issues  # noqa: E402
from ._verification import _valid_build_issue as _valid_build_issue  # noqa: E402


class _BuilderBase:
    def __init__(
        self,
        *,
        owner_token: str | None = None,
        boundary_name: str | None = None,
        composition_layer: str | None = None,
    ) -> None:
        self.id = str(uuid4())
        self._composition = legacy.Container()
        self._internal_ids = frozenset(
            registration.id
            for registrations in self._composition._registry._registrations.values()
            for registration in registrations
        )
        self._owner_token = owner_token or str(uuid4())
        self._bundle_container_id = self._owner_token
        self._bundle_scope_id = self.id
        self._boundary_name = boundary_name
        self._composition_layer = composition_layer
        self._registration_when: dict[str, ComponentFilter] = {}
        self._candidate_when: dict[str, ComponentFilter] = {}
        self._registration_preferences: dict[str, ComponentPreference | None] = {}
        self._registration_parent_precedence: dict[str, int] = {}
        self._registration_policies: dict[str, tuple[LifespanPolicy, ScopePolicy]] = {}
        self._root_policies: dict[str, RootPolicy] = {}
        self._registration_origins: dict[str, _Origin] = {}
        self._factory_ids: set[str] = set()
        self._factory_specializations: dict[str, object] = {}
        self._provider_maps: dict[str, _ProviderMapDefinition] = {}
        self._contributions: dict[str, Mapping[ProviderMapGroup[Any, Any], Hashable]] = {}
        self._service_groups: dict[str, frozenset[ServiceGroup]] = {}
        self._pattern_ids: list[str] = []
        self._fallback_ids: set[str] = set()
        self._decorators: list[_DecoratorDefinition] = []
        self._decorator_templates: list[_DecoratorTemplateDefinition] = []
        self._registration_templates: list[_RegistrationTemplateDefinition] = []
        self._removed_registration_template_ids: set[str] = set()
        self._decorator_declaration_ids: list[str] = []
        self._removed_template_ids: set[str] = set()
        self._instance_implementation_types: dict[str, Any] = {}
        self._removed_decorator_ids: set[str] = set()
        self._next_decorator_order = 0
        self._pre_configurations: list[_PreConfigurationDefinition] = []
        self._pre_configuration_states: dict[str, _PreConfigurationState] = {}
        self._next_pre_configuration_order = 0
        self._registration_discoveries: list[_RegistrationDiscovery] = []
        self._slot_declarations: list[_SlotDefinition] = []
        self._entrypoints: list[_EntryPoint] = []
        self._warmup_declarations: list[tuple[WarmupPlan, _Source | None]] = []
        self._validation_rules: list[_ValidationRuleDefinition] = []
        self._bundle_stack: list[str] = []
        self._boundaries: list[BoundaryBuilder] = []
        self._built = False
        self._compiling = False
        self._operation_lock = threading.Lock()
        self._declared_provider_roots: tuple[Any, ...] | None = None
        self._retained_composition: Composition | None = None

    def _assert_mutable(self) -> None:
        if self._owner_token in _EXPANDING_TEMPLATE_OWNERS.get():
            raise _TemplateExpansionReentryError()
        if self._built or self._compiling:
            raise BuilderAlreadyBuiltError("Builders are consumed by one admitted compilation attempt")

    def retain_composition(self) -> Composition:
        """Request the same pending external owner before this operation starts."""
        self._assert_mutable()
        if self._retained_composition is None:
            self._retained_composition = Composition()
        return self._retained_composition

    @property
    def _source_blueprint(self) -> _Blueprint:
        blueprint = getattr(self, "_inherited_blueprint", None)
        if blueprint is None:
            raise RuntimeError("No retained composition is available")
        return blueprint

    def _release_declarations(self) -> None:
        """Drop only builder-owned containers after the single admitted attempt."""
        for boundary in self._boundaries:
            boundary._release_declarations()
            boundary._uses = ()
            boundary._exposes = ()
            boundary._built = True
        self._composition = cast(legacy.Container, None)
        for name in (
            "_registration_when",
            "_candidate_when",
            "_registration_preferences",
            "_registration_parent_precedence",
            "_registration_policies",
            "_root_policies",
            "_registration_origins",
            "_factory_ids",
            "_factory_specializations",
            "_provider_maps",
            "_contributions",
            "_service_groups",
            "_pattern_ids",
            "_fallback_ids",
            "_decorators",
            "_decorator_templates",
            "_registration_templates",
            "_removed_registration_template_ids",
            "_decorator_declaration_ids",
            "_removed_template_ids",
            "_instance_implementation_types",
            "_removed_decorator_ids",
            "_pre_configurations",
            "_pre_configuration_states",
            "_registration_discoveries",
            "_slot_declarations",
            "_entrypoints",
            "_warmup_declarations",
            "_validation_rules",
            "_boundaries",
        ):
            getattr(self, name).clear()
        self._declared_provider_roots = None
        self._retained_composition = None
        if hasattr(self, "_inherited_blueprint"):
            self._inherited_blueprint = None

    def _build_execution(self, *, build_args=None, profile=None, budget=None, instrumentation=None):
        self._assert_mutable()
        if instrumentation is not None and not isinstance(instrumentation, Instrumentation):
            raise TypeError("instrumentation must be an Instrumentation instance or None")
        if profile is not None and not isinstance(profile, CompilationProfiler):
            raise TypeError("profile must be a CompilationProfiler instance or None")
        parent = getattr(self, "_parent", None)
        parent_profiler = None if parent is None else getattr(parent, "_profiler", None)
        if parent_profiler is not None and instrumentation is None:
            instrumentation = Instrumentation(parent_profiler)
        if (
            parent is not None
            and (None if instrumentation is None else instrumentation.profiler) is not parent_profiler
        ):
            raise ValueError("overlay instrumentation must match its parent runtime")
        if profile is not None:
            profile._begin()
        status = "interrupted"
        try:
            plan = self._build_plan(
                build_args,
                profile,
                True,
                budget,
                False,
                False,
                self._declared_provider_roots,
                False,
                False,
                False,
                operation=_compile_execution,
            )
            if instrumentation is not None:
                plan, fingerprint, labels, paths = _observe_execution_plan(
                    plan,
                    instrumentation,
                    self._owner_token if parent is None else cast(str, parent.container._owned_token),
                    parent,
                )
            if parent is None:
                runtime = (_ObservedContainer if instrumentation is not None else Container)(plan, self._owner_token)
            else:
                runtime = (_ObservedScope if instrumentation is not None else Scope)(
                    plan,
                    container=parent.container,
                    parent=parent,
                    owners=parent._owners,
                    owned_token=self._owner_token,
                    inherit_scoped=False,
                )
            if instrumentation is not None:
                cast(_ObservedScope, runtime)._install_observation(instrumentation.profiler, fingerprint, labels, paths)
            status = "completed"
            return runtime
        except Exception:
            status = "failed"
            raise
        finally:
            if profile is not None:
                profile._finish(status)

    def bundle_run_key(self, per: BundleRunScope) -> str:
        if per == "boundary":
            return self.id
        if per == "scope":
            return self._bundle_scope_id
        if per == "container":
            return self._bundle_container_id
        raise ValueError("per must be 'boundary', 'scope', or 'container'")

    def _build_plan(
        self,
        build_args: Mapping[str, Any] | None,
        profile: CompilationProfiler | None,
        clean_orphans: bool,
        budget: CompilationBudget | None,
        diagnostics: bool,
        explain_metadata: bool,
        provider_roots: Iterable[Any] | None,
        allow_scope_builders: bool,
        check_unreachable: bool,
        aggregate_errors: bool,
        *,
        operation: Callable[..., _ExecutionPlan] = _compile_with_report,
    ) -> _ExecutionPlan:
        self._assert_mutable()
        if profile is not None and not isinstance(profile, CompilationProfiler):
            raise TypeError("profile must be a CompilationProfiler instance or None")
        build_args = self._effective_build_args(build_args)
        parent = getattr(self, "_parent", None)
        if parent is not None:
            parent._ensure_open()
        if budget is not None and not isinstance(budget, CompilationBudget):
            raise TypeError("budget must be a CompilationBudget instance or None")
        requested_providers = (
            None
            if provider_roots is None
            else tuple(dict.fromkeys(normalize_type_alias(annotation) for annotation in provider_roots))
        )
        if requested_providers is not None:
            for annotation in requested_providers:
                if _provider_request(annotation) is None:
                    raise TypeError("provider_roots must contain provider annotations")
        state = None if budget is None else _BudgetState(budget)
        blueprint = None
        # Public run failures and successful run finalization share one lifetime.
        # In particular a budget can interrupt a rule before a plan is returned.
        inspection_lifetime = None
        inspection_token = _BUILD_INSPECTION_LIFETIME.set(inspection_lifetime)
        completed = False
        if not self._operation_lock.acquire(blocking=False):
            _BUILD_INSPECTION_LIFETIME.reset(inspection_token)
            raise BuilderAlreadyBuiltError("Builders are consumed by one admitted compilation attempt")
        try:
            self._assert_mutable()
        except BaseException:
            self._operation_lock.release()
            _BUILD_INSPECTION_LIFETIME.reset(inspection_token)
            raise
        self._compiling = True
        try:
            if profile is None:
                blueprint, inputs = self._compilation_snapshot(build_args, state)
            else:
                blueprint, inputs = profile.call(
                    "discovery and blueprint preparation", "phase", self._compilation_snapshot, build_args, state
                )
            if operation is _compile_execution:
                inputs["provider_roots"] = requested_providers
                execution = operation(blueprint, profile=profile, composition=self._retained_composition, **inputs)
                _check_overlay_container_inputs(execution, parent)
                if state is not None:
                    state.check()
                completed = True
                return execution
            inputs["diagnostics"] = diagnostics
            inputs["explain_metadata"] = explain_metadata
            inputs["provider_roots"] = requested_providers
            result = _compile_with_report(
                blueprint,
                profile=profile,
                clean_orphans=clean_orphans,
                check_unreachable=check_unreachable,
                aggregate_errors=aggregate_errors,
                inspection_lifetime=inspection_lifetime,
                **cast(_CompilationInputs, inputs),
            )
            if state is not None:
                state.check()
            _check_overlay_container_inputs(result, parent)
            runtime_blueprint = result.blueprint
            layers = (*runtime_blueprint.layers, *(boundary.layer for boundary in runtime_blueprint.boundaries))
            retained = replace(
                result,
                explain_metadata=explain_metadata,
                diagnostics=diagnostics,
                slots=runtime_blueprint.slots,
                slot_inputs=runtime_blueprint.slot_inputs,
                ensured_import_modules=tuple(
                    dict.fromkeys(module_name for layer in layers for module_name in layer.ensured_import_modules)
                ),
                validation_rules=(),
                _blueprint=runtime_blueprint if allow_scope_builders else None,
            )
            if not explain_metadata:
                if profile is None:
                    _plans._retain_runtime_graph(retained, include_architecture=True)
                else:
                    profile.call(
                        "runtime graph finalization",
                        "graph freezing",
                        _plans._retain_runtime_graph,
                        retained,
                        include_architecture=True,
                    )
            completed = True
            return retained
        except _BudgetStop as stop:
            if not _analysis_active():
                raise ContainerBuildError(
                    "Compilation budget exhausted", code="compilation-budget-exceeded", path=stop.path
                ) from None
            error = _budget_build_error(stop, state, blueprint, diagnostics)
            if inspection_lifetime is not None:
                error = _reduce_run_failure(error, inspection_lifetime)
            raise error from None
        except Exception as error:
            if operation is _compile_execution and isinstance(error, ContainerBuildError):
                raise ContainerBuildError(_safe_error_message(error), code=error.code, path=error.path) from None
            original_error = error
            if inspection_lifetime is not None and isinstance(error, ContainerBuildError):
                error = _reduce_run_failure(error, inspection_lifetime)
            if isinstance(error, ContainerBuildError) and error.diagnostics_enabled != diagnostics:
                # Snapshot/declaration failures can precede the compiler wrapper.
                error.diagnostics_enabled = diagnostics
                if not diagnostics:
                    error.partial_graph = None
                    error.explanations = ()
                    error._census_definitions = ()
                    error._census_ids = types.MappingProxyType({})
                    error._census_sources = types.MappingProxyType({})
                    error._census_attempts = ()
                    if error.report is not None:
                        error.report = replace(error.report, _explanations=())
            if state is not None and state.exhaustion is not None:
                stop = state.exhaustion
                stop.original = error
                failure = _budget_build_error(stop, state, blueprint, diagnostics)
                if inspection_lifetime is not None:
                    failure = _reduce_run_failure(failure, inspection_lifetime)
                raise failure from None
            if error is not original_error:
                raise error from original_error
            raise
        finally:
            self._built = True
            self._compiling = False
            self._operation_lock.release()
            self._release_declarations()
            _BUILD_INSPECTION_LIFETIME.reset(inspection_token)
            if inspection_lifetime is not None and not completed:
                inspection_lifetime.expire()
            if profile is not None and state is not None:
                profile._budget_usage = tuple(state.usage.items())
                profile._budget_exhaustion = None if state.exhaustion is None else state.exhaustion.fact
            if state is not None:
                state.primary = None
                if state.exhaustion is not None:
                    state.exhaustion.compiler = None
                    state.exhaustion.original = None
                    state.exhaustion.__traceback__ = None
                    state.exhaustion.__context__ = None
                    state.exhaustion.__cause__ = None

    def _verify(self, *, build_args=None, profile=None, budget=None):
        self._assert_mutable()
        if profile is not None and not isinstance(profile, CompilationProfiler):
            raise TypeError("profile must be a CompilationProfiler instance or None")
        parent = getattr(self, "_parent", None)
        inherited = () if parent is None else self._source_blueprint.validation_rules
        composition = self.retain_composition()
        state = _AnalysisState(
            composition=composition,
            definitions=(
                *inherited,
                *self._validation_rules,
                *(rule for boundary in self._boundaries for rule in boundary._validation_rules),
            ),
        )
        token = _ANALYSIS_STATE.set(state)
        if profile is not None:
            profile._begin()
        profile_state = "interrupted"
        try:
            plan = cast(
                _PlanSet,
                self._build_plan(
                    build_args, profile, False, budget, True, True, self._declared_provider_roots, True, True, True
                ),
            )
            ownership = _VerificationRuntime(None, state.plan, self._owner_token, parent)
            result = replace(cast(VerificationReport, plan.build_report), _runtime=ownership)
            ownership.composition = composition if composition.is_ready else None
            profile_state = "completed"
            return result
        except ContainerBuildError as error:
            prior = error.report or VerificationReport(
                (
                    BuildIssue(
                        error.code or "compile-error", IssueSeverity.error, _safe_error_message(error), path=error.path
                    ),
                )
            )
            outcomes = list(state.rule_outcomes)
            status = (
                "interrupted"
                if any(issue.code == "compilation-budget-exceeded" for issue in prior.issues)
                else "unavailable"
            )
            for index, definition in enumerate(state.definitions[len(outcomes) :], start=len(outcomes) + 1):
                outcomes.append(
                    VerificationRuleOutcome(
                        f"rule:{index}",
                        qualified_name(definition.rule),
                        definition.origin.layer,
                        definition.origin.boundary,
                        definition.origin.boundary,
                        status,
                        (),
                    )
                )
            for index, issue in enumerate(prior.issues):
                if index < len(prior._evidence):
                    state.evidence.setdefault(id(issue), prior._evidence[index])
            # Public issue equality excludes provenance. Preserve equal-looking
            # findings from distinct occurrences/rule contexts while coalescing
            # the same captured finding reported by two compiler stages.
            issues = _distinct_analysis_issues((*state.issues, *prior.issues), state.evidence)
            completed_graph = state.graph if state.plan is not None else None
            partial = error.partial_graph
            failed_roots = (
                0
                if partial is None
                else len({(attempt.boundary, attempt.root) for attempt in partial.attempts if not attempt.succeeded})
            )
            report = replace(
                prior,
                issues=issues,
                _graph=completed_graph,
                _evidence=tuple(state.evidence.get(id(issue), _issue_failure_evidence(issue)) for issue in issues),
                requested_roots=prior.requested_roots if partial is None else partial.total_roots,
                compiled_roots=prior.compiled_roots,
                failed_roots=prior.failed_roots or failed_roots,
                complete=False,
                rule_outcomes=tuple(outcomes),
                stage_outcomes=(
                    VerificationStageOutcome("declarations", "completed" if state.plan is not None else "partial"),
                    VerificationStageOutcome("wiring", "completed" if state.plan is not None else "failed"),
                    VerificationStageOutcome(
                        "full graph checks", "completed" if completed_graph is not None else "unavailable"
                    ),
                ),
            )
            profile_state = "completed"
            ownership = _VerificationRuntime(error.partial_graph, state.plan, self._owner_token, parent)
            result = replace(report, _runtime=ownership)
            ownership.composition = composition if composition.is_ready else None
            # Capture failed-attempt inventories before dropping the compiler error.
            # Reading a result never performs another diagnostic attempt.
            ownership._failed_census = error.selection_census()
            ownership._triage = ContainerBuildError(
                report=report,
                partial_graph=error.partial_graph,
                entry_points=error.entry_points,
                issue_boundaries=(
                    tuple(
                        next(
                            (
                                boundary
                                for prior_issue, boundary in zip(prior.issues, error.issue_boundaries)
                                if prior_issue is issue
                            ),
                            None if fact is None else fact.boundary,
                        )
                        for issue, fact in zip(report.issues, report._evidence)
                    )
                    if error.issue_boundaries is not None
                    else None
                ),
            ).triage_report()
            ownership._triage = replace(ownership._triage, report=report)
            return result
        finally:
            _ANALYSIS_STATE.reset(token)
            if profile is not None:
                profile._finish(profile_state)

    def _effective_build_args(self, build_args: Mapping[str, Any] | None) -> Mapping[str, Any]:
        parent = getattr(self, "_parent", None)
        if parent is None:
            return _normalize_build_args(build_args)
        return _merge_build_args(parent.build_args, build_args)

    def _compilation_snapshot(
        self, build_args: Mapping[str, Any] | None, budget_state: _BudgetState | None = None
    ) -> tuple[_Blueprint, _CompilationInputs]:
        """Use the same original declarations and parent anchors for every build-time view."""
        parent = getattr(self, "_parent", None)
        if parent is not None:
            parent._ensure_open()
        inputs: _CompilationInputs = {
            "build_args": self._effective_build_args(build_args),
            "budget_state": budget_state,
        }
        # Boundary discovery is deferred alongside root discovery. Import every
        # declared module before any layer captures the live subclass graph.
        if self._boundaries:
            _ensure_discovery_imports(
                (rule for builder in (self, *self._boundaries) for rule in builder._registration_discoveries),
                budget_state,
            )
        layer = self._layer(budget_state)
        boundaries = tuple(boundary._snapshot(budget_state) for boundary in self._boundaries)
        if parent is None:
            return _Blueprint((layer,), boundaries), inputs
        inherited_boundaries = tuple(
            replace(boundary, root_layer_offset=boundary.root_layer_offset + 1)
            for boundary in self._source_blueprint.boundaries
        )
        blueprint = _Blueprint(
            (layer, *self._source_blueprint.layers),
            (*boundaries, *inherited_boundaries),
        )
        sidecars: dict[_ComponentGraph, _GraphExplanationSidecars] = {}
        ancestor: Scope | None = parent
        while ancestor is not None:
            if isinstance(ancestor._plan, _PlanSet):
                sidecars.setdefault(ancestor._plan.graph, _plans._graph_explanation_sidecars(ancestor._plan))
            ancestor = ancestor.parent
        inputs.update(
            anchored_singleton_steps=_plans._anchored_singletons(parent._plan),
            anchored_pre_configuration_steps=_plans._anchored_pre_configurations(parent._plan),
            anchored_owner_tokens=frozenset(parent._owners),
            inherited_graph_sidecars=types.MappingProxyType(sidecars),
        )
        return blueprint, inputs

    def _definition_origin(self, kind: str, definition_id: str | None) -> _Origin:
        return _DeclarationOrigin(
            kind=kind,
            location=_source_reference(),
            layer=self._composition_layer or ("overlay" if hasattr(self, "_parent") else "root"),
            bundle_path=tuple(self._bundle_stack),
            definition_id=definition_id,
            boundary=self._boundary_name,
        )

    def _layer(self, budget_state: _BudgetState | None = None) -> _Layer:
        registry = _clone_registry(self._composition._registry)
        registration_when = dict(self._registration_when)
        registration_preferences = dict(self._registration_preferences)
        registration_parent_precedence = dict(self._registration_parent_precedence)
        registration_policies = dict(self._registration_policies)
        registration_origins = dict(self._registration_origins)
        service_groups = dict(self._service_groups)

        # Imports from every rule happen before any rule takes its live subclass
        # snapshot. This keeps declaration order from changing discovery results.
        ensured_import_modules = _ensure_discovery_imports(self._registration_discoveries, budget_state)

        discovered = legacy._Registry()
        for rule in self._registration_discoveries:
            if _analysis_active():
                _verify_check(
                    _validate_service_groups,
                    normalize_type_alias(rule.base_type),
                    rule.groups,
                    code="service-group-incompatible",
                    origin=rule.origin,
                    path=(qualified_name(rule.base_type),),
                )
            rule.materialize(
                discovered,
                registration_when,
                registration_preferences,
                registration_parent_precedence,
                registration_policies,
                registration_origins,
                service_groups,
                budget_state,
            )
        for service_type, registrations in discovered._registrations.items():
            # Explicit composition always precedes convention-based discovery.
            registry._registrations[service_type].extend(registrations)

        return _Layer(
            registry=registry,
            internal_ids=self._internal_ids,
            owner_token=self._owner_token,
            registration_when=registration_when,
            registration_preferences=types.MappingProxyType(registration_preferences),
            registration_parent_precedence=types.MappingProxyType(registration_parent_precedence),
            registration_policies=types.MappingProxyType(registration_policies),
            root_policies=types.MappingProxyType(dict(self._root_policies)),
            candidate_when=types.MappingProxyType(dict(self._candidate_when)),
            registration_origins=registration_origins,
            factory_ids=frozenset(self._factory_ids),
            factory_specializations=dict(self._factory_specializations),
            decorators=tuple(self._decorators),
            removed_decorator_ids=frozenset(self._removed_decorator_ids),
            pre_configurations=tuple(self._pre_configurations),
            pre_configuration_states=dict(self._pre_configuration_states),
            slots=frozenset((slot.service_type, slot.name) for slot in self._slot_declarations),
            slot_declarations=tuple(self._slot_declarations),
            entrypoints=tuple(self._entrypoints),
            warmup_declarations=tuple(self._warmup_declarations),
            validation_rules=tuple(self._validation_rules),
            provider_maps=types.MappingProxyType(dict(self._provider_maps)),
            contributions=types.MappingProxyType(dict(self._contributions)),
            service_groups=types.MappingProxyType(service_groups),
            pattern_ids=tuple(self._pattern_ids),
            fallback_ids=frozenset(self._fallback_ids),
            ensured_import_modules=ensured_import_modules,
            decorator_templates=tuple(self._decorator_templates),
            registration_templates=tuple(self._registration_templates),
            removed_registration_template_ids=frozenset(self._removed_registration_template_ids),
            decorator_declaration_ids=tuple(self._decorator_declaration_ids),
            removed_template_ids=frozenset(self._removed_template_ids),
            instance_implementation_types=types.MappingProxyType(dict(self._instance_implementation_types)),
        )

    def create_boundary(
        self,
        name: str,
        *,
        uses: Iterable[Use] = (),
        exposes: Iterable[Expose] = (),
    ) -> BoundaryBuilder:
        """Create an isolated composition target, mutable until this builder builds."""
        self._assert_mutable()
        if self._boundary_name is not None:
            raise ValueError("Nested boundaries are not supported; use a container or scope builder")
        if not isinstance(name, str) or name == "root":
            raise ContainerBuildError(
                f"Invalid boundary name {name!r}; use ^[a-z][a-z0-9_-]*$ and do not use 'root'",
                code="boundary-invalid-name",
                path=(str(name),),
            )
        parent = getattr(self, "_parent", None)
        inherited = parent is not None and self._source_blueprint.boundary(name) is not None
        if inherited or any(boundary.name == name for boundary in self._boundaries):
            raise ContainerBuildError(
                f"Boundary {name!r} already exists; retain its composition handle to configure it",
                code="overlay-boundary-reopened" if inherited else "boundary-duplicate-name",
                path=(name,),
            )
        boundary = BoundaryBuilder(self, name=name, uses=uses, exposes=exposes)
        self._boundaries.append(boundary)
        return boundary

    def add_validation_rule(self, rule: ValidationRule) -> None:
        """Add a synchronous graph rule evaluated once by verify()."""

        self._assert_mutable()
        if not callable(rule):
            raise TypeError("Validation rule must be callable")
        targets = (rule, getattr(rule, "__call__", None))
        if any(
            inspect.iscoroutinefunction(target) or inspect.isasyncgenfunction(target)
            for target in targets
            if target is not None
        ):
            raise TypeError("Validation rules must be synchronous")
        self._validation_rules.append(
            _ValidationRuleDefinition(
                rule,
                self._definition_origin("validation-rule", None),
            )
        )

    def _new_decorator_order(self) -> int:
        value = self._next_decorator_order
        self._next_decorator_order += 1
        return value

    def _new_pre_configuration_order(self) -> int:
        value = self._next_pre_configuration_order
        self._next_pre_configuration_order += 1
        return value

    def register(
        self,
        service_type: TypeForm[TService],
        implementation_type: TypeForm[TService] | None = None,
        *,
        factory: Callable[..., Any] | None = None,
        factory_specialization: object | None = None,
        instance: TService | None = None,
        lifespan: LifespanPolicy = "auto",
        scope: ScopePolicy = "current",
        name: str | None = None,
        arguments: Mapping[str, Any] | None = None,
        tags: Iterable[legacy.Tag] | None = None,
        when: ComponentFilter = all_components,
        candidate_when: ComponentFilter | None = None,
        parent_precedence: int = 0,
        prefer: ComponentPreference | None = None,
        contributes: Mapping[ProviderMapGroup[Any, Any], Hashable] | None = None,
        groups: Iterable[ServiceGroup] = (),
        root_policy: RootPolicy = "resolvable",
    ) -> str:
        self._assert_mutable()
        if candidate_when is not None and not callable(candidate_when):
            raise TypeError("candidate_when must be a component filter or None")
        if root_policy not in ("entrypoint", "resolvable", "dependency_only"):
            raise ValueError("root_policy must be 'entrypoint', 'resolvable', or 'dependency_only'")
        _validate_parent_precedence(parent_precedence)
        _validate_preference(prefer)
        effective_lifespan = _component_policy(lifespan, scope)
        declared_service_type = service_type
        service_type = _composition_type(service_type)
        if implementation_type is not None:
            implementation_type = _composition_type(implementation_type)
        if factory_specialization is not None:
            factory_specialization = _composition_type(factory_specialization)
        if factory_specialization is not None and factory is None:
            raise ValueError("factory_specialization requires factory=")
        service_groups = _materialize_service_groups(groups)
        normalized_contributions: dict[ProviderMapGroup[Any, Any], Hashable] | None = None
        if contributes is not None:
            if not isinstance(contributes, Mapping):
                raise TypeError("contributes must be a mapping of ProviderMapGroup to key")
            normalized_contributions = {}
            for group, contribution_key in contributes.items():
                if not isinstance(group, ProviderMapGroup):
                    raise TypeError("contributes keys must be ProviderMapGroup instances")
                normalized_contributions[group] = contribution_key
        is_union = get_origin(service_type) in (typing.Union, types.UnionType)
        # Both legacy paths use the same constructor activator for classes, but
        # the factory path registers only the requested key, not the implementation.
        activation_factory = implementation_type if is_union and factory is None else factory
        if (
            (is_union or is_new_type(service_type))
            and factory is None
            and instance is None
            and implementation_type is None
        ):
            activation_factory = _missing_activation_factory
        instance_implementation_type = None if instance is None else _static_instance_implementation_type(instance)
        registration = self._composition._register(
            cast(type[TService], service_type),
            implementation_type,
            factory=activation_factory,
            instance=instance,
            lifespan=effective_lifespan,
            name=name,
            dependency_config=_arguments_to_dependency_config(arguments),
            tags=tags,
            parent_node_filter=legacy.default_parent_node_filter,
        )
        component_id = registration.id
        self._registration_when[component_id] = when
        if candidate_when is not None:
            self._candidate_when[component_id] = candidate_when
        self._registration_parent_precedence[component_id] = parent_precedence
        self._registration_preferences[component_id] = prefer
        self._registration_policies[component_id] = (lifespan, scope)
        self._root_policies[component_id] = root_policy
        origin = self._definition_origin("registration", component_id)
        if root_policy == "entrypoint":
            self._entrypoints.append(
                _EntryPoint(service_type, with_id(component_id), replace(origin, kind="entrypoint", definition_id=None))
            )
        if instance is not None:
            self._instance_implementation_types[component_id] = instance_implementation_type
        if normalized_contributions is not None:
            self._contributions[component_id] = types.MappingProxyType(normalized_contributions)
        self._service_groups[component_id] = service_groups
        self._registration_origins[component_id] = origin
        registration.declared_service_type = declared_service_type
        if factory is not None:
            self._factory_ids.add(component_id)
            if factory_specialization is not None:
                self._factory_specializations[component_id] = factory_specialization
        return component_id

    def register_fallback(
        self,
        service_type: TypeForm[TService],
        implementation_type: TypeForm[TService] | None = None,
        *,
        factory: Callable[..., Any] | None = None,
        factory_specialization: object | None = None,
        instance: TService | None = None,
        lifespan: LifespanPolicy = "auto",
        scope: ScopePolicy = "current",
        name: str | None = None,
        arguments: Mapping[str, Any] | None = None,
        tags: Iterable[legacy.Tag] | None = None,
        when: ComponentFilter = all_components,
        candidate_when: ComponentFilter | None = None,
        parent_precedence: int = 0,
        prefer: ComponentPreference | None = None,
        contributes: Mapping[ProviderMapGroup[Any, Any], Hashable] | None = None,
        groups: Iterable[ServiceGroup] = (),
        root_policy: RootPolicy = "resolvable",
    ) -> str:
        """Register a default used only when ordinary candidates fail selection.

        Open generic implementations are specialized for each closed request.
        The dependency filter and contextual ``when`` predicate apply unchanged.
        """
        component_id = self.register(
            service_type,
            implementation_type,
            factory=factory,
            factory_specialization=factory_specialization,
            instance=instance,
            lifespan=lifespan,
            scope=scope,
            name=name,
            arguments=arguments,
            tags=tags,
            when=when,
            candidate_when=candidate_when,
            parent_precedence=parent_precedence,
            prefer=prefer,
            contributes=contributes,
            groups=groups,
            root_policy=root_policy,
        )
        self._fallback_ids.add(component_id)
        self._registration_origins[component_id] = self._definition_origin("fallback-registration", component_id)
        return component_id

    def register_pattern(
        self,
        service_type: TypeForm[Any],
        *,
        factory: Callable[..., Any],
        lifespan: LifespanPolicy = "auto",
        scope: ScopePolicy = "current",
        name: str | None = None,
        arguments: Mapping[str, Any] | None = None,
        tags: Iterable[legacy.Tag] | None = None,
        when: ComponentFilter = all_components,
        candidate_when: ComponentFilter | None = None,
        parent_precedence: int = 0,
        prefer: ComponentPreference | None = None,
        groups: Iterable[ServiceGroup] = (),
    ) -> str:
        """Declare a structural factory template specialized only during build."""
        if not callable(factory):
            raise TypeError("register_pattern requires a callable factory")
        component_id = self.register(
            service_type,
            factory=factory,
            lifespan=lifespan,
            scope=scope,
            name=name,
            arguments=arguments,
            tags=tags,
            when=when,
            candidate_when=candidate_when,
            parent_precedence=parent_precedence,
            prefer=prefer,
            groups=groups,
        )
        self._pattern_ids.append(component_id)
        self._registration_origins[component_id] = self._definition_origin("registration-pattern", component_id)
        return component_id

    @overload
    def register_provider_map(
        self,
        service_type: ProviderMapGroup[K, TService],
        *,
        asynchronous: bool = False,
        component_filter: ComponentFilter = all_components,
        name: str | None = None,
        root_policy: RootPolicy = "resolvable",
    ) -> str: ...

    @overload
    def register_provider_map(
        self,
        service_type: TypeForm[Any],
        *,
        key: Callable[[Component], Hashable],
        key_type: TypeForm[Any] = str,
        asynchronous: bool = False,
        component_filter: ComponentFilter = all_components,
        name: str | None = None,
        root_policy: RootPolicy = "resolvable",
    ) -> str: ...

    def register_provider_map(
        self,
        service_type: TypeForm[Any] | ProviderMapGroup[Any, Any],
        *,
        key: Callable[[Component], Hashable] | None = None,
        key_type: TypeForm[Any] = str,
        asynchronous: bool = False,
        component_filter: ComponentFilter = all_components,
        name: str | None = None,
        root_policy: RootPolicy = "resolvable",
    ) -> str:
        """Declare a read-only map of frozen provider targets, keyed during build.

        ``key_type`` defaults to ``str``; supply it explicitly for other key types.
        ``asynchronous=True`` declares ``Mapping[K, AsyncProvider[T]]``.
        Keys must be pure synchronous results with stable hash/equality behavior.
        """

        self._assert_mutable()
        if not isinstance(asynchronous, bool):
            raise TypeError("asynchronous must be a bool")
        group = service_type if isinstance(service_type, ProviderMapGroup) else None
        if group is not None:
            if key is not None:
                raise TypeError("group-based provider maps receive keys from contributions, not key=")
            service_type = group.service_type
            key_type = group.key_type
        elif key is None:
            raise TypeError("register_provider_map requires key= unless given a ProviderMapGroup")
        provider_type = AsyncProvider if asynchronous else Provider
        annotation: Any = types.GenericAlias(Mapping, (key_type, provider_type[service_type]))
        component_id = self.register(
            annotation, factory=_provider_map_factory, lifespan="transient", name=name, root_policy=root_policy
        )
        self._factory_ids.discard(component_id)
        self._provider_maps[component_id] = _ProviderMapDefinition(key, component_filter, group)
        self._registration_origins[component_id] = self._definition_origin("provider-map", component_id)
        return component_id

    def patch_component(
        self,
        service_type: TypeForm[Any],
        component_id: str,
        *,
        arguments: Mapping[str, Any] | None = None,
        lifespan: LifespanPolicy | None = None,
        scope: ScopePolicy | object = _SCOPE_UNSET,
        tags: Iterable[legacy.Tag] | None = None,
        parent_precedence: int | None = None,
        prefer: ComponentPreference | None | _Undefined = Undefined,
    ) -> None:
        self._assert_mutable()
        if parent_precedence is not None:
            _validate_parent_precedence(parent_precedence)
        if prefer is not Undefined:
            _validate_preference(prefer)
        service_type = _composition_type(service_type)
        old_policy = self._registration_policies.get(component_id)
        if old_policy is None:
            old_policy = next(
                (
                    (rule.lifespan_policy, rule.scope_policy)
                    for rule in self._registration_discoveries
                    if rule.find_registration(service_type, component_id) is not None
                ),
                ("per_resolution", "current"),
            )
        old_lifespan, old_scope = old_policy
        new_lifespan = old_lifespan if lifespan is None else lifespan
        new_scope = old_scope if scope is _SCOPE_UNSET else cast(ScopePolicy, scope)
        effective_lifespan = _component_policy(new_lifespan, new_scope)
        if new_scope != "current" and component_id in self._provider_maps:
            raise ValueError(f"Provider-map registrations cannot use scope={new_scope!r}")
        dependency_config = None if arguments is None else _arguments_to_dependency_config(arguments, allow_remove=True)
        try:
            self._composition.patch_registration(
                cast(type, service_type),
                component_id,
                dependency_config=dependency_config,
                lifespan=effective_lifespan,
                tags=tags,
            )
            self._registration_policies[component_id] = (new_lifespan, new_scope)
            if parent_precedence is not None:
                self._registration_parent_precedence[component_id] = parent_precedence
            if prefer is not Undefined:
                self._registration_preferences[component_id] = prefer
            return
        except KeyError:
            pass

        declared_service_type = next(
            (
                candidate
                for candidate in self._composition._registry._registrations
                if _composition_type(candidate) == service_type
                and any(item.id == component_id for item in self._composition._registry._registrations[candidate])
            ),
            None,
        )
        if declared_service_type is not None:
            self._composition.patch_registration(
                declared_service_type,
                component_id,
                dependency_config=dependency_config,
                lifespan=effective_lifespan,
                tags=tags,
            )
            self._registration_policies[component_id] = (new_lifespan, new_scope)
            if parent_precedence is not None:
                self._registration_parent_precedence[component_id] = parent_precedence
            if prefer is not Undefined:
                self._registration_preferences[component_id] = prefer
            return

        registration = next(
            (
                candidate
                for rule in self._registration_discoveries
                if (candidate := rule.find_registration(service_type, component_id)) is not None
            ),
            None,
        )
        if registration is None:
            boundaries = tuple(boundary._snapshot() for boundary in self._boundaries)
            installed_private = next(
                (
                    boundary.name
                    for boundary in boundaries
                    if any(
                        candidate.id == component_id
                        for candidate, _ in _Blueprint((), boundaries).local_registrations(boundary.name, service_type)
                    )
                ),
                None,
            )
            if installed_private is not None:
                raise ContainerBuildError(
                    f"Cannot patch private component {component_id!r} in boundary {installed_private!r}",
                    code=(
                        "overlay-boundary-private-component"
                        if hasattr(self, "_parent")
                        else "boundary-private-component"
                    ),
                    path=(installed_private, qualified_name(service_type)),
                )
            parent = getattr(self, "_parent", None)
            if parent is not None:
                private = next(
                    (
                        boundary.name
                        for boundary in self._source_blueprint.boundaries
                        if any(
                            candidate.id == component_id
                            for candidate, _ in self._source_blueprint.local_registrations(boundary.name, service_type)
                        )
                    ),
                    None,
                )
                if private is not None:
                    raise ContainerBuildError(
                        f"Overlay cannot patch private component {component_id!r} in boundary {private!r}",
                        code="overlay-boundary-private-component",
                        path=(private, qualified_name(service_type)),
                    )
            raise KeyError(f"No component found for {service_type} with ID {component_id}")
        registration.patch(
            dependency_config=dependency_config,
            lifespan=effective_lifespan,
            tags=tags,
        )
        self._registration_policies[component_id] = (new_lifespan, new_scope)
        if parent_precedence is not None:
            self._registration_parent_precedence[component_id] = parent_precedence
        if prefer is not Undefined:
            self._registration_preferences[component_id] = prefer

    def register_registration_template(
        self,
        *,
        for_each: Any,
        template: Callable[[RegistrationInfo], RegistrationTemplate],
        source_filter: ComponentFilter = all_components,
    ) -> str:
        self._assert_mutable()
        if not callable(template) or inspect.iscoroutinefunction(template) or inspect.isasyncgenfunction(template):
            raise TypeError("template must be a synchronous callable")
        if not callable(source_filter):
            raise TypeError("source_filter must be callable")
        definition_id = str(uuid4())
        self._registration_templates.append(
            _RegistrationTemplateDefinition(
                id=definition_id,
                for_each=_composition_type(for_each),
                template=template,
                source_filter=source_filter,
                order=self._new_decorator_order(),
                origin=self._definition_origin("registration-template", definition_id),
            )
        )
        return definition_id

    def _find_registration_template(self, template_id: str) -> _RegistrationTemplateDefinition | None:
        if template_id in self._removed_registration_template_ids:
            return None
        own = next((item for item in self._registration_templates if item.id == template_id), None)
        if own is not None:
            return own
        parent = getattr(self, "_parent", None)
        if parent is None:
            return None
        return next(
            (
                item
                for item, _, area in _registration_template_definitions(self._source_blueprint)
                if item.id == template_id and area is None
            ),
            None,
        )

    def patch_registration_template(
        self,
        template_id: str,
        *,
        for_each: Any = _DECORATOR_UNSET,
        template: Callable[[RegistrationInfo], RegistrationTemplate] | object = _DECORATOR_UNSET,
        source_filter: ComponentFilter | object = _DECORATOR_UNSET,
    ) -> None:
        self._assert_mutable()
        definition = self._find_registration_template(template_id)
        if definition is None:
            raise KeyError(template_id)
        factory = definition.template if template is _DECORATOR_UNSET else template
        predicate = definition.source_filter if source_filter is _DECORATOR_UNSET else source_filter
        if not callable(factory) or inspect.iscoroutinefunction(factory) or inspect.isasyncgenfunction(factory):
            raise TypeError("template must be a synchronous callable")
        if not callable(predicate):
            raise TypeError("source_filter must be callable")
        patched = replace(
            definition,
            for_each=definition.for_each if for_each is _DECORATOR_UNSET else _composition_type(for_each),
            template=factory,
            source_filter=predicate,
        )
        for index, candidate in enumerate(self._registration_templates):
            if candidate.id == template_id:
                self._registration_templates[index] = patched
                break
        else:
            self._registration_templates.append(patched)

    def remove_registration_template(self, template_id: str) -> None:
        self._assert_mutable()
        if self._find_registration_template(template_id) is None:
            raise KeyError(template_id)
        self._registration_templates = [item for item in self._registration_templates if item.id != template_id]
        self._removed_registration_template_ids.add(template_id)

    def register_decorator_template(
        self,
        *,
        for_each: Any,
        template: Callable[[RegistrationInfo], DecoratorTemplate],
        source_filter: ComponentFilter = all_components,
    ) -> str:
        self._assert_mutable()
        if not callable(template) or inspect.iscoroutinefunction(template) or inspect.isasyncgenfunction(template):
            raise TypeError("template must be a synchronous callable")
        if not callable(source_filter):
            raise TypeError("source_filter must be callable")
        definition_id = str(uuid4())
        self._decorator_templates.append(
            _DecoratorTemplateDefinition(
                id=definition_id,
                for_each=_composition_type(for_each),
                template=template,
                source_filter=source_filter,
                order=self._new_decorator_order(),
                origin=self._definition_origin("decorator-template", definition_id),
            )
        )
        self._decorator_declaration_ids.append(definition_id)
        return definition_id

    def _find_decorator_template(self, template_id: str) -> _DecoratorTemplateDefinition | None:
        if template_id in self._removed_template_ids:
            return None
        own = next((item for item in self._decorator_templates if item.id == template_id), None)
        if own is not None:
            return own
        parent = getattr(self, "_parent", None)
        if parent is None:
            return None
        return next(
            (
                item
                for item, _, area in _template_definitions(self._source_blueprint)
                if item.id == template_id and area is None
            ),
            None,
        )

    def patch_decorator_template(
        self,
        template_id: str,
        *,
        for_each: Any = _DECORATOR_UNSET,
        template: Callable[[RegistrationInfo], DecoratorTemplate] | object = _DECORATOR_UNSET,
        source_filter: ComponentFilter | object = _DECORATOR_UNSET,
    ) -> None:
        self._assert_mutable()
        definition = self._find_decorator_template(template_id)
        if definition is None:
            raise KeyError(template_id)
        factory = definition.template if template is _DECORATOR_UNSET else template
        predicate = definition.source_filter if source_filter is _DECORATOR_UNSET else source_filter
        if not callable(factory) or inspect.iscoroutinefunction(factory) or inspect.isasyncgenfunction(factory):
            raise TypeError("template must be a synchronous callable")
        if not callable(predicate):
            raise TypeError("source_filter must be callable")
        patched = replace(
            definition,
            for_each=definition.for_each if for_each is _DECORATOR_UNSET else _composition_type(for_each),
            template=factory,
            source_filter=predicate,
        )
        for index, candidate in enumerate(self._decorator_templates):
            if candidate.id == template_id:
                self._decorator_templates[index] = patched
                break
        else:
            self._decorator_templates.append(patched)
            self._decorator_declaration_ids.append(template_id)

    def remove_decorator_template(self, template_id: str) -> None:
        self._assert_mutable()
        if self._find_decorator_template(template_id) is None:
            raise KeyError(template_id)
        self._decorator_templates = [item for item in self._decorator_templates if item.id != template_id]
        self._decorator_declaration_ids = [item for item in self._decorator_declaration_ids if item != template_id]
        self._removed_template_ids.add(template_id)

    _register_decorator_template = register_decorator_template
    _patch_decorator_template = patch_decorator_template
    _remove_decorator_template = remove_decorator_template

    def _expand_decorator_templates(self, *, build_args: Mapping[str, Any] | None = None) -> _TemplateExpansion:
        """Inspect source expansion independently of generated target compilation."""
        blueprint, inputs = self._compilation_snapshot(build_args)
        blueprint = _expand_registration_templates(blueprint, inputs)
        prepared = _prepare_boundary_visibility(
            _normalize_blueprint_aliases(blueprint), build_args=inputs["build_args"], compilation_inputs=inputs
        )
        _check_registration_template_sources(prepared)
        return _expand_decorator_templates(prepared, **inputs)

    def register_decorator(
        self,
        service_type: Any,
        decorator_type: TypeForm[Any] | Callable[..., Any],
        *,
        when: ComponentFilter = all_components,
        decorated_arg: str | None = None,
        arguments: Mapping[str, Any] | None = None,
        position: int = 0,
        name: str | None = None,
        tags: Iterable[legacy.Tag] | None = None,
    ) -> str:
        self._assert_mutable()
        service_type = _composition_type(service_type)
        decorator_type = _composition_type(decorator_type)
        decorator_id = str(uuid4())
        self._decorators.append(
            _DecoratorDefinition(
                id=decorator_id,
                service_type=service_type,
                decorator_type=decorator_type,
                decorated_arg=decorated_arg,
                arguments=types.MappingProxyType(dict(arguments or {})),
                position=position,
                order=self._new_decorator_order(),
                when=when,
                name=name,
                tags=tuple(tags or ()),
                origin=self._definition_origin("decorator", decorator_id),
            )
        )
        self._decorator_declaration_ids.append(decorator_id)
        return decorator_id

    def _find_decorator_definition(
        self,
        service_type: Any,
        decorator_id: str,
    ) -> _DecoratorDefinition | None:
        service_type = _composition_type(service_type)
        own = next(
            (
                definition
                for definition in reversed(self._decorators)
                if definition.id == decorator_id and _composition_type(definition.service_type) == service_type
            ),
            None,
        )
        if own is not None:
            return own
        parent = getattr(self, "_parent", None)
        if parent is None:
            return None
        return self._source_blueprint.decorator_definition(service_type, decorator_id)

    def patch_decorator(
        self,
        service_type: Any,
        decorator_id: str,
        *,
        decorated_arg: str | None | object = _DECORATOR_UNSET,
        arguments: Mapping[str, Any] | None = None,
        position: int | object = _DECORATOR_UNSET,
        when: ComponentFilter | None = None,
        name: str | None | object = _DECORATOR_UNSET,
        tags: Iterable[legacy.Tag] | None = None,
    ) -> None:
        self._assert_mutable()
        service_type = _composition_type(service_type)
        definition = self._find_decorator_definition(service_type, decorator_id)
        if definition is None:
            raise KeyError(f"No decorator found for {service_type} with ID {decorator_id}")

        dependencies = dict(definition.arguments)
        if arguments is not None:
            for argument, setting in arguments.items():
                if setting is REMOVE:
                    dependencies.pop(argument, None)
                else:
                    dependencies[argument] = setting

        patched = replace(
            definition,
            decorated_arg=(
                definition.decorated_arg if decorated_arg is _DECORATOR_UNSET else cast(str | None, decorated_arg)
            ),
            arguments=types.MappingProxyType(dependencies),
            position=definition.position if position is _DECORATOR_UNSET else cast(int, position),
            when=definition.when if when is None else when,
            name=definition.name if name is _DECORATOR_UNSET else cast(str | None, name),
            tags=definition.tags if tags is None else tuple(tags),
        )
        for index, candidate in enumerate(self._decorators):
            if candidate.id == decorator_id:
                self._decorators[index] = patched
                break
        else:
            self._decorators.append(patched)
            self._decorator_declaration_ids.append(decorator_id)
        self._removed_decorator_ids.discard(decorator_id)

    def remove_decorator(self, service_type: Any, decorator_id: str) -> None:
        self._assert_mutable()
        service_type = _composition_type(service_type)
        if self._find_decorator_definition(service_type, decorator_id) is None:
            raise KeyError(f"No decorator found for {service_type} with ID {decorator_id}")
        self._decorators = [definition for definition in self._decorators if definition.id != decorator_id]
        self._decorator_declaration_ids = [item for item in self._decorator_declaration_ids if item != decorator_id]
        self._removed_decorator_ids.add(decorator_id)

    def pre_configure(
        self,
        service_type: TypeForm[Any] | Iterable[TypeForm[Any]],
        configuration_function: Callable[..., Any],
        *,
        when: ComponentFilter = all_components,
        arguments: Mapping[str, Any] | None = None,
        continue_on_failure: bool = False,
    ) -> str:
        self._assert_mutable()
        service_types = (
            tuple(service_type)
            if (
                isinstance(service_type, Iterable)
                and not isinstance(service_type, type)
                and get_origin(service_type) is None
            )
            else (service_type,)
        )
        service_types = tuple(dict.fromkeys(_composition_type(value) for value in service_types))
        if not service_types:
            raise ValueError("pre_configure() requires at least one service type")
        definition_id = str(uuid4())
        self._pre_configurations.append(
            _PreConfigurationDefinition(
                id=definition_id,
                service_types=service_types,
                configuration_fn=configuration_function,
                arguments=types.MappingProxyType(dict(arguments or {})),
                order=self._new_pre_configuration_order(),
                when=when,
                continue_on_failure=continue_on_failure,
                origin=self._definition_origin("pre-configuration", definition_id),
            )
        )
        self._pre_configuration_states[definition_id] = _PreConfigurationState()
        return definition_id

    def declare_slot(
        self,
        service_type: TypeForm[Any],
        *,
        target: typing.Literal["container", "scoped"],
        name: str | None = None,
        tags: Iterable[legacy.Tag] | None = None,
        binding: str | None = None,
        when: ComponentFilter | None = None,
    ) -> _BuilderBase:
        """Declare a caller-owned input whose binding is frozen during compilation."""
        self._assert_mutable()
        if target not in ("container", "scoped"):
            raise ValueError("slot target must be 'container' or 'scoped'")
        if name is not None and not isinstance(name, str):
            raise TypeError("slot name must be a string or None")
        if binding is not None and (not isinstance(binding, str) or not binding):
            raise ValueError("slot binding must be a non-empty string or None")
        if when is not None and (not callable(when) or binding is None):
            raise ValueError("a conditional slot requires a callable when and an explicit binding")
        captured_tags = tuple(tags or ())
        if not all(isinstance(tag, legacy.Tag) for tag in captured_tags):
            raise TypeError("slot tags must contain Tag values")
        service_type = _composition_type(service_type)
        origin = self._definition_origin("container-slot" if target == "container" else "scope-slot", None)
        self._slot_declarations.append(
            _SlotDefinition(service_type, target, name, captured_tags, binding, when, origin)
        )
        return self

    def mark_entrypoint(
        self,
        service_type: Any,
        *,
        filter: ComponentFilter = default_component_filter,
    ) -> _BuilderBase:
        """Mark a public resolution request for graph and reachability tooling."""

        self._assert_mutable()
        service_type = _composition_type(service_type)
        self._entrypoints.append(
            _EntryPoint(
                service_type,
                filter,
                self._definition_origin("entrypoint", None),
            )
        )
        return self

    def register_subclasses(
        self,
        base_type: type,
        *,
        ensure_import_modules: str | Iterable[str] = (),
        include_children: bool = False,
        lifespan: LifespanPolicy = "auto",
        scope: ScopePolicy = "current",
        subclass_type_filter: Callable[[type], bool] = legacy.always_true,
        name: str | None = None,
        tags: Iterable[legacy.Tag] | None = None,
        when: ComponentFilter = all_components,
        parent_precedence: int = 0,
        prefer: ComponentPreference | None = None,
        groups: Iterable[ServiceGroup] = (),
    ) -> None:
        """Queue concrete subclass discovery, inferring open generic bases.

        Declared module names are imported before any discovery rule takes its
        live subclass snapshot. ``include_children=True`` recursively imports
        discoverable children of declared packages.
        """

        self._assert_mutable()
        _validate_parent_precedence(parent_precedence)
        _validate_preference(prefer)
        effective_lifespan = _component_policy(lifespan, scope)
        if not isinstance(include_children, bool):
            raise TypeError("include_children must be a bool")
        service_groups = _materialize_service_groups(groups)
        self._registration_discoveries.append(
            _RegistrationDiscovery(
                base_type=base_type,
                generic=bool(getattr(base_type, "__parameters__", ())),
                ensure_import_modules=_module_imports(ensure_import_modules),
                include_children=include_children,
                lifespan=effective_lifespan,
                lifespan_policy=lifespan,
                scope_policy=scope,
                subclass_type_filter=subclass_type_filter,
                name=name,
                tags=tuple(tags or ()),
                when=when,
                parent_precedence=parent_precedence,
                prefer=prefer,
                groups=service_groups,
                origin=self._definition_origin("registration", None),
            )
        )

    def apply_bundle(self, bundle: Callable[[ComponentBuilder], None]) -> None:
        self._assert_mutable()
        self._bundle_stack.append(qualified_name(bundle))
        try:
            bundle(self)
        finally:
            self._bundle_stack.pop()

    def _preview_components(
        self,
        service_type: Any,
        build_args: Mapping[str, Any] | None = None,
    ) -> tuple[Component, ...]:
        self._assert_mutable()
        blueprint, inputs = self._compilation_snapshot(build_args)
        inputs["diagnostics"] = False
        alias_errors = _blueprint_alias_errors(blueprint)
        if alias_errors:
            raise ContainerBuildError(report=_alias_error_report(alias_errors))
        try:
            service_type = normalize_type_alias(service_type)
            blueprint = _normalize_blueprint_aliases(blueprint)
        except TypeAliasNormalizationError as error:
            raise ContainerBuildError(report=_alias_error_report((error,))) from error
        plan = _compile_with_report(
            blueprint,
            **inputs,
            preview=True,
            preview_request=(self._boundary_name, service_type) if self._boundary_name is not None else None,
        )
        roots = plan.roots.get(service_type, plan.provider_roots.get(service_type, ()))
        return tuple(item.component for item in roots)

    def has_component(
        self,
        service_type: Any,
        filter: ComponentFilter = default_component_filter,
        *,
        build_args: Mapping[str, Any] | None = None,
    ) -> bool:
        return any(filter(component) for component in self._preview_components(service_type, build_args))

    def get_component_ids(
        self,
        service_type: Any,
        *,
        filter: ComponentFilter = default_component_filter,
        build_args: Mapping[str, Any] | None = None,
    ) -> list[str]:
        components = [
            component for component in self._preview_components(service_type, build_args) if filter(component)
        ]
        return [component.id for component in components]

    def get_component_id(
        self,
        service_type: Any,
        *,
        filter: ComponentFilter = default_component_filter,
        build_args: Mapping[str, Any] | None = None,
    ) -> str | None:
        return next(
            iter(self.get_component_ids(service_type, filter=filter, build_args=build_args)),
            None,
        )


class _WarmupBuilder(_BuilderBase):
    def set_provider_roots(self, annotations: Iterable[Any] | None) -> ExtensionsSelf:
        """Replace the declared automatic public provider surface.

        None enables every automatic form; an empty iterable enables none.
        Marked provider entrypoints and injected providers remain available.
        Scope builders have their own declaration, initially None.
        """
        self._assert_mutable()
        captured = (
            None
            if annotations is None
            else tuple(dict.fromkeys(normalize_type_alias(annotation) for annotation in annotations))
        )
        if captured is not None and any(_provider_request(annotation) is None for annotation in captured):
            raise TypeError("provider roots must contain provider annotations")
        self._declared_provider_roots = captured
        return self

    def add_warmup_plan(self, plan: WarmupPlan) -> ExtensionsSelf:
        self._assert_mutable()
        if not isinstance(plan, WarmupPlan):
            raise TypeError("plan must be a WarmupPlan")
        self._warmup_declarations.append((plan, _source_reference()))
        return self

    def remove_warmup_plan(self, name: str) -> ExtensionsSelf:
        self._assert_mutable()
        self._warmup_declarations[:] = [
            (plan, source) for plan, source in self._warmup_declarations if plan.name != name
        ]
        return self


class VerificationRuntimeUnavailableError(RuntimeError):
    def __init__(self, report: VerificationReport):
        self.report = report
        super().__init__("This verification has no complete execution plan")


class _VerificationRuntime:
    """Mutable ownership of runtimes created from immutable verification findings."""

    def __init__(self, partial_graph, plan, owner_token, parent):
        self.partial_graph = partial_graph
        self._plan = plan
        self._owner_token = owner_token
        self._parent = parent
        self._runtimes: dict[object, Scope] = {}
        self._runtimes_lock = threading.Lock()
        self._closed = False
        self.composition: Composition | None = None
        self._failed_census: Any = None
        self._triage: BuildTriage | None = None

    def create_runtime(self, *, instrumentation: Instrumentation | None = None) -> Scope:
        if self._closed:
            raise RuntimeError("Verification report is closed")
        if instrumentation is not None and not isinstance(instrumentation, Instrumentation):
            raise TypeError("instrumentation must be an Instrumentation instance or None")
        if self._parent is not None:
            self._parent._ensure_open()
            parent_profiler = getattr(self._parent, "_profiler", None)
            if instrumentation is None and parent_profiler is not None:
                instrumentation = Instrumentation(parent_profiler)
            if (None if instrumentation is None else instrumentation.profiler) is not parent_profiler:
                raise ValueError("overlay instrumentation must match its parent runtime")
        plan = _plans._project_execution_plan(self._plan)
        _check_overlay_container_inputs(plan, self._parent)
        if instrumentation is not None:
            plan, fingerprint, labels, paths = _observe_execution_plan(
                plan,
                instrumentation,
                self._owner_token if self._parent is None else cast(str, self._parent.container._owned_token),
                self._parent,
            )
        if self._parent is None:
            runtime = (_ObservedContainer if instrumentation is not None else Container)(plan, self._owner_token)
        else:
            runtime = (_ObservedScope if instrumentation is not None else Scope)(
                plan,
                container=self._parent.container,
                parent=self._parent,
                owners=self._parent._owners,
                owned_token=self._owner_token,
                inherit_scoped=False,
            )
        if instrumentation is not None:
            cast(_ObservedScope, runtime)._install_observation(instrumentation.profiler, fingerprint, labels, paths)
        token = object()
        report_ref = weakref.ref(self)

        def release() -> None:
            if (report := report_ref()) is not None:
                with report._runtimes_lock:
                    report._runtimes.pop(token, None)
                    if not report._runtimes:
                        report._runtimes.clear()

        # Finalizers run in reverse order, including after failures. Install
        # this before publication so release follows all resource cleanup.
        runtime._add_finalizer(release)
        with self._runtimes_lock:
            self._runtimes[token] = runtime
        return runtime

    def _remaining_runtimes(self) -> Iterator[Scope]:
        # Snapshot keys; a suspended cleanup should not retain other runtimes
        # that have finished closing in the meantime.
        for token in reversed(tuple(self._runtimes.copy())):
            if (runtime := self._runtimes.get(token)) is not None:
                yield runtime

    def close(self) -> None:
        self._closed = True
        errors: list[BaseException] = []
        for runtime in self._remaining_runtimes():
            try:
                runtime.__exit__(None, None, None)
            except BaseException as error:
                errors.append(error)
        _RuntimeOwner._raise_cleanup_failures(errors)

    async def aclose(self) -> None:
        self._closed = True
        errors: list[BaseException] = []
        for runtime in self._remaining_runtimes():
            try:
                await runtime.__aexit__(None, None, None)
            except BaseException as error:
                errors.append(error)
        _RuntimeOwner._raise_cleanup_failures(errors)

    def __enter__(self):
        if self._closed:
            raise RuntimeError("Verification report is closed")
        return self

    def __exit__(self, *args):
        self.close()

    async def __aenter__(self):
        return self.__enter__()

    async def __aexit__(self, *args):
        await self.aclose()


class _GeneratedRegistrationBuilder(_BuilderBase):
    """Generated declarations inherit the template callsite, never a later stack."""

    def __init__(self, origin: _Origin) -> None:
        super().__init__()
        self._template_origin = origin

    def _definition_origin(self, kind: str, definition_id: str | None) -> _Origin:
        # The temporary registration ID is replaced before this layer is published.
        return self._template_origin


class ContainerBuilder(_WarmupBuilder):
    """Mutable root composition API. Call :meth:`build` or :meth:`verify` once."""

    def build(
        self,
        *,
        build_args: Mapping[str, Any] | None = None,
        profile: CompilationProfiler | None = None,
        budget: CompilationBudget | None = None,
        instrumentation: Instrumentation | None = None,
    ) -> Container:
        """Emit execution instructions without running validation or policy audits."""
        token = _ANALYSIS_STATE.set(None)
        try:
            return self._build_execution(
                build_args=build_args,
                profile=profile,
                budget=budget,
                instrumentation=instrumentation,
            )
        finally:
            _ANALYSIS_STATE.reset(token)

    def verify(
        self,
        *,
        build_args: Mapping[str, Any] | None = None,
        profile: CompilationProfiler | None = None,
        budget: CompilationBudget | None = None,
    ) -> VerificationReport[Container]:
        """Verify the composition and all available rules without application activation."""
        return self._verify(build_args=build_args, profile=profile, budget=budget)


class ScopeBuilder(_WarmupBuilder):
    """Compile a child scope with registrations layered over a runtime parent."""

    def __init__(self, parent: Scope, *, composition: Composition):
        if not isinstance(composition, Composition):
            raise TypeError("composition must be a Composition handle")
        blueprint = composition._for_parent(parent)
        super().__init__()
        self._parent = parent
        self._inherited_blueprint = blueprint
        self._bundle_container_id = parent.container._owned_token

    def build(
        self,
        *,
        build_args: Mapping[str, Any] | None = None,
        profile: CompilationProfiler | None = None,
        budget: CompilationBudget | None = None,
        instrumentation: Instrumentation | None = None,
    ) -> Scope:
        """Emit execution instructions without running validation or policy audits."""
        token = _ANALYSIS_STATE.set(None)
        try:
            return self._build_execution(
                build_args=build_args,
                profile=profile,
                budget=budget,
                instrumentation=instrumentation,
            )
        finally:
            _ANALYSIS_STATE.reset(token)

    def verify(
        self,
        *,
        build_args: Mapping[str, Any] | None = None,
        profile: CompilationProfiler | None = None,
        budget: CompilationBudget | None = None,
    ) -> VerificationReport[Scope]:
        """Verify the composition and all available rules without application activation."""
        return self._verify(build_args=build_args, profile=profile, budget=budget)


class BoundaryBuilder(_BuilderBase):
    """An explicit composition target owned and compiled by its creating builder.

    Obtain handles through ``create_boundary()``. Registrations and visibility
    declarations remain editable until the owner successfully builds. There is
    no independent build or runtime resolution API on a boundary handle.
    """

    def __init__(
        self,
        owner: _BuilderBase,
        *,
        name: str,
        uses: Iterable[Use] = (),
        exposes: Iterable[Expose] = (),
    ) -> None:
        super().__init__(
            owner_token=owner._owner_token,
            boundary_name=name,
            composition_layer="overlay" if hasattr(owner, "_parent") else "root",
        )
        self._boundary_owner = owner
        self._bundle_container_id = owner._bundle_container_id
        self._bundle_scope_id = owner._bundle_scope_id
        self._uses = tuple(uses)
        self._exposes = tuple(exposes)

    @property
    def name(self) -> str:
        return cast(str, self._boundary_name)

    @property
    def uses(self) -> tuple[Use, ...]:
        return self._uses

    @uses.setter
    def uses(self, values: Iterable[Use]) -> None:
        self._assert_mutable()
        self._uses = tuple(values)

    @property
    def exposes(self) -> tuple[Expose, ...]:
        return self._exposes

    @exposes.setter
    def exposes(self, values: Iterable[Expose]) -> None:
        self._assert_mutable()
        self._exposes = tuple(values)

    def _assert_mutable(self) -> None:
        self._boundary_owner._assert_mutable()
        super()._assert_mutable()

    def _snapshot(self, budget_state: _BudgetState | None = None) -> _BoundaryBlueprint:
        return _BoundaryBlueprint(name=self.name, layer=self._layer(budget_state), uses=self.uses, exposes=self.exposes)

    def _compilation_snapshot(
        self, build_args: Mapping[str, Any] | None, budget_state: _BudgetState | None = None
    ) -> tuple[_Blueprint, _CompilationInputs]:
        self._assert_mutable()
        return self._boundary_owner._compilation_snapshot(build_args, budget_state)


# The compiler and preparation use runtime types, builders, and state defined above.
from ._compiler import _Compiler as _Compiler  # noqa: E402
from ._preparation import (  # noqa: E402
    _alias_error_report,
    _blueprint_alias_errors,
    _check_registration_template_sources,
    _expand_decorator_templates,
    _expand_registration_templates,
    _normalize_blueprint_aliases,
    _prepare_boundary_visibility,
    _prepare_compilation,
    _registration_template_definitions,
    _template_definitions,
)
from ._preparation import _boundary_cycle as _boundary_cycle  # noqa: E402
from ._preparation import _check_template_boundary_visibility as _check_template_boundary_visibility  # noqa: E402
from ._preparation import _generic_binding_label as _generic_binding_label  # noqa: E402
from ._preparation import _source_binding_labels as _source_binding_labels  # noqa: E402
from ._preparation import _tag_sort_key as _tag_sort_key  # noqa: E402
