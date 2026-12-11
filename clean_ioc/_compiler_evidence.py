"""Render captured compiler evidence as a partial compilation attempt."""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Callable, Mapping, Sequence, Set
from dataclasses import replace
from typing import Any, cast

from .components import Component, ComponentKind, _ComponentGraph
from .container import ContainerBuildError, _build_error_code
from .tooling import (
    CompilationAttempt,
    CompilationExplanation,
    DecisionOutcome,
    PartialEdge,
    PartialNode,
    PartialState,
    _issue_path_name,
)


def _render_partial_attempt(
    graph: _ComponentGraph,
    error: BaseException,
    *,
    root: str | None,
    boundary: str | None,
    qualified_name: Callable[[Any], str],
    partial_edges: Sequence[tuple[int, str, str, int | None]],
    partial_back_references: Set[int],
    partial_declaration_edges: Sequence[tuple[int | None, str, str, str, bool]],
    partial_candidates: Sequence[tuple[str, str, PartialState, str | None]],
    partial_candidate_labels: Mapping[str, str],
    decision_history: Sequence[CompilationExplanation],
    partial_truncated: bool,
) -> CompilationAttempt:
    """Copy only safe structural draft data while it is still available."""
    limit = 500
    records = graph._records if graph._records is not None else graph._drafts
    drafts = sorted(records.values(), key=lambda draft: draft.occurrence_id)
    truncated = (
        len(drafts) > limit or len(partial_edges) > limit or len(partial_candidates) > limit or partial_truncated
    )
    drafts = drafts[:limit]
    labels = {draft.occurrence_id: _issue_path_name(cast(Component, draft), qualified_name) for draft in drafts}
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

    def semantic_paths_for(occurrence_id: int, ancestors: frozenset[int] = frozenset()) -> tuple[tuple[str, ...], ...]:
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
    edges_by_source = list(partial_edges[:limit])
    # A completed graph has frozen dependency ids but no mutable edge log.
    if not edges_by_source:
        for draft in drafts:
            edges_by_source.extend((draft.occurrence_id, "dependency", "", child) for child in draft.dependency_ids)
    # Draft metadata carries non-parameter structural links too.  These are
    # descriptive edges only and never turn into executable steps.
    for draft in drafts:
        if draft.parent_id is not None:
            edges_by_source.append(
                (draft.parent_id, "contains", qualified_name(draft.service_type), draft.occurrence_id)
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
        back_reference = edge_index in partial_back_references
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
    for source, label, target_label, issue_code, back_reference in partial_declaration_edges[:limit]:
        if len(node_items) >= limit or len(edges) >= limit:
            truncated = True
            break
        target = f"declaration_{len(node_items)}"
        node_items.append(PartialNode(target, target_label, PartialState.failed, "declaration", issue_code=issue_code))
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
    failed_sources = {edge.source for edge in edges if edge.state is PartialState.failed and edge.source is not None}
    node_items = [
        replace(node, state=PartialState.failed, issue_code=node.issue_code or code)
        if node.id in failed_sources and node.state is PartialState.complete
        else node
        for node in node_items
    ]
    seen_candidates: set[tuple[str, str]] = set()
    candidates = list(partial_candidates)
    for explanation in decision_history:
        for decision in (*explanation.selected, *explanation.rejected):
            state = PartialState.complete if decision.outcome is not DecisionOutcome.rejected else PartialState.rejected
            candidates.append(
                (
                    explanation.subject,
                    decision.component_id,
                    state,
                    decision.reason_codes[0] if decision.reason_codes else None,
                )
            )
    failed_keys = {(subject, candidate) for subject, candidate, state, _ in candidates if state is PartialState.failed}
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
            qualified_name(occurrence.implementation)
            if occurrence is not None
            else partial_candidate_labels.get(candidate, subject)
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
        boundary=boundary,
    )
