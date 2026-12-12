"""Signature inspection and argument metadata for composition."""

from __future__ import annotations

import inspect
from collections import defaultdict
from collections.abc import Callable, Collection, Iterable, Mapping, MutableSequence, Sequence
from dataclasses import dataclass
from typing import Any, ClassVar, TypeAlias, TypeVar, cast, get_args, get_type_hints
from typing import Collection as TypingCollection
from typing import Iterable as TypingIterable
from typing import MutableSequence as TypingMutableSequence
from typing import Sequence as TypingSequence

from funcie import constant
from typetoolbox.generics import resolve_typevars

from .arguments import REMOVE, _DerivedArgument, _FixedArgument, _SelectArgument
from .generic_utils import constructor_type, map_type_vars_to_parent, resolve_typevar_bindings
from .type_aliases import is_type_alias
from .utils import singleton


@singleton
class _Empty:
    def __bool__(self) -> bool:
        return False


EMPTY = _Empty()


class _RemoveDependencySetting:
    def __repr__(self) -> str:
        return "RemoveDependencySetting"


RemoveDependencySetting = _RemoveDependencySetting()


def default_parameter_value_factory(default_value: Any, _: Any) -> Any:
    return default_value


def default_component_filter(component: Any) -> bool:
    return component.name is None


def default_component_list_modifier(components: list[Any]) -> list[Any]:
    return components


# These labels are part of existing diagnostics and profiles.
_DEFAULT_DEPENDENCY_LABELS = {
    id(default_parameter_value_factory): "clean_ioc._legacy_configuration.default_parameter_value_factory",
    id(default_component_filter): "clean_ioc._legacy_configuration.default_component_filter",
    id(default_component_list_modifier): "clean_ioc._legacy_configuration.default_component_list_modifier",
}


def _default_dependency_label(value: Any) -> str | None:
    return _DEFAULT_DEPENDENCY_LABELS.get(id(value))


@dataclass(kw_only=True)
class DependencySettings:
    value_factory: Callable[[Any, Any], Any] = default_parameter_value_factory
    filter: Callable[[Any], bool] = default_component_filter
    list_modifier: Callable[[list[Any]], list[Any]] = default_component_list_modifier


DependencyConfig: TypeAlias = dict[str, Any]
SubDependencies: TypeAlias = dict[str, DependencySettings]


class _Dependency:
    """Declaration-time metadata for one constructor or factory argument."""

    GENERIC_COLLECTION_MAPPINGS: ClassVar[dict[type, type]] = {
        tuple: tuple,
        list: list,
        set: set,
        Sequence: tuple,
        TypingSequence: tuple,
        Iterable: tuple,
        TypingCollection: tuple,
        TypingIterable: tuple,
        Collection: tuple,
        MutableSequence: list,
        TypingMutableSequence: list,
    }

    __slots__ = (
        "declared_service_type",
        "default_value",
        "generic_collection_type",
        "name",
        "parent_implementation",
        "service_type",
        "settings",
    )

    def __init__(
        self,
        name: str,
        parent_implementation: Callable | type,
        service_type: Any,
        settings: DependencySettings,
        default_value: Any,
    ):
        self.name = name
        self.parent_implementation = parent_implementation
        # Preserve the signature declaration before closed/inherited generic
        # substitution so compiler explanations can show both annotations.
        self.declared_service_type = service_type
        if isinstance(parent_implementation, type):
            self.service_type = map_type_vars_to_parent(child_type=service_type, parent_type=parent_implementation)
        elif (origin := constructor_type(parent_implementation)) is not None:
            # GenericTypeMap supplies inheritance bindings. Also honor the alias's
            # direct parameters: traditional subclasses may omit Generic[T], which
            # typetoolbox 0.4 does not include in its map of generic definitions.
            bindings = {
                parameter.__name__: argument
                for parameter, argument in zip(getattr(origin, "__parameters__", ()), get_args(parent_implementation))
                if isinstance(parameter, TypeVar)
            }
            self.service_type = resolve_typevar_bindings(
                resolve_typevars(service_type, parent_implementation), bindings
            )
        else:
            self.service_type = service_type
        self.settings = settings
        generic_origin = getattr(self.service_type, "__origin__", None)

        if generic_origin and generic_origin in self.GENERIC_COLLECTION_MAPPINGS:
            self.generic_collection_type = self.GENERIC_COLLECTION_MAPPINGS[generic_origin]
        else:
            self.generic_collection_type = None

        self.default_value = default_value


