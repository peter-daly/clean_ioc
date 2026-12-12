"""Configuration types used by the private V1 resolver."""

from collections.abc import Callable
from typing import Any, TypeAlias

from ._dependencies import (
    EMPTY as EMPTY,
)
from ._dependencies import (
    DependencyConfig as DependencyConfig,
)
from ._dependencies import (
    DependencySettings as DependencySettings,
)
from ._dependencies import (
    RemoveDependencySetting as RemoveDependencySetting,
)
from ._dependencies import (
    SubDependencies as SubDependencies,
)
from ._dependencies import (
    _Empty as _Empty,
)
from ._dependencies import (
    default_component_filter as default_component_filter,
)
from ._dependencies import (
    default_component_list_modifier as default_component_list_modifier,
)
from ._dependencies import (
    default_parameter_value_factory as default_parameter_value_factory,
)
from .metadata import Tag as Tag
from .utils import singleton


@singleton
class _Unknown:
    def __bool__(self) -> bool:
        return False


UNKNOWN = _Unknown()

RegistrationFilter: TypeAlias = Callable[[Any], bool]
NodeFilter: TypeAlias = Callable[[Any], bool]
ParameterValueFactory: TypeAlias = Callable[[Any, Any], Any]
RegistrationListModifier: TypeAlias = Callable[[list[Any]], list[Any]]
