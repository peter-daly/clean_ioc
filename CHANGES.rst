Unreleased
----------


2.3.1
-----

    FastAPI startup validation now checks ``Resolve`` dependencies on HTTP
    and WebSocket routes in included and nested routers, including dependencies
    passed to ``include_router()``. Missing services and unmatched component
    filters raise ``FastAPIIntegrationError`` with the full route path and
    requested service.


2.3.0
-----

    Add ``patch_component(..., add_tags=...)`` to append tags to a registration
    without changing its ID. Registration and additive patches keep the first
    occurrence of each name-value pair. The existing ``tags`` patch still
    merges by name. Passing values other than ``None`` for both arguments
    raises ``ValueError``.

    Registrations with repeated identical tags now expose one copy. This can
    change graph fingerprints. Boundary exposures that previously differed
    only in duplicate counts need distinct names or tag values to avoid
    ``boundary-expose-ambiguous``.

    Fix ``patch_component()`` changing a supplied instance's lifespan on a
    metadata update. Explicit lifespan patches now follow the same rule as
    registration. A supplied instance is scoped unless declared singleton.


2.2.1
-----

    Each ASGI HTTP request and WebSocket connection now has a fresh scoped
    cache, even when FastAPI startup resolved the same registration. To share
    a resource across operations, register it as a container-owned singleton
    when its dependencies support that lifetime, or provide a caller-owned
    instance through a declared container slot.

    Use ``new_scope(inherit_scoped=False)`` to start a fresh scoped cache
    under the same compiled plan. Ordinary ``new_scope()`` still inherits
    scoped instances. Singleton owners and supplied slot values are shared.

    ASGI application calls and scope exit run inline with ordinary async
    scope cleanup. Cancellation during an awaited finalizer can interrupt it.


2.2.0
-----

    Add ``select(..., require_one=True)`` for scalar arguments. Build and
    verification report ``ambiguous-selection`` when two or more candidates
    remain tied in the winning declaration layer and tier.

    Load graph analysis, build matrices, and policy helpers on demand.
    Existing imports from ``clean_ioc`` continue to work.

    Deprecate ``require_valid_variants()``. Build matrices enforce variant
    validity automatically. Replace
    ``policies=(require_valid_variants(), same_entrypoints())`` with
    ``policies=(same_entrypoints(),)`` and remove the unused helper import.

    Generate build matrix SARIF output on demand.

    Remove the private V1 resolver. Builders, compilation, factory activation
    and resource cleanup now use the V2 implementation.


2.1.0
-----

    Add ``scope="task_per_call"`` for async-only service contracts. Each call
    owns an isolated scope in a dedicated asyncio task. Caller cancellation
    reaches activation or invocation once and waits for cleanup to finish.


2.0.0
-----

    Clean IoC 2 requires Python 3.11 or newer and replaces the 1.x container API.
    Register services on ContainerBuilder and call build() to compile an
    immutable runtime. Use verify() on a fresh builder for policy checks,
    graph inspection and diagnostics.

    Declare startup and scoped inputs with declare_slot(). Use managed
    providers for resource acquisition and explicit scopes for cleanup.
    Feature boundaries, graph comparisons and build matrices support CI checks.

    See V1_TO_V2_UPGRADE.md before upgrading. Applications that still use the
    1.x API should pin clean_ioc<2. Runtime behaviour is unchanged from rc8.


2.0.0rc8
--------

    Allocate runtime profiling duration histograms only when a metric receives
    a timed sample. Counts-only and unobserved paths keep their complete reports.

    Reuse singleton-owner maps to reduce allocations in ordinary child scopes,
    managed-provider acquisitions, and per-call scopes.

    Assign declaration metadata directly to new registrations to reduce
    declaration time for large registries.

    Avoid allocating a resolution context for cached closed generic roots and
    ordinary provider calls. Reject access to cached singletons whose owner
    has closed, even through a live child scope.

    Release individually closed test runtimes from their verification report
    after resource cleanup completes.


