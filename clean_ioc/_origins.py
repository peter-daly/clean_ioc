"""Declaration source capture and materialization of origin evidence."""

from __future__ import annotations

import inspect
import os
from dataclasses import dataclass

from .tooling import DefinitionOrigin, SourceLocation

_PACKAGE_DIRECTORY = os.path.dirname(os.path.abspath(__file__))


@dataclass(frozen=True, slots=True)
class _SourceReference:
    """Declaration-time facts; no frame, formatted path or analysis object."""

    module: str | None
    symbol: str | None
    filename: str
    line: int
    directory: str | None

    def materialize(self) -> SourceLocation:
        absolute = self.filename if self.directory is None else os.path.join(self.directory, self.filename)
        try:
            path = os.path.basename(absolute) if self.directory is None else os.path.relpath(absolute, self.directory)
        except (OSError, ValueError):
            path = os.path.basename(absolute)
        if os.path.isabs(path):
            path = os.path.basename(path)
        return SourceLocation(self.module, self.symbol, path.replace(os.sep, "/"), self.line)


@dataclass(frozen=True, slots=True)
class _DeclarationOrigin:
    kind: str
    location: _SourceReference | None
    layer: str
    bundle_path: tuple[str, ...]
    definition_id: str | None
    boundary: str | None = None


_Origin = DefinitionOrigin | _DeclarationOrigin
_Source = SourceLocation | _SourceReference


def _origin_evidence(origin: _Origin) -> DefinitionOrigin:
    if isinstance(origin, DefinitionOrigin):
        return origin
    return DefinitionOrigin(
        origin.kind,
        _source_evidence(origin.location),
        origin.layer,
        origin.bundle_path,
        origin.definition_id,
        origin.boundary,
    )


def _source_evidence(source: _Source | None) -> SourceLocation | None:
    return source.materialize() if isinstance(source, _SourceReference) else source


def _source_reference() -> _SourceReference | None:
    """Capture the original caller and working directory, never its live frame."""
    frame = inspect.currentframe()
    try:
        frame = None if frame is None else frame.f_back
        while frame is not None:
            filename = frame.f_code.co_filename
            if filename and not filename.startswith("<"):
                # Most Python code filenames are absolute. Avoid normalizing every
                # internal stack frame just to establish the package boundary.
                try:
                    absolute = filename if os.path.isabs(filename) else os.path.abspath(filename)
                except (OSError, ValueError):
                    absolute = filename
                if not absolute.startswith(_PACKAGE_DIRECTORY + os.sep):
                    module = frame.f_globals.get("__name__")
                    symbol = getattr(frame.f_code, "co_qualname", frame.f_code.co_name)
                    try:
                        directory = os.getcwd()
                    except (OSError, ValueError):
                        directory = None
                    return _SourceReference(
                        module if isinstance(module, str) else None,
                        symbol if isinstance(symbol, str) else None,
                        filename,
                        frame.f_lineno,
                        directory,
                    )
            frame = frame.f_back
    finally:
        del frame
    return None


def _synthetic_origin() -> _Origin:
    return _SYNTHETIC_ORIGIN


_SYNTHETIC_ORIGIN = _DeclarationOrigin("synthetic", None, "root", (), None)
