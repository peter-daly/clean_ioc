"""Source-linked SARIF output over captured compiler and validation findings."""

from __future__ import annotations

import json
from collections import defaultdict
from dataclasses import dataclass, replace
from importlib.metadata import PackageNotFoundError, version
from pathlib import Path, PureWindowsPath
from typing import Any, Iterable
from urllib.parse import quote

from .tooling import (
    BuildIssue,
    CompilationExplanation,
    CompiledGraph,
    FailureEvidence,
    SourceLocation,
    VerificationReport,
)

_SCHEMA = "https://docs.oasis-open.org/sarif/sarif/v2.1.0/errata01/os/schemas/sarif-schema-2.1.0.json"
_NO_BUDGET = object()


@dataclass(frozen=True, slots=True)
class _Source:
    uri: str
    line: int | None


@dataclass(frozen=True, slots=True)
class _Finding:
    path: tuple[_Source | None, ...]
    primary: _Source | None
    message: str
    budget: object


@dataclass(frozen=True, slots=True)
class _RunFacts:
    findings: tuple[_Finding, ...]
    driver_version: str | None


def _capture_source(source: SourceLocation | None) -> _Source | None:
    if source is None or not source.path or source.path.startswith("<"):
        return None
    # Source capture normally supplies relative paths. Also handle explicit
    # absolute sources inside the checkout; omit external and foreign paths.
    if PureWindowsPath(source.path).drive and Path(source.path).drive == "":
        return None
    try:
        relative = Path(source.path).resolve().relative_to(Path.cwd().resolve())
    except (OSError, ValueError, RuntimeError):
        return None
    if relative == Path("."):
        return None
    line = source.line
    return _Source(
        quote(relative.as_posix(), safe="/"),
        int.__int__(line) if isinstance(line, int) and not isinstance(line, bool) and line > 0 else None,
    )


def _unique_source(sources: Iterable[SourceLocation | None]) -> SourceLocation | None:
    candidates = {(None if source is None else (source.path, source.line)): source for source in sources}
    return next(iter(candidates.values())) if len(candidates) == 1 else None


class _Sources:
    """Index exact visits and captured decisions without re-running selection."""

    def __init__(self, graph: CompiledGraph | None, explanations: Iterable[CompilationExplanation]):
        self.graph_identity = None if graph is None else graph._inspection_lifetime
        self.visits: dict[tuple[str, ...], list[tuple[str, tuple[int, ...], tuple[SourceLocation | None, ...]]]] = (
            defaultdict(list)
        )
        self.decisions: dict[tuple[str, ...], list[SourceLocation | None]] = defaultdict(list)
        if graph is not None:
            for visit in graph.walk():
                sources: list[SourceLocation | None] = []
                for component in visit.components:
                    explanation = graph._occurrence_explanations.get(component.occurrence_id)
                    if explanation is None:
                        origin = graph._component_evidence(graph._occurrence_origins, component)
                        sources.append(None if origin is None else origin.location)
                        continue
                    selected = () if explanation is None else explanation.selected
                    sources.append(
                        _unique_source(
                            decision.origin.location for decision in selected if decision.component_id == component.id
                        )
                    )
                self.visits[visit.path].append(
                    (visit.root_name, tuple(component.occurrence_id for component in visit.components), tuple(sources))
                )
        for explanation in explanations:
            self.decisions[explanation.path].extend(decision.origin.location for decision in explanation.selected)

    def path_sources(self, issue: BuildIssue) -> tuple[SourceLocation | None, ...]:
        if issue._graph_identity is not None and issue._graph_identity is not self.graph_identity:
            return (None,) * len(issue.path)
        matches = [
            sources
            for root, occurrences, sources in self.visits.get(issue.path, ())
            if (issue.root is None or root == issue.root)
            and (not issue._occurrence_path or occurrences == issue._occurrence_path)
        ]
        if matches:
            return tuple(_unique_source(sources[index] for sources in matches) for index in range(len(issue.path)))
        return tuple(
            _unique_source(self.decisions.get(issue.path[: index + 1], ())) for index in range(len(issue.path))
        )


def _physical_location(source: _Source) -> dict[str, Any]:
    location: dict[str, Any] = {"artifactLocation": {"uri": source.uri}}
    if source.line is not None:
        location["region"] = {"startLine": source.line}
    return location