2.0.0rc7
--------

    Add declare_slot(..., target="container"|"scoped") for caller-owned inputs,
    with names, tags, stable bindings and compiled contextual selection. Remove
    declare_scope_slot() and the old scope= declaration keyword; target= is
    required. Duplicate implicit declarations, including inherited redeclarations,
    fail compilation. Framework bundles retain their once-per-class guard.
    Reject ambiguous scalar slot wiring and
    inconsistent bindings before build succeeds. Aggregate required container
    inputs before resolution/warmup and seal them across descendant scopes.
    Support slot roots and collection/provider-map fallback without changing
    registration precedence. Scoped slots now fill otherwise empty collections.

    Reduce allocation overhead during compilation, including runtime plan
    finalization and repeated service-target selection.

    Add Python 3.15 to the required CI matrix. Keep unresolved forward type
    aliases available for build-time resolution on Python 3.15.


2.0.0rc6
--------

    Rename builder analyse() to verify() and consolidate AnalysisResult and
    AnalysisReport into VerificationReport. Findings, assertions and rendering
    are direct; graph inspection and explicit test-runtime ownership remain.
    Rename related public outcomes/errors and CLI profiling operation to verify.
    Production build() remains execution-only. No performance claim is made.


2.0.0rc5
--------

    Separate build() execution from analyse() validation. Production builds run
    no policy or validation callbacks. Impossible binding still fails locally;
    runtime ownership, cleanup, async and resolution guards remain enforced.

    Return completed AnalysisResult/AnalysisReport findings, coverage, stage and
    rule outcomes, full or partial graphs and optional test runtimes from
    analyse(). Result reads never replay callbacks. create_runtime() uses the
    emitted plan without recompiling. Every admitted attempt consumes its builder.

    Remove BuildMode, ValidationRuleMode, BuildReport, build mode/fine flags,
    rule phases and runtime graph/report/composition inspection. Keep one
    add_validation_rule(rule) API. Retain Composition explicitly for overlays;
    ScopeBuilder(parent, composition=handle) requires a matching live parent.
    Ordinary scopes need no handle; handles have no cleanup lifecycle.

    Migrate CLI inspection, matrices, examples and consumer workflows to one
    analyse() call. Compilation profiling selects --operation build|analyse.
    Runtime profiling and warmup records use execution identities, independent
    of rich graph manifests. Performance comparisons remain deferred.


2.0.0rc4
--------

    Preserve selected_registrations with explain_metadata=False, independently
    of allow_scope_builders. Runtime discovery keeps selected dependency-only
    and deferred registrations and decorators without retaining explanation
    graphs, replaying selection callbacks or creating extra public roots.


2.0.0rc3
--------

    Skip repeated callable signature inspection when there are no dependency
    names to validate. Preserve registration signature extraction, configured
    argument validation, required dependency checks and build-time dormancy.

    Add build(aggregate_errors=False) to skip independent diagnostic root retries
    after a compiler failure. Preserve the first error, captured structural
    evidence and callback budgets; keep preparation/build-rule reports and all
    essential validation. The default continues full error aggregation.

    Make full compiler diagnostics opt-in with build(diagnostics=True). Normal
    builds preserve executable graphs, safety validation, selected fallback and
    origin facts, decorator/template safety evidence and actionable errors while
    skipping optional history allocations. CLI inspection and matrix validation builds
    enable diagnostics; CLI profiling stays lean unless --diagnostics is supplied.
    Existing runtime scopes are never implicitly recompiled.

    Omit diagnostic-only entrypoint selection histories when diagnostics=False.
    Add build(check_unreachable=False) to defer only unreachable-component
    advisories to validation_report()/CLI check using the frozen graph, including
    compact runtimes. Keep all structural/application build checks and callbacks.

    Avoid allocating proven early-rejected candidate graph records in ordinary
    builds; retain their full evidence with diagnostics=True. Preserve empty
    automatic provider collections and invariant-subplan safety proof updates.

    Add explicit build(provider_roots=...) declarations for automatic public
    provider forms. Preserve every family/form by default, provider injection,
    marked provider roots and private frozen managed-context lookup targets.
    Omit private targets only when managed acquisition is proven absent.

    Expose frozen scope.selected_registrations discovery metadata independently
    of public resolution roots and optional diagnostics. Include selected
    dependency-only/deferred registrations and decorators without compiling
    discovery trees or retaining occurrence graphs in the catalogue.

    Replace automatic provider target subtree copies with compact immutable graph
    views while retaining every public provider family and collection form.
    Add opt-in declarative candidate_when eligibility and provider-map root_policy.
    Share proven equivalent immutable activation plans, reduce freezing/finalization
    allocations, and extend span-free compiler allocation/eligibility attribution.

    Share immutable component definitions and decorator-selection facts to reduce
    compiled graph memory while preserving occurrence-specific context and evidence.

    Add build(explain_metadata=False) to omit successful-build metadata that is
    unnecessary for resolution and enabled runtime capabilities, with explicit
    inspection limits. Full explanation metadata remains enabled by default.


