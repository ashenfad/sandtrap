"""Main sandbox entry point."""

import ast
import asyncio
import builtins as _builtins
import collections
import copy
import inspect
import itertools
import linecache
import math
import sys
import time
import types
import weakref
from collections.abc import Collection, Mapping
from contextlib import ExitStack
from dataclasses import dataclass, field
from typing import Any, Literal

from . import bindings, lost_writes
from .builtins import (
    TailBuffer,
    _current_sys,
    _FrozenBuiltins,
    _make_gated_type,
    _ScriptExit,
    install_print,
    install_stderr,
    install_stdout,
    make_input,
    make_output_buffer,
    make_print,
    make_safe_builtins,
    make_safe_help,
    make_sandbox_sys,
    redirect_print,
    redirect_stderr,
    redirect_stdout,
)
from .clock import current_clock, wrap_host_time
from .errors import StTimeout, StValidationError, strip_internal_frames
from .fs import FileSystem, patch
from .fs.remote import RemoteFS
from .gates import CancelFlag, _ExecModule, make_gates, wrap_privileged
from .home import HOMES, forget, new_module_name
from .net.context import deny_network
from .net.patch import install as install_net
from .policy import Policy
from .prints import Fanout, PrintRenderer, PrintRendering, require_reprobate
from .resource_limits import get_rss_bytes, memory_limit_context
from .rewriter import Rewriter, take_future
from .sleep import current_stop_check

_exec_counter = itertools.count(1)
_INTERNAL_KEYS = {
    "__builtins__",
    # what the code's module holds of its own (sandtrap.home)
    "__name__",
    "__doc__",
    "__loader__",
    "__package__",
    "__spec__",
}

_ECHO_OPTIONS = ("none", "last", "all")


def _validate_echo(echo: Any) -> None:
    """Reject invalid ``echo`` values at construction.

    The rewriter dispatches "not none, not last → all", so without this
    check a bad value silently *enables* echo — including ``echo=None``,
    the most natural misspelling of "off". Fail loud instead.
    """
    if echo not in _ECHO_OPTIONS:
        raise ValueError(
            f"Invalid echo option: {echo!r}. Expected one of {_ECHO_OPTIONS}."
        )


def _validate_render_prints(render_prints: Any) -> None:
    """Refuse anything but a :class:`PrintRendering` or ``None``, and
    import reprobate now, so a missing install fails at construction."""
    if render_prints is None:
        return
    if not isinstance(render_prints, PrintRendering):
        raise TypeError(
            "render_prints takes a PrintRendering (or None), not "
            f"{type(render_prints).__name__}"
        )
    require_reprobate()


def _validate_keep(keep: Any) -> "frozenset[str] | None":
    """``keep`` as a frozenset of names, or ``None`` for every name.

    A bare string is refused: it is a collection of its characters, so
    ``keep="ui"`` would quietly keep ``u`` and ``i``.
    """
    if keep is None:
        return None
    if isinstance(keep, (str, bytes)) or not isinstance(keep, Collection):
        raise TypeError(
            f"keep must be a collection of names, not {type(keep).__name__}: "
            'write keep=("ui",) for a single name.'
        )
    names = frozenset(keep)
    for name in names:
        if not isinstance(name, str):
            raise TypeError(f"keep names must be strings, got {name!r}")
    return names


def _validate_timeout(timeout: Any) -> "float | None":
    """A per-exec ``timeout`` as a float, or ``None`` to keep the
    policy's. It can change the budget but not remove it, so only a
    positive, finite number of seconds is taken."""
    return _positive_seconds("timeout", timeout)


def _validate_deadline(deadline: Any) -> "float | None":
    """A per-exec ``deadline`` as a float, or ``None`` for none: a
    positive, finite number of seconds."""
    return _positive_seconds("deadline", deadline)


def _positive_seconds(name: str, value: Any) -> "float | None":
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise TypeError(
            f"{name} must be a number of seconds, not {type(value).__name__}"
        )
    if not math.isfinite(value) or value <= 0:
        raise ValueError(f"{name} must be positive and finite, got {value!r}")
    return float(value)


def _validate_grace(grace: Any) -> "float | None":
    """How long ``cancel()`` gives the code before its worker is killed: a
    finite number of seconds, ``0`` to kill it at once, or ``None`` never
    to."""
    if grace is not None and not isinstance(grace, bool) and grace == 0:
        return 0.0
    return _positive_seconds("grace", grace)


def _refuse_grace(grace: Any) -> None:
    """An in-process sandbox has no worker to kill after a cancel."""
    if grace is not None:
        raise ValueError(
            "grace needs a worker to kill, and an in-process sandbox runs "
            "the code in this process, where nothing can stop it: use process "
            "or kernel isolation, or cancel() alone, which the code stops for "
            "at its next checkpoint"
        )


def _refuse_deadline(deadline: Any) -> None:
    """An in-process sandbox has no worker to kill at a deadline."""
    if deadline is not None:
        raise ValueError(
            "deadline needs a worker to kill, and an in-process sandbox runs "
            "the code in this process, where nothing can stop it: use process "
            "or kernel isolation, or timeout= for a budget the code is "
            "checked against"
        )


def _validate_modules(
    policy: Policy, modules: "Mapping[str, Mapping[str, Any]] | None"
) -> None:
    """Reject per-exec module names that cannot mean what they say.

    A name the sandbox already resolves elsewhere would be shadowed or
    ignored depending on which gate ran first, and either way the
    embedder's mapping would not be what ``import <name>`` returns.
    Say so at the call rather than let the code find out.
    """
    if not modules:
        return
    for name, attributes in modules.items():
        if not isinstance(name, str) or not name.isidentifier():
            raise ValueError(
                f"Invalid module name {name!r}: a module provided to exec() "
                "must be named by a plain identifier (dotted packages are "
                "not supported)."
            )
        if name == "sys":
            raise ValueError(
                "Cannot provide a module named 'sys': the sandbox's own "
                "synthetic sys owns that name. Pass stdin/argv to exec() for "
                "sys.stdin / sys.argv, or pick another name."
            )
        if name in policy.modules:
            raise ValueError(
                f"Cannot provide a module named {name!r}: the policy already "
                "grants a module under that name."
            )
        if not isinstance(attributes, Mapping):
            raise ValueError(
                f"Module {name!r} must map attribute names to values, not "
                f"{type(attributes).__name__}."
            )


