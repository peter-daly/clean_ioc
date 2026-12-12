"""Build reports, graph rendering, and stable compiler manifests."""

from __future__ import annotations

import ast
import hashlib
import inspect
import json
import textwrap
import unicodedata
import weakref
from dataclasses import dataclass, field, fields, replace
from enum import Enum
from html import escape
from types import MappingProxyType, UnionType
from typing import (
    TYPE_CHECKING,
    Any,
    Callable,
    Generic,
    Iterable,
    Iterator,
    Literal,
    Mapping,
    TypeAlias,
    TypeVar,
    Union,
    cast,
    get_args,
    get_origin,
    overload,
)

from ._dependencies import _default_dependency_label
from .compilation_budget import CompilationBudgetExhaustion
from .components import (
    Component,
    ComponentActivation,
    ComponentFilter,
    ComponentKind,
    RuntimeOwnerKind,
    default_component_filter,
)
from .semantic_diff import (
    ChangeAllowance as ChangeAllowance,
)
from .semantic_diff import (
    ChangeRisk as ChangeRisk,
)
from .semantic_diff import (
    DiffPolicy as DiffPolicy,
)
from .semantic_diff import (
    DiffPolicyReport as DiffPolicyReport,
)
from .semantic_diff import (
    GraphChangeKind as GraphChangeKind,
)
from .semantic_diff import (
    SemanticGraphChange as SemanticGraphChange,
)
from .type_aliases import alias_label, is_new_type, is_type_alias, normalize_type_alias


class IssueSeverity(str, Enum):
    """Severity assigned to a compiler finding."""

    error = "error"
    warning = "warning"


@dataclass(frozen=True, slots=True)
class SourceLocation:
    """Best-effort, privacy-safe source location for a composition definition."""

    module: str | None
    symbol: str | None
    path: str | None
    line: int | None

    def to_dict(self) -> dict[str, object]:
        return {
            "module": self.module,
            "symbol": self.symbol,
            "path": self.path,
            "line": self.line,
        }


@dataclass(frozen=True, slots=True)
class DefinitionOrigin:
    """Where and in which composition layer a definition was declared."""

    kind: str
    location: SourceLocation | None
    layer: str
    bundle_path: tuple[str, ...]
    definition_id: str | None
    boundary: str | None = None

    def to_dict(self) -> dict[str, object]:
        return {
            "kind": self.kind,
            "location": None if self.location is None else self.location.to_dict(),
            "layer": self.layer,
            "bundle_path": list(self.bundle_path),
            "definition_id": self.definition_id,
            "boundary": self.boundary,
        }


class DecisionOutcome(str, Enum):
    """Outcome of considering one definition for a compiled selection."""

    selected = "selected"
    rejected = "rejected"
    included = "included"


@dataclass(frozen=True, slots=True)
class PreferenceStageDecision:
    """A captured boolean stage or explicit reason that no callback was run."""

    phase: str
    stage: int
    outcome: bool | None
    reason: str
    eliminated: bool = False
    through_stage: int | None = None

    def to_dict(self) -> dict[str, object]:
        return {
            "phase": self.phase,
            "stage": self.stage,
            "outcome": self.outcome,
            "reason": self.reason,
            "eliminated": self.eliminated,
            "through_stage": self.through_stage,
        }


@dataclass(frozen=True, slots=True)
class CandidateDecision:
    """One recorded compiler decision, with no configured or runtime values."""

    component_id: str
    outcome: DecisionOutcome
    reason_codes: tuple[str, ...]
    reason: str
    origin: DefinitionOrigin
    template: TemplateDecision | None = None
    parent_precedence: int | None = None
    preferences: tuple[PreferenceStageDecision, ...] = ()

    def to_dict(self) -> dict[str, object]:
        result: dict[str, object] = {
            "component_id": self.component_id,
            "outcome": self.outcome.value,
            "reason_codes": list(self.reason_codes),
            "reason": self.reason,
            "origin": self.origin.to_dict(),
        }
        if self.preferences:
            result["preferences"] = [stage.to_dict() for stage in self.preferences]
        if self.parent_precedence is not None:
            # Avoid Python's decimal conversion guard without changing process settings.
            # Large public policy values remain exact in a portable hexadecimal form.
            result["parent_precedence"] = (
                self.parent_precedence
                if self.parent_precedence.bit_length() <= 2000
                else {"integer_hex": hex(self.parent_precedence)}
            )
        if self.template is not None:
            result["template"] = self.template.to_dict()
        return result


@dataclass(frozen=True, slots=True)
class TemplateDecision:
    """Value-free identities and projections captured while considering a template."""

    template_id: str
    source_registration_id: str
    generated_definition_id: str
    target_registration_id: str
    target_occurrence_id: int
    selector_kind: str
    selector_contract: str
    source_service: str
    source_implementation: str | None
    source_bindings: tuple[tuple[str, str], ...] = ()
    target_service: str | None = None
    projected_contract: str | None = None
    target_bindings: tuple[tuple[str, str], ...] = ()
    boundary: str | None = None

    def to_dict(self) -> dict[str, object]:
        return {
            "template_id": self.template_id,
            "source_registration_id": self.source_registration_id,
            "generated_definition_id": self.generated_definition_id,
            "target_registration_id": self.target_registration_id,
            "target_occurrence_id": self.target_occurrence_id,
            "selector_kind": self.selector_kind,
            "selector_contract": self.selector_contract,
            "source_service": self.source_service,
            "source_implementation": self.source_implementation,
            "source_bindings": dict(self.source_bindings),
            "target_service": self.target_service,
            "projected_contract": self.projected_contract,
            "target_bindings": dict(self.target_bindings),
            "boundary": self.boundary,
        }

    def to_text(self) -> str:
        projection = f" -> {self.projected_contract}" if self.projected_contract is not None else ""
        lines = [
            f"template {self.template_id}, source {self.source_registration_id}, "
            f"target registration {self.target_registration_id}, occurrence {self.target_occurrence_id}; "
            f"{self.selector_kind} {self.selector_contract}{projection}"
        ]
        if self.source_bindings:
            lines.append("source bindings: " + ", ".join(f"{key}={value}" for key, value in self.source_bindings))
        if self.target_bindings:
            lines.append("target bindings: " + ", ".join(f"{key}={value}" for key, value in self.target_bindings))
        return "; ".join(lines)


@dataclass(frozen=True, slots=True)
class TemplateSourceDecision:
    """One canonical source-filter result captured before the factory ran."""

    template_id: str
    source_registration_id: str
    source_service: str
    source_implementation: str | None
    source_bindings: tuple[tuple[str, str], ...]
    filter_description: str
    selected: bool
    generated_definition_id: str | None
    declaration_boundary: str | None
    source_boundary: str | None
    origin: DefinitionOrigin

    def to_dict(self) -> dict[str, object]:
        return {
            "template_id": self.template_id,
            "source_registration_id": self.source_registration_id,
            "source_service": self.source_service,
            "source_implementation": self.source_implementation,
            "source_bindings": dict(self.source_bindings),
            "filter": self.filter_description,
            "selected": self.selected,
            "generated_definition_id": self.generated_definition_id,
            "declaration_boundary": self.declaration_boundary,
            "source_boundary": self.source_boundary,
            "origin": self.origin.to_dict(),
        }

    def to_json(self, *, indent: int | None = 2) -> str:
        return json.dumps(self.to_dict(), indent=indent, sort_keys=True)

    def to_text(self) -> str:
        result = "selected" if self.selected else "rejected"
        detail = f"; generated {self.generated_definition_id}" if self.generated_definition_id else ""
        bindings = (
            "; bindings " + ", ".join(f"{key}={value}" for key, value in self.source_bindings)
            if self.source_bindings
            else ""
        )
        return (
            f"Template {self.template_id} source {self.source_registration_id} "
            f"[{result} by {self.filter_description}{detail}{bindings}]"
        )


@dataclass(frozen=True, slots=True)
class CompilationExplanation:
    """Immutable explanation of one root or occurrence-level compiler choice."""

    subject: str
    path: tuple[str, ...]
    selected: tuple[CandidateDecision, ...]
    rejected: tuple[CandidateDecision, ...]

    def to_dict(self) -> dict[str, object]:
        return {
            "subject": self.subject,
            "path": list(self.path),
            "selected": [decision.to_dict() for decision in self.selected],
            "rejected": [decision.to_dict() for decision in self.rejected],
        }

    def to_json(self, *, indent: int | None = 2) -> str:
        return json.dumps(self.to_dict(), indent=indent, sort_keys=True)

    def to_text(self) -> str:
        lines = [f"Explain {self.subject}"]
        if self.path:
            lines.append(f"Path: {'/'.join(self.path)}")

        def add_group(label: str, decisions: tuple[CandidateDecision, ...]) -> None:
            lines.append(f"{label}:")
            if not decisions:
                lines.append("- none")
                return
            for decision in decisions:
                codes = ", ".join(decision.reason_codes)
                origin = decision.origin
                location = origin.location
                declared = origin.kind
                if location is not None and location.path is not None:
                    suffix = f":{location.line}" if location.line is not None else ""
                    declared = f"{declared} at {location.path}{suffix}"
                if origin.bundle_path:
                    declared = f"{declared} via {' > '.join(origin.bundle_path)}"
                if origin.boundary is not None:
                    declared = f"{declared} in boundary {origin.boundary}"
                lines.append(
                    f"- {decision.component_id} [{decision.outcome.value}; {codes}]: "
                    f"{decision.reason} ({declared}, {origin.layer})"
                )
                if decision.template is not None:
                    lines.append(f"  {decision.template.to_text()}")

        add_group("Selected", self.selected)
        add_group("Rejected", self.rejected)
        return "\n".join(lines)

    def __str__(self) -> str:
        return self.to_text()


@dataclass(frozen=True, slots=True)
class _RemappedDecoratorExplanation:
    """A captured decision pattern and its clone's sole template target.

    Original facts remain immutable and strongly held. Public views are rebuilt
    without callbacks or retained caches; each template field other than the
    occurrence identity is copied verbatim.
    """

    source: CompilationExplanation
    target_occurrence_id: int
    captured_path: tuple[str, ...] = ()

    @property
    def subject(self) -> str:
        return self.source.subject

    @property
    def path(self) -> tuple[str, ...]:
        return self.captured_path

    def _decisions(self, decisions: tuple[CandidateDecision, ...]) -> tuple[CandidateDecision, ...]:
        return tuple(
            decision
            if decision.template is None
            else replace(decision, template=replace(decision.template, target_occurrence_id=self.target_occurrence_id))
            for decision in decisions
        )

    @property
    def selected(self) -> tuple[CandidateDecision, ...]:
        return self._decisions(self.source.selected)

    @property
    def rejected(self) -> tuple[CandidateDecision, ...]:
        return self._decisions(self.source.rejected)

    def materialize(self) -> CompilationExplanation:
        return replace(self.source, path=self.path, selected=self.selected, rejected=self.rejected)


_DecoratorExplanation: TypeAlias = CompilationExplanation | _RemappedDecoratorExplanation


@dataclass(frozen=True, slots=True)
class ParameterExplanation:
    """Frozen, redacted account of one compiled callable parameter."""

    owner: str
    parameter: str
    declared_annotation: str
    canonical_annotation: str
    has_default: bool
    policy_kind: str
    evaluation_phase: str
    result_category: str
    result_type: str
    selected_components: tuple[str, ...] = ()
    provenance: DefinitionOrigin | None = None

    def to_dict(self, *, include_provenance: bool = False) -> dict[str, object]:
        result: dict[str, object] = {
            "owner": self.owner,
            "parameter": self.parameter,
            "declared_annotation": self.declared_annotation,
            "canonical_annotation": self.canonical_annotation,
            "has_default": self.has_default,
            "policy_kind": self.policy_kind,
            "evaluation_phase": self.evaluation_phase,
            "result_category": self.result_category,
            "result_type": self.result_type,
            "selected_components": list(self.selected_components),
        }
        if include_provenance:
            result["provenance"] = None if self.provenance is None else self.provenance.to_dict()
        return result