2.0.0rc2
--------

    Add a bundled Clean IoC 1-to-2 migration Library Skill and a conservative
    codemod that previews straightforward builder, lifespan, and argument
    changes while flagging cases that require manual migration.

    Expand the upgrade guide against the 1.24.0 and 2.0 release candidate APIs,
    including removed imports, root policies, discovery, warm-up, and diagnostics.
    Clarify prerelease installation in the Version 2 documentation.


2.0.0rc1
--------

    Promote the Version 2 API to its first release candidate. Reuse compiled
    implementation-type metadata when cloning graph plans, reducing repeated
    reflective work without changing runtime resolution semantics.

    Add optional compilation budgets with bounded, source-linked diagnostics
    for excessive compiler work. Budgets do not affect ordinary builds unless
    explicitly supplied.


2.0.0b30
--------

    Add immutable declared singleton warm-up plans, explicit sync/async startup
    execution, safe aggregated reports and side-effect-free intent inspection.

    Add ``ManagedProvider[T]`` and ``AsyncManagedProvider[T]`` for explicit
    context-manager acquisition of frozen targets in isolated scopes. Preserve
    singleton owner anchoring and declared provisions; finalize acquisition-owned
    resources on exit, failure and cancellation. Integrate deferred ownership,
    sharing, policy traversal, manifests, semantic diffs and runtime profiling.

    Automatically validate factory return annotations during build. Report
    definite incompatibilities as ``factory-return-type-mismatch`` with
    dependency paths and source-linked SARIF. Support resolved generic results,
    unions, aliases, and resource-factory yielded types without activation or
    function-body analysis. Leave indeterminate annotation compatibility to
    application type checkers.

    Add ``BuildMatrix`` and named ``BuildVariant`` checks from fresh builder
    factories. Aggregate build and validation findings, compare valid variants
    with a named reference, and enforce entry-point and semantic-drift policies.
    Close built scopes after capture without activating components. Keep
    private inputs and supplied value types out of comparisons and fingerprints.
    Add ``clean-ioc matrix`` text, JSON, and source-linked SARIF reports, plus
    ``MatrixReport.assert_valid()`` for unit tests.

    Add semantic graph-change classification and ``DiffPolicy`` acceptance
    rules with risk thresholds, denied kinds, and path allowances. Reports
    identify affected roots and known entry points, preserve unknown membership,
    and split changes by architectural concern. Keep raw diff output and
    manifest fingerprints unchanged. Add ``CompiledGraph.diff()``, classified
    renderers, policy reports, and ``clean-ioc diff --classify``, ``--fail-on``,
    ``--policy``, and output-file support.

    Add SARIF 2.1.0 output to ``clean-ioc check --format sarif`` with captured
    registration sources, dependency code flows, and complete-graph fingerprints.
    Add ``BuildReport.to_sarif()`` and ``ContainerBuildError.to_sarif()``.
    Preserve strict warning handling and support text/JSON output files for
    failed builds as well as successful checks.

    Add ``BuildReport.assert_valid()`` for unit tests. Valid reports
    return normally; invalid reports raise ``AssertionError`` with a SARIF
    document, including available sources and dependency paths. Warnings alone
    pass, and the check remains active under optimized Python.

    Container, scope, and failed-build reports retain their static reporting
    context. SARIF exports and assertions include available source links and
    graph fingerprints automatically, without passing the graph again or
    retaining the runtime container. Preserve existing report text/JSON output,
    equality, and hashing.


