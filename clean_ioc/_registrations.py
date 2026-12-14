"""V2 registration declarations and their ordered service index."""

from __future__ import annotations

from collections import defaultdict, deque
from collections.abc import Callable, Iterable, Iterator, Sequence
from dataclasses import dataclass
from enum import IntEnum
from typing import Any
from uuid import uuid4

from funcie import constant

from ._activation import Activator, FactoryActivator, _classify_factory
from ._dependencies import (
    DependencyConfig,
    _Dependency,
    _dependency_config_to_subdependencies,
    _patch_dependencies,
    _set_up_dependencies,
)
from .components import ComponentActivation, Lifespan, LifespanPolicy, ScopePolicy
from .generic_utils import constructor_type
from .metadata import Tag


class _Lifespan(IntEnum):
    transient = 0
    per_resolution = 1
    scoped = 2
    singleton = 3


def _component_policy(lifespan: LifespanPolicy, scope: ScopePolicy) -> _Lifespan:
    if scope not in ("current", "per_call", "task_per_call"):
        raise ValueError(f"scope must be 'current', 'per_call' or 'task_per_call'; got {scope!r}")
    if lifespan == "auto":
        return _Lifespan.scoped if scope != "current" else _Lifespan.per_resolution
    try:
        concrete = _Lifespan[lifespan]
    except (KeyError, TypeError) as error:
        allowed = ", ".join(repr(value.name) for value in _Lifespan)
        raise ValueError(f"lifespan must be one of {allowed}; got {lifespan!r}") from error
    if scope != "current" and concrete is not _Lifespan.scoped:
        raise ValueError(f"scope={scope!r} requires lifespan='auto' or 'scoped'")
    return concrete


def _component_lifespan(lifespan: _Lifespan) -> Lifespan:
    return lifespan.name


def _registration_lifespan(lifespan: _Lifespan, *, is_instance: bool) -> _Lifespan:
    if is_instance and lifespan != _Lifespan.singleton:
        return _Lifespan.scoped
    return lifespan


def _append_unique_tags(tags: tuple[Tag, ...], additions: Iterable[Tag]) -> tuple[Tag, ...]:
    seen = {(tag.name, tag.value) for tag in tags}
    added = []
    for tag in additions:
        pair = (tag.name, tag.value)
        if pair not in seen:
            seen.add(pair)
            added.append(tag)
    if not tags and type(additions) is tuple and len(added) == len(additions):
        # Keep the supplied tuple visible to registration callbacks.
        return tuple(additions)
    return (*tags, *added) if added else tags


@dataclass(slots=True, eq=False)
class _Registration:
    id: str
    service_type: Any
    declared_service_type: Any
    implementation: Callable[..., Any]
    activator_class: type[Activator]
    lifespan: _Lifespan
    name: str | None
    tags: tuple[Tag, ...]
    dependencies: dict[str, _Dependency]
    is_instance: bool

    def patch(
        self,
        *,
        dependency_config: DependencyConfig | None,
        lifespan: _Lifespan,
        tags: Iterable[Tag] | None,
        add_tags: Iterable[Tag] | None = None,
    ) -> None:
        updated_tags = self.tags if add_tags is None else _append_unique_tags(self.tags, add_tags)
        if dependency_config is not None:
            self.dependencies = _patch_dependencies(self.implementation, self.dependencies, dependency_config)
        self.lifespan = _registration_lifespan(lifespan, is_instance=self.is_instance)
        if tags is not None:
            merged_tags = {tag.name: tag for tag in self.tags}
            for tag in tags:
                merged_tags[tag.name] = tag
            updated_tags = tuple(merged_tags.values())
        self.tags = updated_tags


def _registration_activation(registration: _Registration) -> ComponentActivation:
    if registration.is_instance:
        return ComponentActivation.instance
    if constructor_type(registration.implementation) is not None:
        return ComponentActivation.constructor
    return ComponentActivation.factory


class _RegistrationStore:
    """Index declaration records by service and implementation, newest first."""

    def __init__(self, groups: Iterable[tuple[Any, Iterable[_Registration]]] = ()) -> None:
        self._registrations: dict[Any, deque[_Registration]] = defaultdict(
            deque, {key: deque(items) for key, items in groups}
        )

    def register(
        self,
        service_type: Any,
        implementation_type: Any | None,
        *,
        lifespan: _Lifespan,
        name: str | None,
        tags: Iterable[Tag] | None,
        factory: Callable[..., Any] | None = None,
        instance: Any = None,
        dependency_config: DependencyConfig | None = None,
    ) -> _Registration:
        implementation = service_type
        activator_class: type[Activator] = FactoryActivator
        is_instance = instance is not None
        if is_instance:
            implementation = constant(instance)
        elif factory is not None:
            implementation = factory
            activator_class = _classify_factory(factory)
        elif implementation_type is not None:
            implementation = implementation_type
        registration = _Registration(
            id=str(uuid4()),
            service_type=service_type,
            declared_service_type=service_type,
            implementation=implementation,
            activator_class=activator_class,
            lifespan=_registration_lifespan(lifespan, is_instance=is_instance),
            name=name,
            tags=_append_unique_tags((), tags) if tags is not None else (),
            dependencies=_set_up_dependencies(
                implementation, _dependency_config_to_subdependencies(dependency_config or {})
            ),
            is_instance=is_instance,
        )
        if implementation_type is not None and not is_instance and factory is None:
            self.index_implementation(registration)
        else:
            self.prepend(service_type, registration)
        return registration

    def index_implementation(self, registration: _Registration) -> None:
        self.prepend(registration.service_type, registration)
        self.prepend(registration.implementation, registration)

    def prepend(self, service_type: Any, registration: _Registration) -> None:
        self._registrations[service_type].appendleft(registration)

    def extend(self, service_type: Any, registrations: Iterable[_Registration]) -> None:
        self._registrations[service_type].extend(registrations)

    def get_registrations(self, service_type: Any) -> Sequence[_Registration]:
        return self._registrations[service_type]

    def find_declaration(self, service_type: Any, component_id: str) -> _Registration | None:
        return next(
            (
                registration
                for registration in self._registrations.get(service_type, ())
                if registration.service_type == service_type and registration.id == component_id
            ),
            None,
        )

    def find(self, component_id: str) -> _Registration | None:
        return next((registration for registration in self.registrations() if registration.id == component_id), None)

    def groups(self) -> Iterable[tuple[Any, Sequence[_Registration]]]:
        return self._registrations.items()

    def registrations(self) -> Iterator[_Registration]:
        for registrations in self._registrations.values():
            yield from registrations

    def copy(self) -> _RegistrationStore:
        return _RegistrationStore(self.groups())

    def without(self, removed: set[str], *, drop_empty: bool = False) -> _RegistrationStore:
        retained = _RegistrationStore()
        for key, registrations in self.groups():
            kept = [registration for registration in registrations if registration.id not in removed]
            if kept or not drop_empty:
                retained.extend(key, kept)
        return retained