@dataclass(frozen=True, slots=True)
class GenericBindingExplanation:
    """Frozen generic substitutions used by one compiled component occurrence."""

    requested_service: str
    template_identity: str
    selected_tier: str
    service_bindings: tuple[tuple[str, str], ...] = ()
    factory_pattern_bindings: tuple[tuple[str, str], ...] = ()
    dependency_annotations: tuple[tuple[str, str, str], ...] = ()

    def to_dict(self) -> dict[str, object]:
        return {
            "requested_service": self.requested_service,
            "template_identity": self.template_identity,
            "selected_tier": self.selected_tier,
            "service_bindings": dict(self.service_bindings),
            "factory_pattern_bindings": dict(self.factory_pattern_bindings),
            "dependency_annotations": [
                {"parameter": name, "before": before, "after": after}
                for name, before, after in self.dependency_annotations
            ],
        }


@dataclass(frozen=True, slots=True)
class _CandidateRecord:
    """Private compiler-to-tooling record used to answer root queries."""

    component: Component
    decision: CandidateDecision
    eligible: bool


@dataclass(frozen=True, slots=True)
class BuildIssue:
    """One structured compiler error or warning."""

    code: str
    severity: IssueSeverity
    message: str
    root: str | None = None
    path: tuple[str, ...] = ()
    # Retain exact occurrence attribution for source-linked renderers without
    # changing issue equality, existing serialization, or graph fingerprints.
    _occurrence_path: tuple[int, ...] = field(default=(), repr=False, compare=False)
    budget: CompilationBudgetExhaustion | None = None
    _origin: DefinitionOrigin | None = field(default=None, repr=False, compare=False, kw_only=True)
    _graph_identity: object | None = field(default=None, repr=False, compare=False, kw_only=True)

    def to_dict(self) -> dict[str, Any]:
        result: dict[str, Any] = {
            "code": self.code,
            "severity": self.severity.value,
            "message": self.message,
            "root": self.root,
            "path": list(self.path),
        }
        if self.budget is not None:
            result["budget"] = self.budget.to_dict()
        return result

    def __str__(self) -> str:
        location = " -> ".join(self.path)
        suffix = f" ({location})" if location else ""
        return f"[{self.code}] {self.message}{suffix}"


@dataclass(frozen=True, slots=True)
class VerificationRuleOutcome:
    declaration: str
    rule: str
    layer: str | None
    boundary: str | None
    context: str | None
    status: str
    issues: tuple[BuildIssue, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "declaration": self.declaration,
            "rule": self.rule,
            "layer": self.layer,
            "boundary": self.boundary,
            "context": self.context,
            "status": self.status,
            "issues": [issue.to_dict() for issue in self.issues],
        }


@dataclass(frozen=True, slots=True)
class VerificationStageOutcome:
    stage: str
    status: str
    detail: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {"stage": self.stage, "status": self.status, "detail": self.detail}


TRuntime = TypeVar("TRuntime", bound="Scope")


@dataclass(frozen=True, slots=True, weakref_slot=True)
class VerificationReport(Generic[TRuntime]):
    """Immutable verification findings with explicit ownership of test runtimes.

    Reading, rendering, or asserting findings never replays compilation or rules.
    Closing the report disposes runtimes it created and prevents further creation;
    findings and captured graphs remain readable. Borrowed parents stay open.
    Manually constructed reports carry findings but no emitted execution plan.
    """

    issues: tuple[BuildIssue, ...] = ()
    checked_roots: int = 0
    complete: bool = field(default=True, kw_only=True)
    requested_roots: int = field(default=0, kw_only=True)
    compiled_roots: int = field(default=0, kw_only=True)
    failed_roots: int = field(default=0, kw_only=True)
    rule_outcomes: tuple[VerificationRuleOutcome, ...] = field(default=(), kw_only=True)
    stage_outcomes: tuple[VerificationStageOutcome, ...] = field(default=(), kw_only=True)
    # Captured reporting context is static and excluded from public report
    # serialization/equality. Mutable runtime ownership is kept separately below.
    _graph: CompiledGraph | None = field(default=None, repr=False, compare=False, kw_only=True)
    _explanations: tuple[CompilationExplanation, ...] = field(default=(), repr=False, compare=False, kw_only=True)
    _evidence: tuple[FailureEvidence | None, ...] = field(default=(), repr=False, compare=False, kw_only=True)

    _runtime: _VerificationRuntime | None = field(default=None, repr=False, compare=False, kw_only=True)

    @property
    def graph(self) -> CompiledGraph | None:
        return self._graph

    @property
    def partial_graph(self) -> PartialGraph | None:
        return None if self._runtime is None else self._runtime.partial_graph

    @property
    def composition(self) -> Composition | None:
        return None if self._runtime is None else self._runtime.composition

    @property
    def emission_complete(self) -> bool:
        return self._runtime is not None and self._runtime._plan is not None

    @property
    def selected_registrations(self) -> tuple[RegistrationInfo, ...] | None:
        if self._runtime is None or self._runtime._plan is None:
            return None
        return self._runtime._plan.selected_registrations

    def selection_census(self, *, all_roots: bool = False, include_deferred: bool = True):
        """Read captured selections, including lower-bound failed attempts."""
        if self._runtime is not None and self._runtime._failed_census is not None:
            return self._runtime._failed_census
        if self.graph is not None:
            return self.graph.selection_census(all_roots=all_roots, include_deferred=include_deferred)
        raise RuntimeError("Verification has no captured selection census")

    def triage_report(self) -> BuildTriage:
        """Group captured findings without repeating verification."""
        if self._runtime is not None and self._runtime._triage is not None:
            return replace(self._runtime._triage, report=self)
        return BuildTriage.from_report(self, evidence=self._evidence, partial_graph=self.partial_graph)

    def create_runtime(self, *, instrumentation: Instrumentation | None = None) -> TRuntime:
        """Create an independent test runtime from the emitted execution plan."""
        from .container import VerificationRuntimeUnavailableError

        if self._runtime is not None and self._runtime._closed:
            raise RuntimeError("Verification report is closed")
        if self._runtime is None or self._runtime._plan is None:
            raise VerificationRuntimeUnavailableError(self)
        return cast(TRuntime, self._runtime.create_runtime(instrumentation=instrumentation))

    def close(self) -> None:
        if self._runtime is not None:
            self._runtime.close()

    async def aclose(self) -> None:
        if self._runtime is not None:
            await self._runtime.aclose()

    def __enter__(self) -> VerificationReport[TRuntime]:
        if self._runtime is not None and self._runtime._closed:
            raise RuntimeError("Verification report is closed")
        return self

    def __exit__(self, *args):
        self.close()

    async def __aenter__(self) -> VerificationReport[TRuntime]:
        return self.__enter__()

    async def __aexit__(self, *args):
        await self.aclose()

    @property
    def errors(self) -> tuple[BuildIssue, ...]:
        return tuple(issue for issue in self.issues if issue.severity is IssueSeverity.error)

    @property
    def warnings(self) -> tuple[BuildIssue, ...]:
        return tuple(issue for issue in self.issues if issue.severity is IssueSeverity.warning)

    @property
    def is_valid(self) -> bool:
        return self.complete and not self.errors

    def to_dict(self) -> dict[str, Any]:
        return {
            "valid": self.is_valid,
            "checked_roots": self.checked_roots,
            "complete": self.complete,
            "requested_roots": self.requested_roots,
            "compiled_roots": self.compiled_roots,
            "failed_roots": self.failed_roots,
            "rule_outcomes": [outcome.to_dict() for outcome in self.rule_outcomes],
            "stage_outcomes": [outcome.to_dict() for outcome in self.stage_outcomes],
            "issues": [issue.to_dict() for issue in self.issues],
        }

    def to_json(self, *, indent: int | None = 2) -> str:
        return json.dumps(self.to_dict(), indent=indent, sort_keys=True)

    def to_sarif(
        self,
        *,
        graph: CompiledGraph | None = None,
        explanations: Iterable[CompilationExplanation] | None = None,
        evidence: Iterable[FailureEvidence | None] | None = None,
        indent: int | None = 2,
    ) -> str:
        """Render SARIF 2.1.0 using captured, optional source evidence.

        Container-created and failed-build reports use their captured graph
        and source evidence automatically. Optional arguments supply context
        for manually constructed reports or override captured context. No
        application code is evaluated; text and JSON shapes remain unchanged.
        """

        from .sarif import report_to_sarif

        return report_to_sarif(
            self,
            graph=self._graph if graph is None else graph,
            explanations=self._explanations if explanations is None else explanations,
            evidence=self._evidence if evidence is None else evidence,
            indent=indent,
        )

    def assert_valid(
        self,
        *,
        graph: CompiledGraph | None = None,
        explanations: Iterable[CompilationExplanation] | None = None,
        evidence: Iterable[FailureEvidence | None] | None = None,
        indent: int | None = 2,
    ) -> None:
        """Raise ``AssertionError`` with SARIF findings when the report is invalid.

        Valid reports, including those with only warnings, return ``None``
        without rendering. Source context captured by the container or build
        failure is included automatically, as for ``to_sarif()``. This check
        remains active when Python assertions are disabled with ``-O``.
        """

        if not self.is_valid:
            raise AssertionError(
                self.to_sarif(graph=graph, explanations=explanations, evidence=evidence, indent=indent)
            )

    def to_text(self) -> str:
        if self.is_valid:
            noun = "root" if self.checked_roots == 1 else "roots"
            heading = f"Container is valid ({self.checked_roots} {noun} checked)."
        else:
            count = len(self.errors)
            noun = "error" if count == 1 else "errors"
            heading = f"Verification {'incomplete' if not self.complete else 'invalid'} with {count} {noun}."
        if not self.issues:
            return heading
        return "\n".join((heading, *(f"- {issue}" for issue in self.issues)))

    def __str__(self) -> str:
        return self.to_text()


@dataclass(frozen=True, slots=True)
class FailureEvidence:
    """Value-free facts captured at a compiler failure site.

    ``identity`` is only used within the current build. It is deliberately
    excluded from serialization: display labels are not safe grouping keys.
    """

    kind: str
    requested_service: str
    reason: str
    boundary: str | None = None
    layer: str | None = None
    parameter: str | None = None
    retaining_ancestor: str | None = None
    offending_dependency: str | None = None
    template: str | None = None
    source_location: SourceLocation | None = None
    cycle: tuple[str, ...] = ()
    attempt_ref: str | None = None
    witness: tuple[str, ...] = ()
    witness_total: int = 0
    witness_omitted: int = 0
    identity: tuple[object, ...] = field(default=(), repr=False, compare=False)
    selection_witness: CandidateDecision | None = None

    def __post_init__(self) -> None:
        total = self.witness_total or len(self.witness)
        if len(self.witness) > 32:
            omitted = len(self.witness) - 32
            object.__setattr__(self, "witness", (*self.witness[:16], *self.witness[-16:]))
            object.__setattr__(self, "witness_omitted", omitted)
        object.__setattr__(self, "witness_total", total)

    def to_dict(self) -> dict[str, object]:
        return {
            "kind": self.kind,
            "requested_service": self.requested_service,
            "reason": self.reason,
            "boundary": self.boundary,
            "layer": self.layer,
            "parameter": self.parameter,
            "retaining_ancestor": self.retaining_ancestor,
            "offending_dependency": self.offending_dependency,
            "template": self.template,
            "source_location": None if self.source_location is None else self.source_location.to_dict(),
            "cycle": list(self.cycle),
            "attempt_ref": self.attempt_ref,
            "witness": list(self.witness),
            "witness_total": self.witness_total,
            "witness_omitted": self.witness_omitted,
            "selection_witness": None if self.selection_witness is None else self.selection_witness.to_dict(),
        }


