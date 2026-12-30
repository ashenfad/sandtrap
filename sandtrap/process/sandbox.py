"""ProcessSandbox — subprocess-backed sandbox with kernel-level isolation."""

from __future__ import annotations

import asyncio
import dataclasses
import errno
import math
import multiprocessing
import os
import shutil
import signal
import sys
import tempfile
import threading
import time
import traceback
import warnings
import weakref
from collections.abc import Callable, Collection, Mapping
from multiprocessing.reduction import ForkingPickler
from types import ModuleType
from typing import Any, Literal

from ..errors import StCancelled, StDeadline, StForkUnsafe, StPolicyNotPortable
from ..policy import Policy
from ..prints import PrintRendering
from ..sandbox import (
    ExecResult,
    IsolationStatus,
    IsolationUnavailable,
    _validate_deadline,
    _validate_echo,
    _validate_grace,
    _validate_keep,
    _validate_mode,
    _validate_modules,
    _validate_render_prints,
    _validate_timeout,
)
from .protocol import (
    ExecMsg,
    HostTimeMsg,
    ReadyMsg,
    ResultMsg,
    RpcCallMsg,
    RpcReturnMsg,
    ShutdownMsg,
    WorkerErrorMsg,
    partition_namespace,
)
from .spool import SpooledNamespace, discard_spooled
from .tree import DrainResult, Tree, require_supervision, tree_entry

# Type alias for RPC handler callables registered with the sandbox.
# A handler receives (method_name, args, kwargs) and returns the
# call's result (or raises an exception that gets shipped back to
# the worker and re-raised in the proxy's call site).
RpcHandler = Callable[[str, tuple, dict], Any]

# Timeout (seconds) waiting for worker to become ready
_READY_TIMEOUT = 30.0

# How long past its timeout an execution's worker is waited for before it
# is killed as unresponsive (stuck serializing its result, say).
_UNRESPONSIVE_GRACE = 5.0

# How long past ``tree_grace`` a killed execution waits for its supervisor
# to confirm the worker's tree is gone: the supervisor needs a round or two
# after the SIGKILL, and a report.
_TREE_SETTLE = 1.0

# Parent-side control connections owned by live Sandtrap workers. A later
# fork inherits these endpoints, so each new child must close its copies or
# it can suppress EOF for an earlier worker after the embedding process exits.
_PARENT_CONNECTIONS: weakref.WeakSet[Any] = weakref.WeakSet()


# Signals a process raises by crashing inside native code. Fork-hostile
# C-library state (allocator thread heaps, Objective-C runtime checks)
# manifests as one of these. A clean nonzero exit means Python-level
# setup failed instead, and SIGKILL means something outside killed it.
_CRASH_SIGNALS = frozenset(
    getattr(signal, name)
    for name in ("SIGSEGV", "SIGBUS", "SIGABRT", "SIGILL", "SIGFPE", "SIGTRAP")
    if hasattr(signal, name)
)


def _exit_signal(process: Any) -> int | None:
    """The signal that killed the worker, or None if it exited normally."""
    if process is None:
        return None
    process.join(timeout=1.0)
    exitcode = process.exitcode
    return -exitcode if exitcode is not None and exitcode < 0 else None


def _describe_exit(process: Any) -> str:
    """Human-readable cause of death for a worker that never became ready."""
    if process is None:
        return "the worker exited before signalling ready"

    process.join(timeout=1.0)
    exitcode = process.exitcode
    if exitcode is None:
        return "the worker stopped responding before signalling ready"
    if exitcode < 0:
        try:
            name = signal.Signals(-exitcode).name
        except ValueError:
            name = f"signal {-exitcode}"
        return f"the worker was killed by {name}"
    return f"the worker exited with status {exitcode}"


def _native_crash_error(process: Any, start_method: str) -> RuntimeError:
    """A worker that crashed in native code without inheriting our memory.

    Same signature as the fork-hostility case, opposite cause: this worker
    started from a fresh interpreter, so none of this process's threads,
    locks, or allocator state reached it. Offering the fork advice here would
    send someone to fix a process they aren't forking.
    """
    return RuntimeError(
        f"Worker process died during initialisation -- {_describe_exit(process)}. "
        f"This worker was created with start_method={start_method!r}, so it "
        "inherited nothing from this process: fork hostility is not the cause, "
        "and constructing the sandbox earlier will not help.\n"
        "\n"
        "A crash this early is the worker's own setup -- most often a granted "
        "module whose import crashes in a fresh interpreter. The worker's "
        "traceback goes to its stderr, which is where the cause will be."
    )


#: The errnos that mean "this primitive does not exist here", as opposed
#: to "it exists and failed this time". Only these turn a worker-startup
#: failure into ``IsolationUnavailable``: a platform that lacks the
#: primitive will lack it on every retry, whereas a full descriptor
#: table or an out-of-memory condition is a passing state on a platform
#: that isolates fine. Converting those too would hand a caller that
#: falls back to ``isolation="none"`` on this exception a reason to drop
#: the process boundary over a transient error.
_UNSUPPORTED_ERRNOS = frozenset({errno.ENOTSUP, errno.EOPNOTSUPP, errno.ENOSYS})


def _refuses_workers(exc: BaseException) -> bool:
    """Whether ``exc`` says the OS has no such primitive at all."""
    return isinstance(exc, OSError) and exc.errno in _UNSUPPORTED_ERRNOS


def _no_process_isolation(what: str, exc: OSError) -> IsolationUnavailable:
    """Report a platform whose OS refuses to give us a worker at all.

    ``multiprocessing`` imports everywhere, but on some platforms its
    primitives are stubs that raise as soon as they are used: under
    emscripten/Pyodide ``multiprocessing.Pipe()`` reaches
    ``socket.socketpair()`` and gets ``OSError: [Errno 138] Not
    supported``. That is the same answer as a kernel mechanism the
    platform can't provide -- the isolation asked for is not available
    here -- so it is reported the same way, and the raw ``OSError``
    stays attached as the cause. Only an errno in
    ``_UNSUPPORTED_ERRNOS`` gets here; any other ``OSError`` keeps its
    own meaning and propagates unchanged.
    """
    return IsolationUnavailable(
        f"process isolation is unavailable on this platform "
        f"(sys.platform={sys.platform!r}): could not {what} -- {exc!r}. "
        "Some platforms ship a multiprocessing module that raises as soon "
        "as it is used (emscripten/Pyodide is the known case). Use "
        'isolation="none" to run in-process, or run on a platform with '
        "working multiprocessing."
    )


def _init_death_error(process: Any, start_method: str = "fork") -> BaseException:
    """Classify a worker that died before signalling ready.

    Only a crash inside native code indicates fork hostility, and only when
    the worker was actually forked from this process. A clean nonzero exit
    means Python-level setup raised without reporting, and any other signal
    means something external killed the worker -- each deserves its own
    message rather than allocator advice.
    """
    sig = _exit_signal(process)
    if sig is not None and sig in _CRASH_SIGNALS:
        if start_method == "fork":
            return _fork_unsafe_error(process)
        return _native_crash_error(process, start_method)

    detail = ""
    if sig == getattr(signal, "SIGKILL", None):
        detail = (
            " A SIGKILL usually means something outside the process killed it "
            "-- an out-of-memory killer or a supervisor."
        )
    else:
        detail = (
            " The worker's own traceback goes to its stderr, which is where "
            "the cause will be."
        )

    return RuntimeError(
        f"Worker process died during initialisation -- "
        f"{_describe_exit(process)}.{detail}"
    )


def _fork_unsafe_error(process: Any) -> StForkUnsafe:
    """Build the explanatory error for a forked worker that crashed during init.

    Respawning cannot help: the next worker forks the same host process,
    which is still hostile. Only reached under ``start_method="fork"`` now
    that it is opt-in, so the first remedy offered is simply to stop asking
    for it.
    """
    threads = threading.active_count()
    thread_note = (
        f" The host process has {threads} threads running, which is the usual "
        "cause: forking a multi-threaded process leaves C-library state "
        "(allocators, thread registries) broken in the child."
        if threads > 1
        else " The host process appears single-threaded, so suspect "
        "fork-hostile C-extension state rather than threads."
    )

    return StForkUnsafe(
        f"Worker process died during initialisation -- {_describe_exit(process)}."
        f"{thread_note}\n"
        "\n"
        "Respawning will not clear this: each attempt re-forks the same host "
        "process. Fixes, in order of preference:\n"
        '  1. Drop start_method="fork". The default does not fork this '
        "process, so it cannot inherit its threads or C-library state.\n"
        "  2. Construct the sandbox earlier, before the host grows threads.\n"
        "  3. If pyarrow or pandas is loaded, set "
        'os.environ["ARROW_DEFAULT_MEMORY_POOL"] = "system" before the first '
        "import -- its default allocator does not survive fork.\n"
        '  4. Use isolation="none" if a process boundary is not required.\n'
        "\n"
        'See docs/process.md ("How workers are created") for the full list.'
    )