2.0.0b29
--------

    Add policy rule factories for implementation layers, forbidden dependencies,
    required decorators, lifespans, runtime access, exact tags, and declared
    capability boundaries. ``PolicyPack(name, rules, mode="build")`` accepts a
    list of ordinary validation callbacks with per-rule ``(rule, mode)`` entries.
    Preserve the existing build and explicit-validation execution phases.


2.0.0b28
--------

    Add ``register_fallback`` for ordinary and generic services. Fallbacks use
    the request's component filter and parent context when no ordinary candidate
    matches. Specialize open generic fallback dependencies and cache identities
    during build. ``register_subclasses`` now detects generic bases; replace
    ``register_generic_subclasses(..., fallback_type=...)`` with
    ``register_subclasses(...)`` and a separate ``register_fallback(...)``.

    Add registration templates: create one ordinary registration per selected
    source registration, with optional exact source dependency binding. Support
    template edits, overlays, boundaries, and captured source explanations.
    Sources can also consume their generated registrations, with parent filters
    binding each generated dependency to its source. Metadata source filtering
    runs before dependency compilation; structural filters inspect on demand.


2.0.0b27
--------

    Allow decorator templates to calculate ``position`` at build time from
    the generated decorator and the decorated target component.


2.0.0b26
--------

    Add ``root_policy`` to registrations. Entry-point registrations focus graph
    tooling, resolvable registrations retain the existing root behavior, and
    dependency-only registrations are unavailable to direct root resolution.

    Add ``build(clean_orphans=True)`` to discard unused dependency-only
    registrations. Set it to ``False`` to retain and validate their graphs.


2.0.0b23
--------

    Replace ``Boundary(root_bundle=...)`` and ``install_boundary()`` with
    ``create_boundary()`` returning a retained ``BoundaryBuilder``. Compose
    ordinary bundles and registrations incrementally inside a boundary until
    its container or scope builder successfully builds.

    Snapshot boundary composition at compilation time, freeze retained handles
    after successful build, and keep failed builds repairable. Boundary queries
    use local and explicitly imported components; visibility contracts remain
    editable through ``uses`` and ``exposes`` before build. Bundle failures keep
    partial composition and successful run-once claims, as on root builders.


2.0.0b22
--------

    Allow ``ComponentSelector`` to carry a custom ``predicate`` alongside its
    metadata constraints. Predicates are combined with supplied fields using
    AND and can inspect descendants or compose existing component filters.

    Add ``ComponentSelector.all()`` for selecting named and unnamed components.
    An entirely undefined selector still selects only unnamed components.

    Document automatic applicability overrides and predicate identity in
    run-once bundles, including the need to account for every policy input.


2.0.0b21
--------

    Make ``ComponentSelector[TService]`` generic so type checkers validate
    service and implementation types against the selected service contract,
    including structural protocol compatibility. Runtime filtering is
    unchanged, and typed ``default()`` selectors keep every field undefined.


2.0.0b20
--------

    Default all ``ComponentSelector`` fields to the public ``Undefined``
    sentinel. Explicit ``name=None`` selects unnamed components; callers
    previously using ``None`` to omit a field should use ``Undefined`` instead.

    Return the default unnamed-component filter when every selector field is
    undefined. Add ``ComponentSelector.default()`` for declaring default values
    with every field undefined.


