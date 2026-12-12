"""Compile, validate, and compare explicitly supported application variants."""

from __future__ import annotations

import inspect
import json
import re
import warnings
from copy import deepcopy
from dataclasses import dataclass, field, replace
from types import MappingProxyType
from typing import Any, Callable, Iterable, Mapping, TypeAlias

from . import sarif
from .compilation_budget import CompilationBudget
from .container import ContainerBuilder, ContainerBuildError, ScopeBuilder, _valid_build_issue
from .tooling import (
    BuildIssue,
    CompiledGraph,
    DiffPolicy,
    GraphDiff,
    GraphManifest,
    IssueSeverity,
    VerificationReport,
    _InspectionLifetime,
    qualified_name,
)

__all__ = [
    "BuildMatrix",
    "BuildVariant",
    "MatrixContext",
    "MatrixPolicy",
    "MatrixReport",
    "VariantReport",
    "require_valid_variants",
    "same_entrypoints",
    "semantic_drift",
]

_NAME = re.compile(r"[A-Za-z0-9_.-]+", re.ASCII)
_CONFIGURATION_CODES = frozenset({"matrix-factory-error", "matrix-reused-builder"})
_Location: TypeAlias = tuple[str, sarif._Source | None]
_UNKNOWN_GRAPH = object()


def _issue(code: str, message: str, *, variant: str | None = None, path: tuple[str, ...] = ()) -> BuildIssue:
    return BuildIssue(code, IssueSeverity.error, message, root=variant, path=path)


def _redact_validation_issue(issue: BuildIssue) -> BuildIssue:
    if issue.code == "validation-rule-error":
        return replace(issue, message="A validation callback failed.")
    return issue


def _detach_issue(issue: BuildIssue) -> BuildIssue:
    identity = issue._graph_identity
    # Inspection lifetimes reference graphs weakly and still guard attribution
    # if callers supply a graph to the detached verification report.
    if identity is not None and type(identity) is not _InspectionLifetime:
        identity = _UNKNOWN_GRAPH
    return replace(issue, _occurrence_path=(), _origin=None, _graph_identity=identity)


def _synchronous(callback: Any) -> bool:
    return callable(callback) and not (
        inspect.iscoroutinefunction(callback)
        or inspect.isasyncgenfunction(callback)
        or inspect.iscoroutinefunction(getattr(callback, "__call__", None))
        or inspect.isasyncgenfunction(getattr(callback, "__call__", None))
    )


@dataclass(frozen=True, slots=True)
class BuildVariant:
    """A fresh builder factory and private, captured compilation inputs."""

    name: str
    builder_factory: Callable[[], ContainerBuilder | ScopeBuilder] = field(repr=False, compare=False)
    build_args: Mapping[str, object] = field(default_factory=dict, repr=False, compare=False)
    budget: CompilationBudget | None = None

    def __post_init__(self) -> None:
        if self.budget is not None and not isinstance(self.budget, CompilationBudget):
            raise TypeError("budget must be a CompilationBudget instance or None")
        if not isinstance(self.name, str) or _NAME.fullmatch(self.name) is None:
            raise ValueError("matrix-invalid-name: variant names require ASCII letters, digits, _, -, or .")
        if not _synchronous(self.builder_factory):
            raise ValueError("matrix-factory-error: a variant requires a synchronous builder factory")
        if not isinstance(self.build_args, Mapping) or any(not isinstance(key, str) for key in self.build_args):
            raise ValueError("matrix-invalid-inputs: build inputs require a mapping with string keys")
        object.__setattr__(self, "build_args", MappingProxyType(dict(self.build_args)))


@dataclass(frozen=True, slots=True)
class VariantReport:
    name: str
    build_report: VerificationReport
    fingerprint: str | None = None
    difference: GraphDiff | None = None
    entrypoints: tuple[tuple[str, str | None], ...] = ()

    @property
    def is_valid(self) -> bool:
        return self.build_report.is_valid

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "valid": self.is_valid,
            "build_report": self.build_report.to_dict(),
            "fingerprint": self.fingerprint,
            "difference": None if self.difference is None else self.difference.to_semantic_dict(),
            "entrypoints": [{"service": service, "name": name} for service, name in self.entrypoints],
        }


