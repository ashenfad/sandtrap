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
    """*seconds* as a length ``time.sleep`` takes: a float, or an integer
    by ``__index__``, neither NaN nor negative. ``None`` for anything else."""
    if isinstance(seconds, float):
        length: float = seconds
    else:
        try:
            length = operator.index(seconds)
        except TypeError:
            return None
    if length != length or length < 0:  # NaN, or negative
        return None
    return length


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
        if length is None:
            # time.sleep refuses it, with its own error as this Python
            # words it.
            REAL_SLEEP(seconds)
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