2.0.0b19
--------

    Add build-error triage, registration selection censuses, and compilation
    profiling to make container builds easier to inspect and diagnose.

    Add opt-in runtime resolution profiling for identifying expensive resolves,
    frequently invoked factories, cache behavior, and activation hot spots.
    Profiling remains disabled unless configured on the container builder.

    Add reusable ``ComponentSelector`` configuration for composing component
    filters from service type, implementation type, name, lifespan, and tags.


2.0.0b18
--------

    Add ``scope="per_call"`` for method-only service contracts. Resolving a
    service obtains a deferred handle; each synchronous or asynchronous method
    invocation activates the decorated implementation in a fresh isolated
    scope and closes that scope afterward. Registration ``lifespan="auto"``
    remains ``per_resolution`` by default and normalizes to ``scoped`` for
    per-call targets. Graph manifests now expose a deferred per-call handle
    and its invocation target, changing manifest semantics for these new
    registrations without versioning the beta tooling format.

    Allow method-only ABC contracts whose public operations use private
    abstract helpers. The handle implements those private members with
    raising stubs while public calls dispatch to the scoped implementation.

    Reject contract hooks and behavioral special methods that cannot safely
    run on a deferred handle. Handle representation, equality, and hashing
    use object identity. Reject statically declared fluent target results and
    direct returns of invocation targets or their bound methods before the
    invocation scope closes.


2.0.0b17
--------

    Add registration-driven decorator templates with explicit ``ServiceGroup``
    membership or ``DerivedServices`` target selection, exact source binding,
    compile-time filters, generic projection, overlay edits, and captured
    source/target diagnostics.

    Reduce build-time diagnostic copying and repeated decorator-template
    projection work with compiler-local caches and shared immutable
    explanations. Preserve source identity, contextual filters, boundary
    visibility, overlay ownership, and frozen diagnostic information.


2.0.0b16
--------

    Add ``BoundaryAlias`` so ``Expose(..., alias=...)`` can publish a
    boundary-local component under a complete public service type, name, and
    tag contract without adding a proxy or registration. Root and consuming
    boundaries select the public identity while manifests retain the source
    mapping and registration identity, caching, lifespan, and cleanup ownership
    remain unchanged.


2.0.0b15
--------

    Let run-once bundles select ``run_once_per="boundary"``, ``"scope"``, or
    ``"container"``. The default keeps per-builder behavior; wider choices
    share a run history across boundaries and scope overlays.


2.0.0b14
--------

    Add ``ProviderMapGroup`` and registration ``contributes=`` metadata for
    explicitly curated provider maps. Group membership is selected before map
    target compilation and does not alter ordinary service resolution.


2.0.0b13
--------

    Add frozen partial diagnostic graphs for failed builds, including bounded
    compilation attempts, witness paths, candidate outcomes, cycle back
    references, and CLI rendering through ``graph --on-error partial``.

    Record parameter-policy outcomes and generic substitutions in compiled
    graph metadata. Expose argument and specialization explanations through the
    Python API and ``clean-ioc explain`` CLI without re-running user callbacks.

    Allow subclass discovery rules to declare module names with
    ``ensure_import_modules=``. Build imports every declared module before taking any
    live subclass snapshot, making discovery independent of rule order. Package
    children remain opt-in through ``include_children=True``. Built containers and
    scopes expose the concrete imported names through ``ensured_import_modules``.

