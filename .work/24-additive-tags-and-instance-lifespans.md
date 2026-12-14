# 24 — Additive component tags and instance lifespans

**Implemented and independently reviewed** · 14 December 2026 · Baseline Clean IoC 2.2.0

GPT-6.2 Sol implemented the changes at high reasoning effort. A separate GPT-6.2 Sol
reviewer at high reasoning effort approved the implementation after verifying the fix
for callbacks that compare tag tuples by identity.

## Problem Statement

Two receiver bundles share a scoped `ReplyContext` fallback. The first registers it with
`source=orders`. The second contributes `source=billing`. A `tags` patch loses the first
value because it merges by name. Registering a replacement changes the ID that consumers
and decorators already use. Bundles then have to accumulate tags themselves and exclude
superseded registrations from selection.

A separate bug makes even an empty patch observable. A supplied `instance=` defaults to
the declared lifespan `auto` and an effective lifespan of `scoped`. Patching recalculates
`auto` for the current scope as `per_resolution`, skipping the rule for supplied instances.
The same object still resolves, but a singleton that depends on it now fails `verify()`
with `captive-dependency`.

## Solution

**A registration can have several values for one tag name. Each exact pair appears
only once, in first-seen order.** Apply this rule both at initial registration and when
adding tags through the new keyword-only `add_tags: Iterable[Tag] | None = None` on
`ComponentBuilder.patch_component()`. Bundles can contribute tags to the same ID before
compilation. Keep the existing `tags` patch for updates by name.

Fix the supplied-instance lifespan bug independently so a metadata patch preserves
the effective lifespan and the outcome of lifespan validation.

## User Stories

1. As a bundle author, I want to add a second value under an existing tag name so both sources can select the same fallback.
2. As a bundle author, I want to pass a generator directly so I can contribute tags without maintaining a separate collection.
3. As a bundle author, I want repeated contributions to be harmless so I can reuse a bundle without checking its tags first.
4. As a consumer, I want my existing ID binding and decorator to keep working when another bundle contributes tags.
5. As an application author, I want a shared scoped service to retain its scope and a singleton resource to keep its cleanup owner.
6. As a boundary owner, I want private components to remain private when their tags change.
7. As a maintainer, I want a supplied instance to retain its effective lifespan through metadata changes so verification stays valid.
8. As a policy author, I want filters, validation and graph inspection to see the same tag pairs.
9. As an existing caller, I want to keep using `tags` to update values by name.

## Implementation Decisions

### A. Apply the supplied-instance lifespan rule consistently

Omitting `scope` keeps the declared scope. Omitting `lifespan` or passing `lifespan=None`
keeps the declared lifespan. Validate the combined declarations before applying the
existing instance rule. Registration and patching should agree on the effective lifespan
for the same valid inputs.

| Declaration with `scope="current"` | Supplied instance | Constructor or factory |
| --- | --- | --- |
| `auto` | `scoped` | `per_resolution` |
| `transient` | `scoped` | `transient` |
| `per_resolution` | `scoped` | `per_resolution` |
| `scoped` | `scoped` | `scoped` |
| `singleton` | `singleton` | `singleton` |

**Compatibility decision.** The fix also applies to explicit instance patches.
For example, patching a singleton instance back to `auto` yields `scoped`. Explicit
`transient` and `per_resolution` patches likewise yield `scoped`, matching initial
registration. Document this observable change. Keep the existing restrictions on
`per_call` and `task_per_call` and retain caller ownership of supplied objects.

### B. Keep the first occurrence of each tag pair

Each `Tag` keeps a single `str | None` value. A component can carry both
`Tag("source", "orders")` and `Tag("source", "billing")`. Compare names and values
exactly, including case and whitespace. An omitted value equals `None`. The empty
string is distinct.

- **Initial registration** keeps the first occurrence of each `(name, value)` pair
  and silently skips later copies. Apply this to `register()`, `register_fallback()`,
  `register_pattern()`, discovered subclasses and registrations generated from templates.
- **Additive patching** preserves the existing sequence and appends unseen pairs in
  input order. Skip pairs already on this registration or seen earlier in the same call.