class _ArgumentInfo:
    def __init__(self, name: str, arg_type: type, default_value: Any):
        self.name = name
        self.arg_type = arg_type
        self.default_value = EMPTY if default_value == inspect._empty else default_value


def _get_arg_info(subject: Callable, local_ns: dict = {}, global_ns: dict | None = None) -> dict[str, _ArgumentInfo]:
    subject = constructor_type(subject) or subject
    # Forward aliases can remain unresolved until the compiler rebuilds their dependencies.
    if not callable(subject) and is_type_alias(subject):
        return {}
    arg_spec_fn = subject if inspect.isfunction(subject) else subject.__init__
    args = get_type_hints(arg_spec_fn, global_ns, local_ns)
    signature = inspect.signature(subject)
    d: dict[str, _ArgumentInfo] = {}
    for name, param in signature.parameters.items():
        if "*" in str(param):
            continue

        arg_type = args[name]

        d[name] = _ArgumentInfo(name=name, arg_type=arg_type, default_value=param.default)
    return d


def _set_up_dependencies(
    creator_function: Callable,
    dependency_config: SubDependencies,
) -> dict[str, _Dependency]:
    args_infos = _get_arg_info(creator_function)
    defaulted_dependency_config = defaultdict(DependencySettings, dependency_config)

    dependencies = {
        name: _Dependency(
            name=name,
            parent_implementation=creator_function,
            service_type=arg_info.arg_type,
            settings=defaulted_dependency_config[name],
            default_value=arg_info.default_value,
        )
        for name, arg_info in args_infos.items()
    }

    for extra_kwarg in set(defaulted_dependency_config.keys()) ^ set(dependencies.keys()):
        dependencies[extra_kwarg] = _Dependency(
            name=extra_kwarg,
            parent_implementation=creator_function,
            service_type=Any,
            settings=dependency_config[extra_kwarg],
            default_value=EMPTY,
        )

    return dependencies


def _arguments_to_dependency_config(
    arguments: Mapping[str, Any] | None,
    *,
    allow_remove: bool = False,
) -> DependencyConfig:
    """Translate argument policies into declaration settings."""

    configured: DependencyConfig = {}
    for name, argument in (arguments or {}).items():
        if argument is REMOVE:
            if not allow_remove:
                raise ValueError("REMOVE is only valid when patching arguments")
            configured[name] = RemoveDependencySetting
        elif isinstance(argument, _SelectArgument):
            configured[name] = DependencySettings(
                value_factory=cast(Any, argument),
                filter=argument.filter,
            )
        elif isinstance(argument, _DerivedArgument):
            configured[name] = DependencySettings(value_factory=cast(Any, argument))
        else:
            configured[name] = DependencySettings(value_factory=cast(Any, _FixedArgument(argument)))
    return configured


def _dependency_config_to_subdependencies(dependency_config: DependencyConfig) -> SubDependencies:
    dependencies = {}

    for name, settings in dependency_config.items():
        if isinstance(settings, DependencySettings):
            dependencies[name] = settings
        else:
            dependencies[name] = DependencySettings(value_factory=constant(settings))

    return dependencies


def _patch_dependencies(
    implementation: Callable,
    dependencies: Mapping[str, _Dependency],
    overrides: DependencyConfig,
) -> dict[str, _Dependency]:
    settings: DependencyConfig = {name: dependency.settings for name, dependency in dependencies.items()}
    for name, value in overrides.items():
        if value is RemoveDependencySetting:
            settings.pop(name, None)
        else:
            settings[name] = value
    return _set_up_dependencies(implementation, _dependency_config_to_subdependencies(settings))