@dataclass(frozen=True, slots=True)
class TriageGroup:
    """A conservative group of findings with the same captured mechanism."""

    ref: str
    reason: str
    boundary: str | None
    issue_refs: tuple[str, ...]
    affected_roots: tuple[str, ...]
    affected_root_count: int
    affected_roots_omitted: int
    affected_root_count_status: str
    entry_points: tuple[str, ...]
    entry_point_count: int
    entry_points_omitted: int
    entry_points_known: bool
    entry_point_count_status: str
    witnesses: tuple[tuple[str, ...], ...]
    observed_witness_count: int
    witness_paths_omitted: int
    witness_segments_omitted: int
    witness_count_status: str
    attempt_refs: tuple[str, ...]
    attempt_count: int
    attempt_refs_omitted: int
    provenance: tuple[SourceLocation, ...]
    hint: str
    severity: IssueSeverity

    def to_dict(self) -> dict[str, object]:
        return {
            "ref": self.ref,
            "reason": self.reason,
            "boundary": self.boundary,
            "issue_refs": list(self.issue_refs),
            "affected_roots": list(self.affected_roots),
            "affected_root_count": self.affected_root_count,
            "affected_roots_omitted": self.affected_roots_omitted,
            "affected_root_count_status": self.affected_root_count_status,
            "entry_points": list(self.entry_points),
            "entry_point_count": self.entry_point_count,
            "entry_points_omitted": self.entry_points_omitted,
            "entry_points_known": self.entry_points_known,
            "entry_point_count_status": self.entry_point_count_status,
            "witnesses": [list(path) for path in self.witnesses],
            "observed_witness_count": self.observed_witness_count,
            "retained_witness_count": len(self.witnesses),
            "witness_paths_omitted": self.witness_paths_omitted,
            "witness_segments_omitted": self.witness_segments_omitted,
            "witness_count_status": self.witness_count_status,
            "attempt_refs": list(self.attempt_refs),
            "attempt_count": self.attempt_count,
            "attempt_refs_omitted": self.attempt_refs_omitted,
            "provenance": [location.to_dict() for location in self.provenance],
            "hint": self.hint,
            "severity": self.severity.value,
        }


@dataclass(frozen=True, slots=True)
class BuildTriage:
    """Frozen summary of a build report; every finding remains addressable."""

    report: VerificationReport
    groups: tuple[TriageGroup, ...]
    ungrouped_issue_refs: tuple[str, ...]
    evidence: tuple[FailureEvidence | None, ...]
    attempt_count: int = 0
    retained_attempt_count: int = 0
    omitted_attempt_count: int = 0
    incomplete: bool = False
    inconsistent_retries: bool = False
    partial_graph_truncated: bool = False
    issue_boundaries: tuple[str | None, ...] | None = None
    attempt_history_available: bool = False

    def _issue_boundary(self, index: int) -> tuple[str | None, bool]:
        if self.issue_boundaries is not None:
            return self.issue_boundaries[index], True
        fact = self.evidence[index]
        return (None, False) if fact is None else (fact.boundary, True)

    def _affected_root_count(self) -> int:
        return len(
            {
                (self._issue_boundary(index)[0], issue.root)
                for index, issue in enumerate(self.report.issues)
                if issue.root is not None
            }
        )

    def _affected_root_count_status(self) -> str:
        return (
            "lower_bound"
            if any(
                issue.root is None or not self._issue_boundary(index)[1]
                for index, issue in enumerate(self.report.issues)
            )
            else "exact_for_reported_issues"
        )

    @classmethod
    def from_report(
        cls,
        report: VerificationReport,
        *,
        evidence: Iterable[FailureEvidence | None] = (),
        partial_graph: PartialGraph | None = None,
        entry_points: Iterable[str | tuple[str | None, str]] | None = None,
        issue_boundaries: Iterable[str | None] | None = None,
    ) -> BuildTriage:
        """Group supplied evidence without compiling or evaluating application code."""

        captured = tuple(evidence)
        if len(captured) > len(report.issues):
            raise ValueError("More evidence records than report issues")
        captured += (None,) * (len(report.issues) - len(captured))
        captured_boundaries = None if issue_boundaries is None else tuple(issue_boundaries)
        if captured_boundaries is not None and len(captured_boundaries) != len(report.issues):
            raise ValueError("Issue boundary count does not match report issues")
        known_entries = (
            None
            if entry_points is None
            else frozenset((None, entry) if isinstance(entry, str) else entry for entry in entry_points)
        )
        buckets: dict[tuple[object, ...], list[int]] = {}
        ungrouped: list[str] = []
        for index, (issue, fact) in enumerate(zip(report.issues, captured)):
            issue_ref = f"issue:{index + 1}"
            if fact is None or not fact.identity or issue.severity is not IssueSeverity.error:
                ungrouped.append(issue_ref)
                continue
            key = (issue.code, fact.kind, fact.boundary, fact.layer, fact.identity)
            buckets.setdefault(key, []).append(index)
        prepared: list[tuple[tuple[object, ...], TriageGroup]] = []
        for key, indexes in buckets.items():
            first = captured[indexes[0]]
            if first is None:
                raise ValueError("Group is missing its evidence")
            roots = tuple(
                dict.fromkeys(
                    sorted(issue.root for index in indexes if (issue := report.issues[index]).root is not None)
                )
            )
            witnesses_all = tuple(
                dict.fromkeys(
                    fact.witness or report.issues[index].path
                    for index in indexes
                    if (fact := captured[index]) is not None and (fact.witness or report.issues[index].path)
                )
            )
            witnesses = witnesses_all[:8]
            attempts = tuple(
                dict.fromkeys(
                    fact.attempt_ref
                    for index in indexes
                    if (fact := captured[index]) is not None and fact.attempt_ref is not None
                )
            )
            provenance = tuple(
                dict.fromkeys(
                    fact.source_location
                    for index in indexes
                    if (fact := captured[index]) is not None and fact.source_location is not None
                )
            )[:8]
            entries = (
                ()
                if known_entries is None
                else tuple(root for root in roots if (first.boundary, root) in known_entries)
            )
            segments_omitted = sum(fact.witness_omitted for index in indexes if (fact := captured[index]) is not None)
            reason = _triage_reason(first)
            group = TriageGroup(
                "",
                reason,
                first.boundary,
                tuple(f"issue:{index + 1}" for index in indexes),
                roots[:32],
                len(roots),
                max(0, len(roots) - 32),
                "lower_bound"
                if any(report.issues[index].root is None for index in indexes)
                else "exact_for_grouped_issues",
                entries[:32],
                len(entries),
                max(0, len(entries) - 32),
                known_entries is not None,
                "unknown" if known_entries is None else "exact_for_grouped_roots",
                witnesses,
                len(witnesses_all),
                len(witnesses_all) - len(witnesses),
                segments_omitted,
                "lower_bound"
                if segments_omitted or (partial_graph and partial_graph.truncated)
                else "exact_for_captured_issues",
                attempts[:16],
                len(attempts),
                max(0, len(attempts) - 16),
                provenance,
                _triage_hint(first),
                report.issues[indexes[0]].severity,
            )
            prepared.append((key, group))
        # The sort key contains only serialized, semantic labels; the private
        # identity key never appears in an artifact or its report-local refs.
        prepared.sort(
            key=lambda item: (
                0 if item[1].severity is IssueSeverity.error else 1,
                -item[1].affected_root_count,
                item[1].reason,
                item[1].issue_refs[0],
            )
        )
        groups = tuple(replace(group, ref=f"group:{index}") for index, (_, group) in enumerate(prepared, 1))
        graph = partial_graph
        return cls(
            report,
            groups,
            tuple(ungrouped),
            captured,
            0 if graph is None else (graph.total_attempts or len(graph.attempts)),
            0 if graph is None else (graph.retained_attempts or len(graph.attempts)),
            0 if graph is None else graph.omitted_attempts,
            any(item is None or item.witness_omitted for item in captured) or bool(graph and graph.truncated),
            bool(graph and graph.inconsistent_retries),
            bool(graph and graph.truncated),
            captured_boundaries,
            graph is not None,
        )

    def to_dict(self) -> dict[str, object]:
        return {
            "report": self.report.to_dict(),
            "findings": [
                {
                    "ref": f"issue:{index + 1}",
                    "issue": issue.to_dict(),
                    "evidence": None if fact is None else fact.to_dict(),
                    "boundary": self._issue_boundary(index)[0],
                    "boundary_known": self._issue_boundary(index)[1],
                }
                for index, (issue, fact) in enumerate(zip(self.report.issues, self.evidence))
            ],
            "groups": [group.to_dict() for group in self.groups],
            "ungrouped_issue_refs": list(self.ungrouped_issue_refs),
            "issue_count": len(self.report.issues),
            "issue_count_status": "exact",
            "affected_root_count": self._affected_root_count(),
            "affected_root_count_status": self._affected_root_count_status(),
            "attempt_count": self.attempt_count,
            "attempt_history_available": self.attempt_history_available,
            "attempt_count_status": (
                "unknown"
                if self.attempt_count == 0 and self.retained_attempt_count == 0
                else "lower_bound"
                if self.omitted_attempt_count and self.attempt_count == self.retained_attempt_count
                else "exact"
            ),
            "retained_attempt_count": self.retained_attempt_count,
            "omitted_attempt_count": self.omitted_attempt_count,
            "partial_graph_truncated": self.partial_graph_truncated,
            "evidence_incomplete": self.incomplete,
            "inconsistent_retries": self.inconsistent_retries,
        }

    def to_json(self, *, indent: int | None = 2) -> str:
        return json.dumps(self.to_dict(), indent=indent, sort_keys=True)

    def to_text(self, *, detailed: bool = False) -> str:
        roots = self._affected_root_count()
        root_prefix = "at least " if self._affected_root_count_status() == "lower_bound" else ""
        lines = [
            f"Build {'failed' if not self.report.is_valid else 'checked'}: "
            f"{root_prefix}{roots} root failure{'s' if roots != 1 else ''}, {len(self.groups)} triage groups, "
            f"{len(self.ungrouped_issue_refs)} ungrouped findings"
        ]
        if self.inconsistent_retries:
            lines.append("Retry outcomes differed; attempts remain separate.")
        if not self.attempt_history_available:
            lines.append("Attempt history is unavailable; counts do not describe unexamined roots.")
        if self.incomplete:
            lines.append("Evidence is incomplete or truncated; witness counts can be lower bounds.")
        for group in self.groups:
            lines.append(f"\n{group.ref} {group.reason}")
            lines.append(
                f"  Observed in {group.affected_root_count} distinct roots "
                f"({len(group.issue_refs)} findings, {group.attempt_count} attempts)"
            )
            if group.entry_points_known:
                lines.append(f"  {group.entry_point_count} marked entry points affected")
            if group.witnesses:
                lines.append(f"  Example: {' -> '.join(group.witnesses[0])}")
            if group.witness_count_status == "lower_bound":
                lines.append(f"  At least {group.observed_witness_count} witness paths observed")
            if group.provenance:
                source = group.provenance[0]
                lines.append(
                    f"  Declared: {source.path or source.module or 'unknown'}"
                    + (f":{source.line}" if source.line is not None else "")
                )
            lines.append(f"  Inspect: {group.hint}")
            if detailed:
                lines.append(f"  Members: {', '.join(group.issue_refs)}")
                lines.append(
                    f"  Attempts: {', '.join(group.attempt_refs) or 'unknown'}"
                    + (f" (+{group.attempt_refs_omitted} omitted)" if group.attempt_refs_omitted else "")
                )
        for ref in self.ungrouped_issue_refs:
            issue = self.report.issues[int(ref.split(":")[1]) - 1]
            lines.append(f"\n{ref} {issue}")
        return "\n".join(lines)


def _triage_reason(fact: FailureEvidence) -> str:
    if fact.kind == "missing":
        return f"{fact.reason}: {fact.requested_service}" + (
            f" in boundary {fact.boundary}" if fact.boundary else " at root"
        )
    if fact.kind == "captive":
        return f"{fact.retaining_ancestor} retains {fact.offending_dependency}"
    if fact.kind == "cycle":
        return "Cycle: " + " -> ".join(fact.cycle)
    if fact.kind == "generic":
        return f"{fact.reason}: {fact.requested_service} from {fact.template}"
    return f"{fact.reason}: {fact.requested_service}"