- **Deduplicate within each registration.** Distinct registrations can carry identical
  tags and retain separate IDs. Decorator, slot and explicit boundary alias tags keep
  their existing behaviour.

Both operations accept one-shot iterables. Registering a sequence in one call must
produce the same tags as registering any prefix and contributing the rest through
one or more additive patches.

### C. Patch a component by ID

Expose `add_tags` on the public builder protocol and the shared builder implementation.
Keep the return value `None`. Use the existing service and ID lookup, including aliases
and discovered registrations. A successful patch updates one declaration in place.

- Treat omitted or `None` tag arguments as absent. Empty additions and repeated contributions leave tags unchanged.
- Allow other patch fields alongside `add_tags`. If both `tags` and `add_tags` are non-`None`,
  raise `ValueError` naming both arguments before consuming either iterable or applying any field.
  This includes two empty iterables.
- Consume additions once during patching. If iteration raises, propagate the original error,
  including `KeyError`, without retrying lookup or committing a partial patch. Preserve
  the existing retry and partial-update behaviour of the separate `tags` path.

The table gives the exact expected sequence. A bare name denotes a value of `None`.

| Initial registration input | `add_tags` input | Result |
| --- | --- | --- |
| None | `source=orders` | `source=orders` |
| `source=orders`, `source=billing`, `source=orders` | Omitted | `source=orders`, `source=billing` |
| `source=orders` | `source=billing` | `source=orders`, `source=billing` |
| `source=orders` | `source=orders` | `source=orders` |
| `source=orders` | `source=billing`, `region=eu`, `source=returns` | `source=orders`, `source=billing`, `region=eu`, `source=returns` |
| `source=orders` | `source=orders`, `source=billing`, `source=billing` | `source=orders`, `source=billing` |
| `source=orders` | `Source=orders`, `source=Orders` | `source=orders`, `Source=orders`, `source=Orders` |
| `source` | `source=orders`, `source=""`, `source` | `source`, `source=orders`, `source=""` |
| `A`, `A` | `A`, `B` | `A`, `B` |
| `source=orders`, `source=billing` | Empty | `source=orders`, `source=billing` |

**Existing `tags` behaviour.** A later `tags` patch still merges the whole sequence by
name, keeping the last value at the first position for that name. With `source=orders`
and `source=billing` present, patching `tags` with only `region=eu` leaves
`source=billing`, `region=eu`. Even an empty `tags` iterable can collapse repeated names.
Process the patch input in full. A `tags` patch containing `source=orders`,
`source=billing`, `source=orders` keeps `source=orders` for that name.

An additive patch preserves ID, registration order, precedence, preferences, fallback
status, factory, arguments, decorators, lifespan and scope unless a supported field is
explicitly changed. A new tag can make an existing predicate match. Normal selection
and visibility rules then apply, including the public tags of explicit boundary aliases.

**Compatibility with 2.2.0.** Initial registration previously retained exact duplicates.
Callbacks, templates and graph inspection will see one copy. Graph fingerprints can
change for affected registrations. A later `tags` patch operates on the stored sequence.
Two unaliased exposures in one boundary that differ only by the number of copies of a
pair will share a public identity. For distinct registrations this triggers
`boundary-expose-ambiguous`. Give those exposures distinct public names or tag values.

## Testing Decisions

Use the public builder, verification report and runtime. Follow the existing component
patch, boundary composition, selected registration and runtime profiling tests. Compare
observable behaviour with an equivalent fresh registration. Use a fresh builder for each
`build()` or `verify()` because each admitted compilation consumes its builder.

### A. Lifespan acceptance criteria

- [x] Register a supplied instance and a singleton consumer. Compare the unpatched control
  with an empty patch, a `tags` patch and a precedence-only patch. In each case
  `cf.has_lifespan("scoped")` finds the original ID, the graph reports `scoped`,
  verification succeeds and the consumer receives the supplied object.
- [x] Exercise the lifespan table for initial registration, explicit changes and a subsequent
  metadata patch. Cover ordinary and fallback instances, a transition to `singleton` and
  back to `auto`, and an invalid scope combination that leaves the registration intact.
