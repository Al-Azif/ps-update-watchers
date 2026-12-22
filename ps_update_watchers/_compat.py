"""Compatibility helpers for the repository's historical hyphenated scripts."""

from __future__ import annotations

import types
from typing import Any

_INTERNAL_NAMES = frozenset(
    {
        "_impl",
        "__builtins__",
        "__cached__",
        "__class__",
        "__doc__",
        "__file__",
        "__loader__",
        "__name__",
        "__package__",
        "__path__",
        "__spec__",
    }
)


class CompatibilityModule(types.ModuleType):
    """Forward attribute access to the implementation module.

    The old ``ps4-update-check.py`` and ``ps5-update-check.py`` launchers were
    importable with ``runpy`` and callers often patched module globals. Forwarding
    both reads and writes keeps that extension point intact after the code moved
    into the installable package.
    """

    def __getattribute__(self, name: str) -> Any:
        if name in _INTERNAL_NAMES:
            return object.__getattribute__(self, name)
        impl = object.__getattribute__(self, "_impl")
        try:
            return getattr(impl, name)
        except AttributeError:
            return object.__getattribute__(self, name)

    def __getattr__(self, name: str) -> Any:
        impl = object.__getattribute__(self, "_impl")
        return getattr(impl, name)

    def __setattr__(self, name: str, value: Any) -> None:
        if name in _INTERNAL_NAMES:
            object.__setattr__(self, name, value)
            return
        impl = object.__getattribute__(self, "_impl")
        setattr(impl, name, value)

    def __delattr__(self, name: str) -> None:
        if name in _INTERNAL_NAMES:
            object.__delattr__(self, name)
            return
        impl = object.__getattribute__(self, "_impl")
        delattr(impl, name)

    def __dir__(self) -> list[str]:
        impl = object.__getattribute__(self, "_impl")
        return sorted(set(super().__dir__()) | set(dir(impl)))


_SKIP_COPY = frozenset(
    {
        "__builtins__",
        "__cached__",
        "__doc__",
        "__file__",
        "__loader__",
        "__name__",
        "__package__",
        "__spec__",
    }
)


def bind_legacy_module(wrapper: types.ModuleType, impl: types.ModuleType) -> None:
    """Make a compatibility launcher proxy ``impl`` and expose its API to runpy.

    ``runpy.run_path`` returns a snapshot dictionary rather than the live module.
    Put the public callables/constants in the wrapper globals for that snapshot,
    while live attribute reads and writes continue to reach ``impl``.
    """
    for name in dir(impl):
        if name not in _SKIP_COPY and name != "_impl":
            wrapper.__dict__.setdefault(name, getattr(impl, name))
    wrapper.__dict__["_impl"] = impl
    wrapper.__class__ = CompatibilityModule