def _triage_hint(fact: FailureEvidence) -> str:
    if fact.kind == "budget":
        return "the compilation budget and admitted work; further diagnostic compilation was omitted"
    if fact.kind == "missing":
        if fact.reason == "invisible definition":
            return "Expose and Use declarations for this boundary"
        if fact.reason == "rejected candidates":
            return "the named request, filter, and candidate declarations"
        if fact.reason == "rejected scope slot":
            return "the scope-slot declaration and request filter"
        return "the service registration and its visibility"
    if fact.kind == "captive":
        return "lifespans along this retaining path"
    if fact.kind == "cycle":
        return "the directed dependency sequence"
    return "this declaration and requested specialization"


class PartialState(str, Enum):
    """What compilation established about a diagnostic graph item."""

    complete = "complete"
    failed = "failed"
    rejected = "rejected"
    not_examined = "not-examined"


@dataclass(frozen=True, slots=True)
class PartialNode:
    """A value-free component occurrence captured before a failed build unwinds."""

    id: str
    label: str
    state: PartialState = PartialState.complete
    kind: str | None = None
    lifespan: str | None = None
    issue_code: str | None = None
    declaration_ref: str | None = None
    occurrence_ref: str | None = None

    def to_dict(self) -> dict[str, object]:
        return {
            "id": self.id,
            "label": self.label,
            "state": self.state.value,
            "kind": self.kind,
            "lifespan": self.lifespan,
            "issue_code": self.issue_code,
            "declaration_ref": self.declaration_ref,
            "occurrence_ref": self.occurrence_ref,
        }


@dataclass(frozen=True, slots=True)
class PartialEdge:
    """A structural relationship observed while compiling a failed attempt."""

    source: str | None
    target: str | None
    label: str
    state: PartialState = PartialState.complete
    issue_code: str | None = None
    back_reference: bool = False

    def to_dict(self) -> dict[str, object]:
        return {
            "source": self.source,
            "target": self.target,
            "label": self.label,
            "state": self.state.value,
            "issue_code": self.issue_code,
            "back_reference": self.back_reference,
        }


@dataclass(frozen=True, slots=True)
class CompilationAttempt:
    """One independent compiler attempt; attempts are deliberately never merged."""

    root: str | None
    nodes: tuple[PartialNode, ...] = ()
    edges: tuple[PartialEdge, ...] = ()
    issue_code: str = "compile-error"
    truncated: bool = False
    witness_path: tuple[str, ...] = ()
    succeeded: bool = False
    witness_total: int = 0
    witness_omitted: int = 0
    # Diagnostic correlation only; existing partial-graph serialization stays stable.
    boundary: str | None = field(default=None, repr=False)

    def to_dict(self) -> dict[str, object]:
        return {
            "root": self.root,
            "issue_code": self.issue_code,
            "truncated": self.truncated,
            "witness_path": list(self.witness_path),
            "succeeded": self.succeeded,
            "witness_total": self.witness_total or len(self.witness_path),
            "witness_omitted": self.witness_omitted,
            "nodes": [node.to_dict() for node in self.nodes],
            "edges": [edge.to_dict() for edge in self.edges],
        }


@dataclass(frozen=True, slots=True)
class PartialGraph:
    """Frozen, non-executable, bounded evidence from failed compilation."""

    attempts: tuple[CompilationAttempt, ...]
    inconsistent_retries: bool = False
    truncated: bool = False
    total_attempts: int = 0
    omitted_attempts: int = 0
    retained_attempts: int = 0
    total_roots: int = 0
    retained_roots: int = 0
    omitted_roots: int = 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "title": "Partial diagnostic graph — build failed",
            "attempts": [attempt.to_dict() for attempt in self.attempts],
            "inconsistent_retries": self.inconsistent_retries,
            "truncated": self.truncated,
            "total_attempts": self.total_attempts or len(self.attempts),
            "omitted_attempts": self.omitted_attempts,
            "retained_attempts": self.retained_attempts or len(self.attempts),
            "total_roots": self.total_roots,
            "retained_roots": self.retained_roots,
            "omitted_roots": self.omitted_roots,
        }

    def to_json(self, *, indent: int | None = 2) -> str:
        return json.dumps(self.to_dict(), indent=indent, sort_keys=True)

    def to_text(self) -> str:
        lines = ["Partial diagnostic graph — build failed"]
        if self.inconsistent_retries:
            lines.append("Retry outcomes were inconsistent; attempts are shown separately.")
        for number, attempt in enumerate(self.attempts, 1):
            location = " -> ".join(attempt.witness_path)
            lines.append(
                f"Attempt {number} ({attempt.root or 'pre-graph'}): [{attempt.issue_code}]"
                + (f" path={location}" if location else "")
            )
            for node in attempt.nodes:
                lines.append(f"  {node.id}: {node.label} [{node.state.value}]")
            for edge in attempt.edges:
                source = edge.source or "declaration"
                target = edge.target or "missing"
                lines.append(
                    f"  {source} --{edge.label}--> {target} [{edge.state.value}]"
                    + (f" [{edge.issue_code}]" if edge.issue_code else "")
                    + (" [back-reference]" if edge.back_reference else "")
                )
            if attempt.truncated:
                lines.append("  … capture truncated")
        return "\n".join(lines)

    def to_mermaid(self) -> str:
        def quote(value: str) -> str:
            # Mermaid labels are HTML text; escape every user-controlled value
            # before applying Mermaid's quote/backslash syntax.
            normalized = "".join(
                " " if unicodedata.category(character) in {"Cc", "Zl", "Zp"} else character for character in value
            )
            return escape(normalized, quote=True).replace("\\", "\\\\").replace('"', "&quot;")

        lines = ["---", "title: Partial diagnostic graph — build failed", "---", "flowchart TD"]
        for number, attempt in enumerate(self.attempts, 1):
            prefix = f"a{number}_"
            # Partial node ids are diagnostic data, not Mermaid identifiers.  In
            # particular, a missing dependency's generated id can contain a
            # user-authored parameter name.  Assign opaque renderer ids so that
            # such data can only ever occur in an escaped label.
            node_ids = {node.id: f"{prefix}n{index}" for index, node in enumerate(attempt.nodes)}
            unknown_ids: dict[str, str] = {}

            def rendered_id(node_id: str | None, *, role: str, edge_index: int) -> str:
                if node_id is None:
                    return f"{prefix}failure_{role}_{edge_index}"
                if node_id in node_ids:
                    return node_ids[node_id]
                return unknown_ids.setdefault(node_id, f"{prefix}unknown_{len(unknown_ids)}")

            for node in attempt.nodes:
                lines.append(f'  {node_ids[node.id]}["{quote(node.label)} ({node.state.value})"]')
            for index, edge in enumerate(attempt.edges):
                source = rendered_id(edge.source, role="source", edge_index=index)
                target = rendered_id(edge.target, role="target", edge_index=index)
                if edge.source is None:
                    lines.append(f'  {source}["{quote(edge.issue_code or attempt.issue_code)}"]')
                if edge.target is None:
                    lines.append(f'  {target}["{quote(edge.issue_code or "missing")}"]')
                lines.append(f'  {source} -->|"{quote(edge.label)}"| {target}')
            if not attempt.nodes and not attempt.edges:
                failure = f"{prefix}pregraph"
                path = " -> ".join(attempt.witness_path) or "declaration"
                detail = f"[{attempt.issue_code}] {path}"
                lines.append(f'  {failure}["{quote(detail)}"]')
        return "\n".join(lines)


@dataclass(frozen=True, slots=True)
class OwnershipRecord:
    """One redacted ownership proof for a compiled component occurrence."""

    component: Component
    path: tuple[str, ...]
    cache_owner: RuntimeOwnerKind
    cleanup_owner: RuntimeOwnerKind
    owner_component: Component | None
    reason: str

    def to_dict(self) -> dict[str, Any]:
        owner = self.owner_component
        return {
            "path": list(self.path),
            "service": qualified_name(self.component.service_type),
            "boundary": self.component.boundary,
            "implementation": _implementation_name(self.component),
            "kind": self.component.kind.value,
            "lifespan": self.component.lifespan,
            "cache_owner": self.cache_owner.value,
            "cleanup_owner": self.cleanup_owner.value,
            "owner_component": (
                None
                if owner is None
                else {
                    "service": qualified_name(owner.service_type),
                    "implementation": _implementation_name(owner),
                    "kind": owner.kind.value,
                }
            ),
            "reason": self.reason,
        }


@dataclass(frozen=True, slots=True)
class OwnershipReport:
    """Frozen, value-free proof of the owners selected by compilation."""

    records: tuple[OwnershipRecord, ...]
    issues: tuple[BuildIssue, ...] = ()

    @property
    def is_valid(self) -> bool:
        return not any(issue.severity is IssueSeverity.error for issue in self.issues)

    def to_dict(self) -> dict[str, Any]:
        return {
            "valid": self.is_valid,
            "records": [record.to_dict() for record in self.records],
            "issues": [issue.to_dict() for issue in self.issues],
        }

    def to_json(self, *, indent: int | None = 2) -> str:
        return json.dumps(self.to_dict(), indent=indent, sort_keys=True)

    def to_text(self) -> str:
        lines = [
            f"Ownership is {'valid' if self.is_valid else 'invalid'} "
            f"({len(self.records)} compiled occurrence{'s' if len(self.records) != 1 else ''})."
        ]
        for record in self.records:
            owner = record.cleanup_owner.value
            if record.owner_component is not None:
                owner = f"{owner} via {qualified_name(record.owner_component.service_type)}"
            area = record.component.boundary or "root"
            lines.append(
                f"- {' -> '.join(record.path)} [boundary={area}]: "
                f"cache={record.cache_owner.value}, cleanup={owner}; {record.reason}"
            )
        lines.extend(f"- {issue}" for issue in self.issues)
        return "\n".join(lines)

    def __str__(self) -> str:
        return self.to_text()


ValidationRule: TypeAlias = Callable[["ValidationContext"], Iterable[BuildIssue]]


@dataclass(frozen=True, slots=True)
class TypeAst:
    """Source and parsed class definition for one inspectable Python type."""

    filename: str
    first_line: int
    source: str
    node: ast.ClassDef


class _DiagnosticNames:
    """One compilation's identity snapshots and canonical immutable labels.

    Source references prevent recycled identities from reusing unrelated labels.
    Only the compiler owns this cache; frozen diagnostics keep strings, not it or
    its sources. No user hashing/equality or process-wide interning is involved.
    """

    def __init__(self) -> None:
        self._sources: dict[int, tuple[Any, str]] = {}
        self._strings: dict[str, str] = {}

    def __call__(self, value: Any) -> str:
        cached = self._sources.get(id(value))
        if cached is not None:
            return cached[1]
        rendered = _render_qualified_name(value, self)
        # A Literal string or unusual type metadata can be a str subclass.
        # Dictionary keys must be exact strings to avoid user hash/equality.
        rendered = str.__str__(rendered)
        label = self._strings.setdefault(rendered, rendered)
        self._sources[id(value)] = value, label
        return label


def qualified_name(value: Any) -> str:
    """Return a deterministic display identity without using object reprs."""

    return _render_qualified_name(value, qualified_name)