- [x] Keep a negative control where a singleton captures a genuine `per_resolution` service.
  Verification must still report `captive-dependency`. Existing patch failure tests must pass.

### B. Registration and additive tagging acceptance criteria

- [x] Register the source values `orders`, `billing`, `orders` in one call and in batches
  split at each position. Every case must expose exactly `orders`, `billing` in that order.
  Cover initial duplicates in ordinary, fallback, pattern, discovered and template-generated
  registrations. Check that two registrations can independently carry the same pair.
- [x] Assert the exact ordered tag tuples in the table through `selected_registrations` by ID.
  Repeat a patch, pass a one-shot generator and verify that later input mutations have no effect.
  Confirm that `Tag("source")` and `Tag("source", None)` compare as duplicates and
  that values differing only in whitespace remain distinct.
  Check `None` directly because `cf.has_tag(name, None)` accepts any value for that name.
- [x] Check that conflicting tag arguments raise `ValueError` even with empty inputs.
  Check generators that yield once then raise `KeyError` or `ValueError`. In each failure
  case, the original tags and all other registration settings remain intact.
  Cover a successful combined patch, the legacy merge after additive updates and a
  legacy `tags` patch whose last pair repeats its first.
- [x] Register scoped `ReplyContext` with `source=orders`. Bind a consumer with
  `select(cf.with_id(component_id))` and target a decorator by that ID **before** adding
  `source=billing`. Both `cf.has_tag` filters, their conjunction, the ID and the consumer must
  return the same decorated object. The collection contains it exactly once. A sibling
  scope gets a different object. Repeat for a fallback.
- [x] Add a matching ordinary registration alongside the fallback. It wins where both
  match. The fallback still serves its exclusive tag. Patching an earlier ordinary
  registration leaves its peers' tags, collection order and existing precedence intact.
- [x] Exercise a singleton generator factory with a configured argument. Resolve by both
  tags from sibling scopes. Expect one activation with the configured value and one
  cleanup at container exit. Repeat the supplied-instance regression with `add_tags`.
- [x] Check builder previews with `get_component_ids()`. In a separate verification run,
  require both pairs with `policies.require_tags` targeted by ID and inspect the graph.
  Omitting the contribution in a control must produce `policy-missing-tag`.
- [x] Patch a private registration from its owning boundary. Verify isolation from root
  and sibling registrations. Root attempts to patch it must still fail with
  `boundary-private-component`. An unaliased exposure carries the added tags, while an
  explicit alias keeps its own public tags.
- [x] Expose two registrations by ID in one boundary with the same service and name.
  Initial tags `[A]` and `[A, A]` must trigger `boundary-expose-ambiguous`. Distinct
  values for the same tag name must keep the exposures distinct.
- [x] Patch an overlay-local registration without affecting the parent. Check that even
  an empty addition raises `KeyError` for an unknown ID or `BuilderAlreadyBuiltError`
  on a builder consumed by `build()` or `verify()`.

Run the runtime cases both plain and with `Instrumentation(ResolutionProfiler())`.
Compilation profiling alone does not exercise instrumented resolution.

## Out of Scope

Automatic tag propagation, choosing a shared registration for a bundle, registration
deduplication, changes to `patch_decorator()`, new selector semantics, runtime mutation
and changes to the compilation lifecycle are outside this work.

## Verification

The [component patch tests](../tests/test_component_patches.py) cover 142 cases.
The [bundle guide](../docs/bundles.md#sharing-a-registration-across-bundles) and
[lifespan guide](../docs/lifespans.md#supplied-instances) include runnable examples.
The [changelog](../CHANGES.rst) records both changes and the boundary compatibility impact.

Local `make ci` passed on all five supported Python versions, including Ruff, type
checking, the test suite, documentation examples and benchmark discovery. The strict
MkDocs build also passed. Skips reflect Python features unavailable on earlier versions.

| Python | Passed | Skipped |
| --- | ---: | ---: |
| 3.11.17 | 3,358 | 9 |
| 3.12.11 | 3,364 | 3 |
| 3.13.5 | 3,367 | 0 |
| 3.14.4 | 3,367 | 0 |
| 3.15.2 | 3,367 | 0 |
