"""Compile composition blueprints into dependency graphs and plans."""

from __future__ import annotations

import inspect
import types
import typing
from collections import defaultdict
from collections.abc import (
    Callable,
    Hashable,
    Iterable,
    Mapping,
    Sequence,
)
from dataclasses import replace
from typing import (
    Any,
    cast,
    get_args,
    get_origin,
)

from . import _legacy as legacy
from . import _plans

# These helpers and constructors are also patched through the container module
# by compilation guards and evidence probes.
from . import container as _container
from . import registration_patterns as patterns
from ._blueprint import (
    _Blueprint,
    _BoundaryBlueprint,
    _collection_request,
    _DecoratorDefinition,
    _Layer,
    _PreConfigurationDefinition,
    _PreConfigurationState,
    _ProviderMapDefinition,
    _SlotDefinition,
    _VisibilityTarget,
)
from ._decorator_templates import _GeneratedDecoratorDefinition
from ._legacy_configuration import default_parameter_value_factory
from ._origins import _Origin, _synthetic_origin
from ._plans import (
    _ExecutionPlan,
    _ExplanationCloneContext,
    _GraphExplanationSidecars,
    _OccurrenceLayers,
    _PlanSet,
    _RootPlan,
)
from ._preparation import (
    _boundary_component,
    _slot_declaration_error,
    _source_registration_info,
    _source_request_for_visibility,
    _winning_patterns,
)
from ._service_targets import _ServiceTarget
from .arguments import (
    INJECT,
    ParameterContext,
    _DerivedArgument,
    _FixedArgument,
    _SelectArgument,
)
from .compilation_budget import _BudgetState
from .compilation_profile import CompilationProfiler, safe_definition
from .component_filters import _early_match
from .components import (
    Component,
    ComponentActivation,
    ComponentFilter,
    ComponentKind,
    Lifespan,
    RuntimeOwnerKind,
    _ComponentDraft,
    _ComponentGraph,
    _ComponentRecord,
    all_components,
    default_component_filter,
)
from .container import (
    _ACTIVATION_LOCAL_CONTEXT_ATTRIBUTE,
    _ANALYSIS_STATE,
    _EMPTY_BUILD_ARGS,
    _EMPTY_EVIDENCE,
    _EMPTY_IDS,
    _EMPTY_OCCURRENCES,
    _EMPTY_SERVICE_GROUPS,
    _IMPLEMENTATION_TYPE_UNSET,
    _NO_CLEANUP_OWNER,
    _REGISTRATION_STEP_TYPES,
    _RESOLUTION_REQUESTS_ATTRIBUTE,
    _SCOPE_CLEANUP_OWNER,
    Container,
    ContainerBuildError,
    ResolutionContext,
    Scope,
    _analysis_active,
    _arguments_to_dependency_config,
    _build_error_code,
    _callable_activation,
    _CleanupOwnerDescriptor,
    _CollectionStep,
    _CompiledCandidate,
    _CompiledDecorator,
    _CompiledDependency,
    _CompiledPreConfiguration,
    _CompiledResolutionRequest,
    _CompilerFrame,
    _component_lifespan,
    _EligibilityPreview,
    _frame_description,
    _InvariantSubplan,
    _is_managed_provider,
    _issue_failure_evidence,
    _managed_async_cleanup,
    _managed_target_step,
    _ManagedProviderStep,
    _manages_cleanup,
    _materialize_decorator,
    _materialize_generated_decorator,
    _missing_activation_factory,
    _per_call_methods,
    _per_call_proxy_type,
    _PerCallStep,
    _PerCallTargetRegistrationStep,
    _preferred_root_plans,
    _ProvidedStep,
    _provider_request,
    _provider_target_collection,
    _ProviderMapStep,
    _ProviderStep,
    _registration_activation,
    _RegistrationStep,
    _requires_async,
    _ResolutionRequest,
    _runtime_type_key,
    _safe_error_message,
    _scalar_definition_tier,
    _scalar_source_binding,
    _ScalarCandidateDetails,
    _ScopeStep,
    _specialized_component_id,
    _specialized_factory_dependencies,
    _specialized_fallback_dependencies,
    _Step,
    _unsupported_factory_type_parameters,
    _ValueStep,
)
from .generic_utils import _same_generic_key, _typevars_in, constructor_type
from .generic_utils import resolve_typevar_bindings as _resolve_factory_typevars
from .preferences import ComponentPreference
from .provider_maps import ProviderMapGroup
from .providers import (
    AsyncManagedProvider,
    AsyncProvider,
    ManagedProvider,
    Provider,
)
from .service_groups import DerivedServices, ServiceGroup
from .tooling import (
    BuildIssue,
    CandidateDecision,
    CompilationAttempt,
    CompilationExplanation,
    DecisionOutcome,
    DefinitionOrigin,
    FailureEvidence,
    GenericBindingExplanation,
    IssueSeverity,
    ParameterExplanation,
    PartialEdge,
    PartialNode,
    PartialState,
    PreferenceStageDecision,
    TemplateDecision,
    _CandidateRecord,
    _DecoratorExplanation,
    _DiagnosticNames,
    _issue_path_name,
    _RemappedDecoratorExplanation,
)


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
        self.graph = _container._ComponentGraph()
        self._next_occurrence = 1
        self._managed_adapter_memo: dict[int, _Step] = {}
        self._managed_adapter_sources: dict[int, _Step] = {}
        self._provider_view_depths: dict[int, int] = {}
        self._activation_templates = _container._ActivationTemplateCache()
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
        issue = replace(issue, _origin=None if origin is None else _container._origin_evidence(origin))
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
                source_location=_container._source_evidence(None if origin is None else origin.location),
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
            source_location=_container._source_evidence(origin.location),
            witness=path,
            selection_witness=CandidateDecision(
                component_id,
                DecisionOutcome.rejected,
                ("selection-callback-error",),
                "The callback failed before selection completed",
                _container._origin_evidence(origin),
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
            source_location=_container._source_evidence(None if origin is None else origin.location),
            parameter=parameter,
            witness=path,
            selection_witness=selection_witness,
            identity=(
                _runtime_type_key(_container.normalize_type_alias(service_type)),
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
            source_location=_container._source_evidence(None if origin is None else origin.location),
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
                    _container._origin_evidence(self.blueprint.registration_origin(registration.id, layer)),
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
            _container._analysis_issue(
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
            _container._analysis_issue(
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
            _container._analysis_issue(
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
        requested_service_type = _container.normalize_type_alias(requested_service_type)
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
                    _container.normalize_type_alias(target.service_type)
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
                            origin=_container._origin_evidence(candidate.origin),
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
                        origin=_container._origin_evidence(candidate.origin),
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
            execution = _container._compile_warmup_plans(execution, self._budget, blueprint=self.blueprint)
            # Capture the primary emitted plan before inspection-only roots can fail.
            # The detached graph also prevents later inspection mutations leaking in.
            analysis.plan = _plans._project_execution_plan(execution, clone_graph=True)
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
                                origin=_container._origin_evidence(candidate.origin),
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
                                    _container._origin_evidence(origin),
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
                                    _container._origin_evidence(_synthetic_origin()),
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
            result_annotation = (
                _container._factory_result_annotation(factory) if _analysis_active() else inspect.Signature.empty
            )
            annotations = tuple(dependency.service_type for dependency in registration.dependencies.values())
            try:
                bindings = patterns.factory_bindings(registration.service_type, requested_service_type, annotations)
                if _analysis_active() and result_annotation is not inspect.Signature.empty:
                    result = _resolve_factory_typevars(result_annotation, bindings)
                    if _analysis_active() and (not patterns.equivalent(result, requested_service_type)):
                        _container._analysis_issue(
                            ContainerBuildError(
                                "Factory result annotation conflicts with its closed pattern service",
                                code="pattern-incompatible-binding",
                            )
                        )
                    if _analysis_active():
                        _container._verify_check(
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
                    _container._analysis_factory_compatibility(result_annotation, registration.service_type)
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
                _container._analysis_factory_compatibility(result_annotation, specialized.service_type)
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
            result = _container._select_service_target(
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
            key = (
                target.registration_id,
                _runtime_type_key(_container.normalize_type_alias(request)),
                layer.owner_token,
            )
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
                                _container._origin_evidence(self.blueprint.registration_origin(registration.id, layer)),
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
                _container.normalize_implementation_type(implementation, service_type)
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
            cast(dict[int, DefinitionOrigin], self.origins)[occurrence] = _container._origin_evidence(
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
        service_type = _container.normalize_type_alias(service_type)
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
                                    _container._origin_evidence(origin),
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
                                source_location=_container._source_evidence(origin.location),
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
                                        _container._origin_evidence(origin),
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
                        f"Registration filter {_container._filter_description(cast(ComponentFilter, predicate))} "
                        f"raised {type(error).__name__}",
                        _container._origin_evidence(origin),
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
                            f"{_container._filter_description(cast(ComponentFilter, predicate))} returned false"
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
        description = _container._filter_description(filter)
        default_selection = description.endswith("default_component_filter")
        for candidate_index, candidate in enumerate(considered):
            if not candidate.eligible:
                rejected.append(
                    CandidateDecision(
                        candidate.component.id,
                        DecisionOutcome.rejected,
                        candidate.reason_codes,
                        candidate.reason,
                        _container._origin_evidence(candidate.origin),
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
                        _container._origin_evidence(candidate.origin),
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
                        _container._origin_evidence(candidate.origin),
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
                        _container._origin_evidence(candidate.origin),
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
                _container._origin_evidence(first_rejected.origin),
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
            _container._origin_evidence(origin or self.origins.get(component.occurrence_id, _synthetic_origin())),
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
                    _container._verify_check(
                        self._select_service_target, group, registration, layer, requested_service_type
                    )
        map_definition = layer.provider_maps.get(registration.id)
        if _analysis_active():
            _container._verify_check(
                _container._validate_dependency_names, registration.implementation, registration.dependencies
            )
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
                _container._verify_check(
                    _container._validate_per_call_implementation, registration.implementation, contract_type, methods
                )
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
                    _container._verify_check(
                        _container._validate_per_call_implementation,
                        decorator.source.implementation,
                        contract_type,
                        methods,
                    )
            if _analysis_active() and (
                any(not asynchronous for _, _, asynchronous in methods) and not target_step.sync_supported
            ):
                _container._analysis_issue(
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
            _container._analysis_issue(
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
                            source_location=_container._source_evidence(origin.location),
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
                _container._analysis_issue(
                    ContainerBuildError(
                        "Synchronous provider map target requires AsyncProvider",
                        code="provider-requires-async",
                        path=self._current_path(target),
                    )
                )
            if _analysis_active() and capturing_singleton is not None:
                forbidden = self._provider_forbidden_path(target_component)
                if _analysis_active() and (forbidden is not None):
                    _container._analysis_issue(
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
                                _container._origin_evidence(candidate.origin),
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
                    origin = _container._origin_evidence(self.blueprint.registration_origin(source.id, declaration[1]))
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
            request = replace(request, service_type=_container.normalize_type_alias(request.service_type))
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
                _container._analysis_issue(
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
                _container._analysis_issue(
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
                    _container._analysis_issue(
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
        dependency.service_type = _container.normalize_type_alias(dependency.service_type)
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
                _container._analysis_issue(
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
                            source_location=_container._source_evidence(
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
                _container._analysis_issue(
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
                        f"The declared {slot.scope} slot binding {slot.binding!r} matched "
                        f"{_container._filter_description(filter)}"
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
                f"{slot.description} at {_container._source_evidence(slot.origin.location)}" for slot, _ in matches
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
                        source_location=_container._source_evidence(matches[0][0].origin.location),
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
                                f"Pre-configuration filter {_container._filter_description(definition.when)} "
                                f"raised {type(error).__name__}"
                            ),
                            _container._origin_evidence(definition.origin),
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
                            f"Pre-configuration filter {_container._filter_description(definition.when)} returned "
                            f"{'true' if matched else 'false'}"
                        ),
                        _container._origin_evidence(definition.origin),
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
                        _container._origin_evidence(definition.origin)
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
                    _container._verify_check(
                        _container._validate_dependency_names, definition.configuration_fn, dependencies
                    )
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
                        (_container._generic_binding_label(selector.service_type, var), self._template_label(value))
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
                            _container._origin_evidence(candidate.declaration.origin),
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
        target_view = _container._undecorated_component_view(core) if generated else None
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
                            f"Decorator filter {_container._filter_description(decorator.when)} raised "
                            f"{type(error).__name__}",
                            _container._origin_evidence(decorator.origin),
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
                            f"Decorator filter {_container._filter_description(decorator.when)} returned "
                            f"{'true' if matched else 'false'}"
                        ),
                        _container._origin_evidence(decorator.origin),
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
                                implementation_type=_container.normalize_implementation_type(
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
                        preview_graph = _container._ComponentGraph()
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
