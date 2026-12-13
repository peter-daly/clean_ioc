# Scopes and scope builders

An ordinary `Scope` is a lightweight runtime boundary. It reuses an already-compiled plan, owns scoped instances created within it, and runs their cleanup when it exits.

```python
from clean_ioc import ContainerBuilder


class DbConnection:
    pass


builder = ContainerBuilder()
builder.register(DbConnection, lifespan="scoped")
container = builder.build()

with container.new_scope() as scope:
    first = scope.resolve(DbConnection)
    second = scope.resolve(DbConnection)
    assert first is second
```

`new_scope()` reuses the compiled plan and inherits scoped instances already resolved by its ancestors by default.
Use `new_scope(inherit_scoped=False)` to start a fresh scoped cache. The child still shares singleton owners
and explicitly supplied slot values. Calling ordinary `new_scope()` on that child lets its nested scopes reuse
its scoped instances.

The [ASGI middleware](extensions/asgi.md) uses a fresh scoped cache for every HTTP request and WebSocket connection,
even when startup resolved the same registration. To share a resource across operations, register it as a
container-owned singleton when its dependencies support that lifetime, or provide a caller-owned instance through a
[declared container slot](slots.md).

## One scope per method call

Set `scope="per_call"` on a service registration when each operation needs its own scoped dependencies. Callers keep the
same service interface:

```python
from typing import Protocol

from clean_ioc import ContainerBuilder


class MessageProcessor(Protocol):
    def process(self, message: str) -> str: ...


class RequestState:
    pass


class ActualMessageProcessor:
    def __init__(self, state: RequestState):
        self.state = state

    def process(self, message: str) -> str:
        return message.upper()


builder = ContainerBuilder()
builder.register(RequestState, lifespan="scoped")
builder.register(MessageProcessor, ActualMessageProcessor, scope="per_call")
with builder.build() as container:
    processor = container.resolve(MessageProcessor)
    assert processor.process("first") == "FIRST"
    assert processor.process("second") == "SECOND"
```

Resolving `MessageProcessor` obtains a lightweight handle without creating `ActualMessageProcessor`. Each method call
creates a fresh scope, constructs the implementation and its dependencies, runs the method, and closes that scope. An
`async def` method performs activation, invocation, and cleanup asynchronously in the caller's task. Its scope also
closes on exceptions and cancellation. A synchronous method requires a fully synchronous activation and cleanup plan.

The declared contract must expose public instance methods on a class, ABC, or Protocol; inherited methods and
`__call__` are supported. An ABC may use private abstract helpers behind a public operation: the handle forwards the
public call to the real implementation. Private abstract members have raising stubs on the handle; they are not scope
entry points. Other abstract special methods, such as `__str__`, are unsupported. Public properties and other
descriptors, required public instance data, static and class operations, generator operations, and declared iterator or
generator results are rejected at build time. An effective subclass `ClassVar` declaration can replace inherited public
instance data; callable class variables are not forwarded. Contract attribute hooks, finalizers, and behavioral special
methods such as `__iter__` are unsupported. The handle uses object identity for `repr`, `str`, equality, and hashing even
when the contract defines stateful versions; a dataclass `__replace__` on the handle raises `NotImplementedError`.
Implementation-only hooks still run on the real instance. Known implementation and
decorator methods must match the contract's sync or async mode. Common iterator and awaitable results that escape an
unknown factory's static checks are rejected during invocation. Direct returns of the scoped implementation, any
decorator instance, or a method bound to one are also rejected before cleanup; statically identifiable `Self` and
service-fluent return contracts fail at build. Other resource-backed or lazy results must not outlive an invocation
scope; Python cannot determine the lifetime of arbitrary closures, nested objects, or returned values. Contracts with custom allocation
(`__new__`), metaclasses, or subclass hooks are also rejected because a forwarding handle cannot safely construct them.

