"""Build-time composition and graph-free runtime for Clean IoC."""

from __future__ import annotations

import abc
import ast
import asyncio
import concurrent.futures
import copy
import importlib
import inspect
import logging
import os
import pkgutil
import re
import threading
import types
import typing
import weakref
from collections import defaultdict, deque
from collections.abc import (
    AsyncGenerator,
    AsyncIterator,
    Callable,
    Generator,
    Hashable,
    Iterable,
    Iterator,
    Mapping,
    Sequence,
)
from contextvars import ContextVar
from dataclasses import dataclass, field, fields, replace
from functools import partial, wraps
from typing import Any, TypeVar, cast, get_args, get_origin, overload
from uuid import UUID, uuid4, uuid5

from typetoolbox.generics import GenericTypeMap, get_generic_mapping
from typing_extensions import NoDefault, TypeAliasType, TypeForm
from typing_extensions import Protocol as ExtensionsProtocol
from typing_extensions import Self as ExtensionsSelf

from . import _legacy as legacy
from . import registration_patterns as patterns
from ._decorator_templates import (
    DecoratorTemplate,
    RegistrationInfo,
    _DecoratorTemplateDefinition,
    _GeneratedDecoratorDefinition,
    _TemplateExpansion,
    _TemplateSourceSelection,
)
from ._factory_validation import factory_result_compatibility
from ._legacy_configuration import default_parameter_value_factory
from ._registration_templates import (
    RegistrationTemplate,
    _GeneratedRegistration,
    _RegistrationTemplateDefinition,
    _RegistrationTemplateSource,
)
from ._service_targets import _select_service_target, _ServiceTarget
from .arguments import (
    INJECT,
    REMOVE,
    ParameterContext,
    _DerivedArgument,
    _FixedArgument,
    _SelectArgument,
)
from .boundaries import BoundaryAlias, Expose, Use
from .compilation_budget import CompilationBudget, _BudgetState, _BudgetStop
from .compilation_profile import CompilationProfiler, safe_definition
from .component_filters import _early_match, with_id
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
    _ComponentDraft,
    _ComponentGraph,
    _ComponentRecord,
    _undecorated_component_view,
    all_components,
    default_component_filter,
    normalize_implementation_type,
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
    constructor_type,
)
from .generic_utils import resolve_typevar_bindings as _resolve_factory_typevars
from .instrumentation import _TIMED, Instrumentation, ResolutionProfiler
from .preferences import ComponentPreference, _validate_preference
from .provider_maps import ProviderMapGroup
from .providers import AsyncManagedProvider, AsyncProvider, ManagedProvider, Provider
from .selection_census import DefinitionReference
from .sentinels import Undefined, _Undefined
from .service_groups import DerivedServices, ServiceGroup
from .tooling import (
    BuildIssue,
    BuildTriage,
    CandidateDecision,
    CompilationAttempt,
    CompilationExplanation,
    CompiledGraph,
    DecisionOutcome,
    DefinitionOrigin,
    FailureEvidence,
    GenericBindingExplanation,
    GraphRoot,
    IssueSeverity,
    ParameterExplanation,
    PartialEdge,
    PartialGraph,
    PartialNode,
    PartialState,
    PreferenceStageDecision,
    SourceLocation,
    TemplateDecision,
    TemplateSourceDecision,
    ValidationContext,
    ValidationRule,
    VerificationReport,
    VerificationRuleOutcome,
    VerificationStageOutcome,
    _CandidateRecord,
    _DecoratorExplanation,
    _DiagnosticNames,
    _InspectionLifetime,
    _issue_path_name,
    _RemappedDecoratorExplanation,
    qualified_name,
)
from .type_aliases import TypeAliasNormalizationError, alias_label, is_new_type, normalize_type_alias
from .warmup import WarmupPlan, WarmupPlanInfo, WarmupReport, WarmupResult, WarmupTarget, WarmupTargetInfo

TService = TypeVar("TService")
K = TypeVar("K")

logger = logging.getLogger(__name__)

_EMPTY_BUILD_ARGS: Mapping[str, Any] = types.MappingProxyType({})
_EXPANDING_TEMPLATE_OWNERS: ContextVar[frozenset[str]] = ContextVar("template_expansion_owners", default=frozenset())
_BUILD_INSPECTION_LIFETIME: ContextVar[_InspectionLifetime | None] = ContextVar(
    "build_inspection_lifetime", default=None
)
_PACKAGE_DIRECTORY = os.path.dirname(os.path.abspath(__file__))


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


@dataclass(frozen=True, slots=True)
class _SourceReference:
    """Declaration-time facts; no frame, formatted path or analysis object."""

    module: str | None
    symbol: str | None
    filename: str
    line: int
    directory: str | None

    def materialize(self) -> SourceLocation:
        absolute = self.filename if self.directory is None else os.path.join(self.directory, self.filename)
        try:
            path = os.path.basename(absolute) if self.directory is None else os.path.relpath(absolute, self.directory)
        except (OSError, ValueError):
            path = os.path.basename(absolute)
        if os.path.isabs(path):
            path = os.path.basename(path)
        return SourceLocation(self.module, self.symbol, path.replace(os.sep, "/"), self.line)


@dataclass(frozen=True, slots=True)
class _DeclarationOrigin:
    kind: str
    location: _SourceReference | None
    layer: str
    bundle_path: tuple[str, ...]
    definition_id: str | None
    boundary: str | None = None


_Origin = DefinitionOrigin | _DeclarationOrigin
_Source = SourceLocation | _SourceReference


def _origin_evidence(origin: _Origin) -> DefinitionOrigin:
    if isinstance(origin, DefinitionOrigin):
        return origin
    return DefinitionOrigin(
        origin.kind,
        _source_evidence(origin.location),
        origin.layer,
        origin.bundle_path,
        origin.definition_id,
        origin.boundary,
    )


def _source_evidence(source: _Source | None) -> SourceLocation | None:
    return source.materialize() if isinstance(source, _SourceReference) else source


def _source_reference() -> _SourceReference | None:
    """Capture the original caller and working directory, never its live frame."""
    frame = inspect.currentframe()
    try:
        frame = None if frame is None else frame.f_back
        while frame is not None:
            filename = frame.f_code.co_filename
            if filename and not filename.startswith("<"):
                # Most Python code filenames are absolute. Avoid normalizing every
                # internal stack frame just to establish the package boundary.
                try:
                    absolute = filename if os.path.isabs(filename) else os.path.abspath(filename)
                except (OSError, ValueError):
                    absolute = filename
                if not absolute.startswith(_PACKAGE_DIRECTORY + os.sep):
                    module = frame.f_globals.get("__name__")
                    symbol = getattr(frame.f_code, "co_qualname", frame.f_code.co_name)
                    try:
                        directory = os.getcwd()
                    except (OSError, ValueError):
                        directory = None
                    return _SourceReference(
                        module if isinstance(module, str) else None,
                        symbol if isinstance(symbol, str) else None,
                        filename,
                        frame.f_lineno,
                        directory,
                    )
            frame = frame.f_back
    finally:
        del frame
    return None


def _filter_description(filter: ComponentFilter) -> str:
    description = getattr(filter, "__clean_ioc_description__", None)
    if isinstance(description, str) and description:
        return description
    name = getattr(filter, "__qualname__", None) or getattr(filter, "__name__", None)
    if not isinstance(name, str) or name == "<lambda>":
        return "<anonymous-filter>"
    module = getattr(filter, "__module__", None)
    return name if module in (None, "builtins") else f"{module}.{name}"


def _synthetic_origin() -> _Origin:
    return _SYNTHETIC_ORIGIN


_SYNTHETIC_ORIGIN = _DeclarationOrigin("synthetic", None, "root", (), None)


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


def _distinct_analysis_issues(
    issues: Iterable[BuildIssue],
    evidence: Mapping[int, FailureEvidence | None] = types.MappingProxyType({}),
) -> tuple[BuildIssue, ...]:
    """Deduplicate aggregation copies without merging distinct captured contexts."""
    return tuple(
        {
            (
                issue,
                issue._origin,
                issue._occurrence_path,
                id(issue._graph_identity),
                None if (fact := evidence.get(id(issue))) is None else fact.boundary,
            ): issue
            for issue in issues
        }.values()
    )


def _analysis_issue(
    error: ContainerBuildError,
    *,
    code: str | None = None,
    origin: _Origin | None = None,
    path: tuple[str, ...] = (),
) -> None:
    state = _ANALYSIS_STATE.get()
    if state is None:
        return
    path = error.path or path
    if error.report is not None:
        issues = error.report.issues
    else:
        issues = (
            BuildIssue(
                code or error.code or "analysis-check-failed",
                IssueSeverity.error,
                _safe_error_message(error),
                root=path[0] if path else None,
                path=path,
                _origin=None if origin is None else _origin_evidence(origin),
            ),
        )
    state.issues.extend(issues)
    for index, issue in enumerate(issues):
        if index < len(error.evidence):
            state.evidence[id(issue)] = error.evidence[index]


def _analysis_factory_compatibility(result_type: Any, service_type: Any) -> bool | None:
    state = _ANALYSIS_STATE.get()
    if state is None:
        raise RuntimeError("Factory compatibility is analysis-only")
    result = factory_result_compatibility(result_type, service_type)
    if result is None:
        state.unknown_checks.append(f"Factory return assignability is unknown for {qualified_name(service_type)}")
    return result


def _verify_check(
    callback: Callable[..., Any],
    *args: Any,
    code: str | None = None,
    origin: _Origin | None = None,
    path: tuple[str, ...] = (),
    **kwargs: Any,
) -> None:
    """Run a pure policy check only inside verify, preserving a failed finding."""
    if not _analysis_active():
        return
    try:
        callback(*args, **kwargs)
    except ContainerBuildError as error:
        _analysis_issue(error, code=code, origin=origin, path=path)
    except (TypeError, ValueError) as error:
        _analysis_issue(ContainerBuildError(str(error), code=code or "invalid-declaration"), origin=origin, path=path)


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
class _ValidationRuleDefinition:
    rule: ValidationRule
    origin: _Origin


@dataclass(frozen=True, slots=True)
class _ProviderMapDefinition:
    key: Callable[[Component], Hashable] | None
    component_filter: ComponentFilter
    group: ProviderMapGroup[Any, Any] | None = None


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


def _census_inventory(blueprint: _Blueprint) -> tuple[tuple[DefinitionReference, ...], Mapping[str, str]]:
    """Freeze declaration metadata without calling user objects or filters."""

    definitions: list[DefinitionReference] = []
    references: dict[str, str] = {}
    seen: set[str] = set()

    def add(
        identity: str,
        kind: str,
        service: Any,
        implementation: Any | None,
        name: str | None,
        origin: _Origin,
        *,
        source: str | None = None,
        template: str | None = None,
        boundary: str | None = None,
    ) -> None:
        if identity in seen:
            return
        seen.add(identity)
        reference = f"definition:{len(definitions) + 1}"
        references[identity] = reference
        definitions.append(
            DefinitionReference(
                reference,
                kind,
                qualified_name(service),
                None if implementation is None else qualified_name(implementation),
                name,
                origin.layer,
                boundary if boundary is not None else origin.boundary,
                source,
                template,
                _source_evidence(origin.location),
            )
        )

    for layer in (*reversed(blueprint.layers), *(boundary.layer for boundary in blueprint.boundaries)):
        for registrations in layer.registry._registrations.values():
            for registration in registrations:
                if registration.id in layer.internal_ids or registration.id in seen:
                    continue
                implementation = (
                    layer.instance_implementation_types.get(registration.id, type(registration.implementation))
                    if registration.is_instance
                    else registration.implementation
                )
                kind = (
                    "generated-registration"
                    if registration.id in layer.generated_registrations
                    else "registration-pattern"
                    if registration.id in layer.pattern_ids
                    else "provider-map"
                    if registration.id in layer.provider_maps
                    else "registration"
                )
                add(
                    registration.id,
                    kind,
                    registration.service_type,
                    implementation,
                    registration.name,
                    blueprint.registration_origin(registration.id, layer),
                    boundary=blueprint.registration_area(layer),
                )
        for decorator in layer.decorators:
            add(
                decorator.id,
                "decorator",
                decorator.service_type,
                decorator.decorator_type,
                decorator.name,
                decorator.origin,
                boundary=blueprint.registration_area(layer),
            )
        for configuration in layer.pre_configurations:
            add(
                configuration.id,
                "pre-configuration",
                configuration.service_types[0] if configuration.service_types else None,
                configuration.configuration_fn,
                None,
                configuration.origin,
                boundary=blueprint.registration_area(layer),
            )
        for template in layer.decorator_templates:
            add(
                template.id,
                "decorator-template",
                template.for_each,
                None,
                None,
                template.origin,
                boundary=blueprint.registration_area(layer),
            )
        for registration_template in layer.registration_templates:
            add(
                registration_template.id,
                "registration-template",
                registration_template.for_each,
                None,
                None,
                registration_template.origin,
                boundary=blueprint.registration_area(layer),
            )
    generated_sources = {
        references[identity]: generated
        for layer in (*blueprint.layers, *(boundary.layer for boundary in blueprint.boundaries))
        for identity, generated in layer.generated_registrations.items()
        if identity in references
    }
    definitions = [
        replace(
            item,
            source=references.get(generated_sources[item.reference].source_id),
            template=references.get(generated_sources[item.reference].template_id),
        )
        if item.reference in generated_sources
        else item
        for item in definitions
    ]
    for generated in blueprint.generated_decorators:
        add(
            generated.id,
            "generated-decorator",
            generated.specification.services,
            generated.specification.decorator_type,
            generated.specification.name,
            generated.declaration.origin,
            source=references.get(generated.source.id),
            template=references.get(generated.declaration.id),
            boundary=generated.declaration_area,
        )
    for boundary in blueprint.boundaries:
        for index, target in enumerate(boundary.resolved_exposes):
            if target.registration_id is None:
                continue
            if target.service_type == target.source_service_type and target.name == target.source_name:
                continue
            source = references.get(target.registration_id)
            origin = blueprint.registration_definition(target.registration_id)
            if origin is None:
                continue
            source_origin = blueprint.registration_origin(target.registration_id, origin[1])
            add(
                f"boundary-alias:{boundary.name}:{index}",
                "boundary-alias",
                target.service_type,
                None,
                target.name,
                source_origin,
                source=source,
                boundary=boundary.name,
            )
    return tuple(definitions), types.MappingProxyType(dict(references))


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


def _normalize_dependency_aliases(dependencies: dict[str, legacy.Dependency]) -> None:
    for dependency in dependencies.values():
        dependency.service_type = normalize_type_alias(dependency.service_type)
        origin = get_origin(dependency.service_type)
        dependency.generic_collection_type = dependency.GENERIC_COLLECTION_MAPPINGS.get(origin)