@dataclass(frozen=True, slots=True)
class MatrixContext:
    """Redacted policy inputs, with detached manifest snapshots on request."""

    reference: str
    variants: tuple[VariantReport, ...]
    _manifests: Mapping[str, str] = field(default_factory=dict, repr=False, compare=False)

    @property
    def reference_report(self) -> VariantReport:
        return next(variant for variant in self.variants if variant.name == self.reference)

    def manifest(self, name: str) -> GraphManifest | None:
        captured = self._manifests.get(name)
        return None if captured is None else GraphManifest.from_json(captured)

    def issue(
        self,
        variant: str,
        code: str,
        message: str,
        *,
        severity: IssueSeverity = IssueSeverity.error,
        path: tuple[str, ...] = (),
    ) -> BuildIssue:
        if not any(report.name == variant for report in self.variants):
            raise ValueError("matrix-policy-error: issue variant is not in this matrix")
        return BuildIssue(code, severity, message, root=variant, path=path)


MatrixPolicy: TypeAlias = Callable[[MatrixContext], Iterable[BuildIssue]]


def _require_valid(context: MatrixContext) -> Iterable[BuildIssue]:
    for variant in context.variants:
        if not variant.is_valid:
            yield context.issue(variant.name, "matrix-build-failed", "Variant did not pass compilation and validation.")


def require_valid_variants() -> MatrixPolicy:
    """Deprecated. Variant validity is enforced automatically."""

    warnings.warn(
        "require_valid_variants() is deprecated. Variant validity is enforced automatically. "
        "Remove this call from the matrix's policies.",
        DeprecationWarning,
        stacklevel=2,
    )
    return _require_valid


def same_entrypoints() -> MatrixPolicy:
    """Require the same marked requested types and selected names."""

    def rule(context: MatrixContext) -> Iterable[BuildIssue]:
        reference = context.reference_report
        if not reference.is_valid:
            return
        for variant in context.variants:
            if variant.name != reference.name and variant.is_valid and variant.entrypoints != reference.entrypoints:
                yield context.issue(
                    variant.name, "matrix-entrypoint-drift", "Marked entry points differ from the reference."
                )

    return rule


def semantic_drift(policy: DiffPolicy) -> MatrixPolicy:
    """Evaluate each valid variant's changes against the named reference."""

    if not isinstance(policy, DiffPolicy):
        raise ValueError("diff-policy-invalid: semantic_drift requires a DiffPolicy")

    def rule(context: MatrixContext) -> Iterable[BuildIssue]:
        if not context.reference_report.is_valid:
            return
        for variant in context.variants:
            if variant.name == context.reference or variant.difference is None:
                continue
            for change in variant.difference.evaluate(policy).violations:
                yield context.issue(
                    variant.name,
                    "matrix-graph-drift",
                    f"{change.kind.value} [{change.risk.value}] violates the graph-change policy.",
                    path=(change.path,),
                )

    return rule


def _policy_issues(policy: MatrixPolicy, context: MatrixContext) -> Iterable[BuildIssue]:
    try:
        result = policy(context)
        if inspect.iscoroutine(result):
            result.close()
            raise TypeError
        for issue in result:
            if not _valid_build_issue(issue):
                raise TypeError
            yield _detach_issue(issue)
    except Exception:
        yield _issue("matrix-policy-error", "Matrix policy failed or returned malformed findings.")