2.0.0b12
--------

    Support native and backported Python type aliases across composition,
    generic specialization, graph tooling, and resolution while preserving
    nominal NewType identity. Keep canonical class, generic, union, and provider
    lookups on the existing fast paths without repeated alias normalization.

    Add lazy provider maps with pure callable keys evaluated during compilation.
    Inject read-only mappings of individually invocable sync or async providers
    with frozen target selection, ordinary scope and cleanup ownership, and
    redacted graph metadata.

    Add structural generic factory registration with ``register_pattern()``.
    Compile nested and repeated TypeVar bindings, class bounds/constraints,
    deterministic specificity and ambiguity diagnostics, and closed Boundary
    exposure using the existing frozen activation and ownership plans.
    Exact registrations precede structural patterns and open fallbacks.
    Matching remains build-time only; unseen runtime requests stay unavailable.

    Rename ``Assembly`` to ``Boundary`` and ``clean_ioc.assemblies`` to
    ``clean_ioc.boundaries``. Builders now use ``install_boundary()``;
    component, graph, provenance, and validation metadata use ``boundary``
    or ``boundaries``. Diagnostics and graph diffs use Boundary terminology.
    The old API names are removed without compatibility aliases.
    Bundles, ``root_bundle``, ``Expose``, and ``Use`` keep their behavior.
    Graph manifests use ``boundaries``, ``boundary``, and ``source_boundary``
    fields. Graph manifests, build reports, and ownership reports are unversioned
    during beta. Remove schema version fields, version checks, and legacy
    comparison branches. Regenerate saved graphs and baselines when their
    format changes; schema versioning will begin after beta.


2.0.0b11
--------
    Support constructor injection for directly registered closed generic classes
    and closed service/implementation pairs, preserving the original class.
    Specialise nested and inherited constructor dependencies from implementation
    bindings, validate argument names against the real constructor, and report
    missing closed dependencies during build. Correct constructor activation and
    implementation type metadata. Public generic argument mappings continue to
    follow the registered service for compatibility.


2.0.0b10
--------
    Support explicit union service keys with ``TypeForm`` annotations that
    preserve union result types across registration, resolution and FastAPI.
    Add a direct ``typing_extensions>=4.13.0`` dependency. Union registrations
    require a factory, instance or implementation and do not register members.
    Fix union service filters and canonicalize union identities in tooling;
    existing union-containing graph fingerprints may change.


2.0.0b9
-------
    Rename the default ``once_per_graph`` lifespan to ``per_resolution`` across
    the public API, compiled metadata, diagnostics, and runtime internals so its
    top-level resolution reuse boundary is explicit.


2.0.0b8
-------
    Separate custom-rule execution from warning strictness. Replace
    ``strict_only`` with the ``mode="build" | "validation"`` selector (defaulting
    to build). Build and validate-only rules execute in disjoint phases, while
    ``validation_report()`` retains stored build findings while adding fresh
    validate-only findings. ``clean-ioc check`` exercises both phases in strict
    and non-strict modes without rerunning build rules.


2.0.0b7
-------
    Add a dependency-free ASGI extension for application lifespan ownership,
    per-operation scopes, raw connection values, and framework-light headers,
    with a separate minimal health-check server example.


2.0.0b6
-------
    Add immutable compilation explanations with selected and rejected candidates,
    stable reason codes, declaration provenance, and ``clean-ioc explain``.
    Add compiled cache and cleanup ownership proofs, owner-correct resource
    finalization, closed-scope safety, and ``clean-ioc ownership``.
    Add typed ``Provider[T]`` and ``AsyncProvider[T]`` handles that execute frozen
    deferred plans without adding service lookup to the runtime hot path.
    Add compile-time assemblies with private-by-default bundle registrations,
    unchanged exposures, explicit root and cross-assembly uses, overlay support,
    structured visibility diagnostics, provenance, and manifest-schema-3 tooling.
    Expand BenchBro coverage for compiler features, strict validation, ownership,
    runtime scaling, allocations, and FastAPI request integration.
2.0.0b5
-------
    Add strict-only custom graph rules that defer expensive validation and AST
    inspection until an explicit validation report or CLI check.
    Make ``clean-ioc check`` strict by default, retaining ``--no-strict`` for
    lightweight checks, and document factory functions returning built containers.


2.0.0b4
-------
    Pass one ephemeral ``ValidationContext`` to custom graph rules and add lazy,
    per-build AST inspection for Python implementation types.


2.0.0b3
-------
    Add reusable custom build-time graph validation rules with structured findings,
    overlay inheritance, and path-aware traversal of compiled occurrences.


