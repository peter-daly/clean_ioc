"""Factory invocation and resource cleanup for compiled activation."""

from __future__ import annotations

import abc
import inspect
import types
from collections.abc import Callable
from contextlib import _AsyncGeneratorContextManager, _GeneratorContextManager
from typing import Any, Protocol, TypeVar

_Owner = TypeVar("_Owner", contravariant=True)


class _FinalizerContext(Protocol[_Owner]):
    def add_finalizer(self, owner: _Owner, finalizer: Callable[[], Any], /) -> None: ...


class Activator(abc.ABC):
    @classmethod
    @abc.abstractmethod
    def activate(
        cls, factory: Callable, resolved_dependencies: dict[str, Any], context: _FinalizerContext[_Owner], owner: _Owner
    ) -> Any: ...

    @classmethod
    @abc.abstractmethod
    async def activate_async(
        cls, factory: Callable, resolved_dependencies: dict[str, Any], context: _FinalizerContext[_Owner], owner: _Owner
    ) -> Any: ...


class FactoryActivator(Activator):
    @classmethod
    def _contextmanager_finalizer(cls, cm: _GeneratorContextManager):
        def inner():
            cm.__exit__(None, None, None)

        return inner

    @classmethod
    def _asynccontextmanager_finalizer(cls, cm: _AsyncGeneratorContextManager):
        async def inner():
            await cm.__aexit__(None, None, None)

        return inner

    @classmethod
    def activate(
        cls, factory: Callable, resolved_dependencies: dict[str, Any], context: _FinalizerContext[_Owner], owner: _Owner
    ):
        instance = factory(**resolved_dependencies)

        # Contextlib's generator-backed managers register cleanup before entry.
        if isinstance(instance, _GeneratorContextManager):
            context.add_finalizer(owner, cls._contextmanager_finalizer(instance))
            return instance.__enter__()

        return instance

    @classmethod
    async def activate_async(
        cls, factory: Callable, resolved_dependencies: dict[str, Any], context: _FinalizerContext[_Owner], owner: _Owner
    ):
        instance = cls.activate(factory, resolved_dependencies, context, owner)

        if isinstance(instance, _AsyncGeneratorContextManager):
            context.add_finalizer(owner, cls._asynccontextmanager_finalizer(instance))
            return await instance.__aenter__()

        return instance


class GeneratorActivator(Activator):
    @classmethod
    def _generator_close(cls, generator: types.GeneratorType):
        def inner():
            try:
                next(generator)
                generator.close()
            except StopIteration:
                pass

        return inner

    @classmethod
    def activate(
        cls,
        factory: Callable,
        resolved_dependencies: dict[str, Any],
        context: _FinalizerContext[_Owner],
        owner: _Owner,
    ):
        generator = factory(**resolved_dependencies)
        instance = next(generator)
        context.add_finalizer(owner, cls._generator_close(generator))
        return instance

    @classmethod
    async def activate_async(
        cls, factory: Callable, resolved_dependencies: dict[str, Any], context: _FinalizerContext[_Owner], owner: _Owner
    ):
        return cls.activate(factory, resolved_dependencies, context, owner)


class AsyncFactoryActivator(Activator):
    @classmethod
    def activate(
        cls,
        factory: Callable,
        resolved_dependencies: dict[str, Any],
        context: _FinalizerContext[_Owner],
        owner: _Owner,
    ):
        raise Exception("Only async allowed")

    @classmethod
    async def activate_async(
        cls,
        factory: Callable,
        resolved_dependencies: dict[str, Any],
        context: _FinalizerContext[_Owner],
        owner: _Owner,
    ):
        return await factory(**resolved_dependencies)


class AsyncGeneratorActivator(Activator):
    @classmethod
    def _generator_close(cls, generator: types.AsyncGeneratorType):
        async def inner():
            try:
                await anext(generator)
                await generator.aclose()
            except StopAsyncIteration:
                pass

        return inner

    @classmethod
    def activate(
        cls,
        factory: Callable,
        resolved_dependencies: dict[str, Any],
        context: _FinalizerContext[_Owner],
        owner: _Owner,
    ):
        raise Exception("Only async allowed")

    @classmethod
    async def activate_async(
        cls,
        factory: Callable,
        resolved_dependencies: dict[str, Any],
        context: _FinalizerContext[_Owner],
        owner: _Owner,
    ):
        generator = factory(**resolved_dependencies)
        instance = await anext(generator)
        context.add_finalizer(owner, cls._generator_close(generator))
        return instance


def _classify_factory(creator_function: Callable) -> type[Activator]:
    """Select how to invoke a factory without calling it."""
    if inspect.iscoroutinefunction(creator_function):
        return AsyncFactoryActivator
    if inspect.isasyncgenfunction(creator_function):
        return AsyncGeneratorActivator
    if inspect.isgeneratorfunction(creator_function):
        return GeneratorActivator
    return FactoryActivator


def _requires_async(activator_class: type[Activator], implementation: Any) -> bool:
    if activator_class in (AsyncFactoryActivator, AsyncGeneratorActivator):
        return True
    # Context manager decorators can hide a generator behind a synchronous factory.
    wrapped = getattr(implementation, "__wrapped__", None)
    return wrapped is not None and (inspect.iscoroutinefunction(wrapped) or inspect.isasyncgenfunction(wrapped))


def _manages_cleanup(activator_class: type[Activator], implementation: Any) -> bool:
    if activator_class in (GeneratorActivator, AsyncGeneratorActivator):
        return True
    wrapped = getattr(implementation, "__wrapped__", None)
    return wrapped is not None and (inspect.isgeneratorfunction(wrapped) or inspect.isasyncgenfunction(wrapped))