def default_start_method() -> str:
    """How workers are created unless the caller says otherwise.

    ``forkserver`` where it exists: a broker started once from a fresh
    interpreter forks each worker, so no worker inherits the embedding
    process's threads and none of its locks can arrive already held. With the
    preload derived from the policy that costs ~0.7ms per worker against a
    plain fork, which is why this is the default rather than an opt-in.

    ``spawn`` where forkserver is absent, and ``fork`` only if neither exists
    — a position no supported platform is actually in, kept so this can never
    return something unusable. Note that process isolation is POSIX-only for
    reasons unrelated to the start method (cancellation uses ``SIGUSR1``), so
    the non-forkserver branches are defensive rather than exercised.
    """
    available = multiprocessing.get_all_start_methods()
    for candidate in ("forkserver", "spawn", "fork"):
        if candidate in available:
            return candidate
    return "fork"


def _require_portable_policy(policy: Any, start_method: str) -> None:
    """Raise unless *policy* can reach a worker created by *start_method*.

    Reports every problem at once. ``pickle`` surfaces one at a time, from
    inside the serializer, so fixing a policy that way is a loop of rerun,
    read, fix — for something wholly knowable up front.
    """
    check = getattr(policy, "check_picklable", None)
    if check is None:
        return
    problems = check()
    if not problems:
        return

    listed = "\n".join(f"  - {problem}" for problem in problems)
    raise StPolicyNotPortable(
        f"This policy cannot be sent to a start_method={start_method!r} "
        f"worker, which does not inherit this process's memory.\n\n{listed}\n\n"
        'Use start_method="fork" to keep inheriting memory (and its '
        "constraint: forking a multi-threaded host can deadlock the worker), "
        "or adjust the registrations above. See docs/process.md.",
        tuple(problems),
    )


def _forkserver_preload_names(policy: Any, include_grants: bool = False) -> list[str]:
    """Importable module names a forkserver broker should preload.

    Always ``sandtrap`` itself, which we control and which is import-inert.
    That alone takes a worker from ~42ms to ~16ms.

    Granted modules are opt-in, because **preloading runs their import-time
    code in the broker**. A module that starts a background thread on import
    leaves the broker multi-threaded, and every worker forked from it can then
    inherit a lock held by that thread — recreating precisely the permanent
    hang this default exists to prevent. Grants belong to the embedder, so
    only the embedder can say whether that is true of theirs; sandtrap will
    not assume it.

    With grants included a worker costs ~5.3ms against ~4.8ms for a plain
    fork; without, ~16ms. The difference is not worth reintroducing the
    failure silently.

    Names come from each module's real ``__name__`` rather than its
    registration name — they can differ, and only the former is importable.
    """
    names = {"sandtrap"}
    if include_grants:
        for reg in getattr(policy, "modules", {}).values():
            obj = getattr(reg, "obj", None)
            if isinstance(obj, ModuleType):
                name = getattr(obj, "__name__", None)
                if name:
                    names.add(name)
    return sorted(names)


# What the broker THIS process started actually loaded: (owner pid, broker
# pid, module names). Neither of multiprocessing's own signals can answer
# "will my modules be in the broker my worker forks from?":
#
# - ``_preload_modules`` is what was *requested*, and it keeps growing as
#   later sandboxes ask for more. It diverges from what a running broker
#   imported the moment anyone asks for something new.
# - ``_forkserver_pid`` alone can't tell a broker we started from one
#   inherited through fork, and a pre-fork child's inherited pid is stale —
#   its first worker start replaces it with a broker that DOES honour the
#   current list (see ``_reset_inherited_forkserver``).
#
# Both are inherited across fork, so both lie in a forked child. Only a
# record written when a broker of ours starts can answer, and stamping the
# owner pid is what stops a child reading its parent's record as its own.
_BROKER_PRELOAD: "tuple[int, int, frozenset[str]] | None" = None


def _active_broker_preload() -> "frozenset[str] | None":
    """Modules the live broker loaded, or ``None`` when this process has no
    broker it can vouch for — never started one, inherited someone else's, or
    had it replaced since."""
    record = _BROKER_PRELOAD
    if record is None:
        return None
    owner, broker_pid, names = record
    if owner != os.getpid():
        return None  # inherited through fork; the parent's broker, not ours
    from multiprocessing import forkserver as _forkserver_module

    live = getattr(_forkserver_module._forkserver, "_forkserver_pid", None)
    if live != broker_pid:
        return None  # replaced or stopped; we know nothing about the new one
    return names


def _record_broker_preload() -> None:
    """Note what the broker loaded, once it exists. Called after a worker
    starts, which is the first moment the broker's pid is knowable.

    Records the preload list as it stands right after the broker came up —
    for a broker we just started that is exactly what it imported. A broker
    someone else started in this process before our first worker is recorded
    from the same list, which can over-count if they mutated it in between;
    the cost of that is a missed warning, never a false one.
    """
    global _BROKER_PRELOAD
    from multiprocessing import forkserver as _forkserver_module

    server = getattr(_forkserver_module, "_forkserver", None)
    pid = getattr(server, "_forkserver_pid", None)
    if pid is None:
        return
    me = os.getpid()
    if _BROKER_PRELOAD is not None and _BROKER_PRELOAD[:2] == (me, pid):
        return  # already recorded; a running broker's contents never change
    _BROKER_PRELOAD = (me, pid, frozenset(getattr(server, "_preload_modules", ())))


def _apply_forkserver_preload(names: list[str]) -> None:
    """Union *names* into multiprocessing's forkserver preload list.

    The list is process-global and read **once**, when the broker starts, so
    the first worker started in this process fixes the set — a later sandbox
    with different grants re-imports its own modules in the child instead
    (correct, just not free).

    Additive on purpose: never drop an embedder's own preload, and never let
    one sandbox shrink another's.

    Asking for something the running broker doesn't have warns. The entries
    still go on the module-level list, so a broker started later honours them
    — but no worker of the CURRENT one does. Without the warning that reads as
    ``preload_grants=True`` silently doing nothing, which is exactly how it
    presents: the flag is accepted, and worker start stays slow.

    The test is what the broker LOADED (see ``_active_broker_preload``), not
    whether this call grows the requested list. Those differ: the first
    unserved request grows the list, so a second sandbox asking for the same
    module would find it already there and say nothing, while being equally
    unserved. And a process with no broker of its own — including a pre-fork
    child whose inherited pid is about to be replaced by a broker that will
    honour these names — has nothing to warn about.
    """
    from multiprocessing import forkserver as _forkserver_module

    try:
        existing = set(_forkserver_module._forkserver._preload_modules)
    except Exception:
        existing = {"__main__"}  # multiprocessing's own default
    loaded = _active_broker_preload()
    if loaded is not None and (missing := sorted(set(names) - loaded)):
        warnings.warn(
            "the forkserver broker is already running, so it will not preload "
            f"{missing!r} — those modules will be imported in each worker "
            "instead. multiprocessing reads the preload list once, at broker "
            "start, so the first sandbox to start a worker in this process "
            "fixes it. Build sandboxes that need a preload first, or give "
            "them all the same preload_grants value.",
            RuntimeWarning,
            stacklevel=3,
        )
    merged = existing | set(names)
    if merged != existing:
        multiprocessing.set_forkserver_preload(sorted(merged))


def _reset_inherited_forkserver() -> None:
    """Drop forkserver state that belongs to a process we were forked from.

    multiprocessing keeps the broker's pid in a module-level singleton and
    registers no after-fork hook, so a forked child inherits a pid that is not
    its child and ``ensure_running()`` raises ``ChildProcessError``. The
    pre-fork server model — gunicorn, ``uvicorn --workers N`` — hits this
    whenever a broker was started before the supervisor forked.

    Deliberately not ``ForkServer._stop()``: that ``waitpid()``s a process we
    are not the parent of, and ``unlink()``s the *other* process's socket.
    Only our own inherited copies are released here. The lock is replaced
    rather than acquired — if the fork interrupted a broker operation we would
    have inherited it already held, with no thread left to release it.
    """
    global _BROKER_PRELOAD
    from multiprocessing import forkserver as _forkserver_module

    server = getattr(_forkserver_module, "_forkserver", None)
    if server is None:
        return

    # Whatever we knew described the other process's broker. The next worker
    # start raises a broker of our own and re-records it.
    _BROKER_PRELOAD = None

    alive_fd = getattr(server, "_forkserver_alive_fd", None)
    if alive_fd is not None:
        try:
            os.close(alive_fd)  # our copy; the real parent keeps its own
        except OSError:
            pass

    server._forkserver_alive_fd = None
    server._forkserver_pid = None
    server._forkserver_address = None
    server._lock = threading.RLock()


