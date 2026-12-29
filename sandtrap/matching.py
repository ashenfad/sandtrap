"""The patterns of a ``match`` statement, matched through the attribute gate.

Python reads the attributes a class pattern names (``case Point(x=0)``) and
those its ``__match_args__`` names straight off the subject, with nothing
between. The rewriter therefore turns a case that reads any into a guard that
calls :func:`make_matcher`'s function with the pattern as nested tuples, and
the reads go through ``__st_getattr__`` like any other. A case that reads none
stays Python's own.

A pattern is one of::

    ("any",)                       # case _
    ("bind", index)                # case name
    ("as", pattern, index)         # case pattern as name
    ("value", value)               # case 1, case module.NAME
    ("is", value)                  # case None, True, False
    ("or", patterns)
    ("sequence", patterns)         # one of them may be ("star", index or None)
    ("mapping", keys, patterns, index or None)      # the index is **rest's
    ("class", cls, patterns, names, patterns)       # by position, by name

Each index is a name's place among those the case binds.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

# What the interpreter goes by, set on a class and inherited: see
# ``Py_TPFLAGS_SEQUENCE``, ``Py_TPFLAGS_MAPPING`` and ``_Py_TPFLAGS_MATCH_SELF``
# (``case int(n)`` binds the subject itself).
_SEQUENCE = 1 << 5
_MAPPING = 1 << 6
_MATCH_SELF = 1 << 22

_flags = type.__dict__["__flags__"].__get__
_name = type.__dict__["__name__"].__get__

_MISSING = object()
_REST = ("star", None)  # *_


def make_matcher(read: Callable[[Any, str], Any]) -> Callable[..., list[Any] | None]:
    """A function that matches a subject to a pattern, and returns what the
    pattern binds, in order, or None where it doesn't match. ``read`` gates an
    attribute; one it refuses raises, as in any other read, where one that is
    just not there is no match."""

    def attribute(subject: Any, name: str) -> Any:
        try:
            return read(subject, name)
        except AttributeError as error:
            if getattr(error, "_st_refused", False):
                raise
            return _MISSING

    def matches(pattern: tuple[Any, ...], subject: Any, bound: list[Any]) -> bool:
        kind = pattern[0]
        if kind == "any":
            return True
        if kind == "bind":
            bound[pattern[1]] = subject
            return True
        if kind == "as":
            if not matches(pattern[1], subject, bound):
                return False
            bound[pattern[2]] = subject
            return True
        if kind == "value":
            return bool(subject == pattern[1])
        if kind == "is":
            return subject is pattern[1]
        if kind == "or":
            return any(matches(option, subject, bound) for option in pattern[1])
        if kind == "sequence":
            return sequence(pattern[1], subject, bound)
        if kind == "mapping":
            return mapping(*pattern[1:], subject, bound)
        return instance(*pattern[1:], subject, bound)

    def sequence(patterns: tuple[Any, ...], subject: Any, bound: list[Any]) -> bool:
        if not _flags(type(subject)) & _SEQUENCE:
            return False
        size = len(patterns)
        star = next((i for i, p in enumerate(patterns) if p[0] == "star"), None)
        if star is None:
            if len(subject) != size:
                return False
        elif size > 1 and len(subject) < size - 1:
            return False
        # Only what a pattern looks at is read: `[first, *_]` takes one item of
        # a range of any length.
        looks = [i for i, p in enumerate(patterns) if p not in (("any",), _REST)]
        if not looks:
            return True
        if star is not None and patterns[star] == _REST:
            for i in looks:
                at = i if i < star else len(subject) - (size - i)
                if not matches(patterns[i], subject[at], bound):
                    return False
            return True
        if star is None:
            items = [item for _, item in zip(patterns, subject, strict=True)]
        else:
            items = list(subject)
            end = len(items) - (size - star - 1)
            items[star:end] = [items[star:end]]
        for pattern, item in zip(patterns, items, strict=True):
            if pattern[0] == "star":
                bound[pattern[1]] = item
            elif not matches(pattern, item, bound):
                return False
        return True

    def mapping(
        keys: tuple[Any, ...],
        patterns: tuple[Any, ...],
        rest: int | None,
        subject: Any,
        bound: list[Any],
    ) -> bool:
        if not _flags(type(subject)) & _MAPPING:
            return False
        if keys and len(subject) < len(keys):
            return False
        seen = set()
        values = []
        for key in keys:
            if key in seen:
                raise ValueError(f"mapping pattern checks duplicate key ({key!r})")
            seen.add(key)
            value = subject.get(key, _MISSING)
            if value is _MISSING:
                return False
            values.append(value)
        if not all(matches(p, v, bound) for p, v in zip(patterns, values, strict=True)):
            return False
        if rest is not None:
            left = dict(subject)
            for key in keys:
                del left[key]
            bound[rest] = left
        return True

    def instance(
        cls: Any,
        by_position: tuple[Any, ...],
        names: tuple[str, ...],
        by_name: tuple[Any, ...],
        subject: Any,
        bound: list[Any],
    ) -> bool:
        if not isinstance(cls, type):
            raise TypeError("called match pattern must be a class")
        if not isinstance(subject, cls):
            return False
        values = []
        seen = set()
        if by_position:
            order = getattr(cls, "__match_args__", _MISSING)
            itself = order is _MISSING and bool(_flags(cls) & _MATCH_SELF)
            if order is _MISSING:
                order = ()
            elif type(order) is not tuple:
                raise TypeError(
                    f"{_name(cls)}.__match_args__ must be a tuple "
                    f"(got {_name(type(order))})"
                )
            allowed = 1 if itself else len(order)
            if len(by_position) > allowed:
                plural = "" if allowed == 1 else "s"
                raise TypeError(
                    f"{_name(cls)}() accepts {allowed} positional "
                    f"sub-pattern{plural} ({len(by_position)} given)"
                )
            if itself:
                values.append(subject)
            else:
                names = (*order[: len(by_position)], *names)
        for name in names:
            if type(name) is not str:
                raise TypeError(
                    f"__match_args__ elements must be strings (got {_name(type(name))})"
                )
            if name in seen:
                raise TypeError(
                    f"{_name(cls)}() got multiple sub-patterns for attribute {name!r}"
                )
            seen.add(name)
            value = attribute(subject, name)
            if value is _MISSING:
                return False
            values.append(value)
        patterns = (*by_position, *by_name)
        return all(matches(p, v, bound) for p, v in zip(patterns, values, strict=True))

    def match(subject: Any, pattern: tuple[Any, ...], names: int) -> list[Any] | None:
        bound: list[Any] = [None] * names
        return bound if matches(pattern, subject, bound) else None

    return match