@dataclass(frozen=True, slots=True)
class MatrixReport:
    variants: tuple[VariantReport, ...]
    issues: tuple[BuildIssue, ...] = ()
    reference: str = ""
    _sarif_facts: tuple[sarif._RunFacts, ...] = field(default=(), repr=False, compare=False)
    _locations: Mapping[tuple[str, str], _Location] = field(default_factory=dict, repr=False, compare=False)

    @property
    def is_valid(self) -> bool:
        return all(variant.is_valid for variant in self.variants) and not any(
            issue.severity is IssueSeverity.error for issue in self.issues
        )

    @property
    def exit_code(self) -> int:
        if any(
            issue.code in _CONFIGURATION_CODES for variant in self.variants for issue in variant.build_report.issues
        ):
            return 2
        return 0 if self.is_valid else 1

    def to_dict(self) -> dict[str, Any]:
        return {
            "valid": self.is_valid,
            "reference": self.reference,
            "variants": [variant.to_dict() for variant in self.variants],
            "issues": [issue.to_dict() for issue in self.issues],
        }

    def to_json(self, *, indent: int | None = 2) -> str:
        return json.dumps(self.to_dict(), indent=indent, sort_keys=True)

    def to_text(self) -> str:
        lines = [
            f"Build matrix {'passed' if self.is_valid else 'failed'} "
            f"({len(self.variants)} variants; reference {self.reference})."
        ]
        for variant in self.variants:
            lines.append(f"\nVariant {variant.name}:")
            lines.append(variant.build_report.to_text())
            if variant.fingerprint is not None:
                lines.append(f"Graph fingerprint: {variant.fingerprint}")
            if variant.difference is not None:
                lines.append(variant.difference.to_semantic_text())
        if self.issues:
            lines.append("\nMatrix findings:")
            lines.extend(f"- {issue.root + ': ' if issue.root else ''}{issue}" for issue in self.issues)
        return "\n".join(lines)

    def _policy_run(self) -> dict[str, Any]:
        policy_run = sarif._sarif_run(VerificationReport(self.issues), sarif._capture_run(self.issues, detach=True))
        policy_run["properties"]["reference"] = self.reference
        policy_run["properties"]["matrixPolicies"] = True
        variant_names = {variant.name for variant in self.variants}
        for result, issue in zip(policy_run["results"], self.issues, strict=True):
            if issue.root in variant_names:
                result["properties"]["variant"] = issue.root
            if issue.root is not None and issue.path:
                source = self._locations.get((issue.root, issue.path[0])) or self._locations.get(
                    (self.reference, issue.path[0])
                )
                if source is not None:
                    location = sarif._location(*source)
                    result["locations"] = [location]
                    result["codeFlows"][0]["threadFlows"][0]["locations"][0]["location"] = location
        return policy_run

    def to_sarif(self, *, indent: int | None = 2) -> str:
        policy_run = self._policy_run() if self.issues or not self.variants else None
        runs: list[dict[str, Any]] = []
        for index, variant in enumerate(self.variants):
            if index < len(self._sarif_facts):
                run = sarif._sarif_run(variant.build_report, self._sarif_facts[index])
            else:
                run = json.loads(variant.build_report.to_sarif())["runs"][0]
            run["properties"].update({"variant": variant.name, "reference": self.reference})
            run["properties"].pop("graphFingerprint", None)
            if variant.fingerprint is not None:
                run["properties"]["graphFingerprint"] = variant.fingerprint
            for result in run["results"]:
                result["properties"]["variant"] = variant.name
            runs.append(run)
        if policy_run is not None:
            runs.append(policy_run)
        return sarif._serialize_sarif(runs, indent=indent)

    def assert_valid(self) -> None:
        if not self.is_valid:
            raise AssertionError(self.to_sarif())


def _redacted_manifest(graph: CompiledGraph) -> GraphManifest:
    data = graph.manifest().to_dict()

    def visit(node: dict[str, Any]) -> None:
        if node["kind"] == "value":
            # A supplied argument's actual Python value type is private input
            # metadata. Keep its declared dependency type and structural edge.
            node["implementation"] = node["service"]
            node["implementation_type"] = node["service"]
        for relationship in ("dependencies", "decorators", "pre_configurations"):
            for child in node[relationship]:
                visit(child)

    for root in data["roots"]:
        visit(root)
    return GraphManifest(data)


def _capture(
    name: str,
    report: VerificationReport,
    graph: CompiledGraph | None = None,
) -> tuple[VariantReport, sarif._RunFacts, dict[str, _Location], str | None]:
    # Preserve validation callback codes and locations with a matrix-safe message.
    report = replace(report, issues=tuple(_redact_validation_issue(issue) for issue in report.issues))
    manifest = _redacted_manifest(graph) if graph is not None and report.is_valid else None
    # Resolve source links while occurrence identities and file paths are current.
    sarif_facts = sarif._capture_run(
        report.issues, graph=report.graph, explanations=report._explanations, evidence=report._evidence, detach=True
    )
    entrypoints = (
        ()
        if graph is None
        else tuple(
            sorted(
                ((qualified_name(root.requested_type), root.component.name) for root in graph.entrypoints),
                key=lambda item: (item[0], item[1] or ""),
            )
        )
    )
    safe_report = replace(
        report,
        issues=tuple(_detach_issue(issue) for issue in report.issues),
        rule_outcomes=tuple(
            replace(
                outcome,
                issues=tuple(_detach_issue(_redact_validation_issue(issue)) for issue in outcome.issues),
            )
            for outcome in report.rule_outcomes
        ),
        _runtime=None,
        _graph=None,
        _explanations=(),
        _evidence=(),
    )
    locations: dict[str, _Location] = {}
    if graph is not None:
        for path, component in graph._component_paths(all_roots=False).items():
            explanation = graph._occurrence_explanations.get(component.occurrence_id)
            selected = () if explanation is None else explanation.selected
            source = sarif._unique_source(
                item.origin.location for item in selected if item.component_id == component.id
            )
            label = str.__str__(qualified_name(component.service_type))
            locations[path] = label, sarif._capture_source(source)
    return (
        VariantReport(name, safe_report, None if manifest is None else manifest.fingerprint, entrypoints=entrypoints),
        sarif_facts,
        locations,
        None if manifest is None else manifest.to_json(indent=None),
    )