An ordinary child scope still inherits already-created parent scoped values. Per-call scopes always start with an empty
scoped cache, while inheriting declared scope provisions and singleton owners. A handle obtained directly from a child
or overlay follows that scope and fails after it closes. A root singleton that retains a handle keeps the root's frozen
plan and owner even if the singleton was first resolved through a child or overlay.

## One task per asynchronous call

Use `scope="task_per_call"` when a caller may cancel an operation while its dependencies are closing. The same
per-call isolation and contract checks apply. Every forwarded operation must be an `async def`, including
`__call__` if present. The builder rejects synchronous and mixed contracts. Use `verify()` to check that known
implementations and decorators match the contract's async methods. Constructors and finalizers can still be
synchronous.

```python
import asyncio
from collections.abc import AsyncIterator
from contextvars import ContextVar
from typing import Protocol

from clean_ioc import ContainerBuilder

active = ContextVar("active", default=False)


class Session:
    pass


async def open_session() -> AsyncIterator[Session]:
    token = active.set(True)
    try:
        yield Session()
    finally:
        active.reset(token)


class Catalog(Protocol):
    async def lookup(self, key: str) -> str: ...


class LocalCatalog:
    def __init__(self, session: Session):
        self.session = session

    async def lookup(self, key: str) -> str:
        assert active.get()
        return key.upper()


async def main():
    builder = ContainerBuilder()
    builder.register(Session, factory=open_session, lifespan="scoped")
    builder.register(Catalog, LocalCatalog, scope="task_per_call")
    async with builder.build() as container:
        catalog = container.resolve(Catalog)
        assert await catalog.lookup("tea") == "TEA"
        assert not active.get()


asyncio.run(main())
```

Each call starts one asyncio task with a copy of the caller's context. That task creates the isolated scope,
activates the compiled target and decorators, runs the method, and closes the scope before returning. It acquires
collection members sequentially so their finalizers can reset tokens in the same context. Changes to `ContextVar`
bindings stay in the task. Mutable values in the copied context can still be shared. Nested `task_per_call` calls
each start a new task and close from the inside out. Allow for task scheduling overhead on very short calls.

### Cancellation and failures

* During activation or invocation, the handle forwards caller cancellation once. The scope closes resources
  acquired so far. The caller still receives `asyncio.CancelledError` if the method catches cancellation and returns.
* Once scope cleanup starts, caller cancellation cannot interrupt it. The handle waits through repeated
  cancellation and returns a successful result only after cleanup succeeds. There is no cleanup timeout.
  An operation that ignores cancellation or a finalizer that never finishes can keep the caller waiting.
* A single failure propagates directly. If activation or invocation and cleanup both fail, an `ExceptionGroup`
  contains the operation failure first and the cleanup failure second. Multiple finalizer failures stay grouped.
  With cancellation, catch `asyncio.CancelledError` and inspect its `__cause__` for accompanying failures.

Keep the bound scope and shared singleton owners open until all calls finish. Calls on a closed handle raise
`ScopeClosedError`. Closing an owner does not wait for active calls or extend the lifetime of shared resources.
Each invocation still closes its own scope. Protection applies to cancellation through the handle. Directly
cancelling the invocation task, shutting down the loop, or starting application background tasks falls outside
that guarantee.

## Async scopes and cleanup

```python
async with container.new_scope() as scope:
    connection = await scope.resolve_async(DbConnection)
```

Use async context management whenever a plan may contain async generators or async context managers.

Generator factories and context managers belong to the same owner as the cached value. Scoped cleanup runs when the scope exits; root singleton cleanup runs when the container exits.

ASGI operation scopes use the same inline async-scope cleanup. Cancellation during an awaited finalizer can
interrupt it.

## Declared scope slots

Framework and request values do not exist while the root plan is compiled. Declare those holes explicitly on the builder, then provide values before resolution:

```python
class RequestContext:
    pass


class Handler:
    def __init__(self, request: RequestContext):
        self.request = request


builder = ContainerBuilder()
builder.declare_slot(RequestContext, target="scoped")
builder.register(Handler)
container = builder.build()

with container.new_scope() as scope:
    scope.provide(RequestContext, RequestContext())
    handler = scope.resolve(Handler)
```