def _render_qualified_name(value: Any, render_name: Callable[[Any], str]) -> str:
    if value is None or value is type(None):
        return "None"
    if isinstance(value, TypeVar):
        return f"TypeVar({value.__name__})"
    if is_type_alias(value):
        return alias_label(value)
    if is_new_type(value):
        module = getattr(value, "__module__", None)
        name = getattr(value, "__qualname__", None) or getattr(value, "__name__", None)
        if isinstance(name, str) and isinstance(module, str | type(None)):
            return name if module in (None, "builtins") else f"{module}.{name}"
    origin = get_origin(value)
    arguments = get_args(value)
    if origin is Literal:

        def literal_label(item: Any) -> str:
            # Preserve beta's existing manifest spelling (notably
            # ``typing.Literal[alpha]``) while only formatting exact built-ins.
            if item is None:
                return "None"
            item_type = type(item)
            if item_type in (str,):
                return item
            if item_type in (bool, int, float):
                return str(item)
            if item_type in (bytes,):
                return bytes.__repr__(item)
            if isinstance(item, Enum):
                return f"{render_name(type(item))}.{item.name}"
            return render_name(type(item))

        return f"typing.Literal[{', '.join(literal_label(item) for item in arguments)}]"
    if origin in (Union, UnionType):
        rendered = ", ".join(sorted(render_name(argument) for argument in arguments))
        return f"typing.Union[{rendered}]"
    if origin is not None:
        rendered = ", ".join(render_name(argument) for argument in arguments)
        return f"{render_name(origin)}[{rendered}]"
    if isinstance(value, type) or inspect.isroutine(value):
        if (label := _default_dependency_label(value)) is not None:
            return label
        module = getattr(value, "__module__", None)
        qualname = getattr(value, "__qualname__", None) or getattr(value, "__name__", None)
        if isinstance(qualname, str) and isinstance(module, str | type(None)):
            return qualname if module in (None, "builtins") else f"{module}.{qualname}"
    # Do not fall back to ``str(value)``/``repr(value)``: user-authored
    # objects can run code, throw, or disclose configured values there.
    value_type = type(value)
    return f"{value_type.__module__}.{value_type.__qualname__}"


@dataclass(frozen=True, slots=True)
class GraphRoot:
    """One compiled root occurrence and the request that selects it."""

    requested_type: Any
    component: Component
    area: str | None = None
    resolvable: bool = True

    @property
    def boundary(self) -> str | None:
        return self.component.boundary


def _issue_path_name(component: Component, name: Callable[[Any], str] = qualified_name) -> str:
    if component.kind in (ComponentKind.decorator, ComponentKind.pre_configuration):
        return name(component.implementation)
    return name(component.service_type)


@dataclass(frozen=True, slots=True)
class GraphVisit:
    """One occurrence and its path while walking a compiled graph."""

    root: GraphRoot
    components: tuple[Component, ...]
    _graph_identity: object | None = field(default=None, repr=False, compare=False, kw_only=True)

    def __post_init__(self) -> None:
        if not self.components:
            raise ValueError("A graph visit requires at least one component")

    @property
    def component(self) -> Component:
        return self.components[-1]

    @property
    def root_name(self) -> str:
        return qualified_name(self.root.requested_type)

    @property
    def boundary(self) -> str | None:
        """The defining boundary of the visited occurrence."""

        return self.component.boundary

    @property
    def path(self) -> tuple[str, ...]:
        return tuple(_issue_path_name(component) for component in self.components)

    def issue(
        self,
        code: str,
        message: str,
        *,
        severity: IssueSeverity = IssueSeverity.error,
    ) -> BuildIssue:
        """Create a structured issue located at this graph occurrence."""

        return BuildIssue(
            code=code,
            severity=severity,
            message=message,
            root=self.root_name,
            path=self.path,
            _occurrence_path=tuple(component.occurrence_id for component in self.components),
            _graph_identity=self._graph_identity,
        )


def _implementation_name(component: Component) -> str:
    if component.activation in (ComponentActivation.instance, ComponentActivation.supplied):
        return qualified_name(component.implementation_type)
    return qualified_name(component.implementation)


def _component_description(component: Component) -> str:
    service = qualified_name(component.service_type)
    implementation = _implementation_name(component)
    target = service if implementation == service else f"{service} -> {implementation}"
    details = [component.kind.value, component.activation.value, component.lifespan]
    if component.name is not None:
        details.append(f'name="{component.name}"')
    if component.position is not None:
        details.append(f"position={component.position}")
    if component.requires_async:
        details.append("async")
    if component.manages_cleanup:
        details.append("cleanup")
    if component.scope_policy == "task_per_call":
        details.append("scope=task_per_call")
    if component.provider_mode is not None:
        details.append(f"provider={component.provider_mode}")
    if component.boundary is not None:
        details.append(f"boundary={component.boundary}")
    return f"{target} [{', '.join(details)}]"


def _dependency_relationship(component: Component) -> str:
    parent = component.parent
    boundary = ""
    if parent is not None and parent.boundary != component.boundary:
        source = component.boundary or "root"
        boundary = f" via boundary:{source}"
    if component.parent is not None and component.parent.kind is ComponentKind.per_call_handle:
        return f"activates on each method call{boundary}"
    if component.parent is not None and component.parent.kind in (
        ComponentKind.provider,
        ComponentKind.managed_provider,
    ):
        return f"provides on demand{boundary}"
    if component.argument is None:
        return f"depends on{boundary}"
    return f"depends on: {component.argument}{boundary}"


_DECORATOR_RELATIONSHIP = "decorated by"
_PRE_CONFIGURATION_RELATIONSHIP = "pre-configured by"


def _node_dict(
    component: Component,
    path: str,
    order: int,
    owner_paths: dict[int, str],
) -> dict[str, Any]:
    owner_paths[component.occurrence_id] = path
    metadata: dict[str, Any] = {
        "path": path,
        "order": order,
        "argument": component.argument,
        "boundary": component.boundary,
        "source_boundary": (
            component.boundary
            if component.parent is not None and component.parent.boundary != component.boundary
            else None
        ),
        "service": qualified_name(component.service_type),
        "implementation": _implementation_name(component),
        "implementation_type": qualified_name(component.implementation_type),
        "kind": component.kind.value,
        "activation": component.activation.value,
        "lifespan": component.lifespan,
        "name": component.name,
        "position": component.position,
        "tags": [
            {"name": tag.name, "value": tag.value}
            for tag in sorted(component.tags, key=lambda item: (item.name, item.value or ""))
        ],
        "requires_async": component.requires_async,
        "manages_cleanup": component.manages_cleanup,
        "cache_owner": component.cache_owner.value,
        "cleanup_owner": component.cleanup_owner.value,
        "owner_path": (
            None if component.owner_occurrence_id is None else owner_paths.get(component.owner_occurrence_id)
        ),
    }
    if component.kind in (ComponentKind.provider, ComponentKind.managed_provider):
        metadata["provider_mode"] = component.provider_mode
        metadata["deferred_target"] = (
            qualified_name(component.dependencies[0].service_type) if component.dependencies else None
        )
    if component.kind is ComponentKind.managed_provider:
        metadata["scope_policy"] = "per_call"
    if component.kind is ComponentKind.per_call_handle:
        metadata["scope_policy"] = component.scope_policy
        metadata["deferred_target"] = (
            qualified_name(component.dependencies[0].service_type) if component.dependencies else None
        )
    if component.kind is ComponentKind.provider_map:
        metadata["provider_mode"] = component.provider_mode
        metadata["key_type"] = qualified_name(get_args(component.service_type)[0])
    metadata["dependencies"] = [
        _node_dict(
            child,
            f"{path}/dependency:{child.argument or index}:{index}",
            index,
            owner_paths,
        )
        for index, child in enumerate(component.dependencies)
    ]
    metadata["decorators"] = [
        _node_dict(decorator, f"{path}/decorator:{index}", index, owner_paths)
        for index, decorator in enumerate(component.decorators)
    ]
    metadata["pre_configurations"] = [
        _node_dict(configuration, f"{path}/pre_configuration:{index}", index, owner_paths)
        for index, configuration in enumerate(component.pre_configurations)
    ]
    return metadata


@dataclass(frozen=True, slots=True)
class GraphChange:
    """One manifest node whose semantic metadata changed."""

    path: str
    before: dict[str, Any]
    after: dict[str, Any]
    category: str = "component-changed"
    risk: str = "unknown"

    def to_dict(self) -> dict[str, Any]:
        return {
            "path": self.path,
            "before": self.before,
            "after": self.after,
            "category": self.category,
            "risk": self.risk,
        }


@dataclass(frozen=True, slots=True)
class GraphDiff:
    """Semantic differences between two graph manifests."""

    added: tuple[str, ...] = ()
    removed: tuple[str, ...] = ()
    changed: tuple[GraphChange, ...] = ()
    semantic_changes: tuple[SemanticGraphChange, ...] = ()
    _legacy_semantic_changes: tuple[GraphChange, ...] = field(default=(), repr=False, compare=False, kw_only=True)

    @property
    def is_empty(self) -> bool:
        return not (self.added or self.removed or self.changed or self.semantic_changes)

    def to_dict(self) -> dict[str, Any]:
        return {
            "same": self.is_empty,
            "added": list(self.added),
            "removed": list(self.removed),
            "changed": [change.to_dict() for change in self.changed],
            "semantic_changes": [change.to_dict() for change in self._legacy_semantic_changes],
        }

    def to_json(self, *, indent: int | None = 2) -> str:
        return json.dumps(self.to_dict(), indent=indent, sort_keys=True)

    def to_semantic_dict(self) -> dict[str, Any]:
        """Classified changes; the raw diff's serialization stays unchanged."""

        return {"same": self.is_empty, "changes": [change.to_dict() for change in self.semantic_changes]}

    def to_semantic_json(self, *, indent: int | None = 2) -> str:
        return json.dumps(self.to_semantic_dict(), indent=indent, sort_keys=True)

    def to_semantic_text(self) -> str:
        from .semantic_diff import semantic_text

        return semantic_text(self.semantic_changes)

    def evaluate(self, policy: DiffPolicy) -> DiffPolicyReport:
        from .semantic_diff import evaluate

        return evaluate(self.semantic_changes, policy)

    def to_text(self) -> str:
        if self.is_empty:
            return "Dependency graph is unchanged."
        lines = ["Dependency graph changed:"]
        lines.extend(f"+ {path}" for path in self.added)
        lines.extend(f"- {path}" for path in self.removed)
        lines.extend(
            (
                f"~ {change.path}"
                if change.category == "component-changed"
                else f"! {change.category} [{change.risk}] {change.path}"
            )
            for change in self.changed
        )
        return "\n".join(lines)

    def __str__(self) -> str:
        return self.to_text()