def _location(label: str, source: _Source | None) -> dict[str, Any]:
    location: dict[str, Any] = {"logicalLocations": [{"fullyQualifiedName": label, "kind": "type"}]}
    if source is not None:
        location["physicalLocation"] = _physical_location(source)
    return location


def _driver_version() -> str | None:
    try:
        installed = version("clean_ioc")
    except PackageNotFoundError:
        return None
    return None if installed is None else str.__str__(installed)


def _capture_run(
    issues: tuple[BuildIssue, ...],
    *,
    graph: CompiledGraph | None = None,
    explanations: Iterable[CompilationExplanation] = (),
    evidence: Iterable[FailureEvidence | None] = (),
    detach: bool = False,
) -> _RunFacts:
    captured = tuple(evidence)
    if len(captured) > len(issues):
        raise ValueError("More evidence records than report issues")
    if not issues:
        return _RunFacts((), _driver_version())
    captured += (None,) * (len(issues) - len(captured))
    sources = _Sources(graph, explanations)
    findings: list[_Finding] = []
    for issue, fact in zip(issues, captured, strict=True):
        path_sources = sources.path_sources(issue)
        message = str(issue)
        if detach:
            message = str.__str__(message)
        budget = _NO_BUDGET if issue.budget is None else issue.budget.to_dict()
        path = tuple(_capture_source(source) for source in path_sources)
        primary = _capture_source(fact.source_location) if fact is not None else (path[-1] if path else None)
        findings.append(_Finding(path, primary, message, budget))
    driver_version = _driver_version()
    if detach:
        # Preserve the JSON value while dropping any callback-owned objects.
        findings = [
            replace(finding, budget=json.loads(json.dumps(finding.budget, sort_keys=True)))
            if finding.budget is not _NO_BUDGET
            else finding
            for finding in findings
        ]
    return _RunFacts(tuple(findings), driver_version)


def _sarif_run(report: VerificationReport, facts: _RunFacts) -> dict[str, Any]:
    codes = tuple(dict.fromkeys(issue.code for issue in report.issues))
    rule_indices = {code: index for index, code in enumerate(codes)}
    results: list[dict[str, Any]] = []
    for issue, finding in zip(report.issues, facts.findings, strict=True):
        result: dict[str, Any] = {
            "ruleId": issue.code,
            "ruleIndex": rule_indices[issue.code],
            "level": issue.severity.value,
            "message": {"text": finding.message},
            "properties": {"root": issue.root, "componentPath": list(issue.path)},
        }
        if finding.budget is not _NO_BUDGET:
            properties: dict[str, Any] = result["properties"]
            properties["compilationBudget"] = finding.budget
        if issue.path:
            result["locations"] = [_location(issue.path[-1], finding.primary)]
            result["codeFlows"] = [
                {
                    "threadFlows": [
                        {
                            "locations": [
                                {"location": _location(label, source), "nestingLevel": index}
                                for index, (label, source) in enumerate(zip(issue.path, finding.path, strict=True))
                            ]
                        }
                    ]
                }
            ]
        elif finding.primary is not None:
            result["locations"] = [{"physicalLocation": _physical_location(finding.primary)}]
        results.append(result)
    driver: dict[str, Any] = {
        "name": "Clean IoC",
        "informationUri": "https://peter-daly.github.io/clean_ioc/",
        "rules": [{"id": code} for code in codes],
    }
    if facts.driver_version is not None:
        driver["version"] = facts.driver_version
    return {
        "tool": {"driver": driver},
        "results": results,
        "invocations": [{"executionSuccessful": True}],
        "properties": {"checkedRoots": report.checked_roots},
    }


def _serialize_sarif(runs: list[dict[str, Any]], *, indent: int | None) -> str:
    return json.dumps({"$schema": _SCHEMA, "version": "2.1.0", "runs": runs}, indent=indent, sort_keys=True)


def report_to_sarif(
    report: VerificationReport,
    *,
    graph: CompiledGraph | None = None,
    explanations: Iterable[CompilationExplanation] = (),
    evidence: Iterable[FailureEvidence | None] = (),
    indent: int | None = 2,
) -> str:
    """Serialize findings with best-effort source attribution and no activation."""

    facts = _capture_run(report.issues, graph=graph, explanations=explanations, evidence=evidence)
    run = _sarif_run(report, facts)
    if graph is not None:
        run["properties"]["graphFingerprint"] = graph.manifest(all_roots=True).fingerprint
    return _serialize_sarif([run], indent=indent)