def _is_isolated_fs(filesystem: Any) -> bool:
    try:
        from monkeyfs import IsolatedFS
    except ImportError:
        return False
    return isinstance(filesystem, IsolatedFS)


def _refuse_spool_inside_root(spool: Any, root: Any) -> None:
    """Raise ``ValueError`` when the spool directory would be created in
    sight of the sandboxed code: at or under its filesystem root.

    The parent unpickles the spool's files, so code that could reach them
    through its own filesystem could replace an unread one and run code in
    the parent when it is read.
    """
    base = os.path.realpath(tempfile.gettempdir() if spool is True else spool)
    root = os.path.realpath(root)
    if os.path.commonpath([root, base]) == root:
        where = "the system temporary directory" if spool is True else "spool"
        raise ValueError(
            f"{where} ({base}) is inside the sandbox's filesystem root ({root}), "
            "so sandboxed code could replace a spooled result before the host "
            "reads it: pass spool= a directory outside the root"
        )


def _open_file_descriptors() -> tuple[int, ...]:
    """Snapshot descriptors that predate the worker's private plumbing.

    ``fork`` copies descriptors even when they are marked close-on-exec.
    Capture the ambient set *before* creating the worker Pipe/Process so
    the child can discard host capabilities without touching the control
    channel or multiprocessing's bootstrap descriptors.
    """
    from monkeyfs import suspend

    with suspend():
        for fd_dir in ("/proc/self/fd", "/dev/fd"):
            try:
                names = os.listdir(fd_dir)
            except OSError:
                continue

            open_fds: list[int] = []
            for name in names:
                try:
                    fd = int(name)
                except ValueError:
                    continue
                if fd <= 2:
                    continue
                try:
                    os.fstat(fd)
                except OSError:
                    # Directory enumeration may briefly expose the descriptor
                    # used to enumerate the directory itself.
                    continue
                open_fds.append(fd)
            return tuple(open_fds)

    # Supported process-isolation platforms expose one of the descriptor
    # directories above. Fail closed elsewhere: silently returning an empty
    # set would recreate the leak on a new platform.
    raise RuntimeError("Cannot enumerate open file descriptors for forked worker")


def _neutralize_inherited_fds(fds: tuple[int, ...]) -> None:
    """Release inherited host resources without leaving stale fd numbers.

    The fork also copied Python file/socket objects that still remember their
    descriptor numbers. Merely closing the raw descriptors would let those
    stale wrappers later close unrelated descriptors after number reuse.
    Replacing each ambient descriptor with ``/dev/null`` releases the host
    capability while keeping its number safely occupied for the wrapper's
    lifetime.
    """
    if not fds:
        return

    from monkeyfs import suspend

    with suspend():
        devnull = os.open(os.devnull, os.O_RDWR)
        try:
            for fd in fds:
                if fd == devnull:
                    continue
                try:
                    os.dup2(devnull, fd, inheritable=False)
                except OSError:
                    # An at-fork hook may already have closed the descriptor.
                    continue
        finally:
            if devnull not in fds:
                os.close(devnull)


