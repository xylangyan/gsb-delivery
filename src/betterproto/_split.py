"""Runtime support for split generated modules.

A split build emits only the public types that belong to one python module.
Types owned by a companion module are referenced through module local aliases
and resolved lazily.  This allows either side to be imported first, allows a
single wheel to be installed on its own, and keeps every type identity unique
even when the legacy generated module is loaded in the same process.
"""

from __future__ import annotations

import dataclasses
import importlib
import sys
import types
from dataclasses import (
    dataclass,
)
from typing import (
    Any,
    Dict,
    Optional,
    Set,
    Tuple,
)


@dataclass
class _RegisteredModule:
    name: str
    namespace: Dict[str, Any]
    classes: Dict[str, type]
    refs: Dict[str, Tuple[str, str]]
    deferred: Set[str]
    bound: bool = False


_REGISTRY: Dict[str, _RegisteredModule] = {}


class SplitModuleLoadError(ImportError):
    """Raised when a split generated module cannot resolve a companion type."""


def _split_register(
    name: str,
    namespace: Dict[str, Any],
    classes: Dict[str, type],
    refs: Optional[Dict[str, Tuple[str, str]]] = None,
    deferred: Optional[Set[str]] = None,
) -> None:
    """Record the classes emitted by a split generated module."""
    info = _RegisteredModule(
        name=name,
        namespace=namespace,
        classes=dict(classes),
        refs=dict(refs or {}),
        deferred=set(deferred or ()),
    )
    _REGISTRY[name] = info

    # Keep the class objects in the module globals so code inside the module
    # (service mappings, annotations) keeps working.  Attribute access on the
    # module object is intercepted separately to report a missing companion
    # wheel for deferred public names.
    _install_module_proxy(name)

    # If every companion module is already present, bind immediately so that a
    # plain ``import`` yields fully validated classes and service mappings.
    _try_bind(strict=False)


def _install_module_proxy(name: str) -> None:
    module = sys.modules.get(name)
    if module is None:
        return
    module_class = _SplitModule
    if not isinstance(module, module_class):
        module.__class__ = module_class


class _SplitModule(types.ModuleType):
    """Module type that resolves deferred split names on attribute access."""

    def __getattribute__(self, attr: str):
        namespace = types.ModuleType.__getattribute__(self, "__dict__")
        info = _REGISTRY.get(namespace.get("__name__", ""))
        if info is not None and attr in info.deferred and not info.bound:
            _try_bind(strict=True)
        return types.ModuleType.__getattribute__(self, attr)


def _split_require(module_name: str, attr: str) -> Any:
    """Resolve a public name from a split generated module."""
    info = _REGISTRY.get(module_name)
    if info is None:
        raise AttributeError(attr)
    if attr not in info.classes:
        raise AttributeError(f"module {module_name!r} has no attribute {attr!r}")
    _try_bind(strict=True)
    return info.classes[attr]


def _try_bind(*, strict: bool) -> None:
    """Bind all registered modules whose companions are available.

    ``strict`` controls whether a genuinely missing companion wheel raises
    (used when a deferred public name is requested) or is quietly skipped (used
    during import so that a partially installed environment is still usable).
    """
    owners = _discover_companions(strict=strict)
    if owners is None:
        return

    pending = [
        info
        for info in _REGISTRY.values()
        if not info.bound and _companions_ready(info)
    ]
    if not pending:
        return

    for info in pending:
        for alias, (owner_module, type_name) in info.refs.items():
            owner = _REGISTRY.get(owner_module)
            if owner is None or type_name not in owner.classes:
                if strict:
                    raise SplitModuleLoadError(
                        _missing_message(info.name, owner_module)
                    )
                return
            info.namespace[alias] = owner.classes[type_name]

    # Pydantic needs more than one pass when two dataclasses reference each
    # other, because a class can be rebuilt against a companion whose schema
    # was not complete yet.
    errors: list[BaseException] = []
    for _pass in range(3):
        errors = []
        for info in pending:
            for cls in info.classes.values():
                try:
                    _rebuild(cls, info.namespace)
                except Exception as error:  # pragma: no cover - defensive
                    errors.append(error)
    if errors:
        raise errors[-1]

    for info in pending:
        for class_name, cls in info.classes.items():
            info.namespace[class_name] = cls
        info.bound = True


def _discover_companions(*, strict: bool) -> Optional[Dict[str, "_RegisteredModule"]]:
    """Import unknown companion modules.

    Returns ``None`` when discovery could not complete without a companion that
    is genuinely not installed, in which case binding must be retried later.

    A companion that is importable but not registered yet happens when two
    generated modules import each other during their own module bodies; that is
    normal and binding simply waits for the second registration.
    """
    for info in list(_REGISTRY.values()):
        for owner_module, _type_name in info.refs.values():
            if owner_module in _REGISTRY:
                continue
            try:
                importlib.import_module(owner_module)
            except ModuleNotFoundError as error:
                if _is_missing_companion(error, owner_module):
                    if strict:
                        raise SplitModuleLoadError(
                            _missing_message(info.name, owner_module)
                        ) from error
                    return None
                raise
            if owner_module not in _REGISTRY:
                # Still importing (circular import in progress); wait.
                return None
    return _REGISTRY


def _companions_ready(info: _RegisteredModule) -> bool:
    return all(owner_module in _REGISTRY for owner_module, _ in info.refs.values())


def _is_missing_companion(error: ModuleNotFoundError, owner_module: str) -> bool:
    missing = getattr(error, "name", None)
    if not missing:
        return True
    return owner_module == missing or owner_module.startswith(missing + ".")


def _missing_message(module_name: str, owner_module: str) -> str:
    return (
        f"Cannot import {module_name!r}: it depends on the generated module "
        f"{owner_module!r}, which is not installed. Install the wheel that "
        f"provides {owner_module!r}."
    )


def _rebuild(cls: type, namespace: Dict[str, Any]) -> None:
    if not dataclasses.is_dataclass(cls):
        return
    try:
        from pydantic.dataclasses import rebuild_dataclass
    except ImportError:  # pragma: no cover - pydantic is optional for the library
        return
    rebuild_dataclass(cls, _types_namespace=namespace, force=True)  # type: ignore[arg-type]