def _flatten_nodes(roots: Iterable[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    flattened: dict[str, dict[str, Any]] = {}

    def visit(node: dict[str, Any]) -> None:
        children = {key: node.get(key, []) for key in ("dependencies", "decorators", "pre_configurations")}
        flattened[node["path"]] = {
            key: value for key, value in node.items() if key not in ("dependencies", "decorators", "pre_configurations")
        }
        for values in children.values():
            for child in values:
                visit(child)

    for root in roots:
        visit(root)
    return flattened


@dataclass(frozen=True, slots=True)
class GraphManifest:
    """Deterministic serialized component graph; unversioned in this prerelease."""

    data: dict[str, Any]
    _entrypoint_paths: Mapping[str, tuple[str, ...]] | None = field(
        default=None, repr=False, compare=False, kw_only=True
    )
    _reachable_root_paths: frozenset[str] | None = field(default=None, repr=False, compare=False, kw_only=True)

    @property
    def fingerprint(self) -> str:
        payload = json.dumps(self.data, separators=(",", ":"), sort_keys=True).encode()
        return hashlib.sha256(payload).hexdigest()

    def to_dict(self) -> dict[str, Any]:
        return json.loads(json.dumps(self.data))

    def to_json(self, *, indent: int | None = 2) -> str:
        return json.dumps(self.data, indent=indent, sort_keys=True)

    @classmethod
    def from_json(cls, value: str) -> GraphManifest:
        data = json.loads(value)
        if not isinstance(data, dict):
            raise ValueError("A graph manifest must be a JSON object")
        from .semantic_diff import validate_manifest

        validate_manifest(data)
        return cls(data)

    def diff(self, baseline: GraphManifest) -> GraphDiff:
        from .semantic_diff import classify, validate_manifest

        validate_manifest(self.data)
        validate_manifest(baseline.data)
        current_nodes = _flatten_nodes(self.data.get("roots", ()))
        baseline_nodes = _flatten_nodes(baseline.data.get("roots", ()))
        current_paths = set(current_nodes)
        baseline_paths = set(baseline_nodes)
        shared = current_paths & baseline_paths
        semantic: list[GraphChange] = []
        current_boundaries = {item["name"]: item for item in self.data.get("boundaries", ()) if "name" in item}
        baseline_boundaries = {item["name"]: item for item in baseline.data.get("boundaries", ()) if "name" in item}
        for name in sorted(current_boundaries.keys() - baseline_boundaries.keys()):
            item = current_boundaries[name]
            risk = "low" if not item.get("uses") and not item.get("exposures") else "medium"
            semantic.append(GraphChange(f"boundary:{name}", {}, item, "boundary-added", risk))
        for name in sorted(baseline_boundaries.keys() - current_boundaries.keys()):
            semantic.append(GraphChange(f"boundary:{name}", baseline_boundaries[name], {}, "boundary-removed", "high"))
        for name in sorted(current_boundaries.keys() & baseline_boundaries.keys()):
            current = current_boundaries[name]
            previous = baseline_boundaries[name]
            current_uses = {json.dumps(item, sort_keys=True) for item in current.get("uses", ())}
            previous_uses = {json.dumps(item, sort_keys=True) for item in previous.get("uses", ())}
            for value in sorted(current_uses - previous_uses):
                semantic.append(
                    GraphChange(
                        f"boundary:{name}:use",
                        {},
                        json.loads(value),
                        "boundary-use-added",
                        "high",
                    )
                )
            for value in sorted(previous_uses - current_uses):
                semantic.append(
                    GraphChange(
                        f"boundary:{name}:use",
                        json.loads(value),
                        {},
                        "boundary-use-removed",
                        "high",
                    )
                )
            current_exposures = {json.dumps(item, sort_keys=True) for item in current.get("exposures", ())}
            previous_exposures = {json.dumps(item, sort_keys=True) for item in previous.get("exposures", ())}
            for value in sorted(current_exposures - previous_exposures):
                semantic.append(
                    GraphChange(
                        f"boundary:{name}:exposure",
                        {},
                        json.loads(value),
                        "boundary-exposure-added",
                        "medium",
                    )
                )
            for value in sorted(previous_exposures - current_exposures):
                semantic.append(
                    GraphChange(
                        f"boundary:{name}:exposure",
                        json.loads(value),
                        {},
                        "boundary-exposure-removed",
                        "high",
                    )
                )
        for path in sorted(shared):
            before_boundary = baseline_nodes[path].get("boundary")
            after_boundary = current_nodes[path].get("boundary")
            if before_boundary != after_boundary:
                semantic.append(
                    GraphChange(
                        path,
                        {"boundary": before_boundary},
                        {"boundary": after_boundary},
                        "boundary-component-moved",
                        "high",
                    )
                )

        def boundary_bypasses(data: dict[str, Any]) -> dict[str, dict[str, Any]]:
            contracts = {item["name"]: item for item in data.get("boundaries", ()) if "name" in item}
            bypasses: dict[str, dict[str, Any]] = {}

            def identity(node: dict[str, Any]) -> tuple[Any, Any, str]:
                tags = json.dumps(node.get("tags", ()), sort_keys=True)
                return node.get("service"), node.get("name"), tags

            def declared(item: dict[str, Any], node: dict[str, Any]) -> bool:
                service, name, tags = identity(node)
                return (
                    item.get("service") == service
                    and item.get("name") == name
                    and json.dumps(item.get("tags", ()), sort_keys=True) == tags
                )

            def visit(node: dict[str, Any], consumer: str | None) -> None:
                source = node.get("boundary")
                if consumer != source and consumer is not None:
                    uses = contracts.get(consumer, {}).get("uses", ())
                    expected_source = source or "root"
                    if not any(item.get("source") == expected_source and declared(item, node) for item in uses):
                        bypasses[node.get("path", "unknown")] = node
                elif consumer is None and source is not None:
                    exposures = contracts.get(source, {}).get("exposures", ())
                    if not any(declared(item, node) for item in exposures):
                        bypasses[node.get("path", "unknown")] = node
                for key in ("dependencies", "decorators", "pre_configurations"):
                    for child in node.get(key, ()):
                        visit(child, source)

            for root in data.get("roots", ()):
                # A graph root is a visibility projection, not a dependency
                # edge; validate crossings below that root only.
                for key in ("dependencies", "decorators", "pre_configurations"):
                    for child in root.get(key, ()):
                        visit(child, root.get("boundary"))
            return bypasses

        current_bypasses = boundary_bypasses(self.data)
        baseline_bypasses = boundary_bypasses(baseline.data)
        for path in sorted(current_bypasses.keys() - baseline_bypasses.keys()):
            semantic.append(
                GraphChange(
                    path,
                    {},
                    current_bypasses[path],
                    "boundary-bypassed",
                    "critical",
                )
            )

        node_changes = tuple(
            GraphChange(path, baseline_nodes[path], current_nodes[path])
            for path in sorted(shared)
            if baseline_nodes[path] != current_nodes[path]
        )
        return GraphDiff(
            added=tuple(sorted(current_paths - baseline_paths)),
            removed=tuple(sorted(baseline_paths - current_paths)),
            changed=(*node_changes, *semantic),
            semantic_changes=classify(
                current_nodes,
                baseline_nodes,
                self.data,
                baseline.data,
                tuple(semantic),
                entrypoint_paths=self._entrypoint_paths,
                reachable_root_paths=self._reachable_root_paths,
            ),
            _legacy_semantic_changes=tuple(semantic),
        )


if TYPE_CHECKING:
    from ._decorator_templates import RegistrationInfo
    from .container import Composition, Scope, _VerificationRuntime
    from .instrumentation import Instrumentation
    from .warmup import WarmupPlanInfo


@dataclass(frozen=True, slots=True)
class _OccurrencePaths:
    first: Mapping[int, str]
    # Argument evidence historically uses the last path in the all-root view.
    # Most occurrences have one path; retain only the alternatives here.
    alternate_last: Mapping[int, str]


class _CompiledSelectionDecision(CandidateDecision):
    """Identity/origin facts without optional selection-policy history."""

    __slots__ = ()

    def __getattribute__(self, name: str) -> Any:
        if name in ("preferences", "parent_precedence", "template"):
            raise ValueError("diagnostics-disabled: use verify() to inspect selection-policy history")
        return super().__getattribute__(name)

    def __repr__(self) -> str:
        return f"Compiled selection {self.component_id} ({', '.join(self.reason_codes)}; origin={self.origin!r})"

    def __eq__(self, other: object) -> bool:
        if not isinstance(other, _CompiledSelectionDecision):
            return NotImplemented
        return (self.component_id, self.outcome, self.reason_codes, self.origin) == (
            other.component_id,
            other.outcome,
            other.reason_codes,
            other.origin,
        )

    def __hash__(self) -> int:
        return hash((self.component_id, self.outcome, self.reason_codes, self.origin))


class _CapturedSelectionFacts(CompilationExplanation):
    """Selected structural facts without a captured predicate history."""

    __slots__ = ()

    def __repr__(self) -> str:
        return f"Selection facts for {self.subject} (full diagnostics not recorded; use verify())"

    def __eq__(self, other: object) -> bool:
        if not isinstance(other, _CapturedSelectionFacts) or type(self) is not type(other):
            return NotImplemented
        return (self.subject, self.selected, self.rejected) == (other.subject, other.selected, other.rejected)

    def __hash__(self) -> int:
        return hash((self.subject, self.selected, self.rejected))

    def __getattribute__(self, name: str) -> Any:
        if name == "path":
            raise ValueError("diagnostics-disabled: use verify() to inspect explanation paths")
        return super().__getattribute__(name)


class _SelectionExplanation(_CapturedSelectionFacts):
    __slots__ = ()

    def __getattribute__(self, name: str) -> Any:
        if name == "rejected":
            raise ValueError("diagnostics-disabled: use verify() to inspect candidate history")
        return super().__getattribute__(name)

    def __eq__(self, other: object) -> bool:
        if not isinstance(other, _SelectionExplanation):
            return NotImplemented
        return self.subject == other.subject and self.selected == other.selected

    def __hash__(self) -> int:
        return hash((self.subject, self.selected))


class _InspectionLifetime:
    """Weakly track one build's inspection views without hashing their contents."""

    def __init__(self) -> None:
        self.views: dict[int, weakref.ReferenceType[CompiledGraph]] = {}

    def track(self, graph: CompiledGraph) -> None:
        lifetime = weakref.ref(self)
        identity = id(graph)

        def released(reference: weakref.ReferenceType[CompiledGraph]) -> None:
            owner = lifetime()
            if owner is not None:
                owner.views.pop(identity, None)

        self.views[identity] = weakref.ref(graph, released)

    def expire(self) -> None:
        for reference in tuple(self.views.values()):
            graph = reference()
            if graph is None:
                continue
            object.__setattr__(graph, "explain_metadata_enabled", False)
            for item in fields(graph):
                if item.name in (
                    "explain_metadata_enabled",
                    "diagnostics_enabled",
                    "build_args",
                    "_inspection_lifetime",
                ):
                    continue
                value = object.__getattribute__(graph, item.name)
                if isinstance(value, Mapping):
                    object.__setattr__(graph, item.name, MappingProxyType({}))
                elif isinstance(value, tuple):
                    object.__setattr__(graph, item.name, ())
                elif isinstance(value, frozenset):
                    object.__setattr__(graph, item.name, frozenset())
                elif isinstance(value, list):
                    value.clear()
                else:
                    object.__setattr__(graph, item.name, None)
        self.views.clear()


@dataclass(frozen=True, slots=True, weakref_slot=True)
class CompiledGraph:
    """Read-only view and renderer for compiled root component plans."""

    roots: tuple[GraphRoot, ...]
    explain_metadata_enabled: bool = field(default=True, compare=False, kw_only=True)
    diagnostics_enabled: bool = field(default=True, compare=False, kw_only=True)
    _fallback_ids: frozenset[str] = field(default=frozenset(), compare=False, repr=False, kw_only=True)
    _occurrence_origins: Mapping[int, DefinitionOrigin] = field(
        default_factory=lambda: MappingProxyType({}), compare=False, repr=False, kw_only=True
    )
    entrypoints: tuple[GraphRoot, ...] = ()
    boundaries: tuple[dict[str, Any], ...] = ()
    build_args: Mapping[str, Any] = field(default_factory=lambda: MappingProxyType({}), compare=False, repr=False)
    _root_candidates: Mapping[Any, tuple[_CandidateRecord, ...]] = field(
        default_factory=lambda: MappingProxyType({}), compare=False, repr=False
    )
    _known_root_selections: Mapping[tuple[str | None, Any, int], CompilationExplanation] = field(
        default_factory=lambda: MappingProxyType({}), compare=False, repr=False
    )
    _census_root_selections: tuple[tuple[str | None, CompilationExplanation], ...] = field(
        default=(), compare=False, repr=False
    )
    _occurrence_explanations: Mapping[int, CompilationExplanation] = field(
        default_factory=lambda: MappingProxyType({}), compare=False, repr=False
    )
    _occurrence_layers: Mapping[int, str] = field(
        default_factory=lambda: MappingProxyType({}), compare=False, repr=False
    )
    _parameter_explanations: Mapping[int, Mapping[str, ParameterExplanation]] = field(
        default_factory=lambda: MappingProxyType({}), compare=False, repr=False
    )
    _generic_explanations: Mapping[int, GenericBindingExplanation] = field(
        default_factory=lambda: MappingProxyType({}), compare=False, repr=False
    )
    _template_source_decisions: tuple[TemplateSourceDecision, ...] = field(default=(), compare=False, repr=False)
    _decorator_explanations: Mapping[int, _DecoratorExplanation] = field(
        default_factory=lambda: MappingProxyType({}), compare=False, repr=False
    )
    _census_definitions: tuple[Any, ...] = field(default=(), compare=False, repr=False)
    _census_sources: Mapping[str, str] = field(default_factory=lambda: MappingProxyType({}), compare=False, repr=False)
    _census_ids: Mapping[str, str] = field(default_factory=lambda: MappingProxyType({}), compare=False, repr=False)
    warmup_plans: tuple[WarmupPlanInfo, ...] = field(default=(), compare=False, repr=False)
    _component_membership_cache: list[tuple[tuple[GraphRoot, ...], frozenset[int]]] = field(
        default_factory=list, compare=False, repr=False, kw_only=True
    )
    _manifest_cache: dict[bool, GraphManifest] = field(default_factory=dict, compare=False, repr=False)
    _ownership_report_cache: list[OwnershipReport] = field(default_factory=list, compare=False, repr=False)
    _occurrence_paths_cache: dict[bool, _OccurrencePaths] = field(default_factory=dict, compare=False, repr=False)
    _analysis_index_cache: Any | None = field(default=None, compare=False, repr=False)
    _inspection_lifetime: _InspectionLifetime = field(
        default_factory=_InspectionLifetime, compare=False, repr=False, kw_only=True
    )

    def __post_init__(self) -> None:
        # dataclasses.replace deliberately shares this lifetime for boundary and
        # warmup views. Weak references never own views or invoke graph equality.
        self._inspection_lifetime.track(self)

    def __getattribute__(self, name: str) -> Any:
        if not name.startswith("_") and name != "explain_metadata_enabled":
            if not object.__getattribute__(self, "explain_metadata_enabled"):
                raise RuntimeError("explain-metadata-disabled: this build-time inspection graph has expired")
        return object.__getattribute__(self, name)

    def selection_census(self, *, all_roots: bool = False, include_deferred: bool = True):
        """Summarize recorded declaration selections in the chosen compiled view."""

        from .selection_census import selection_census

        self._require_diagnostics()
        return selection_census(self, all_roots=all_roots, include_deferred=include_deferred)

    def _require_component(self, component: Component) -> None:
        if self.roots and component._graph is not self.roots[0].component._graph:
            raise ValueError("explain-path-not-found: the component belongs to a different compiled graph")
        if not self._component_membership_cache or self._component_membership_cache[0][0] is not self.roots:
            self._component_membership_cache[:] = [
                (self.roots, frozenset(visit.component.occurrence_id for visit in self.walk()))
            ]
        if component.occurrence_id not in self._component_membership_cache[0][1]:
            raise ValueError("explain-path-not-found: the component does not belong to this compiled graph")

    def _require_diagnostics(self) -> None:
        if not self.diagnostics_enabled:
            raise ValueError("diagnostics-disabled: use verify() to inspect captured compiler evidence")

    def ownership_report(self) -> OwnershipReport:
        """Return the immutable ownership proof compiled for every graph occurrence."""

        if self._ownership_report_cache:
            return self._ownership_report_cache[0]
        components = {visit.component.occurrence_id: visit.component for visit in self.walk()}
        report = OwnershipReport(
            tuple(
                OwnershipRecord(
                    component=visit.component,
                    path=visit.path,
                    cache_owner=visit.component.cache_owner,
                    cleanup_owner=visit.component.cleanup_owner,
                    owner_component=components.get(visit.component.owner_occurrence_id),
                    reason=visit.component.ownership_reason,
                )
                for visit in self.walk()
            ),
            (),
        )
        self._ownership_report_cache.append(report)
        return report

    def analysis_index(self):
        """Return the lazily built reverse graph analysis index."""

        from .graph_analysis import graph_index

        return graph_index(self)

    def dependents(
        self,
        target: Any,
        *,
        match: Literal["occurrence", "registration"] = "registration",
        name: str | None = None,
        include_deferred: bool = False,
    ):
        """Summarize roots and consumers affected by a compiled target."""

        from .graph_analysis import dependency_impact

        return dependency_impact(self, target, match=match, name=name, include_deferred=include_deferred)

    def paths_between(
        self,
        root: Any,
        dependency: Any,
        *,
        match: Literal["occurrence", "registration"] = "registration",
        include_deferred: bool = True,
        max_paths: int = 100,
    ):
        """Return bounded concrete paths between a root and dependency."""

        from .graph_analysis import paths_between

        return paths_between(
            self,
            root,
            dependency,
            match=match,
            include_deferred=include_deferred,
            max_paths=max_paths,
        )

    def shared_dependencies(
        self,
        first_root: Any,
        second_root: Any,
        *,
        match: Literal["occurrence", "registration"] = "registration",
        include_deferred: bool = True,
    ):
        """Return dependencies shared by two compiled roots."""

        from .graph_analysis import shared_dependencies

        return shared_dependencies(
            self,
            first_root,
            second_root,
            match=match,
            include_deferred=include_deferred,
        )

    def sharing_report(self, target: Any | None = None):
        """Return static cache-sharing groups for compiled occurrences."""

        from .graph_analysis import sharing_report

        return sharing_report(self, target)

    def activation_report(
        self,
        target: Any,
        *,
        scenario: Literal["cold", "warm_singletons", "warm_scope"] = "cold",
    ):
        """Return static activation obligations for a compiled root."""

        from .graph_analysis import activation_report

        return activation_report(self, target, scenario=scenario)

    def _component_paths(self, *, all_roots: bool) -> dict[str, Component]:
        counters: dict[tuple[str, str | None], int] = {}
        paths: dict[str, Component] = {}

        def visit(component: Component, path: str) -> None:
            paths[path] = component
            for index, child in enumerate(component.dependencies):
                visit(child, f"{path}/dependency:{child.argument or index}:{index}")
            for index, decorator in enumerate(component.decorators):
                visit(decorator, f"{path}/decorator:{index}")
            for index, configuration in enumerate(component.pre_configurations):
                visit(configuration, f"{path}/pre_configuration:{index}")

        for root in self._selected_roots(all_roots):
            requested = qualified_name(root.requested_type)
            selector = (requested, root.component.name)
            candidate = counters.get(selector, 0)
            counters[selector] = candidate + 1
            name = root.component.name or "default"
            visit(root.component, f"root:{requested}:{name}:{candidate}")
        return paths

    def component_at_path(self, path: str, *, all_roots: bool = False) -> Component:
        """Return the occurrence identified by a current manifest path."""

        if not isinstance(path, str) or not path:
            raise ValueError("explain-path-not-found: a non-empty manifest path is required")
        component = self._component_paths(all_roots=all_roots).get(path)
        if component is None:
            raise ValueError(f"explain-path-not-found: {path!r} is not in the current graph manifest")
        return component

    def _occurrence_paths(self, *, all_roots: bool) -> _OccurrencePaths:
        # Without entrypoints the two views are identical, including root order.
        view = all_roots or not self.entrypoints
        cached = self._occurrence_paths_cache.get(view)
        if cached is not None:
            return cached
        first: dict[int, str] = {}
        alternate_last: dict[int, str] = {}
        for path, component in self._component_paths(all_roots=view).items():
            occurrence = component.occurrence_id
            if occurrence in first:
                alternate_last[occurrence] = path
            else:
                first[occurrence] = path
        paths = _OccurrencePaths(MappingProxyType(first), MappingProxyType(alternate_last))
        self._occurrence_paths_cache[view] = paths
        return paths

    def _path_for_component(self, component: Component) -> tuple[str, ...]:
        if self.roots and component._graph is not self.roots[0].component._graph:
            raise ValueError("explain-path-not-found: the component belongs to a different compiled graph")
        for all_roots in (False, True):
            path = self._occurrence_paths(all_roots=all_roots).first.get(component.occurrence_id)
            if path is not None:
                return tuple(path.split("/"))
        raise ValueError("explain-path-not-found: the component does not belong to this compiled graph")

    @staticmethod
    def _decision(
        record: _CandidateRecord,
        outcome: DecisionOutcome,
        code: str,
        reason: str,
    ) -> CandidateDecision:
        extra_codes = tuple(item for item in record.decision.reason_codes if item != "registration-eligible")
        return CandidateDecision(
            component_id=record.decision.component_id,
            outcome=outcome,
            reason_codes=(code, *extra_codes),
            reason=f"{reason}; {record.decision.reason}" if extra_codes else reason,
            origin=record.decision.origin,
        )

    def _root_explanation(
        self,
        service_type: Any,
        filter: ComponentFilter,
    ) -> CompilationExplanation:
        collection_type = get_origin(service_type)
        collection_arguments = get_args(service_type)
        is_collection = collection_type in (list, tuple, set) and bool(collection_arguments)
        candidate_type = collection_arguments[0] if is_collection else service_type
        records = self._root_candidates.get(candidate_type)
        if records is None:
            raise ValueError(f"explain-service-not-found: {qualified_name(service_type)} is not a compiled root")

        selected: list[CandidateDecision] = []
        rejected: list[CandidateDecision] = []
        if filter is default_component_filter:
            for record in records:
                if not record.eligible:
                    rejected.append(record.decision)
                elif record.component.name is None:
                    outcome = DecisionOutcome.included if is_collection else DecisionOutcome.selected
                    code = "included-collection" if is_collection else "selected-default"
                    reason = (
                        "The unnamed component is included in the collection"
                        if is_collection
                        else "The component is eligible for default selection"
                    )
                    selected.append(self._decision(record, outcome, code, reason))
                else:
                    rejected.append(
                        self._decision(
                            record,
                            DecisionOutcome.rejected,
                            "rejected-name",
                            "The named component is not eligible for the default request",
                        )
                    )
        else:
            known = self._known_root_selections.get((None, candidate_type, id(filter)))
            if known is None:
                selector = getattr(filter, "__clean_ioc_selector__", None)
                if isinstance(selector, tuple) and len(selector) == 2 and selector[0] == "name":
                    expected_name = selector[1]
                    for record in records:
                        if not record.eligible:
                            rejected.append(record.decision)
                        elif record.component.name == expected_name:
                            outcome = DecisionOutcome.included if is_collection else DecisionOutcome.selected
                            code = "included-collection" if is_collection else "selected-explicit-filter"
                            selected.append(
                                self._decision(
                                    record,
                                    outcome,
                                    code,
                                    f"The component name matches {expected_name!r}",
                                )
                            )
                        else:
                            rejected.append(
                                self._decision(
                                    record,
                                    DecisionOutcome.rejected,
                                    "rejected-name",
                                    f"The component name does not match {expected_name!r}",
                                )
                            )
                else:
                    raise ValueError("explain-selection-not-recorded: this filter was not evaluated during compilation")
            else:
                selected.extend(known.selected)
                rejected.extend(known.rejected)

        if not selected and not is_collection:
            raise ValueError(f"explain-service-not-found: no compiled root matches {qualified_name(service_type)}")
        if not is_collection and len(selected) > 1:
            raise ValueError(f"explain-ambiguous-root: {qualified_name(service_type)} matches {len(selected)} roots")
        path: tuple[str, ...] = ()
        if selected:
            selected_id = selected[0].component_id
            component = next(
                (record.component for record in records if record.decision.component_id == selected_id),
                None,
            )
            if component is not None:
                try:
                    path = self._path_for_component(component)
                except ValueError:
                    if component.kind not in (ComponentKind.provider, ComponentKind.managed_provider):
                        raise
                    path = (f"root:{qualified_name(service_type)}",)
        return CompilationExplanation(
            subject=qualified_name(service_type),
            path=path,
            selected=tuple(selected),
            rejected=tuple(rejected),
        )

    @overload
    def explain(
        self,
        subject: Component,
        *,
        filter: ComponentFilter = default_component_filter,
    ) -> CompilationExplanation: ...

    @overload
    def explain(
        self,
        subject: Any,
        *,
        filter: ComponentFilter = default_component_filter,
    ) -> CompilationExplanation: ...

    def explain(
        self,
        subject: Any,
        *,
        filter: ComponentFilter = default_component_filter,
    ) -> CompilationExplanation:
        """Explain a frozen root selection or one exact compiled occurrence.

        Filters are never invoked here. Arbitrary root filters must already have
        been evaluated by a marked entry point; exact-name filters carry a safe
        declarative selector.
        """

        if isinstance(subject, Component):
            if not self.diagnostics_enabled:
                self._require_component(subject)
                origin = self._component_evidence(self._occurrence_origins, subject)
                if origin is None:
                    origin = DefinitionOrigin("compiled-occurrence", None, "unknown", (), None)
                code = "selected-fallback" if subject.id in self._fallback_ids else "compiled-occurrence"
                selected_components = (
                    subject.dependencies
                    if subject.kind
                    in (ComponentKind.collection, ComponentKind.provider, ComponentKind.managed_provider)
                    else (subject,)
                )
                return _SelectionExplanation(
                    qualified_name(subject.service_type),
                    (),
                    tuple(
                        _CompiledSelectionDecision(
                            component.id,
                            DecisionOutcome.included
                            if subject.kind is ComponentKind.collection
                            else DecisionOutcome.selected,
                            ("selected-fallback",) if component.id in self._fallback_ids else (code,),
                            "This component is present in the compiled plan",
                            self._component_evidence(self._occurrence_origins, component) or origin,
                        )
                        for component in selected_components
                    ),
                    (),
                )
            path = self._path_for_component(subject)
            explanation = self._component_evidence(self._occurrence_explanations, subject)
            if explanation is None:
                raise ValueError("explain-path-not-found: no compiler decision exists for this occurrence")
            if subject.declared_service_type != subject.service_type and " -> " not in explanation.subject:
                explanation = replace(
                    explanation,
                    subject=(
                        f"{explanation.subject} "
                        f"({qualified_name(subject.declared_service_type)} -> {qualified_name(subject.service_type)})"
                    ),
                )
            return replace(explanation, path=path)
        self._require_diagnostics()
        if not callable(filter):
            raise TypeError("filter must be callable")
        declared_subject = subject
        subject = normalize_type_alias(subject)
        explanation = self._root_explanation(subject, filter)
        if declared_subject != subject:
            explanation = replace(
                explanation,
                subject=f"{qualified_name(declared_subject)} -> {qualified_name(subject)}",
            )
        return explanation

    @staticmethod
    def _component_evidence(records: Mapping[int, Any], component: Component) -> Any:
        value = records.get(component.occurrence_id)
        if value is not None:
            return value
        view = component._graph.view_source(component.occurrence_id)
        if view is None:
            return None
        context, source = view
        value = records.get(source)
        if isinstance(value, _RemappedDecoratorExplanation):
            return replace(value, target_occurrence_id=context.remap(value.target_occurrence_id))
        if isinstance(value, CompilationExplanation):

            def decision(item):
                if item.template is None:
                    return item
                return replace(
                    item,
                    template=replace(
                        item.template,
                        target_occurrence_id=context.remap(item.template.target_occurrence_id),
                    ),
                )

            return replace(
                value, selected=tuple(map(decision, value.selected)), rejected=tuple(map(decision, value.rejected))
            )
        return value

    def explain_arguments(self, component: Component) -> tuple[ParameterExplanation, ...]:
        """Return frozen parameter evidence for one exact graph occurrence."""
        self._require_diagnostics()
        self._path_for_component(component)
        records = self._component_evidence(self._parameter_explanations, component)
        if records is None:
            raise ValueError("explain-arguments-not-recorded: no parameter evidence exists for this occurrence")
        paths = self._occurrence_paths(all_roots=True)
        view = component._graph.view_source(component.occurrence_id)

        def selected_path(item: str) -> str:
            try:
                occurrence = int(item)
            except ValueError:
                return item
            if view is not None:
                occurrence = view[0].remap(occurrence)
            return paths.alternate_last.get(occurrence, paths.first.get(occurrence, item))

        return tuple(
            replace(records[name], selected_components=tuple(map(selected_path, records[name].selected_components)))
            for name in sorted(records)
        )

    def explain_specialization(self, component: Component) -> GenericBindingExplanation:
        """Return frozen generic substitutions for one exact occurrence."""
        self._require_diagnostics()
        self._path_for_component(component)
        explanation = self._component_evidence(self._generic_explanations, component)
        if explanation is None:
            raise ValueError("explain-specialization-not-recorded: this occurrence has no generic specialization")
        return explanation

    def explain_template_sources(self, template_id: str | None = None) -> tuple[TemplateSourceDecision, ...]:
        if not self.explain_metadata_enabled:
            raise RuntimeError("explain-metadata-disabled: this build-time inspection graph has expired")
        """Return captured source-filter decisions; no filter or factory is invoked."""
        if template_id is None:
            return self._template_source_decisions
        return tuple(item for item in self._template_source_decisions if item.template_id == template_id)

    def explain_decorators(self, component: Component) -> CompilationExplanation:
        """Explain captured decorator choices for a target registration occurrence."""
        path = self._path_for_component(component) if self.diagnostics_enabled else ()
        if not self.diagnostics_enabled:
            self._require_component(component)
        explanation = self._component_evidence(self._decorator_explanations, component)
        if explanation is None:
            raise ValueError("explain-decorators-not-recorded: no decorator decision exists for this occurrence")
        if isinstance(explanation, _RemappedDecoratorExplanation):
            explanation = explanation.materialize()
        if not self.diagnostics_enabled:
            return _CapturedSelectionFacts(explanation.subject, (), explanation.selected, explanation.rejected)
        return replace(explanation, path=path)

    def walk(self) -> Iterator[GraphVisit]:
        """Walk every compiled occurrence in deterministic depth-first order."""

        def visit(root: GraphRoot, component: Component, ancestors: tuple[Component, ...]) -> Iterator[GraphVisit]:
            components = (*ancestors, component)
            yield GraphVisit(root=root, components=components, _graph_identity=self._inspection_lifetime)
            for child in component.dependencies:
                yield from visit(root, child, components)
            for configuration in component.pre_configurations:
                yield from visit(root, configuration, components)
            for decorator in component.decorators:
                yield from visit(root, decorator, components)

        for root in self.roots:
            yield from visit(root, root.component, ())

    def _selected_roots(self, all_roots: bool) -> tuple[GraphRoot, ...]:
        if all_roots or not self.entrypoints:
            return self.roots
        return self.entrypoints

    def manifest(self, *, all_roots: bool = False) -> GraphManifest:
        cached = self._manifest_cache.get(all_roots)
        if cached is not None:
            return cached
        selected = self._selected_roots(all_roots)
        counters: dict[tuple[str, str | None], int] = {}
        roots: list[dict[str, Any]] = []
        owner_paths: dict[int, str] = {}
        for order, root in enumerate(selected):
            requested = qualified_name(root.requested_type)
            selector = (requested, root.component.name)
            candidate = counters.get(selector, 0)
            counters[selector] = candidate + 1
            name = root.component.name or "default"
            path = f"root:{requested}:{name}:{candidate}"
            node = _node_dict(root.component, path, order, owner_paths)
            node["requested_type"] = requested
            if not root.resolvable:
                node["resolvable"] = False
            roots.append(node)
        manifest = GraphManifest(
            {
                "view": "all_roots" if all_roots or not self.entrypoints else "entrypoints",
                "boundaries": [dict(boundary) for boundary in self.boundaries],
                "roots": roots,
            }
        )
        self._manifest_cache[all_roots] = manifest
        return manifest

    to_manifest = manifest

    def diff(self, baseline: GraphManifest, *, all_roots: bool = False) -> GraphDiff:
        """Compare a saved manifest with this graph's known entry-point context."""

        manifest = self.manifest(all_roots=all_roots)
        root_paths = {root["path"] for root in manifest.data["roots"]}
        marker_paths: dict[int, list[str]] = {}
        if self.entrypoints:
            marked_roots = {root["path"] for root in self.manifest().data["roots"]}
            for path, component in self._component_paths(all_roots=False).items():
                if path in marked_roots:
                    marker_paths.setdefault(id(component), []).append(path)
        reachable_ids: set[str] = set()

        def visit(component: Component) -> None:
            reachable_ids.add(component.id)
            for child in (*component.dependencies, *component.decorators, *component.pre_configurations):
                visit(child)

        for root in self.entrypoints:
            visit(root.component)
        roots = {
            path: component
            for path, component in self._component_paths(all_roots=all_roots).items()
            if path in root_paths
        }
        manifest = replace(
            manifest,
            _entrypoint_paths={path: tuple(marker_paths.get(id(component), ())) for path, component in roots.items()},
            _reachable_root_paths=frozenset(path for path, component in roots.items() if component.id in reachable_ids),
        )
        return manifest.diff(baseline)

    def to_text(self, *, all_roots: bool = False) -> str:
        lines: list[str] = []

        def visit(component: Component, depth: int, relation: str | None = None) -> None:
            prefix = "   " * depth
            branch = "└─ " if depth else ""
            label = f"{relation} → " if relation else ""
            lines.append(f"{prefix}{branch}{label}{_component_description(component)}")
            for child in component.dependencies:
                visit(child, depth + 1, _dependency_relationship(child))
            for configuration in component.pre_configurations:
                visit(configuration, depth + 1, _PRE_CONFIGURATION_RELATIONSHIP)
            for decorator in component.decorators:
                visit(decorator, depth + 1, _DECORATOR_RELATIONSHIP)

        for index, root in enumerate(self._selected_roots(all_roots)):
            if index:
                lines.append("")
            action = "Resolve" if root.resolvable else "Inspect"
            lines.append(f"{action} {qualified_name(root.requested_type)}")
            visit(root.component, 1)
        return "\n".join(lines)

    def to_mermaid(self, *, all_roots: bool = False) -> str:
        lines = ["flowchart TD"]
        next_id = 0

        def visit(component: Component, parent_id: str | None = None, edge: str | None = None) -> None:
            nonlocal next_id
            node_id = f"n{next_id}"
            next_id += 1
            label = escape(_component_description(component), quote=True).replace("\n", " ")
            lines.append(f'    {node_id}["{label}"]')
            if parent_id is not None:
                edge_label = f"|{escape(edge, quote=True)}|" if edge else ""
                lines.append(f"    {parent_id} -->{edge_label} {node_id}")
            for child in component.dependencies:
                visit(child, node_id, _dependency_relationship(child))
            for configuration in component.pre_configurations:
                visit(configuration, node_id, _PRE_CONFIGURATION_RELATIONSHIP)
            for decorator in component.decorators:
                visit(decorator, node_id, _DECORATOR_RELATIONSHIP)

        for root in self._selected_roots(all_roots):
            visit(root.component)
        return "\n".join(lines)


def _type_ast(implementation_type: type) -> TypeAst | None:
    try:
        lines, first_line = inspect.getsourcelines(implementation_type)
        filename = inspect.getsourcefile(implementation_type)
    except (OSError, TypeError):
        return None
    if filename is None:
        return None

    source = textwrap.dedent("".join(lines))
    try:
        tree = ast.parse(source, filename=filename)
    except (SyntaxError, ValueError):
        return None
    node = next(
        (
            candidate
            for candidate in tree.body
            if isinstance(candidate, ast.ClassDef) and candidate.name == implementation_type.__name__
        ),
        None,
    )
    if node is None:
        return None
    ast.increment_lineno(node, first_line - 1)
    return TypeAst(
        filename=filename,
        first_line=first_line,
        source=source,
        node=node,
    )


@dataclass(frozen=True, slots=True)
class ValidationContext:
    """Ephemeral helpers shared by custom rules in one execution pass."""

    graph: CompiledGraph
    boundary: str | None = None
    _type_asts: dict[type, TypeAst | None] = field(default_factory=dict, init=False, compare=False, repr=False)

    def type_ast(self, implementation_type: type) -> TypeAst | None:
        """Return a cached AST for an inspectable Python class definition."""

        if not isinstance(implementation_type, type):
            raise TypeError("type_ast() requires a type")
        if implementation_type not in self._type_asts:
            self._type_asts[implementation_type] = _type_ast(implementation_type)
        return self._type_asts[implementation_type]
