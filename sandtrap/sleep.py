"""The ``time.sleep`` sandboxed code is handed in place of the real one.

A cancel and the timeout are checked between the code's own steps, so a call
that blocks holds both off until it returns, and ``time.sleep`` is the
blocking call code reaches for most when it waits. The gates hand out
:data:`sleep` instead: it waits in short slices and runs the running
execution's stop check between them, which raises ``StCancelled`` or
``StTimeout`` as a checkpoint would.

The stop check is looked up when the sleep runs, not bound when it is handed
out, so a binding carried into a later execution answers to that execution's
cancel and timeout. It is a module-level instance rather than a function,
so that it behaves as the built-in does where a function wouldn't: stored on
a class it is not bound as a method, and it pickles by reference.
"""

from __future__ import annotations

import contextvars
import inspect
import operator
import time
from collections.abc import Callable
from typing import Any

REAL_SLEEP = time.sleep

# The longest the sleep waits before it checks again: how late a cancel or
# the timeout can be to end it.
SLICE = 0.05

current_stop_check: contextvars.ContextVar[Callable[[], None] | None] = (
    contextvars.ContextVar("sandtrap_stop_check", default=None)
)
"""The running execution's cancel and timeout check: raises ``StCancelled``
or ``StTimeout`` when the execution should stop. ``None`` outside one."""


def _length(seconds: Any) -> float | None:
    """*seconds* read as ``time.sleep`` reads it, as an exact float or int,
    or ``None`` for an object it doesn't read as a number at all.

    The object's own code runs at most once: its ``__index__``, if it has
    one. What comes back is a plain number, so comparing it or handing it
    to ``time.sleep`` runs nothing of the object's, and no later answer can
    disagree with the first."""
    if issubclass(type(seconds), float):
        return float.__float__(seconds)
    if inspect.getattr_static(type(seconds), "__index__", None) is None:
        return None
    return operator.index(seconds)  # an exact int, whatever the object's type


class _Sleep:
    """The type of :data:`sleep`. Having no ``__get__``, an instance is not
    bound as a method when code stores it on a class, as the built-in isn't."""

    def __init__(self) -> None:
        # Read as the built-in's are; the sandbox reads these dunders out
        # of the instance __dict__ only.
        self.__name__ = "sleep"
        self.__qualname__ = "sleep"
        self.__doc__ = REAL_SLEEP.__doc__

    def __call__(self, seconds: Any) -> None:
        length = _length(seconds)
        if length is None or length != length or length < 0:
            # Not a number, NaN or negative: time.sleep refuses it at once,
            # with its own error as this Python words it. It gets the plain
            # number where there is one, and otherwise an object it reads
            # no number from, so none of the object's code runs again.
            REAL_SLEEP(seconds if length is None else length)
            return
        end = time.monotonic() + length
        while True:
            check = current_stop_check.get()
            if check is not None:
                check()
            left = end - time.monotonic()
            if left <= SLICE:
                # The last slice always sleeps, so a sleep(0) still lets
                # other threads run, as the real one does.
                REAL_SLEEP(max(left, 0.0))
                return
            REAL_SLEEP(SLICE)

    def __reduce__(self) -> str:
        # Pickled (and copied) as this module's global of that name.
        return "sleep"

    def __repr__(self) -> str:
        return "<sandtrap sleep>"


sleep = _Sleep()
"""The sleep sandboxed code gets in place of ``time.sleep``."""