2.0.0b2
-------
    Require Python 3.11 or newer.
    Package optional FastAPI boundary declarations as a run-once-per-builder
    ``FastAPIBundle`` and complete the shared builder protocol for nested bundles.


2.0.0b1
-------
    Split mutable composition into ``ContainerBuilder`` and ``ScopeBuilder`` and
    make ``Container`` and ``Scope`` immutable runtime types.
    Compile occurrence-specific component plans at ``build()`` without invoking
    constructors, factories, generators, or context managers.
    Replace ``dependency_config`` and mutable ``DependencySettings`` with one
    ``arguments`` API for fixed values, explicit component selection, and pure
    build-time derivation; remove runtime value providers and list reducers.
    Add immutable user-defined ``build_args`` to root and overlay compilation,
    exposing them to derivation and component filters, with
    ``build_arg(name, default=...)`` for explicit frozen-value projection,
    without implicit runtime injection or disclosure through graph diagnostics.
    Add ``inject()`` for forcing unnamed injection over a Python default and
    ``generic_arg(...)`` for freezing an owning component's generic binding.
    Execute frozen activation instructions without allocating legacy dependency
    graph nodes during normal resolution.
    Specialize compiled runtime steps by lifespan, freeze sync capability and
    default root selection at build, and defer runtime UUID creation until an ID
    is inspected, reducing resolution and ordinary scope-creation overhead.
    Make the compiled builder/runtime design the only public API: retire the V1
    container and its registration/node filters, remove compatibility aliases,
    and expose the implementation through ``clean_ioc.container`` rather than a
    versioned module.
    Replace public registration/node filtering with the immutable ``Component``
    model and shared ``clean_ioc.component_filters`` predicates.
    Add declared scope slots and locked ``Scope.provide()`` values for FastAPI and
    other late framework inputs.
    Add experimental scope overlays whose singletons belong to the built scope and
    descendants.
    Defer subclass, closed-generic, and generic-decorator discovery until
    ``build()``, making the successful build snapshot complete and immutable.
    Specialize closed and open generic factory dependencies at build time, with
    explicit ``factory_specialization`` support for otherwise hidden TypeVars.
    Replace the sealed-container prototype with BenchBro build, runtime, scope,
    request-slot, and Python-allocation experiments.
    Add entry-point markers, aggregated structured build reports, complete compiled
    graph inspection, deterministic redacted manifests, semantic graph diffs, and
    the ``clean-ioc check|graph|diff`` command-line interface.
    Anchor inherited root singletons to their frozen root activation plans and
    make a built scope overlay a fresh scoped-cache boundary.
    Reject direct and transitive ``once_per_graph`` dependencies beneath scoped
    or singleton components as captive dependencies during ``build()``.
    Modernize the FastAPI extension for FastAPI 0.121+, with one-call ASGI
    installation, HTTP and WebSocket scopes, automatic request/header values,
    full-response cleanup, and startup validation of every ``Resolve`` route.
    Remove the ``scoped_teardown`` registration option; generator and context-manager
    factories now provide the single resource-cleanup model.
    Make decorators stable builder definitions with IDs, owned metadata, patch/remove
    operations, one ``when=`` filter, build-time validation, z-index graph rendering,
    and open-generic specialization from actual compiled plans.
    Replace the public V2 ``Lifespan`` enum values with ``Literal`` string arguments
    and expose those same strings through components, filters, and graph manifests.
    Compile pre-configurations as stable, shared singleton initializers with one
    ``when=`` filter, declaration ordering, generic matching, captive-dependency
    validation, concurrent single-flight execution, owner-correct cleanup, and
    deterministic failure/retry behavior.


1.25.0
------
    Add static ``Container.validate()`` checks for missing registrations, circular
    dependencies, captive scoped dependencies, and async-only graphs.
    Add ``Container.explain()`` with readable text and Mermaid dependency plans.
    Raise dedicated ``CircularDependencyError`` and ``CaptiveDependencyError``
    exceptions during runtime resolution.
    Coordinate first-time scoped and singleton activation across concurrent threads
    and async tasks, including safe failure and retry behavior.
    Expand FastAPI support from 0.101.x to all compatible 0.x releases and test both
    the minimum and latest supported versions in CI.
    Add a runnable FastAPI Clean Architecture example, reproducible microbenchmarks,
    and a documentation and project-positioning overhaul.