def _build_variant(
    variant: BuildVariant,
    used: list[ContainerBuilder | ScopeBuilder],
) -> tuple[VariantReport, sarif._RunFacts, dict[str, _Location], str | None]:
    try:
        builder = variant.builder_factory()
        if inspect.iscoroutine(builder):
            builder.close()
        if not isinstance(builder, (ContainerBuilder, ScopeBuilder)):
            raise TypeError
    except Exception:
        report = VerificationReport((_issue("matrix-factory-error", "Factory did not return an unbuilt builder."),))
    else:
        if any(builder is previous for previous in used):
            report = VerificationReport(
                (_issue("matrix-reused-builder", "A builder was already returned by another variant."),)
            )
        elif builder._built:
            report = VerificationReport((_issue("matrix-factory-error", "Factory returned an already built builder."),))
            used.append(builder)
        else:
            used.append(builder)
            try:
                with builder.verify(build_args=variant.build_args, budget=variant.budget) as analysis:
                    captured = _capture(variant.name, analysis, analysis.graph)
                return captured
            except ContainerBuildError as error:
                report = error.report or VerificationReport(
                    (_issue("matrix-build-failed", "Variant compilation failed."),)
                )
            except Exception:
                report = VerificationReport(
                    (_issue("matrix-build-failed", "Variant compilation, validation, or cleanup failed."),)
                )
    return _capture(variant.name, report)


@dataclass(frozen=True, slots=True, init=False)
class BuildMatrix:
    variants: tuple[BuildVariant, ...]
    reference: str
    policies: tuple[MatrixPolicy, ...] = field(default=(), repr=False)

    def __init__(self, variants: Iterable[BuildVariant], reference: str, policies: Iterable[MatrixPolicy] = ()) -> None:
        try:
            captured = tuple(variants)
        except TypeError:
            raise ValueError("matrix-invalid-variant: variants must be iterable") from None
        if any(not isinstance(variant, BuildVariant) for variant in captured):
            raise ValueError("matrix-invalid-variant: variants must contain BuildVariant records")
        names = tuple(variant.name for variant in captured)
        if len(set(names)) != len(names):
            raise ValueError("matrix-invalid-name: variant names must be unique")
        if not isinstance(reference, str) or reference not in names:
            raise ValueError("matrix-reference-missing: reference must name a declared variant")
        try:
            rules = tuple(policies)
        except TypeError:
            raise ValueError("matrix-policy-error: policies must be iterable") from None
        if any(not _synchronous(policy) for policy in rules):
            raise ValueError("matrix-policy-error: matrix policies must be synchronous callbacks")
        object.__setattr__(self, "variants", captured)
        object.__setattr__(self, "reference", reference)
        object.__setattr__(self, "policies", rules)

    def check(self) -> MatrixReport:
        used: list[ContainerBuilder | ScopeBuilder] = []
        variants: list[VariantReport] = []
        manifests: dict[str, str] = {}
        sources: dict[tuple[str, str], _Location] = {}
        sarif_facts: list[sarif._RunFacts] = []
        for variant in self.variants:
            result, facts, locations, manifest = _build_variant(variant, used)
            variants.append(result)
            sarif_facts.append(facts)
            sources.update({(variant.name, path): value for path, value in locations.items()})
            if manifest is not None:
                manifests[variant.name] = manifest
        reference = next(variant for variant in variants if variant.name == self.reference)
        if reference.is_valid:
            baseline = GraphManifest.from_json(manifests[self.reference])
            variants = [
                replace(
                    variant,
                    difference=replace(
                        GraphManifest.from_json(manifests[variant.name]),
                        _entrypoint_paths={},
                        _reachable_root_paths=frozenset(),
                    ).diff(baseline),
                )
                if variant.is_valid
                else variant
                for variant in variants
            ]
        records = tuple(variants)
        context = MatrixContext(self.reference, records, MappingProxyType(manifests))
        issues = list(_require_valid(context))
        if not reference.is_valid:
            issues.append(
                _issue(
                    "matrix-reference-invalid",
                    "Reference is invalid; cross-variant comparisons are unavailable.",
                    variant=self.reference,
                )
            )
        for policy in self.policies:
            if policy is _require_valid:
                continue
            # Every callback gets its own detached dictionaries. Mutating a
            # retrieved snapshot cannot alter other policies or the final report.
            policy_context = replace(context, variants=deepcopy(records))
            issues.extend(_policy_issues(policy, policy_context))
        return MatrixReport(records, tuple(issues), self.reference, tuple(sarif_facts), MappingProxyType(sources))
