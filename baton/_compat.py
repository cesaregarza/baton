"""Retain import paths used by existing scripts and saved Python objects."""

import sys
from importlib import import_module
from types import ModuleType


def aliases(old: str, package: ModuleType, names: tuple[str, ...]) -> None:
    """Expose the same module objects at the old paths, only when the old package is imported.

    Loading a file under two names would split its exception classes and process-local state.
    Modules runnable with python -m have their own small entry points instead.
    """
    for name in names:
        module = import_module(f"{package.__name__}.{name}")
        sys.modules[f"{old}.{name}"] = module
        if "." not in name:
            setattr(sys.modules[old], name, module)


def forward(old: str, implementation: ModuleType) -> None:
    """An executable alias must wait for its wrapper to load, so python -m can still find it."""
    if old == "__main__":
        raise SystemExit(implementation.main())
    sys.modules[old] = implementation