_WRAPPED_MODE_REMOVED = (
    'mode="wrapped" was removed in 0.4.0. The only mode is "raw" (the '
    "default), which returns plain Python objects for sandbox-defined "
    "functions, classes, and instances. Code meant to be reused across "
    "turns belongs in an importable module rather than in a persisted "
    "wrapper."
)


def _validate_mode(mode: Any) -> None:
    """Reject any ``mode`` but ``"raw"`` at construction."""
    if mode != "raw":
        if mode == "wrapped":
            raise ValueError(_WRAPPED_MODE_REMOVED)
        raise ValueError(f'Invalid mode: {mode!r}. The only mode is "raw".')


class ModuleRef:
    """Pickleable stand-in for a module in a persisted namespace.

    A module object can't be pickled, so an embedder that stores the
    namespace between turns stores this instead and hands it back in the
    next execution's ``namespace``.  ``Sandbox`` re-imports it through
    the import gate, which means the policy in force at that moment
    decides whether the import is allowed.  Works for filesystem modules
    and policy-registered ones alike, including aliased imports such as
    ``import math as m``.
    """

    def __init__(self, name: str, file: str | None = None) -> None:
        self.name = name
        self.file = file

    def __repr__(self) -> str:
        return f"<ModuleRef '{self.name}'>"


class IsolationUnavailable(RuntimeError):
    """Raised when the isolation a caller asked for cannot be provided
    on this platform.

    Two shapes reach it, both at worker startup (entering the context
    manager / first ``exec``), before any user code runs:

    - ``isolation="kernel"`` was requested and the platform can't apply
      the kernel-level mechanisms it depends on, and the caller hasn't
      opted into degradation with ``allow_degraded=True``.  Fails loud
      instead of silently running user code with no kernel restrictions.
    - The OS refuses a worker process at all — ``multiprocessing``
      raising ``OSError`` when the pipe or the process is created.  The
      underlying error is attached as ``__cause__``.
    """


# How often the async timeout looks again while a host call holds the clock.
_PAUSED_POLL = 0.05


async def _within_timeout(coro: Any, timeout: float | None, clock: Any) -> Any:
    """``asyncio.wait_for`` with a deadline that host calls move.

    The checkpoint enforces the timeout while code runs; this enforces it
    while code awaits. Both read the same clock, so time inside a host call
    counts against neither.
    """
    if timeout is None:
        return await coro
    task = asyncio.ensure_future(coro)
    try:
        while True:
            left = clock.remaining(timeout)
            if left is not None and left <= 0:
                break
            await asyncio.wait({task}, timeout=_PAUSED_POLL if left is None else left)
            if task.done():
                return task.result()
    except BaseException:
        # Settle the child before unwinding, as wait_for does: code that
        # catches CancelledError would otherwise run on after the
        # sandbox's context and output capture are gone.
        task.cancel()
        await asyncio.wait({task})
        if not task.cancelled():
            task.exception()  # retrieved, so asyncio doesn't log it
        raise
    task.cancel()
    await asyncio.wait({task})
    if task.cancelled():
        raise asyncio.TimeoutError
    return task.result()


def _await_hint(error: SyntaxError, tree: ast.Module) -> SyntaxError:
    """*error*, saying so when what the compiler refused is top-level
    ``await`` (or ``async for``, ``async with``, an async comprehension).

    Decided by compiling the same tree with ``PyCF_ALLOW_TOP_LEVEL_AWAIT``,
    the test ``python -m asyncio`` uses: it compiles to a coroutine exactly
    when the module awaits at the top. CPython's own wording differs by
    construct and by version, so the message is not what is matched.
    """
    try:
        code = compile(
            tree, "<sandtrap:await-check>", "exec", flags=ast.PyCF_ALLOW_TOP_LEVEL_AWAIT
        )
    except SyntaxError:
        return error
    if not code.co_flags & inspect.CO_COROUTINE:
        return error
    return SyntaxError(
        f"{error.msg}: top-level await needs an async execution "
        "(aexec runs it; exec does not)",
        (
            error.filename,
            error.lineno,
            error.offset,
            error.text,
            error.end_lineno,
            error.end_offset,
        ),
    )


@dataclass
class IsolationStatus:
    """What kernel-level isolation actually got applied in the worker.

    Attached to every :class:`ExecResult` from a process/kernel sandbox
    (``None`` for in-process ``isolation="none"``).  Lets the host
    *verify* — not merely assume — that the restrictions it asked for
    are in force.

    Each mechanism flag is:

    - ``True``  — requested and applied,
    - ``False`` — requested but the platform couldn't provide it
      (missing package, kernel too old, unsupported OS),
    - ``None``  — not applicable / not requested (e.g. Landlock when no
      filesystem root is confined, or the mechanism for another OS).
    """

    requested: bool
    """Whether kernel isolation was asked for (``isolation="kernel"``).
    ``False`` for ``isolation="process"`` — a bare process boundary with
    no kernel restrictions."""
    platform: str = ""
    landlock: bool | None = None
    seccomp: bool | None = None
    seatbelt: bool | None = None

    allow_network: bool = False
    """Whether the policy asked for network to stay reachable. A grant
    anywhere in the policy disables the network restriction for the WHOLE
    worker (seccomp and Landlock are monotonic), so this reports what the
    worker was actually built with rather than what any one grant asked
    for — it is the difference between believing network is blocked and
    knowing it."""
    allow_host_fs: bool = False
    """Whether the policy asked for real-filesystem access to stay
    reachable, with the same whole-worker consequence."""
    root: str | None = None
    """The real directory the filesystem restriction was confined to, or
    ``None`` when no real-path confinement applied (a purely virtual
    filesystem has no path for the kernel to restrict)."""

    @property
    def degraded(self) -> bool:
        """True if kernel isolation was requested but not fully applied.

        A requested mechanism reporting ``False`` counts as degraded; a
        platform that offers none of the mechanisms (all ``None`` while
        ``requested``) is fully degraded.  ``None`` flags for
        deliberately-skipped mechanisms (no confined root, other OS) do
        not count.
        """
        if not self.requested:
            return False
        applicable = [
            m for m in (self.landlock, self.seccomp, self.seatbelt) if m is not None
        ]
        if not applicable:
            return True
        return not all(applicable)

    def summary(self) -> str:
        """One-line human-readable description of applied isolation."""
        if not self.requested:
            return "process isolation only (no kernel restrictions requested)"
        parts = []
        for name, flag in (
            ("landlock", self.landlock),
            ("seccomp", self.seccomp),
            ("seatbelt", self.seatbelt),
        ):
            if flag is True:
                parts.append(f"{name}=applied")
            elif flag is False:
                parts.append(f"{name}=UNAVAILABLE")
        applied = ", ".join(parts) if parts else "nothing available"
        return f"kernel isolation on {self.platform or 'unknown'}: {applied}"


