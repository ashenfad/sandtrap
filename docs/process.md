# Process Sandbox

`sandbox(policy, isolation="process")` and `sandbox(policy, isolation="kernel")` run sandboxed code in a separate worker process — by default one that does *not* inherit your process's memory (see [How workers are created](#how-workers-are-created)). They provide the same `exec()`/`aexec()`/`cancel()` API as `isolation="none"`, but the child process is isolated from the host.

- **`isolation="process"`** -- subprocess-backed execution with crash protection. No kernel-level restrictions.
- **`isolation="kernel"`** -- subprocess + kernel-level filesystem restriction, syscall filtering, and network blocking.

## When to use it

Use `isolation="kernel"` when:

- A crash, memory blowup, or segfault in sandboxed code must not affect the host process
- You want kernel-enforced filesystem and network restrictions as a hard backstop
- You're running untrusted code in a server environment

Use `isolation="process"` when:

- You need crash protection but don't need kernel restrictions
- You're developing/debugging and want to skip kernel lockdown

Use `isolation="none"` (default) when:

- You want the lowest overhead (no fork, no IPC)
- You don't need process isolation (e.g., local notebooks, trusted agent code)

## Creating a process sandbox

```python
from sandtrap import Policy, IsolatedFS, sandbox

policy = Policy(timeout=10.0, tick_limit=100_000)

with sandbox(policy, isolation="kernel", filesystem=IsolatedFS("/tmp/sandbox")) as sb:
    result = sb.exec("x = 2 + 3")
    print(result.namespace["x"])  # 5
```

All `sandbox()` parameters are documented in [sandbox.md](sandbox.md). The process-relevant ones:

- `isolation` -- `"process"` or `"kernel"`.
- `filesystem` -- a `monkeyfs.FileSystem` implementation (e.g., `IsolatedFS`, `VirtualFS`). Optional -- when `None`, sandboxed code has no file I/O. When an `IsolatedFS` is provided with `isolation="kernel"`, kernel-level filesystem restriction locks access to its root directory.
- `snapshot_prints` -- works across all isolation levels. When `True`, `result.prints` contains deep-copied `print()` arguments from the worker, pickled back with the result.
- `start_method` -- how the worker is created; `None` (default) picks the safest available. `"fork"` is the escape hatch for a policy that can't be serialized. See [How workers are created](#how-workers-are-created).
- `preload_grants` -- import your granted modules into the forkserver broker so workers inherit them. Off by default; a large win where it's safe. See [What the default costs](#what-the-default-costs-and-what-it-requires).
- `allow_degraded` -- `isolation="kernel"` only. Proceed with a warning when the platform can't apply the requested kernel mechanisms, instead of raising. See [Fail-closed when isolation is unavailable](#fail-closed-when-isolation-is-unavailable).
- `rpc_handlers` -- bridge live parent-side objects into the worker. See [Exposing a live host object](policy.md#exposing-a-live-host-object).
- `close_fds` -- neutralize ambient host descriptors in the worker. See [Host file descriptors](#host-file-descriptors).

The last five are ignored under `isolation="none"`, so one config can drive every rung.

`supervise_tree` (Linux only) and `tree_grace` account for every process a worker starts; see [Accounting for what a worker starts](#accounting-for-what-a-worker-starts). `isolation="none"` refuses `supervise_tree`, as it does `on_worker_start`.

## Running code

### Synchronous

```python
result = sb.exec("x = 2 + 3")
```

With a pre-populated namespace:

```python
result = sb.exec("y = x + 1", namespace={"x": 10})
```

### Asynchronous

```python
result = await sb.aexec("x = 42")
```

## ExecResult

Same as `isolation="none"` -- all isolation levels return an `ExecResult` with `namespace`, `stdout`, `stderr`, `error`, and `ticks` fields. `stdout`/`stderr` are captured inside the worker (where registered library code actually runs) and shipped back with the result -- including host-library writes to the real streams, like `df.info()`.

## Cancellation

Cancel from another thread:

```python
import threading

timer = threading.Timer(1.0, sb.cancel)
timer.start()
result = sb.exec("while True: pass")
```

`cancel()` sends `SIGUSR1` to the worker process, which triggers cancellation in the child. The code stops with `StCancelled` at its next checkpoint, and its worker stays for the next execution.

Code inside one long call, such as a matrix decomposition or a slow regex, reaches no checkpoint until that call returns. Pass `grace` to stop it anyway:

```python
sb.cancel(grace=0.5)
```

- An execution still running that many seconds after the cancel has its worker killed. `grace=0` kills it at once.
- Its error is a `StCancelled` too. Its output and namespace are lost with the worker, and the next execution starts a fresh one, as after a crash.
- Code that stops in time keeps its worker and its output, and the grace never reaches a later execution.
- Of several cancels, the earliest kill stands.
- An RPC handler runs in this process, in the execution's own wait, so a killed execution returns only once its handler does.
- Under `isolation="none"` there is no worker to kill, and `cancel()` refuses `grace` with `ValueError`.

An execution cancelled while its worker is still starting ends with `StCancelled` without running.

## Filesystem options

### IsolatedFS (real directory)

Pass an `IsolatedFS` to map all paths to a real directory on disk:

```python
import os
from sandtrap import Policy, IsolatedFS, sandbox

with sandbox(Policy(timeout=10.0), isolation="kernel", filesystem=IsolatedFS("/tmp/sandbox")) as sb:
    # Host writes a file into the sandbox root
    with open(os.path.join("/tmp/sandbox", "data.txt"), "w") as f:
        f.write("hello")

    # Sandboxed code reads it at /data.txt
    result = sb.exec("content = open('/data.txt').read()")
    assert result.namespace["content"] == "hello"
```

Files written by sandboxed code appear in the root directory on the host. With `isolation="kernel"`, kernel-level filesystem restriction locks access to the `IsolatedFS` root.

### VirtualFS (in-memory) — bridged over RPC

Pass a `VirtualFS` or any other `FileSystem` implementation:

```python
from sandtrap import Policy, VirtualFS, sandbox

fs = VirtualFS({})
fs.write("/data.txt", b"hello from vfs")

with sandbox(Policy(timeout=10.0), isolation="process", filesystem=fs) as sb:
    result = sb.exec("open('/reply.txt', 'w').write('hello from the worker')")
    print(fs.read("/reply.txt"))  # b"hello from the worker" — the PARENT's fs
```

Non-`IsolatedFS` filesystems are **bridged over the RPC channel**: the parent keeps the real instance and registers an internal handler; the worker sees a `RemoteFS` stub whose every operation is a synchronous RPC. The parent's filesystem stays the single source of truth — worker writes land in it, `chdir` moves its cwd, and a worker crash loses nothing already written. (Fork-inheriting an in-memory fs would hand the worker a divergent copy whose writes silently vanish.)

A plain binary read (`open(path, "rb")`) is a lazy stream: nothing is fetched at `open`, and the reader's own seeks decide which byte ranges cross the channel, in 64 KiB blocks, so seeking to the end of a large file and reading a little costs one small round-trip rather than the file. Because nothing is snapshotted, a file the parent rewrites while a worker holds it open is seen half-and-half, as it would be through a real file descriptor. Text reads and every write, append and update mode are whole-blob buffered: they fetch the content once at `open`, keep seeks and iteration local, and push the whole file back on `flush`/`close`, which is what the protocol's whole-file `write` can express.

The worker settles unclosed writable buffers before returning a result, even
when a traceback or reference cycle still holds them. A later garbage
collection cannot overwrite a parent edit made after the result. A successful
write, removal or move through the same bridge also supersedes older implicit
saves at that path. An explicit `flush()` or `close()` still requests a save.
Use a context manager to see a write failure at the point of the save.
Coordinate concurrent changes separately if the parent or another worker
also writes to the same file during execution.

When using a non-`IsolatedFS` filesystem, no kernel-level filesystem restriction is applied (there's no host path to restrict). Seccomp and network isolation still apply.

### No filesystem

When `filesystem=None` (default), sandboxed code has no file I/O. This works with all isolation levels.

## Kernel isolation

When `isolation="kernel"`, platform-appropriate kernel restrictions are applied in the child process before any user code runs.

### Linux

1. **Landlock** (kernel 5.13+) -- restricts filesystem access to the `IsolatedFS` root directory (when provided). Requires the `landlock` PyPI package. Graceful no-op if the kernel doesn't support it.

2. **seccomp** -- installs a syscall allowlist. Blocks `execve`, process spawning, and (when the policy doesn't need network) `socket`/`connect`/`bind`/`listen`. Requires the `pyseccomp` PyPI package and `libseccomp`. Graceful no-op if unavailable.

Install both with:

```
pip install sandtrap[kernel]
```

### macOS

**Seatbelt** -- applies an SBPL profile via `sandbox_init_with_parameters` (ctypes). Restricts filesystem to the `IsolatedFS` root plus system read-only paths (`/usr`, `/System/Library`, `/Library`). Blocks network when the policy doesn't need it. Graceful no-op if the API is unavailable.

No extra packages needed on macOS.

### Fail-closed when isolation is unavailable

Kernel isolation is best-effort in the sense that the *mechanisms* may not exist on a given platform (missing `sandtrap[kernel]` packages, Landlock-less kernel, unsupported OS). But `isolation="kernel"` does **not** silently downgrade when they're missing — that would run user code with none of the protection the caller asked for.

Instead, the worker records exactly what took effect and the parent **fails closed**: if kernel isolation was requested but couldn't be fully applied, entering the sandbox raises `IsolationUnavailable` before any user code runs.

```python
from sandtrap import IsolationUnavailable, Policy, sandbox

try:
    with sandbox(Policy(), isolation="kernel", filesystem=IsolatedFS("/tmp/box")) as sb:
        sb.exec("...")
except IsolationUnavailable as e:
    # e.g. running in a container without Landlock, or sandtrap[kernel] not installed
    ...
```

To proceed anyway with whatever isolation *is* available (e.g. seccomp without Landlock), pass `allow_degraded=True`. This downgrades the failure to a `RuntimeWarning` and records the shortfall:

```python
with sandbox(Policy(), isolation="kernel", allow_degraded=True) as sb:
    result = sb.exec("...")
    print(result.isolation)            # IsolationStatus(...)
    print(result.isolation.degraded)   # True if something couldn't be applied
```

Either way, the Python-level policy enforcement in `Sandbox` is always active regardless of kernel availability. The fail-closed default only governs whether a *missing kernel layer* is treated as an error.

`IsolationUnavailable` also covers the coarser case: a platform whose OS refuses a worker process at all. `multiprocessing` imports everywhere, but some builds ship primitives that raise as soon as they are used -- under emscripten/Pyodide `multiprocessing.Pipe()` reaches `socket.socketpair()` and gets `OSError: [Errno 138] Not supported`. When creating the pipe or starting the worker raises an `OSError` whose errno says the primitive does not exist (`ENOTSUP`, `EOPNOTSUPP`, `ENOSYS`), `isolation="process"` and `isolation="kernel"` raise `IsolationUnavailable` naming the platform and that error, with the `OSError` attached as `__cause__`, rather than letting the raw errno out of construction. A resource failure such as `EMFILE` or `ENOMEM` is not converted: the platform isolates fine and is merely busy, and a caller that falls back to `isolation="none"` on `IsolationUnavailable` must not be handed that fallback over a transient error. `isolation="none"` is the fallback there -- it runs in-process and needs no worker.

#### Inspecting what was applied

Every `ExecResult` from a process/kernel sandbox carries an `isolation: IsolationStatus`:

| Field | Meaning |
|-------|---------|
| `requested` | `True` for `isolation="kernel"`, `False` for `"process"` |
| `platform` | `sys.platform` in the worker |
| `landlock` / `seccomp` / `seatbelt` | `True` applied, `False` requested-but-unavailable, `None` not applicable |
| `.degraded` | `True` if requested isolation wasn't fully applied |

This lets a host *verify* the isolation level rather than assume the requested one was achievable — useful when the same code runs across dev laptops, CI, and containers with different kernel support.

## Kernel enforcement is conditional

Kernel-level restrictions are applied once when the worker process starts and **cannot be loosened afterward** -- seccomp and Landlock are strictly monotonic (can only get more restrictive), and Seatbelt is completely one-shot (cannot be modified at all after application). This means the kernel profile must be permissive enough for anything the policy might need during the worker's lifetime.

**Important:** If even a single registration in the policy has `network_access=True` or `host_fs_access=True`, the corresponding kernel-level restriction is **completely disabled for the entire worker process for its entire lifetime.** The kernel cannot selectively allow network or filesystem access only during a specific callable's execution. In that case, only the Python-level `ContextVar`-based gating controls per-callable access.

### Network

If `policy.allow_network` is `True`, or if any registered function, class, or module has `network_access=True`, the kernel allows **all** network syscalls for the worker process. Only the Python-level gating restricts which callables can actually use the network.

If no part of the policy needs network, the kernel blocks `socket`/`connect`/`bind`/`listen` as a hard backstop that no Python-level bypass can circumvent.

### Filesystem

Kernel filesystem lockdown (Landlock on Linux, Seatbelt on macOS) is applied only when **both** conditions hold:

1. An `IsolatedFS` is provided as the `filesystem` (so there's a host path to lock down)
2. No part of the policy has `host_fs_access=True`

If any registered function, class, or module has `host_fs_access=True`, the kernel allows **full host filesystem access** for the worker process. Only the Python-level `suspend()` mechanism controls when VFS interception is bypassed.

If using `VirtualFS` or another non-`IsolatedFS` filesystem, there's no host path for the kernel to restrict, so filesystem lockdown is skipped.

## Worker lifecycle

- The worker process is started eagerly when entering the context manager (`__enter__`)
- The worker persists across multiple `exec()` calls
- If the worker crashes (OOM, SIGKILL, seccomp violation), the next `exec()` automatically spawns a new one
- An idle worker observes EOF and exits if the parent process disappears, even while a later worker remains busy. Under `start_method="fork"` this needs care, since each child inherits copies of every active Sandtrap control endpoint and closes them; a worker that inherited nothing has none to close
- `shutdown()` sends a clean shutdown message; `__exit__` calls `shutdown()` automatically
- `sb.generation` counts the workers started: `0` before the first, and one more for each replacement
- `sb.worker_alive` says whether the sandbox has a running worker, which the next execution reaches rather than replacing
- A worker still running five seconds past its execution's timeout is killed as unresponsive. Time in a host call (a `host_time` registration or an RPC to the parent) doesn't count toward that wait: the worker tells the parent when its clock stops and starts again. A host call that never returns is therefore never killed by this wait; bound it in the host, call `shutdown()`, or, for a host call made in the worker, set a deadline

### A hard deadline

The timeout is checked as the code runs: at checkpoints in the rewritten code, and at its awaits. Code blocked in a call that doesn't come back to it (a granted HTTP client waiting on a socket, a long loop inside a C extension) runs on past the timeout. If it returns at once after that call, nothing checks again, and the result comes back as a success however late it is. (A granted `time.sleep` is not such a call: it checks for a cancel and the timeout as it waits.)

`deadline=` on `exec()` and `aexec()` is a limit this process keeps instead:

```python
from sandtrap import StDeadline

result = sb.exec(handler_code, timeout=2.0, deadline=3.0)
if isinstance(result.error, StDeadline):
    ...  # the worker was killed three seconds in
```

- It counts from when the code reaches the worker, and nothing pauses it: neither a blocking call nor host time.
- At the deadline the worker is killed, even part-way through sending its result. The error is a `StDeadline`, a subclass of `StTimeout`, and the result carries no namespace: a result that finishes arriving after the deadline is discarded, along with any files it spooled. The next execution starts a fresh worker, as after a crash, so it pays for a worker start (and `on_worker_start`).
- An RPC handler runs in this process, in the execution's own wait, so the deadline can't interrupt one, nor the pickling and sending of its return value to the worker. It is enforced as soon as the reply is sent: a late result is never returned as a success, but a slow handler, or a return value slow to pickle, delays the error. Bound host calls in the host.
- The call returns once the worker has exited. Under `supervise_tree` it also waits for the worker's tree to be confirmed gone, up to `tree_grace` plus a second, so whatever the execution started has ended when the call returns; `drain()` accounts for a tree still being ended after that. Without `supervise_tree`, processes the worker started are left running.
- The timeout still applies, and still stops code that reaches checkpoints, which keeps its worker. A deadline above the timeout is a backstop for code that doesn't.
- Under `isolation="none"` there is no worker to kill, and `exec()` refuses `deadline=` with `ValueError`.

### Preparing every worker

What an execution leaves in a worker (a granted module's state, an imported library's setup) lasts until that worker goes, and a replacement after a crash starts without it. `on_worker_start` is called with the sandbox each time a worker starts, the first and every replacement, once the worker has reported ready and its isolation has been checked and before any other execution reaches it. What it does through `exec` is therefore in place for every execution that worker serves:

```python
def prepare(sb):
    result = sb.exec("import client_lib\nclient_lib.load_metadata()", timeout=60.0)
    if result.error is not None:
        raise RuntimeError(f"worker setup failed: {result.error}")

with sandbox(policy, isolation="process", on_worker_start=prepare) as sb:
    sb.exec(user_code)   # always on a prepared worker
```

The setup runs as sandboxed code under the same policy as any other execution, so it reaches what the policy grants and nothing more. `timeout=` gives it a budget of its own without touching the policy's.

If the hook raises, the worker is killed and the exception propagates from whatever started the worker: entering the context, or the `exec()` that replaced a dead one. Nothing is marked prepared, and the next execution starts a fresh worker and calls the hook again. A worker that dies while the hook runs is not replaced inside it; the hook's executions report the death and the start fails. The broker is never involved: unlike `preload_grants`, nothing the hook does runs before a worker exists, so it may start threads or open connections.

Under `isolation="none"` there is no worker, and the `sandbox()` factory refuses the hook.

### Accounting for what a worker starts

A worker can start processes of its own: a granted library's process pool, a headless browser it renders with, anything a host function launches. Under `isolation="process"` nothing stops it, and under Linux kernel isolation seccomp refuses `execve` but not `fork`. Such a process can outlive its worker, and neither `shutdown()` nor a replacement worker ends it.

`supervise_tree=True` (Linux only) accounts for all of them:

```python
with sandbox(policy, isolation="process", supervise_tree=True) as sb:
    sb.exec(job_code)
    result = sb.drain(timeout=10.0)

if not result.confirmed:
    retire_this_host()  # what the job started can no longer be accounted for
```

Each worker runs under a supervisor of its own. The supervisor is forked from wherever the worker would have been (the broker, by default, so the worker still inherits what it preloaded), marks itself a child subreaper, and forks the worker. Anything the worker starts, even a process that double-forks into a session of its own, is reparented to the supervisor when its own parent exits. When the worker exits, for whatever reason (a shutdown, a crash, a kill for being unresponsive, a failed `on_worker_start`), the supervisor sends `SIGTERM` to everything left in its tree, waits `tree_grace` seconds (1 by default), sends `SIGKILL` to whatever remains, and repeats until it has no children at all. Then it reports and exits. The broker sees none of this, so it stays warm for the next sandbox.

`drain(timeout=10.0)` ends the sandbox for good. It starts no worker afterwards: entering the sandbox or executing raises. It shuts the current worker down as `shutdown()` does, then waits up to `timeout` for every supervisor the sandbox started, replaced workers' included, and returns a `DrainResult`:

| `status` | meaning |
|---|---|
| `"confirmed"` | every worker has exited, and everything each one started is gone |
| `"timed_out"` | some tree is still being ended; call `drain()` again to wait longer |
| `"lost_contact"` | a supervisor exited without confirming its tree, which nothing later recovers |

`result.confirmed` is the first row. `workers`, `helpers` and `killed` count the confirmed trees, the processes they held when their worker exited, and how many of those needed `SIGKILL`.

What it does not cover:

- **Processes this process starts**, an RPC handler's included. They are yours to supervise.
- **A worker that kills its own supervisor.** It runs as the same user, and nothing stops it. That shows up as `"lost_contact"`, and the worker is killed rather than left running unsupervised. The kill goes through a pidfd, after checking the process's start time, so it never reaches another process that has since taken the worker's pid. A kernel without pidfds (before 5.3) leaves the worker running.
- **Other platforms.** macOS has no subreaper, so `supervise_tree=True` raises `IsolationUnavailable` at construction.

Supervision costs one more fork per worker, and one small process for each worker until its tree is gone. `cancel()` still reaches the worker: the supervisor passes the signal on.

### Host file descriptors

Only relevant under `start_method="fork"`. A worker that doesn't inherit your
memory doesn't inherit your descriptors either, so there is nothing to close
and `close_fds` is a no-op there.

Fork copies the embedding process's open file descriptors even when they are
marked close-on-exec. Under fork, Sandtrap preserves that by default, because a
policy-registered function or object may intentionally depend on a live
inherited resource.

Pass `close_fds=True` to neutralize ambient descriptors in the child before
worker initialization, preserving only standard streams and the worker's
private multiprocessing plumbing. This applies to both process and kernel
isolation:

```python
with sandbox(policy, isolation="process", close_fds=True) as sb:
    ...
```

With descriptor cleanup enabled, policy registrations cannot rely on an
already-open host socket, database connection, pipe, or file handle surviving
into the worker. Keep the live resource in the parent and expose the required
operations through an [RPC handler](#cross-process-resources-via-rpc).
This makes ownership explicit and prevents a worker from keeping unrelated
host resources alive. Leave `close_fds=False` only when inherited live state
is an intentional part of the policy contract.

## How workers are created

By default a worker is **not** forked from your process. A broker is started
once, from a fresh interpreter, and forks each worker from it — `forkserver`,
selected automatically. Override with `start_method=`, on either constructor:

```python
sandbox(policy, isolation="process", start_method="fork")   # the factory
ProcessSandbox(policy, start_method="fork")                 # or directly
```

`preload_grants=` rides along the same way. Both were reachable only through
`ProcessSandbox` before 0.3.2, which made the escape hatch below unusable from
`sandtrap.sandbox()` — the only constructor in `sandtrap.__all__`.

(Process and kernel isolation are POSIX-only: cancellation is delivered with
`SIGUSR1`, which Windows has no equivalent of. The start method is chosen from
what the platform offers, so `spawn` would be selected where forkserver is
absent, but that path is untested.)

The reason is below, and it's the whole point: because the broker never grows
threads, no worker can inherit a lock your process holds.

### Why not fork

`fork()` duplicates only the calling thread, so a lock another thread holds at
that instant is inherited already-held by a child with no thread left to
release it. Such a child does not crash — it **hangs**, on first contention,
until your own timeout fires and reports something unrelated-sounding
(`"Worker process became unresponsive"`).

A host that has accumulated threads — a web server, browser automation, SSE
streams — has no quiet moment to fork from. That is not an unusual
configuration: uvicorn is multi-threaded by construction, and CPython agrees
the pattern is a hazard (3.12 warns on fork from a multi-threaded process; 3.14
moves multiprocessing's Linux default off fork).

Fork-hostile C-library state produces a related, louder failure: children that
die instantly, in a **`"Worker process died during initialisation"` loop**,
because the automatic respawn re-forks the *current* (still hostile) process on
every attempt.

sandtrap raises `StForkUnsafe` on that signature rather than looping
quietly. The error names the cause it can see -- the worker's exit signal
and the host's live thread count -- and lists the fixes below. It is
raised only when the worker died from a *native crash signal*
(`SIGSEGV`, `SIGBUS`, `SIGABRT`, …), which is what fork-broken C-library
state produces. A worker that exits nonzero, is `SIGKILL`ed by an OOM
killer, or fails in Python-level setup reports its own cause instead. It is a
subclass of both `StError` and `RuntimeError`, so existing `except
RuntimeError` handlers keep working.

**None of this is reachable on the default start method** — a worker that
doesn't inherit your memory cannot inherit broken allocator state from it.
`StForkUnsafe` is raised only under `start_method="fork"`. The rules below
apply if you opt into it.

- **Construct sandboxes early**, before your host grows threads. The eager
  worker start at `__enter__` exists for exactly this reason.
- **Known offender: pyarrow's default mimalloc pool.** Its per-thread
  heaps don't survive fork; a forked child segfaults inside `libarrow`
  (`mi_thread_init`) on its first arrow allocation — macOS crash
  reports annotate it `*** multi-threaded process forked ***`. And
  `import pandas` (3.x) imports pyarrow. Fix in the EMBEDDER, before
  the first pandas/pyarrow import anywhere in the process:

  ```python
  os.environ.setdefault("ARROW_DEFAULT_MEMORY_POOL", "system")
  ```

  pyarrow reads the variable at import time; setting it later is a
  no-op. Not needed on the default start method: the broker never imports
  your grants (see `preload_grants`), so no arrow state exists to inherit.
- macOS is the strictest platform (the Objective-C runtime aborts
  forked children that touch certain frameworks), but allocator
  thread-state hazards exist on Linux too.
- CPython agrees fork-with-threads is a hazard: 3.12 deprecates it and
  3.14 moves the multiprocessing default away from fork on Linux.
- **`preload_grants=True` reopens a narrow version of this.** It imports
  your granted modules into the broker, so a grant that leaves allocator
  or thread state there is inherited by every worker forked from it. The
  arrow fix above applies to that configuration too.

### What the default costs, and what it requires

The broker preloads sandtrap itself, so workers inherit it rather than
importing it:

| start method | worker start + one exec |
|---|---|
| `fork` (opt-in; inherits your memory) | ~4.8 ms |
| `forkserver` + `preload_grants=True` | ~5.5 ms |
| **`forkserver` (the default)** | **~18 ms** |
| `forkserver`, nothing preloaded | ~42 ms |
| `spawn` | ~77 ms |

*(41-grant stdlib policy, macOS/CPython 3.12. Median of repeated starts.)*

Those are stdlib numbers. **Grant a heavyweight stack and the gap becomes the
dominant cost of a worker**, because every worker imports its own copy:

| pandas + numpy + plotly + matplotlib granted | worker start | worker RSS |
|---|---|---|
| **default (grants not preloaded)** | **~235 ms** | **~113 MB** |
| `preload_grants=True` | ~14 ms | ~29 MB |

*(Same host. RSS is `ps` resident size for the worker process.)*

The memory difference is not a rounding artifact: preloaded modules live in the
broker and workers share those pages copy-on-write, so the stack is paid for
once rather than per worker. Size a pool of workers with the right row — the
default's ~113 MB apiece is what a resident worker actually holds, before any
of your data.

**`preload_grants=True` also imports your granted modules into the broker.**
It is off by default because preloading runs their *import-time code there*: a
grant that starts a background thread on import leaves the broker
multi-threaded, and a worker forked from it can inherit a lock held by that
thread — the same permanent hang this default exists to prevent. Your grants
are yours, so only you can say whether that is true of them. Turn it on when
you know they start no threads on import.

What the default requires:

- **The policy must be serializable**, since it is sent rather than inherited.
  Checked at construction, so an unportable policy raises
  `StPolicyNotPortable` where you wrote it. What crosses, what doesn't, and how
  to check before you get there:
  [Checking a policy is portable](policy.md#checking-a-policy-is-portable).
- **Modules are re-imported, not inherited**, so the worker gets fresh
  C-library state (the point) but loses any host-side monkeypatching.
- **`__main__` must be import-safe.** The child re-imports it, so module-level
  work in your entry point needs an `if __name__ == "__main__":` guard. A host
  run as `python -c` or from a REPL has no importable `__main__` at all.
  Servers are unaffected — an ASGI app is imported, not run as `__main__`.
- **`close_fds` is a no-op**: nothing is inherited to close.
- **A worker's parent is the broker**, not your process, so `os.getppid()`
  inside a worker doesn't name the embedding process.

`start_method="fork"` remains available as the escape hatch for a policy that
can't be serialized — explicitly, never as a silent fallback, because falling
back quietly would put you back on the hanging path without saying so.

The preload list is process-global and read once, when the broker starts: the
first worker started in your process fixes it. A sandbox created later with
different grants still works — its modules are simply imported in the worker
rather than inherited.

This matters most for `preload_grants`, which is therefore **effectively a
process-wide setting wearing per-sandbox clothes**: only the first sandbox to
start a worker can turn it on. A host that builds many sandboxes (one per
session, say) should set it uniformly, or set it on the first. Asking for a
preload the running broker doesn't have emits a `RuntimeWarning` naming the
modules that won't be inherited — otherwise the flag looks accepted while
worker start stays slow, which is indistinguishable from it being broken.

**Pre-fork servers.** multiprocessing tracks the broker in a module-level
singleton and registers no after-fork hook, so a process forked from one that
already started a broker inherits a pid that isn't its child. gunicorn and
`uvicorn --workers N` fork their workers from a supervisor, so they hit this
whenever a broker was started before the fork. sandtrap detects the resulting
`ChildProcessError`, drops the inherited bookkeeping, and lets that process
start its own broker.

## Namespace serialization

Namespaces are sent to and from the worker via `multiprocessing.Pipe` (pickle). Non-picklable values (lambdas, locks, etc.) are dropped from both input and output namespaces. A `RuntimeWarning` is emitted for each dropped input key; on the way back, `result.dropped` names them:

```python
with sandbox(Policy(), isolation="process") as sb:
    result = sb.exec("kept = 7\nhandle = lambda: 7\n")

result.namespace["kept"]  # 7
result.dropped            # ("handle",) -- a lambda does not pickle
```

A name in `dropped` is not in `namespace` -- the value could not cross the boundary -- and the tuple is what lets a caller say *which* variable is missing and why, rather than reading the absence as a bug. Under `isolation="none"`, which returns the live namespace, it is empty except after a `MemoryError` (see below).

Every returned value is pickled in the worker and unpickled in the parent, which briefly holds the message as well as the values. Pass [`keep`](sandbox.md#choosing-what-comes-back) to name the bindings you will read: the worker leaves the rest behind unpickled, and an unpicklable value outside `keep` isn't listed in `dropped`, since nothing tried to send it. `keep` bounds only the result. RPC traffic during the run (a cached value, a file written through a bridged filesystem) and what the parent allocates to receive it are not covered.

A result whose error is a `MemoryError` carries no namespace and no print snapshots, so reporting the failure never pickles what caused it. `dropped` names what was withheld. The worker then collects garbage before the next execution, so it gets the failed run's memory back.

The `modules` mapping of [per-exec modules](sandbox.md#per-exec-modules) rides the same pipe and takes the same filter, one module's attributes at a time; a dropped attribute warns as `Module attribute host.fn skipped`. A live parent-side object goes in it as an `RpcProxyMarker`, exactly as it would as a namespace entry, and the worker substitutes a proxy before the module object is built -- so the module's attribute *is* the proxy, and the agent's `host.obj.method()` reaches the real object here.

Sandbox-defined functions and classes are plain objects and pickle no better than any other locally-defined function, so they do not come back from the worker. Code an agent should be able to reuse in a later turn belongs in a module on the filesystem, which it can import again: see [VFS imports](filesystem.md).

## Spooling results to files

By default the whole result crosses the pipe as one pickled message, which the parent receives in full before it can look at any of it: a 200MB value costs the parent about 550MB (Linux) to 930MB (macOS) of peak memory. `spool=True` changes how values cross:

```python
with sandbox(Policy(), isolation="process", spool=True) as sb:
    result = sb.exec("table = load()\nsummary = describe(table)\n")

result.sizes               # {"table": 209715213, "summary": 412} -- nothing read yet
result.namespace["summary"]  # read now, from its own file
```

- **The worker writes each value to a file of its own**, streaming it: a large buffer goes from the worker's memory to the file as it is. A value whose pickle is 64KiB or less rides the pipe instead, so a result of a few numbers makes no files.
- **The parent knows every size before reading anything** (`result.sizes`), and `result.namespace` reads a value when it is first asked for. `in`, `len` and iteration read nothing; a value read once is kept and its file removed. Reading it costs the value itself, with no receive buffer: the 200MB value above costs the parent about 200MB.
- **Files of values never read are removed** when the result is let go, or when the sandbox exits; reading one after that raises `sandtrap.process.SpoolClosedError`. Read what you need while the sandbox is open.
- **Each value is pickled on its own**, so two names bound to one object come back as two copies.

The directory is created for the sandbox, mode 0700, in the system temporary directory; `spool="/some/dir"` creates it there instead (`/dev/shm` keeps it in memory on Linux). The parent unpickles what is in it, so it must stay out of the sandboxed code's reach: a spool directory (or, with `spool=True`, the system temporary directory) at or under an `IsolatedFS` root is refused at construction with `ValueError`. The parent reads only regular files the worker named in its reply, never through a link. Under kernel isolation with an `IsolatedFS` root, Landlock and Seatbelt keep this one directory writable alongside the root.

Spooling covers the result namespace. Print snapshots and the error still ride the pipe, and so does what the code sends the host while it runs (RPC calls, bridged filesystem writes). In-process sandboxes ignore `spool`: their result holds the values themselves.

## Cross-process resources via RPC

The namespace is pickled into the worker, so any container that holds host-side state (database connections, caches with threading locks, file handles) can't cross the boundary intact. Sandtrap provides a worker-to-parent RPC channel for these cases.

Register a handler with the sandbox and inject a placeholder marker into the namespace:

```python
from sandtrap import sandbox, Policy, RpcProxyMarker

# Host-side state that the agent should be able to read/write
store = {}

def store_handler(method, args, kwargs):
    if method == "get":
        return store.get(args[0])
    if method == "set":
        store[args[0]] = args[1]
        return None
    raise AttributeError(method)

with sandbox(
    Policy(timeout=5.0),
    isolation="process",
    rpc_handlers={"kv": store_handler},
) as sb:
    result = sb.exec(
        "kv.set('hello', 'world')\n"
        "got = kv.get('hello')\n",
        namespace={"kv": RpcProxyMarker(target="kv", methods=("get", "set"))},
    )
    assert result.namespace["got"] == "world"
    assert store == {"hello": "world"}
```

The worker substitutes the marker with an `RpcProxy` bound to its connection.  Each method call on the proxy sends an `RpcCallMsg` to the parent, the parent dispatches to the registered handler, and the return value (or exception) is shipped back as `RpcReturnMsg`.  Calls block synchronously — the worker is single-threaded so only one RPC is outstanding at a time.

Declaring `methods` lets sandboxed code discover the public methods locally.
In this example, `dir(kv)` returns `["get", "set"]` without calling the handler.
An empty tuple exposes no methods. Omitting `methods` keeps the default
Python listing of the proxy itself.

For typed wrappers, set `marker.wrapper="module:Class"`:

```python
namespace={"cache": RpcProxyMarker(target="cache", wrapper="agex.cache:RemoteCache")}
```

The worker imports the named class on receipt and instantiates `Class(proxy, *marker.init_args)`.  Resolution failures fall back to the bare `RpcProxy` so the agent gets *something* callable rather than a hard worker-crash.

Limitations to keep in mind:
- The proxy is bound to its worker's connection and can't be pickled — `RpcProxy.__reduce__` raises so it's dropped from result namespaces cleanly.
- Args and return values must pickle.  Things that don't (file handles, thread locks, etc.) need the handler to translate them into something serializable on its own.
- Each call is one IPC round-trip; not free, but order-of-microseconds for small payloads.  Hot loops over thousands of calls warrant a batched method on the handler.
- Re-entrancy isn't supported — a handler must not itself trigger an RPC back into the worker (would deadlock the single-reader loop).

Functions and modules the policy grants need none of this: they are injected during `exec()` on the worker's own side and never travel through the namespace pipe.