Use `declare_slot(T, target="container")` for an application startup input shared
by the container and every descendant. Container inputs must be supplied on the
owning root before resolution or warmup starts anywhere below it. Scoped inputs
inherit and can be overridden before the supplying scope starts resolving.

The [supplied slots guide](slots.md) covers stable bindings, names/tags,
conditional selection, readiness checks, collection fallback, and overlay rules.
Supplied values are caller-owned and are never entered or finalized by Clean IoC.

## ScopeBuilder overlays

A child scope with different registrations requires a matching retained `Composition`, a live parent, and a separate compilation:

```python
class PaymentGateway:
    pass


class ProductionGateway(PaymentGateway):
    pass


class TenantGateway(PaymentGateway):
    pass


builder = ContainerBuilder()
builder.register(PaymentGateway, ProductionGateway)
composition = builder.retain_composition()
container = builder.build()

from clean_ioc import ScopeBuilder
tenant_builder = ScopeBuilder(container, composition=composition)
tenant_builder.register(PaymentGateway, TenantGateway)

with tenant_builder.build() as tenant_scope:
    assert isinstance(tenant_scope.resolve(PaymentGateway), TenantGateway)

assert isinstance(container.resolve(PaymentGateway), ProductionGateway)
```

The handle is separate from the runtime and retains declaration values by identity. It has no close or context-manager
lifecycle. Verification captures a handle automatically on `result.composition`. Ordinary `new_scope()` needs no handle.
Child builders restore their own declarations and can build execution or verify the overlay. Runtimes retain no
inspection graph or report; keep the verification report for those reads.

An overlay singleton belongs to the built scope and its descendants. It is finalized when that built scope exits. An
inherited root singleton remains anchored to the root container's frozen activation plan and owner; overlay registrations
and decorators do not alter that plan.

A built overlay begins a new scoped cache boundary. An inherited scoped component can therefore use overlay dependencies
without reusing an instance created in the parent. Ordinary nested `new_scope()` calls retain their existing inheritance
semantics.

An overlay build also inherits the parent's immutable `build_args` and may shallowly override keys:

```python
tenant_scope = tenant_builder.build(build_args={"tenant": "acme"})
```

Components newly compiled for the overlay see the merged mapping. Anchored parent singleton and pre-configuration plans
retain the mapping under which the parent compiled, while ordinary `new_scope()` scopes reuse their parent's mapping
unchanged. Build a new root when a key must be absent because overlays do not have a build-argument removal sentinel.

## Scope API selection

| Need | API |
| --- | --- |
| Same composition, new cache boundary | `new_scope()` |
| Fresh scoped dependencies for each service method call | `register(..., scope="per_call")` |
| Async-only service with cleanup protected from caller cancellation | `register(..., scope="task_per_call")` |
| Supply a request/framework value | `declare_slot(..., target="scoped")` + `scope.provide()` |
| Supply an application startup instance | `declare_slot(..., target="container")` + `container.provide()` |
| Change child registrations/decorators | `ScopeBuilder(parent, composition=handle)` + `build()` |
| Change the application root | Create a new `ContainerBuilder` |

Scopes are idempotently closeable through synchronous or asynchronous context management. After exit, `resolve`,
`resolve_async`, `provide`, `new_scope`, and `ScopeBuilder(parent, composition=handle)` raise `ScopeClosedError`. Closing a parent does not
implicitly close child scopes that have their own boundary; integrations should still nest scope contexts so inherited
resources are not used after their owner closes.


A `ManagedProvider[T]` acquires its target in an isolated scope for each `with handle()` block; `AsyncManagedProvider[T]` uses `async with handle()`. Scoped caches do not inherit warmed parent values, while declared provisions follow the bound parent. Keep that owner open during the block. See [managed resource providers](advanced/special-dependency-types.md#managed-resource-providers).