@dataclass
class ExecResult:
    """Result of a sandbox execution."""

    namespace: Mapping[str, Any] = field(default_factory=dict)
    """What the code bound. A ``dict`` of the values themselves, except
    under a spooling process sandbox, where it is a
    :class:`~sandtrap.process.spool.SpooledNamespace` that reads each value
    when it is first asked for."""
    stdout: str = ""
    """``sys.stdout`` output produced during the execution: sandboxed
    ``print`` calls plus host-side writes to the real ``sys.stdout`` on
    the executing context (registered library code — ``df.info()`` is
    the canonical case). Both route into ONE buffer, so interleaving is
    preserved. Captured per-execution via a ContextVar-routing proxy,
    so concurrent executions in one process don't cross-contaminate;
    host callbacks can opt out with :func:`sandtrap.passthrough_stdio`."""
    stderr: str = ""
    """``sys.stderr`` output produced during the execution: the synthetic
    sandbox ``sys.stderr`` plus host-side writes to the real ``sys.stderr``
    on the executing context (registered library code, ``warnings``).
    Captured per-execution via a ContextVar-routing proxy, so concurrent
    executions in one process don't cross-contaminate."""
    error: BaseException | None = None
    ticks: int = 0
    prints: list[tuple[Any, ...]] = field(default_factory=list)
    isolation: IsolationStatus | None = None
    """The kernel-level isolation actually applied in the worker, for
    process/kernel sandboxes; ``None`` for in-process execution.  Lets
    the host confirm what restrictions are in force rather than trusting
    the requested level was achievable — see :class:`IsolationStatus`."""
    dropped: tuple[str, ...] = ()
    """Names the execution bound that are missing from ``namespace``:
    ones that could not be pickled out of a process worker (an open
    file, a lambda, a generator), and, when the execution failed with a
    ``MemoryError``, every name it would have returned.  A caller that
    finds a variable gone can say *which* one and why, rather than
    reading the absence as a bug.  Names left out by ``keep`` are not
    listed: the caller asked for them to be left out."""
    sizes: dict[str, int] = field(default_factory=dict)
    """Each ``namespace`` value's pickled size in bytes, known before any
    value is read, when a process sandbox spooled the result; empty
    otherwise. Lets a caller refuse or skip a value by its size without
    paying to read it."""
    rendered_prints: list[str] = field(default_factory=list)
    """With ``render_prints``: each print's values (``print``, an echoed
    expression, ``help``) rendered by reprobate as it was made, at most
    ``PrintRendering.per_print`` characters each, for the first
    ``PrintRendering.limit`` prints. Empty otherwise."""
    print_count: int = 0
    """With ``render_prints``: how many prints the execution made,
    rendered or not, so a caller can say how many it was not shown.
    ``0`` otherwise."""
    exit_code: int | None = None
    """Status requested by synthetic sys.exit, or None for ordinary execution."""