0.0.1
-----
    Registration and resolving works.
    Resolve errors easy to trace.
    Open generics working well.
    Instance, factory and implementation registration works
    Decorators working.
    Open generic decoration working
    Scopes working (need to test these with multi threading)
    Allow for named registrations
    Support for list registrations

    Not tested for thread safety and performance yet


0.0.2
-----
    Add support for subclass registration
    Add first support for modules
    Add first README


0.0.3
-----
    Fixes around Scopes
    replace dependency_settings with dependency_config in registration


0.0.4
-----
    Lifestyles changed to Lifespans
    Added support for the dependency nodes and dependency context
    Improved Generic Decorators resolving
    Added factory for a dictionary

0.0.5
-----
    Fixed decorator resolving order


0.0.6
-----
    Added the has_registration to the container
    Added depenency_settings to Decotator registration
    Basics for DependencyGraph


0.1.0
-----
    Move from Beta to Production



0.1.1
-----
    Add pre configurations


0.1.2
-----
    Improve dependency graph modelling
    Add ability for kwargs in dependency settings
    Add generics detection for typing.Protocol

0.1.3
-----
    Fix register method signature for scopes

0.2.0
-----
    Change default registration filter for dependencies from all registrations to is not named
    Add tags feature

0.2.1
-----
    Add more registration filters for tags

0.3.0
-----
    container.resolve, resolver.resolve and scope.resolve now have better type safety
    Scopes can new be context manager and async context manager
    Scopes now track all instances it created by service_type, this enables easy access from the functions on scope teardown
    List reduction filters for list resolving
    Added support for parent context filters

0.3.1
-----
    Add a base module class
    Add fastapi extension

0.3.2
-----
    Change base module class to not need a child class to call super().__init__ 


0.9.0
-----
    Add support for scoped teardowns
    Add parent decorator contexts
    Make dependency graphs and object graphs uniform with each other

0.10.0
-----
    Add py.typed files

0.11.0
-----
    Remove deprecated container.append_module()
    Add unparenting to cached nodes after resolving context is complete to avoid potential memory leaks

0.12.0
-----
    Added predicates for registration filters
    Fix bug with OnlyRunOncePerInstanceBundle
    Added future support for python 3.12 generics

0.16.0
-----
    BREAKING CHANGES:
    Removed ParentContext and DecoratorContext and just use Nodes directly
    DecoratorContextFilter replaced with NodeFilter
    ParentContextFilter replaced with NodeFilter
    clean_ioc.dependency_context_filters replaces with clean_ioc.node_filters
    parent_context_filter arg replaced with parent_node_filter in all registartion methods
    decorator_context_filter arg replaced with decorator_node_filter in all decorator methods


0.16.1
-----
    make Tag class destructurable for filter functions

0.17.0
-----
    improvements to how generic type args are mapped in generic dependencies
    export fast api extension dependencies as already wrapped in Depends
    Remove dynamic name generation when regestering subclasses
    more node filters
    more registration filters
    improve typing for nodes


0.18.0
-----
    container.register(ServiceType, ImplementationType) now allows resolving from implementation types
        container.resolve(ServiceType) and container.resolve(ImplementationType) both work for resolving.

0.18.1
-----
    FIX: pre_configurations failed wehen run in async mode.

1.0.0
-----
    First proper release
    Scopes can now spawn new scopes.
    Pre configrations api has been improved
    Scoped lifespan now acts as a singleton in a container
    Container can now be used as a context manager the same way scopes can.
    Container can now how scoped teardowns and generator factories on sigletons the same way scopes can.

1.1.0
-----
    Decorators can now be functions or generators
    Pre-configurations can now be functions or generators
