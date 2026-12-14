# Lifespans

```python
from clean_ioc import ContainerBuilder
```

The `lifespan=` argument accepts `"auto"`, `"transient"`, `"per_resolution"`, `"scoped"`, or `"singleton"`.
For constructors and factories, the default `"auto"` means `"per_resolution"` with `scope="current"` and
`"scoped"` with `scope="per_call"` or `scope="task_per_call"`. [Supplied instances](#supplied-instances)
have their own rule. Compiled components always show a concrete lifespan. The exported `Lifespan` alias
names the four concrete lifespans. `LifespanPolicy` and `ScopePolicy` name the registration choices.

## `transient`

A new value is activated for every dependency edge:

```python
builder = ContainerBuilder()
builder.register(A, lifespan="transient")
container = builder.build()

assert container.resolve(A) is not container.resolve(A)
```

## `per_resolution`

The default lifespan reuses a component within one top-level resolve and discards it afterward:

```python
class Pair:
    def __init__(self, first: A, second: A):
        self.first = first
        self.second = second


builder = ContainerBuilder()
builder.register(A)
builder.register(Pair)
container = builder.build()

pair = container.resolve(Pair)
assert pair.first is pair.second
assert container.resolve(Pair).first is not pair.first
```

## `scoped`

A scoped component is cached by a runtime scope:

```python
builder = ContainerBuilder()
builder.register(A, lifespan="scoped")
container = builder.build()

with container.new_scope() as scope:
    assert scope.resolve(A) is scope.resolve(A)
```

Nested scopes inherit already-created parent scoped values.

For a separate scoped cache around every method invocation, use [`scope="per_call"`](scopes.md#one-scope-per-method-call).
For async-only services that need cleanup protected from caller cancellation, use
[`scope="task_per_call"`](scopes.md#one-task-per-asynchronous-call). Both policies accept only `lifespan="auto"`
or `lifespan="scoped"`.

`patch_component(..., scope="per_call")` can change the policy on an existing component. A patch that omits `scope`
keeps its prior setting; a patch that omits `lifespan` or passes `None` keeps its prior declaration. Invalid combined
policies fail before any part of the patch is applied.

## `singleton`

A root singleton belongs to the immutable container and is shared by every child scope:

```python
builder = ContainerBuilder()
builder.register(A, lifespan="singleton")
container = builder.build()

assert container.resolve(A) is container.new_scope().resolve(A)
```

A singleton registered on `ScopeBuilder` instead belongs to the built overlay scope and its descendants.

## Supplied instances

When you register an object with `instance=`, you retain ownership of the object and its cleanup.
Its effective lifespan is `"singleton"` if you explicitly request it and `"scoped"` for every other
valid declaration, including `"auto"`, `"transient"` and `"per_resolution"`.

`patch_component()` applies the same rule after validating the combined lifespan and scope.
Changing only the tags leaves the effective lifespan intact.

```python
import clean_ioc.component_filters as cf
from clean_ioc import ContainerBuilder, Tag


class Settings:
    pass


settings = Settings()
builder = ContainerBuilder()
settings_id = builder.register(Settings, instance=settings)
builder.patch_component(Settings, settings_id, tags=[Tag("configured")])

assert builder.get_component_ids(Settings, filter=cf.has_lifespan("scoped")) == [settings_id]
with builder.build() as container:
    assert container.resolve(Settings) is settings
```

## Captive dependencies

`per_resolution` is resolution-local state. A scoped or singleton component cannot retain it because the cached owner would carry that instance into later top-level resolves. `verify()` reports both direct and transitive captures as policy findings:

```text
singleton -> per_resolution                invalid
singleton -> transient -> per_resolution   invalid
scoped -> per_resolution                    invalid
scoped -> transient -> per_resolution       invalid
```

A plain transient dependency remains valid beneath a scoped or singleton owner. A transient does not, however, hide an invalid lifespan deeper in its dependency tree.

Verification also reports a singleton plan that retains a scoped component created by the container.
A singleton may retain a caller-supplied `instance=`. Shorter-lived components may depend on longer-lived
components, so `per_resolution -> scoped` and `per_resolution -> singleton` are valid.

These analysis-only checks happen before user activation and cover constructors, factories, decorators, collections, component edges
selected by argument policies, pre-configuration dependencies, and supplied scope slots. A singleton therefore cannot
capture a late-bound request value declared with `declare_slot(T, target="scoped")`. Captive paths are reported with the
`captive-runtime-scope` issue code; ordinary lifespan violations retain `captive-dependency`.
Container inputs declared with `declare_slot(..., target="container")` may be
captured by singletons. Both slot lifetimes keep supplied instances caller-owned;
see [supplied slots](slots.md).

`ResolutionContext` is effective `per_resolution` state. Scoped and singleton components cannot capture it, directly
or through a transient, decorator, collection, argument policy, or pre-configuration; those failures use
`captive-resolution-context`. `Scope` is effective scoped state and cannot be captured by a singleton. A retained
resolution context also stops accepting calls when its top-level resolution finishes.

## Cleanup ownership

Ownership is compiled for every occurrence. Its inspection report is available after `result = builder.verify()` from
`result.graph.ownership_report()`. Production build skips policy audits while enforcing actual runtime cleanup and owner guards. Generator and
context-manager cleanup follows that frozen decision:

- scoped value → scope exit;
- root singleton → container exit;
- overlay singleton → built `ScopeBuilder` scope exit.
- cleanup-bearing transient beneath a singleton → that singleton's declaring owner;
- other cleanup-bearing transient or per-resolution value → resolving scope exit.

Closing attempts every finalizer in reverse acquisition order. If several fail, cleanup continues and the failures are
raised as an `ExceptionGroup` in finalization order. Closed scopes reject resolution, provision, and child-scope
creation with `ScopeClosedError`.

Managed provider acquisitions preserve registration lifespans: scoped values close at block exit, per-resolution values share during initial acquisition, and singleton values retain their declaring owner. A singleton consumer may retain a managed handle for scoped resources; internal captive dependencies remain invalid. See [managed resource providers](advanced/special-dependency-types.md#managed-resource-providers).