class Sandbox:
    """Lightweight in-process Python sandbox.

    Parses, validates, rewrites, compiles, and executes Python code
    under a policy-controlled security model.
    """

    def __init__(
        self,
        policy: Policy,
        *,
        mode: Literal["raw"] = "raw",
        filesystem: FileSystem | None = None,
        snapshot_prints: bool = False,
        echo: Literal["none", "last", "all"] = "none",
        render_prints: PrintRendering | None = None,
    ) -> None:
        _validate_mode(mode)
        _validate_render_prints(render_prints)
        self.policy = policy
        self.mode = mode
        self.filesystem = filesystem
        self.snapshot_prints = snapshot_prints
        self.render_prints = render_prints
        # REPL-style auto-display of top-level expression statements.
        # Fixed at construction: the setting changes the compiled AST,
        # so a mutable one would leave already-compiled code disagreeing
        # with the display function.
        _validate_echo(echo)
        self.echo = echo
        self._cancel_flag = CancelFlag()
        # The modules this sandbox's code runs in (sandtrap.home), one per
        # execution: its classes and functions name theirs, and the latest
        # HOMES of them are in sys.modules while the sandbox is in use, so
        # Python finds them there, and a class never resolves against
        # another execution's names.
        self._base = new_module_name()
        self._executions = itertools.count(1)
        self._homes: collections.deque[str] = collections.deque()
        self.module_name = self._base
        """The module the latest execution ran in."""
        weakref.finalize(self, forget, self._homes)

        # Install FS-aware patches once (idempotent, permanent) so that
        # builtins.open is the patched version *before* _build_namespace
        # captures it into the sandbox namespace.
        if filesystem is not None:
            from monkeyfs.patching import install as install_fs

            install_fs()

    def __enter__(self) -> "Sandbox":
        return self

    def __exit__(self, *exc: Any) -> None:
        self._cancel_flag.clear()
        forget(self._homes)

    def cancel(self, *, grace: "float | None" = None) -> None:
        """Cancel the currently running execution.

        Safe to call from any thread.  The sandbox will raise
        ``StCancelled`` at the next checkpoint (loop iteration or
        function entry), or within 50 ms if the code is in a granted
        ``time.sleep``.

        ``grace`` is refused here (``ValueError``): it kills the worker the
        code runs in, and this sandbox has none. See
        :meth:`ProcessSandbox.cancel <sandtrap.process.sandbox.ProcessSandbox.cancel>`.
        """
        _refuse_grace(grace)
        self._cancel_flag.set()

    def _resolve_module_refs(
        self,
        ns: dict[str, Any],
        gates: dict[str, Any],
    ) -> None:
        """Turn any :class:`ModuleRef` in the namespace back into a module.

        A module object cannot be carried from one execution to the next
        by an embedder that persists the namespace, so a host that keeps
        state between turns stores the reference instead and hands it
        back here. Resolution goes through the import gate, so the
        policy decides all over again whether the module is importable.
        """
        import_gate = gates.get("__st_import__")
        if import_gate is None:
            return
        for k, v in list(ns.items()):
            if not isinstance(v, ModuleRef):
                continue
            try:
                top = v.name.split(".")[0]
                if k == top:
                    # Bare dotted import (import pkg.mod) — return top-level package
                    ns[k] = import_gate(v.name)
                else:
                    # Aliased import (import pkg.mod as m) — return leaf module
                    ns[k] = import_gate(v.name, alias=k)
            except Exception:
                pass  # VFS file may no longer exist

    def _call_in_context(
        self,
        fn: Any,
        gates: dict[str, Any],
        args: tuple,
        kwargs: dict[str, Any],
    ) -> Any:
        """Call a compiled function with full sandbox context.

        Resets checkpoint state (ticks, timeout, memory) and enters
        the sandbox context (fs/net patches) for the duration of the call.
        """
        # Reset checkpoint state for this call
        gates["__st_tick_counter__"][0] = 0
        gates["__st_start_time__"][0] = time.monotonic()
        self._cancel_flag.clear()
        gates["__st_cancel_flag__"][0] = self._cancel_flag
        mem_limit, start_rss = self._memory_params()
        gates["__st_memory__"][0] = mem_limit
        gates["__st_memory__"][1] = start_rss

        with ExitStack() as stack:
            self._enter_sandbox_context(stack, gates=gates)
            return fn(*args, **kwargs)

    def _build_namespace(
        self,
        namespace: Mapping[str, Any] | None,
        gates: dict[str, Any],
        stdout_buf: TailBuffer,
        prints_list: list[tuple[Any, ...]] | None,
        sandbox_sys: Any = None,
        echo: str | None = None,
        modules: Mapping[str, Mapping[str, Any]] | None = None,
        renderer: PrintRenderer | None = None,
    ) -> tuple[dict[str, Any], dict[str, Any]]:
        """Build the execution namespace with builtins, gates, and registered items.

        Returns (namespace, injected) where injected maps name → value for
        items that should be filtered from result.namespace (unless reassigned).
        """
        # The code's module: a fresh one each execution, registered under
        # a name of its own (unless the embedder named the code itself).
        self.module_name = f"{self._base[:-2]}_{next(self._executions)}__"
        module = types.ModuleType(self.module_name)
        ns: dict[str, Any] = module.__dict__
        if namespace:
            ns.update(namespace)
        if ns.get("__name__") == self.module_name:
            sys.modules[self.module_name] = module
            self._homes.append(self.module_name)
            while len(self._homes) > HOMES:
                sys.modules.pop(self._homes.popleft(), None)
        injected: dict[str, Any] = {}

        # Modules the embedder handed to this execution. Built here, where
        # the attribute values are whatever a namespace entry would be at
        # this point — under worker isolation, live proxies rather than the
        # markers that crossed the pipe. Registering them on the gates makes
        # them importable from top-level code and from workspace modules
        # alike; they are not bound as bare names, so they never appear in
        # the result namespace.
        if modules:
            exec_modules = gates["__st_exec_modules__"]
            for mod_name, attributes in modules.items():
                exec_modules[mod_name] = _ExecModule(mod_name, attributes)

        routes = gates["__st_method_bindings__"]
        if routes is not None:
            for name, module_name in self.policy._method_bindings.items():
                if namespace is not None and name in namespace:
                    routes.register(name, ns[name])
                if module_name is not None and modules and module_name in modules:
                    attrs = modules[module_name]
                    if name in attrs:
                        routes.register(name, attrs[name])

        ns["__builtins__"] = make_safe_builtins(
            gates["__st_getattr__"],
            checkpoint=gates["__st_checkpoint__"],
        )
        ns.update(gates)

        # Populate registered functions (with privilege wrapping)
        for fn_name, fn_reg in self.policy.functions.items():
            fn = fn_reg.func
            if fn_reg.network_access or fn_reg.host_fs_access:
                fn = wrap_privileged(
                    fn,
                    network_access=fn_reg.network_access,
                    host_fs_access=fn_reg.host_fs_access,
                )
            if getattr(fn_reg, "host_time", False):
                fn = wrap_host_time(fn)
            ns.setdefault(fn_name, fn)
            injected[fn_name] = ns[fn_name]

        # Populate registered classes
        for cls_name, cls_reg in self.policy.classes.items():
            if cls_reg.constructable:
                ns.setdefault(cls_name, cls_reg.cls)
            else:
                ns.setdefault(
                    cls_name,
                    _make_gated_type(
                        cls_reg.cls,
                        gates["__st_checkpoint__"],
                        constructable=False,
                    ),
                )
            injected[cls_name] = ns[cls_name]

        # Populate registered modules (available directly by name, not just via import)
        for mod_name, mod_reg in self.policy.modules.items():
            ns.setdefault(mod_name, mod_reg.obj)
            injected[mod_name] = ns[mod_name]

        # Provide open() if filesystem interception is active
        if self.filesystem is not None:
            ns["__builtins__"]["open"] = _builtins.open

        # Build print function: checkpoint + stdout capture + optional snapshot
        checkpoint = gates["__st_checkpoint__"]
        stdout_handler = make_print(stdout_buf)

        def print_fn(*args: Any, **kwargs: Any) -> None:
            checkpoint()
            if prints_list is not None:
                try:
                    snapped = copy.deepcopy(args)
                except Exception:
                    snapped = args
                prints_list.append(snapped)
            stdout_handler(*args, **kwargs)
            # after the print itself, so looking at the values for the
            # rendering can't change what the print does
            if renderer is not None:
                renderer.append(args)

        ns["print"] = print_fn
        injected["print"] = print_fn

        # Also inject into builtins so imported modules can see print/help.
        ns["__builtins__"]["print"] = print_fn

        # Auto-display gate for top-level expression statements (REPL
        # echo). Mirrors print_fn so displays and prints share the same
        # two ordered channels: raw objects into prints_list (rendered
        # downstream by the consumer), repr text into stdout_buf.
        effective_echo = self.echo if echo is None else echo
        if effective_echo != "none":

            def display_fn(value: Any) -> None:
                # sys.displayhook semantics: suppress None. print(x) is
                # itself a top-level expression whose value is None, so
                # this is what keeps `print(x)` from double-echoing
                # while a bare `x` echoes once.
                if value is None:
                    return
                checkpoint()
                if prints_list is not None:
                    try:
                        snapped = copy.deepcopy((value,))
                    except Exception:
                        snapped = (value,)
                    prints_list.append(snapped)
                stdout_handler(repr(value))
                if renderer is not None:
                    renderer.append((value,))

            ns["__st_display__"] = display_fn
            injected["__st_display__"] = display_fn

        # help() writes directly to stdout_buf/prints_list (it predates
        # the sys.stdout router; direct writes also skip the router's
        # indirection for the common case).
        help_fn = make_safe_help(
            stdout_buf,
            Fanout(prints_list, renderer) if renderer is not None else prints_list,
        )
        ns["help"] = help_fn
        injected["help"] = help_fn
        ns["__builtins__"]["help"] = help_fn

        # Push print/help to VFS loader so helper modules can use them too.
        vfs = gates.get("__st_vfs__")
        if vfs is not None:
            vfs._print_fn = print_fn
            vfs._help_fn = help_fn

        # Synthetic safe `sys` (stdin/stdout/stderr/argv) + a stdin-backed
        # input(), when the caller provided stdin/argv. Exposed as a bare
        # name AND importable (via the __st_import__ gate); input() is
        # unavailable otherwise, so this is purely additive.
        if sandbox_sys is not None:
            ns["sys"] = sandbox_sys
            injected["sys"] = sandbox_sys
            input_fn = make_input(sandbox_sys)
            ns["input"] = input_fn
            injected["input"] = input_fn
            ns["__builtins__"]["input"] = input_fn
            if vfs is not None:
                vfs._input_fn = input_fn

        # Provide the real __import__ so C extensions (e.g. numpy, pandas)
        # can import their transitive dependencies.  User-code imports are
        # gated at the AST level — the rewriter validates every import
        # statement against the policy.  Direct access to __import__ via
        # __builtins__ is blocked by the AST rewriter (it treats
        # __builtins__ as a blocked name).
        ns["__builtins__"]["__import__"] = _builtins.__import__

        # Freeze builtins so sandboxed code cannot mutate them.
        # _FrozenBuiltins adds __getattr__ so C-level PyObject_GetAttr
        # lookups (like __import__) work alongside normal item access.
        ns["__builtins__"] = _FrozenBuiltins(ns["__builtins__"])

        return ns, injected

    def _memory_params(self) -> tuple[int | None, int | None]:
        """Return (memory_limit_bytes, start_rss) for checkpoint enforcement."""
        if self.policy.memory_limit is None:
            return None, None
        return self.policy.memory_limit * 1024 * 1024, get_rss_bytes()

    def _make_stdout_buf(self) -> TailBuffer:
        """Create a capture buffer, respecting the policy's max_stdout and
        stdout_keep (read with a default: a policy pickled before it existed
        has none)."""
        return make_output_buffer(
            self.policy.max_stdout, getattr(self.policy, "stdout_keep", "tail")
        )

    def _enter_sandbox_context(
        self,
        stack: ExitStack,
        lost: lost_writes.LostWrites | None = None,
        print_fn: Any = None,
        stderr_buf: "TailBuffer | None" = None,
        stdout_buf: "TailBuffer | None" = None,
        gates: dict[str, Any] | None = None,
    ) -> None:
        """Set up memory limits, network denial, filesystem interception,
        print/stdout/stderr redirection, and the clock host calls pause."""
        if gates is not None:
            stack.enter_context(bindings.execution(gates["__st_method_bindings__"]))
            token = _current_sys.set(gates.get("__st_sys__"))
            stack.callback(_current_sys.reset, token)
            token = current_clock.set(gates["__st_host_clock__"])
            stack.callback(current_clock.reset, token)
            token = current_stop_check.set(gates["__st_stop_check__"])
            stack.callback(current_stop_check.reset, token)
        if self.policy.memory_limit is not None:
            stack.enter_context(memory_limit_context(self.policy.memory_limit))

        if not self.policy.allow_network:
            install_net()
            stack.enter_context(deny_network())

        if self.filesystem is not None:
            stack.enter_context(patch(self.filesystem))
            if lost is not None and isinstance(self.filesystem, RemoteFS):
                stack.callback(self.filesystem._finish, lost)

        if print_fn is not None or stdout_buf is not None or stderr_buf is not None:
            # capture routing must follow host libraries into threads
            # they spawn, even when network gating (which also installs
            # these) is off
            from .net.patch import install_threading

            install_threading()

        if print_fn is not None:
            install_print()
            stack.enter_context(redirect_print(print_fn))

        if stdout_buf is not None:
            install_stdout()
            stack.enter_context(redirect_stdout(stdout_buf))

        if stderr_buf is not None:
            install_stderr()
            stack.enter_context(redirect_stderr(stderr_buf))

    # ------------------------------------------------------------------
    # Shared pipeline helpers
    # ------------------------------------------------------------------

    def _parse_and_rewrite(
        self, source: str, *, echo: str | None = None
    ) -> tuple[ast.Module, Rewriter] | ExecResult:
        """Parse source and run the AST rewriter.

        ``echo`` overrides the sandbox default for this execution
        (``None`` keeps it). The rewriter carries the effective value —
        the namespace build reads it back so the display transform and
        the display function always agree.

        Returns ``(tree, rewriter)`` on success, or an ``ExecResult``
        with the error already populated on parse/validation failure.
        """
        try:
            tree = ast.parse(source)
            future = take_future(tree)
        except SyntaxError as e:
            return ExecResult(error=e)

        effective_echo = self.echo if echo is None else echo
        rewriter = Rewriter(echo=effective_echo)
        rewriter.future_flags = future
        try:
            tree = rewriter.visit(tree)
        except (SyntaxError, StValidationError) as e:
            return ExecResult(error=e)

        return tree, rewriter

    def _compile_and_setup(
        self,
        tree: ast.Module,
        rewriter: Rewriter,
        source: str,
        namespace: Mapping[str, Any] | None,
        stdin: Any = None,
        argv: "list[str] | None" = None,
        environ: Mapping[str, str] | None = None,
        modules: Mapping[str, Mapping[str, Any]] | None = None,
        timeout: float | None = None,
    ) -> tuple[
        Any,
        str,
        dict[str, Any],
        dict[str, Any],
        dict[str, Any],
        TailBuffer,
        TailBuffer,
        list[tuple[Any, ...]] | None,
        PrintRenderer | None,
    ]:
        """Fix locations, register linecache, compile, and build namespace.

        Returns ``(code, filename, gates, ns, injected, stdout_buf,
        stderr_buf, prints_list, renderer)``.
        """
        ast.fix_missing_locations(tree)

        filename = f"<sandtrap:{next(_exec_counter)}>"
        lines = source.splitlines(keepends=True)
        if lines and not lines[-1].endswith("\n"):
            lines[-1] += "\n"
        linecache.cache[filename] = (
            len(source),
            None,
            lines,
            filename,
        )

        code = compile(tree, filename, "exec", flags=rewriter.future_flags)

        self._cancel_flag.clear()
        mem_limit_bytes, start_rss = self._memory_params()
        # Buffers first: the synthetic sys's stdout/stderr route to them,
        # and the import gate needs the synthetic sys.
        stdout_buf = self._make_stdout_buf()
        stderr_buf = self._make_stdout_buf()
        sandbox_sys = (
            make_sandbox_sys(
                stdin, argv, stdout_buf, stderr_buf, allow_exit=self.policy.allow_exit
            )
            if (stdin is not None or argv is not None)
            else None
        )
        gates = make_gates(
            self.policy,
            _start_time=time.monotonic(),
            _cancel_flag=self._cancel_flag,
            _memory_limit_bytes=mem_limit_bytes,
            _start_rss=start_rss,
            _filesystem=self.filesystem,
            _sandbox_sys=sandbox_sys,
            _environ=environ,
            _timeout=timeout,
        )
        gates["__st_sys__"] = sandbox_sys
        prints_list = [] if self.snapshot_prints else None
        renderer = (
            PrintRenderer(self.render_prints)
            if self.render_prints is not None
            else None
        )
        # the rewriter carries this execution's effective echo — using
        # it here keeps the display transform and display fn in lockstep
        ns, injected = self._build_namespace(
            namespace,
            gates,
            stdout_buf,
            prints_list,
            sandbox_sys,
            echo=rewriter._echo,
            modules=modules,
            renderer=renderer,
        )

        return (
            code,
            filename,
            gates,
            ns,
            injected,
            stdout_buf,
            stderr_buf,
            prints_list,
            renderer,
        )

    def _build_result(
        self,
        ns: dict[str, Any],
        injected: dict[str, Any],
        gates: dict[str, Any],
        stdout_buf: TailBuffer,
        stderr_buf: TailBuffer,
        prints_list: list[tuple[Any, ...]] | None,
        filename: str,
        error: BaseException | None,
        exit_code: int | None = None,
        extra_locals: dict[str, Any] | None = None,
        keep: "frozenset[str] | None" = None,
        home: str | None = None,
        renderer: PrintRenderer | None = None,
    ) -> ExecResult:
        """Post-execution: build the result namespace and clean up.

        ``home`` is the name the execution's module was registered under,
        read before the code ran: the code can rebind ``__name__``."""
        # A module the embedder provided lasts exactly as long as the
        # execution it was provided for: dropping it here is what keeps a
        # pooled worker from carrying one into the next exec, and what
        # keeps a callback that outlives the exec from importing it.
        gates["__st_exec_modules__"].clear()

        # A module the embedder provided is filtered out by type rather
        # than by name: `import host as h` binds it under a name the
        # embedder never chose, and handing back a module that no longer
        # resolves would be worse than not handing it back at all.
        result_ns = {
            k: v
            for k, v in ns.items()
            if k not in _INTERNAL_KEYS
            and not k.startswith("__st_")
            and not isinstance(v, _ExecModule)
            and not (k in injected and v is injected[k])
        }

        if extra_locals:
            for k, v in extra_locals.items():
                if not k.startswith("__st_"):
                    result_ns[k] = v

        if keep is not None:
            result_ns = {k: v for k, v in result_ns.items() if k in keep}

        prints = prints_list or []
        dropped: tuple[str, ...] = ()
        if isinstance(error, MemoryError):
            # Reporting a memory failure must not cost memory, and out of
            # a worker every value costs a pickled copy: nothing the code
            # bound comes back, and neither do its print snapshots. The
            # names say what was withheld. Its module goes now rather than
            # staying registered through the next executions, so what it
            # holds can be freed.
            dropped = tuple(result_ns)
            result_ns = {}
            prints = []
            self._forget_home(home)

        tick_counter = gates.get("__st_tick_counter__")
        ticks = tick_counter[0] if tick_counter else 0

        linecache.cache.pop(filename, None)

        return ExecResult(
            namespace=result_ns,
            stdout=stdout_buf.getvalue(),
            stderr=stderr_buf.getvalue(),
            error=error,
            exit_code=exit_code,
            ticks=ticks,
            prints=prints,
            dropped=dropped,
            rendered_prints=renderer.rendered if renderer is not None else [],
            print_count=renderer.count if renderer is not None else 0,
        )

    def _forget_home(self, name: Any) -> None:
        """Take one execution's module out of ``sys.modules``, if it is
        one of this sandbox's registered ones."""
        try:
            self._homes.remove(name)
        except ValueError:
            return
        sys.modules.pop(name, None)

    # ------------------------------------------------------------------
    # Public execution methods
    # ------------------------------------------------------------------

    def exec(
        self,
        source: str,
        *,
        namespace: Mapping[str, Any] | None = None,
        modules: Mapping[str, Mapping[str, Any]] | None = None,
        stdin: "str | Any | None" = None,
        argv: "list[str] | None" = None,
        environ: Mapping[str, str] | None = None,
        echo: 'Literal["none", "last", "all"] | None' = None,
        keep: "Collection[str] | None" = None,
        timeout: "float | None" = None,
        deadline: "float | None" = None,
    ) -> ExecResult:
        """Execute source code synchronously in the sandbox.

        ``modules`` hands this execution one or more modules of the
        embedder's own making: ``{"host": {"db": db, "VERSION": 3}}``
        makes ``import host``, ``from host import db`` and ``host.db``
        resolve for this call, at the top level and inside a workspace
        module alike. The module exists for the call and is dropped when
        it ends, so a later call with different attributes sees only its
        own. Every name the mapping carries is readable — the embedder
        chose the contents — and none of them is writable, so a provided
        module cannot become a channel between executions. A name the
        policy already grants, or ``sys``, raises :class:`ValueError`.

        ``echo`` overrides the sandbox's construction-time echo mode
        for this call only (``None`` keeps it) — one sandbox can serve
        a notebook-style surface and a script-semantics surface.

        With an existing grant of the standard os module, ``environ``
        supplies os.environ and os.getenv for this execution only. They
        share a private copy of the mapping. No process variables are
        merged in and libraries still see their usual environment.

        ``stdin``/``argv`` (either given) expose a minimal, safe ``sys``
        to the code — ``sys.stdin`` (str or text stream), ``sys.stdout``/
        ``sys.stderr`` (captured; stderr lands in ``result.stderr``),
        ``sys.argv`` — plus a stdin-backed ``input()``. Nothing else of
        ``sys`` is reachable.

        ``result.stdout``/``result.stderr`` also carry host-side writes
        to the real ``sys.stdout``/``sys.stderr`` made during the
        execution (registered library code like ``df.info()``,
        ``warnings``) — routed per-execution, so concurrent sandboxes
        don't mix streams. Host callbacks that want the real console
        instead can wrap output in :func:`sandtrap.passthrough_stdio`.

        ``keep`` names the bindings ``result.namespace`` carries (``None``,
        the default, carries every one). A process worker leaves the rest
        behind unpickled, so a caller that reads only ``ui`` pays nothing
        for the code's scratch values. It bounds the result only: what
        the code sends the host while it runs (a host object's method
        call, a file write through a bridged filesystem) crosses as it
        always did.

        ``timeout`` replaces the policy's wall-clock budget for this call
        only (``None`` keeps it): a positive, finite number of seconds.
        A callback the code hands the host keeps the budget of the
        execution that made it.

        ``deadline`` is refused here (``ValueError``): it kills the
        worker the code runs in, and this sandbox has none. See
        :meth:`ProcessSandbox.exec <sandtrap.process.sandbox.ProcessSandbox.exec>`.

        When the execution fails with a ``MemoryError``, the result
        carries no namespace and no print snapshots, whatever ``keep``
        says: ``result.dropped`` names what was withheld, and stdout,
        stderr and the error come back as usual.
        """
        if echo is not None:
            _validate_echo(echo)
        keep = _validate_keep(keep)
        timeout = _validate_timeout(timeout)
        _refuse_deadline(deadline)
        _validate_modules(self.policy, modules)
        prepared = self._parse_and_rewrite(source, echo=echo)
        if isinstance(prepared, ExecResult):
            return prepared
        tree, rewriter = prepared

        # Some syntax only the compiler rejects -- top-level `await`,
        # `return` or `yield` at module level -- since `ast.parse` accepts
        # it. It is the script's error, and comes back as one, as a parse
        # error does.
        try:
            (
                code,
                filename,
                gates,
                ns,
                injected,
                stdout_buf,
                stderr_buf,
                prints_list,
                renderer,
            ) = self._compile_and_setup(
                tree,
                rewriter,
                source,
                namespace,
                stdin,
                argv,
                environ,
                modules,
                timeout,
            )
        except SyntaxError as e:
            return ExecResult(error=_await_hint(e, tree))
        # the module's registered name, before the code can rebind it
        home = ns.get("__name__")

        error = None
        exit_code = None
        with lost_writes.collecting() as lost, ExitStack() as stack:
            self._enter_sandbox_context(
                stack,
                lost=lost,
                print_fn=ns["print"],
                stderr_buf=stderr_buf,
                stdout_buf=stdout_buf,
                gates=gates,
            )
            try:
                # Restoring an import runs module code, including sys.exit().
                self._resolve_module_refs(ns, gates)
                exec(code, ns)  # noqa: S102
            except _ScriptExit as e:
                exit_code = e.args[0]
            except BaseException as e:
                if isinstance(e, KeyboardInterrupt):
                    raise  # Real Ctrl-C from host
                error = strip_internal_frames(e)
        error = lost_writes.settle(error, lost.close(), stderr_buf)

        gates["__st_in_exec__"][0] = False

        try:
            return self._build_result(
                ns,
                injected,
                gates,
                stdout_buf,
                stderr_buf,
                prints_list,
                filename,
                error,
                exit_code=exit_code,
                keep=keep,
                home=home,
                renderer=renderer,
            )
        finally:
            # The code's frames have this one as their f_back, and the
            # error's traceback holds those frames: a local here naming the
            # error, the namespace or the output would make a cycle only
            # the cyclic GC frees, keeping what the code built alive until
            # it runs.
            del ns, injected, gates, stdout_buf, stderr_buf, prints_list, error
            del renderer

    async def aexec(
        self,
        source: str,
        *,
        namespace: Mapping[str, Any] | None = None,
        modules: Mapping[str, Mapping[str, Any]] | None = None,
        stdin: "str | Any | None" = None,
        argv: "list[str] | None" = None,
        environ: Mapping[str, str] | None = None,
        echo: 'Literal["none", "last", "all"] | None' = None,
        keep: "Collection[str] | None" = None,
        timeout: "float | None" = None,
        deadline: "float | None" = None,
    ) -> ExecResult:
        """Execute source code asynchronously in the sandbox. See
        :meth:`exec` for ``modules``/``stdin``/``argv``/``echo``/``keep``/
        ``timeout``/``deadline``."""
        if echo is not None:
            _validate_echo(echo)
        keep = _validate_keep(keep)
        timeout = _validate_timeout(timeout)
        _refuse_deadline(deadline)
        _validate_modules(self.policy, modules)
        prepared = self._parse_and_rewrite(source, echo=echo)
        if isinstance(prepared, ExecResult):
            return prepared
        tree, rewriter = prepared

        # Wrap body in:
        #   async def __st_aexec__():
        #       try:
        #           <body>
        #       except BaseException:
        #           __st_local_capture__.update(__st_locals__())
        #           raise
        #       return __st_locals__()
        #
        # The try/except ensures locals are captured even when the body
        # raises (e.g. TaskContinue, TaskSuccess) before the return.
        return_locals = ast.Return(
            value=ast.Call(
                func=ast.Name(id="__st_locals__", ctx=ast.Load()),
                args=[],
                keywords=[],
            )
        )
        capture_locals_on_error = ast.ExceptHandler(
            type=None,
            name=None,
            body=[
                ast.Expr(
                    value=ast.Call(
                        func=ast.Attribute(
                            value=ast.Name(id="__st_local_capture__", ctx=ast.Load()),
                            attr="update",
                            ctx=ast.Load(),
                        ),
                        args=[
                            ast.Call(
                                func=ast.Name(id="__st_locals__", ctx=ast.Load()),
                                args=[],
                                keywords=[],
                            )
                        ],
                        keywords=[],
                    )
                ),
                ast.Raise(),
            ],
        )
        try_wrapper = ast.Try(
            body=tree.body,
            handlers=[capture_locals_on_error],
            orelse=[],
            finalbody=[],
        )
        wrapper_kwargs: dict[str, Any] = dict(
            name="__st_aexec__",
            args=ast.arguments(
                posonlyargs=[],
                args=[],
                kwonlyargs=[],
                kw_defaults=[],
                defaults=[],
            ),
            body=[try_wrapper, return_locals],
            decorator_list=[],
            returns=None,
        )
        # type_params added in Python 3.12
        if hasattr(ast.AsyncFunctionDef, "type_params"):
            wrapper_kwargs["type_params"] = []
        wrapper = ast.AsyncFunctionDef(**wrapper_kwargs)
        tree.body = [wrapper]

        try:
            (
                code,
                filename,
                gates,
                ns,
                injected,
                stdout_buf,
                stderr_buf,
                prints_list,
                renderer,
            ) = self._compile_and_setup(
                tree,
                rewriter,
                source,
                namespace,
                stdin,
                argv,
                environ,
                modules,
                timeout,
            )
        except SyntaxError as e:
            return ExecResult(error=e)
        # the module's registered name, before the code can rebind it
        home = ns.get("__name__")
        ns["__st_locals__"] = _builtins.locals
        ns["__st_local_capture__"] = {}

        # Override dir() so it includes namespace globals even inside the
        # async wrapper function, where bare dir() only shows locals.
        _real_dir = _builtins.dir
        _ns_ref = ns
        _sentinel = object()

        class _Dir:
            """dir() replacement that includes namespace globals."""

            @staticmethod
            def __call__(obj=_sentinel, /):
                if obj is not _sentinel:  # called with an arg
                    return _real_dir(obj)
                # Merge caller's locals with namespace globals
                caller_locals = sys._getframe(1).f_locals
                local_names = set(caller_locals.keys())
                ns_names = {k for k in _ns_ref if not k.startswith("__")}
                return sorted(local_names | ns_names)

            def __repr__(self):
                return repr(_real_dir)

        if "dir" not in ns:
            ns["dir"] = _Dir()
            injected["dir"] = ns["dir"]

        error = None
        result_locals: dict[str, Any] = {}
        budget = self.policy.timeout if timeout is None else timeout
        exit_code = None
        with lost_writes.collecting() as lost, ExitStack() as stack:
            self._enter_sandbox_context(
                stack,
                lost=lost,
                print_fn=ns["print"],
                stderr_buf=stderr_buf,
                stdout_buf=stdout_buf,
                gates=gates,
            )
            try:
                # Restoring an import runs module code, including sys.exit().
                self._resolve_module_refs(ns, gates)
                exec(code, ns)  # noqa: S102
                coro = ns["__st_aexec__"]()
                result_locals = await _within_timeout(
                    coro, budget, gates["__st_host_clock__"]
                )
                if result_locals is None:
                    result_locals = {}
            except asyncio.TimeoutError:
                error = StTimeout(f"Execution exceeded {budget}s timeout")
            except _ScriptExit as e:
                exit_code = e.args[0]
                result_locals = ns.get("__st_local_capture__", {})
            except BaseException as e:
                if isinstance(e, KeyboardInterrupt):
                    raise  # Real Ctrl-C from host
                error = strip_internal_frames(e)
                result_locals = ns.get("__st_local_capture__", {})
        error = lost_writes.settle(error, lost.close(), stderr_buf)

        # The body ran inside a function, so what it defined is local
        # there: put it in the module, as an exec would have it, for
        # whatever finds a class by its home.
        ns.update((k, v) for k, v in result_locals.items() if not k.startswith("__st_"))
        gates["__st_in_exec__"][0] = False

        try:
            return self._build_result(
                ns,
                injected,
                gates,
                stdout_buf,
                stderr_buf,
                prints_list,
                filename,
                error,
                exit_code=exit_code,
                extra_locals=result_locals,
                keep=keep,
                home=home,
                renderer=renderer,
            )
        finally:
            # The code's frames have this one as their f_back, and the
            # error's traceback holds those frames: a local here naming the
            # error, the namespace or the output would make a cycle only
            # the cyclic GC frees, keeping what the code built alive until
            # it runs.
            del ns, injected, gates, stdout_buf, stderr_buf, prints_list, error
            del renderer
            del result_locals