class _Call:
    """One execution, as :meth:`ProcessSandbox.cancel` reaches it.

    A cancel with a grace kills the worker the execution was sent to, if it
    is still running then. The lock keeps that to this execution: once
    :meth:`end` has returned nothing here signals the worker, which may be
    running the next one by then, or have been reaped.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._process: Any = None
        self._cancelled = False
        self._ended = False
        self._kill_at: float | None = None
        self._timer: threading.Timer | None = None
        self.grace = 0.0
        self.killed = False

    def sent_to(self, process: Any) -> bool:
        """Name the worker about to be given the execution: ``False``, and
        nothing to send, if it was cancelled while that worker started."""
        with self._lock:
            self._process = process
            return not self._cancelled

    def cancel(self, grace: float | None) -> None:
        """Note a cancel, and with a ``grace`` have the worker killed that
        many seconds from now. The earliest such time asked for stands."""
        with self._lock:
            if self._ended:
                return
            self._cancelled = True
            if grace is None:
                return
            kill_at = time.monotonic() + grace
            if self._kill_at is not None and self._kill_at <= kill_at:
                return
            self._kill_at, self.grace = kill_at, grace
            if self._timer is not None:
                self._timer.cancel()
            self._timer = threading.Timer(grace, self._kill)
            self._timer.name = "sandtrap-cancel"
            self._timer.daemon = True
            self._timer.start()

    def _kill(self) -> None:
        with self._lock:
            if self._process is None or self._ended or self.killed:
                return
            self.killed = True
            self._process.kill()

    def end(self) -> bool:
        """The execution is over: whether a cancel killed its worker."""
        with self._lock:
            self._ended = True
            if self._timer is not None:
                self._timer.cancel()
            return self.killed

    def error(self) -> StCancelled:
        return StCancelled(
            "Execution cancelled; it was still running "
            f"{self.grace:g}s later, so its worker was killed"
        )


class _ReceiveWatchdog:
    """Ends an execution's receive that is still blocked at its deadline.

    A receive from the worker can block past any limit the waiting loop
    checks: a frame that has started to arrive is read to its end. At the
    deadline this kills the worker the execution was sent to, whose end of
    the pipe then closes, so the receive ends with ``EOFError``.

    One thread serves every receive of an execution. It acts only while a
    receive is under way, so the worker is never killed during an RPC
    handler, which runs between receives; and :meth:`begin` refuses to
    start a receive at or past the deadline, so none goes unwatched.
    :meth:`close` stops the thread and waits for it.
    """

    def __init__(self, process: Any, stop_at: float) -> None:
        self._process = process
        self._stop_at = stop_at
        self._cond = threading.Condition()
        self._receiving = False
        self._closed = False
        self._thread = threading.Thread(
            target=self._run, name="sandtrap-deadline", daemon=True
        )
        self._thread.start()

    def begin(self) -> bool:
        """Mark a receive as started: ``False``, and nothing marked, at or
        past the deadline."""
        with self._cond:
            if time.monotonic() >= self._stop_at:
                return False
            self._receiving = True
            return True

    def end(self) -> None:
        with self._cond:
            self._receiving = False

    def close(self) -> None:
        """Stop the thread and wait for it, so a kill it began has been
        sent. Closing again does nothing more."""
        with self._cond:
            self._closed = True
            self._cond.notify()
        self._thread.join()

    def _run(self) -> None:
        with self._cond:
            while not self._closed:
                remaining = self._stop_at - time.monotonic()
                if remaining <= 0:
                    break
                self._cond.wait(remaining)
            kill = self._receiving and not self._closed
        if kill and self._process is not None:
            self._process.kill()


class ProcessSandbox:
    """Subprocess-backed Python sandbox.

    Provides the same ``exec()``/``aexec()``/``cancel()`` interface as
    :class:`~sandtrap.Sandbox`, but runs sandboxed code in an isolated
    child process with optional kernel-level restrictions (seccomp,
    Landlock, Seatbelt).

    The worker process is forked when entering the context manager.  If the
    worker dies (crash, OOM, seccomp kill), the crashing ``exec()`` returns
    an ``ExecResult`` carrying the error and the next ``exec()`` spawns a
    fresh worker transparently — a crash costs the crashing execution (and
    its accumulated worker state), not the sandbox::

        with ProcessSandbox(policy) as sb:
            result = sb.exec("1 + 1")   # OK
            result = sb.exec(crashy)    # result.error: worker died
            result = sb.exec("2 + 2")   # OK again — fresh worker

    **Threading:** The worker is forked by default. Enter the context manager
    before starting threads or async tasks — forking a multithreaded process
    can leave the child holding a lock no surviving thread will release, and
    such a child hangs rather than crashing.

    **File descriptors:** Fork inheritance is preserved by default for
    compatibility with policy registrations that use live resources. Pass
    ``close_fds=True`` to neutralize ambient host descriptors in the child;
    registrations needing live host resources must then bridge them through
    RPC instead. Under a non-fork ``start_method`` the flag is a no-op: the
    child inherits no descriptors to begin with, so what it asks for already
    holds.

    Parameters
    ----------
    policy:
        A :class:`~sandtrap.Policy` instance.  Serialized to the worker
        under the default ``start_method`` (module grants cross by name and
        are re-imported there); inherited through memory under
        ``start_method="fork"``.
    filesystem:
        A ``monkeyfs.FileSystem`` implementation (e.g., ``IsolatedFS``,
        ``VirtualFS``).  When an ``IsolatedFS`` is provided, kernel-level
        filesystem restriction locks access to its root directory.
        Any other filesystem is bridged over the RPC channel (the
        worker sees a ``RemoteFS``), so worker writes land in THIS
        process's instance — an in-memory fs stays the single source
        of truth. Optional — when ``None``, sandboxed code has no
        file I/O.
    mode:
        ``"raw"``, the default and the only accepted value.  Same as
        :class:`Sandbox`.
    isolation:
        ``"auto"`` applies platform-appropriate kernel sandboxing;
        ``"none"`` skips it.
    start_method:
        How the worker process is created. ``None`` (default) picks the
        safest available — ``"forkserver"`` on POSIX, ``"spawn"`` elsewhere.

        ``"forkserver"`` starts a broker once, from a fresh interpreter, and
        forks each worker from it. Because the broker never grows threads, no
        worker can inherit a lock this process holds — which is what makes a
        forked worker of a multi-threaded host hang.

        The broker preloads ``sandtrap`` itself but **not your grants**, so a
        worker re-imports every granted module. That is what the safety is
        bought with, and it is not free: ~18ms per worker for a stdlib policy,
        but ~235ms and ~113MB resident once a heavyweight stack (pandas, numpy,
        plotly) is granted. ``preload_grants=True`` trades it back — see below.

        ``"fork"`` inherits this process's memory, so the policy needs no
        serialization — the escape hatch for policies that can't cross, at the
        cost of the deadlock hazard above.

        A non-fork worker requires the policy to be serializable (checked at
        construction; see :meth:`Policy.check_picklable`) and the embedding
        program's entry point to be **import-safe** — the child re-imports
        ``__main__``, so module-level work there must sit behind
        ``if __name__ == "__main__":``, and a host started as ``python -c`` or
        from a REPL has no importable ``__main__`` at all. Servers are
        unaffected: an ASGI app is imported, not executed as ``__main__``.
    preload_grants:
        Import the policy's granted modules into the forkserver broker, so
        workers inherit them instead of importing their own copies. Off by
        default. Ignored unless ``start_method="forkserver"``.

        It is a large win where it applies — measured on a
        pandas/numpy/plotly/matplotlib policy, a worker goes from ~235ms and
        ~113MB to ~14ms and ~29MB, since the shared pages are paid for once in
        the broker rather than per worker.

        It is off by default because preloading runs your grants'
        **import-time code in the broker**. A module that starts a background
        thread on import leaves the broker multi-threaded, and a worker forked
        from it can then inherit a lock held by that thread — recreating
        precisely the permanent hang the default start method exists to
        prevent. (The pyarrow allocator note in ``docs/process.md`` applies to
        this configuration too.) Your grants are yours, so only you can say
        whether that is true of them; turn this on when you know they start no
        threads on import.

        **Process-global, first-use-wins.** multiprocessing reads the preload
        list once, when the broker starts, so whichever sandbox starts the
        first worker in this process fixes it. Asking for preload after that
        emits a :class:`RuntimeWarning` and is otherwise a no-op — later
        sandboxes still work, their modules are simply imported per worker.
        Set it on the first sandbox you build, or build them all with the same
        value.
    allow_degraded:
        When ``isolation="auto"`` and the platform can't apply the
        requested kernel mechanisms, ``False`` (default) raises
        :class:`~sandtrap.IsolationUnavailable` when the worker starts;
        ``True`` proceeds with a :class:`RuntimeWarning` and reports the
        shortfall on ``ExecResult.isolation``.  Ignored for
        ``isolation="none"`` (a bare process boundary requests no kernel
        restrictions, so there's nothing to fall short of).
    on_worker_start:
        Called with this sandbox each time a worker starts: the first, and
        every replacement after a crash, a kill or a shutdown and re-entry.
        It runs in this process once the worker has reported ready and its
        isolation has been checked, and before any other execution reaches
        that worker, so what it does through :meth:`exec` is in place for
        every execution the worker serves. ``exec(..., timeout=...)`` gives
        it a budget of its own. :attr:`generation` says which worker it is
        preparing.

        If it raises, the worker is killed and the exception propagates from
        whatever started the worker: entering the context, or the
        :meth:`exec` that replaced a dead one. The next execution starts a
        fresh worker and calls it again. A worker that dies while the hook
        runs is not replaced inside it; the hook's executions report the
        death, and the start fails.
    supervise_tree:
        Account for every process a worker starts (Linux only; elsewhere
        :class:`~sandtrap.IsolationUnavailable` at construction). Each
        worker runs under a supervisor of its own, forked from the same
        broker, which adopts whatever the worker leaves behind. When the
        worker exits, for any reason, the supervisor ends the rest of its
        tree: ``SIGTERM``, then ``SIGKILL`` after ``tree_grace``.
        :meth:`drain` stops the sandbox for good and confirms that every
        worker's tree is gone.
    tree_grace:
        Seconds a process a worker left behind has between ``SIGTERM`` and
        ``SIGKILL``. Only with ``supervise_tree``.
    """

    def __init__(
        self,
        policy: Policy,
        *,
        filesystem: Any | None = None,
        mode: Literal["raw"] = "raw",
        isolation: Literal["auto", "none"] = "auto",
        snapshot_prints: bool = False,
        rpc_handlers: Mapping[str, RpcHandler] | None = None,
        allow_degraded: bool = False,
        echo: Literal["none", "last", "all"] = "none",
        close_fds: bool = False,
        start_method: Literal["fork", "spawn", "forkserver"] | None = None,
        preload_grants: bool = False,
        spool: bool | str | os.PathLike[str] = False,
        render_prints: PrintRendering | None = None,
        on_worker_start: Callable[[ProcessSandbox], None] | None = None,
        supervise_tree: bool = False,
        tree_grace: float = 1.0,
    ) -> None:
        _validate_mode(mode)
        if isinstance(tree_grace, bool) or not isinstance(tree_grace, (int, float)):
            raise TypeError(
                "tree_grace must be a number of seconds, not "
                f"{type(tree_grace).__name__}"
            )
        if not math.isfinite(tree_grace) or tree_grace < 0:
            raise ValueError(
                f"tree_grace must be non-negative and finite, got {tree_grace!r}"
            )
        if supervise_tree:
            require_supervision()
        if on_worker_start is not None and not callable(on_worker_start):
            raise TypeError(
                "on_worker_start must be callable, not "
                f"{type(on_worker_start).__name__}"
            )
        _validate_render_prints(render_prints)
        # None means "whatever is safest here" — forkserver on POSIX. Validate
        # rather than defer: an unavailable method is a construction mistake,
        # and discovering it inside a worker start would report as a worker
        # failure, which is a much worse place to learn it.
        if start_method is None:
            start_method = default_start_method()
        available = multiprocessing.get_all_start_methods()
        if start_method not in available:
            raise ValueError(
                f"start_method={start_method!r} is not available on this "
                f"platform (has: {', '.join(sorted(available))})"
            )
        self._start_method = start_method
        self._preload_grants = preload_grants
        if start_method != "fork":
            # Fail here rather than at worker start. A policy that can't be
            # serialized is a configuration mistake, and this is the only place
            # the embedder can act on it — by first exec it is a worker failure
            # with pickle's first error and no idea which grant caused it.
            _require_portable_policy(policy, start_method)
        self._policy = policy
        self._filesystem = filesystem
        self._mode = mode
        self._isolation = isolation
        self._allow_degraded = allow_degraded
        self._isolation_status: IsolationStatus | None = None
        self._snapshot_prints = snapshot_prints
        self._render_prints = render_prints
        # Validate here too — an invalid value would otherwise surface
        # inside the forked worker as a wrapped "Worker failed to
        # initialise" RuntimeError at first exec, instead of a clean
        # ValueError at construction in the host.
        _validate_echo(echo)
        self._echo = echo
        self._close_fds = close_fds
        self._rpc_handlers: dict[str, RpcHandler] = dict(rpc_handlers or {})
        if not isinstance(spool, (bool, str, os.PathLike)):
            raise TypeError(
                "spool must be True, False, or a directory to spool under, "
                f"not {type(spool).__name__}"
            )
        if spool and _is_isolated_fs(filesystem):
            _refuse_spool_inside_root(spool, filesystem.root)
        self._spool = spool
        self._spool_dir: str | None = None
        self._spool_finalizer: weakref.finalize | None = None

        # Bridge non-IsolatedFS filesystems over RPC. Fork inheritance
        # would hand the worker a divergent COPY of an in-memory fs
        # (writes silently lost); RPC keeps the parent's instance the
        # single source of truth. IsolatedFS stays fork-inherited —
        # parent and worker converge on the real directory, and kernel
        # lockdown needs the host root.
        self._worker_fs = filesystem
        if filesystem is not None and not _is_isolated_fs(filesystem):
            from ..fs.remote import FS_RPC_TARGET, RemoteFSMarker, fs_rpc_handler

            self._rpc_handlers.setdefault(FS_RPC_TARGET, fs_rpc_handler(filesystem))
            self._worker_fs = RemoteFSMarker()

        # The executions cancel() reaches: more than one only while a start
        # hook runs its own inside the execution that started the worker.
        self._calls: list[_Call] = []
        self._calls_lock = threading.Lock()
        # Under supervise_tree, a Tree standing in for the worker's process.
        self._process: multiprocessing.Process | Tree | None = None
        self._conn: multiprocessing.connection.Connection | None = None
        # An execution's wait and a shutdown from another thread may both
        # clean up after the same worker; one closes its connection.
        self._cleanup_lock = threading.Lock()
        self._started = False
        self._on_worker_start = on_worker_start
        self._generation = 0
        self._in_start_hook = False
        self._supervise_tree = supervise_tree
        self._tree_grace = float(tree_grace)
        # Every supervised worker's tree not yet confirmed gone, the current
        # one included, and what the confirmed ones came to.
        self._trees: list[Tree] = []
        self._confirmed = DrainResult("confirmed")
        self._drained = False

    # ------------------------------------------------------------------
    # Context manager
    # ------------------------------------------------------------------

    def __enter__(self) -> ProcessSandbox:
        self._refuse_if_drained()
        # Started first: the start hook executes on the worker it prepares.
        self._started = True
        try:
            self._ensure_worker()
        except BaseException:
            self._started = False
            raise
        return self

    def __exit__(self, *exc: Any) -> None:
        self.shutdown()

    # ------------------------------------------------------------------
    # Worker lifecycle
    # ------------------------------------------------------------------

    @property
    def generation(self) -> int:
        """How many workers this sandbox has started: ``0`` before the
        first, and one more for each that replaced it. A worker's
        ``on_worker_start`` call sees that worker's number."""
        return self._generation

    @property
    def worker_alive(self) -> bool:
        """Whether this sandbox has a worker that is still running: the
        next execution reaches it rather than starting a replacement."""
        return self._process is not None and self._process.is_alive()

    def _refuse_if_drained(self) -> None:
        if self._drained:
            raise RuntimeError(
                "This sandbox has been drained and starts no more workers; "
                "build a new one."
            )

    def _ensure_worker(self) -> None:
        """Spawn the worker process if not already running."""
        if self._process is not None and self._process.is_alive():
            return
        self._refuse_if_drained()
        if self._in_start_hook:
            # Replacing it here would call the hook again, inside itself.
            raise RuntimeError("Worker process died while on_worker_start ran")

        # Clean up dead worker if needed
        if self._process is not None:
            self._cleanup()
        self._fold_confirmed()

        # Two mechanisms below exist purely to undo fork inheritance, and both
        # are meaningless — descriptor neutralization is actively hazardous —
        # when the child inherits nothing. See docs/forkserver-design.md.
        forking = self._start_method == "fork"

        # Snapshot before creating any worker plumbing. The child neutralizes
        # exactly this ambient set while preserving the Pipe and
        # multiprocessing's own fork-bootstrap descriptors.
        #
        # Fork only: these are the PARENT's descriptor NUMBERS. A spawned child
        # builds its own, so the numbers name unrelated descriptors there —
        # neutralizing them could clobber its own control channel. Nothing is
        # inherited to close, so close_fds is satisfied by construction.
        inherited_fds = _open_file_descriptors() if self._close_fds and forking else ()
        try:
            parent_conn, child_conn = multiprocessing.Pipe(duplex=True)
        except OSError as exc:
            if not _refuses_workers(exc):
                raise
            raise _no_process_isolation("create the parent↔worker pipe", exc) from exc
        # Registered whatever the start method: a *later* fork still inherits
        # this endpoint and must close its copy, even if this worker didn't.
        _PARENT_CONNECTIONS.add(parent_conn)
        # Fork only: a spawned child would receive these PICKLED — duplicating
        # live parent endpoints into it rather than cleaning up copies it never
        # got.
        parent_connections = tuple(_PARENT_CONNECTIONS) if forking else ()

        # Fork lets the child inherit this process's memory, so the Policy
        # (with its live module/class references) arrives without pickling.
        # Non-fork methods send it instead — see Policy.__getstate__.
        if self._start_method == "forkserver":
            # Must be set before the broker starts; it is read once, there.
            _apply_forkserver_preload(
                _forkserver_preload_names(self._policy, self._preload_grants)
            )
        ctx = multiprocessing.get_context(self._start_method)
        worker_args = (
            child_conn,
            parent_connections,
            self._policy,
            self._worker_fs,
            self._mode,
            self._isolation,
            self._snapshot_prints,
            self._echo,
            inherited_fds,
            self._ensure_spool_dir(),
            self._render_prints,
        )
        report_recv = report_send = None
        if self._supervise_tree:
            report_recv, report_send = ctx.Pipe(duplex=False)
            # The supervisor forks the worker, so it must not hold what the
            # worker would import: unpickling a policy imports its grants,
            # whose import-time threads or native state the fork would
            # carry over. Under a non-fork start method that state crosses
            # as bytes, which only the worker unpickles; under fork nothing
            # is unpickled and this process's state is inherited anyway.
            # The channels cross as themselves, since passing their
            # descriptors is multiprocessing's to do.
            worker_state: Any = worker_args[2:]
            if self._start_method != "fork":
                worker_state = bytes(ForkingPickler.dumps(worker_state))
            process = ctx.Process(
                target=tree_entry,
                args=(
                    report_send,
                    self._tree_grace,
                    child_conn,
                    parent_connections,
                    inherited_fds,
                    worker_state,
                ),
                daemon=True,
            )
        else:
            process = ctx.Process(target=_worker_entry, args=worker_args, daemon=True)
        try:
            try:
                process.start()
            except ChildProcessError:
                # A broker pid inherited from a process we were forked from —
                # it isn't our child, so multiprocessing's waitpid check fails.
                # Drop the inherited state and let this process start its own.
                # Retried once: a second failure is a real problem, not stale
                # bookkeeping.
                _reset_inherited_forkserver()
                process.start()
        except BaseException as exc:
            _PARENT_CONNECTIONS.discard(parent_conn)
            parent_conn.close()
            child_conn.close()
            for end in (report_recv, report_send):
                if end is not None:
                    end.close()
            if _refuses_workers(exc):
                raise _no_process_isolation("start the worker process", exc) from exc
            raise
        if report_send is not None:
            report_send.close()  # only the supervisor writes reports
            tree = Tree(process, report_recv)
            self._trees.append(tree)
            self._process = tree
        else:
            self._process = process
        if self._start_method == "forkserver":
            # First moment the broker's pid exists. Note what it loaded, so a
            # later sandbox asking for more can be told it won't get it — the
            # requested list can't answer that (see _apply_forkserver_preload).
            _record_broker_preload()
        child_conn.close()  # Parent doesn't use the child end

        self._conn = parent_conn

        # Wait for ready
        if not self._conn.poll(_READY_TIMEOUT):
            self._kill()
            raise RuntimeError("Worker did not become ready within timeout")

        try:
            msg = self._conn.recv()
        except (EOFError, OSError):
            # Death before ReadyMsg is the fork-hostility signature: the
            # child never got far enough to report a policy problem, so it
            # died in interpreter/C-library setup. Read the exit status
            # before _kill() resets the process handle.
            error = _init_death_error(self._process, self._start_method)
            self._kill()
            raise error

        if isinstance(msg, WorkerErrorMsg):
            self._kill()
            raise RuntimeError(f"Worker failed to initialise:\n{msg.message}")
        if not isinstance(msg, ReadyMsg):
            self._kill()
            raise RuntimeError(f"Unexpected message from worker: {msg!r}")

        # Record what kernel isolation actually took effect, and fail
        # closed if the worker couldn't apply what was asked for. No
        # user code has run yet — the worker is idle at ReadyMsg — so
        # killing here is safe and keeps a degraded worker from ever
        # executing.
        #
        # When kernel isolation was requested (``self._isolation ==
        # "auto"``) a missing status is treated the same as a degraded
        # one: we can't *confirm* the restrictions applied, and
        # fail-closed means unconfirmed is a failure, not a pass. In
        # practice the worker always reports a status; this guards
        # against version skew (an older worker) or a future refactor
        # that drops the field.
        self._isolation_status = msg.isolation
        self._verify_isolation(msg.isolation)
        self._generation += 1
        if self._on_worker_start is not None:
            self._run_start_hook(self._on_worker_start)

    def _run_start_hook(self, hook: Callable[[ProcessSandbox], None]) -> None:
        """Call the start hook on the worker just started. A hook that
        raises, or returns with the worker dead, fails the start, and
        the worker goes with it."""
        self._in_start_hook = True
        try:
            hook(self)
            if self._process is None or not self._process.is_alive():
                raise RuntimeError("Worker process died while on_worker_start ran")
        except BaseException:
            self._kill()
            raise
        finally:
            self._in_start_hook = False

    def _verify_isolation(self, status: IsolationStatus | None) -> None:
        """Accept, warn about, or refuse the isolation the worker reported.

        Entirely parent-side and independent of how the worker was created —
        it reads a status and decides. Separated so that decision can be
        exercised directly: driving it through a real worker means forcing the
        worker to report degraded, which only fork's inherited memory makes
        patchable, and that is a property of the test rather than of the code.
        """
        if self._isolation != "auto" or not (status is None or status.degraded):
            return

        summary = (
            status.summary()
            if status is not None
            else "kernel isolation status missing from worker"
        )
        if not self._allow_degraded:
            self._kill()
            raise IsolationUnavailable(
                f"{summary}. Kernel isolation was requested but "
                "could not be fully applied (or confirmed) on this "
                "platform. Pass allow_degraded=True to proceed with "
                "reduced isolation, or run on a platform with the "
                "required support."
            )
        warnings.warn(
            f"{summary}. Proceeding with reduced isolation (allow_degraded=True).",
            RuntimeWarning,
            stacklevel=4,
        )

    def _kill(self) -> None:
        """Force-kill the worker process."""
        if self._process is not None and self._process.is_alive():
            self._process.kill()
            self._process.join(timeout=2.0)
        self._cleanup()

    def _cleanup(self, conn: Any = None) -> None:
        """Close connection and reset state. Given ``conn``, only while
        that is still the sandbox's connection: a shutdown from another
        thread may have cleaned up already, and a later worker's
        connection may have taken its place."""
        with self._cleanup_lock:
            if conn is not None and self._conn is not conn:
                return
            if self._conn is not None:
                try:
                    self._conn.close()
                except OSError:
                    pass
                _PARENT_CONNECTIONS.discard(self._conn)
                self._conn = None
            self._process = None

    def _ensure_spool_dir(self) -> str | None:
        """The directory this sandbox's results spool to, created on first
        use: ``None`` with spooling off. Mode 0700, and never under the
        sandbox's own filesystem, since the parent unpickles what is in
        it. A real path, as Seatbelt matches resolved paths."""
        if not self._spool or self._spool_dir is not None:
            return self._spool_dir
        base = None if self._spool is True else os.fspath(self._spool)
        self._spool_dir = os.path.realpath(
            tempfile.mkdtemp(prefix="sandtrap-spool-", dir=base)
        )
        self._spool_finalizer = weakref.finalize(
            self, shutil.rmtree, self._spool_dir, ignore_errors=True
        )
        return self._spool_dir

    def _remove_spool_dir(self) -> None:
        if self._spool_finalizer is not None:
            self._spool_finalizer()  # removes the directory, once
        self._spool_finalizer = None
        self._spool_dir = None

    def shutdown(self) -> None:
        """Shut down the worker process cleanly."""
        self._started = False  # exec() raises again until re-entered
        # Its own references: an execution another thread is waiting on
        # can end the worker meanwhile (its deadline, say) and clear the
        # sandbox's fields while this waits on it.
        conn, process = self._conn, self._process
        if conn is not None:
            try:
                conn.send(ShutdownMsg())
            except (OSError, BrokenPipeError):
                pass
        if process is not None:
            process.join(timeout=5.0)
            if process.is_alive():
                process.kill()
                process.join(timeout=2.0)
        self._cleanup()
        # Values never read go with it: their results say so if asked.
        self._remove_spool_dir()

    def drain(self, timeout: float = 10.0) -> DrainResult:
        """Stop this sandbox for good, and wait up to ``timeout`` seconds
        for confirmation that every process its workers started is gone.

        Needs ``supervise_tree=True``. The sandbox starts no worker after
        this: entering it or executing raises. A running worker is shut
        down as :meth:`shutdown` does (and killed if it doesn't go), then
        each worker's supervisor ends what that worker left behind and
        reports. ``timeout`` bounds the wait for those reports.

        The result covers every worker the sandbox started, including
        workers that crashed or were killed and replaced. ``"confirmed"``
        means all of them are gone along with everything they started.
        ``"timed_out"`` means some tree is still being ended: call
        ``drain()`` again to wait longer. ``"lost_contact"`` means some
        worker's supervisor died without confirming its tree, which no
        later call can recover; treat whatever ran this sandbox as no
        longer accountable. Processes this process started itself, an RPC
        handler's included, are not covered.
        """
        if not self._supervise_tree:
            raise RuntimeError(
                "drain() confirms the processes a supervised sandbox's "
                "workers started; construct the sandbox with supervise_tree=True"
            )
        if isinstance(timeout, bool) or not isinstance(timeout, (int, float)):
            raise TypeError(
                f"timeout must be a number of seconds, not {type(timeout).__name__}"
            )
        if not math.isfinite(timeout) or timeout < 0:
            raise ValueError(
                f"timeout must be non-negative and finite, got {timeout!r}"
            )
        deadline = time.monotonic() + timeout
        self._drained = True
        self.shutdown()
        for tree in self._trees:
            tree.wait_drained(max(deadline - time.monotonic(), 0.0))
        self._fold_confirmed()
        if any(tree.lost for tree in self._trees):
            status = "lost_contact"
        elif self._trees:
            status = "timed_out"
        else:
            status = "confirmed"
        return dataclasses.replace(self._confirmed, status=status)

    def _fold_confirmed(self) -> None:
        """Count the trees confirmed gone and stop tracking them."""
        remaining = []
        confirmed = self._confirmed
        for tree in self._trees:
            tree.is_alive()  # takes in reports already sent
            if not tree.drained:
                remaining.append(tree)
                continue
            confirmed = dataclasses.replace(
                confirmed,
                workers=confirmed.workers + 1,
                helpers=confirmed.helpers + tree.helpers,
                killed=confirmed.killed + tree.killed,
            )
        self._trees = remaining
        self._confirmed = confirmed

    # ------------------------------------------------------------------
    # Execution
    # ------------------------------------------------------------------

    def exec(
        self,
        source: str,
        *,
        namespace: Mapping[str, Any] | None = None,
        modules: Mapping[str, Mapping[str, Any]] | None = None,
        stdin: str | Any | None = None,
        argv: list[str] | None = None,
        environ: Mapping[str, str] | None = None,
        echo: Literal["none", "last", "all"] | None = None,
        keep: Collection[str] | None = None,
        timeout: float | None = None,
        deadline: float | None = None,
    ) -> ExecResult:
        """Execute source code in the sandboxed subprocess.

        ``modules`` hands this execution modules of the embedder's own
        making — see :meth:`sandtrap.Sandbox.exec`. The mapping crosses
        the pipe with the namespace and through the same picklability
        filter, so a live parent-side object goes in it as an
        :class:`~sandtrap.RpcProxyMarker` and the worker's code reaches
        the real object through the proxy.

        ``echo`` overrides the worker sandbox's echo mode for this
        call only (``None`` keeps the construction-time default).

        ``keep`` names the bindings the result carries -- see
        :meth:`sandtrap.Sandbox.exec`. The worker applies it before
        pickling anything, so a value left out never crosses the pipe.

        ``timeout`` replaces the policy's wall-clock budget for this call
        only -- see :meth:`sandtrap.Sandbox.exec`. The wait for an
        unresponsive worker follows it.

        ``deadline`` is a hard limit on this call, in seconds from when
        the code reaches the worker (``None``, the default, sets none). At
        the deadline the worker is killed and the result's error is a
        :class:`~sandtrap.StDeadline`, which is a ``StTimeout``. The
        timeout is checked as the code runs, so code blocked in a call (a
        granted library waiting on a socket, say; a granted ``time.sleep``
        checks as it waits) runs on past it until the call returns. The deadline is kept by this process
        instead, and stops for neither that nor host time. A late result
        is never returned as a success: one still arriving at the deadline
        is cut off by the kill, and one received after it is discarded. An
        RPC handler runs here, in this call's wait, so the deadline can't
        land during one, or while its return value is pickled and sent
        back; it is enforced as soon as that is done.

        A call killed at its deadline returns once the worker has exited
        and, under ``supervise_tree``, once its supervisor confirms the
        worker's tree is gone or ``tree_grace`` plus a second has passed;
        :meth:`drain` accounts for a tree still being ended. The next
        execution starts a fresh worker, as after a crash.

        If a previous execution killed the worker (segfault, OOM,
        seccomp violation), a fresh worker is spawned transparently —
        a crash costs the crashing turn, not the sandbox. A fresh
        worker is prepared by ``on_worker_start`` before this
        execution reaches it."""
        if echo is not None:
            _validate_echo(echo)  # fail here, not as worker-error noise
        keep = _validate_keep(keep)  # ditto
        timeout = _validate_timeout(timeout)  # ditto
        deadline = _validate_deadline(deadline)  # ditto
        _validate_modules(self._policy, modules)  # ditto
        if not self._started:
            self._refuse_if_drained()
            raise RuntimeError(
                "Worker process is not running. "
                "Use ProcessSandbox as a context manager to start it."
            )
        call = _Call()
        with self._calls_lock:
            self._calls.append(call)
        try:
            self._ensure_worker()  # respawns after a crash
            return self._exec_call(
                call,
                source,
                namespace=namespace,
                modules=modules,
                stdin=stdin,
                argv=argv,
                environ=environ,
                echo=echo,
                keep=keep,
                timeout=timeout,
                deadline=deadline,
            )
        finally:
            call.end()
            with self._calls_lock:
                self._calls.remove(call)

    def _exec_call(
        self,
        call: _Call,
        source: str,
        *,
        namespace: Mapping[str, Any] | None,
        modules: Mapping[str, Mapping[str, Any]] | None,
        stdin: str | Any | None,
        argv: list[str] | None,
        environ: Mapping[str, str] | None,
        echo: Literal["none", "last", "all"] | None,
        keep: Collection[str] | None,
        timeout: float | None,
        deadline: float | None,
    ) -> ExecResult:
        """:meth:`exec` as ``call``, once its arguments are checked and
        there is a worker."""
        # This call's worker and connection, held from here on: a shutdown
        # from another thread may clear the sandbox's own at any point.
        conn, process = self._conn, self._process
        if conn is None:
            raise RuntimeError("No connection to worker process")

        safe_ns, dropped_in = partition_namespace(namespace)
        for k in dropped_in:
            warnings.warn(
                f"Namespace key {k!r} skipped: value is not picklable",
                RuntimeWarning,
                stacklevel=3,
            )
        safe_modules: dict[str, dict[str, Any]] | None = None
        if modules is not None:
            safe_modules = {}
            for mod_name, attributes in modules.items():
                safe_attrs, dropped_attrs = partition_namespace(attributes)
                for k in dropped_attrs:
                    warnings.warn(
                        f"Module attribute {mod_name}.{k} skipped: value is "
                        "not picklable",
                        RuntimeWarning,
                        stacklevel=3,
                    )
                safe_modules[mod_name] = safe_attrs or {}
        if not call.sent_to(process):
            # Cancelled while the worker started. A signal then reaches no
            # execution, so the code would have run as if nothing was said.
            return ExecResult(error=StCancelled("Execution cancelled"))
        try:
            conn.send(
                ExecMsg(
                    source=source,
                    namespace=safe_ns,
                    stdin=stdin,
                    argv=argv,
                    environ=dict(environ) if environ is not None else None,
                    echo=echo,
                    modules=safe_modules,
                    keep=keep,
                    timeout=timeout,
                )
            )
        except OSError:
            if call.end():
                return self._kill_call(conn, process, call.error())
            self._cleanup(conn)
            return ExecResult(
                error=RuntimeError("Worker process died during execution")
            )
        result = self._await_result(
            conn,
            process,
            self._policy.timeout if timeout is None else timeout,
            deadline,
            call,
        )
        if call.end():
            # Killed, perhaps just after it sent this result. Reaped before
            # the next execution looks for a worker that is alive.
            self._kill_call(conn, process, call.error())
        return result

    def _await_result(
        self,
        conn: Any,
        process: Any,
        timeout: float,
        deadline: float | None = None,
        call: _Call | None = None,
    ) -> ExecResult:
        """Receive messages from the worker until execution finishes.

        Dispatches RPC calls (``RpcCallMsg``) inline by invoking the
        registered handler and replying with ``RpcReturnMsg``.
        Returns when ``ResultMsg`` arrives, or the worker dies, becomes
        unresponsive, outruns ``deadline`` (seconds from now) or is killed
        by a cancel of ``call``.

        Unknown message types are warned-and-ignored so future
        protocol additions (e.g. streamed prints) don't break older
        parents.
        """
        # Poll with a time limit so we don't hang forever if the worker
        # becomes unresponsive (e.g., stuck serializing the result).
        # Grace period covers IPC overhead after the sandbox timeout
        # fires. Host time is not the execution's, so that limit moves
        # with it: it is held while the worker's clock is stopped (a
        # host call in the worker, an RPC included), and pushed back by
        # exactly that long when it starts again. The caller's deadline,
        # if it set one, is a second limit that nothing moves.
        # ``conn`` and ``process`` are this call's worker, not the
        # sandbox's fields: a shutdown from another thread may clear those
        # while this waits, and the worker going that way is a death like
        # any other.
        if call is None:
            call = _Call()
        unresponsive_at = time.monotonic() + timeout + _UNRESPONSIVE_GRACE
        stop_at = None if deadline is None else time.monotonic() + deadline
        paused_at: float | None = None
        # A receive reads a frame to its end once it has begun, so with a
        # deadline a watchdog stands by to end one still blocked when it
        # passes. What a receive returns at or past the deadline is
        # discarded, so a late result is never a success.
        watchdog = None if stop_at is None else _ReceiveWatchdog(process, stop_at)

        def gone() -> ExecResult:
            if call.end():
                return self._kill_call(conn, process, call.error())
            self._cleanup(conn)
            return ExecResult(
                error=RuntimeError("Worker process died during execution")
            )

        def late() -> ExecResult:
            # The watchdog and a cancel's timer stop first, so nothing else
            # signals the worker while it is killed and reaped here.
            if watchdog is not None:
                watchdog.close()
            call.end()
            return self._kill_call(
                conn,
                process,
                StDeadline(
                    f"Execution exceeded its {deadline}s deadline; "
                    "its worker was killed"
                ),
            )

        try:
            while True:
                now = time.monotonic()
                if stop_at is not None and now >= stop_at:
                    return late()
                if paused_at is None and now >= unresponsive_at:
                    if call.end():
                        return gone()
                    return self._kill_call(
                        conn,
                        process,
                        RuntimeError("Worker process became unresponsive"),
                    )
                wait = 1.0 if paused_at is not None else min(1.0, unresponsive_at - now)
                if stop_at is not None:
                    wait = min(wait, stop_at - now)
                try:
                    if not process or not process.is_alive():
                        if not conn.poll(0.1):  # else a final message to take
                            return gone()
                    elif not conn.poll(wait):
                        continue
                    if watchdog is not None and not watchdog.begin():
                        continue  # the deadline has passed
                    try:
                        msg = conn.recv()
                    finally:
                        if watchdog is not None:
                            watchdog.end()
                except (EOFError, OSError):
                    if stop_at is not None and time.monotonic() >= stop_at:
                        return late()  # the watchdog's kill, or late anyway
                    return gone()
                if stop_at is not None and time.monotonic() >= stop_at:
                    self._discard_spooled(msg)
                    return late()

                if isinstance(msg, ResultMsg):
                    namespace: Mapping[str, Any] = msg.namespace
                    sizes: dict[str, int] = {}
                    if msg.spooled is not None and self._spool_dir is not None:
                        namespace = SpooledNamespace(self._spool_dir, msg.spooled)
                        sizes = namespace.sizes
                    result = ExecResult(
                        namespace=namespace,
                        sizes=sizes,
                        stdout=msg.stdout,
                        stderr=msg.stderr,
                        error=msg.error,
                        ticks=msg.ticks,
                        prints=msg.prints,
                        rendered_prints=msg.rendered_prints,
                        print_count=msg.print_count,
                        exit_code=msg.exit_code,
                        isolation=self._isolation_status,
                        dropped=msg.dropped,
                    )
                    return result
                if isinstance(msg, WorkerErrorMsg):
                    return ExecResult(
                        error=RuntimeError(f"Worker error:\n{msg.message}")
                    )
                if isinstance(msg, HostTimeMsg):
                    if msg.paused:
                        if paused_at is None:
                            paused_at = time.monotonic()
                    elif paused_at is not None:
                        unresponsive_at += time.monotonic() - paused_at
                        paused_at = None
                    continue
                if isinstance(msg, RpcCallMsg):
                    # Extend the unresponsive limit by the handler's wall-clock
                    # duration so host-side time isn't charged to the
                    # worker's exec budget — but only by that exact
                    # amount.  Resetting the limit to a fresh
                    # ``timeout + grace`` window would let a worker spam
                    # RPC calls and dodge the wall-clock limit. A worker
                    # whose clock is stopped for the call is already
                    # refunded when it starts again.
                    rpc_start = time.monotonic()
                    self._dispatch_rpc(msg, conn)
                    if paused_at is None:
                        unresponsive_at += time.monotonic() - rpc_start
                    continue

                warnings.warn(
                    f"Unknown protocol message {type(msg).__name__!r}; ignoring",
                    RuntimeWarning,
                    stacklevel=2,
                )
        finally:
            if watchdog is not None:
                watchdog.close()

    def _discard_spooled(self, msg: Any) -> None:
        """Remove the spooled files of a result that is never returned,
        which nothing would read before the sandbox closes."""
        if isinstance(msg, ResultMsg) and msg.spooled and self._spool_dir is not None:
            discard_spooled(self._spool_dir, msg.spooled)

    def _kill_call(self, conn: Any, process: Any, error: BaseException) -> ExecResult:
        """End an execution that ran out of time with ``error``. It kills
        the worker the execution was sent to, never the one the sandbox
        holds by then: a shutdown from another thread may have put a new
        one in its place. Under ``supervise_tree`` it also waits, a little
        past ``tree_grace``, for that worker's tree to be confirmed gone,
        so what the execution started has ended when its result is back."""
        if process is not None and process.is_alive():
            process.kill()
            process.join(timeout=2.0)
        if isinstance(process, Tree):
            process.wait_drained(self._tree_grace + _TREE_SETTLE)
        self._cleanup(conn)
        return ExecResult(error=error)

    def _dispatch_rpc(self, msg: RpcCallMsg, conn: Any) -> None:
        """Invoke the named handler and send the result back.

        Errors from the handler are shipped to the worker as
        ``RpcReturnMsg(error=...)`` and re-raised at the worker's
        proxy call site.  Errors that escape *this* method (e.g.
        unpicklable handler return values) become ``RpcReturnMsg``
        carrying a synthesized ``RuntimeError``.
        """
        handler = self._rpc_handlers.get(msg.target)
        if handler is None:
            err: BaseException = RuntimeError(
                f"no rpc handler registered for target {msg.target!r}"
            )
            self._send_rpc_return(conn, msg.call_id, error=err)
            return

        try:
            value = handler(msg.method, msg.args, msg.kwargs)
        except BaseException as exc:
            self._send_rpc_return(conn, msg.call_id, error=exc)
            return

        self._send_rpc_return(conn, msg.call_id, value=value)

    def _send_rpc_return(
        self,
        conn: Any,
        call_id: str,
        *,
        value: Any = None,
        error: BaseException | None = None,
    ) -> None:
        """Send an ``RpcReturnMsg``, sanitizing the payload if the
        original value/error doesn't pickle.

        We try the happy-path send first; if pickling fails we
        substitute a stringified ``RuntimeError`` so the worker at
        least gets a clear (if reduced) signal instead of the
        connection blocking on a half-sent buffer.
        """
        try:
            conn.send(RpcReturnMsg(call_id=call_id, value=value, error=error))
        except (TypeError, AttributeError, Exception) as send_exc:  # noqa: BLE001
            fallback = RuntimeError(
                f"rpc return for call_id={call_id!r} could not be serialized: "
                f"{send_exc}"
            )
            try:
                conn.send(RpcReturnMsg(call_id=call_id, error=fallback))
            except Exception:
                # Connection itself is wedged; let the time limit kick in.
                pass

    async def aexec(
        self,
        source: str,
        *,
        namespace: Mapping[str, Any] | None = None,
        modules: Mapping[str, Mapping[str, Any]] | None = None,
        stdin: str | Any | None = None,
        argv: list[str] | None = None,
        environ: Mapping[str, str] | None = None,
        echo: Literal["none", "last", "all"] | None = None,
        keep: Collection[str] | None = None,
        timeout: float | None = None,
        deadline: float | None = None,
    ) -> ExecResult:
        """Execute source code asynchronously in the sandboxed subprocess.

        Takes what :meth:`exec` takes, ``modules`` included -- every
        isolation level answers to one API, so a caller can move between
        them by changing the ``isolation`` argument and nothing else."""
        if echo is not None:
            _validate_echo(echo)  # fail on the calling task, not in the executor
        keep = _validate_keep(keep)  # ditto
        timeout = _validate_timeout(timeout)  # ditto
        deadline = _validate_deadline(deadline)  # ditto
        _validate_modules(self._policy, modules)  # ditto
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(
            None,
            lambda: self.exec(
                source,
                namespace=namespace,
                modules=modules,
                environ=environ,
                stdin=stdin,
                argv=argv,
                echo=echo,
                keep=keep,
                timeout=timeout,
                deadline=deadline,
            ),
        )

    def cancel(self, *, grace: float | None = None) -> None:
        """Cancel the currently running execution.

        Safe to call from any thread, and it doesn't wait for the
        execution to end. Sends SIGUSR1 to the worker process, which
        triggers ``Sandbox.cancel()`` in the child: the code stops with
        ``StCancelled`` at its next checkpoint, and keeps its worker.

        Code in a call that doesn't return reaches no checkpoint. With
        ``grace``, a number of seconds, an execution still running that
        long after the cancel has its worker killed (``0``: at once). Its
        error is a ``StCancelled`` too, but its output and namespace are
        lost with the worker, and the next execution starts a fresh one.
        Of several cancels, the earliest kill stands. ``grace`` never
        reaches past the execution it was asked for.

        An execution whose worker is still starting ends as cancelled
        without running, once the worker has started.
        """
        grace = _validate_grace(grace)
        with self._calls_lock:
            for call in self._calls:
                call.cancel(grace)
        process = self._process
        if process is not None and process.is_alive():
            try:
                os.kill(process.pid, signal.SIGUSR1)
            except (OSError, ProcessLookupError):
                pass


def _worker_entry(
    conn: multiprocessing.connection.Connection,
    parent_connections: tuple[multiprocessing.connection.Connection, ...],
    policy: Policy,
    filesystem: Any | None,
    mode: Literal["raw"],
    isolation: Literal["auto", "none"],
    snapshot_prints: bool = False,
    echo: Literal["none", "last", "all"] = "none",
    inherited_fds: tuple[int, ...] = (),
    spool_dir: str | None = None,
    render_prints: Any = None,
) -> None:
    """Entry point for the worker process (target of multiprocessing.Process)."""
    # Everything before worker_main installs its own reporting must report
    # for itself. Descriptor neutralization and the worker import can both
    # fail (EMFILE, a broken install), and an unreported failure here reaches
    # the parent as a bare EOF -- indistinguishable from a child that died in
    # C-library setup, which would earn it a fork-hostility diagnosis it
    # doesn't deserve.
    try:
        # A fork inherits the parent endpoint for this worker and for every
        # earlier live Sandtrap worker. Close every known copy: otherwise a
        # busy later worker can suppress control EOF and orphan an earlier
        # idle worker when the real parent dies.
        for parent_conn in parent_connections:
            try:
                parent_conn.close()
            except OSError:
                pass
        # Drop the child's copied registry after closing its entries. Only
        # the embedding process owns and tracks parent-side control
        # connections.
        _PARENT_CONNECTIONS.clear()
        _neutralize_inherited_fds(inherited_fds)

        from .worker import worker_main
    except BaseException:
        try:
            conn.send(WorkerErrorMsg(message=traceback.format_exc()))
        except BaseException:
            # The control channel itself is unusable; nothing to report
            # through. The parent will see EOF and describe the exit.
            pass
        return

    worker_main(
        conn,
        policy,
        filesystem,
        mode,
        isolation,
        snapshot_prints,
        echo,
        spool_dir=spool_dir,
        render_prints=render_prints,
    )