def _normalize_layer_aliases(layer: _Layer) -> _Layer:
    registry = _clone_registry(layer.registry)
    normalized_registrations: dict[Any, deque[legacy._Registration]] = defaultdict(deque)
    registration_copies: dict[int, legacy._Registration] = {}
    for key, registrations in layer.registry._registrations.items():
        canonical_key = normalize_type_alias(key)
        for source_registration in registrations:
            registration = registration_copies.get(id(source_registration))
            if registration is None:
                registration = copy.copy(source_registration)
                registration.dependencies = {
                    name: copy.copy(dependency) for name, dependency in source_registration.dependencies.items()
                }
                registration_copies[id(source_registration)] = registration
                canonical_service = normalize_type_alias(registration.service_type)
                if registration.id in layer.pattern_ids:
                    try:
                        patterns.validate_pattern(canonical_service)
                        if get_origin(canonical_service) in legacy.Dependency.GENERIC_COLLECTION_MAPPINGS or get_origin(
                            canonical_service
                        ) in (Provider, AsyncProvider, ManagedProvider, AsyncManagedProvider):
                            raise patterns.PatternError(
                                "Synthetic collection and provider requests cannot be outer registration patterns"
                            )
                        annotations = tuple(
                            normalize_type_alias(dep.service_type) for dep in registration.dependencies.values()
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
                        _analysis_issue(
                            ContainerBuildError(
                                "Provider map policy requires transient lifespan",
                                code="provider-map-invalid-declaration",
                                path=(qualified_name(canonical_service),),
                            )
                        )
                canonical_implementation = normalize_type_alias(registration.implementation)
                if canonical_implementation is not registration.implementation:
                    settings = {name: dependency.settings for name, dependency in registration.dependencies.items()}
                    registration.implementation = canonical_implementation
                    registration.activator_class = registry._get_activator_class(canonical_implementation)
                    registration.dependencies = legacy._set_up_dependencies(canonical_implementation, settings)
                registration.service_type = canonical_service
                registration._generic_mapping = None
                _normalize_dependency_aliases(registration.dependencies)
                if _analysis_active():
                    _verify_check(
                        _validate_service_groups,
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
                            _analysis_issue(
                                ContainerBuildError(
                                    "Registration service is incompatible with its provider map contribution group",
                                    code="provider-map-group-incompatible",
                                    path=(qualified_name(canonical_service),),
                                )
                            )
            normalized_registrations[canonical_key].append(registration)
    registry._registrations = defaultdict(deque, normalized_registrations)
    slots = frozenset((normalize_type_alias(service_type), name) for service_type, name in layer.slots)
    return replace(
        layer,
        registry=registry,
        factory_specializations={
            component_id: normalize_type_alias(value) for component_id, value in layer.factory_specializations.items()
        },
        decorators=tuple(
            replace(
                definition,
                service_type=normalize_type_alias(definition.service_type),
                decorator_type=normalize_type_alias(definition.decorator_type),
            )
            for definition in layer.decorators
        ),
        registration_templates=tuple(
            replace(definition, for_each=normalize_type_alias(definition.for_each))
            for definition in layer.registration_templates
        ),
        decorator_templates=tuple(
            replace(definition, for_each=normalize_type_alias(definition.for_each))
            for definition in layer.decorator_templates
        ),
        pre_configurations=tuple(
            replace(
                definition,
                service_types=tuple(normalize_type_alias(value) for value in definition.service_types),
            )
            for definition in layer.pre_configurations
        ),
        slots=slots,
        slot_declarations=tuple(
            replace(slot, service_type=normalize_type_alias(slot.service_type)) for slot in layer.slot_declarations
        ),
        entrypoints=tuple(
            replace(entrypoint, service_type=normalize_type_alias(entrypoint.service_type))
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
        f"{item.description} target {item.scope!r} at {_source_evidence(item.origin.location)}" for item in declarations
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
                source_location=_source_evidence(item.origin.location),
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
            uses=tuple(replace(use, service_type=normalize_type_alias(use.service_type)) for use in boundary.uses),
            exposes=tuple(
                replace(
                    expose,
                    service_type=normalize_type_alias(expose.service_type),
                    alias=(
                        expose.alias
                        if not isinstance(expose.alias, BoundaryAlias)
                        else replace(expose.alias, service_type=normalize_type_alias(expose.alias.service_type))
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
            normalize_type_alias(value)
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
    graph = _ComponentGraph()
    component = graph.add(
        _ComponentDraft(
            id=registration.id,
            occurrence_id=1,
            service_type=service_type,
            implementation=registration.implementation,
            implementation_type=normalize_implementation_type(registration.implementation, service_type),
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
    compiler = _Compiler(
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
                f"Boundary filter {_filter_description(filter)} raised {type(error).__name__}",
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
            _analysis_issue(
                ContainerBuildError("Invalid boundary name style", code="boundary-invalid-name", path=(boundary.name,))
            )
        for exposure in boundary.exposes:
            if not _analysis_active() or exposure.alias is None:
                continue
            source_variables = patterns.variables(exposure.service_type)
            public_variables = patterns.variables(exposure.alias.service_type)
            if _analysis_active() and (len(source_variables) != len(public_variables)):
                _analysis_issue(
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
    cycle = _boundary_cycle(blueprint.boundaries) if _analysis_active() else None
    if _analysis_active() and (cycle is not None):
        _analysis_issue(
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
                tuple(sorted(target.tags, key=_tag_sort_key)),
            )
            if public_identity in public_identities and public_identities[public_identity] != target.registration_id:
                raise ContainerBuildError(
                    f"Boundary {boundary.name!r} declares the same public exposure identity more than once",
                    code="boundary-expose-ambiguous",
                    path=(boundary.name, qualified_name(target.service_type)),
                )
            if public_identity in public_identities:
                if _analysis_active():
                    _analysis_issue(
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
                        slot_component = _ComponentGraph()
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
                _analysis_issue(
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
                        _analysis_issue(
                            ContainerBuildError(
                                f"A decorator or pre-configuration in {label} "
                                "targets only a component across a boundary",
                                code="boundary-cross-boundary-decoration",
                                path=(("root",) if area is None else (area, qualified_name(target_type))),
                            )
                        )
    return blueprint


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


def _decorator_service_matches(rule_service_type: Any, service_type: Any) -> bool:
    if rule_service_type == service_type:
        return True
    service_origin = get_origin(service_type)
    if service_origin is None:
        return False
    if rule_service_type == service_origin:
        return True
    return get_origin(rule_service_type) == service_origin and bool(_typevars_in(rule_service_type))


def _specialized_component_id(component_id: str, service_type: Any) -> str:
    """Derive the same closed-template ID in every compiler in this process."""

    try:
        namespace = UUID(component_id)
    except ValueError:
        namespace = UUID(int=0)
    return str(uuid5(namespace, repr((component_id, _runtime_type_key(service_type)))))


def _typevars_in(annotation: Any) -> tuple[TypeVar, ...]:
    found: dict[str, TypeVar] = {}

    def visit(value: Any) -> None:
        if isinstance(value, TypeVar):
            found.setdefault(value.__name__, value)
            return
        if isinstance(value, (list, tuple)):
            for item in value:
                visit(item)
            return
        for item in get_args(value):
            visit(item)

    visit(annotation)
    return tuple(found.values())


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


@dataclass(frozen=True, slots=True)
class _RootPlan:
    component: Component
    step: _Step
    is_fallback: bool = False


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
        _Step,
        _CompiledDependency,
        _CompiledDecorator,
        _CompiledPreConfiguration,
        _CompiledResolutionRequest,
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
                if isinstance(value, _RegistrationStep) and isinstance(value.registration, legacy._Registration):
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
                elif isinstance(value, _CompiledDecorator):
                    object.__setattr__(value, "source", replace(value.source, definition=None, dependencies={}))
                elif isinstance(value, _CompiledPreConfiguration):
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
                if not (isinstance(value, _ValueStep) and item.name == "value")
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
        _Step,
        _CompiledDependency,
        _CompiledDecorator,
        _CompiledPreConfiguration,
        _CompiledResolutionRequest,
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
                if not (isinstance(value, _ValueStep) and item.name == "value")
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
        graph = _ComponentGraph()
        graph._views = list(plan.graph._views)
        if plan.graph._records is None:
            graph._drafts = dict(plan.graph._drafts)
        else:
            graph._records = dict(plan.graph._records)
    memo: dict[int, Any] = {}
    states: dict[int, _PreConfigurationState] = {}
    executable = (
        _RootPlan,
        _Step,
        _CompiledDependency,
        _CompiledDecorator,
        _CompiledPreConfiguration,
        _CompiledResolutionRequest,
    )

    def project(value: Any) -> Any:
        if isinstance(value, Component):
            return Component(graph, value.occurrence_id) if value._graph is plan.graph else value
        if (
            isinstance(value, (_RegistrationStep, _CompiledPreConfiguration))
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
                if isinstance(value, _CompiledPreConfiguration) and item.name == "state":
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
    managed_types = (ResolutionContext, legacy.CurrentGraph)
    task_types = (*managed_types, Scope, legacy.Scope, legacy.Resolver, legacy.ScopeCreator)
    pending: list[tuple[Any, tuple[type, ...]]] = [(plan.roots, ()), (plan.provider_roots, ()), (plan.warmup_steps, ())]
    seen: set[tuple[int, tuple[type, ...]]] = set()
    carriers = (
        _RootPlan,
        _Step,
        _CompiledDependency,
        _CompiledDecorator,
        _CompiledPreConfiguration,
        _CompiledResolutionRequest,
    )
    while pending:
        value, lookup_types = pending.pop()
        identity = (id(value), lookup_types)
        if identity in seen:
            continue
        seen.add(identity)
        if isinstance(value, _ProvidedStep):
            if value.slot.scope == "container":
                required.setdefault(value.slot.key, value.slot)
        elif isinstance(value, _ManagedProviderStep):
            pending.append((value.target, managed_types))
        elif isinstance(value, _PerCallStep):
            pending.append((value.target, task_types if value.task_per_call else ()))
        elif type(value) in (tuple, list):
            pending.extend((item, lookup_types) for item in value)
        elif type(value) in (dict, types.MappingProxyType):
            pending.extend((item, lookup_types) for item in value.values())
        elif isinstance(value, carriers) and not isinstance(value, _ValueStep):
            if isinstance(value, _ScopeStep) and value.requested_type in lookup_types:
                # Dynamic lookups can activate already-compiled roots
                # through these adapters. Unreachable conservative adapters,
                # including architecture-only private roots, are not inputs.
                pending.append((plan.managed_provider_roots, lookup_types))
            pending.extend((getattr(value, item.name), lookup_types) for item in fields(value))
    return tuple(sorted(required.values(), key=lambda slot: slot.description))


def _check_overlay_container_inputs(plan: _ExecutionPlan, parent: Scope | None) -> None:
    if parent is None or not parent.container._container_inputs_sealed:
        return
    missing = [
        slot.description for slot in _required_container_slots(plan) if slot.key not in parent.container._provisions
    ]
    if missing:
        raise ContainerBuildError(
            "Overlay requires unprovided sealed container slots: " + "; ".join(missing),
            code="overlay-missing-container-slot",
        )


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


class _Compiler:
    def __init__(
        self,
        blueprint: _Blueprint,
        *,
        build_args: Mapping[str, Any] = _EMPTY_BUILD_ARGS,
        anchored_singletons: dict[tuple[str, tuple[Any, ...]], _RegistrationStep] | None = None,
        anchored_pre_configurations: dict[str, _CompiledPreConfiguration] | None = None,
        anchored_owner_tokens: frozenset[str] = frozenset(),
        inherited_graph_sidecars: Mapping[_ComponentGraph, _GraphExplanationSidecars] = types.MappingProxyType({}),
        profile: CompilationProfiler | None = None,
        profile_phase: str = "primary compilation",
        profile_attempt: str | None = "primary",
        budget_state: _BudgetState | None = None,
        diagnostics: bool = False,
        explain_metadata: bool = True,
        provider_roots: tuple[Any, ...] | None = None,
    ):
        self._diagnostics = diagnostics
        self._capture_evidence = diagnostics or explain_metadata
        self._last_selection_witness: CandidateDecision | None = None
        self._explain_metadata = explain_metadata
        self._requested_provider_roots = provider_roots
        self._managed_provider_roots: dict[Any, tuple[_RootPlan, ...]] = {}
        self.blueprint = blueprint
        self._fallback_component_ids: set[str] | frozenset[str] = _EMPTY_IDS
        if self._capture_evidence:
            self._fallback_component_ids = {
                component_id
                for layer in (*blueprint.layers, *(b.layer for b in blueprint.boundaries))
                for component_id in layer.fallback_ids
            }
            for sidecars in inherited_graph_sidecars.values():
                self._fallback_component_ids.update(sidecars.fallback_ids)
        self._has_fallbacks = any(
            layer.fallback_ids for layer in (*blueprint.layers, *(b.layer for b in blueprint.boundaries))
        )
        self._has_dependency_only = any(
            "dependency_only" in layer.root_policies.values()
            for layer in (*blueprint.layers, *(boundary.layer for boundary in blueprint.boundaries))
        )
        self._profile = profile
        self._budget = budget_state
        if budget_state is not None:
            budget_state.compilation_attempts += 1
            if profile_phase == "primary compilation":
                budget_state.primary = self
        self._profile_phase = profile_phase
        self._profile_attempt = profile_attempt
        self.build_args = build_args
        self._source_inspection = False
        self.graph = _ComponentGraph()
        self._next_occurrence = 1
        self._managed_adapter_memo: dict[int, _Step] = {}
        self._managed_adapter_sources: dict[int, _Step] = {}
        self._provider_view_depths: dict[int, int] = {}
        self._activation_templates = _ActivationTemplateCache()
        self._invariant_subplans: dict[tuple[Any, ...], _InvariantSubplan] = {}
        self._subplan_unsafe_epoch = 0
        self._subplan_registrations: list[legacy._Registration] = []
        self._stack: list[legacy._Registration] = []
        self._frames: list[_CompilerFrame] = []
        self._specialized_factories: dict[tuple[str, tuple[Any, ...]], legacy._Registration] = {}
        self._factory_result_types: Mapping[str, tuple[Any, bool | None]] = (
            {} if self._capture_evidence else _EMPTY_EVIDENCE
        )
        self._patterns: dict[Any, list[tuple[legacy._Registration, _Layer]]] = {}
        for layer in (*blueprint.layers, *(boundary.layer for boundary in blueprint.boundaries)):
            for component_id in reversed(layer.pattern_ids):
                candidate = blueprint.registration_definition(component_id)
                if candidate is not None:
                    self._patterns.setdefault(get_origin(candidate[0].service_type), []).append(candidate)
        self._pattern_sources: dict[str, str] = {}
        self._specialized_service_groups: dict[str, frozenset[ServiceGroup]] = {}
        self._specialized_registration_sources: dict[str, legacy._Registration] = {}
        self._pattern_requests: dict[Any, None] = {}
        self._compiled_pre_configurations: dict[str, _CompiledPreConfiguration] = {}
        self._compiling_pre_configurations: set[str] = set()
        self._anchored_singletons = anchored_singletons or {}
        self._anchored_pre_configurations = anchored_pre_configurations or {}
        self._anchored_owner_tokens = anchored_owner_tokens
        self._inherited_graph_sidecars = inherited_graph_sidecars
        # These caches live only for this compilation, never in the frozen plan.
        # Identity keys avoid invoking user-defined hashing/equality on contracts.
        self._qualified_name = _DiagnosticNames()
        self._service_target_cache: dict[tuple[Any, ...], tuple[tuple[Any, ...], _ServiceTarget | None]] = {}
        self._area: str | None = None
        self.issues: Sequence[BuildIssue] = [] if self._capture_evidence else ()
        self.root_candidates: Mapping[Any, tuple[_CandidateRecord, ...]] = (
            {} if self._capture_evidence else _EMPTY_EVIDENCE
        )
        # A declared root with only early exclusions still has automatic empty
        # collection providers, even when no rejected occurrence is allocated.
        self._early_rejected_root_services: set[Any] = set()
        self.occurrence_explanations: Mapping[int, CompilationExplanation] = (
            {} if self._capture_evidence else _EMPTY_EVIDENCE
        )
        self.decorator_explanations: Mapping[int, _DecoratorExplanation] = (
            {} if self._capture_evidence else _EMPTY_EVIDENCE
        )
        self.parameter_explanations: Mapping[int, dict[str, ParameterExplanation]] = (
            {} if self._capture_evidence else _EMPTY_EVIDENCE
        )
        self.generic_explanations: Mapping[int, GenericBindingExplanation] = (
            {} if self._capture_evidence else _EMPTY_EVIDENCE
        )
        self._factory_pattern_bindings: Mapping[str, tuple[tuple[str, str], ...]] = (
            {} if self._capture_evidence else _EMPTY_EVIDENCE
        )
        self._specialized_dependency_annotations: Mapping[str, tuple[tuple[str, Any, Any], ...]] = (
            {} if self._capture_evidence else _EMPTY_EVIDENCE
        )
        self.origins: Mapping[int, DefinitionOrigin] = {} if self._capture_evidence else _EMPTY_EVIDENCE
        self.decision_history: Sequence[CompilationExplanation] = [] if self._capture_evidence else ()
        # This is diagnostic-only evidence.  It never participates in steps or graph freezing.
        self._partial_edges: Sequence[tuple[int, str, str, int | None]] = [] if self._capture_evidence else ()
        self._partial_back_references: set[int] | frozenset[int] = (
            set() if self._capture_evidence else _EMPTY_OCCURRENCES
        )
        self._partial_declaration_edges: Sequence[tuple[int | None, str, str, str, bool]] = (
            [] if self._capture_evidence else ()
        )
        # Candidate results are captured at the point a predicate or structural
        # compile actually completes.  Absence means not examined, not rejected.
        self._partial_candidates: Sequence[tuple[str, str, PartialState, str | None]] = (
            [] if self._capture_evidence else ()
        )
        self._partial_candidate_labels: Mapping[str, str] = {} if self._capture_evidence else _EMPTY_EVIDENCE
        self._partial_truncated = False

    def _record_issue(self, issue: BuildIssue, *, evidence: FailureEvidence | None = None) -> None:
        if not _analysis_active():
            return
        occurrence = (
            issue._occurrence_path[-1]
            if issue._occurrence_path
            else (self._frames[-1].component.occurrence_id if self._frames else None)
        )
        origin = self.origins.get(occurrence) if occurrence is not None else None
        issue = replace(issue, _origin=None if origin is None else _origin_evidence(origin))
        cast(list[BuildIssue], self.issues).append(issue)
        state = _ANALYSIS_STATE.get()
        if state is not None:
            state.issues.append(issue)
            state.evidence[id(issue)] = evidence or _issue_failure_evidence(issue)
        if self._budget is not None:
            self._budget.findings.append(issue)
            self._budget.finding_evidence[id(issue)] = evidence or FailureEvidence(
                "compile",
                issue.root or "composition",
                issue.code,
                witness=issue.path,
                source_location=_source_evidence(None if origin is None else origin.location),
                layer=None if origin is None else origin.layer,
                boundary=None if origin is None else origin.boundary,
            )

    def _record_callback_failure(self, service_type: Any, origin: _Origin, component_id: str) -> None:
        path = self._current_path(service_type)
        self._callback_failure_path = path
        if not _analysis_active():
            return
        self._callback_failure_evidence = FailureEvidence(
            "callback",
            self._qualified_name(service_type),
            "selection callback failed",
            boundary=self._area,
            layer=origin.layer,
            source_location=_source_evidence(origin.location),
            witness=path,
            selection_witness=CandidateDecision(
                component_id,
                DecisionOutcome.rejected,
                ("selection-callback-error",),
                "The callback failed before selection completed",
                _origin_evidence(origin),
            ),
        )

    def _admit_preparation(self, service_type: Any = None, origin: _Origin | None = None) -> None:
        if self._budget is not None:
            self._budget.admit(
                "preparation_operations",
                self._profile_phase,
                path=(lambda: self._current_path(service_type)) if service_type is not None else (),
                origin=origin,
                compiler=self,
            )

    def _missing_evidence(
        self,
        service_type: Any,
        filter: ComponentFilter,
        *,
        parameter: str | None = None,
        reason: str = "missing declaration",
        selection_witness: CandidateDecision | None = None,
    ) -> FailureEvidence | None:
        if not self._capture_evidence:
            return None
        path = self._current_path(service_type)
        parent = self._frames[-1].component if self._frames else None
        origin = self.origins.get(parent.occurrence_id) if parent is not None else None
        # The last selection is the one captured for this request. Its candidate
        # outcomes distinguish a rejected selection from no available definition.
        decisions = self.decision_history[-1] if self.decision_history else None
        outcomes = (
            ()
            if decisions is None or decisions.path != path
            else tuple(
                (decision.component_id, decision.reason_codes)
                for decision in (*decisions.selected, *decisions.rejected)
            )
        )
        if selection_witness is None:
            if self._diagnostics:
                if decisions is not None and decisions.path == path and decisions.rejected:
                    selection_witness = decisions.rejected[0]
            else:
                selection_witness = self._last_selection_witness
        if reason == "missing declaration":
            if outcomes or selection_witness is not None:
                reason = "rejected candidates"
            elif self.blueprint.slot_definitions(service_type, self._area):
                reason = "rejected scope slot"
        return FailureEvidence(
            "missing",
            self._qualified_name(service_type),
            reason,
            boundary=self._area,
            layer=None if origin is None else origin.layer,
            source_location=_source_evidence(None if origin is None else origin.location),
            parameter=parameter,
            witness=path,
            selection_witness=selection_witness,
            identity=(
                _runtime_type_key(normalize_type_alias(service_type)),
                self._area,
                None if origin is None else origin.layer,
                id(filter),
                outcomes,
            ),
        )

    def _captive_evidence(self, ancestor: _CompilerFrame, dependency: Any) -> FailureEvidence:
        path = self._current_path(dependency)
        origin = self.origins.get(ancestor.component.occurrence_id)
        return FailureEvidence(
            "captive",
            self._qualified_name(dependency),
            "retaining lifespan",
            boundary=self._area,
            layer=None if origin is None else origin.layer,
            source_location=_source_evidence(None if origin is None else origin.location),
            retaining_ancestor=self._qualified_name(ancestor.label),
            offending_dependency=self._qualified_name(dependency),
            witness=path,
            identity=(
                ancestor.component.id,
                _runtime_type_key(dependency),
                self._area,
                None if origin is None else origin.layer,
            ),
        )

    def _record_partial_candidate(self, item: tuple[str, str, PartialState, str | None]) -> None:
        if not self._diagnostics:
            return
        if len(self._partial_candidates) >= 500:
            self._partial_truncated = True
            return
        cast(list[tuple[str, str, PartialState, str | None]], self._partial_candidates).append(item)

    def _record_partial_edge(self, item: tuple[int, str, str, int | None]) -> int | None:
        if not self._diagnostics:
            return None
        if len(self._partial_edges) >= 500:
            self._partial_truncated = True
            return None
        cast(list[tuple[int, str, str, int | None]], self._partial_edges).append(item)
        return len(self._partial_edges) - 1

    def _record_partial_declaration_edge(self, item: tuple[int | None, str, str, str, bool]) -> None:
        if not self._diagnostics:
            return
        if len(self._partial_declaration_edges) >= 500:
            self._partial_truncated = True
            return
        cast(list[tuple[int | None, str, str, str, bool]], self._partial_declaration_edges).append(item)

    def partial_attempt(self, error: BaseException, *, root: str | None = None) -> CompilationAttempt:
        if not self._diagnostics:
            path = error.path if isinstance(error, ContainerBuildError) else ()
            return CompilationAttempt(
                root or (path[0] if path else None),
                issue_code=_build_error_code(error),
                witness_path=path,
                boundary=self._area,
            )
        """Copy only safe structural draft data while it is still available."""
        limit = 500
        records = self.graph._records if self.graph._records is not None else self.graph._drafts
        drafts = sorted(records.values(), key=lambda draft: draft.occurrence_id)
        truncated = (
            len(drafts) > limit
            or len(self._partial_edges) > limit
            or len(self._partial_candidates) > limit
            or self._partial_truncated
        )
        drafts = drafts[:limit]
        labels = {
            draft.occurrence_id: _issue_path_name(cast(Component, draft), self._qualified_name) for draft in drafts
        }
        node_items = [
            PartialNode(
                str(draft.occurrence_id),
                labels[draft.occurrence_id],
                PartialState.complete,
                draft.kind.value,
                draft.lifespan,
            )
            for draft in drafts
        ]
        # Validation rules describe semantic paths, while a partial graph uses
        # attempt-local occurrence ids.  Retain the full ancestry for every
        # captured occurrence so an issue for a shared service cannot be
        # attached to the first node with the same leaf label.
        drafts_by_occurrence = {draft.occurrence_id: draft for draft in drafts}
        traversal_parents: dict[int, list[int]] = defaultdict(list)
        for draft in drafts:
            if draft.parent_id is not None and draft.kind not in (
                ComponentKind.decorator,
                ComponentKind.pre_configuration,
            ):
                traversal_parents[draft.occurrence_id].append(draft.parent_id)
            # Decorators and pre-configurations deliberately retain their own
            # compilation parent, but GraphVisit presents them under the
            # component that owns the pipeline.  Use that same traversal edge
            # for validation paths rather than their draft allocation parent.
            for child_id in (*draft.pre_configuration_ids, *draft.decorator_ids):
                traversal_parents[child_id].append(draft.occurrence_id)
        semantic_paths: dict[int, tuple[tuple[str, ...], ...]] = {}

        def semantic_paths_for(
            occurrence_id: int, ancestors: frozenset[int] = frozenset()
        ) -> tuple[tuple[str, ...], ...]:
            if occurrence_id in ancestors or occurrence_id not in drafts_by_occurrence:
                return ()
            cached = semantic_paths.get(occurrence_id)
            if cached is not None:
                return cached
            draft = drafts_by_occurrence[occurrence_id]
            parents = tuple(dict.fromkeys(traversal_parents.get(occurrence_id, ())))
            label = labels[draft.occurrence_id]
            if not parents:
                result = ((label,),)
            else:
                result = tuple(
                    dict.fromkeys(
                        (*parent_path, label)
                        for parent_id in parents
                        for parent_path in semantic_paths_for(parent_id, ancestors | frozenset({occurrence_id}))
                    )
                )
            semantic_paths[occurrence_id] = result
            return result

        path_index: dict[tuple[str, ...], list[str]] = {}
        for draft in drafts:
            for path in semantic_paths_for(draft.occurrence_id):
                path_index.setdefault(path, []).append(str(draft.occurrence_id))
        code = (
            error.report.errors[0].code
            if isinstance(error, ContainerBuildError) and error.report is not None and error.report.errors
            else _build_error_code(error)
        )
        edges: list[PartialEdge] = []
        edges_by_source = list(self._partial_edges[:limit])
        # A completed graph has frozen dependency ids but no mutable edge log.
        if not edges_by_source:
            for draft in drafts:
                edges_by_source.extend((draft.occurrence_id, "dependency", "", child) for child in draft.dependency_ids)
        # Draft metadata carries non-parameter structural links too.  These are
        # descriptive edges only and never turn into executable steps.
        for draft in drafts:
            if draft.parent_id is not None:
                edges_by_source.append(
                    (draft.parent_id, "contains", self._qualified_name(draft.service_type), draft.occurrence_id)
                )
            if draft.decorated_id is not None:
                edges_by_source.append((draft.occurrence_id, "decorates", "", draft.decorated_id))
            edges_by_source.extend((draft.occurrence_id, "decorator", "", child) for child in draft.decorator_ids)
            edges_by_source.extend(
                (draft.occurrence_id, "pre-configuration", "", child) for child in draft.pre_configuration_ids
            )
        for edge_index, (source, label, requested, target) in enumerate(edges_by_source[:limit]):
            state = PartialState.complete if target is not None else PartialState.failed
            target_id = None if target is None else str(target)
            if target_id is None:
                target_id = next((node.id for node in reversed(node_items) if node.label == requested), None)
            if target_id is None:
                if len(node_items) < limit:
                    target_id = f"missing_{source}_{label}"
                    node_items.append(PartialNode(target_id, requested, PartialState.failed))
                else:
                    # Keep the observed failed edge but never exceed the
                    # documented node budget merely to invent its endpoint.
                    truncated = True
            back_reference = edge_index in self._partial_back_references
            edges.append(
                PartialEdge(
                    str(source),
                    target_id,
                    label,
                    PartialState.failed if back_reference else state,
                    code if back_reference else (None if target is not None else code),
                    back_reference=back_reference,
                )
            )
        if isinstance(error, ContainerBuildError) and error.report is not None:
            # Rule and finalization findings are linked to the matching
            # structural occurrence when they provide a path; otherwise the
            # declaration edge retains the issue without inventing a node.
            for issue in error.report.errors:
                if len(edges) >= limit:
                    truncated = True
                    break
                requested_path = issue.path
                if issue.root is not None and (not requested_path or requested_path[0] != issue.root):
                    requested_path = (issue.root, *requested_path)
                matches = path_index.get(requested_path, ()) if requested_path else ()
                target = matches[0] if len(matches) == 1 else None
                if target is None:
                    if len(node_items) >= limit:
                        truncated = True
                        break
                    if len(matches) > 1:
                        issue_location = "ambiguous target"
                    else:
                        issue_location = "unanchored"
                    target = f"issue_{len(node_items)}"
                    node_items.append(
                        PartialNode(
                            target,
                            f"Issue [{issue.code}] ({issue_location})",
                            PartialState.failed,
                            "issue",
                            issue_code=issue.code,
                        )
                    )
                edges.append(PartialEdge(None, target, "issue", PartialState.failed, issue.code))
        for source, label, target_label, issue_code, back_reference in self._partial_declaration_edges[:limit]:
            if len(node_items) >= limit or len(edges) >= limit:
                truncated = True
                break
            target = f"declaration_{len(node_items)}"
            node_items.append(
                PartialNode(target, target_label, PartialState.failed, "declaration", issue_code=issue_code)
            )
            edges.append(
                PartialEdge(
                    None if source is None else str(source),
                    target,
                    label,
                    PartialState.failed,
                    issue_code,
                    back_reference=back_reference,
                )
            )
        # A draft which still owns an unresolved edge did not complete
        # structural compilation.  Do not describe it as complete merely
        # because allocation happened before descent.
        failed_sources = {
            edge.source for edge in edges if edge.state is PartialState.failed and edge.source is not None
        }
        node_items = [
            replace(node, state=PartialState.failed, issue_code=node.issue_code or code)
            if node.id in failed_sources and node.state is PartialState.complete
            else node
            for node in node_items
        ]
        seen_candidates: set[tuple[str, str]] = set()
        candidates = list(self._partial_candidates)
        for explanation in self.decision_history:
            for decision in (*explanation.selected, *explanation.rejected):
                state = (
                    PartialState.complete if decision.outcome is not DecisionOutcome.rejected else PartialState.rejected
                )
                candidates.append(
                    (
                        explanation.subject,
                        decision.component_id,
                        state,
                        decision.reason_codes[0] if decision.reason_codes else None,
                    )
                )
        failed_keys = {
            (subject, candidate) for subject, candidate, state, _ in candidates if state is PartialState.failed
        }
        for subject, candidate, state, issue_code in candidates[:limit]:
            occurrence = next((draft for draft in drafts if draft.id == candidate), None)
            required_nodes = 1 if occurrence is not None else 2
            if len(node_items) + required_nodes > limit or len(edges) >= limit:
                truncated = True
                break
            key = (subject, candidate)
            if key in seen_candidates or (key in failed_keys and state is not PartialState.failed):
                continue
            seen_candidates.add(key)
            # Registration ids are UUIDs and must not leak into a stable public
            # artifact.  The attempt-local ordinal is deterministic because
            # compiler decisions are retained in evaluation order.
            node_id = f"candidate_{len(node_items)}"
            implementation = (
                self._qualified_name(occurrence.implementation)
                if occurrence is not None
                else self._partial_candidate_labels.get(candidate, subject)
            )
            node_items.append(
                PartialNode(
                    node_id,
                    f"Candidate {len(seen_candidates)}: {implementation}",
                    state,
                    "candidate",
                    issue_code=issue_code,
                    declaration_ref=f"declaration:{len(seen_candidates)}:{subject}",
                    occurrence_ref=None if occurrence is None else str(occurrence.occurrence_id),
                )
            )
            if occurrence is None:
                declaration_id = f"candidate_declaration_{len(node_items)}"
                node_items.append(
                    PartialNode(
                        declaration_id,
                        f"Declaration for {implementation}",
                        PartialState.not_examined,
                        "declaration",
                        declaration_ref=f"declaration:{len(seen_candidates)}:{subject}",
                    )
                )
                edges.append(PartialEdge(declaration_id, node_id, "candidate", state, issue_code))
            else:
                edges.append(PartialEdge(str(occurrence.occurrence_id), node_id, "candidate", state, issue_code))
        # A failure before allocation remains explicit rather than inventing a component.
        if not node_items or not edges:
            path = error.path if isinstance(error, ContainerBuildError) else ()
            edges.append(PartialEdge(None, None, " -> ".join(path) or "declaration", PartialState.failed, code))
        if root is None and isinstance(error, ContainerBuildError) and error.path:
            root = error.path[0]
        path = error.path if isinstance(error, ContainerBuildError) else ()
        witness_total = len(path)
        witness_omitted = 0
        if len(path) > 32:
            omitted = len(path) - 32
            witness_omitted = omitted
            path = (*path[:16], f"… {omitted} path segments omitted", *path[-16:])
            truncated = True
        return CompilationAttempt(
            root,
            tuple(node_items),
            tuple(edges),
            code,
            truncated,
            path,
            witness_total=witness_total,
            witness_omitted=witness_omitted,
            boundary=self._area,
        )

    def partial_success_attempt(self, *, root: str) -> CompilationAttempt:
        """Record a retry which compiled successfully without merging it with failures."""
        attempt = self.partial_attempt(ContainerBuildError(code="retry-succeeded"), root=root)
        return replace(attempt, succeeded=True)

    def _current_path(self, *tail: Any) -> tuple[str, ...]:
        return tuple(self._qualified_name(value) for value in (*(frame.label for frame in self._frames), *tail))

    def _visibility_error(
        self,
        service_type: Any,
        filter: ComponentFilter = default_component_filter,
    ) -> ContainerBuildError | None:
        visible = {registration.id for registration, _ in self.blueprint.registrations(service_type, self._area)}
        hidden: list[str] = []
        hidden_definitions: list[tuple[legacy._Registration, _Layer, str]] | None = (
            [] if self._capture_evidence else None
        )

        def local(area: str | None) -> list[tuple[legacy._Registration, _Layer]]:
            found = self.blueprint.local_registrations(area, service_type)
            if not found and self._patterns:
                found = [
                    item
                    for item in self._patterns.get(get_origin(service_type), ())
                    if self.blueprint.registration_area(item[1]) == area
                    and patterns.match(item[0].service_type, service_type) is not None
                ]
            if not found and get_origin(service_type) is not None:
                found = self.blueprint.local_registrations(area, get_origin(service_type))
            return found

        root_hidden = [(registration, layer) for registration, layer in local(None) if registration.id not in visible]
        if root_hidden and self._area is not None:
            hidden.append("root")
            if hidden_definitions is not None:
                hidden_definitions.extend(
                    (registration, layer, "rejected-not-used") for registration, layer in root_hidden
                )
        for boundary in self.blueprint.boundaries:
            if boundary.name == self._area:
                continue
            private = [
                (registration, layer) for registration, layer in local(boundary.name) if registration.id not in visible
            ]
            if private:
                hidden.append(boundary.name)
                if hidden_definitions is not None:
                    exposed_ids = {target.registration_id for target in boundary.resolved_exposes}
                    hidden_definitions.extend(
                        (
                            registration,
                            layer,
                            "rejected-not-used" if registration.id in exposed_ids else "rejected-not-exposed",
                        )
                        for registration, layer in private
                    )
        if not hidden:
            return None
        rejected = ()
        if hidden_definitions is not None:
            rejected = tuple(
                CandidateDecision(
                    registration.id,
                    DecisionOutcome.rejected,
                    (reason_code,),
                    (
                        "The component is exposed but the consuming boundary did not declare a matching Use"
                        if reason_code == "rejected-not-used"
                        else "The component is private because its defining boundary did not expose it"
                    ),
                    _origin_evidence(self.blueprint.registration_origin(registration.id, layer)),
                )
                for registration, layer, reason_code in hidden_definitions
            )
            if rejected:
                if self._diagnostics:
                    cast(list[CompilationExplanation], self.decision_history).append(
                        CompilationExplanation(
                            subject=self._qualified_name(service_type),
                            path=self._current_path(service_type),
                            selected=(),
                            rejected=rejected,
                        )
                    )
        sources = ", ".join(repr(item) for item in hidden)
        suggestion = (
            "add Use.root(...)"
            if hidden == ["root"]
            else "add an Expose declaration in the defining boundary and a matching Use declaration"
        )
        overlay_root = self._area is None and any(
            frame.owner_token == layer.owner_token for layer in self.blueprint.layers[:-1] for frame in self._frames
        )
        return ContainerBuildError(
            f"Matching component for {service_type!r} is private in {sources}; {suggestion}",
            code=("overlay-boundary-private-component" if overlay_root else "boundary-private-component"),
            path=self._current_path(service_type),
            evidence=(
                (
                    self._missing_evidence(
                        service_type,
                        filter,
                        reason="invisible definition",
                        selection_witness=rejected[0] if rejected else None,
                    ),
                )
            )
            if self._capture_evidence
            else (),
        )

    def _retention_frames(self) -> tuple[_CompilerFrame, ...]:
        """Return frames participating in eager retention validation.

        A provider is a deferred boundary: its target is validated internally,
        but is not retained by frames above the provider handle.
        """

        boundary = next(
            (
                index
                for index in range(len(self._frames) - 1, -1, -1)
                if self._frames[index].kind
                in (ComponentKind.provider, ComponentKind.managed_provider, ComponentKind.per_call_handle)
            ),
            -1,
        )
        return tuple(self._frames[boundary + 1 :])

    def _validate_captive_lifespan(
        self,
        label: Any,
        lifespan: legacy.Lifespan,
        *,
        is_instance: bool = False,
    ) -> None:
        if not _analysis_active():
            return
        retention_frames = self._retention_frames()
        singleton = next(
            (item for item in reversed(retention_frames) if item.lifespan == legacy.Lifespan.singleton),
            None,
        )
        if singleton is not None and lifespan == legacy.Lifespan.scoped and not is_instance:
            _analysis_issue(
                ContainerBuildError(
                    f"{_frame_description(singleton, self._qualified_name)} cannot retain scoped {label}",
                    code="captive-dependency",
                    path=self._current_path(label),
                    evidence=((self._captive_evidence(singleton, label),)) if self._capture_evidence else (),
                )
            )
        long_lived = next(
            (
                item
                for item in reversed(retention_frames)
                if item.lifespan in (legacy.Lifespan.scoped, legacy.Lifespan.singleton)
            ),
            None,
        )
        if long_lived is not None and lifespan == legacy.Lifespan.per_resolution:
            _analysis_issue(
                ContainerBuildError(
                    f"{_frame_description(long_lived, self._qualified_name)} cannot retain per-resolution {label}",
                    code="captive-dependency",
                    path=self._current_path(label),
                    evidence=((self._captive_evidence(long_lived, label),)) if self._capture_evidence else (),
                )
            )

    def _runtime_context_lifespan(self, service_type: Any, parent: Component) -> Lifespan:
        if service_type in (ResolutionContext, legacy.CurrentGraph):
            lifespan = (
                "transient"
                if bool(getattr(parent.implementation, _ACTIVATION_LOCAL_CONTEXT_ATTRIBUTE, False))
                else "per_resolution"
            )
        elif service_type in (Scope, legacy.Scope, legacy.Resolver, legacy.ScopeCreator):
            lifespan = "scoped"
        else:
            lifespan = "singleton" if service_type is Container else "transient"
        if _analysis_active():
            self._validate_runtime_context_dependency(service_type, lifespan)
        return lifespan

    def _validate_runtime_context_dependency(self, service_type: Any, lifespan: Lifespan) -> None:
        if lifespan not in ("per_resolution", "scoped"):
            return
        forbidden = (
            (legacy.Lifespan.scoped, legacy.Lifespan.singleton)
            if lifespan == "per_resolution"
            else (legacy.Lifespan.singleton,)
        )
        owner = next((frame for frame in reversed(self._retention_frames()) if frame.lifespan in forbidden), None)
        if owner is not None:
            _analysis_issue(
                ContainerBuildError(
                    f"{_frame_description(owner, self._qualified_name)} cannot retain {lifespan} "
                    f"{self._qualified_name(service_type)}",
                    code="captive-resolution-context" if lifespan == "per_resolution" else "captive-runtime-scope",
                    path=self._current_path(service_type),
                    evidence=((self._captive_evidence(owner, service_type),)) if self._capture_evidence else (),
                )
            )

    def _compiled_ownership(
        self,
        lifespan: Lifespan,
        kind: ComponentKind,
        manages_cleanup: bool,
    ) -> tuple[RuntimeOwnerKind, RuntimeOwnerKind, int | None, str]:
        if kind in (ComponentKind.scope_slot, ComponentKind.value):
            return (
                RuntimeOwnerKind.supplied,
                RuntimeOwnerKind.none,
                None,
                "The value is supplied and Clean IoC does not finalize it",
            )
        if kind is ComponentKind.runtime_context:
            cache_owner = {
                "per_resolution": RuntimeOwnerKind.resolution,
                "scoped": RuntimeOwnerKind.scope,
                "singleton": RuntimeOwnerKind.singleton,
            }.get(lifespan, RuntimeOwnerKind.none)
            return cache_owner, RuntimeOwnerKind.none, None, "The runtime supplies this context without cleanup"
        if kind is ComponentKind.collection:
            return RuntimeOwnerKind.none, RuntimeOwnerKind.none, None, "The collection is local to its activation edge"
        if kind in (ComponentKind.per_call_handle, ComponentKind.managed_provider):
            return (
                RuntimeOwnerKind.none,
                RuntimeOwnerKind.none,
                None,
                (
                    "The handle defers activation to a fresh scope for each context entry"
                    if kind is ComponentKind.managed_provider
                    else "The handle defers activation to a fresh scope for each invocation"
                ),
            )
        if kind is ComponentKind.provider:
            return (
                RuntimeOwnerKind.none,
                RuntimeOwnerKind.none,
                None,
                "The frozen provider handle is bound to a scope and owns no cleanup",
            )

        cache_owner = {
            "per_resolution": RuntimeOwnerKind.resolution,
            "scoped": RuntimeOwnerKind.scope,
            "singleton": RuntimeOwnerKind.singleton,
        }.get(lifespan, RuntimeOwnerKind.none)
        if lifespan == "singleton":
            inherited = (
                self._frames[-1].component.occurrence_id if kind is ComponentKind.decorator and self._frames else None
            )
            reason = (
                "The decorator inherits the decorated singleton owner"
                if inherited is not None
                else "The singleton is finalized by its declaring owner"
            )
            return cache_owner, RuntimeOwnerKind.singleton, inherited, reason
        if lifespan == "scoped":
            reason = (
                "The scoped instance closes with its managed acquisition scope"
                if next(
                    (
                        frame.kind
                        for frame in reversed(self._frames)
                        if frame.kind in (ComponentKind.managed_provider, ComponentKind.per_call_handle)
                    ),
                    None,
                )
                is ComponentKind.managed_provider
                else "The scoped instance closes with the resolving scope"
            )
            return cache_owner, RuntimeOwnerKind.scope, None, reason
        if lifespan == "per_resolution":
            cleanup = RuntimeOwnerKind.scope if manages_cleanup else RuntimeOwnerKind.none
            reason = (
                "The resolution caches the instance and the resolving scope owns its cleanup"
                if manages_cleanup
                else "The resolution caches the instance and no cleanup is required"
            )
            return cache_owner, cleanup, None, reason
        if not manages_cleanup:
            return cache_owner, RuntimeOwnerKind.none, None, "The transient instance does not manage cleanup"
        singleton = next(
            (frame for frame in reversed(self._retention_frames()) if frame.lifespan == legacy.Lifespan.singleton),
            None,
        )
        if singleton is not None:
            return (
                cache_owner,
                RuntimeOwnerKind.singleton,
                singleton.component.occurrence_id,
                "Cleanup is promoted to the nearest retaining singleton owner",
            )
        return (
            cache_owner,
            RuntimeOwnerKind.scope,
            None,
            "The resolving scope owns cleanup for this transient resource",
        )

    def _cleanup_descriptor(
        self,
        component: Component,
        *,
        declaring_owner_token: str,
    ) -> _CleanupOwnerDescriptor:
        if component.cleanup_owner is RuntimeOwnerKind.none:
            return _NO_CLEANUP_OWNER
        if component.cleanup_owner is RuntimeOwnerKind.scope:
            return _SCOPE_CLEANUP_OWNER
        if component.cleanup_owner is RuntimeOwnerKind.singleton:
            owner_id = component.owner_occurrence_id
            if owner_id is not None:
                frame = next(
                    (item for item in reversed(self._frames) if item.component.occurrence_id == owner_id),
                    None,
                )
                if frame is None:
                    raise ContainerBuildError(
                        "Compiled cleanup ownership does not match the activation path",
                        code="cleanup-owner-conflict",
                        path=self._current_path(component.service_type),
                    )
                declaring_owner_token = frame.owner_token
            return _CleanupOwnerDescriptor(RuntimeOwnerKind.singleton, declaring_owner_token)
        raise ContainerBuildError(
            f"No executable cleanup owner exists for {self._qualified_name(component.service_type)}",
            code="unsafe-cleanup-owner",
            path=self._current_path(component.service_type),
        )

    def _compile_source_core(self, registration_id: str, requested_service_type: Any) -> Component:
        """Inspect one exact definition in a disposable, undecorated graph.

        The caller supplies a normalized, visibility-prepared blueprint and an
        already-visible source ID. A source's own contextual condition belongs
        to its eventual injection occurrence, not this parentless metadata view.
        Dependency conditions are still evaluated by the ordinary compiler.
        No activation steps from this compiler may be published as runtime plans.
        """
        if self._source_inspection or self.graph._drafts or self.graph._records is not None:
            raise RuntimeError("Source inspection requires a fresh compiler")
        self._source_inspection = True
        candidate = self.blueprint.registration_definition(registration_id)
        if candidate is None:
            raise KeyError(registration_id)
        source, layer = candidate
        requested_service_type = normalize_type_alias(requested_service_type)
        if requested_service_type != source.service_type or getattr(requested_service_type, "__parameters__", ()):
            raise ValueError("Source inspection requires the definition's exact closed service key")
        self._area = self.blueprint.registration_area(layer)
        if self._profile is None or source.id not in layer.factory_ids:
            registration = self._specialize_registration(source, layer, requested_service_type)
        else:
            registration = self._profile.call(
                self._profile_phase,
                "factory specialization",
                self._specialize_registration,
                source,
                layer,
                requested_service_type,
                attempt=self._profile_attempt,
                definition=safe_definition(source.implementation),
            )
        component, _ = self._compile_registration(
            registration,
            layer,
            parent=None,
            argument=None,
            requested_service_type=requested_service_type,
            origin=self.blueprint.registration_origin(source.id, layer),
        )
        # An anchored singleton can carry an exported alias in its frozen view.
        # Source filtering always observes the definition-side contract/metadata.
        draft = cast(_ComponentDraft, self.graph.record(component.occurrence_id))
        draft.service_type = requested_service_type
        draft.name = registration.name
        draft.tags = tuple(registration.tags)
        draft.argument = None
        implementation_type = _source_registration_info(source, layer).implementation_type
        if implementation_type is not None:
            # Only the inspection root gains known instance/factory type evidence.
            # Ordinary component normalization and anchored activation stay intact.
            draft.implementation_type = constructor_type(implementation_type) or draft.implementation_type
        if self._profile is None:
            self.graph.freeze()
        else:
            self._profile.call(self._profile_phase, "graph freezing", self.graph.freeze, attempt=self._profile_attempt)
        return component

    def compile_execution(self) -> _ExecutionPlan:
        plan, _ = self._compile_execution_roots()
        return plan

    def _compile_execution_roots(
        self, service_types: Iterable[Any] | None = None, *, area: str | None = None
    ) -> tuple[_ExecutionPlan, dict[str, dict[Any, tuple[_CandidateRecord, ...]]] | None]:
        if self._source_inspection:
            raise RuntimeError("Source inspection cannot publish runtime plans")
        self._area = area
        roots: dict[Any, tuple[_RootPlan, ...]] = {}
        area_records: dict[str, dict[Any, tuple[_CandidateRecord, ...]]] | None = {} if self._capture_evidence else None
        selected_service_types = list(
            tuple(service_types)
            if service_types is not None
            else (self.blueprint.root_service_types() if area is None else self.blueprint.service_types(area))
        )
        if service_types is None and area is None:
            selected_service_types.extend(
                slot.service_type
                for slot in self.blueprint.slot_inputs
                if slot.service_type not in selected_service_types
            )
        if self._patterns and service_types is None and area is None:
            declared = (
                set(self.blueprint.service_types())
                | {
                    normalize_type_alias(target.service_type)
                    for layer in self.blueprint.layers
                    for declaration, _ in layer.warmup_declarations
                    for target in declaration.targets
                }
                | {
                    target.service_type
                    for boundary in self.blueprint.boundaries
                    for target in boundary.resolved_exposes
                }
            )
            selected_service_types = [
                service_type
                for service_type in selected_service_types
                if service_type in declared or get_origin(service_type) not in self._patterns
            ]
        if self._requested_provider_roots is not None and service_types is None:
            for annotation in self._requested_provider_roots:
                _, target = cast(tuple[str, Any], _provider_request(annotation))
                self._validate_provider_target(annotation, target)
                target = (_provider_target_collection(target) or (None, target))[1]
                if target not in selected_service_types:
                    selected_service_types.append(target)
        for service_type in selected_service_types:
            # Open generic registrations are reusable activation templates, not
            # directly resolvable roots. Closed occurrences compile on demand
            # from the concrete services discovered by the builder.
            if getattr(service_type, "__parameters__", ()):
                continue
            candidates = self._compile_candidates(service_type, parent=None, argument=None, root_only=True)
            eligible = tuple(candidate for candidate in candidates if candidate.eligible)
            if candidates and not eligible:
                self._early_rejected_root_services.add(service_type)
            roots[service_type] = tuple(
                _RootPlan(component=candidate.component, step=candidate.step, is_fallback=candidate.is_fallback)
                for candidate in eligible
            )
            slot_roots = self._matching_slots(service_type, all_components, None, None, deduplicate=False)
            unnamed = {slot.key: slot for slot, component in slot_roots if component.name is None}
            if len(unnamed) > 1 and not any(candidate.component.name is None for candidate in eligible):
                conflicts = tuple(unnamed.values())
                raise _slot_declaration_error(
                    "ambiguous-slot", f"Ambiguous root slot {service_type!r}", conflicts[0], conflicts[1:]
                )
            roots[service_type] += tuple(
                _RootPlan(component, _ProvidedStep(slot.runtime_input())) for slot, component in slot_roots
            )
            if self._capture_evidence:
                records = tuple(
                    _CandidateRecord(
                        component=candidate.component,
                        decision=CandidateDecision(
                            component_id=candidate.component.id,
                            outcome=(DecisionOutcome.selected if candidate.eligible else DecisionOutcome.rejected),
                            reason_codes=candidate.reason_codes,
                            reason=candidate.reason,
                            origin=_origin_evidence(candidate.origin),
                        ),
                        eligible=candidate.eligible,
                    )
                    for candidate in candidates
                )
                if area is None:
                    cast(dict[Any, tuple[_CandidateRecord, ...]], self.root_candidates)[service_type] = records
                else:
                    assert area_records is not None  # noqa: S101 -- capture invariant
                    area_records.setdefault(area, {})[service_type] = records
                if records:
                    if self._diagnostics:
                        cast(list[CompilationExplanation], self.decision_history).append(
                            CompilationExplanation(
                                subject=self._qualified_name(service_type),
                                path=(self._qualified_name(service_type),),
                                selected=tuple(record.decision for record in records if record.eligible),
                                rejected=tuple(record.decision for record in records if not record.eligible),
                            )
                        )
            if self._diagnostics:
                for candidate in eligible:
                    selected = CandidateDecision(
                        component_id=candidate.component.id,
                        outcome=DecisionOutcome.selected,
                        reason_codes=candidate.reason_codes,
                        reason=candidate.reason,
                        origin=_origin_evidence(candidate.origin),
                    )
                    cast(dict[int, CompilationExplanation], self.occurrence_explanations).setdefault(
                        candidate.component.occurrence_id,
                        CompilationExplanation(
                            subject=self._qualified_name(service_type),
                            path=(self._qualified_name(service_type),),
                            selected=(selected,),
                            rejected=tuple(record.decision for record in records if not record.eligible),
                        ),
                    )
            if area is None:
                selected_service_types.extend(
                    request for request in self._pattern_requests if request not in selected_service_types
                )
        provider_roots = self._compile_provider_roots(roots)
        if self._requested_provider_roots is not None and service_types is None:
            for annotation in self._requested_provider_roots:
                if not provider_roots.get(annotation):
                    raise ContainerBuildError(
                        f"No component satisfies declared provider root {annotation!r}",
                        code="provider-missing-component",
                        path=(self._qualified_name(annotation),),
                    )
        entrypoint_requests = (
            self.blueprint.entrypoints
            if area is None
            else (
                ()
                if self.blueprint.boundary(area) is None
                else cast(_BoundaryBlueprint, self.blueprint.boundary(area)).layer.entrypoints
            )
        )
        for entrypoint in entrypoint_requests:
            provider = _provider_request(entrypoint.service_type)
            if provider is None:
                continue
            self._validate_provider_target(entrypoint.service_type, provider[1])
            plans = provider_roots.get(entrypoint.service_type, ())
            if not plans:
                raise ContainerBuildError(
                    f"No component satisfies deferred root {provider[1]!r}",
                    code="provider-missing-component",
                    path=(self._qualified_name(entrypoint.service_type),),
                )
            roots[entrypoint.service_type] = plans

        default_root_groups = {
            service_type: _preferred_root_plans(plan for plan in plans if plan.component.name is None)
            for service_type, plans in roots.items()
        }
        return _ExecutionPlan(
            graph=self.graph,
            roots=roots,
            default_roots={service_type: plans[0] for service_type, plans in default_root_groups.items() if plans},
            default_root_groups=default_root_groups,
            build_args=self.build_args,
            provider_roots=types.MappingProxyType(provider_roots),
            managed_provider_roots=types.MappingProxyType(dict(self._managed_provider_roots)),
            slots=self.blueprint.slots,
            slot_inputs=self.blueprint.slot_inputs,
            ensured_import_modules=tuple(
                dict.fromkeys(
                    name
                    for layer in (*self.blueprint.layers, *(b.layer for b in self.blueprint.boundaries))
                    for name in layer.ensured_import_modules
                )
            ),
        ), area_records

    def compile(
        self,
        service_types: Iterable[Any] | None = None,
        *,
        area: str | None = None,
        include_boundaries: bool = True,
        clean_orphans: bool = True,
    ) -> _PlanSet:
        execution, area_records = self._compile_execution_roots(service_types, area=area)
        if area_records is None:
            area_records = {}
        roots = execution.roots
        provider_roots = execution.provider_roots
        architecture_roots = [(area, service, root) for service, plans in roots.items() for root in plans]
        analysis = _ANALYSIS_STATE.get()
        if analysis is not None and service_types is None and area is None:
            execution = _compile_warmup_plans(execution, self._budget, blueprint=self.blueprint)
            # Capture the primary emitted plan before inspection-only roots can fail.
            # The detached graph also prevents later inspection mutations leaking in.
            analysis.plan = _project_execution_plan(execution, clone_graph=True)
            if analysis.composition is not None:
                analysis.composition._seal(self.blueprint, execution.identity, execution.build_args)
        if service_types is None and area is None and include_boundaries:
            for boundary in self.blueprint.boundaries:
                self._area = boundary.name
                local_records: dict[Any, tuple[_CandidateRecord, ...]] = {}
                local_service_types = self.blueprint.service_types(boundary.name)
                entrypoint_types = tuple(
                    (_collection_request(entrypoint.service_type) or (None, entrypoint.service_type))[1]
                    for entrypoint in boundary.layer.entrypoints
                )
                for service_type in dict.fromkeys((*local_service_types, *entrypoint_types)):
                    if getattr(service_type, "__parameters__", ()):
                        continue
                    candidates = self._compile_candidates(service_type, parent=None, argument=None, root_only=True)
                    eligible = tuple(candidate for candidate in candidates if candidate.eligible)
                    plans = tuple(
                        _RootPlan(component=candidate.component, step=candidate.step, is_fallback=candidate.is_fallback)
                        for candidate in eligible
                    )
                    architecture_roots.extend(
                        (boundary.name, service_type, plan)
                        for plan in plans
                        if plan.component.boundary == boundary.name
                    )
                    local_records[service_type] = tuple(
                        _CandidateRecord(
                            component=candidate.component,
                            decision=CandidateDecision(
                                component_id=candidate.component.id,
                                outcome=(DecisionOutcome.selected if candidate.eligible else DecisionOutcome.rejected),
                                reason_codes=candidate.reason_codes,
                                reason=candidate.reason,
                                origin=_origin_evidence(candidate.origin),
                            ),
                            eligible=candidate.eligible,
                        )
                        for candidate in candidates
                    )
                area_records[boundary.name] = local_records
            self._area = None
        if not clean_orphans and service_types is None and self._has_dependency_only:
            areas = (
                (
                    (None, self.blueprint.root_service_types()),
                    *(
                        (boundary.name, self.blueprint.service_types(boundary.name))
                        for boundary in self.blueprint.boundaries
                    ),
                )
                if area is None
                else ((area, self.blueprint.service_types(area)),)
            )
            for orphan_area, orphan_types in areas:
                self._area = orphan_area
                for service_type in orphan_types:
                    if getattr(service_type, "__parameters__", ()):
                        continue
                    candidates = self._compile_candidates(
                        service_type, parent=None, argument=None, dependency_only_only=True
                    )
                    architecture_roots.extend(
                        (orphan_area, service_type, _RootPlan(candidate.component, candidate.step))
                        for candidate in candidates
                        if candidate.eligible
                    )
            self._area = area
        # Reduced builds validate and plan warmups against drafts, then freeze
        # only the successful runtime closure. Failed finalization freezes all
        # records before publishing its evidence. Source/retry graphs keep the
        # ordinary freeze boundary.
        if self._explain_metadata or self._profile_phase != "primary compilation":
            if self._profile is None:
                self.graph.freeze()
            else:
                self._profile.call(
                    self._profile_phase, "graph freezing", self.graph.freeze, attempt=self._profile_attempt
                )
        default_root_groups = {
            service_type: _preferred_root_plans(plan for plan in plans if plan.component.name is None)
            for service_type, plans in roots.items()
        }
        return _PlanSet(
            graph=self.graph,
            warmup_steps=execution.warmup_steps,
            warmup_infos=execution.warmup_infos,
            warmup_fingerprint=execution.warmup_fingerprint,
            identity=execution.identity,
            slot_inputs=execution.slot_inputs,
            required_container_slots=execution.required_container_slots,
            diagnostics=self._diagnostics,
            fallback_ids=frozenset(self._fallback_component_ids),
            roots=roots,
            default_roots={service_type: plans[0] for service_type, plans in default_root_groups.items() if plans},
            default_root_groups=default_root_groups,
            _blueprint=self.blueprint,
            build_args=self.build_args,
            compiler_issues=tuple(self.issues),
            root_candidates=types.MappingProxyType(self.root_candidates),
            occurrence_explanations=types.MappingProxyType(self.occurrence_explanations),
            occurrence_origins=types.MappingProxyType(self.origins),
            decorator_explanations=types.MappingProxyType(self.decorator_explanations),
            parameter_explanations=types.MappingProxyType(
                {
                    occurrence: types.MappingProxyType(records)
                    for occurrence, records in self.parameter_explanations.items()
                }
            ),
            generic_explanations=types.MappingProxyType(self.generic_explanations),
            occurrence_layers=_OccurrenceLayers(self.graph, types.MappingProxyType(self.origins)),
            provider_roots=types.MappingProxyType(provider_roots),
            managed_provider_roots=types.MappingProxyType(self._managed_provider_roots),
            architecture_roots=tuple(architecture_roots),
            area_root_candidates=types.MappingProxyType(
                {name: types.MappingProxyType(records) for name, records in area_records.items()}
            ),
            census_sources=types.MappingProxyType(
                {
                    **{key: value.id for key, value in self._specialized_registration_sources.items()},
                    **self._pattern_sources,
                }
            ),
        )

    def _provider_subtree_depth(self, component: Component) -> int:
        cached = self._provider_view_depths.get(component.occurrence_id)
        if cached is not None:
            return cached
        children = (*component.dependencies, *component.pre_configurations)
        depth = 1 + max((self._provider_subtree_depth(child) for child in children), default=0)
        for decorator in component.decorators:
            depth = max(depth, self._provider_subtree_depth(decorator))
        self._provider_view_depths[component.occurrence_id] = depth
        return depth

    def _provider_view(self, source: Component, parent: Component) -> Component:
        if self._budget is not None:
            ancestors = []
            ancestor: Component | None = parent
            while ancestor is not None:
                ancestors.append(ancestor.service_type)
                ancestor = ancestor.parent
            self._budget.occurrence(
                self._profile_phase,
                depth=len(ancestors) + self._provider_subtree_depth(source),
                path=lambda: (
                    *[safe_definition(item) for item in reversed(ancestors)],
                    safe_definition(source.service_type),
                ),
                origin=self.origins.get(source.occurrence_id),
                compiler=self,
            )
        if self._profile is not None:
            self._profile.count("graph occurrences")
        return self.graph.view(source, parent)

    def _managed_adapter_target(self, step: _Step) -> _Step:
        # Memo keys are identities. Keep source roots (and their descendants)
        # alive even when conversion replaces a temporary collection step.
        self._managed_adapter_sources[id(step)] = step
        return _managed_target_step(step, self._managed_adapter_memo)

    def _provider_root_component(
        self,
        annotation: Any,
        mode: typing.Literal["sync", "async"],
        target_component: Component,
        target_step: _Step,
    ) -> _RootPlan:
        provider, draft = self._draft(
            component_id=f"provider-root:{self._qualified_name(annotation)}:{target_component.id}",
            service_type=annotation,
            implementation=get_origin(annotation),
            lifespan="transient",
            name=target_component.name,
            tags=target_component.tags,
            kind=(ComponentKind.managed_provider if _is_managed_provider(annotation) else ComponentKind.provider),
            activation=ComponentActivation.deferred,
            parent=None,
            provider_mode=mode,
            origin=self.origins.get(target_component.occurrence_id),
        )
        draft.boundary = target_component.boundary
        cloned_target = self._provider_view(target_component, provider)
        if self._profile is not None:
            self._profile.count("provider target views")
            self._profile.count("provider adapters")
        draft.dependency_ids = (cloned_target.occurrence_id,)
        explanation = self.occurrence_explanations.get(target_component.occurrence_id)
        if explanation is not None:
            if self._diagnostics:
                cast(dict[int, CompilationExplanation], self.occurrence_explanations)[provider.occurrence_id] = replace(
                    explanation,
                    subject=self._qualified_name(annotation),
                )
        return _RootPlan(
            provider,
            (_ManagedProviderStep if _is_managed_provider(annotation) else _ProviderStep)(
                mode,
                self._managed_adapter_target(target_step) if _is_managed_provider(annotation) else target_step,
                **(
                    {"cleanup_sync_supported": not _managed_async_cleanup(target_component)}
                    if _is_managed_provider(annotation)
                    else {}
                ),
            ),
        )

    def _provider_collection_root(
        self,
        annotation: Any,
        mode: typing.Literal["sync", "async"],
        collection_type: type,
        target_type: Any,
        targets: tuple[_RootPlan, ...],
    ) -> _RootPlan:
        provider, provider_draft = self._draft(
            component_id=f"provider-root:{self._qualified_name(annotation)}",
            service_type=annotation,
            implementation=get_origin(annotation),
            lifespan="transient",
            name=None,
            tags=(),
            kind=(ComponentKind.managed_provider if _is_managed_provider(annotation) else ComponentKind.provider),
            activation=ComponentActivation.deferred,
            parent=None,
            provider_mode=mode,
            origin=_synthetic_origin(),
        )
        target_request = get_args(annotation)[0]
        collection, collection_draft = self._draft(
            component_id=f"provider-root-collection:{self._qualified_name(annotation)}",
            service_type=target_request,
            implementation=collection_type,
            lifespan="transient",
            name=None,
            tags=(),
            kind=ComponentKind.collection,
            activation=ComponentActivation.collection,
            parent=provider,
            origin=_synthetic_origin(),
        )
        slots = (
            self._matching_slots(target_type, default_component_filter, collection, None)
            if self.blueprint.slot_definitions(target_type, self._area)
            and not any(not isinstance(plan.step, _ProvidedStep) for plan in targets)
            else ()
        )
        if self.blueprint.slot_definitions(target_type, self._area) and not any(
            not isinstance(plan.step, _ProvidedStep) for plan in targets
        ):
            targets = tuple(_RootPlan(component, _ProvidedStep(slot.runtime_input())) for slot, component in slots)
        members = tuple(self._provider_view(plan.component, collection) for plan in targets)
        if self._profile is not None:
            self._profile.count("provider target views", len(members))
            self._profile.count("provider adapters")
        collection_draft.dependency_ids = tuple(member.occurrence_id for member in members)
        provider_draft.dependency_ids = (collection.occurrence_id,)
        target_steps = tuple(plan.step for plan in targets)
        step = _CollectionStep(
            collection_type,
            target_steps,
            all(target.sync_supported for target in target_steps),
        )
        if self._diagnostics:
            self._record_component_decision(
                provider,
                subject=self._qualified_name(annotation),
                code="included-collection",
                reason=f"The deferred collection target {self._qualified_name(target_type)} was frozen at build time",
            )
        return _RootPlan(
            provider,
            (_ManagedProviderStep if _is_managed_provider(annotation) else _ProviderStep)(
                mode,
                self._managed_adapter_target(step) if _is_managed_provider(annotation) else step,
                **(
                    {"cleanup_sync_supported": not _managed_async_cleanup(collection)}
                    if _is_managed_provider(annotation)
                    else {}
                ),
            ),
        )

    def _slot_provider_roots(
        self, annotation: Any, mode: typing.Literal["sync", "async"], registrations: tuple[_RootPlan, ...]
    ) -> tuple[_RootPlan, ...]:
        service_type = get_args(annotation)[0]
        plans: list[_RootPlan] = []
        unnamed: dict[tuple[Any, ...], _SlotDefinition] = {}
        for definition in self.blueprint.slot_definitions(service_type, self._area):
            provider, draft = self._draft(
                component_id=(
                    f"provider-root:{self._qualified_name(annotation)}:{definition.binding or definition.name}"
                ),
                service_type=annotation,
                implementation=get_origin(annotation),
                lifespan="transient",
                name=definition.name,
                tags=definition.tags,
                kind=ComponentKind.managed_provider if _is_managed_provider(annotation) else ComponentKind.provider,
                activation=ComponentActivation.deferred,
                parent=None,
                provider_mode=mode,
                origin=definition.origin,
            )
            matches = self._matching_slots(service_type, all_components, provider, None, definitions=(definition,))
            if not matches:
                continue
            slot, component = matches[0]
            if slot.name is None:
                unnamed.setdefault(slot.key, slot)
            draft.dependency_ids = (component.occurrence_id,)
            plans.append(
                _RootPlan(
                    provider,
                    (_ManagedProviderStep if _is_managed_provider(annotation) else _ProviderStep)(
                        mode, _ProvidedStep(slot.runtime_input())
                    ),
                )
            )
        if len(unnamed) > 1 and not any(root.component.name is None for root in registrations):
            conflicts = tuple(unnamed.values())
            raise _slot_declaration_error(
                "ambiguous-slot",
                f"Ambiguous deferred root slot {service_type!r}",
                conflicts[0],
                conflicts[1:],
                path=(self._qualified_name(annotation),),
            )
        return tuple(plans)

    def _compile_provider_roots(
        self,
        roots: Mapping[Any, tuple[_RootPlan, ...]],
    ) -> dict[Any, tuple[_RootPlan, ...]]:
        provider_roots: dict[Any, tuple[_RootPlan, ...]] = {}
        requested = self._requested_provider_roots
        boundary = self.blueprint.boundary(self._area) if self._area is not None else None
        if requested is not None:
            entrypoints = (
                self.blueprint.entrypoints
                if self._area is None
                else (boundary.layer.entrypoints if boundary is not None else ())
            )
            requested = tuple(
                dict.fromkeys(
                    (
                        *requested,
                        *(
                            entrypoint.service_type
                            for entrypoint in entrypoints
                            if _provider_request(entrypoint.service_type) is not None
                        ),
                    )
                )
            )
        public_requests = None if requested is None else frozenset(requested)
        # A managed acquisition may perform arbitrary already-compiled root
        # lookups through ResolutionContext. Keep its complete scalar closure
        # whenever a managed handle or an inherited activation may enter it.
        requires_managed_context = (
            requested is None
            or any(_is_managed_provider(annotation) for annotation in requested)
            or bool(self._anchored_singletons or self._anchored_pre_configurations)
            # Independent boundary roots are compiled after this preparation.
            or bool(self.blueprint.boundaries)
            or any(
                draft.kind is ComponentKind.managed_provider
                or draft.scope_policy == "task_per_call"
                or _is_managed_provider(draft.service_type)
                for draft in self.graph._drafts.values()
            )
        )
        managed_requests = (
            None
            if requested is None
            else frozenset(AsyncManagedProvider[target] for annotation in requested for target in get_args(annotation))
        )
        if self._profile is not None:
            self._profile.count("provider induced component copies", 0)
        for service_type, target_plans in tuple(roots.items()):
            if _provider_request(service_type) is not None or _collection_request(service_type) is not None:
                continue
            base_records = self.root_candidates.get(service_type, ())
            slot_family = bool(self.blueprint.slot_definitions(service_type, self._area)) and not any(
                not isinstance(plan.step, _ProvidedStep) for plan in target_plans
            )
            if (
                not target_plans
                and not base_records
                and service_type not in self._early_rejected_root_services
                and not slot_family
            ):
                # Dependency-only declarations do not create automatic provider
                # families, including synthetic empty collection providers.
                continue
            origins = (
                {record.component.occurrence_id: record.decision.origin for record in base_records}
                if self._capture_evidence
                else _EMPTY_EVIDENCE
            )
            for provider_type, mode in (
                (Provider, "sync"),
                (AsyncProvider, "async"),
                (ManagedProvider, "sync"),
                (AsyncManagedProvider, "async"),
            ):
                annotation = provider_type[service_type]
                include_scalar = public_requests is None or annotation in public_requests
                internal_scalar = provider_type is AsyncManagedProvider and requires_managed_context
                include_collections = (
                    public_requests is None
                    or any(
                        provider_type[target] in public_requests
                        for target in (list[service_type], tuple[service_type, ...], set[service_type])
                    )
                    or (
                        provider_type is AsyncManagedProvider
                        and managed_requests is not None
                        and any(
                            provider_type[target] in managed_requests
                            for target in (list[service_type], tuple[service_type, ...], set[service_type])
                        )
                    )
                )
                if not include_scalar and not internal_scalar and not include_collections:
                    continue
                registration_targets = tuple(plan for plan in target_plans if not isinstance(plan.step, _ProvidedStep))
                plans = tuple(
                    replace(
                        self._provider_root_component(annotation, mode, plan.component, plan.step),
                        is_fallback=plan.is_fallback,
                    )
                    for plan in registration_targets
                    if include_scalar or internal_scalar
                )
                if (include_scalar or internal_scalar) and self.blueprint.slot_definitions(service_type, self._area):
                    plans += self._slot_provider_roots(annotation, mode, registration_targets)
                if internal_scalar:
                    self._managed_provider_roots[annotation] = plans
                if include_scalar:
                    provider_roots[annotation] = plans
                if self._capture_evidence:
                    records: list[_CandidateRecord] = []
                    record_targets = tuple(_RootPlan(plan.component.dependencies[0], plan.step) for plan in plans)
                    for plan, target in zip(plans, record_targets, strict=True) if include_scalar else ():
                        origin = origins.get(target.component.occurrence_id, _synthetic_origin())
                        records.append(
                            _CandidateRecord(
                                plan.component,
                                CandidateDecision(
                                    plan.component.id,
                                    DecisionOutcome.selected,
                                    (
                                        ("provider-target-frozen", "selected-fallback")
                                        if target.is_fallback
                                        else ("provider-target-frozen",)
                                    ),
                                    "The provider target plan was selected and frozen during compilation",
                                    _origin_evidence(origin),
                                ),
                                True,
                            )
                        )
                    if include_scalar:
                        cast(dict[Any, tuple[_CandidateRecord, ...]], self.root_candidates)[annotation] = tuple(records)

                unnamed_targets = _preferred_root_plans(
                    plan
                    for plan in target_plans
                    if plan.component.name is None and not isinstance(plan.step, _ProvidedStep)
                )
                for collection_type in (list, tuple, set):
                    collection_target = (
                        tuple[service_type, ...] if collection_type is tuple else collection_type[service_type]
                    )
                    collection_annotation = provider_type[collection_target]
                    include_collection = public_requests is None or collection_annotation in public_requests
                    internal_collection = (
                        requires_managed_context
                        and provider_type is AsyncManagedProvider
                        and (managed_requests is None or collection_annotation in managed_requests)
                    )
                    if not include_collection and not internal_collection:
                        continue
                    collection_plan = self._provider_collection_root(
                        collection_annotation,
                        mode,
                        collection_type,
                        service_type,
                        unnamed_targets,
                    )
                    collection_plans = (collection_plan,)
                    if internal_collection:
                        self._managed_provider_roots[collection_annotation] = collection_plans
                    if not include_collection:
                        continue
                    provider_roots[collection_annotation] = collection_plans
                    if self._capture_evidence:
                        cast(dict[Any, tuple[_CandidateRecord, ...]], self.root_candidates)[collection_annotation] = (
                            _CandidateRecord(
                                collection_plan.component,
                                CandidateDecision(
                                    collection_plan.component.id,
                                    DecisionOutcome.selected,
                                    ("included-collection", "provider-target-frozen"),
                                    "The provider collection membership was selected and frozen during compilation",
                                    _origin_evidence(_synthetic_origin()),
                                ),
                                True,
                            ),
                        )
        return provider_roots

    def _specialize_registration(
        self,
        registration: legacy._Registration,
        layer: _Layer,
        requested_service_type: Any,
    ) -> legacy._Registration:
        specialize_constructor = (
            registration.id in layer.fallback_ids
            and get_origin(requested_service_type) is not None
            and constructor_type(registration.implementation) is not None
            and not registration.is_instance
        )
        if registration.id not in layer.factory_ids and not specialize_constructor:
            return registration
        if self._profile is not None:
            self._profile.count("factory specialization requests")
        key = (registration.id, _runtime_type_key(requested_service_type))
        cached = self._specialized_factories.get(key)
        if cached is not None:
            return cached

        self._admit_preparation(requested_service_type, self.blueprint.registration_origin(registration.id, layer))
        is_pattern = registration.id in layer.pattern_ids
        dependency_annotations: tuple[tuple[str, Any, Any], ...] = ()
        result_annotation = inspect.Signature.empty
        if is_pattern:
            pattern_stack = [item for item in self._stack if item.id in self._pattern_sources]
            active = [item for item in pattern_stack if self._pattern_sources[item.id] == registration.id]
            if (
                len(active) >= 16 and patterns.size(requested_service_type) >= patterns.size(active[-1].service_type)
            ) or (
                len(pattern_stack) >= 32
                and patterns.size(requested_service_type) >= patterns.size(pattern_stack[-1].service_type)
            ):
                raise ContainerBuildError(
                    "Registration pattern specialization keeps expanding; non-shrinking paths are limited to "
                    "16 active specializations of one template or 32 across all templates",
                    code="pattern-non-terminating-expansion",
                    path=self._current_path(requested_service_type),
                )
            factory = cast(Callable[..., Any], registration.implementation)
            result_annotation = _factory_result_annotation(factory) if _analysis_active() else inspect.Signature.empty
            annotations = tuple(dependency.service_type for dependency in registration.dependencies.values())
            try:
                bindings = patterns.factory_bindings(registration.service_type, requested_service_type, annotations)
                if _analysis_active() and result_annotation is not inspect.Signature.empty:
                    result = _resolve_factory_typevars(result_annotation, bindings)
                    if _analysis_active() and (not patterns.equivalent(result, requested_service_type)):
                        _analysis_issue(
                            ContainerBuildError(
                                "Factory result annotation conflicts with its closed pattern service",
                                code="pattern-incompatible-binding",
                            )
                        )
                    if _analysis_active():
                        _verify_check(
                            patterns.factory_bindings,
                            registration.service_type,
                            requested_service_type,
                            (*annotations, result_annotation),
                            code="pattern-incompatible-binding",
                        )
                    result_annotation = result
                if any(_unsupported_factory_type_parameters(annotation) for annotation in annotations):
                    raise patterns.PatternError("Pattern factory dependencies support TypeVar parameters only")
                dependencies = {}
                for name, dependency in registration.dependencies.items():
                    before = dependency.declared_service_type
                    after = _resolve_factory_typevars(dependency.service_type, bindings)
                    specialized_dependency = legacy.Dependency(
                        name=dependency.name,
                        parent_implementation=factory,
                        service_type=after,
                        settings=dependency.settings,
                        default_value=dependency.default_value,
                    )
                    specialized_dependency.declared_service_type = _resolve_factory_typevars(
                        dependency.declared_service_type, bindings
                    )
                    dependencies[name] = specialized_dependency
                    if self._diagnostics:
                        dependency_annotations += ((name, before, after),)
            except patterns.PatternError as error:
                raise ContainerBuildError(
                    str(error), code=error.code, path=self._current_path(requested_service_type)
                ) from error
        elif specialize_constructor:
            dependencies, dependency_annotations = _specialized_fallback_dependencies(
                registration, requested_service_type, capture_annotations=self._diagnostics
            )
        else:
            dependencies, dependency_annotations, result_annotation = _specialized_factory_dependencies(
                registration,
                requested_service_type,
                layer.factory_specializations.get(registration.id),
                capture_annotations=self._diagnostics,
            )
        is_open_specialization = registration.service_type != requested_service_type
        if not is_open_specialization and dependencies is registration.dependencies:
            if self._capture_evidence:
                cast(dict[str, tuple[Any, bool | None]], self._factory_result_types)[registration.id] = (
                    result_annotation,
                    _analysis_factory_compatibility(result_annotation, registration.service_type)
                    if _analysis_active()
                    else None,
                )
            self._specialized_factories[key] = registration
            return registration

        if self._budget is not None:
            self._budget.admit(
                "specialization_materializations",
                self._profile_phase,
                path=self._current_path(requested_service_type),
                origin=self.blueprint.registration_origin(registration.id, layer),
                compiler=self,
            )
        specialized = legacy._Registration(
            activator_class=registration.activator_class,
            service_type=requested_service_type,
            implementation=registration.implementation,
            lifespan=registration.lifespan,
            name=registration.name,
            parent_node_filter=registration.parent_node_filter,
            tags=registration.tags,
        )
        specialized.id = (
            _specialized_component_id(registration.id, requested_service_type)
            if is_open_specialization
            else registration.id
        )
        specialized.declared_service_type = registration.declared_service_type
        specialized.dependencies = dependencies
        if self._capture_evidence:
            cast(dict[str, tuple[Any, bool | None]], self._factory_result_types)[specialized.id] = (
                result_annotation,
                _analysis_factory_compatibility(result_annotation, specialized.service_type)
                if _analysis_active()
                else None,
            )
        if self._diagnostics and dependency_annotations:
            cast(dict[str, tuple[tuple[str, Any, Any], ...]], self._specialized_dependency_annotations)[
                specialized.id
            ] = dependency_annotations
        if self._diagnostics and is_pattern:
            # Pattern bindings are a separate scope from service bindings.
            # Number duplicate names deterministically instead of implying they
            # are one TypeVar merely because their display names match.
            seen: dict[str, int] = {}
            rendered: list[tuple[str, str]] = []
            for binding_key, value in sorted(
                bindings.items(),
                key=lambda item: (
                    item[0] if isinstance(item[0], str) else getattr(item[0], "__name__", ""),
                    self._qualified_name(item[1]),
                ),
            ):
                name = binding_key if isinstance(binding_key, str) else getattr(binding_key, "__name__", "TypeVar")
                seen[name] = seen.get(name, 0) + 1
                rendered_name = name if isinstance(binding_key, str) else f"{name}#{seen[name]}"
                rendered.append((rendered_name, self._qualified_name(value)))
            cast(dict[str, tuple[tuple[str, str], ...]], self._factory_pattern_bindings)[specialized.id] = tuple(
                rendered
            )
        self._specialized_registration_sources[specialized.id] = registration
        self._specialized_factories[key] = specialized
        if self._profile is not None:
            self._profile.count("factory specialization materializations")
        self._specialized_service_groups[specialized.id] = layer.service_groups.get(
            registration.id, _EMPTY_SERVICE_GROUPS
        )
        if is_pattern:
            self._pattern_sources[specialized.id] = registration.id
        return specialized

    def _service_groups_for(self, registration: legacy._Registration, layer: _Layer) -> frozenset[ServiceGroup]:
        """Resolve membership for either a definition or its specialized copy."""
        registration_id = registration.id
        return self._specialized_service_groups.get(
            registration_id,
            layer.service_groups.get(registration_id, _EMPTY_SERVICE_GROUPS),
        )

    def _template_label(self, value: Any) -> str:
        return self._qualified_name(value)

    def _select_service_target(
        self,
        selector: ServiceGroup | DerivedServices,
        registration: legacy._Registration,
        layer: _Layer,
        requested_service_type: Any,
    ) -> _ServiceTarget | None:
        """Project an already visible concrete candidate, preserving definition identity."""
        source = self._specialized_registration_sources.get(registration.id, registration)
        groups = self._service_groups_for(registration, layer)
        selector_identity = selector if isinstance(selector, ServiceGroup) else selector.service_type
        source_type = source.service_type
        key = (
            isinstance(selector, ServiceGroup),
            id(selector_identity),
            id(registration),
            id(source),
            id(source_type),
            id(layer),
            id(requested_service_type),
            tuple(sorted(id(group) for group in groups)) if groups else (),
            self._area,
        )
        cached = self._service_target_cache.get(key)
        if cached is not None:
            return cached[1]
        try:
            result = _select_service_target(
                selector,
                registration_id=source.id,
                registered_service_type=source.service_type,
                requested_service_type=requested_service_type,
                groups=groups,
            )
            # Keep all identity-keyed inputs alive, including negative requests.
            # Only pure membership/projection is cached; predicates still run for
            # each occurrence, after the ordinary visibility/candidate pipeline.
            inputs = (selector_identity, registration, source, source_type, layer, requested_service_type, groups)
            self._service_target_cache[key] = inputs, result
            return result
        except (TypeError, ValueError) as error:
            label = (
                f"service group {selector.name!r}"
                if isinstance(selector, ServiceGroup)
                else f"derived services {selector.service_type!r}"
            )
            raise ContainerBuildError(
                f"Registration {source.id} for {self._qualified_name(requested_service_type)} "
                f"cannot satisfy {label}: {error}",
                code="service-group-incompatible"
                if isinstance(selector, ServiceGroup)
                else "service-target-projection",
                path=self._current_path(requested_service_type),
            ) from error

    def _select_service_targets(
        self,
        selector: ServiceGroup | DerivedServices,
        candidates: Iterable[tuple[legacy._Registration, _Layer, Any]],
    ) -> tuple[_ServiceTarget, ...]:
        """Select a finite, already visible candidate stream in its existing order.

        Repeated views of one definition/request/owner produce one target. This
        does not discover requests or collapse distinct registrations of a class.
        """
        selected: list[_ServiceTarget] = []
        seen: set[tuple[str, tuple[Any, ...], str]] = set()
        for registration, layer, request in candidates:
            target = self._select_service_target(selector, registration, layer, request)
            if target is None:
                continue
            key = (target.registration_id, _runtime_type_key(normalize_type_alias(request)), layer.owner_token)
            if key not in seen:
                seen.add(key)
                selected.append(target)
        return tuple(selected)

    def _pattern_candidates(
        self,
        service_type: Any,
        registrations: list[tuple[legacy._Registration, _Layer]],
        *,
        root_only: bool = False,
        dependency_only_only: bool = False,
    ) -> tuple[list[tuple[legacy._Registration, _Layer]], list[_CompiledCandidate]]:
        available = [
            item
            for item in self._patterns.get(get_origin(service_type), ())
            if self.blueprint.registration_area(item[1]) == self._area
            or any(item[0].id == registration.id for registration, _ in registrations)
        ]
        if dependency_only_only or (root_only and self._has_dependency_only):
            available = [
                item
                for item in available
                if (item[1].root_policies.get(item[0].id) == "dependency_only") == dependency_only_only
            ]
        exact = [item for item in registrations if item[0].id not in item[1].pattern_ids]
        try:
            winners = exact or _winning_patterns(available, service_type)
        except ContainerBuildError as error:
            if self._diagnostics:
                cast(list[CompilationExplanation], self.decision_history).append(
                    CompilationExplanation(
                        subject=self._qualified_name(service_type),
                        path=self._current_path(service_type),
                        selected=(),
                        rejected=tuple(
                            CandidateDecision(
                                registration.id,
                                DecisionOutcome.rejected,
                                (error.code or "pattern-invalid",),
                                "The structural templates cannot select a unique supported specialization",
                                _origin_evidence(self.blueprint.registration_origin(registration.id, layer)),
                            )
                            for registration, layer in available
                        ),
                    )
                )
            raise ContainerBuildError(str(error), code=error.code, path=self._current_path(service_type)) from error
        selected_ids = {registration.id for registration, _ in winners}
        rejected = []
        for registration, layer in available:
            if registration.id in selected_ids:
                continue
            if exact:
                code, reason = "pattern-shadowed-by-exact", "An exact closed registration takes precedence"
            elif patterns.match(registration.service_type, service_type) is None:
                code, reason = "pattern-mismatch", "The template structure or TypeVar domain does not match"
            else:
                code, reason = "pattern-less-specific", "A structurally more specific template takes precedence"
            rejected.append(
                _CompiledCandidate(
                    _boundary_component(
                        registration,
                        service_type=service_type,
                        build_args=self.build_args,
                        boundary=self.blueprint.registration_area(layer),
                        budget_state=self._budget,
                    ),
                    _ValueStep(None),
                    self.blueprint.registration_origin(registration.id, layer),
                    False,
                    (code,),
                    reason,
                )
            )
        if winners and not exact and self._area is None:
            self._pattern_requests[service_type] = None
        return winners, rejected

    def _draft(
        self,
        *,
        component_id: str,
        service_type: Any,
        implementation: Any,
        lifespan: Lifespan,
        name: str | None,
        tags: Iterable[legacy.Tag],
        kind: ComponentKind,
        activation: ComponentActivation,
        parent: Component | None,
        argument: str | None = None,
        requires_async: bool = False,
        manages_cleanup: bool = False,
        position: int | None = None,
        provider_mode: typing.Literal["sync", "async"] | None = None,
        build_args: Mapping[str, Any] | None = None,
        origin: _Origin | None = None,
        declared_service_type: Any | None = None,
        implementation_type: type | object = _IMPLEMENTATION_TYPE_UNSET,
    ) -> tuple[Component, _ComponentDraft]:
        if self._budget is not None:
            path = []
            ancestor = parent
            while ancestor is not None:
                path.append(ancestor.service_type)
                ancestor = ancestor.parent

            def witness() -> tuple[str, ...]:
                return (*[safe_definition(item) for item in reversed(path)], safe_definition(service_type))

            self._budget.occurrence(
                self._profile_phase,
                depth=1 + len(path),
                path=witness,
                origin=origin,
                compiler=self,
            )
        occurrence = self._next_occurrence
        self._next_occurrence += 1
        if self._profile is not None:
            self._profile.count("graph occurrences")
            self._profile.count("physical component records")
        cache_owner, cleanup_owner, owner_id, ownership_reason = self._compiled_ownership(
            lifespan,
            kind,
            manages_cleanup,
        )
        draft = _ComponentDraft(
            _definitions=self.graph._definitions,
            id=component_id,
            occurrence_id=occurrence,
            service_type=service_type,
            implementation=implementation,
            implementation_type=(
                normalize_implementation_type(implementation, service_type)
                if implementation_type is _IMPLEMENTATION_TYPE_UNSET
                else cast(type, implementation_type)
            ),
            lifespan=lifespan,
            name=name,
            tags=tuple(tags),
            build_args=self.build_args if build_args is None else build_args,
            kind=kind,
            activation=activation,
            requires_async=requires_async,
            manages_cleanup=manages_cleanup,
            cache_owner=cache_owner,
            cleanup_owner=cleanup_owner,
            owner_id=owner_id,
            ownership_reason=ownership_reason,
            provider_mode=provider_mode,
            position=position,
            parent_id=None if parent is None else parent.occurrence_id,
            argument=argument,
            boundary=(origin.boundary if origin is not None else self._area),
            declared_service_type=declared_service_type,
        )
        component = self.graph.add(draft)
        if self._capture_evidence:
            cast(dict[int, DefinitionOrigin], self.origins)[occurrence] = _origin_evidence(
                origin or _synthetic_origin()
            )
        return component, draft

    def _count_candidate_definition(self, registration: legacy._Registration, service_type: Any, unit: str) -> None:
        if self._profile is not None:
            self._profile.count_definition(
                safe_definition(registration.implementation),
                unit,
                root=safe_definition(self._frames[0].label if self._frames else service_type),
                definition_id=registration.id,
            )

    def _compile_candidates(
        self,
        service_type: Any,
        parent: Component | None,
        argument: str | None,
        *,
        deferred_mode: typing.Literal["sync", "async"] | None = None,
        provider_map_group: ProviderMapGroup[Any, Any] | None = None,
        root_only: bool = False,
        dependency_only_only: bool = False,
        fallback_only: bool = False,
        strict_candidates: dict[int, _ScalarCandidateDetails] | None = None,
    ) -> list[_CompiledCandidate]:
        if fallback_only and not self._has_fallbacks:
            return []
        service_type = normalize_type_alias(service_type)
        local_registrations = self.blueprint.local_registrations(self._area, service_type)
        visible_registrations = self.blueprint.visible_registrations(service_type, self._area)
        first_open_local = None
        open_service_type = None
        if self._has_fallbacks:
            local_registrations = [
                item for item in local_registrations if (item[0].id in item[1].fallback_ids) == fallback_only
            ]
            visible_registrations = [
                item for item in visible_registrations if (item[0].id in item[1].fallback_ids) == fallback_only
            ]
            if fallback_only and (open_service_type := get_origin(service_type)) is not None:
                # Explicit fallbacks remain available even when exact ordinary
                # registrations exist but fail the request's filter.
                if strict_candidates is not None:
                    first_open_local = len(local_registrations)
                local_registrations.extend(
                    item
                    for item in self.blueprint.local_registrations(self._area, open_service_type)
                    if item[0].id in item[1].fallback_ids
                )
        if dependency_only_only or (root_only and self._has_dependency_only):
            local_registrations = [
                item
                for item in local_registrations
                if (item[1].root_policies.get(item[0].id) == "dependency_only") == dependency_only_only
            ]
            visible_registrations = [
                item
                for item in visible_registrations
                if (item[1].root_policies.get(item[0].id) == "dependency_only") == dependency_only_only
            ]
        candidates: list[_CompiledCandidate] = []
        if self._patterns and not fallback_only:
            local_registrations, candidates = self._pattern_candidates(
                service_type, local_registrations, root_only=root_only, dependency_only_only=dependency_only_only
            )
        registrations: list[tuple[legacy._Registration, _Layer, _VisibilityTarget | None]] = [
            *((registration, layer, None) for registration, layer in local_registrations),
            *visible_registrations,
        ]
        if not registrations and not fallback_only and (open_service_type := get_origin(service_type)) is not None:
            if strict_candidates is not None:
                first_open_local = 0
            registrations = [
                (registration, layer, None)
                for registration, layer in self.blueprint.local_registrations(self._area, open_service_type)
                if registration.id not in layer.fallback_ids
                and (
                    not (root_only or dependency_only_only)
                    or (layer.root_policies.get(registration.id) == "dependency_only") == dependency_only_only
                )
            ]
        if provider_map_group is not None:
            registrations = [
                (registration, layer, visibility_target)
                for registration, layer, visibility_target in registrations
                if provider_map_group in layer.contributions.get(registration.id, {})
            ]
        for registration_index, (source_registration, layer, visibility_target) in enumerate(registrations):
            origin = self.blueprint.registration_origin(source_registration.id, layer)
            consumer_area = self._area
            definition_area = self.blueprint.registration_area(layer)
            source_service_type = (
                service_type
                if visibility_target is None
                else _source_request_for_visibility(visibility_target, service_type)
            )
            if visibility_target is not None and (
                source_registration.id in layer.pattern_ids or patterns.variables(visibility_target.service_type)
            ):
                self._pattern_requests[service_type] = None
            if self._diagnostics:
                cast(dict[str, str], self._partial_candidate_labels)[source_registration.id] = self._qualified_name(
                    source_registration.implementation
                )
            early_policy = layer.candidate_when.get(source_registration.id)
            inherited_generated_rejection = False
            if (
                early_policy is None
                and source_registration.id in layer.generated_registrations
                and source_registration.lifespan == legacy.Lifespan.singleton
                and layer.owner_token in self._anchored_owner_tokens
            ):
                inherited_when = layer.registration_when.get(source_registration.id)
                preview = _EligibilityPreview(
                    source_registration.id,
                    source_service_type,
                    source_registration.name,
                    tuple(source_registration.tags),
                    parent if definition_area == consumer_area else None,
                )
                # An inherited template can contain parent-bound outputs which
                # were never executable in the parent. A proven metadata-only
                # rejection needs no singleton anchor and invokes no callback.
                if inherited_when is not None and _early_match(inherited_when, cast(Component, preview)) is False:
                    early_policy = inherited_when
                    inherited_generated_rejection = True
            # These policies belong to this occurrence. Even rejected alternatives
            # participate in a parent's transitive proof of selection invariance.
            if (
                early_policy is not None
                or (
                    layer.registration_when.get(source_registration.id) is not None
                    and layer.registration_when.get(source_registration.id) is not all_components
                )
                or source_registration.parent_node_filter is not legacy.default_parent_node_filter
                or layer.registration_preferences.get(source_registration.id) is not None
                or layer.registration_parent_precedence.get(source_registration.id, 0)
                or visibility_target is not None
            ):
                self._subplan_unsafe_epoch += 1
            if self._profile is not None:
                self._profile.count("candidate definitions considered")
                self._count_candidate_definition(source_registration, service_type, "considered")
            if early_policy is not None and deferred_mode is None:
                self._admit_preparation(service_type, origin)
                if self._profile is not None:
                    self._profile.count("early eligibility evaluations")
                preview = _EligibilityPreview(
                    source_registration.id,
                    source_service_type,
                    source_registration.name,
                    tuple(source_registration.tags),
                    parent if definition_area == consumer_area else None,
                )
                if _early_match(early_policy, cast(Component, preview)) is False:
                    if self._profile is not None:
                        self._profile.count("early excluded candidates")
                        self._count_candidate_definition(source_registration, service_type, "early excluded")
                    if not self._diagnostics:
                        # No selection callback can observe an ineligible
                        # candidate. Keep the proof/counter updates above, but
                        # allocate neither an occurrence nor its history.
                        if root_only and consumer_area is None:
                            self._early_rejected_root_services.add(service_type)
                        continue
                    # Retain a compact rejected root and decision, never its excluded subtree.
                    component, _ = self._draft(
                        component_id=source_registration.id,
                        service_type=source_service_type,
                        implementation=source_registration.implementation,
                        implementation_type=constructor_type(source_registration.implementation) or object,
                        lifespan=_component_lifespan(source_registration.lifespan),
                        name=source_registration.name,
                        tags=tuple(source_registration.tags),
                        kind=ComponentKind.registration,
                        activation=_registration_activation(source_registration),
                        parent=parent,
                        argument=argument,
                        origin=origin,
                    )
                    reason = (
                        "Inherited generated registration does not match this parent context"
                        if inherited_generated_rejection
                        else "Declarative candidate_when policy excluded this definition before subtree compilation"
                    )
                    rejection_code = "rejected-when" if inherited_generated_rejection else "rejected-candidate-when"
                    candidates.append(
                        _CompiledCandidate(
                            component,
                            _ValueStep(None),
                            origin,
                            False,
                            (rejection_code,),
                            reason,
                        )
                    )
                    if self._diagnostics:
                        self._record_partial_candidate(
                            (
                                self._qualified_name(service_type),
                                source_registration.id,
                                PartialState.rejected,
                                rejection_code,
                            )
                        )
                    if self._profile is not None:
                        self._profile.count("retained early rejection records")
                    continue
            try:
                if self._profile is None or source_registration.id not in layer.factory_ids:
                    registration = self._specialize_registration(source_registration, layer, source_service_type)
                else:
                    registration = self._profile.call(
                        self._profile_phase,
                        "factory specialization",
                        self._specialize_registration,
                        source_registration,
                        layer,
                        source_service_type,
                        attempt=self._profile_attempt,
                        definition=safe_definition(source_registration.implementation),
                    )
            except ContainerBuildError as error:
                if self._diagnostics:
                    self._record_partial_candidate(
                        (
                            self._qualified_name(service_type),
                            source_registration.id,
                            PartialState.failed,
                            error.code or "generic-specialization",
                        )
                    )
                for pending, _, _ in registrations[registration_index + 1 :]:
                    if self._diagnostics:
                        cast(dict[str, str], self._partial_candidate_labels)[pending.id] = self._qualified_name(
                            pending.implementation
                        )
                    if self._diagnostics:
                        self._record_partial_candidate(
                            (self._qualified_name(service_type), pending.id, PartialState.not_examined, None)
                        )
                if self._diagnostics:
                    cast(list[CompilationExplanation], self.decision_history).append(
                        CompilationExplanation(
                            subject=self._qualified_name(service_type),
                            path=self._current_path(service_type),
                            selected=(),
                            rejected=(
                                CandidateDecision(
                                    source_registration.id,
                                    DecisionOutcome.rejected,
                                    ("rejected-generic-binding",),
                                    "The registration could not be specialized for the requested generic binding",
                                    _origin_evidence(origin),
                                ),
                            ),
                        )
                    )
                raise ContainerBuildError(
                    str(error),
                    code=error.code or "generic-specialization",
                    path=error.path or self._current_path(service_type),
                    evidence=(
                        (
                            FailureEvidence(
                                "generic",
                                self._qualified_name(service_type),
                                error.code or "generic-specialization",
                                boundary=consumer_area,
                                layer=origin.layer,
                                source_location=_source_evidence(origin.location),
                                template=self._qualified_name(source_registration.service_type),
                                witness=error.path or self._current_path(service_type),
                                identity=(
                                    _runtime_type_key(service_type),
                                    source_registration.id,
                                    consumer_area,
                                    origin.layer,
                                    error.code,
                                ),
                            ),
                        )
                    )
                    if self._capture_evidence
                    else (),
                ) from error
            candidate_parent = parent
            if deferred_mode is not None:
                candidate_parent, _ = self._draft(
                    component_id=f"provider-map-entry:{parent.id if parent else ''}:{source_registration.id}",
                    service_type=(Provider if deferred_mode == "sync" else AsyncProvider)[service_type],
                    implementation=Provider if deferred_mode == "sync" else AsyncProvider,
                    lifespan="transient",
                    name=None,
                    tags=(),
                    kind=ComponentKind.provider,
                    activation=ComponentActivation.deferred,
                    parent=parent,
                    provider_mode=deferred_mode,
                    origin=self.origins.get(parent.occurrence_id) if parent else None,
                )
                self._frames.append(
                    _CompilerFrame(
                        candidate_parent.service_type,
                        legacy.Lifespan.transient,
                        layer.owner_token,
                        ComponentKind.provider,
                        candidate_parent,
                    )
                )
            try:
                self._area = definition_area
                if self._profile is None:
                    component, step = self._compile_registration(
                        registration,
                        layer,
                        parent=candidate_parent,
                        argument=argument,
                        requested_service_type=source_service_type,
                        origin=origin,
                    )
                else:
                    self._profile.count("candidate compilation attempts")
                    component, step = self._profile.call(
                        self._profile_phase,
                        "candidate compilation",
                        self._compile_registration,
                        registration,
                        layer,
                        parent=candidate_parent,
                        argument=argument,
                        requested_service_type=source_service_type,
                        origin=origin,
                        attempt=self._profile_attempt,
                        definition=safe_definition(registration.implementation),
                        definition_key=source_registration.id,
                    )
                    self._profile.count("candidate plan steps returned")
            except ContainerBuildError as error:
                # The structural compilation failed before its `when` predicate
                # could run; diagnostic output must not call it rejected.
                if self._diagnostics:
                    self._record_partial_candidate(
                        (
                            self._qualified_name(service_type),
                            registration.id,
                            PartialState.failed,
                            error.code or _build_error_code(error),
                        )
                    )
                for pending, _, _ in registrations[registration_index + 1 :]:
                    if self._diagnostics:
                        cast(dict[str, str], self._partial_candidate_labels)[pending.id] = self._qualified_name(
                            pending.implementation
                        )
                    if self._diagnostics:
                        self._record_partial_candidate(
                            (self._qualified_name(service_type), pending.id, PartialState.not_examined, None)
                        )
                if (
                    error.code == "overlay-singleton"
                    and registration.lifespan == legacy.Lifespan.singleton
                    and layer.owner_token in self._anchored_owner_tokens
                ):
                    if self._diagnostics:
                        cast(list[CompilationExplanation], self.decision_history).append(
                            CompilationExplanation(
                                subject=self._qualified_name(service_type),
                                path=self._current_path(service_type),
                                selected=(),
                                rejected=(
                                    CandidateDecision(
                                        registration.id,
                                        DecisionOutcome.rejected,
                                        ("rejected-overlay-visibility",),
                                        "The parent singleton has no visible frozen specialization in this overlay",
                                        _origin_evidence(origin),
                                    ),
                                ),
                            )
                        )
                raise
            finally:
                self._area = consumer_area
                if deferred_mode is not None:
                    self._frames.pop()
            predicate = layer.registration_when.get(source_registration.id)
            registration_predicates = tuple(item for item in (early_policy, predicate) if item is not None)
            component_record = cast(_ComponentDraft, self.graph.record(component.occurrence_id))
            if visibility_target is not None:
                # An anchored plan may already carry its parent's public view.
                # Definition-side eligibility always observes the source view.
                component_record.service_type = source_service_type
                component_record.name = registration.name
                component_record.tags = tuple(registration.tags)
            effective_parent_precedence = (
                layer.registration_parent_precedence.get(source_registration.id, 0)
                if definition_area == consumer_area and component_record.parent_id is not None
                else None
            )
            original_parent_id = component_record.parent_id
            if definition_area != consumer_area:
                # The component keeps its real graph parent, but contextual
                # predicates are evaluated at the defining side of a boundary.
                # A consumer cannot make a source registration eligible merely
                # by being its caller.
                component_record.parent_id = None
            try:
                registration_matches = True
                for predicate in registration_predicates:
                    self._admit_preparation(service_type, origin)
                    if self._profile is None:
                        registration_matches = predicate(component)
                    else:
                        self._profile.count("registration selection callback calls")
                        registration_matches = self._profile.call(
                            self._profile_phase,
                            "selection callback",
                            predicate,
                            component,
                            attempt=self._profile_attempt,
                            definition=safe_definition(predicate),
                        )
                    if not registration_matches:
                        break
            except MemoryError:
                raise
            except Exception as error:
                self._record_callback_failure(service_type, origin, source_registration.id)
                if self._diagnostics:
                    self._record_partial_candidate(
                        (
                            self._qualified_name(service_type),
                            registration.id,
                            PartialState.failed,
                            "filter-evaluation-failed",
                        )
                    )
                if self._capture_evidence:
                    failed = CandidateDecision(
                        component.id,
                        DecisionOutcome.rejected,
                        ("rejected-filter",),
                        f"Registration filter {_filter_description(cast(ComponentFilter, predicate))} "
                        f"raised {type(error).__name__}",
                        _origin_evidence(origin),
                    )
                    if self._diagnostics:
                        cast(list[CompilationExplanation], self.decision_history).append(
                            CompilationExplanation(
                                subject=self._qualified_name(service_type),
                                path=self._current_path(service_type),
                                selected=(),
                                rejected=(failed,),
                            )
                        )
                component_record.parent_id = original_parent_id
                raise
            try:
                if not registration_matches:
                    if self._diagnostics:
                        self._record_partial_candidate(
                            (
                                self._qualified_name(service_type),
                                registration.id,
                                PartialState.rejected,
                                "rejected-filter",
                            )
                        )
                    candidates.append(
                        _CompiledCandidate(
                            component,
                            step,
                            origin,
                            False,
                            ("rejected-filter",),
                            f"Registration filter "
                            f"{_filter_description(cast(ComponentFilter, predicate))} returned false"
                            if self._capture_evidence
                            else "",
                        )
                    )
                    continue
                if registration.parent_node_filter is not legacy.default_parent_node_filter:
                    self._admit_preparation(service_type, origin)
                    if component.parent is None or not registration.parent_node_filter(cast(Any, component.parent)):
                        if self._diagnostics:
                            self._record_partial_candidate(
                                (
                                    self._qualified_name(service_type),
                                    registration.id,
                                    PartialState.rejected,
                                    "rejected-filter",
                                )
                            )
                        candidates.append(
                            _CompiledCandidate(
                                component,
                                step,
                                origin,
                                False,
                                ("rejected-filter",),
                                "The contextual parent filter returned false",
                            )
                        )
                        continue
            except MemoryError:
                raise
            except Exception:
                self._record_callback_failure(service_type, origin, source_registration.id)
                raise
            finally:
                component_record.parent_id = original_parent_id
                if visibility_target is not None:
                    component_record.service_type = service_type
                    component_record.name = visibility_target.name
                    component_record.tags = visibility_target.tags
            reason_codes: tuple[str, ...] = ()
            reason = ""
            if self._capture_evidence:
                boundary_code, boundary_reason = self.blueprint.visibility_reason(
                    consumer_area, source_registration.id, layer
                )
                codes: list[str] = ["registration-eligible"]
                if fallback_only:
                    cast(set[str], self._fallback_component_ids).add(component.id)
                    codes.append("selected-fallback")
                if source_registration.id in layer.pattern_ids:
                    codes.append("selected-registration-pattern")
                if boundary_code:
                    codes.append(boundary_code)
                reasons = [boundary_reason, "the contextual filter matched"]
                if source_registration.service_type != source_service_type and (
                    get_origin(source_service_type) is not None
                    or bool(getattr(source_registration.service_type, "__parameters__", ()))
                ):
                    codes.append("specialized-generic")
                    reasons.append(
                        f"specialized {self._qualified_name(source_registration.service_type)} "
                        f"for {self._qualified_name(source_service_type)}"
                    )
                if (
                    registration.lifespan == legacy.Lifespan.singleton
                    and layer.owner_token in self._anchored_owner_tokens
                ):
                    codes.append("anchored-parent-singleton")
                    reasons.append("the occurrence retains its frozen parent singleton plan")
                reason_codes = tuple(codes)
                reason = "; ".join(reasons)
            if strict_candidates is not None:
                definition = service_type
                explicit_pattern = False
                if visibility_target is not None:
                    definition = visibility_target.service_type
                elif first_open_local is not None and registration_index >= first_open_local:
                    definition = open_service_type
                elif source_registration.id in layer.pattern_ids:
                    definition = source_registration.service_type
                    explicit_pattern = True
                strict_candidates[component.occurrence_id] = _ScalarCandidateDetails(
                    definition,
                    source_registration,
                    source_service_type,
                    _scalar_definition_tier(definition, service_type, explicit_pattern=explicit_pattern),
                )
            candidates.append(
                _CompiledCandidate(
                    component,
                    step,
                    origin,
                    True,
                    reason_codes,
                    reason,
                    source_registration.id,
                    layer,
                    effective_parent_precedence,
                    layer.registration_preferences.get(source_registration.id),
                    (source_service_type, registration.name, tuple(registration.tags))
                    if layer.registration_preferences.get(source_registration.id) is not None
                    and definition_area == consumer_area
                    and original_parent_id is not None
                    else None,
                    is_fallback=fallback_only,
                )
            )
        if self._has_fallbacks and not fallback_only and (root_only or dependency_only_only):
            candidates.extend(
                self._compile_candidates(
                    service_type,
                    parent,
                    argument,
                    deferred_mode=deferred_mode,
                    provider_map_group=provider_map_group,
                    root_only=root_only,
                    dependency_only_only=dependency_only_only,
                    fallback_only=True,
                )
            )
        return candidates

    @staticmethod
    def _effective_scalar_candidates(
        candidates: list[_CompiledCandidate], strict_candidates: dict[int, _ScalarCandidateDetails]
    ) -> list[_CompiledCandidate]:
        # The normal scalar winner anchors the check. Boundaries share their
        # declaring scope's owner, even when visibility changes candidate order.
        winner = candidates[0]
        if winner.source_layer is None:
            raise RuntimeError("Eligible scalar registration is missing its declaration layer")
        owner = winner.source_layer.owner_token
        winning = strict_candidates[winner.component.occurrence_id]
        source_views: dict[tuple[str, Any], tuple[_CompiledCandidate, Any]] = {}
        for candidate in candidates:
            layer = candidate.source_layer
            registration_id = candidate.source_registration_id
            if layer is None or registration_id is None:
                raise RuntimeError("Eligible scalar candidate is missing its source registration")
            if layer.owner_token != owner:
                continue
            details = strict_candidates[candidate.component.occurrence_id]
            if details.tier != winning.tier:
                continue
            if (
                winning.tier == "pattern"
                and details.definition != winning.definition
                and (
                    patterns.more_specific(details.definition, winning.definition)
                    or patterns.more_specific(winning.definition, details.definition)
                )
            ):
                continue
            # Separate aliases can admit the same registration specialization.
            binding = _scalar_source_binding(details.source_registration, details.source_request)
            source_key = (registration_id, details.source_request)
            first, previous = source_views.setdefault(source_key, (candidate, binding))
            if not _same_generic_key(previous, binding):
                source_views[source_key] = (first, details.source_request)
        registrations: dict[tuple[str, Any], _CompiledCandidate] = {}
        for (registration_id, _), (candidate, binding) in source_views.items():
            registrations.setdefault((registration_id, binding), candidate)
        return list(registrations.values())

    def _select_candidates(
        self,
        candidates: Iterable[_CompiledCandidate],
        filter: ComponentFilter,
        *,
        service_type: Any,
        subject: str,
        collection: bool = False,
        parent_precedence: bool = False,
        preference: ComponentPreference | None = None,
        provider_target: bool = False,
        strict_candidates: dict[int, _ScalarCandidateDetails] | None = None,
        explanation_component: Component | None = None,
        fallback_candidates: Callable[[], list[_CompiledCandidate]] | None = None,
    ) -> list[_CompiledCandidate]:
        """Apply a selection filter once and retain its safe outcome."""

        if (
            filter is not default_component_filter
            and filter is not legacy.default_registration_filter
            and filter is not all_components
        ):
            self._subplan_unsafe_epoch += 1
        if preference is not None:
            self._subplan_unsafe_epoch += 1
        if not self._diagnostics:
            matches = self._select_without_diagnostics(
                candidates,
                filter,
                service_type=service_type,
                parent_precedence=parent_precedence,
                preference=preference,
                fallback_candidates=fallback_candidates,
            )
            return (
                self._effective_scalar_candidates(matches, strict_candidates)
                if strict_candidates is not None and len(matches) > 1
                else matches
            )
        considered = tuple(candidates)
        selected_candidates: list[_CompiledCandidate] = []
        selected: list[CandidateDecision] = []
        rejected: list[CandidateDecision] = []
        description = _filter_description(filter)
        default_selection = description.endswith("default_component_filter")
        for candidate_index, candidate in enumerate(considered):
            if not candidate.eligible:
                rejected.append(
                    CandidateDecision(
                        candidate.component.id,
                        DecisionOutcome.rejected,
                        candidate.reason_codes,
                        candidate.reason,
                        _origin_evidence(candidate.origin),
                    )
                )
                continue
            try:
                self._admit_preparation(service_type, candidate.origin)
                if self._profile is None:
                    matched = filter(candidate.component)
                else:
                    self._profile.count("registration selection callback calls")
                    matched = self._profile.call(
                        self._profile_phase,
                        "selection callback",
                        filter,
                        candidate.component,
                        attempt=self._profile_attempt,
                        definition=safe_definition(filter),
                    )
            except MemoryError:
                raise
            except Exception as error:
                self._record_callback_failure(service_type, candidate.origin, candidate.component.id)
                cast(dict[str, str], self._partial_candidate_labels)[candidate.component.id] = self._qualified_name(
                    candidate.component.implementation
                )
                self._record_partial_candidate(
                    (subject, candidate.component.id, PartialState.failed, "filter-evaluation-failed")
                )
                for pending in considered[candidate_index + 1 :]:
                    cast(dict[str, str], self._partial_candidate_labels)[pending.component.id] = self._qualified_name(
                        pending.component.implementation
                    )
                    self._record_partial_candidate((subject, pending.component.id, PartialState.not_examined, None))
                rejected.append(
                    CandidateDecision(
                        candidate.component.id,
                        DecisionOutcome.rejected,
                        ("rejected-filter",),
                        f"The filter {description} raised {type(error).__name__}",
                        _origin_evidence(candidate.origin),
                    )
                )
                cast(list[CompilationExplanation], self.decision_history).append(
                    CompilationExplanation(
                        subject=subject,
                        path=self._current_path(service_type),
                        selected=tuple(selected),
                        rejected=tuple(rejected),
                    )
                )
                raise
            if matched:
                selected_candidates.append(candidate)
                selection_code = (
                    "included-collection"
                    if collection
                    else ("selected-default" if default_selection else "selected-explicit-filter")
                )
                extra_codes = tuple(code for code in candidate.reason_codes if code != "registration-eligible")
                selected.append(
                    CandidateDecision(
                        candidate.component.id,
                        DecisionOutcome.included if collection else DecisionOutcome.selected,
                        (selection_code, *extra_codes),
                        (
                            f"The component was included because {description} returned true"
                            if collection
                            else f"The component was selected because {description} returned true"
                        ),
                        _origin_evidence(candidate.origin),
                    )
                )
            else:
                rejection_code = "rejected-name" if default_selection else "rejected-filter"
                rejected.append(
                    CandidateDecision(
                        candidate.component.id,
                        DecisionOutcome.rejected,
                        (rejection_code,),
                        f"The component was rejected because {description} returned false",
                        _origin_evidence(candidate.origin),
                    )
                )
        precedence_applied = parent_precedence and any(candidate.parent_precedence for candidate in selected_candidates)
        if precedence_applied:
            maximum = max(candidate.parent_precedence or 0 for candidate in selected_candidates)
            best = []
            decisions = []
            for candidate, decision in zip(selected_candidates, selected, strict=True):
                decision = replace(decision, parent_precedence=candidate.parent_precedence)
                if (candidate.parent_precedence or 0) < maximum:
                    rejected.append(
                        replace(
                            decision,
                            outcome=DecisionOutcome.rejected,
                            reason_codes=("lower-parent-precedence",),
                            reason="Eligible but lower parent precedence than the maximum",
                        )
                    )
                else:
                    best.append(candidate)
                    decisions.append(decision)
            selected_candidates, selected = best, decisions
        preferences_applied = parent_precedence and (
            preference is not None or any(candidate.preference is not None for candidate in selected_candidates)
        )
        if preferences_applied:
            selected_candidates, selected = self._apply_preferences(
                selected_candidates,
                selected,
                rejected,
                preference,
                service_type=service_type,
                subject=subject,
            )
        if strict_candidates is not None and len(selected_candidates) > 1:
            finalists = self._effective_scalar_candidates(selected_candidates, strict_candidates)
            finalist_occurrences = {candidate.component.occurrence_id for candidate in finalists}
            decisions = []
            for candidate, decision in zip(selected_candidates, selected, strict=True):
                if candidate.component.occurrence_id not in finalist_occurrences:
                    code = "shadowed-selection"
                    reason = "This occurrence adds no distinct candidate in the winning declaration layer and tier"
                elif len(finalists) > 1:
                    code = "ambiguous-selection"
                    reason = "Multiple candidates are equally eligible for this scalar argument"
                else:
                    decisions.append(decision)
                    continue
                rejected.append(
                    replace(decision, outcome=DecisionOutcome.rejected, reason_codes=(code,), reason=reason)
                )
            selected_candidates, selected = finalists, decisions
        # Only the final surviving set can justify LIFO or provider ambiguity.
        if selected and (precedence_applied or preferences_applied):
            decisions = []
            for candidate, decision in zip(selected_candidates, selected, strict=True):
                if provider_target and len(selected_candidates) > 1:
                    code = "equal-parent-precedence-ambiguous" if precedence_applied else "preference-final-ambiguous"
                    rejected.append(
                        replace(
                            decision,
                            outcome=DecisionOutcome.rejected,
                            reason_codes=(code,),
                            reason="Final eligible tie; provider target is ambiguous"
                            if preferences_applied
                            else "Equal maximum parent precedence; provider target is ambiguous",
                        )
                    )
                elif not provider_target and decisions:
                    code = "equal-parent-precedence-order" if precedence_applied else "preference-final-order"
                    rejected.append(
                        replace(
                            decision,
                            outcome=DecisionOutcome.rejected,
                            reason_codes=(code,),
                            reason="Final eligible tie; an earlier candidate wins"
                            if preferences_applied
                            else "Equal maximum parent precedence; an earlier candidate wins",
                        )
                    )
                else:
                    narrowed = any("preference-eliminated" in item.reason_codes for item in rejected)
                    if narrowed:
                        decision = replace(
                            decision,
                            reason_codes=(*decision.reason_codes, "selected-preference"),
                            reason="Selected after ordered preferences",
                        )
                    elif precedence_applied:
                        decision = replace(
                            decision,
                            reason_codes=(*decision.reason_codes, "selected-parent-precedence"),
                            reason="Selected at maximum parent precedence",
                        )
                    decisions.append(decision)
            selected = decisions
        if not selected_candidates and fallback_candidates is not None and self._has_fallbacks:
            selected_candidates = self._select_candidates(
                fallback_candidates(),
                filter,
                service_type=service_type,
                subject=subject,
                collection=collection,
                parent_precedence=parent_precedence,
                preference=preference,
                provider_target=provider_target,
                strict_candidates=strict_candidates,
                explanation_component=explanation_component,
            )
            fallback_explanation = cast(list[CompilationExplanation], self.decision_history).pop()
            selected = list(fallback_explanation.selected)
            rejected.extend(fallback_explanation.rejected)
        explanation = CompilationExplanation(
            subject=subject,
            path=self._current_path(service_type),
            selected=tuple(selected),
            rejected=tuple(rejected),
        )
        cast(list[CompilationExplanation], self.decision_history).append(explanation)
        for candidate in selected_candidates:
            cast(dict[int, CompilationExplanation], self.occurrence_explanations)[candidate.component.occurrence_id] = (
                explanation
            )
        if explanation_component is not None:
            cast(dict[int, CompilationExplanation], self.occurrence_explanations)[
                explanation_component.occurrence_id
            ] = explanation
        return selected_candidates

    def _select_without_diagnostics(
        self,
        candidates: Iterable[_CompiledCandidate],
        filter: ComponentFilter,
        *,
        service_type: Any,
        parent_precedence: bool,
        preference: ComponentPreference | None,
        fallback_candidates: Callable[[], list[_CompiledCandidate]] | None,
    ) -> list[_CompiledCandidate]:
        selected = []
        first_rejected = None
        for candidate in candidates:
            if not candidate.eligible:
                if first_rejected is None:
                    first_rejected = candidate
                continue
            try:
                self._admit_preparation(service_type, candidate.origin)
                if self._profile is None:
                    matched = filter(candidate.component)
                else:
                    self._profile.count("registration selection callback calls")
                    matched = self._profile.call(
                        self._profile_phase,
                        "selection callback",
                        filter,
                        candidate.component,
                        attempt=self._profile_attempt,
                        definition=safe_definition(filter),
                    )
                if matched:
                    selected.append(candidate)
                elif first_rejected is None:
                    first_rejected = candidate
            except MemoryError:
                raise
            except Exception:
                self._record_callback_failure(service_type, candidate.origin, candidate.component.id)
                raise
        if parent_precedence and any(candidate.parent_precedence for candidate in selected):
            maximum = max(candidate.parent_precedence or 0 for candidate in selected)
            selected = [candidate for candidate in selected if (candidate.parent_precedence or 0) == maximum]
        if parent_precedence:
            original = tuple(selected)
            for phase in ("consumer", "registration"):
                count = (
                    len(preference.predicates)
                    if phase == "consumer" and preference is not None
                    else max(
                        (len(c.preference.predicates) if c.preference is not None else 0 for c in original), default=0
                    )
                    if phase == "registration"
                    else 0
                )
                for stage in range(count):
                    if len(selected) < 2 or (
                        phase == "registration"
                        and not any(
                            c.preference is not None
                            and c.preference_view is not None
                            and len(c.preference.predicates) > stage
                            for c in selected
                        )
                    ):
                        break
                    matched_candidates = []
                    for candidate in selected:
                        chain = preference if phase == "consumer" else candidate.preference
                        if (
                            chain is None
                            or stage >= len(chain.predicates)
                            or (phase == "registration" and candidate.preference_view is None)
                        ):
                            continue
                        predicate = chain.predicates[stage]
                        record = cast(_ComponentDraft, self.graph.record(candidate.component.occurrence_id))
                        previous = record.service_type, record.name, record.tags, record.parent_id
                        try:
                            if phase == "registration":
                                record.service_type, record.name, record.tags = cast(
                                    tuple[Any, str | None, tuple[legacy.Tag, ...]], candidate.preference_view
                                )
                            self._admit_preparation(service_type, candidate.origin)
                            if self._profile is None:
                                result = predicate(candidate.component)
                            else:
                                self._profile.count("preference callback calls")
                                self._profile.count(f"{phase} preference callback calls")
                                result = self._profile.call(
                                    self._profile_phase,
                                    "preference callback",
                                    predicate,
                                    candidate.component,
                                    attempt=self._profile_attempt,
                                    definition=safe_definition(predicate),
                                )
                            if inspect.isawaitable(result) or inspect.isgenerator(result) or inspect.isasyncgen(result):
                                if inspect.iscoroutine(result) or inspect.isgenerator(result):
                                    result.close()
                                raise TypeError("Preference predicates must return synchronous truth values")
                            if bool(result):
                                matched_candidates.append(candidate)
                        except MemoryError:
                            raise
                        except Exception as error:
                            raise ContainerBuildError(
                                f"The {phase} preference stage {stage} failed ({type(error).__name__})",
                                code="preference-evaluation-failed",
                                path=self._current_path(service_type),
                            ) from None
                        finally:
                            record.service_type, record.name, record.tags, record.parent_id = previous
                    if matched_candidates:
                        selected = matched_candidates
        if not selected and fallback_candidates is not None and self._has_fallbacks:
            selected = self._select_without_diagnostics(
                fallback_candidates(),
                filter,
                service_type=service_type,
                parent_precedence=parent_precedence,
                preference=preference,
                fallback_candidates=None,
            )
            if not selected and first_rejected is None:
                return selected
        self._last_selection_witness = (
            CandidateDecision(
                first_rejected.component.id,
                DecisionOutcome.rejected,
                first_rejected.reason_codes if not first_rejected.eligible else ("rejected-filter",),
                first_rejected.reason
                if not first_rejected.eligible
                else "The selection filter rejected this candidate",
                _origin_evidence(first_rejected.origin),
            )
            if self._capture_evidence and not selected and first_rejected is not None
            else None
        )
        return selected

    def _apply_preferences(
        self,
        candidates: list[_CompiledCandidate],
        decisions: list[CandidateDecision],
        rejected: list[CandidateDecision],
        consumer: ComponentPreference | None,
        *,
        service_type: Any,
        subject: str,
    ) -> tuple[list[_CompiledCandidate], list[CandidateDecision]]:
        """Stable narrowing, with source views scoped only around reached callbacks."""
        original = tuple(candidates)
        evidence: dict[int, list[PreferenceStageDecision]] = {c.component.occurrence_id: [] for c in original}
        eliminated: dict[int, tuple[str, int]] = {}
        for phase in ("consumer", "registration"):
            count = (
                len(consumer.predicates)
                if phase == "consumer" and consumer is not None
                else (
                    max((len(c.preference.predicates) if c.preference is not None else 0 for c in original), default=0)
                    if phase == "registration"
                    else 0
                )
            )
            for stage in range(count):
                if len(candidates) < 2 or (
                    phase == "registration"
                    and not any(
                        c.preference is not None
                        and c.preference_view is not None
                        and len(c.preference.predicates) > stage
                        for c in candidates
                    )
                ):
                    for candidate in original:
                        reason = "not-reached"
                        if (
                            len(candidates) > 1
                            and phase == "registration"
                            and candidate.component.occurrence_id not in eliminated
                        ):
                            if candidate.preference is not None and candidate.preference_view is None:
                                reason = "masked-context"
                            elif candidate.preference is None or stage >= len(candidate.preference.predicates):
                                reason = "missing-rule"
                        evidence[candidate.component.occurrence_id].append(
                            PreferenceStageDecision(phase, stage, None, reason, through_stage=count - 1)
                        )
                    break
                matched: list[_CompiledCandidate] = []
                active = {c.component.occurrence_id for c in candidates}
                for candidate in original:
                    occurrence = candidate.component.occurrence_id
                    chain = consumer if phase == "consumer" else candidate.preference
                    if occurrence not in active or len(candidates) < 2:
                        reason = "not-reached"
                    elif chain is None or stage >= len(chain.predicates):
                        reason = "missing-rule"
                    elif phase == "registration" and candidate.preference_view is None:
                        reason = "masked-context"
                    else:
                        reason = "evaluated"
                    if reason != "evaluated":
                        evidence[occurrence].append(PreferenceStageDecision(phase, stage, None, reason))
                        continue
                    predicate = cast(ComponentPreference, chain).predicates[stage]
                    record = cast(_ComponentDraft, self.graph.record(occurrence))
                    previous = (record.service_type, record.name, record.tags, record.parent_id)
                    try:
                        if phase == "registration":
                            record.service_type, record.name, record.tags = cast(
                                tuple[Any, str | None, tuple[legacy.Tag, ...]], candidate.preference_view
                            )
                        self._admit_preparation(service_type, candidate.origin)
                        if self._profile is None:
                            result = predicate(candidate.component)
                        else:
                            self._profile.count("preference callback calls")
                            self._profile.count(f"{phase} preference callback calls")
                            result = self._profile.call(
                                self._profile_phase,
                                "preference callback",
                                predicate,
                                candidate.component,
                                attempt=self._profile_attempt,
                                definition=safe_definition(predicate),
                            )
                        if inspect.isawaitable(result) or inspect.isgenerator(result) or inspect.isasyncgen(result):
                            if inspect.iscoroutine(result) or inspect.isgenerator(result):
                                result.close()
                            raise TypeError("Preference predicates must return synchronous truth values")
                        outcome = bool(result)
                    except MemoryError:
                        raise
                    except Exception as error:
                        evidence[occurrence].append(PreferenceStageDecision(phase, stage, None, "failed"))
                        self._record_partial_candidate(
                            (subject, candidate.component.id, PartialState.failed, "preference-evaluation-failed")
                        )
                        cast(dict[str, str], self._partial_candidate_labels)[candidate.component.id] = (
                            self._qualified_name(candidate.component.implementation)
                        )
                        partial = []
                        for pending, decision in zip(original, decisions, strict=True):
                            pending_id = pending.component.occurrence_id
                            stages = evidence[pending_id]
                            if pending_id in eliminated:
                                code = "preference-eliminated"
                                reason = "Eligible but eliminated by an earlier preference stage"
                            elif pending_id == occurrence:
                                code = "preference-evaluation-failed"
                                reason = f"The {phase} preference stage {stage} failed"
                            elif not stages or stages[-1].phase != phase or stages[-1].stage != stage:
                                code = "preference-not-examined"
                                reason = "Preference evaluation stopped before this candidate's stage"
                                stages.append(PreferenceStageDecision(phase, stage, None, "not-examined"))
                                cast(dict[str, str], self._partial_candidate_labels)[pending.component.id] = (
                                    self._qualified_name(pending.component.implementation)
                                )
                                self._record_partial_candidate(
                                    (subject, pending.component.id, PartialState.not_examined, code)
                                )
                            else:
                                code = "preference-selection-incomplete"
                                reason = "Evaluated this stage; selection did not complete"
                            partial.append(
                                replace(
                                    decision,
                                    outcome=DecisionOutcome.rejected,
                                    reason_codes=(code,),
                                    reason=reason,
                                    preferences=tuple(stages),
                                )
                            )
                        cast(list[CompilationExplanation], self.decision_history).append(
                            CompilationExplanation(
                                subject=subject,
                                path=self._current_path(service_type),
                                selected=(),
                                rejected=(*rejected, *partial),
                            )
                        )
                        raise ContainerBuildError(
                            f"The {phase} preference stage {stage} failed ({type(error).__name__})",
                            code="preference-evaluation-failed",
                            path=self._current_path(service_type),
                        ) from None
                    finally:
                        record.service_type, record.name, record.tags, record.parent_id = previous
                    evidence[occurrence].append(PreferenceStageDecision(phase, stage, outcome, "evaluated"))
                    if outcome:
                        matched.append(candidate)
                if matched:
                    keep = {c.component.occurrence_id for c in matched}
                    for candidate in candidates:
                        occurrence = candidate.component.occurrence_id
                        if occurrence not in keep:
                            eliminated[occurrence] = (phase, stage)
                            evidence[occurrence][-1] = replace(evidence[occurrence][-1], eliminated=True)
                    candidates = matched
        selected = []
        for candidate, decision in zip(original, decisions, strict=True):
            occurrence = candidate.component.occurrence_id
            decision = replace(decision, preferences=tuple(evidence[occurrence]))
            if occurrence in eliminated:
                phase, stage = eliminated[occurrence]
                rejected.append(
                    replace(
                        decision,
                        outcome=DecisionOutcome.rejected,
                        reason_codes=("preference-eliminated",),
                        reason=f"Eligible but not selected at {phase} preference stage {stage}",
                    )
                )
            else:
                selected.append(decision)
        return candidates, selected

    def _record_component_decision(
        self,
        component: Component,
        *,
        subject: str,
        code: str,
        reason: str,
        origin: _Origin | None = None,
    ) -> None:
        if not self._diagnostics:
            return
        selected = CandidateDecision(
            component.id,
            DecisionOutcome.selected,
            (code,),
            reason,
            _origin_evidence(origin or self.origins.get(component.occurrence_id, _synthetic_origin())),
        )
        explanation = CompilationExplanation(
            subject=subject,
            path=self._current_path(component.service_type),
            selected=(selected,),
            rejected=(),
        )
        cast(dict[int, CompilationExplanation], self.occurrence_explanations)[component.occurrence_id] = explanation
        cast(list[CompilationExplanation], self.decision_history).append(explanation)

    def _dependency_alias_result(
        self,
        result: tuple[_Step, Component | None],
        declared_type: Any,
        canonical_type: Any,
    ) -> tuple[_Step, Component | None]:
        component = result[1]
        if component is None or declared_type == canonical_type:
            return result
        explanation = self.occurrence_explanations.get(component.occurrence_id)
        if explanation is not None:
            updated = replace(
                explanation,
                subject=(
                    f"{explanation.subject} "
                    f"({self._qualified_name(declared_type)} -> {self._qualified_name(canonical_type)})"
                ),
            )
            if self._diagnostics:
                cast(dict[int, CompilationExplanation], self.occurrence_explanations)[component.occurrence_id] = updated
            for index in range(len(self.decision_history) - 1, -1, -1):
                if self.decision_history[index] is explanation:
                    cast(list[CompilationExplanation], self.decision_history)[index] = updated
                    break
        return result

    def _compile_registration(
        self,
        registration: legacy._Registration,
        layer: _Layer,
        *,
        parent: Component | None,
        argument: str | None,
        requested_service_type: Any,
        origin: _Origin,
        per_call_target: bool = False,
    ) -> tuple[Component, _Step]:
        if registration.implementation is _missing_activation_factory:
            raise ContainerBuildError(
                "Selected nominal or union service requires a factory, instance or implementation",
                code="missing-activation-source",
                path=self._current_path(requested_service_type),
            )
        self._subplan_registrations.append(registration)
        # Deferred membership constraints become enforceable only for the actual
        # concrete request (constructors, factories and patterns share this seam).
        groups = self._service_groups_for(registration, layer)
        if _analysis_active():
            for group in sorted(groups, key=lambda item: (item.name, self._qualified_name(item.service_type))):
                if _analysis_active():
                    _verify_check(self._select_service_target, group, registration, layer, requested_service_type)
        map_definition = layer.provider_maps.get(registration.id)
        if _analysis_active():
            _verify_check(_validate_dependency_names, registration.implementation, registration.dependencies)
        if registration.lifespan == legacy.Lifespan.singleton and layer.owner_token in self._anchored_owner_tokens:
            self._subplan_unsafe_epoch += 1
            anchored = self._anchored_singletons.get((registration.id, _runtime_type_key(requested_service_type)))
            if anchored is None:
                raise ContainerBuildError(
                    f"Parent-owned singleton {requested_service_type!r} has no frozen parent specialization; "
                    "override the singleton in the scope builder",
                    code="overlay-singleton",
                    path=self._current_path(requested_service_type),
                )
            component = self._clone_component_tree(anchored.component, parent=parent, argument=argument)
            if self._profile is not None:
                self._profile.count("anchored parent plan reuses")
            return component, anchored
        if registration in self._stack:
            for index in range(len(self._partial_edges) - 1, -1, -1):
                _, _, requested, target = self._partial_edges[index]
                if target is None and requested == self._qualified_name(registration.service_type):
                    cast(set[int], self._partial_back_references).add(index)
                    break
            path = " -> ".join(self._qualified_name(item.service_type) for item in (*self._stack, registration))
            if self._capture_evidence:
                cycle_items = self._stack[self._stack.index(registration) :]
                rotations = [tuple(cycle_items[index:] + cycle_items[:index]) for index in range(len(cycle_items))]
                canonical_cycle = min(
                    rotations,
                    key=lambda items: (
                        tuple(self._qualified_name(item.service_type) for item in items),
                        tuple(item.id for item in items),
                    ),
                )
            raise ContainerBuildError(
                f"Circular component dependency: {path}",
                code="circular-dependency",
                path=self._current_path(registration.service_type),
                evidence=(
                    (
                        FailureEvidence(
                            "cycle",
                            self._qualified_name(registration.service_type),
                            "directed registration cycle",
                            boundary=self._area,
                            cycle=tuple(
                                self._qualified_name(item.service_type)
                                for item in (*canonical_cycle, canonical_cycle[0])
                            ),
                            witness=self._current_path(registration.service_type),
                            identity=(self._area, tuple(item.id for item in canonical_cycle)),
                        ),
                    )
                )
                if self._capture_evidence
                else (),
            )
        source_registration = self._specialized_registration_sources.get(registration.id, registration)
        _, scope_policy = layer.registration_policies.get(source_registration.id, ("per_resolution", "current"))
        if scope_policy != "current" and not per_call_target and not self._source_inspection:
            contract_type = (
                registration.service_type
                if requested_service_type == registration.implementation
                else requested_service_type
            )
            methods = _per_call_methods(contract_type)
            task_per_call = scope_policy == "task_per_call"
            if task_per_call and any(not asynchronous for _, _, asynchronous in methods):
                raise ContainerBuildError(
                    f"scope='task_per_call' requires async methods only on {self._qualified_name(contract_type)}",
                    code="task-per-call-async-only",
                    path=self._current_path(requested_service_type),
                )
            if _analysis_active():
                _verify_check(_validate_per_call_implementation, registration.implementation, contract_type, methods)
            component, draft = self._draft(
                component_id=registration.id,
                service_type=requested_service_type,
                implementation=registration.implementation,
                lifespan="scoped",
                name=registration.name,
                tags=registration.tags,
                kind=ComponentKind.per_call_handle,
                activation=ComponentActivation.deferred,
                parent=parent,
                argument=argument,
                origin=origin,
                declared_service_type=registration.declared_service_type,
            )
            draft.scope_policy = scope_policy
            singleton = next(
                (frame for frame in reversed(self._retention_frames()) if frame.lifespan == legacy.Lifespan.singleton),
                None,
            )
            self._frames.append(
                _CompilerFrame(
                    label=requested_service_type,
                    lifespan=legacy.Lifespan.scoped,
                    owner_token=layer.owner_token,
                    kind=ComponentKind.per_call_handle,
                    component=component,
                )
            )
            try:
                target_component, target_step = self._compile_registration(
                    registration,
                    layer,
                    parent=component,
                    argument="per_call_target",
                    requested_service_type=requested_service_type,
                    origin=origin,
                    per_call_target=True,
                )
            finally:
                self._frames.pop()
            draft.dependency_ids = (target_component.occurrence_id,)
            if task_per_call:
                target_step = self._managed_adapter_target(target_step)
            if not isinstance(target_step, _RegistrationStep):
                raise RuntimeError("Per-call target did not compile to a registration step")
            for decorator in target_step.decorators:
                if _analysis_active():
                    _verify_check(
                        _validate_per_call_implementation, decorator.source.implementation, contract_type, methods
                    )
            if _analysis_active() and (
                any(not asynchronous for _, _, asynchronous in methods) and not target_step.sync_supported
            ):
                _analysis_issue(
                    ContainerBuildError(
                        f"Per-call service {self._qualified_name(requested_service_type)} has synchronous methods "
                        "but its target requires asynchronous activation or cleanup",
                        code="per-call-sync-activation",
                        path=self._current_path(requested_service_type),
                    )
                )
            return component, _PerCallStep(
                _per_call_proxy_type(contract_type, methods, task_per_call),
                target_step,
                singleton.owner_token if singleton is not None else None,
                task_per_call=task_per_call,
            )
        if _analysis_active():
            self._validate_captive_lifespan(
                registration.service_type,
                registration.lifespan,
                is_instance=registration.is_instance,
            )
        anchored_owner = next(
            (
                item
                for item in reversed(self._retention_frames())
                if item.lifespan == legacy.Lifespan.singleton and item.owner_token in self._anchored_owner_tokens
            ),
            None,
        )
        if _analysis_active() and (
            anchored_owner is not None
            and registration.lifespan == legacy.Lifespan.singleton
            and layer.owner_token != anchored_owner.owner_token
        ):
            _analysis_issue(
                ContainerBuildError(
                    f"{_frame_description(anchored_owner, self._qualified_name)} cannot retain overlay-owned singleton "
                    f"{registration.service_type}",
                    code="captive-dependency",
                    path=self._current_path(registration.service_type),
                    evidence=((self._captive_evidence(anchored_owner, registration.service_type),))
                    if self._capture_evidence
                    else (),
                )
            )

        # Reuse only successful work whose entire compilation reached no opaque
        # or contextual operation. The nearest retention owners are part of the
        # key: successful descendant captive checks cannot be borrowed from a
        # different ancestor context. External cleanup owners are excluded below.
        retention = self._retention_frames()
        singleton = next((f for f in reversed(retention) if f.lifespan == legacy.Lifespan.singleton), None)
        long_lived = next(
            (f for f in reversed(retention) if f.lifespan in (legacy.Lifespan.scoped, legacy.Lifespan.singleton)),
            None,
        )
        boundary_kind = next(
            (
                f.kind
                for f in reversed(self._frames)
                if f.kind in (ComponentKind.provider, ComponentKind.managed_provider, ComponentKind.per_call_handle)
            ),
            None,
        )
        subplan_key = (
            id(registration),
            id(layer),
            _runtime_type_key(requested_service_type),
            self._area,
            None if singleton is None else singleton.owner_token,
            None if long_lived is None else (long_lived.lifespan, long_lived.owner_token),
            boundary_kind,
            self._source_inspection,
        )
        subplan_allowed = map_definition is None and not per_call_target and scope_policy == "current"
        cached = self._invariant_subplans.get(subplan_key) if subplan_allowed else None
        if cached is not None and not any(item in self._stack for item in cached.registrations):
            self._subplan_registrations.extend(cached.registrations)
            component = self._clone_component_tree(cached.component, parent=parent, argument=argument)
            # The source root may now carry a boundary alias or a different
            # argument. Selection still receives a fresh, mutable definition view.
            draft = cast(_ComponentDraft, self.graph.record(component.occurrence_id))
            draft.service_type = requested_service_type
            draft.name = registration.name
            draft.tags = tuple(registration.tags)
            draft.argument = argument
            if self._diagnostics:
                for node in (component, *component.descendants()):
                    for child in node.dependencies:
                        self._record_partial_edge(
                            (
                                node.occurrence_id,
                                child.argument or "dependency",
                                self._qualified_name(child.service_type),
                                child.occurrence_id,
                            )
                        )
            if self._profile is not None:
                self._profile.count("invariant subplan cache hits")
                self._count_candidate_definition(source_registration, requested_service_type, "subplans reused")
            return component, cached.step
        if self._profile is not None:
            self._profile.count("registration subplans compiled")
            self._count_candidate_definition(source_registration, requested_service_type, "subtrees compiled")
        unsafe_epoch = self._subplan_unsafe_epoch
        registration_start = len(self._subplan_registrations) - 1
        issues_start = len(self.issues)
        if not subplan_allowed:
            self._subplan_unsafe_epoch += 1

        component, draft = self._draft(
            component_id=registration.id,
            service_type=requested_service_type,
            implementation=registration.implementation if map_definition is None else Mapping,
            lifespan=_component_lifespan(registration.lifespan),
            name=registration.name,
            tags=registration.tags,
            kind=ComponentKind.registration if map_definition is None else ComponentKind.provider_map,
            activation=_registration_activation(registration)
            if map_definition is None
            else ComponentActivation.collection,
            parent=parent,
            argument=argument,
            requires_async=_requires_async(registration.activator_class, registration.implementation),
            manages_cleanup=_manages_cleanup(registration.activator_class, registration.implementation),
            origin=origin,
            declared_service_type=registration.declared_service_type,
        )
        self._stack.append(registration)
        self._frames.append(
            _CompilerFrame(
                label=requested_service_type,
                lifespan=registration.lifespan,
                owner_token=layer.owner_token,
                kind=ComponentKind.registration,
                component=component,
            )
        )
        try:
            key_indices: Mapping[Hashable, int] = {}
            if map_definition is None:
                dependencies = self._compile_dependencies(registration.dependencies, component)
                self._record_generic_explanation(component, registration.dependencies)
                result_type, compatible = self._factory_result_types.get(
                    registration.id, (inspect.Signature.empty, None)
                )
                if component.activation is ComponentActivation.factory and compatible is False:
                    pattern = self._pattern_sources.get(registration.id)
                    declared = None if pattern is None else self.blueprint.registration_definition(pattern)
                    evidence = (
                        None
                        if declared is None
                        else FailureEvidence(
                            "generic",
                            self._qualified_name(registration.service_type),
                            "incompatible factory result binding",
                            boundary=self._area,
                            layer=origin.layer,
                            source_location=_source_evidence(origin.location),
                            template=self._qualified_name(declared[0].service_type),
                            witness=self._current_path(),
                            identity=(_runtime_type_key(registration.service_type), pattern, self._area, origin.layer),
                        )
                    )
                    self._record_issue(
                        BuildIssue(
                            code="factory-return-type-mismatch",
                            severity=IssueSeverity.error,
                            message=(
                                f"Factory {self._qualified_name(registration.implementation)} declares result "
                                f"{self._qualified_name(result_type)}, incompatible with registered service "
                                f"{self._qualified_name(registration.service_type)}"
                            ),
                            root=self._qualified_name(self._frames[0].label),
                            path=self._current_path(),
                            _occurrence_path=tuple(frame.component.occurrence_id for frame in self._frames),
                        ),
                        evidence=evidence,
                    )
            else:
                dependencies, key_indices = self._compile_provider_map(map_definition, component, draft)
            resolution_requests = self._compile_resolution_requests(registration.implementation, component)
            draft.dependency_ids += tuple(item.component.occurrence_id for item in resolution_requests)
            dependencies = self._bind_resolution_requests(
                registration.implementation,
                dependencies,
                resolution_requests,
            )
            configurations = self._compile_pre_configurations(component)
            draft.pre_configuration_ids = tuple(item.component.occurrence_id for item in configurations)
            decorators = self._compile_decorators(registration, layer, component)
            # Component inspection presents the final pipeline outside-to-inside,
            # while runtime activation retains the core-to-outside order.
            draft.decorator_ids = tuple(item.component.occurrence_id for item in reversed(decorators))
            if map_definition is not None:
                step_type = _ProviderMapStep
            elif per_call_target:
                step_type = _PerCallTargetRegistrationStep
            else:
                step_type = _REGISTRATION_STEP_TYPES[registration.lifespan]
            step = step_type(
                registration=registration,
                source_service_type=requested_service_type,
                owner_token=layer.owner_token,
                component=component,
                dependencies=dependencies,
                pre_configurations=configurations,
                decorators=decorators,
                cleanup_owner=self._cleanup_descriptor(
                    component,
                    declaring_owner_token=layer.owner_token,
                ),
                sync_supported=(
                    not _requires_async(registration.activator_class, registration.implementation)
                    and all(dependency.step.sync_supported for dependency in dependencies)
                    and all(item.sync_supported for item in configurations)
                    and all(item.sync_supported for item in decorators)
                ),
                **({} if map_definition is None else {"key_indices": key_indices}),
            )
            # Intern only proven equivalent, fully validated executable plans.
            # Selection, derive, decorator and configuration callbacks have already
            # run for this occurrence; none are skipped by this cache. Different
            # selected dependency steps, generic bindings, layers or cleanup owners
            # cannot collide. Occurrence inspection stays on the separate graph.
            if map_definition is None and not per_call_target and not configurations and not decorators:
                template_key = (
                    id(registration),
                    id(layer),
                    _runtime_type_key(requested_service_type),
                    step_type,
                    layer.owner_token,
                    step.cleanup_owner,
                    step.sync_supported,
                    tuple((item.name, id(item.step)) for item in dependencies),
                )
                existing = self._activation_templates.get(template_key)
                if existing is None:
                    self._activation_templates[template_key] = step
                    if self._profile is not None:
                        self._profile.count("unique activation templates")
                else:
                    step = existing
                    if self._profile is not None:
                        self._profile.count("reused activation templates")
            elif self._profile is not None:
                self._profile.count("unique activation templates")
            if subplan_allowed and self._subplan_unsafe_epoch == unsafe_epoch and len(self.issues) == issues_start:
                # Metadata cloning needs every cleanup owner inside the subtree.
                # A transient resource promoted to an external singleton must
                # compile normally so its new owner is validated and captured.
                nodes = (component, *component.descendants())
                occurrences = {node.occurrence_id for node in nodes}
                if all(node.owner_occurrence_id in occurrences or node.owner_occurrence_id is None for node in nodes):
                    registrations = tuple(
                        {id(item): item for item in self._subplan_registrations[registration_start:]}.values()
                    )
                    self._invariant_subplans[subplan_key] = _InvariantSubplan(component, step, registrations)
                    if self._profile is not None:
                        self._profile.count("invariant subplans cached")
            return component, step
        finally:
            self._frames.pop()
            self._stack.pop()

    def _compile_provider_map(
        self, definition: _ProviderMapDefinition, component: Component, draft: _ComponentDraft
    ) -> tuple[tuple[_CompiledDependency, ...], Mapping[Hashable, int]]:
        _, provider_type = get_args(component.service_type)
        mode, target = cast(tuple[typing.Literal["sync", "async"], Any], _provider_request(provider_type))
        collection, target = self._validate_provider_target(provider_type, target)
        if collection is not None:
            raise ContainerBuildError(
                "Provider map targets must be individual closed service types",
                code="provider-invalid-target",
                path=self._current_path(),
            )
        callback = definition.key
        if definition.group is None:
            try:
                valid_callback = callable(callback) and not any(
                    inspect.iscoroutinefunction(value) or inspect.isasyncgenfunction(value)
                    for value in (callback, getattr(callback, "__call__", None))
                )
            except MemoryError:
                raise
            except Exception:
                valid_callback = False
            if not valid_callback:
                raise ContainerBuildError(
                    "Provider map key must be a synchronous callable",
                    code="provider-map-invalid-key",
                    path=self._current_path(),
                )
        capturing_singleton = next(
            (frame for frame in reversed(self._retention_frames()) if frame.lifespan == legacy.Lifespan.singleton),
            None,
        )
        candidates = self._compile_candidates(
            target,
            component,
            None,
            deferred_mode=mode,
            provider_map_group=definition.group,
        )
        candidates = self._select_candidates(
            candidates,
            definition.component_filter,
            fallback_candidates=lambda: self._compile_candidates(
                target, component, None, deferred_mode=mode, provider_map_group=definition.group, fallback_only=True
            ),
            service_type=target,
            subject="Provider map target selection",
            collection=True,
            explanation_component=component,
        )
        if not candidates and definition.group is None:
            selected_bindings: set[tuple[Any, ...]] = set()
            for slot in self.blueprint.slot_definitions(target, self._area):
                provider, _ = self._draft(
                    component_id=f"provider-map-slot:{component.occurrence_id}:{slot.binding or slot.name}",
                    service_type=provider_type,
                    implementation=get_origin(provider_type),
                    lifespan="transient",
                    name=slot.name,
                    tags=slot.tags,
                    kind=ComponentKind.provider,
                    activation=ComponentActivation.deferred,
                    parent=component,
                    provider_mode=mode,
                    origin=slot.origin,
                )
                matches = self._matching_slots(target, definition.component_filter, provider, None, definitions=(slot,))
                if matches and slot.key not in selected_bindings:
                    selected_bindings.add(slot.key)
                    candidates.append(
                        _CompiledCandidate(
                            matches[0][1],
                            _ProvidedStep(slot.runtime_input()),
                            slot.origin,
                            True,
                            ("slot-target-frozen",),
                            "The slot binding is frozen for this provider map entry",
                        )
                    )
        indices: dict[Hashable, int] = {}
        dependencies: list[_CompiledDependency] = []
        child_ids: list[int] = []
        for index, candidate in enumerate(candidates):
            target_component = candidate.component
            provider = cast(Component, target_component.parent)
            provider_draft = cast(_ComponentDraft, self.graph.record(provider.occurrence_id))
            provider_draft.dependency_ids = (target_component.occurrence_id,)
            if _analysis_active() and (mode == "sync" and not candidate.step.sync_supported):
                _analysis_issue(
                    ContainerBuildError(
                        "Synchronous provider map target requires AsyncProvider",
                        code="provider-requires-async",
                        path=self._current_path(target),
                    )
                )
            if _analysis_active() and capturing_singleton is not None:
                forbidden = self._provider_forbidden_path(target_component)
                if _analysis_active() and (forbidden is not None):
                    _analysis_issue(
                        ContainerBuildError(
                            "Singleton cannot retain a provider map whose target reaches scoped state",
                            code="provider-captive-scope",
                            path=self._current_path(*(item.service_type for item in forbidden)),
                        )
                    )
            if definition.group is not None:
                if candidate.source_layer is None or candidate.source_registration_id is None:
                    raise RuntimeError("Provider-map contribution source was not retained during compilation")
                key = candidate.source_layer.contributions[candidate.source_registration_id][definition.group]
            else:
                try:
                    self._admit_preparation(target, candidate.origin)
                    key = cast(Callable[[Component], Hashable], callback)(target_component)
                    if self._budget is not None:
                        self._budget.check()
                except MemoryError:
                    raise
                except Exception:
                    raise ContainerBuildError(
                        "Provider map key evaluation failed",
                        code="provider-map-key-evaluation",
                        path=self._current_path(target),
                    ) from None
            if inspect.isawaitable(key) or inspect.isasyncgen(key):
                try:
                    if inspect.iscoroutine(key):
                        key.close()
                except MemoryError:
                    raise
                except Exception:  # noqa: S110
                    # Invalid async results remain a safe, structured error even
                    # when closing a started coroutine runs a failing finalizer.
                    pass
                raise ContainerBuildError(
                    "Provider map key callback returned an asynchronous result",
                    code="provider-map-invalid-key",
                    path=self._current_path(target),
                )
            try:
                hash(key)
            except TypeError:
                raise ContainerBuildError(
                    "Provider map key is unhashable",
                    code="provider-map-unhashable-key",
                    path=self._current_path(target),
                ) from None
            except MemoryError:
                raise
            except Exception:
                raise ContainerBuildError(
                    "Provider map key hashing failed",
                    code="provider-map-key-evaluation",
                    path=self._current_path(target),
                ) from None
            try:
                before = len(indices)
                existing_index = indices.setdefault(key, index)
            except MemoryError:
                raise
            except Exception:
                raise ContainerBuildError(
                    "Provider map key hashing or equality failed",
                    code="provider-map-key-evaluation",
                    path=self._current_path(target),
                ) from None
            if len(indices) == before:
                raise ContainerBuildError(
                    f"Provider map entries {existing_index} and {index} produced duplicate keys",
                    code="provider-map-duplicate-key",
                    path=self._current_path(target),
                ) from None
            provider_step = _ProviderStep(
                mode, candidate.step, None if capturing_singleton is None else capturing_singleton.owner_token
            )
            dependencies.append(_CompiledDependency(str(index), provider_step))
            child_ids.append(provider.occurrence_id)
            if self._diagnostics:
                cast(dict[int, CompilationExplanation], self.occurrence_explanations)[provider.occurrence_id] = (
                    CompilationExplanation(
                        subject=self._qualified_name(provider.service_type),
                        path=self._current_path(target),
                        selected=(
                            CandidateDecision(
                                target_component.id,
                                DecisionOutcome.selected,
                                ("provider-target-frozen",),
                                "The provider map entry target was selected and frozen during compilation",
                                _origin_evidence(candidate.origin),
                            ),
                        ),
                        rejected=(),
                    )
                )
        draft.dependency_ids = tuple(child_ids)
        draft.provider_mode = mode
        return tuple(dependencies), types.MappingProxyType(indices)

    def _clone_component_tree(
        self,
        source: Component,
        *,
        parent: Component | None,
        argument: str | None = None,
        mapped: dict[int, Component] | None = None,
        explanations: _ExplanationCloneContext | None = None,
    ) -> Component:
        """Copy frozen metadata while retaining the parent's activation step."""

        mapping = mapped if mapped is not None else {}
        if self._capture_evidence and explanations is None:
            explanations = _ExplanationCloneContext()
        # Occurrence integers are local to their graph. Consult only the
        # sidecar associated with the graph that owns this source component.
        local_source = source._graph is self.graph
        inherited_sidecars = None if local_source else self._inherited_graph_sidecars.get(source._graph)
        origin = None
        if self._capture_evidence:
            origin = (
                self.origins.get(source.occurrence_id)
                if local_source
                else None
                if inherited_sidecars is None
                else inherited_sidecars.origins.get(source.occurrence_id)
            )
            if origin is None:
                declaration = self.blueprint.registration_definition(source.id)
                if declaration is not None:
                    origin = _origin_evidence(self.blueprint.registration_origin(source.id, declaration[1]))
        component, draft = self._draft(
            component_id=source.id,
            service_type=source.service_type,
            implementation=source.implementation,
            lifespan=source.lifespan,
            name=source.name,
            tags=source.tags,
            kind=source.kind,
            activation=source.activation,
            parent=parent,
            argument=source.argument if argument is None else argument,
            requires_async=source.requires_async,
            manages_cleanup=source.manages_cleanup,
            position=source.position,
            provider_mode=source.provider_mode,
            build_args=source.build_args,
            origin=origin,
            declared_service_type=source.declared_service_type,
            # The source already captured this metadata, including any later
            # source-inspection enrichment. Re-normalizing produced a discarded
            # result; fresh occurrences still use the ordinary normalization.
            implementation_type=source.implementation_type,
        )
        draft.boundary = source.boundary
        draft.scope_policy = source.scope_policy
        draft.slot_binding = source.slot_binding
        draft.cache_owner = source.cache_owner
        draft.cleanup_owner = source.cleanup_owner
        draft.ownership_reason = source.ownership_reason
        ancestor = parent
        while ancestor is not None and ancestor.kind not in (
            ComponentKind.managed_provider,
            ComponentKind.per_call_handle,
        ):
            ancestor = ancestor.parent
        if (
            ancestor is not None
            and ancestor.kind is ComponentKind.managed_provider
            and source.cache_owner is RuntimeOwnerKind.scope
        ):
            draft.ownership_reason = "The scoped instance closes with its managed acquisition scope"
        if source.owner_occurrence_id is not None:
            cloned_owner = mapping.get(source.owner_occurrence_id)
            if cloned_owner is None:
                raise ContainerBuildError(
                    "Anchored activation metadata has an owner outside its cloned path",
                    code="cleanup-owner-conflict",
                    path=self._current_path(source.service_type),
                )
            draft.owner_id = cloned_owner.occurrence_id
        mapping[source.occurrence_id] = component

        explanation = (
            None
            if not self._diagnostics
            else (
                self.occurrence_explanations.get(source.occurrence_id)
                if local_source
                else None
                if inherited_sidecars is None
                else inherited_sidecars.occurrence.get(source.occurrence_id)
            )
        )
        if explanation is not None:
            if self._diagnostics:
                cast(dict[int, CompilationExplanation], self.occurrence_explanations)[component.occurrence_id] = cast(
                    _ExplanationCloneContext, explanations
                ).remap(explanation, mapping)
        decorator_explanation = (
            self.decorator_explanations.get(source.occurrence_id)
            if local_source
            else None
            if inherited_sidecars is None
            else inherited_sidecars.decorators.get(source.occurrence_id)
        )
        if decorator_explanation is not None:
            if self._diagnostics:
                materialized = (
                    decorator_explanation.materialize()
                    if isinstance(decorator_explanation, _RemappedDecoratorExplanation)
                    else decorator_explanation
                )
                cast(dict[int, _DecoratorExplanation], self.decorator_explanations)[component.occurrence_id] = cast(
                    _ExplanationCloneContext, explanations
                ).remap(materialized, mapping)
            else:
                cast(dict[int, _DecoratorExplanation], self.decorator_explanations)[component.occurrence_id] = cast(
                    _ExplanationCloneContext, explanations
                ).remap_decorators(decorator_explanation, mapping)
        parameters = (
            None
            if not self._diagnostics
            else (
                self.parameter_explanations.get(source.occurrence_id)
                if local_source
                else None
                if inherited_sidecars is None
                else inherited_sidecars.parameters.get(source.occurrence_id)
            )
        )
        if parameters is not None:
            cast(dict[int, dict[str, ParameterExplanation]], self.parameter_explanations)[component.occurrence_id] = (
                dict(parameters)
            )
        generic = (
            None
            if not self._diagnostics
            else (
                self.generic_explanations.get(source.occurrence_id)
                if local_source
                else None
                if inherited_sidecars is None
                else inherited_sidecars.generics.get(source.occurrence_id)
            )
        )
        if generic is not None:
            cast(dict[int, GenericBindingExplanation], self.generic_explanations)[component.occurrence_id] = generic

        dependencies = tuple(
            self._clone_component_tree(child, parent=component, mapped=mapping, explanations=explanations)
            for child in source.dependencies
        )
        draft.dependency_ids = tuple(child.occurrence_id for child in dependencies)
        configurations = tuple(
            self._clone_component_tree(child, parent=component, mapped=mapping, explanations=explanations)
            for child in source.pre_configurations
        )
        draft.pre_configuration_ids = tuple(child.occurrence_id for child in configurations)
        decorators = tuple(
            self._clone_component_tree(child, parent=parent, mapped=mapping, explanations=explanations)
            for child in (() if self._source_inspection else source.decorators)
        )
        draft.decorator_ids = tuple(child.occurrence_id for child in decorators)
        for source_decorator, decorator in zip(
            () if self._source_inspection else source.decorators, decorators, strict=True
        ):
            decorated = source_decorator.decorated
            if decorated is not None and decorated.occurrence_id in mapping:
                decorator_draft = cast(_ComponentDraft, self.graph.record(decorator.occurrence_id))
                decorator_draft.decorated_id = mapping[decorated.occurrence_id].occurrence_id
        if parameters is not None:
            cast(dict[int, dict[str, ParameterExplanation]], self.parameter_explanations)[component.occurrence_id] = {
                name: replace(
                    record,
                    selected_components=tuple(
                        str(mapping[int(item)].occurrence_id) if item.isdigit() and int(item) in mapping else item
                        for item in record.selected_components
                    ),
                )
                for name, record in parameters.items()
            }
        return component

    def _compile_dependencies(
        self,
        dependencies: dict[str, legacy.Dependency],
        parent: Component,
    ) -> tuple[_CompiledDependency, ...]:
        compiled: list[_CompiledDependency] = []
        child_ids: list[int] = []
        for name, dependency in dependencies.items():
            # Record the requested edge before descent.  If descent fails the incomplete
            # edge is retained solely by the diagnostic snapshot, never by a plan.
            edge_index = (
                self._record_partial_edge(
                    (parent.occurrence_id, name, self._qualified_name(dependency.service_type), None)
                )
                if self._diagnostics
                else None
            )
            if self._profile is None:
                step, child = self._compile_dependency(dependency, parent)
            else:
                self._profile.count("parameter processing attempts")
                step, child = self._profile.call(
                    self._profile_phase,
                    "parameter processing",
                    self._compile_dependency,
                    dependency,
                    parent,
                    attempt=self._profile_attempt,
                    definition=safe_definition(parent.implementation),
                )
            if edge_index is not None:
                cast(list[tuple[int, str, str, int | None]], self._partial_edges)[edge_index] = (
                    parent.occurrence_id,
                    name,
                    self._qualified_name(dependency.service_type),
                    None if child is None else child.occurrence_id,
                )
            self._record_parameter_explanation(parent, dependency, child)
            compiled.append(_CompiledDependency(name, step))
            if child is not None:
                child_ids.append(child.occurrence_id)
        record = cast(_ComponentDraft, self.graph.record(parent.occurrence_id))
        record.dependency_ids = tuple(child_ids)
        return tuple(compiled)

    def _record_parameter_explanation(
        self, parent: Component, dependency: legacy.Dependency, child: Component | None
    ) -> None:
        if not self._diagnostics:
            return
        """Store post-compilation facts without inspecting policy closures or values."""
        policy = dependency.settings.value_factory
        if isinstance(policy, _FixedArgument):
            policy_kind = "fixed"
        elif isinstance(policy, _DerivedArgument):
            policy_kind = policy.policy_kind
        elif isinstance(policy, _SelectArgument):
            policy_kind = policy.policy_kind
        elif dependency.default_value is legacy.EMPTY:
            policy_kind = "implicit_injection"
        else:
            policy_kind = "python_default"
        category = "component_edge"
        if child is not None:
            category = {
                ComponentKind.value: "fixed_value",
                ComponentKind.scope_slot: "slot",
                ComponentKind.collection: "collection",
                ComponentKind.provider: "provider",
                ComponentKind.managed_provider: "managed_provider",
                ComponentKind.runtime_context: "runtime_context",
            }.get(child.kind, "component_edge")
        record = ParameterExplanation(
            owner=self._qualified_name(parent.implementation),
            parameter=dependency.name,
            declared_annotation=self._qualified_name(dependency.declared_service_type),
            canonical_annotation=self._qualified_name(dependency.service_type),
            has_default=dependency.default_value is not legacy.EMPTY,
            policy_kind=policy_kind,
            evaluation_phase="compilation" if category == "fixed_value" else "runtime",
            result_category=category,
            result_type=self._qualified_name(dependency.service_type),
            # Occurrence IDs are private compiler evidence until finalization,
            # when they become deterministic semantic graph paths.
            selected_components=() if child is None else (str(child.occurrence_id),),
            provenance=self.origins.get(parent.occurrence_id),
        )
        cast(dict[int, dict[str, ParameterExplanation]], self.parameter_explanations).setdefault(
            parent.occurrence_id, {}
        )[dependency.name] = record

    def _record_generic_explanation(self, component: Component, dependencies: Mapping[str, legacy.Dependency]) -> None:
        if not self._diagnostics:
            return
        mapping = tuple(
            sorted(
                ((str(key), self._qualified_name(value)) for key, value in component.generic_mapping.items()),
                key=lambda item: item[0],
            )
        )
        substitutions = tuple(
            sorted(
                (
                    (
                        name,
                        self._qualified_name(dependency.declared_service_type),
                        self._qualified_name(dependency.service_type),
                    )
                    for name, dependency in dependencies.items()
                    if dependency.declared_service_type != dependency.service_type
                ),
                key=lambda item: item[0],
            )
        )
        specialized_annotations = self._specialized_dependency_annotations.get(component.id)
        if specialized_annotations is not None:
            substitutions = tuple(
                (name, self._qualified_name(before), self._qualified_name(after))
                for name, before, after in specialized_annotations
            )
        if not mapping and not substitutions and component.declared_service_type == component.service_type:
            return
        pattern_bindings = self._factory_pattern_bindings.get(component.id, ())
        cast(dict[int, GenericBindingExplanation], self.generic_explanations)[component.occurrence_id] = (
            GenericBindingExplanation(
                requested_service=self._qualified_name(component.service_type),
                template_identity=self._qualified_name(component.declared_service_type),
                selected_tier=(
                    "structural_pattern"
                    if pattern_bindings
                    else "specialized"
                    if component.declared_service_type != component.service_type
                    else "exact"
                ),
                service_bindings=mapping,
                factory_pattern_bindings=pattern_bindings,
                dependency_annotations=substitutions,
            )
        )

    def _compile_resolution_requests(
        self,
        implementation: Any,
        parent: Component,
    ) -> tuple[_CompiledResolutionRequest, ...]:
        requests = cast(
            tuple[_ResolutionRequest, ...],
            getattr(implementation, _RESOLUTION_REQUESTS_ATTRIBUTE, ()),
        )
        if requests:
            self._subplan_unsafe_epoch += 1
        compiled: list[_CompiledResolutionRequest] = []
        for index, request in enumerate(requests):
            request = replace(request, service_type=normalize_type_alias(request.service_type))
            candidates = self._compile_candidates(request.service_type, parent=None, argument=None)
            candidates = self._select_candidates(
                candidates,
                request.filter,
                fallback_candidates=lambda: self._compile_candidates(
                    request.service_type, parent=None, argument=None, fallback_only=True
                ),
                service_type=request.service_type,
                subject=(f"{self._qualified_name(implementation)} compiled resolution request")
                if self._diagnostics
                else "",
            )
            if not candidates:
                raise ContainerBuildError(
                    f"Factory {self._qualified_name(implementation)} requests {request.service_type!r}, "
                    "but no compiled root matches",
                    code="missing-component",
                    path=self._current_path(request.service_type),
                )
            if _analysis_active() and len(candidates) > 1:
                path = self._current_path(request.service_type)
                self._record_issue(
                    BuildIssue(
                        code="ambiguous-selection",
                        severity=IssueSeverity.warning,
                        message=(
                            f"Factory {self._qualified_name(implementation)} requests {request.service_type!r}, "
                            f"which matches {len(candidates)} components; the first is selected"
                        ),
                        root=path[0] if path else None,
                        path=path,
                    )
                )
            component, step = candidates[0].component, candidates[0].step
            if _analysis_active() and (not request.resolve_async and not step.sync_supported):
                _analysis_issue(
                    ContainerBuildError(
                        f"Synchronous factory {self._qualified_name(implementation)} cannot resolve async "
                        f"component {request.service_type!r}",
                        code="async-required",
                        path=self._current_path(request.service_type),
                    )
                )
            argument = "resolution" if len(requests) == 1 else f"resolution[{index}]"
            compiled.append(
                _CompiledResolutionRequest(
                    request,
                    step,
                    self._clone_component_tree(component, parent=parent, argument=argument),
                )
            )
        return tuple(compiled)

    def _bind_resolution_requests(
        self,
        implementation: Any,
        dependencies: tuple[_CompiledDependency, ...],
        requests: tuple[_CompiledResolutionRequest, ...],
    ) -> tuple[_CompiledDependency, ...]:
        if not requests:
            return dependencies
        found_context = False
        bound: list[_CompiledDependency] = []
        for dependency in dependencies:
            step = dependency.step
            if isinstance(step, _ScopeStep) and step.requested_type is ResolutionContext:
                found_context = True
                step = replace(step, resolution_requests=requests)
            bound.append(_CompiledDependency(dependency.name, step))
        if not found_context:
            raise ContainerBuildError(
                f"Factory {self._qualified_name(implementation)} declares compiled resolution requests "
                "but does not inject ResolutionContext",
                code="invalid-factory",
                path=self._current_path(implementation),
            )
        return tuple(bound)

    @staticmethod
    def _provider_forbidden_path(component: Component) -> tuple[Component, ...] | None:
        forbidden_contexts = {
            Scope,
            ResolutionContext,
            legacy.Scope,
            legacy.Resolver,
            legacy.ScopeCreator,
            legacy.CurrentGraph,
        }

        def visit(current: Component, path: tuple[Component, ...]) -> tuple[Component, ...] | None:
            if current.kind in (ComponentKind.per_call_handle, ComponentKind.managed_provider):
                return None
            current_path = (*path, current)
            if current.lifespan == "scoped" or (
                current.kind is ComponentKind.runtime_context and current.service_type in forbidden_contexts
            ):
                return current_path
            for child in current.dependencies:
                found = visit(child, current_path)
                if found is not None:
                    return found
            for child in current.pre_configurations:
                found = visit(child, current_path)
                if found is not None:
                    return found
            for child in current.decorators:
                found = visit(child, current_path)
                if found is not None:
                    return found
            return None

        return visit(component, ())

    def _validate_provider_target(self, annotation: Any, target: Any | None) -> tuple[type | None, Any]:
        if target is None:
            raise ContainerBuildError(
                f"Provider annotation {annotation!r} requires exactly one target type",
                code="provider-invalid-target",
                path=self._current_path(annotation),
            )
        if _provider_request(target) is not None:
            raise ContainerBuildError(
                f"Nested provider target {target!r} is not supported",
                code="provider-invalid-target",
                path=self._current_path(annotation, target),
            )
        collection = _provider_target_collection(target)
        origin = get_origin(target)
        if (origin in (list, tuple, set) or _collection_request(target) is not None) and collection is None:
            raise ContainerBuildError(
                f"Provider collection target {target!r} must be list[T], tuple[T, ...], or set[T]",
                code="provider-invalid-target",
                path=self._current_path(annotation, target),
            )
        element_type = target if collection is None else collection[1]
        if (
            _provider_request(element_type) is not None
            or _collection_request(element_type) is not None
            or _typevars_in(element_type)
            or bool(getattr(element_type, "__parameters__", ()))
        ):
            raise ContainerBuildError(
                f"Provider target {target!r} must be a closed, non-provider service type",
                code="provider-invalid-target",
                path=self._current_path(annotation, target),
            )
        return (None if collection is None else collection[0]), element_type

    def _compile_provider_dependency(
        self,
        dependency: legacy.Dependency,
        parent: Component,
        mode: typing.Literal["sync", "async"],
        target: Any | None,
    ) -> tuple[_Step, Component]:
        managed = _is_managed_provider(dependency.service_type)
        kind = ComponentKind.managed_provider if managed else ComponentKind.provider
        collection_type, element_type = self._validate_provider_target(dependency.service_type, target)
        capturing_singleton = next(
            (frame for frame in reversed(self._retention_frames()) if frame.lifespan == legacy.Lifespan.singleton),
            None,
        )
        owner_token = (
            capturing_singleton.owner_token
            if capturing_singleton is not None
            else (self._frames[-1].owner_token if self._frames else self.blueprint.layers[0].owner_token)
        )
        provider, provider_draft = self._draft(
            component_id=f"provider:{parent.occurrence_id}:{dependency.name}",
            service_type=dependency.service_type,
            implementation=get_origin(dependency.service_type),
            lifespan="transient",
            name=None,
            tags=(),
            kind=kind,
            activation=ComponentActivation.deferred,
            parent=parent,
            argument=dependency.name,
            provider_mode=mode,
            origin=self.origins.get(parent.occurrence_id),
        )
        self._frames.append(
            _CompilerFrame(
                label=dependency.service_type,
                lifespan=legacy.Lifespan.transient,
                owner_token=owner_token,
                kind=kind,
                component=provider,
            )
        )
        try:
            if collection_type is not None:
                collection, collection_draft = self._draft(
                    component_id=f"provider-collection:{provider.occurrence_id}",
                    service_type=target,
                    implementation=collection_type,
                    lifespan="transient",
                    name=None,
                    tags=(),
                    kind=ComponentKind.collection,
                    activation=ComponentActivation.collection,
                    parent=provider,
                    origin=self.origins.get(parent.occurrence_id),
                )
                candidates = self._compile_candidates(element_type, collection, dependency.name)
                candidates = self._select_candidates(
                    candidates,
                    dependency.settings.filter,
                    fallback_candidates=lambda: self._compile_candidates(
                        element_type, collection, dependency.name, fallback_only=True
                    ),
                    service_type=element_type,
                    subject=(
                        (
                            f"Deferred collection argument {dependency.name!r} of "
                            f"{self._qualified_name(parent.implementation)}"
                        )
                        if self._diagnostics
                        else ""
                    ),
                    collection=True,
                    explanation_component=collection,
                )
                slot_members = (
                    self._matching_slots(element_type, dependency.settings.filter, collection, dependency.name)
                    if not candidates
                    else ()
                )
                collection_draft.dependency_ids = tuple(
                    candidate.component.occurrence_id for candidate in candidates
                ) + tuple(component.occurrence_id for _, component in slot_members)
                member_steps = tuple(candidate.step for candidate in candidates) + tuple(
                    _ProvidedStep(slot.runtime_input()) for slot, _ in slot_members
                )
                target_step: _Step = _CollectionStep(
                    collection_type,
                    member_steps,
                    all(step.sync_supported for step in member_steps),
                )
                target_component = collection
                explanation = self.occurrence_explanations.get(collection.occurrence_id)
                if explanation is not None:
                    if self._diagnostics:
                        cast(dict[int, CompilationExplanation], self.occurrence_explanations)[
                            provider.occurrence_id
                        ] = explanation
            else:
                candidates = self._compile_candidates(element_type, provider, dependency.name)
                candidates = self._select_candidates(
                    candidates,
                    dependency.settings.filter,
                    fallback_candidates=lambda: self._compile_candidates(
                        element_type, provider, dependency.name, fallback_only=True
                    ),
                    service_type=element_type,
                    subject=(
                        (f"Deferred argument {dependency.name!r} of " f"{self._qualified_name(parent.implementation)}")
                        if self._diagnostics
                        else ""
                    ),
                    explanation_component=provider,
                    parent_precedence=True,
                    preference=(
                        dependency.settings.value_factory.prefer
                        if isinstance(dependency.settings.value_factory, _SelectArgument)
                        else None
                    ),
                    provider_target=True,
                )
                if not candidates:
                    slot = self._matching_slot(
                        element_type,
                        dependency.settings.filter,
                        provider,
                        dependency.name,
                    )
                    if slot is None:
                        visibility_error = (
                            self._visibility_error(element_type, dependency.settings.filter) if managed else None
                        )
                        if visibility_error is not None:
                            raise visibility_error
                        raise ContainerBuildError(
                            f"No component satisfies deferred target {element_type!r}",
                            code="provider-missing-component",
                            path=self._current_path(element_type),
                        )
                    definition, target_component = slot
                    target_step = _ProvidedStep(definition.runtime_input())
                else:
                    if len(candidates) > 1:
                        raise ContainerBuildError(
                            f"Deferred target {element_type!r} matches {len(candidates)} components",
                            code="provider-ambiguous-component",
                            path=self._current_path(element_type),
                        )
                    target_component = candidates[0].component
                    target_step = candidates[0].step

            provider_draft.dependency_ids = (target_component.occurrence_id,)
            if _analysis_active() and (
                mode == "sync"
                and (not target_step.sync_supported or (managed and _managed_async_cleanup(target_component)))
            ):
                _analysis_issue(
                    ContainerBuildError(
                        f"Synchronous {'ManagedProvider' if managed else 'Provider'} target {target!r} "
                        f"requires asynchronous "
                        f"{'activation or acquisition-owned cleanup' if managed else 'resolution'}; use "
                        f"{'AsyncManagedProvider' if managed else 'AsyncProvider'}[{self._qualified_name(target)}]",
                        code="managed-provider-requires-async" if managed else "provider-requires-async",
                        path=self._current_path(target),
                    )
                )
            if _analysis_active() and capturing_singleton is not None and not managed:
                forbidden = self._provider_forbidden_path(target_component)
                if forbidden is not None:
                    forbidden_target = forbidden[-1]
                    _analysis_issue(
                        ContainerBuildError(
                            f"{_frame_description(capturing_singleton, self._qualified_name)} cannot retain a provider "
                            f"whose target "
                            f"reaches scoped state {self._qualified_name(forbidden_target.service_type)}",
                            code="provider-captive-scope",
                            path=self._current_path(
                                *(component.service_type for component in forbidden),
                            ),
                        )
                    )
            return (
                (_ManagedProviderStep if managed else _ProviderStep)(
                    mode,
                    _managed_target_step(target_step) if managed else target_step,
                    None if capturing_singleton is None else capturing_singleton.owner_token,
                ),
                provider,
            )
        finally:
            self._frames.pop()

    def _compile_dependency(
        self,
        dependency: legacy.Dependency,
        parent: Component,
    ) -> tuple[_Step, Component | None]:
        declared_type = dependency.declared_service_type
        dependency.service_type = normalize_type_alias(dependency.service_type)
        dependency.generic_collection_type = dependency.GENERIC_COLLECTION_MAPPINGS.get(
            get_origin(dependency.service_type)
        )
        policy = dependency.settings.value_factory
        provider = _provider_request(dependency.service_type)
        if provider is not None or (
            policy is not default_parameter_value_factory and not isinstance(policy, _FixedArgument)
        ):
            self._subplan_unsafe_epoch += 1
        if provider is not None:
            if _analysis_active() and isinstance(policy, _DerivedArgument):
                _analysis_issue(
                    ContainerBuildError(
                        "Provider arguments require injection or an explicit supplied handle, "
                        "not a derived value policy",
                        code="provider-invalid-argument-policy",
                        path=self._current_path(dependency.service_type),
                    ),
                    origin=self.origins.get(parent.occurrence_id),
                )
            injected = isinstance(policy, _SelectArgument) or (
                policy is default_parameter_value_factory and dependency.default_value is legacy.EMPTY
            )
            if injected:
                return self._dependency_alias_result(
                    self._compile_provider_dependency(dependency, parent, *provider),
                    declared_type,
                    dependency.service_type,
                )
        policy_code = "argument-default"
        if isinstance(policy, _FixedArgument):
            value = policy.value
            policy_code = "argument-fixed"
        elif isinstance(policy, _DerivedArgument):
            policy_code = "argument-derived"
            has_default = dependency.default_value is not legacy.EMPTY
            context = ParameterContext(
                name=dependency.name,
                annotation=dependency.service_type,
                component=parent,
                default=dependency.default_value if has_default else None,
                has_default=has_default,
            )
            try:
                self._admit_preparation(parent.service_type, self.origins.get(parent.occurrence_id))
                if self._profile is None:
                    value = policy.function(context)
                else:
                    self._profile.count("derivation callback calls")
                    value = self._profile.call(
                        self._profile_phase,
                        "derivation callback",
                        policy.function,
                        context,
                        attempt=self._profile_attempt,
                        definition=safe_definition(policy.function),
                    )
            except MemoryError:
                raise
            except Exception as error:
                detail = type(error).__name__
                if policy.policy_kind == "generic_argument" and policy.generic_key is not None:
                    binding = policy.generic_key if isinstance(policy.generic_key, str) else policy.generic_key.__name__
                    detail = f"generic binding {binding} unavailable ({detail})"
                raise ContainerBuildError(
                    f"Could not derive argument {dependency.name!r} for "
                    f"{self._qualified_name(parent.implementation)}: {detail}",
                    code="invalid-derived-argument",
                    path=self._current_path(dependency.service_type),
                ) from error
        elif isinstance(policy, _SelectArgument):
            value = INJECT
            policy_code = "argument-select"
        elif policy is default_parameter_value_factory:
            value = dependency.default_value
        else:
            raise ContainerBuildError(
                f"Unsupported argument policy for {dependency.name!r} of {self._qualified_name(parent.implementation)}",
                code="invalid-argument",
                path=self._current_path(dependency.service_type),
            )

        if value is not legacy.EMPTY and value is not INJECT:
            component, _ = self._draft(
                component_id=f"value:{parent.occurrence_id}:{dependency.name}",
                service_type=dependency.service_type,
                implementation=type(value),
                lifespan="transient",
                name=None,
                tags=(),
                kind=ComponentKind.value,
                activation=ComponentActivation.supplied,
                parent=parent,
                argument=dependency.name,
                origin=self.origins.get(parent.occurrence_id),
            )
            if self._diagnostics:
                self._record_component_decision(
                    component,
                    subject=(
                        f"Argument {dependency.name!r} of {self._qualified_name(parent.implementation)}"
                        if self._diagnostics
                        else ""
                    ),
                    code=policy_code,
                    reason="The argument policy compiled a fixed value; its value is redacted",
                    origin=self.origins.get(parent.occurrence_id),
                )
            return self._dependency_alias_result(
                (_ValueStep(value), component),
                declared_type,
                dependency.service_type,
            )

        if (
            not isinstance(parent.implementation, type)
            and constructor_type(parent.implementation) is not None
            and (unresolved := _typevars_in(dependency.service_type))
        ):
            names = ", ".join(variable.__name__ for variable in unresolved)
            raise ContainerBuildError(
                f"Unable to resolve constructor TypeVar(s) {names} in {dependency.service_type!r} "
                f"for argument {dependency.name!r} of {self._qualified_name(parent.implementation)}",
                code="invalid-generic-specialization",
                path=self._current_path(dependency.service_type),
                evidence=(
                    (
                        FailureEvidence(
                            "generic",
                            self._qualified_name(dependency.service_type),
                            "unresolved constructor TypeVar",
                            boundary=self._area,
                            layer=self.origins.get(parent.occurrence_id, _synthetic_origin()).layer,
                            source_location=_source_evidence(
                                self.origins.get(parent.occurrence_id, _synthetic_origin()).location
                            ),
                            parameter=dependency.name,
                            template=self._qualified_name(parent.implementation),
                            witness=self._current_path(dependency.service_type),
                            identity=(
                                _runtime_type_key(dependency.service_type),
                                parent.id,
                                self._area,
                                dependency.name,
                            ),
                        ),
                    )
                )
                if self._capture_evidence
                else (),
            )

        if dependency.service_type in (
            Scope,
            Container,
            ResolutionContext,
            legacy.Scope,
            legacy.Resolver,
            legacy.ScopeCreator,
            legacy.CurrentGraph,
        ):
            self._subplan_unsafe_epoch += 1
            effective_lifespan = self._runtime_context_lifespan(dependency.service_type, parent)
            component, _ = self._draft(
                component_id=f"context:{parent.occurrence_id}:{dependency.name}",
                service_type=dependency.service_type,
                implementation=dependency.service_type,
                lifespan=effective_lifespan,
                name=None,
                tags=(),
                kind=ComponentKind.runtime_context,
                activation=ComponentActivation.context,
                parent=parent,
                argument=dependency.name,
                origin=self.origins.get(parent.occurrence_id),
            )
            if self._diagnostics:
                self._record_component_decision(
                    component,
                    subject=(
                        f"Argument {dependency.name!r} of {self._qualified_name(parent.implementation)}"
                        if self._diagnostics
                        else ""
                    ),
                    code="runtime-context",
                    reason="The annotation selects a frozen runtime context edge",
                )
            return self._dependency_alias_result(
                (_ScopeStep(dependency.service_type), component),
                declared_type,
                dependency.service_type,
            )

        if dependency.generic_collection_type:
            element_type = get_args(dependency.service_type)[0]
            collection, collection_draft = self._draft(
                component_id=f"collection:{parent.occurrence_id}:{dependency.name}",
                service_type=dependency.service_type,
                implementation=dependency.generic_collection_type,
                lifespan="transient",
                name=None,
                tags=(),
                kind=ComponentKind.collection,
                activation=ComponentActivation.collection,
                parent=parent,
                argument=dependency.name,
                origin=self.origins.get(parent.occurrence_id),
            )
            candidates = self._compile_candidates(element_type, collection, dependency.name)
            candidates = self._select_candidates(
                candidates,
                dependency.settings.filter,
                fallback_candidates=lambda: self._compile_candidates(
                    element_type, collection, dependency.name, fallback_only=True
                ),
                service_type=element_type,
                subject=(f"Collection argument {dependency.name!r} of {self._qualified_name(parent.implementation)}")
                if self._diagnostics
                else "",
                collection=True,
                explanation_component=collection,
            )
            slot_members = (
                self._matching_slots(element_type, dependency.settings.filter, collection, dependency.name)
                if not candidates
                else ()
            )
            collection_draft.dependency_ids = tuple(
                candidate.component.occurrence_id for candidate in candidates
            ) + tuple(component.occurrence_id for _, component in slot_members)
            member_steps = tuple(candidate.step for candidate in candidates) + tuple(
                _ProvidedStep(slot.runtime_input()) for slot, _ in slot_members
            )
            return self._dependency_alias_result(
                (
                    _CollectionStep(
                        dependency.generic_collection_type,
                        member_steps,
                        all(step.sync_supported for step in member_steps),
                    ),
                    collection,
                ),
                declared_type,
                dependency.service_type,
            )

        strict_candidates: dict[int, _ScalarCandidateDetails] | None = (
            {} if isinstance(policy, _SelectArgument) and policy.require_one else None
        )
        candidates = self._compile_candidates(
            dependency.service_type, parent, dependency.name, strict_candidates=strict_candidates
        )
        candidates = self._select_candidates(
            candidates,
            dependency.settings.filter,
            fallback_candidates=lambda: self._compile_candidates(
                dependency.service_type,
                parent,
                dependency.name,
                fallback_only=True,
                strict_candidates=strict_candidates,
            ),
            service_type=dependency.service_type,
            subject=(
                f"Argument {dependency.name!r} of {self._qualified_name(parent.implementation)}"
                if self._diagnostics
                else ""
            ),
            parent_precedence=True,
            preference=policy.prefer if isinstance(policy, _SelectArgument) else None,
            strict_candidates=strict_candidates,
        )
        if candidates:
            if strict_candidates is not None and len(candidates) > 1:
                raise ContainerBuildError(
                    f"Argument {dependency.name!r} of {self._qualified_name(parent.implementation)} requires "
                    f"one registration for {self._qualified_name(dependency.service_type)}, "
                    f"but {len(candidates)} candidates compete in the winning layer and tier",
                    code="ambiguous-selection",
                    path=self._current_path(dependency.service_type),
                )
            if _analysis_active() and len(candidates) > 1:
                path = self._current_path(dependency.service_type)
                self._record_issue(
                    BuildIssue(
                        code="ambiguous-selection",
                        severity=IssueSeverity.warning,
                        message=(
                            f"Argument {dependency.name!r} matches {len(candidates)} components; "
                            "the first is selected"
                        ),
                        root=path[0] if path else None,
                        path=path,
                    )
                )
            return self._dependency_alias_result(
                (candidates[0].step, candidates[0].component),
                declared_type,
                dependency.service_type,
            )

        slot = self._matching_slot(dependency.service_type, dependency.settings.filter, parent, dependency.name)
        if slot is not None:
            definition, component = slot
            return self._dependency_alias_result(
                (_ProvidedStep(definition.runtime_input()), component),
                declared_type,
                dependency.service_type,
            )
        visibility_error = self._visibility_error(dependency.service_type, dependency.settings.filter)
        if visibility_error is not None:
            raise visibility_error
        raise ContainerBuildError(
            f"No component for {self._qualified_name(dependency.service_type)}, argument {dependency.name!r} of "
            f"{self._qualified_name(parent.implementation)}"
            + (
                f" (declared as {self._qualified_name(declared_type)})"
                if declared_type != dependency.service_type
                else ""
            ),
            code="missing-component",
            path=self._current_path(dependency.service_type),
            evidence=(
                (
                    self._missing_evidence(
                        dependency.service_type,
                        dependency.settings.filter,
                        parameter=dependency.name,
                    ),
                )
            )
            if self._capture_evidence
            else (),
        )

    def _matching_slots(
        self,
        service_type: Any,
        filter: ComponentFilter,
        parent: Component | None,
        argument: str | None,
        *,
        deduplicate: bool = True,
        definitions: tuple[_SlotDefinition, ...] | None = None,
    ) -> tuple[tuple[_SlotDefinition, Component], ...]:
        matching: dict[tuple[Any, ...], tuple[_SlotDefinition, Component]] = {}
        for slot in self.blueprint.slot_definitions(service_type, self._area) if definitions is None else definitions:
            self._subplan_unsafe_epoch += 1
            component, draft = self._draft(
                component_id=f"slot:{slot.scope}:{slot.service_type!r}:{slot.binding!r}:{slot.name!r}",
                service_type=slot.service_type,
                implementation=_ProvidedStep,
                lifespan="singleton" if slot.scope == "container" else "scoped",
                name=slot.name,
                tags=slot.tags,
                kind=ComponentKind.scope_slot,
                activation=ComponentActivation.supplied,
                parent=parent,
                argument=argument,
                origin=slot.origin,
            )
            draft.slot_binding = slot.binding
            self._admit_preparation(component.service_type, self.origins.get(component.occurrence_id))
            eligible = filter(component)
            if eligible and slot.when is not None:
                eligible = slot.when(component)
            if inspect.isawaitable(eligible):
                if inspect.iscoroutine(eligible):
                    eligible.close()
                raise ContainerBuildError("Slot predicates must be synchronous", code="invalid-slot-predicate")
            if not eligible:
                continue
            singleton = next(
                (item for item in reversed(self._retention_frames()) if item.lifespan == legacy.Lifespan.singleton),
                None,
            )
            if _analysis_active() and singleton is not None and slot.scope == "scoped":
                _analysis_issue(
                    ContainerBuildError(
                        f"{_frame_description(singleton, self._qualified_name)} cannot retain scoped value "
                        f"from scope slot {slot.description}",
                        code="captive-runtime-scope",
                        path=self._current_path(service_type),
                    )
                )
            if self._diagnostics:
                self._record_component_decision(
                    component,
                    subject=f"Slot for argument {argument!r}",
                    code="selected-explicit-filter",
                    reason=(
                        f"The declared {slot.scope} slot binding {slot.binding!r} matched {_filter_description(filter)}"
                    ),
                    origin=slot.origin,
                )
            matching.setdefault(slot.key if deduplicate else (component.occurrence_id,), (slot, component))
        return tuple(matching.values())

    def _matching_slot(
        self,
        service_type: Any,
        filter: ComponentFilter,
        parent: Component,
        argument: str,
    ) -> tuple[_SlotDefinition, Component] | None:
        matches = self._matching_slots(service_type, filter, parent, argument)
        if len(matches) > 1:
            descriptions = "; ".join(
                f"{slot.description} at {_source_evidence(slot.origin.location)}" for slot, _ in matches
            )
            raise ContainerBuildError(
                f"Ambiguous slot for argument {argument!r} of {self._qualified_name(parent.implementation)}: "
                f"{descriptions}",
                code="ambiguous-slot",
                path=self._current_path(service_type),
                evidence=(
                    FailureEvidence(
                        "slot",
                        self._qualified_name(service_type),
                        "ambiguous slot bindings",
                        parameter=argument,
                        witness=self._current_path(service_type),
                        source_location=_source_evidence(matches[0][0].origin.location),
                    ),
                )
                if self._capture_evidence
                else (),
            )
        return matches[0] if matches else None

    def _compile_pre_configurations(
        self,
        parent: Component,
    ) -> tuple[_CompiledPreConfiguration, ...]:
        items: list[_CompiledPreConfiguration] = []
        decisions: Sequence[CandidateDecision] = [] if self._capture_evidence else ()
        definitions = self.blueprint.pre_configurations(parent.service_type, self._area)
        if definitions:
            self._subplan_unsafe_epoch += 1
        applicability: list[tuple[_PreConfigurationDefinition, _Layer, bool]] = []
        for definition_index, (definition, layer) in enumerate(definitions):
            try:
                self._admit_preparation(parent.service_type, definition.origin)
                matched = definition.when(parent)
            except MemoryError:
                raise
            except Exception as error:
                subject = f"Pre-configurations for {self._qualified_name(parent.service_type)}"
                if self._diagnostics:
                    cast(dict[str, str], self._partial_candidate_labels)[definition.id] = self._qualified_name(
                        definition.configuration_fn
                    )
                if self._diagnostics:
                    self._record_partial_candidate(
                        (subject, definition.id, PartialState.failed, "pre-configuration-filter-failed")
                    )
                for pending, _ in definitions[definition_index + 1 :]:
                    if self._diagnostics:
                        cast(dict[str, str], self._partial_candidate_labels)[pending.id] = self._qualified_name(
                            pending.configuration_fn
                        )
                    if self._diagnostics:
                        self._record_partial_candidate((subject, pending.id, PartialState.not_examined, None))
                if self._diagnostics:
                    cast(list[CandidateDecision], decisions).append(
                        CandidateDecision(
                            definition.id,
                            DecisionOutcome.rejected,
                            ("pre-configuration-filter-rejected",),
                            (
                                f"Pre-configuration filter {_filter_description(definition.when)} "
                                f"raised {type(error).__name__}"
                            ),
                            _origin_evidence(definition.origin),
                        )
                    )
                if self._diagnostics:
                    cast(list[CompilationExplanation], self.decision_history).append(
                        CompilationExplanation(
                            subject=f"Pre-configurations for {self._qualified_name(parent.service_type)}",
                            path=self._current_path(parent.service_type),
                            selected=tuple(
                                decision for decision in decisions if decision.outcome is DecisionOutcome.selected
                            ),
                            rejected=tuple(
                                decision for decision in decisions if decision.outcome is DecisionOutcome.rejected
                            ),
                        )
                    )
                raise ContainerBuildError(
                    f"Pre-configuration predicate raised {type(error).__name__}",
                    code="pre-configuration-filter-failed",
                    path=self._current_path(parent.service_type),
                ) from error
            applicability.append((definition, layer, matched))
            if self._diagnostics:
                cast(list[CandidateDecision], decisions).append(
                    CandidateDecision(
                        definition.id,
                        DecisionOutcome.selected if matched else DecisionOutcome.rejected,
                        ("pre-configuration-filter-matched" if matched else "pre-configuration-filter-rejected",),
                        (
                            f"Pre-configuration filter {_filter_description(definition.when)} returned "
                            f"{'true' if matched else 'false'}"
                        ),
                        _origin_evidence(definition.origin),
                    )
                )
        for definition, layer, matched in applicability:
            if not matched:
                continue
            if self._diagnostics:
                self._record_partial_declaration_edge(
                    (
                        parent.occurrence_id,
                        "pre-configuration",
                        self._qualified_name(definition.configuration_fn),
                        "pre-configuration-pending",
                        False,
                    )
                )
            existing = self._compiled_pre_configurations.get(definition.id)
            if existing is not None:
                items.append(existing)
                if self._diagnostics:
                    self._partial_declaration_edges = [
                        edge
                        for edge in self._partial_declaration_edges
                        if not (
                            edge[0] == parent.occurrence_id
                            and edge[1] == "pre-configuration"
                            and edge[2] == self._qualified_name(definition.configuration_fn)
                            and edge[3] == "pre-configuration-pending"
                        )
                    ]
                continue
            if layer.owner_token in self._anchored_owner_tokens:
                anchored = self._anchored_pre_configurations.get(definition.id)
                if anchored is None:
                    raise ContainerBuildError(
                        f"Parent-owned pre-configuration {self._qualified_name(definition.configuration_fn)} "
                        "has no frozen parent plan; declare it in the scope builder",
                        code="overlay-pre-configuration",
                        path=self._current_path(definition.configuration_fn),
                    )
                compiled = replace(
                    anchored,
                    component=self._clone_component_tree(anchored.component, parent=None),
                )
                if self._capture_evidence:
                    cast(dict[int, DefinitionOrigin], self.origins)[compiled.component.occurrence_id] = (
                        _origin_evidence(definition.origin)
                    )
                self._compiled_pre_configurations[definition.id] = compiled
                items.append(compiled)
                continue
            if definition.id in self._compiling_pre_configurations:
                if self._diagnostics:
                    self._record_partial_declaration_edge(
                        (
                            parent.occurrence_id,
                            "pre-configuration",
                            self._qualified_name(definition.configuration_fn),
                            "circular-dependency",
                            True,
                        )
                    )
                raise ContainerBuildError(
                    f"Circular pre-configuration trigger for {self._qualified_name(definition.configuration_fn)}",
                    code="circular-dependency",
                    path=self._current_path(definition.configuration_fn),
                )
            try:
                dependencies = legacy._set_up_dependencies(
                    definition.configuration_fn,
                    cast(Any, _arguments_to_dependency_config(definition.arguments)),
                )
                if _analysis_active():
                    _verify_check(_validate_dependency_names, definition.configuration_fn, dependencies)
            except MemoryError:
                raise
            except (TypeError, ValueError, NameError) as error:
                raise ContainerBuildError(
                    f"Pre-configuration {self._qualified_name(definition.configuration_fn)} has an invalid signature: "
                    f"{error}",
                    code="invalid-pre-configuration",
                    path=self._current_path(definition.configuration_fn),
                ) from error
            activator_class = legacy._Registry._get_activator_class(definition.configuration_fn)
            component, _ = self._draft(
                component_id=definition.id,
                service_type=definition.service_types[0],
                implementation=definition.configuration_fn,
                lifespan="singleton",
                name=None,
                tags=(),
                kind=ComponentKind.pre_configuration,
                activation=_callable_activation(definition.configuration_fn),
                parent=None,
                requires_async=_requires_async(activator_class, definition.configuration_fn),
                manages_cleanup=_manages_cleanup(activator_class, definition.configuration_fn),
                origin=definition.origin,
            )
            self._compiling_pre_configurations.add(definition.id)
            self._frames.append(
                _CompilerFrame(
                    label=definition.configuration_fn,
                    lifespan=legacy.Lifespan.singleton,
                    owner_token=layer.owner_token,
                    kind=ComponentKind.pre_configuration,
                    component=component,
                )
            )
            try:
                compiled_dependencies = self._compile_dependencies(dependencies, component)
                self._record_generic_explanation(component, dependencies)
            finally:
                self._frames.pop()
                self._compiling_pre_configurations.remove(definition.id)
            state = layer.pre_configuration_states.setdefault(definition.id, _PreConfigurationState())
            compiled = _CompiledPreConfiguration(
                definition=definition,
                activator_class=activator_class,
                dependencies=compiled_dependencies,
                component=component,
                state=state,
                owner_token=layer.owner_token,
                cleanup_owner=self._cleanup_descriptor(
                    component,
                    declaring_owner_token=layer.owner_token,
                ),
                sync_supported=(
                    not _requires_async(activator_class, definition.configuration_fn)
                    and all(dependency.step.sync_supported for dependency in compiled_dependencies)
                ),
            )
            self._compiled_pre_configurations[definition.id] = compiled
            items.append(compiled)
            if self._diagnostics:
                self._partial_declaration_edges = [
                    edge
                    for edge in self._partial_declaration_edges
                    if not (
                        edge[0] == parent.occurrence_id
                        and edge[1] == "pre-configuration"
                        and edge[2] == self._qualified_name(definition.configuration_fn)
                        and edge[3] == "pre-configuration-pending"
                    )
                ]
        if self._diagnostics:
            explanation = CompilationExplanation(
                subject=f"Pre-configurations for {self._qualified_name(parent.service_type)}",
                path=self._current_path(parent.service_type),
                selected=tuple(decision for decision in decisions if decision.outcome is DecisionOutcome.selected),
                rejected=tuple(decision for decision in decisions if decision.outcome is DecisionOutcome.rejected),
            )
            if decisions:
                if self._diagnostics:
                    cast(list[CompilationExplanation], self.decision_history).append(explanation)
            for item in items:
                if self._diagnostics:
                    cast(dict[int, CompilationExplanation], self.occurrence_explanations)[
                        item.component.occurrence_id
                    ] = explanation
        return tuple(items)

    def _compile_decorators(
        self,
        registration: legacy._Registration,
        layer: _Layer,
        core: Component,
    ) -> tuple[_CompiledDecorator, ...]:
        if self._source_inspection:
            return ()
        # Applicability is deliberately evaluated against the completed,
        # undecorated core subtree before any decorator dependencies are added.
        selected: list[_DecoratorDefinition] = []
        decisions: Sequence[CandidateDecision] = [] if self._capture_evidence else ()
        position_callbacks: dict[str, Callable[[Component, Component], int]] = {}
        definitions = self.blueprint.decorators(core.service_type, self._area)
        if not definitions and not self.blueprint.generated_decorators:
            return ()
        self._subplan_unsafe_epoch += 1
        generated: dict[str, tuple[_GeneratedDecoratorDefinition, _ServiceTarget]] = {}
        area_layers = self.blueprint.layers if self._area is None else (layer,)
        target_registration = self._specialized_registration_sources.get(registration.id, registration)

        def template_fact(candidate: _GeneratedDecoratorDefinition, target: _ServiceTarget | None) -> TemplateDecision:
            selector = candidate.specification.services
            fact = TemplateDecision(
                template_id=candidate.declaration.id,
                source_registration_id=candidate.source.id,
                generated_definition_id=candidate.id,
                target_registration_id=target_registration.id,
                target_occurrence_id=core.occurrence_id if self._diagnostics else 0,
                selector_kind="service-group" if isinstance(selector, ServiceGroup) else "derived-services",
                selector_contract=self._template_label(selector.service_type),
                source_service=self._template_label(candidate.source.service_type),
                source_implementation=(
                    None
                    if candidate.source.implementation_type is None
                    else self._template_label(candidate.source.implementation_type)
                ),
                source_bindings=candidate.source_bindings,
                target_service=self._template_label(core.service_type),
                projected_contract=None if target is None else self._template_label(target.projected_contract),
                target_bindings=(
                    ()
                    if target is None
                    else tuple(
                        (_generic_binding_label(selector.service_type, var), self._template_label(value))
                        for var, value in target.bindings.items()
                    )
                ),
                boundary=self._area,
            )
            return fact

        for candidate in self.blueprint.generated_decorators:
            if candidate.declaration_area != self._area:
                continue
            try:
                target = self._select_service_target(
                    candidate.specification.services, registration, layer, core.service_type
                )
            except ContainerBuildError as error:
                raise ContainerBuildError(
                    f"Template {candidate.declaration.id} source {candidate.source.id} target "
                    f"{target_registration.id} ({self._qualified_name(core.service_type)}): "
                    f"{_safe_error_message(error)}",
                    code=error.code,
                    path=(
                        *self._current_path(core.service_type),
                        candidate.declaration.id,
                        candidate.source.id,
                        target_registration.id,
                    ),
                ) from error
            if target is None:
                if self._capture_evidence:
                    cast(list[CandidateDecision], decisions).append(
                        CandidateDecision(
                            candidate.id,
                            DecisionOutcome.rejected,
                            ("template-target-not-selected",),
                            "The target registration did not satisfy the template's service selector",
                            _origin_evidence(candidate.declaration.origin),
                            template_fact(candidate, None),
                        )
                    )
                continue
            declaration_layer = next(
                (item for item in area_layers if item.owner_token == candidate.declaration_owner_token), None
            )
            if declaration_layer is None:
                continue
            specification = candidate.specification
            position = specification.position
            if callable(position):
                position_callbacks[candidate.id] = cast(Callable[[Component, Component], int], position)
            definition = _DecoratorDefinition(
                candidate.id,
                target.projected_contract,
                specification.decorator_type,
                specification.decorated_arg,
                specification.arguments or {},
                0 if callable(position) else position,
                candidate.order,
                specification.when,
                specification.name,
                tuple(specification.tags),
                candidate.declaration.origin,
            )
            definitions.append((definition, declaration_layer))
            generated[candidate.id] = candidate, target
        # Patches keep their original ordinal, which can collide with a local
        # declaration. Break these ties by insertion into the shared layer
        # sequence, independently of whether the declaration is a template.
        declaration_ranks = {
            id(item): {declaration_id: rank for rank, declaration_id in enumerate(item.decorator_declaration_ids)}
            for item in area_layers
        }
        definition_ranks: dict[str, int] = {}
        for definition, declaration_layer in definitions:
            declaration_id = generated[definition.id][0].declaration.id if definition.id in generated else definition.id
            definition_ranks[definition.id] = declaration_ranks[id(declaration_layer)].get(declaration_id, 0)

        def order_key(definition: _DecoratorDefinition, declaration_layer: _Layer) -> tuple[int, int, int, int, int]:
            return (
                definition.position,
                next(index for index, value in enumerate(area_layers) if value is declaration_layer),
                -definition.order,
                definition_ranks[definition.id],
                -generated[definition.id][0].source_order if definition.id in generated else 0,
            )

        definitions.sort(key=lambda item: order_key(*item))
        target_view = _undecorated_component_view(core) if generated else None
        for decorator_index, (decorator, _) in enumerate(definitions):
            try:
                self._admit_preparation(core.service_type, decorator.origin)
                matched = decorator.when(cast(Component, target_view) if decorator.id in generated else core)
            except MemoryError:
                raise
            except Exception as error:
                subject = f"Decorators for {self._qualified_name(core.service_type)}"
                if self._diagnostics:
                    cast(dict[str, str], self._partial_candidate_labels)[decorator.id] = self._qualified_name(
                        decorator.decorator_type
                    )
                if self._diagnostics:
                    self._record_partial_candidate(
                        (subject, decorator.id, PartialState.failed, "decorator-filter-failed")
                    )
                for pending, _ in definitions[decorator_index + 1 :]:
                    if self._diagnostics:
                        cast(dict[str, str], self._partial_candidate_labels)[pending.id] = self._qualified_name(
                            pending.decorator_type
                        )
                    if self._diagnostics:
                        self._record_partial_candidate((subject, pending.id, PartialState.not_examined, None))
                if self._capture_evidence:
                    cast(list[CandidateDecision], decisions).append(
                        CandidateDecision(
                            decorator.id,
                            DecisionOutcome.rejected,
                            ("decorator-filter-rejected",),
                            f"Decorator filter {_filter_description(decorator.when)} raised {type(error).__name__}",
                            _origin_evidence(decorator.origin),
                            template_fact(*generated[decorator.id]) if decorator.id in generated else None,
                        )
                    )
                if self._diagnostics:
                    cast(list[CompilationExplanation], self.decision_history).append(
                        CompilationExplanation(
                            subject=f"Decorators for {self._qualified_name(core.service_type)}",
                            path=self._current_path(core.service_type),
                            selected=tuple(
                                decision for decision in decisions if decision.outcome is DecisionOutcome.selected
                            ),
                            rejected=tuple(
                                decision for decision in decisions if decision.outcome is DecisionOutcome.rejected
                            ),
                        )
                    )
                if decorator.id in generated:
                    candidate, target = generated[decorator.id]
                    raise ContainerBuildError(
                        f"Template {candidate.declaration.id} source {candidate.source.id} "
                        f"target {target.registration_id} ({self._qualified_name(core.service_type)}) "
                        f"predicate raised {type(error).__name__}",
                        code="decorator-filter-failed",
                        path=(
                            *self._current_path(core.service_type),
                            candidate.declaration.id,
                            candidate.source.id,
                            target.registration_id,
                        ),
                    ) from error
                raise ContainerBuildError(
                    f"Decorator predicate raised {type(error).__name__}",
                    code="decorator-filter-failed",
                    path=self._current_path(core.service_type),
                ) from error
            if self._capture_evidence:
                cast(list[CandidateDecision], decisions).append(
                    CandidateDecision(
                        decorator.id,
                        DecisionOutcome.selected if matched else DecisionOutcome.rejected,
                        ("decorator-filter-matched" if matched else "decorator-filter-rejected",),
                        (
                            f"Decorator filter {_filter_description(decorator.when)} returned "
                            f"{'true' if matched else 'false'}"
                        ),
                        _origin_evidence(decorator.origin),
                        template_fact(*generated[decorator.id]) if decorator.id in generated else None,
                    )
                )
            if matched:
                selected.append(decorator)

        if position_callbacks:
            selected_with_layers = []
            layers_by_id = {definition.id: declaration_layer for definition, declaration_layer in definitions}
            for definition in selected:
                callback = position_callbacks.get(definition.id)
                if callback is not None:
                    candidate, target = generated[definition.id]
                    try:
                        decorated_view = cast(Component, target_view)
                        target_record = cast(_ComponentRecord, decorated_view._record)
                        if self._budget is not None:
                            self._budget.occurrence(
                                self._profile_phase,
                                depth=1,
                                path=self._current_path(core.service_type),
                                origin=definition.origin,
                                compiler=self,
                            )
                        preview_record = replace(
                            target_record,
                            _definition=replace(
                                target_record._definition,
                                implementation=definition.decorator_type,
                                implementation_type=normalize_implementation_type(
                                    definition.decorator_type, core.service_type
                                ),
                                kind=ComponentKind.decorator,
                                activation=_callable_activation(definition.decorator_type),
                                name=definition.name,
                                tags=definition.tags,
                                boundary=definition.origin.boundary,
                            ),
                            id=definition.id,
                            occurrence_id=-1,
                            position=None,
                            dependency_ids=(),
                            decorator_ids=(),
                            decorated_id=core.occurrence_id,
                            pre_configuration_ids=(),
                        )
                        preview_graph = _ComponentGraph()
                        records = cast(dict[int, _ComponentRecord], decorated_view._graph._records)
                        preview_graph._records = {**records, -1: preview_record}
                        preview = Component(preview_graph, -1)
                        self._admit_preparation(core.service_type, definition.origin)
                        position = callback(preview, Component(preview_graph, core.occurrence_id))
                        if self._budget is not None:
                            self._budget.check()
                        if inspect.iscoroutine(position):
                            position.close()
                        if isinstance(position, bool) or not isinstance(position, int):
                            raise TypeError("Decorator template position must return an integer synchronously")
                    except MemoryError:
                        raise
                    except Exception as error:
                        raise ContainerBuildError(
                            f"Template {candidate.declaration.id} source {candidate.source.id} target "
                            f"{target.registration_id} ({self._qualified_name(core.service_type)}) "
                            f"position callback raised {type(error).__name__}",
                            code="decorator-position-failed",
                            path=(
                                *self._current_path(core.service_type),
                                candidate.declaration.id,
                                candidate.source.id,
                                target.registration_id,
                            ),
                        ) from error
                    definition = replace(definition, position=position)
                selected_with_layers.append((definition, layers_by_id[definition.id]))
            selected_with_layers.sort(key=lambda item: order_key(*item))
            selected = [definition for definition, _ in selected_with_layers]

        if self._capture_evidence:
            # Independent policies remain additive. Mark overlap as an observed
            # selection fact so inspection can explain multiple generated layers.
            selected_templates: dict[tuple[str, str], set[str]] = defaultdict(set)
            for decision in decisions:
                fact = decision.template
                if fact is not None and decision.outcome is DecisionOutcome.selected:
                    selected_templates[(fact.source_registration_id, fact.target_registration_id)].add(fact.template_id)
            decisions = [
                replace(decision, reason_codes=(*decision.reason_codes, "template-policy-overlap"))
                if decision.template is not None
                and decision.outcome is DecisionOutcome.selected
                and len(
                    selected_templates[
                        (decision.template.source_registration_id, decision.template.target_registration_id)
                    ]
                )
                > 1
                else decision
                for decision in decisions
            ]

        items: list[_CompiledDecorator] = []
        decorated: Component = core
        for definition in selected:
            analysis_path = ()
            if self._capture_evidence:
                analysis_path = self._current_path(core.service_type)
                if definition.id in generated:
                    policy, target = generated[definition.id]
                    analysis_path = (*analysis_path, policy.declaration.id, policy.source.id, target.registration_id)
            try:
                decorator = (
                    _materialize_generated_decorator(definition, path=analysis_path)
                    if definition.id in generated
                    else _materialize_decorator(
                        definition, core.service_type, core.implementation_type, path=analysis_path
                    )
                )
            except ContainerBuildError as error:
                if self._diagnostics:
                    self._record_partial_declaration_edge(
                        (
                            core.occurrence_id,
                            "decorator",
                            self._qualified_name(definition.decorator_type),
                            "invalid-decorator",
                            False,
                        )
                    )
                raise ContainerBuildError(
                    f"Template {generated[definition.id][0].declaration.id} source "
                    f"{generated[definition.id][0].source.id} target "
                    f"{generated[definition.id][1].registration_id} ({self._qualified_name(core.service_type)}): "
                    f"{error}"
                    if definition.id in generated
                    else str(error),
                    code="invalid-decorator",
                    path=(
                        *self._current_path(core.service_type),
                        *(
                            (
                                generated[definition.id][0].declaration.id,
                                generated[definition.id][0].source.id,
                                generated[definition.id][1].registration_id,
                            )
                            if definition.id in generated
                            else ()
                        ),
                    ),
                ) from error
            component, draft = self._draft(
                component_id=definition.id,
                service_type=core.service_type,
                implementation=decorator.implementation,
                lifespan=_component_lifespan(registration.lifespan),
                name=definition.name,
                tags=definition.tags,
                kind=ComponentKind.decorator,
                activation=_callable_activation(decorator.implementation),
                parent=core.parent,
                requires_async=_requires_async(decorator.activator_class, decorator.implementation),
                manages_cleanup=_manages_cleanup(decorator.activator_class, decorator.implementation),
                position=definition.position,
                origin=definition.origin,
            )
            draft.decorated_id = decorated.occurrence_id
            if draft.cleanup_owner is RuntimeOwnerKind.none and decorated.cleanup_owner is not RuntimeOwnerKind.none:
                draft.cleanup_owner = decorated.cleanup_owner
                draft.owner_id = decorated.owner_occurrence_id
                draft.ownership_reason = "The decorator inherits the effective cleanup owner of the decorated pipeline"
            owner_token = self._frames[-1].owner_token
            self._frames.append(
                _CompilerFrame(
                    label=decorator.implementation,
                    lifespan=registration.lifespan,
                    owner_token=owner_token,
                    kind=ComponentKind.decorator,
                    component=component,
                )
            )
            try:
                dependencies = self._compile_dependencies(decorator.dependencies, component)
                self._record_generic_explanation(component, decorator.dependencies)
            except ContainerBuildError as error:
                if definition.id not in generated:
                    raise
                candidate, target = generated[definition.id]
                raise ContainerBuildError(
                    f"Template {candidate.declaration.id} source {candidate.source.id} target "
                    f"{target.registration_id} ({self._qualified_name(core.service_type)}): {error}",
                    code=error.code,
                    path=(*error.path, candidate.declaration.id, candidate.source.id, target.registration_id),
                ) from error
            finally:
                self._frames.pop()
            items.append(
                _CompiledDecorator(
                    decorator,
                    dependencies,
                    component,
                    self._cleanup_descriptor(
                        component,
                        declaring_owner_token=owner_token,
                    ),
                    not _requires_async(decorator.activator_class, decorator.implementation)
                    and all(dependency.step.sync_supported for dependency in dependencies),
                )
            )
            decorated = component
        if self._capture_evidence and (decisions or self._diagnostics):
            explanation = CompilationExplanation(
                subject=f"Decorators for {self._qualified_name(core.service_type)}",
                path=self._current_path(core.service_type) if self._diagnostics else (),
                selected=tuple(decision for decision in decisions if decision.outcome is DecisionOutcome.selected),
                rejected=tuple(decision for decision in decisions if decision.outcome is DecisionOutcome.rejected),
            )
            if decisions:
                if self._diagnostics:
                    cast(list[CompilationExplanation], self.decision_history).append(explanation)
                cast(dict[int, _DecoratorExplanation], self.decorator_explanations)[core.occurrence_id] = explanation
            for item in items:
                if self._diagnostics:
                    cast(dict[int, CompilationExplanation], self.occurrence_explanations)[
                        item.component.occurrence_id
                    ] = explanation
        return tuple(items)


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


def _collection_request(service_type: Any) -> tuple[type, Any] | None:
    if isinstance(service_type, type):
        return None
    origin = get_origin(service_type)
    collection_type = legacy.Dependency.GENERIC_COLLECTION_MAPPINGS.get(origin)
    arguments = get_args(service_type)
    if collection_type is None or not arguments:
        return None
    return collection_type, arguments[0]


def _provider_selection_component(component: Component) -> Component:
    """Expose the frozen target to filters, not the synthetic provider handle."""

    if component.kind not in (ComponentKind.provider, ComponentKind.managed_provider) or not component.dependencies:
        return component
    target = component.dependencies[0]
    return target if target.kind is not ComponentKind.collection else component


def _iter_registration_steps(step: _Step) -> Iterable[_RegistrationStep]:
    if isinstance(step, _ObservedCallSiteStep):
        yield from _iter_registration_steps(step.target)
        return
    if isinstance(step, _PerCallStep):
        yield from _iter_registration_steps(step.target)
        return
    if isinstance(step, _RegistrationStep):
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
    if isinstance(step, _CollectionStep):
        for member in step.members:
            yield from _iter_registration_steps(member)
        return
    if isinstance(step, _ProviderStep):
        yield from _iter_registration_steps(step.target)


def _anchored_singletons(
    plan: _ExecutionPlan,
) -> dict[tuple[str, tuple[Any, ...]], _RegistrationStep]:
    anchored: dict[tuple[str, tuple[Any, ...]], _RegistrationStep] = {}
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
                    (step.registration.id, _runtime_type_key(step.source_service_type)),
                    step,
                )
    return anchored


def _anchored_pre_configurations(plan: _ExecutionPlan) -> dict[str, _CompiledPreConfiguration]:
    anchored: dict[str, _CompiledPreConfiguration] = {}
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
        registration_key = (component.id, _runtime_type_key(component.service_type))
        if registration_key in selected:
            continue
        implementation = component.implementation
        if constructor_type(implementation) is None:
            if component.activation is ComponentActivation.instance:
                implementation = component.implementation_type
            else:
                try:
                    implementation = _factory_result_annotation(implementation)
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


def _valid_build_issue(issue: Any) -> bool:
    return (
        isinstance(issue, BuildIssue)
        and isinstance(issue.code, str)
        and bool(issue.code.strip())
        and isinstance(issue.severity, IssueSeverity)
        and isinstance(issue.message, str)
        and bool(issue.message.strip())
        and (issue.root is None or (isinstance(issue.root, str) and bool(issue.root.strip())))
        and isinstance(issue.path, tuple)
        and all(isinstance(item, str) and bool(item.strip()) for item in issue.path)
    )


def _located_rule_issue(issue: BuildIssue, context: ValidationContext, origin: _Origin) -> BuildIssue:
    # Capture exact occurrence provenance while the callback's graph is valid.
    # Unlocated findings identify the rule declaration instead of guessing a root.
    occurrence_origin = (
        context.graph._occurrence_origins.get(issue._occurrence_path[-1])
        if issue._occurrence_path and issue._graph_identity is context.graph._inspection_lifetime
        else None
    )
    selected_origin = occurrence_origin or origin
    return replace(issue, _origin=_origin_evidence(selected_origin))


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


def _reduce_run_failure(error: ContainerBuildError, lifetime: _InspectionLifetime) -> ContainerBuildError:
    """Keep captured failure facts, releasing rich reporting ownership in the chain.

    Tracebacks and caller-owned builders/snapshots keep their ordinary Python
    lifetimes; do not erase debugging frames or introspect application values.
    """
    if error._inspection_lifetime is not lifetime:
        # A callback can raise a saved analysis failure. The run boundary owns
        # this wrapper, never that caller-owned error or its analysis graph.
        error = ContainerBuildError(
            _safe_error_message(error),
            report=error.report,
            code=error.code,
            path=error.path,
            evidence=error.evidence,
            entry_points=error.entry_points,
            issue_boundaries=error.issue_boundaries,
        )
    pending: list[BaseException] = [error]
    seen: set[int] = set()
    while pending:
        current = pending.pop()
        if id(current) in seen:
            continue
        seen.add(id(current))
        pending.extend(item for item in (current.__cause__, current.__context__) if item is not None)
        if not isinstance(current, ContainerBuildError) or current._inspection_lifetime is not lifetime:
            continue
        report = current.report or VerificationReport(
            (
                BuildIssue(
                    current.code or "compile-error",
                    IssueSeverity.error,
                    _safe_error_message(current),
                    root=current.path[0] if current.path else None,
                    path=current.path,
                ),
            )
        )
        current.evidence = tuple(
            current.evidence[index]
            if index < len(current.evidence) and current.evidence[index] is not None
            else _issue_failure_evidence(issue)
            for index, issue in enumerate(report.issues)
        )
        current.compiled_graph = None
        current.explanations = ()
        current.partial_graph = None
        current.diagnostics_enabled = False
        current._census_definitions = ()
        current._census_ids = types.MappingProxyType({})
        current._census_sources = types.MappingProxyType({})
        current._census_attempts = ()
        current.report = replace(report, _graph=None, _explanations=(), _evidence=current.evidence)
        if report.errors:
            current.code = current.code or report.errors[0].code
            current.path = current.path or report.errors[0].path
    return error


def _run_validation_rules(
    graph: CompiledGraph,
    definitions: Iterable[_ValidationRuleDefinition],
    profile: CompilationProfiler | None = None,
    *,
    budget_state: _BudgetState | None = None,
) -> tuple[BuildIssue, ...]:
    state = _ANALYSIS_STATE.get()
    if state is None:
        raise RuntimeError("Validation rules require an active analysis")
    issues: list[BuildIssue] = []
    contexts: dict[str | None, ValidationContext] = {}
    for index, definition in enumerate(definitions):
        boundary = definition.origin.boundary
        outcome = "completed"
        rule_issues: list[BuildIssue] = []
        try:
            if budget_state is not None:
                budget_state.admit("preparation_operations", "analysis rules", origin=definition.origin)
            context = contexts.get(boundary)
            if context is None:
                visible_graph = graph
                if boundary is not None:
                    visible_graph = replace(
                        graph,
                        roots=tuple(root for root in graph.roots if root.area == boundary),
                        entrypoints=tuple(root for root in graph.entrypoints if root.area == boundary),
                        _manifest_cache={},
                        _ownership_report_cache=[],
                        _occurrence_paths_cache={},
                        _component_membership_cache=[],
                        _analysis_index_cache=None,
                    )
                context = ValidationContext(visible_graph, boundary=boundary)
                contexts[boundary] = context
            if profile is not None:
                profile.count("analysis validation rule calls")
            result = definition.rule(context)
            if inspect.isawaitable(result) or inspect.isasyncgen(result):
                if inspect.iscoroutine(result):
                    result.close()
                raise TypeError("Validation rules must return a synchronous iterable")
            iterator = iter(result)
            while True:
                if budget_state is not None:
                    budget_state.admit("preparation_operations", "analysis rules", origin=definition.origin)
                try:
                    issue = next(iterator)
                except StopIteration:
                    break
                if not _valid_build_issue(issue):
                    raise TypeError("Validation rule yielded a malformed BuildIssue")
                rule_issues.append(_located_rule_issue(issue, context, definition.origin))
        except _BudgetStop:
            outcome = "interrupted"
            raise
        except MemoryError:
            raise
        except Exception as error:
            outcome = "failed"
            rule_issues.append(
                BuildIssue(
                    "validation-rule-error",
                    IssueSeverity.error,
                    f"Validation rule {qualified_name(definition.rule)} failed: {type(error).__name__}",
                    _origin=None if definition.origin is None else _origin_evidence(definition.origin),
                )
            )
        finally:
            issues.extend(rule_issues)
            state.issues.extend(rule_issues)
            state.rule_outcomes.append(
                VerificationRuleOutcome(
                    f"rule:{index + 1}",
                    qualified_name(definition.rule),
                    definition.origin.layer,
                    boundary,
                    boundary,
                    outcome,
                    tuple(rule_issues),
                )
            )
    return tuple(issues)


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


def _error_report(
    blueprint: _Blueprint,
    original: BaseException,
    *,
    build_args: Mapping[str, Any] = _EMPTY_BUILD_ARGS,
    anchored_singleton_steps: dict[tuple[str, tuple[Any, ...]], _RegistrationStep] | None = None,
    anchored_pre_configuration_steps: dict[str, _CompiledPreConfiguration] | None = None,
    anchored_owner_tokens: frozenset[str] = frozenset(),
    inherited_graph_sidecars: Mapping[_ComponentGraph, _GraphExplanationSidecars] = types.MappingProxyType({}),
    profile: CompilationProfiler | None = None,
    budget_state: _BudgetState | None = None,
    clean_orphans: bool = True,
    diagnostics: bool = False,
    explain_metadata: bool = True,
    provider_roots: tuple[Any, ...] | None = None,
) -> tuple[
    VerificationReport,
    tuple[CompilationAttempt, ...],
    tuple[int, int],
    tuple[FailureEvidence | None, ...],
    tuple[str | None, ...] | None,
]:
    issues: list[BuildIssue] = []
    evidence: list[FailureEvidence | None] = []
    issue_boundaries: list[str | None] = []
    attempts: list[CompilationAttempt] = []
    seen: set[tuple[str | None, tuple[Any, ...], str, tuple[str, ...]]] = set()
    checked = 0
    compiled_count = 0
    attempt_limit = 100
    evidence_limit = 500
    total_attempts = 0
    areas = (
        (None, blueprint.root_service_types()),
        *((boundary.name, blueprint.service_types(boundary.name)) for boundary in blueprint.boundaries),
    )
    for area, service_types in areas:
        for service_type in service_types:
            if getattr(service_type, "__parameters__", ()):
                continue
            if budget_state is not None:
                try:
                    budget_state.admit(
                        "diagnostic_attempts", "diagnostic root retries", path=(safe_definition(service_type),)
                    )
                except _BudgetStop as stop:
                    stop.original = original
                    stop.issues, stop.evidence, stop.attempts = issues, evidence, attempts
                    stop.total_roots = sum(
                        not bool(getattr(key, "__parameters__", ())) for _, keys in areas for key in keys
                    )
                    raise
            checked += 1
            total_attempts += 1
            compiler = _Compiler(
                blueprint,
                build_args=build_args,
                anchored_singletons=anchored_singleton_steps,
                anchored_pre_configurations=anchored_pre_configuration_steps,
                anchored_owner_tokens=anchored_owner_tokens,
                inherited_graph_sidecars=inherited_graph_sidecars,
                diagnostics=diagnostics,
                explain_metadata=explain_metadata,
                provider_roots=provider_roots,
                budget_state=budget_state,
                profile=profile,
                profile_phase="diagnostic root retries",
                profile_attempt=f"retry:{total_attempts}",
            )
            try:
                if profile is None:
                    compiler.compile((service_type,), area=area, include_boundaries=False, clean_orphans=clean_orphans)
                else:
                    profile.count("diagnostic root attempts")
                    profile.call(
                        "diagnostic root retries",
                        "diagnostic root",
                        compiler.compile,
                        (service_type,),
                        area=area,
                        include_boundaries=False,
                        clean_orphans=clean_orphans,
                        attempt=f"retry:{total_attempts}",
                        definition=safe_definition(service_type),
                    )
                compiled_count += 1
                if len(attempts) < attempt_limit:
                    attempts.append(compiler.partial_success_attempt(root=qualified_name(service_type)))
            except _BudgetStop as stop:
                stop.original = original
                stop.issues, stop.evidence = issues, evidence
                if len(attempts) < attempt_limit:
                    attempts.append(
                        compiler.partial_attempt(
                            ContainerBuildError(
                                "Compilation allowance exhausted", code="compilation-budget-exceeded", path=stop.path
                            ),
                            root=qualified_name(service_type),
                        )
                    )
                stop.attempts = attempts
                stop.total_roots = sum(
                    not bool(getattr(key, "__parameters__", ())) for _, keys in areas for key in keys
                )
                raise
            except MemoryError:
                raise
            except Exception as error:
                if not isinstance(error, ContainerBuildError) and not getattr(compiler, "_callback_failure_path", ()):
                    raise
                root = qualified_name(service_type)
                if len(attempts) < attempt_limit:
                    attempts.append(compiler.partial_attempt(error, root=root))
                code = _build_error_code(error)
                path = error.path if isinstance(error, ContainerBuildError) and error.path else (root,)
                key = (area, _runtime_type_key(service_type), code, path)
                if key in seen:
                    continue
                seen.add(key)
                issues.append(
                    BuildIssue(
                        code=code,
                        severity=IssueSeverity.error,
                        message=_safe_error_message(error),
                        root=root,
                        path=path,
                    )
                )
                issue_boundaries.append(area)
                fact = error.evidence[0] if isinstance(error, ContainerBuildError) and error.evidence else None
                evidence.append(
                    None
                    if fact is None or len(evidence) >= evidence_limit
                    else replace(fact, attempt_ref=f"attempt:{total_attempts + 1}")
                )
    if not issues:
        original_path = original.path if isinstance(original, ContainerBuildError) else ()
        issues.append(
            BuildIssue(
                code=_build_error_code(original),
                severity=IssueSeverity.error,
                message=_safe_error_message(original),
                root=original_path[0] if original_path else None,
                path=original_path,
            )
        )
        fact = original.evidence[0] if isinstance(original, ContainerBuildError) and original.evidence else None
        evidence.append(None if fact is None else replace(fact, attempt_ref="attempt:1"))
    return (
        VerificationReport(
            tuple(issues),
            checked_roots=checked,
            requested_roots=checked,
            compiled_roots=compiled_count,
            failed_roots=checked - compiled_count,
        ),
        tuple(attempts),
        (total_attempts, total_attempts - len(attempts)),
        tuple(evidence),
        tuple(issue_boundaries) if issue_boundaries else None,
    )


def _recorded_root_selection(
    plan: _PlanSet,
    service_type: Any,
    filter: ComponentFilter,
    *,
    collection: bool,
    records: tuple[_CandidateRecord, ...] | None = None,
) -> tuple[CompilationExplanation | None, tuple[_CandidateRecord, ...]]:
    records = plan.root_candidates.get(service_type, ()) if records is None else records
    if not plan.diagnostics:
        # Keep callback order/count and provider target selection exactly as in
        # diagnostic capture, but do not allocate presentation-only decisions.
        matches = tuple(
            record for record in records if record.eligible and filter(_provider_selection_component(record.component))
        )
        if any("selected-fallback" not in record.decision.reason_codes for record in matches):
            matches = tuple(record for record in matches if "selected-fallback" not in record.decision.reason_codes)
        return None, matches
    selected_records: list[_CandidateRecord] = []
    selected: list[CandidateDecision] = []
    rejected: list[CandidateDecision] = []
    description = _filter_description(filter)
    default_selection = filter is default_component_filter or description.endswith("default_component_filter")
    for record in records:
        if not record.eligible:
            rejected.append(record.decision)
            continue
        matched = filter(_provider_selection_component(record.component))
        if matched:
            selected_records.append(record)
            code = (
                "included-collection"
                if collection
                else ("selected-default" if default_selection else "selected-explicit-filter")
            )
            extra_codes = tuple(code for code in record.decision.reason_codes if code != "registration-eligible")
            selected.append(
                CandidateDecision(
                    record.component.id,
                    DecisionOutcome.included if collection else DecisionOutcome.selected,
                    (code, *extra_codes),
                    f"The entry-point filter {description} returned true",
                    _origin_evidence(record.decision.origin),
                )
            )
        else:
            rejected.append(
                CandidateDecision(
                    record.component.id,
                    DecisionOutcome.rejected,
                    ("rejected-name" if default_selection else "rejected-filter",),
                    f"The entry-point filter {description} returned false",
                    _origin_evidence(record.decision.origin),
                )
            )
    if any("selected-fallback" not in record.decision.reason_codes for record in selected_records):
        ordinary_records = []
        ordinary_decisions = []
        for record, decision in zip(selected_records, selected, strict=True):
            if "selected-fallback" in record.decision.reason_codes:
                rejected.append(
                    replace(
                        decision,
                        outcome=DecisionOutcome.rejected,
                        reason_codes=("fallback-not-needed",),
                        reason="An ordinary registration satisfies the request",
                    )
                )
            else:
                ordinary_records.append(record)
                ordinary_decisions.append(decision)
        selected_records, selected = ordinary_records, ordinary_decisions
    return (
        CompilationExplanation(
            subject=qualified_name(service_type),
            path=(qualified_name(service_type),),
            selected=tuple(selected),
            rejected=tuple(rejected),
        ),
        tuple(selected_records),
    )


def _unreachable_component_issues(graph: CompiledGraph) -> tuple[BuildIssue, ...]:
    """Inspect frozen reachability without replaying composition or activation."""
    issues: list[BuildIssue] = []
    if graph.entrypoints:
        reachable_ids = {
            component.id
            for root in graph.entrypoints
            for component in _component_tree(root.component)
            if component.kind is ComponentKind.registration
        }
        reported: set[str] = set()
        for root in graph.roots:
            component = root.component
            if component.kind is not ComponentKind.registration:
                continue
            if component.id in reachable_ids or component.id in reported:
                continue
            reported.add(component.id)
            issues.append(
                BuildIssue(
                    code="unreachable-component",
                    severity=IssueSeverity.warning,
                    message=(
                        f"{qualified_name(component.service_type)} -> "
                        f"{qualified_name(component.implementation_type)} is not reachable from a marked entry point"
                    ),
                    root=qualified_name(root.requested_type),
                )
            )

    return tuple(issues)


def _analysis_root_selection(plan, service_type, selection_filter, *, origin, collection, records=None):
    failed = False

    @wraps(selection_filter)
    def checked(component):
        nonlocal failed
        if failed:
            return False
        try:
            value = selection_filter(component)
            if inspect.isawaitable(value) or inspect.isasyncgen(value):
                if inspect.iscoroutine(value):
                    value.close()
                raise TypeError("Entry-point filters must be synchronous")
            return bool(value)
        except MemoryError:
            raise
        except Exception as error:
            failed = True
            label = qualified_name(service_type)
            state = cast(_AnalysisState, _ANALYSIS_STATE.get())
            state.failed_checks.append(f"Entry-point selection unavailable for {label}")
            _analysis_issue(
                ContainerBuildError(
                    f"Entry-point filter failed: {type(error).__name__}",
                    code="entrypoint-filter-error",
                    path=(label,),
                ),
                origin=origin,
            )
            return False

    explanation, selected = _recorded_root_selection(
        plan,
        service_type,
        checked,
        collection=collection,
        records=records,
    )
    return (None, None) if failed else (explanation, selected)


def _finalize_plan(
    plan: _PlanSet,
    profile: CompilationProfiler | None = None,
    budget_state: _BudgetState | None = None,
    *,
    check_unreachable: bool = True,
    inspection_lifetime: _InspectionLifetime | None = None,
) -> _PlanSet:
    all_roots = _graph_roots(plan)
    entrypoints: list[GraphRoot] = []
    issues: list[BuildIssue] = list(plan.compiler_issues)
    if budget_state is not None:
        # Share the live captured list so a later callback refusal preserves prior findings.
        budget_state.preparation_findings.extend(budget_state.findings)
        budget_state.findings = issues
    known_root_selections: dict[tuple[str | None, Any, int], CompilationExplanation] = {}
    census_root_selections: list[tuple[str | None, CompilationExplanation]] = []

    for request in plan.blueprint.entrypoints:
        selection_filter = (
            request.filter
            if budget_state is None
            else _budget_callback(
                request.filter,
                budget_state,
                "final validation",
                request.origin,
                path=(safe_definition(request.service_type),),
            )
        )
        collection = _collection_request(request.service_type)
        if collection is not None:
            _, element_type = collection
            explanation, selected_records = _analysis_root_selection(
                plan,
                element_type,
                selection_filter,
                origin=request.origin,
                collection=True,
            )
            if selected_records is None:
                continue
            if explanation is not None:
                known_root_selections[(None, element_type, id(request.filter))] = explanation
                census_root_selections.append((None, explanation))
            matches = [GraphRoot(request.service_type, record.component, None) for record in selected_records]
            if not matches:
                root_name = qualified_name(request.service_type)
                issues.append(
                    BuildIssue(
                        code="missing-entrypoint",
                        severity=IssueSeverity.error,
                        message=f"Marked entry point {root_name} has no matching compiled root",
                        root=root_name,
                        path=(root_name,),
                        _origin=None if request.origin is None else _origin_evidence(request.origin),
                    )
                )
                continue
            entrypoints.extend(matches)
            continue

        explanation, selected_records = _analysis_root_selection(
            plan,
            request.service_type,
            selection_filter,
            origin=request.origin,
            collection=False,
        )
        if selected_records is None:
            continue
        if explanation is not None:
            known_root_selections[(None, request.service_type, id(request.filter))] = explanation
            census_root_selections.append((None, explanation))
        matches = [GraphRoot(request.service_type, record.component, None) for record in selected_records]
        root_name = qualified_name(request.service_type)
        if not matches:
            issues.append(
                BuildIssue(
                    code="missing-entrypoint",
                    severity=IssueSeverity.error,
                    message=f"Marked entry point {root_name} has no matching compiled root",
                    root=root_name,
                    path=(root_name,),
                    _origin=None if request.origin is None else _origin_evidence(request.origin),
                )
            )
            continue
        provider = _provider_request(request.service_type)
        if len(matches) > 1:
            issues.append(
                BuildIssue(
                    code=("provider-ambiguous-component" if provider is not None else "ambiguous-selection"),
                    severity=(IssueSeverity.error if provider is not None else IssueSeverity.warning),
                    message=(
                        f"Marked provider entry point {root_name} matches {len(matches)} targets"
                        if provider is not None
                        else f"Marked entry point {root_name} matches {len(matches)} roots; the first is selected"
                    ),
                    root=root_name,
                    path=(root_name,),
                    _origin=None if request.origin is None else _origin_evidence(request.origin),
                )
            )
        if provider is not None and provider[0] == "sync":
            selected_id = matches[0].component.id
            selected_plan = next(
                candidate for candidate in plan.roots[request.service_type] if candidate.component.id == selected_id
            )
            if isinstance(selected_plan.step, _ProviderStep) and (
                not selected_plan.step.target.sync_supported
                or (
                    isinstance(selected_plan.step, _ManagedProviderStep)
                    and not selected_plan.step.cleanup_sync_supported
                )
            ):
                issues.append(
                    BuildIssue(
                        code=(
                            "managed-provider-requires-async"
                            if _is_managed_provider(request.service_type)
                            else "provider-requires-async"
                        ),
                        severity=IssueSeverity.error,
                        message=(
                            f"Managed provider entry point {root_name} requires asynchronous activation or "
                            "acquisition-owned cleanup; use AsyncManagedProvider"
                            if _is_managed_provider(request.service_type)
                            else f"Synchronous provider entry point {root_name} targets a component that "
                            "requires asynchronous resolution"
                        ),
                        root=root_name,
                        path=(root_name, qualified_name(provider[1])),
                        _origin=None if request.origin is None else _origin_evidence(request.origin),
                    )
                )
        entrypoints.append(matches[0])

    for boundary in plan.blueprint.boundaries:
        exposed_ids = {
            target.registration_id for target in boundary.resolved_exposes if target.registration_id is not None
        }
        area_records = plan.area_root_candidates.get(boundary.name, {})
        for request in boundary.layer.entrypoints:
            selection_filter = (
                request.filter
                if budget_state is None
                else _budget_callback(
                    request.filter,
                    budget_state,
                    "final validation",
                    request.origin,
                    path=(safe_definition(request.service_type),),
                )
            )
            collection = _collection_request(request.service_type)
            candidate_type = request.service_type if collection is None else collection[1]
            explanation, selected_records = _analysis_root_selection(
                plan,
                candidate_type,
                selection_filter,
                origin=request.origin,
                collection=collection is not None,
                records=area_records.get(candidate_type, ()),
            )
            if selected_records is None:
                continue
            if explanation is not None:
                known_root_selections[(boundary.name, candidate_type, id(request.filter))] = explanation
                census_root_selections.append((boundary.name, explanation))
            selected_local = tuple(record for record in selected_records if record.component.boundary == boundary.name)
            if len(selected_local) != len(selected_records):
                issues.append(
                    BuildIssue(
                        code="boundary-entrypoint-not-local",
                        severity=IssueSeverity.error,
                        message=(
                            f"Boundary {boundary.name!r} entry point {qualified_name(request.service_type)} "
                            "selects a component admitted through Use"
                        ),
                        root=qualified_name(request.service_type),
                        path=(boundary.name, qualified_name(request.service_type)),
                        _origin=None if request.origin is None else _origin_evidence(request.origin),
                    )
                )
                continue
            if not selected_local:
                issues.append(
                    BuildIssue(
                        code="boundary-entrypoint-not-local",
                        severity=IssueSeverity.error,
                        message=(
                            f"Boundary {boundary.name!r} entry point {qualified_name(request.service_type)} "
                            "does not select one local component"
                        ),
                        root=qualified_name(request.service_type),
                        path=(boundary.name, qualified_name(request.service_type)),
                        _origin=None if request.origin is None else _origin_evidence(request.origin),
                    )
                )
                continue
            if any(record.component.id not in exposed_ids for record in selected_local):
                issues.append(
                    BuildIssue(
                        code="boundary-entrypoint-not-exposed",
                        severity=IssueSeverity.error,
                        message=(
                            f"Boundary {boundary.name!r} entry point {qualified_name(request.service_type)} "
                            "must also be declared with Expose"
                        ),
                        root=qualified_name(request.service_type),
                        path=(boundary.name, qualified_name(request.service_type)),
                        _origin=None if request.origin is None else _origin_evidence(request.origin),
                    )
                )
                continue
            if collection is None and len(selected_local) > 1:
                issues.append(
                    BuildIssue(
                        code="ambiguous-selection",
                        severity=IssueSeverity.warning,
                        message=(
                            f"Boundary {boundary.name!r} entry point {qualified_name(request.service_type)} "
                            f"matches {len(selected_local)} local components; the first is selected"
                        ),
                        root=qualified_name(request.service_type),
                        path=(boundary.name, qualified_name(request.service_type)),
                        _origin=None if request.origin is None else _origin_evidence(request.origin),
                    )
                )
                selected_local = selected_local[:1]
            entrypoints.extend(
                GraphRoot(request.service_type, record.component, boundary.name, resolvable=False)
                for record in selected_local
            )

    boundary_contracts = tuple(
        {
            "name": boundary.name,
            "exposures": [
                {
                    "service": qualified_name(target.service_type),
                    "name": target.name,
                    "tags": [{"name": tag.name, "value": tag.value} for tag in sorted(target.tags, key=_tag_sort_key)],
                    "source_service": qualified_name(target.source_service_type),
                    "source_name": target.source_name,
                    "source_tags": [
                        {"name": tag.name, "value": tag.value} for tag in sorted(target.source_tags, key=_tag_sort_key)
                    ],
                }
                for target in sorted(
                    boundary.resolved_exposes,
                    key=lambda item: (qualified_name(item.service_type), item.name or ""),
                )
            ],
            "uses": [
                {
                    "source": target.source or "root",
                    "service": qualified_name(target.service_type),
                    "name": target.name,
                    "tags": [{"name": tag.name, "value": tag.value} for tag in sorted(target.tags, key=_tag_sort_key)],
                    "scope_slot": target.slot,
                }
                for target in sorted(
                    boundary.resolved_uses,
                    key=lambda item: (item.source or "", qualified_name(item.service_type), item.name or ""),
                )
            ],
        }
        for boundary in sorted(plan.blueprint.boundaries, key=lambda item: item.name)
    )
    compiled_graph = CompiledGraph(
        roots=all_roots,
        _inspection_lifetime=inspection_lifetime or _InspectionLifetime(),
        diagnostics_enabled=plan.diagnostics,
        _occurrence_origins=plan.occurrence_origins,
        _fallback_ids=plan.fallback_ids,
        build_args=plan.build_args,
        entrypoints=tuple(entrypoints),
        boundaries=boundary_contracts,
        _root_candidates=plan.root_candidates,
        _known_root_selections=types.MappingProxyType(known_root_selections),
        _census_root_selections=tuple(census_root_selections),
        _occurrence_explanations=plan.occurrence_explanations,
        _decorator_explanations=plan.decorator_explanations,
        _parameter_explanations=plan.parameter_explanations,
        _generic_explanations=plan.generic_explanations,
        _occurrence_layers=plan.occurrence_layers,
        _template_source_decisions=tuple(
            TemplateSourceDecision(
                template_id=item.template_id,
                source_registration_id=item.source.id,
                source_service=qualified_name(item.source.service_type),
                source_implementation=(
                    None if item.source.implementation_type is None else qualified_name(item.source.implementation_type)
                ),
                source_bindings=item.source_bindings,
                filter_description=item.source_filter_description,
                selected=item.selected,
                generated_definition_id=item.generated_id,
                declaration_boundary=item.declaration_area,
                source_boundary=item.source_area,
                origin=_origin_evidence(item.origin),
            )
            for item in plan.blueprint.template_selections
        ),
        _census_definitions=plan.census_definitions,
        _census_sources=plan.census_sources,
        _census_ids=plan.census_ids,
    )
    # Retain only the position needed to recover eager finding order after
    # deferred validation, including duplicate findings emitted by build rules.
    unreachable_issue_offset = len(_distinct_analysis_issues(issues))
    if check_unreachable:
        issues.extend(_unreachable_component_issues(compiled_graph))
    built_in_issues = _distinct_analysis_issues(issues)
    state = cast(_AnalysisState, _ANALYSIS_STATE.get())
    state.graph = compiled_graph
    deduplicated = _distinct_analysis_issues((*state.issues, *built_in_issues), state.evidence)
    report = VerificationReport(
        deduplicated,
        checked_roots=len(all_roots),
        _graph=compiled_graph,
        _evidence=tuple(
            state.evidence.get(id(issue), _issue_failure_evidence(issue) if issue._origin is not None else None)
            for issue in deduplicated
        ),
    )
    return replace(
        plan,
        compiled_graph=compiled_graph,
        build_report=report,
        unreachable_checked=check_unreachable,
        unreachable_issue_offset=unreachable_issue_offset,
    )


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
        annotation = _factory_result_annotation(registration.implementation)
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
                labels[_generic_binding_label(origin, variable)] = qualified_name(value)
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
    builder = _GeneratedRegistrationBuilder(definition.origin)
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
    graph = _ComponentGraph()
    implementation_type = (
        constructor_type(source.implementation_type) if source.implementation_type is not None else None
    ) or normalize_implementation_type(registration.implementation, registration.service_type)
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
        compiler = _Compiler(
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
    definitions = _registration_template_definitions(blueprint)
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
    source_blueprint = _prepare_boundary_visibility(
        _normalize_blueprint_aliases(source_blueprint),
        build_args=inputs.get("build_args", _EMPTY_BUILD_ARGS),
        compilation_inputs=inputs,
        defer_missing=True,
    )
    definitions = _registration_template_definitions(source_blueprint)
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
                                source_filter_description=_filter_description(definition.source_filter),
                                source_bindings=_source_binding_labels(source),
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
    for definition, _, area in _registration_template_definitions(blueprint):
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
            _analysis_issue(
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
        for definition, declaration_layer, area in _template_definitions(blueprint):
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
                    source_compiler = _Compiler(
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
                    source_bindings = _source_binding_labels(source) if diagnostics or explain_metadata else ()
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
                                source_filter_description=_filter_description(definition.source_filter),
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
                        f"Source filter {_filter_description(definition.source_filter)} raised {type(error).__name__}"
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
        checked = _prepare_boundary_visibility(
            expanded_normalized, build_args=build_args, compilation_inputs=compilation_inputs
        )
    except ContainerBuildError as error:
        _analysis_issue(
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
        _analysis_issue(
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
                    key = normalize_type_alias(key)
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


def _retry_outcomes_differ(primary: CompilationAttempt, retries: tuple[CompilationAttempt, ...]) -> bool:
    if primary.root is None:
        return False
    return any(
        (attempt.boundary, attempt.root) == (primary.boundary, primary.root)
        and (
            attempt.succeeded
            or (attempt.issue_code, attempt.witness_path) != (primary.issue_code, primary.witness_path)
        )
        for attempt in retries
    )


def _materialize_blueprint_origins(blueprint: _Blueprint) -> _Blueprint:
    """Format original declaration facts once, only for an inspection owner."""

    def materialize_layer(layer: _Layer) -> _Layer:
        def records(values):
            return tuple(replace(value, origin=_origin_evidence(value.origin)) for value in values)

        return replace(
            layer,
            registration_origins={key: _origin_evidence(value) for key, value in layer.registration_origins.items()},
            slot_declarations=tuple(
                replace(slot, origin=_origin_evidence(slot.origin)) for slot in layer.slot_declarations
            ),
            decorators=records(layer.decorators),
            pre_configurations=records(layer.pre_configurations),
            entrypoints=records(layer.entrypoints),
            validation_rules=records(layer.validation_rules),
            decorator_templates=records(layer.decorator_templates),
            registration_templates=records(layer.registration_templates),
            warmup_declarations=tuple((plan, _source_evidence(source)) for plan, source in layer.warmup_declarations),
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
        for error in _blueprint_alias_errors(blueprint):
            analysis.issues.extend(_alias_error_report((error,)).issues)
    try:
        if any(layer.registration_templates for layer in (*blueprint.layers, *(b.layer for b in blueprint.boundaries))):
            blueprint = (
                _expand_registration_templates(blueprint, compilation_inputs)
                if profile is None
                else profile.call(
                    "registration-template expansion",
                    "phase",
                    _expand_registration_templates,
                    blueprint,
                    compilation_inputs,
                    profile=profile,
                )
            )
        if profile is None:
            blueprint = _normalize_blueprint_aliases(blueprint)
            blueprint = _prepare_boundary_visibility(
                blueprint, build_args=build_args, compilation_inputs=compilation_inputs
            )
        else:
            blueprint = profile.call("alias and boundary preparation", "phase", _normalize_blueprint_aliases, blueprint)
            blueprint = profile.call(
                "alias and boundary preparation",
                "phase",
                _prepare_boundary_visibility,
                blueprint,
                build_args=build_args,
                compilation_inputs=compilation_inputs,
            )
        if _analysis_active():
            _verify_check(_check_registration_template_sources, blueprint)
        if profile is None:
            expansion = _expand_decorator_templates(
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
                _expand_decorator_templates,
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
                return _check_template_boundary_visibility(
                    blueprint,
                    _normalize_blueprint_aliases(expanded),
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
        report = _alias_error_report((error,))
        census_definitions, census_ids = (
            _census_inventory(blueprint) if diagnostics else ((), types.MappingProxyType({}))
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
            _census_inventory(blueprint) if diagnostics else ((), types.MappingProxyType({}))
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
            _finalize_execution(plan)
            if profile is None
            else profile.call("runtime graph finalization", "graph freezing", _finalize_execution, plan)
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


def _compile_with_report(
    blueprint: _Blueprint,
    *,
    build_args: Mapping[str, Any] = _EMPTY_BUILD_ARGS,
    preview: bool = False,
    preview_request: tuple[str, Any] | None = None,
    anchored_singleton_steps: dict[tuple[str, tuple[Any, ...]], _RegistrationStep] | None = None,
    anchored_pre_configuration_steps: dict[str, _CompiledPreConfiguration] | None = None,
    anchored_owner_tokens: frozenset[str] = frozenset(),
    inherited_graph_sidecars: Mapping[_ComponentGraph, _GraphExplanationSidecars] = types.MappingProxyType({}),
    profile: CompilationProfiler | None = None,
    budget_state: _BudgetState | None = None,
    clean_orphans: bool = True,
    diagnostics: bool = False,
    explain_metadata: bool = True,
    provider_roots: tuple[Any, ...] | None = None,
    check_unreachable: bool = True,
    aggregate_errors: bool = True,
    inspection_lifetime: _InspectionLifetime | None = None,
) -> _PlanSet:
    blueprint, compilation_inputs = _prepare_compilation(
        blueprint,
        build_args=build_args,
        anchored_singleton_steps=anchored_singleton_steps,
        anchored_pre_configuration_steps=anchored_pre_configuration_steps,
        anchored_owner_tokens=anchored_owner_tokens,
        inherited_graph_sidecars=inherited_graph_sidecars,
        profile=profile,
        budget_state=budget_state,
        diagnostics=diagnostics,
        explain_metadata=explain_metadata,
        provider_roots=provider_roots,
    )
    entry_points = _declared_entry_point_labels(blueprint) if _analysis_active() else ()
    compiler = _Compiler(
        blueprint,
        build_args=build_args,
        anchored_singletons=anchored_singleton_steps,
        anchored_pre_configurations=anchored_pre_configuration_steps,
        anchored_owner_tokens=anchored_owner_tokens,
        inherited_graph_sidecars=inherited_graph_sidecars,
        budget_state=budget_state,
        profile=profile,
        diagnostics=diagnostics,
        explain_metadata=explain_metadata,
        provider_roots=provider_roots,
    )
    census_definitions, census_ids = _census_inventory(blueprint) if diagnostics else ((), types.MappingProxyType({}))
    compiled: _PlanSet | None = None
    try:
        if preview_request is not None:
            area, service_type = preview_request
            compiled = compiler.compile((service_type,), area=area, include_boundaries=False)
        else:
            compiled = (
                compiler.compile(clean_orphans=clean_orphans)
                if profile is None
                else profile.call(
                    "primary compilation", "phase", compiler.compile, clean_orphans=clean_orphans, attempt="primary"
                )
            )
        plan = replace(compiled, census_definitions=census_definitions, census_ids=census_ids)
        if preview:
            return plan
        finalized = _finalize_plan(
            plan,
            profile,
            budget_state,
            check_unreachable=check_unreachable,
            inspection_lifetime=inspection_lifetime,
        )
        if finalized.compiled_graph is not None and finalized.warmup_infos:
            finalized = replace(
                finalized, compiled_graph=replace(finalized.compiled_graph, warmup_plans=finalized.warmup_infos)
            )
        analysis = _ANALYSIS_STATE.get()
        if analysis is not None:
            analysis.graph = finalized.compiled_graph
            _run_validation_rules(
                cast(CompiledGraph, finalized.compiled_graph),
                blueprint.validation_rules,
                profile,
                budget_state=budget_state,
            )
            issues = _distinct_analysis_issues(
                (*cast(VerificationReport, finalized.build_report).issues, *analysis.issues), analysis.evidence
            )
            complete = not analysis.failed_checks and all(
                outcome.status == "completed" for outcome in analysis.rule_outcomes
            )
            finalized = replace(
                finalized,
                build_report=replace(
                    cast(VerificationReport, finalized.build_report),
                    issues=issues,
                    _graph=finalized.compiled_graph,
                    complete=complete,
                    rule_outcomes=tuple(analysis.rule_outcomes),
                    _evidence=tuple(
                        analysis.evidence.get(id(issue), _issue_failure_evidence(issue)) for issue in issues
                    ),
                    stage_outcomes=(
                        VerificationStageOutcome("declarations", "completed"),
                        VerificationStageOutcome("wiring", "completed"),
                        VerificationStageOutcome(
                            "built-in checks", "partial" if analysis.failed_checks else "completed"
                        ),
                        *(
                            VerificationStageOutcome("entry-point selection", "failed", detail)
                            for detail in analysis.failed_checks
                        ),
                        *(
                            VerificationStageOutcome("factory return assignability", "unknown", detail)
                            for detail in dict.fromkeys(analysis.unknown_checks)
                        ),
                    ),
                    requested_roots=len(_graph_roots(finalized)),
                    compiled_roots=len(_graph_roots(finalized)),
                ),
            )
        retained = _prune_orphan_registrations(finalized) if clean_orphans else finalized
        return replace(
            retained,
            # Runtime discovery is captured before graph reduction and owns no
            # occurrences, explanation indexes or composition blueprints.
            selected_registrations=_selected_registration_catalogue(retained),
        )
    except MemoryError:
        raise
    except Exception as error:
        if not isinstance(error, ContainerBuildError) and not getattr(compiler, "_callback_failure_path", ()):
            raise
        if not _analysis_active():
            if isinstance(error, ContainerBuildError):
                raise ContainerBuildError(_safe_error_message(error), code=error.code, path=error.path) from None
            raise ContainerBuildError(
                _safe_error_message(error), code="compile-error", path=compiler._callback_failure_path
            ) from None
        if not isinstance(error, ContainerBuildError):
            error = ContainerBuildError(
                _safe_error_message(error),
                code="compile-error",
                path=compiler._callback_failure_path,
                evidence=(compiler._callback_failure_evidence,),
            )
        if compiled is not None and compiler.graph._records is None:
            compiler.graph.freeze()
        if isinstance(error, ContainerBuildError) and error.report is not None:
            raise ContainerBuildError(
                report=error.report,
                compiled_graph=error.compiled_graph,
                entry_points=entry_points,
                explanations=tuple(compiler.decision_history),
                partial_graph=(PartialGraph((compiler.partial_attempt(error),)) if diagnostics else None),
                evidence=error.evidence,
                census_definitions=census_definitions,
                census_ids=census_ids,
                census_sources=types.MappingProxyType(
                    {
                        **{key: value.id for key, value in compiler._specialized_registration_sources.items()},
                        **compiler._pattern_sources,
                    }
                ),
                census_attempts=tuple(compiler._partial_candidates),
                diagnostics_enabled=diagnostics,
            ) from error

        def retry(original: BaseException = error):
            return _error_report(
                blueprint,
                original,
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
                clean_orphans=clean_orphans,
            )

        if not aggregate_errors:
            failure_path = (
                error.path
                if isinstance(error, ContainerBuildError)
                else getattr(compiler, "_callback_failure_path", ())
            )
            # Callback stacks have unwound by here. Capture their compiler-owned
            # request path at the failure site, never by replaying the callback.
            primary_attempt = compiler.partial_attempt(
                error
                if isinstance(error, ContainerBuildError) or not failure_path
                else ContainerBuildError(_safe_error_message(error), code="compile-error", path=failure_path)
            )
            issue = BuildIssue(
                code=_build_error_code(error),
                severity=IssueSeverity.error,
                message=_safe_error_message(error),
                root=primary_attempt.root,
                path=failure_path,
            )
            report = VerificationReport((issue,), checked_roots=0)
            retries, retry_counts = (), (0, 0)
            facts = error.evidence if isinstance(error, ContainerBuildError) else ()
            if (
                inspection_lifetime is not None
                and not facts
                and (callback_fact := getattr(compiler, "_callback_failure_evidence", None)) is not None
            ):
                facts = (callback_fact,)
            evidence = tuple(None if fact is None else replace(fact, attempt_ref="attempt:1") for fact in facts)
            issue_boundaries = (primary_attempt.boundary,)
        elif profile is None:
            report, retries, retry_counts, evidence, issue_boundaries = retry()
        else:
            report, retries, retry_counts, evidence, issue_boundaries = profile.call(
                "diagnostic root retries", "phase", retry
            )
        if aggregate_errors:
            primary_attempt = compiler.partial_attempt(error)
            original_path = (
                error.path
                if isinstance(error, ContainerBuildError)
                else getattr(compiler, "_callback_failure_path", ())
            )
            original_issue = BuildIssue(
                _build_error_code(error),
                IssueSeverity.error,
                _safe_error_message(error),
                root=primary_attempt.root,
                path=original_path,
            )
            if not any(
                (issue.code, issue.root, issue.path) == (original_issue.code, original_issue.root, original_issue.path)
                for issue in report.issues
            ):
                report = replace(report, issues=(original_issue, *report.issues))
                original_fact = (
                    error.evidence[0]
                    if isinstance(error, ContainerBuildError) and error.evidence
                    else getattr(compiler, "_callback_failure_evidence", None)
                )
                evidence = (
                    None if original_fact is None else replace(original_fact, attempt_ref="attempt:1"),
                    *evidence,
                )
                if issue_boundaries is not None:
                    issue_boundaries = (primary_attempt.boundary, *issue_boundaries)
        raise ContainerBuildError(
            report=report,
            code=None if aggregate_errors else _build_error_code(error),
            path=() if aggregate_errors else report.errors[0].path,
            entry_points=entry_points,
            evidence=evidence,
            issue_boundaries=issue_boundaries,
            explanations=tuple(compiler.decision_history),
            partial_graph=(
                PartialGraph(
                    (primary_attempt, *retries),
                    inconsistent_retries=_retry_outcomes_differ(primary_attempt, retries),
                    truncated=retry_counts[1] > 0,
                    total_attempts=1 + retry_counts[0],
                    omitted_attempts=retry_counts[1],
                    retained_attempts=1 + len(retries),
                    total_roots=retry_counts[0],
                    retained_roots=len(retries),
                    omitted_roots=retry_counts[1],
                )
                if diagnostics
                else None
            ),
            census_definitions=census_definitions,
            census_ids=census_ids,
            census_sources=types.MappingProxyType(
                {
                    **{key: value.id for key, value in compiler._specialized_registration_sources.items()},
                    **compiler._pattern_sources,
                }
            ),
            census_attempts=tuple(compiler._partial_candidates),
            diagnostics_enabled=diagnostics,
        ) from error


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
                    _retain_runtime_graph(retained, include_architecture=True)
                else:
                    profile.call(
                        "runtime graph finalization",
                        "graph freezing",
                        _retain_runtime_graph,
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
                sidecars.setdefault(ancestor._plan.graph, _graph_explanation_sidecars(ancestor._plan))
            ancestor = ancestor.parent
        inputs.update(
            anchored_singleton_steps=_anchored_singletons(parent._plan),
            anchored_pre_configuration_steps=_anchored_pre_configurations(parent._plan),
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
        plan = _project_execution_plan(self._plan)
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
