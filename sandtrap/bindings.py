"""Execution-local method substitution for trusted host helpers."""

from __future__ import annotations

from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Any


class _Scope:
    def __init__(
        self,
        bindings: _Bindings,
        replacements: dict[str, Any],
        parent: _Scope | None = None,
    ) -> None:
        self.bindings = bindings
        self.parent = parent
        self.replacements: dict[str, Any] | None = replacements

    def active(self) -> dict[str, Any]:
        # An async child may have opened its own scope before its parent
        # returned. Its inherited bindings must expire with the parent.
        if self.parent is not None:
            self.parent.active()
        if self.replacements is None:
            raise RuntimeError("Method override scope has ended")
        return self.replacements


_current: ContextVar[_Scope | None] = ContextVar("sandtrap_method_scope", default=None)


@contextmanager
def _enter(scope: _Scope | None) -> Iterator[None]:
    token = _current.set(scope)
    try:
        yield
    finally:
        # A copied context (e.g. a task) can outlive the block. Invalidate
        # its view too, rather than silently dispatching to a real resource.
        if scope is not None:
            scope.replacements = None
        _current.reset(token)


@contextmanager
def override_methods(replacements: Mapping[str, Any]) -> Iterator[None]:
    """Redirect public method calls on opted-in resources in this execution.

    Use inside a trusted helper running in the sandbox process. Nested
    scopes inherit outer replacements and restore them even on error.
    """
    scope = _current.get()
    if scope is None:
        raise RuntimeError("No active sandbox method bindings")
    bindings = scope.bindings
    updated = scope.active().copy()
    for name, replacement in replacements.items():
        if name not in bindings.names:
            raise ValueError(f"Unknown method binding {name!r}")
        if name in bindings.ambiguous:
            raise ValueError(f"Multiple method bindings refer to {name!r}")
        if id(replacement) in bindings.targets:
            raise ValueError(
                "A method binding cannot be its own or another binding's replacement"
            )
        updated[name] = replacement
    with _enter(_Scope(bindings, updated, scope)):
        yield


class _Bindings:
    """Index the actual inputs after markers have become worker-side proxies."""

    def __init__(self) -> None:
        self.names: set[str] = set()
        self.ambiguous: set[str] = set()
        # Keep identities stable during execution without hashing receivers
        # or invoking their comparison methods.
        self.targets: dict[int, str] = {}
        self.receivers: list[Any] = []

    def register(self, name: str, obj: Any) -> None:
        self.receivers.append(obj)
        previous = self.targets.setdefault(id(obj), name)
        if previous != name:
            self.ambiguous.update((previous, name))
        self.names.add(name)

    def bind(self, obj: Any, attr: str, real: Any, gate: Callable) -> Any:
        name = self.targets.get(id(obj))
        if name is None or attr.startswith("_"):
            return real

        def invoke(*args: Any, **kwargs: Any) -> Any:
            # Resolve on call, even for a bound method cached at import time.
            scope = _current.get()
            if scope is None or scope.bindings is not self:
                raise RuntimeError("Method called outside its sandbox execution")
            active = scope.active()
            if name not in active:
                return real(*args, **kwargs)
            # The real method's grants wrap only 'real'. Check the substitute
            # independently through the same attribute gate.
            return gate(active[name], attr)(*args, **kwargs)

        invoke.__name__ = attr
        return invoke


@contextmanager
def execution(bindings: _Bindings | None) -> Iterator[None]:
    """Mask any outer sandbox, including when this execution has no bindings."""
    if bindings is None and _current.get() is None:
        yield
        return
    try:
        with _enter(_Scope(bindings, {}) if bindings is not None else None):
            yield
    finally:
        if bindings is not None:
            # Keep only the IDs so a late callback doing a fresh lookup
            # also fails closed. No expired scope can dispatch by ID.
            bindings.receivers.clear()
