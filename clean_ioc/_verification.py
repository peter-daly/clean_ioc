"""Verify compiled composition, run validation rules, and report failed wiring."""

from __future__ import annotations

import inspect
import types
from collections.abc import Callable, Iterable, Mapping
from dataclasses import replace
from functools import update_wrapper
from typing import Any, cast

from . import _plans

# The builder captures the report compiler as a default before container has
# finished importing. Resolve its phase hooks through container at call time.
from . import container as _container
from ._blueprint import _Blueprint, _collection_request, _ValidationRuleDefinition
from ._origins import _Origin
from ._plans import _GraphExplanationSidecars, _PlanSet
from .compilation_budget import _BudgetState, _BudgetStop
from .compilation_profile import CompilationProfiler, safe_definition
from .components import (
    ComponentFilter,
    ComponentKind,
    _ComponentGraph,
    default_component_filter,
)
from .container import (
    _ANALYSIS_STATE,
    _EMPTY_BUILD_ARGS,
    ContainerBuildError,
    _analysis_active,
    _AnalysisState,
    _budget_callback,
    _build_error_code,
    _CompiledPreConfiguration,
    _declared_entry_point_labels,
    _is_managed_provider,
    _issue_failure_evidence,
    _ManagedProviderStep,
    _provider_request,
    _provider_selection_component,
    _ProviderStep,
    _RegistrationStep,
    _runtime_type_key,
    _safe_error_message,
)
from .selection_census import DefinitionReference
from .tooling import (
    BuildIssue,
    CandidateDecision,
    CompilationAttempt,
    CompilationExplanation,
    CompiledGraph,
    DecisionOutcome,
    FailureEvidence,
    GraphRoot,
    IssueSeverity,
    PartialGraph,
    TemplateSourceDecision,
    ValidationContext,
    VerificationReport,
    VerificationRuleOutcome,
    VerificationStageOutcome,
    _CandidateRecord,
    _InspectionLifetime,
    qualified_name,
)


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
                _origin=None if origin is None else _container._origin_evidence(origin),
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
    result = _container.factory_result_compatibility(result_type, service_type)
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
        _container._analysis_issue(error, code=code, origin=origin, path=path)
    except (TypeError, ValueError) as error:
        _container._analysis_issue(
            ContainerBuildError(str(error), code=code or "invalid-declaration"), origin=origin, path=path
        )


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
                _container._source_evidence(origin.location),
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
    return replace(issue, _origin=_container._origin_evidence(selected_origin))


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
                if not _container._valid_build_issue(issue):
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
                    _origin=None if definition.origin is None else _container._origin_evidence(definition.origin),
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
            compiler = _container._Compiler(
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
    description = _container._filter_description(filter)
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
                    _container._origin_evidence(record.decision.origin),
                )
            )
        else:
            rejected.append(
                CandidateDecision(
                    record.component.id,
                    DecisionOutcome.rejected,
                    ("rejected-name" if default_selection else "rejected-filter",),
                    f"The entry-point filter {description} returned false",
                    _container._origin_evidence(record.decision.origin),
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
            for component in _plans._component_tree(root.component)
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
            _container._analysis_issue(
                ContainerBuildError(
                    f"Entry-point filter failed: {type(error).__name__}",
                    code="entrypoint-filter-error",
                    path=(label,),
                ),
                origin=origin,
            )
            return False

    # Preserve the diagnostic module when the filter has no __module__.
    checked.__module__ = _container.__name__
    update_wrapper(checked, selection_filter)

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
    all_roots = _plans._graph_roots(plan)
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
                        _origin=None if request.origin is None else _container._origin_evidence(request.origin),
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
                    _origin=None if request.origin is None else _container._origin_evidence(request.origin),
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
                    _origin=None if request.origin is None else _container._origin_evidence(request.origin),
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
                        _origin=None if request.origin is None else _container._origin_evidence(request.origin),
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
                        _origin=None if request.origin is None else _container._origin_evidence(request.origin),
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
                        _origin=None if request.origin is None else _container._origin_evidence(request.origin),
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
                        _origin=None if request.origin is None else _container._origin_evidence(request.origin),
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
                        _origin=None if request.origin is None else _container._origin_evidence(request.origin),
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
                    "tags": [
                        {"name": tag.name, "value": tag.value}
                        for tag in sorted(target.tags, key=_container._tag_sort_key)
                    ],
                    "source_service": qualified_name(target.source_service_type),
                    "source_name": target.source_name,
                    "source_tags": [
                        {"name": tag.name, "value": tag.value}
                        for tag in sorted(target.source_tags, key=_container._tag_sort_key)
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
                    "tags": [
                        {"name": tag.name, "value": tag.value}
                        for tag in sorted(target.tags, key=_container._tag_sort_key)
                    ],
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
                origin=_container._origin_evidence(item.origin),
            )
            for item in plan.blueprint.template_selections
        ),
        _census_definitions=plan.census_definitions,
        _census_sources=plan.census_sources,
        _census_ids=plan.census_ids,
    )
    # Retain only the position needed to recover eager finding order after
    # deferred validation, including duplicate findings emitted by build rules.
    unreachable_issue_offset = len(_container._distinct_analysis_issues(issues))
    if check_unreachable:
        issues.extend(_container._unreachable_component_issues(compiled_graph))
    built_in_issues = _container._distinct_analysis_issues(issues)
    state = cast(_AnalysisState, _ANALYSIS_STATE.get())
    state.graph = compiled_graph
    deduplicated = _container._distinct_analysis_issues((*state.issues, *built_in_issues), state.evidence)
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
    blueprint, compilation_inputs = _container._prepare_compilation(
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
    compiler = _container._Compiler(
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
    census_definitions, census_ids = (
        _container._census_inventory(blueprint) if diagnostics else ((), types.MappingProxyType({}))
    )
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
        finalized = _container._finalize_plan(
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
            _container._run_validation_rules(
                cast(CompiledGraph, finalized.compiled_graph),
                blueprint.validation_rules,
                profile,
                budget_state=budget_state,
            )
            issues = _container._distinct_analysis_issues(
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
                    requested_roots=len(_plans._graph_roots(finalized)),
                    compiled_roots=len(_plans._graph_roots(finalized)),
                ),
            )
        retained = _plans._prune_orphan_registrations(finalized) if clean_orphans else finalized
        return replace(
            retained,
            # Runtime discovery is captured before graph reduction and owns no
            # occurrences, explanation indexes or composition blueprints.
            selected_registrations=_plans._selected_registration_catalogue(retained),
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
            return _container._error_report(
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
