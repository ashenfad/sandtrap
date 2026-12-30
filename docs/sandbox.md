# Sandbox Execution

The `sandbox()` factory creates a sandbox for executing Python code under a policy-controlled security model. By default (`isolation="none"`), execution is in-process, lightweight, and shares the host's memory space. For subprocess-backed execution with kernel-level isolation, see [process.md](process.md).

## Creating a sandbox

```python
from sandtrap import Policy, sandbox

policy = Policy(timeout=5.0, tick_limit=100_000)
sb = sandbox(policy)
```

**Parameters:**

- `policy` -- a `Policy` instance controlling what sandboxed code can access.
- `isolation` -- `"none"` (default), `"process"`, or `"kernel"`. See [process.md](process.md).
- `mode` -- `"raw"`, the default and the only accepted value: user-defined functions and classes come back as plain Python objects. Kept so callers that pass it explicitly keep working.
- `filesystem` -- a `FileSystem` implementation for VFS interception (see [filesystem.md](filesystem.md)).
- `snapshot_prints` -- when `True`, deep-copies `print()` arguments at call time and populates `result.prints`. Default `False`. Works with all isolation levels.
- `echo` -- `"none"` (default), `"last"`, or `"all"`. REPL/notebook-style auto-display of bare top-level expressions. See [Expression echo](#expression-echo-repl-style).

`sandbox()` takes five more that only mean something once there is a worker process, and are ignored under `isolation="none"` — so a single call can drive every rung. All are documented in [process.md](process.md#creating-a-process-sandbox):

- `start_method` -- how the worker is created (`None` picks the safest available; `"fork"` is the escape hatch for a policy that can't be serialized).
- `preload_grants` -- import granted modules into the forkserver broker so workers inherit them instead of importing their own copies.
- `rpc_handlers` -- bridge live parent-side objects into the worker.
- `allow_degraded` -- `isolation="kernel"` only; proceed with a warning rather than raising when the platform can't apply kernel restrictions.
- `close_fds` -- neutralize ambient host file descriptors in the worker.

`supervise_tree` (Linux only, with `tree_grace`) also needs a worker: it accounts for every process a worker starts, and `isolation="none"` refuses it rather than ignoring it. See [process.md](process.md#accounting-for-what-a-worker-starts).

## Context manager

`sandbox()` returns objects that support `with`:

```python
with sandbox(policy, filesystem=fs) as sb:
    result = sb.exec("x = 1")
```

Filesystem and network patches are installed once on first use and remain active for the process lifetime. They are inert when no sandbox is executing -- calls fall through to the original functions transparently.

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
import asyncio

result = asyncio.run(sb.aexec("""
import asyncio
await asyncio.sleep(0.01)
x = 42
"""))
```

### Per-exec modules

`namespace` hands code bare names. `modules` hands it whole modules, for one
call: each entry maps a module name to the attributes that module has.

```python
result = sb.exec("""
import host
from host import db

rows = db.query("select 1")
print(host.VERSION)
""", modules={"host": {"db": db, "VERSION": 3}})
```

`import host`, `from host import db`, and `host.db` all resolve, at the top
level and inside a [VFS module](filesystem.md#vfs-imports) -- workspace code
imported during the call sees the same modules the top-level code does.

The rules:

- **It lasts exactly as long as the call.** The next `exec()` gets whatever
  `modules` *it* passes and nothing else, so a pooled worker never serves one
  call's module to the next, and `import host` with no `modules` is an
  `ImportError`.
- **Every name you put there is readable**, including underscore-prefixed
  ones. The policy's include/exclude filters describe what sandboxed code may
  reach on a module you *granted*; you wrote this mapping out by hand.
- **Sandboxed code cannot write to it.** `host.db = ...`, `host.new = ...`,
  and `del host.db` all raise `AttributeError` -- a writable per-exec module
  would be a channel from one execution to the next.
- **It is import-only.** The module is not bound as a bare name and does not
  come back in `result.namespace`.
- **The name must be free.** A name the policy already grants a module under,
  or `sys`, raises `ValueError` at the call. Names are plain identifiers;
  dotted packages are not supported.

Under `isolation="process"` / `"kernel"` the mapping crosses to the worker with
the namespace, through the same picklability filter: plain data goes by value,
and a live parent-side object goes as an
[`RpcProxyMarker`](process.md#cross-process-resources-via-rpc) that the worker turns into
a proxy onto the real object.

### Scoped method overrides

A test helper can substitute a resource for one request while keeping
imported modules, their state and existing patches intact. The embedder
chooses the resources on the policy. The helper chooses the substitutes
inside the running execution.

```python
from sandtrap import Policy, Sandbox, override_methods

policy = Policy()
policy.allow_method_overrides("db", module="host")

@policy.fn
def run_with_db(handler, fake):
    with override_methods({"db": fake}):
        return handler()

class Database:
    def rows(self):
        return ["original"]

result = Sandbox(policy).exec("""
from host import db
read = db.rows

class Fake:
    def rows(self):
        return ["test"]

before = read()
during = run_with_db(read, Fake())
after = read()
""", modules={"host": {"db": Database()}})

assert result.error is None
assert result.namespace["during"] == ["test"]
assert result.namespace["before"] == result.namespace["after"] == ["original"]
```

- `policy.allow_method_overrides("db", "mailer")` selects named inputs
  from `namespace`. Adding `module="host"` also selects those names from
  `modules["host"]`. Use the same logical resource under both spellings.
  A worker can create a separate proxy for each spelling.
- `override_methods(mapping)` runs in trusted code in the executing
  process. For process isolation, register an importable helper that
  runs in the worker. The fake can stay there. The caller in the
  parent process has no active override scope.
- The mapping applies to public callable attributes read through the
  sandbox's attribute checks. Class-valued attributes keep their usual
  behavior even though classes are callable. Aliases of the same receiver
  participate.
  Unknown bindings, two binding names for the same receiver, and using
  a registered receiver as a replacement raise `ValueError` on override.
  The original attribute must be accessible. Its lookup can run a
  getter. The replacement goes through its own policy checks and gets
  only its own grants.
- A saved method such as `read = db.rows` picks up the active override
  when called. An earlier result such as `snapshot = db.rows()` keeps
  its value. Data attributes, operators and calls made directly by host
  code keep their usual behavior. A scope cannot undo writes or reset
  module globals.
- Nested scopes inherit outer substitutions and restore them on exit,
  including exceptions. Async tasks inherit the context at creation.
  Finish child work inside the scope. A call through a copied context
  whose scope has expired raises `RuntimeError`, as does invoking a
  saved method outside its execution. Keep the scope open through
  any awaits in the handler.

## ExecResult

Both `exec()` and `aexec()` return an `ExecResult`:

| Field | Type | Description |
|-------|------|-------------|
| `namespace` | `dict[str, Any]` | Variables defined by the sandboxed code |
| `stdout` | `str` | Captured `print` + `sys.stdout` output (see below) |
| `stderr` | `str` | Captured `sys.stderr` output (see below) |
| `error` | `BaseException \| None` | Runtime error, or `None` on success |
| `ticks` | `int` | Number of checkpoint ticks consumed |
| `prints` | `list[tuple[Any, ...]]` | Raw `print()` args, deep-copied at call time (empty unless `snapshot_prints=True`) |
| `dropped` | `tuple[str, ...]` | Names missing from `namespace`: values that could not be pickled out of a process worker ([details](process.md#namespace-serialization)), or everything withheld after a `MemoryError` |
| `sizes` | `dict[str, int]` | Each value's pickled size, known before any is read, when a process sandbox [spools](process.md#spooling-results-to-files) its results; empty otherwise |

The namespace excludes sandbox internals (`__builtins__`, `__st_*` gates, registered functions/classes, `print`). If user code reassigns a registered name (e.g., `print = 42`), the new value is included.

### Choosing what comes back

`keep` names the bindings `result.namespace` carries. Without it, every one comes back:

```python
result = sandbox.exec("rows = load()
summary = len(rows)
", keep=("summary",))
result.namespace  # {"summary": ...} -- rows stayed behind
```

Under `isolation="process"` / `"kernel"` the worker applies `keep` before pickling anything, so a scratch value the caller never reads costs no serialization and no transfer. A kept name the code never bound is simply absent, and isn't listed in `dropped`. A bare string is refused (`keep="ui"` would mean the names `u` and `i`); write `keep=("ui",)`.

`keep` bounds the result only. What the code sends the host while it runs, such as a host object's method call or a write through a [bridged filesystem](process.md#virtualfs-in-memory--bridged-over-rpc), crosses as it always does.

### stdout / stderr capture

`result.stdout` collects everything written to stdout during the execution: sandboxed `print` calls *and* host-side writes to the real `sys.stdout` made by registered library code — `df.info()` is the canonical case (it grabs `sys.stdout` internally, so the injected `print` never sees it). Both routes feed one buffer, so interleaving between `print` and library output is preserved. `result.stderr` is the same story for `sys.stderr`: the synthetic sandbox `sys.stderr` (when `stdin`/`argv` are given) plus host-side writes — `warnings.warn` output, a library's own diagnostics.

A host-side `print` to some other stream goes to that stream: `print(..., file=sys.stderr)` lands in `result.stderr`, and a print into a buffer the library formats with (as `logging` does with a traceback) stays in that buffer. Sandboxed code's own `print` refuses `file=`.

Host-side capture works by installing a router over the process's `sys.stdout`/`sys.stderr` (once, idempotent) that delegates to the active execution's buffer via a `ContextVar` and falls through to the real stream otherwise — the same pattern as the global `print` patch. Because routing is per-context rather than a global swap, concurrent executions in one process each get their own stream, and writes outside any execution reach the real streams untouched. The contextvar-propagating threading patches install alongside, so capture follows host libraries into threads they spawn.

Host callbacks invoked from inside an execution inherit its routing — their console output lands in the result. A callback that wants the operator's real console instead (progress logging, sub-agent streaming) opts out per-write:

```python
with sandtrap.passthrough_stdio():
    print("visible on the real console, not in result.stdout")
```

Caveats: code that stored a reference to the real stream *before* the router installed (e.g. a `logging.StreamHandler()` constructed at import time) bypasses capture, same as the `print` patch — and C-level writes straight to the file descriptor never see the router.

## Capturing print objects

`result.stdout` always captures formatted text. When you need the original Python objects passed to `print()`, enable `snapshot_prints`:

```python
with sandbox(Policy(timeout=5.0), snapshot_prints=True) as sb:
    result = sb.exec("""
data = [1, 2, 3]
print("result:", data)
""")

result.stdout    # 'result: [1, 2, 3]\n'
result.prints    # [('result:', [1, 2, 3])]
```

Objects are deep-copied at print time, so mutations after `print()` don't affect `result.prints`. If deep-copy fails (e.g., for objects that don't support it), the raw reference is kept instead.

`snapshot_prints` works with all isolation levels. With process isolation (`isolation="process"` or `"kernel"`), prints are pickled back with the result -- any entries that can't be pickled are silently dropped.

If code errors mid-execution, `result.prints` still contains all prints that occurred before the error.

### Rendering prints instead of copying them

A snapshot is a deep copy of everything printed: `print(df)` of a 200MB table copies it, and out of a worker pickles and sends it, whatever the host then does with it. When the host wants the printed values only to show them within a budget, `render_prints` renders each one with [reprobate](https://github.com/ashenfad/reprobate) at the moment it is printed instead:

```python
from sandtrap import PrintRendering

with sandbox(Policy(), render_prints=PrintRendering(per_print=80, limit=200)) as sb:
    result = sb.exec("rows = list(range(100_000))\nprint('rows:', rows)\n")

result.rendered_prints  # ["'rows:' [0, 1, 2, 3, 4, 5, 6, 7, ...99992 more]"]
result.print_count      # 1
```

Each `print`, echoed expression and `help()` becomes one string of at most `per_print` characters, its values sharing the budget (each at least 40). Only the first `limit` prints are rendered; the rest are counted in `result.print_count`, so the work and the memory stay bounded however much the code prints. Nothing is copied, and out of a worker only the strings cross. A value whose rendering fails is named by its type. Renderings are kept after a `MemoryError`, as stdout is. `render_prints` needs `pip install 'sandtrap[render]'`, and works alongside `snapshot_prints` or without it.

## Expression echo (REPL-style)

Agents (and people) coming from notebooks often write a bare expression -- `x` -- expecting to see its value, as at a REPL. By default sandtrap runs it silently, like a script. The `echo` option enables notebook semantics:

```python
with sandbox(Policy(timeout=5.0), echo="all") as sb:
    result = sb.exec("""
x = 41 + 1
x
print("mid", x)
'done'
""")

result.stdout    # "42\nmid 42\n'done'\n"
```

- `"none"` (default) -- script semantics, no echo.
- `"all"` -- every bare top-level expression echoes its value.
- `"last"` -- only a *final* expression statement echoes (Jupyter's `last_expr`).

Echo follows `sys.displayhook` conventions:

- **repr, not str** -- `'done'` echoes with quotes; `print` output stays raw.
- **`None` is suppressed** -- `print(x)` is itself a top-level expression whose value is `None`, so it never double-echoes; a call returning a value echoes that value.
- **Top level only** -- expressions inside functions, loops, or `if` blocks never echo.
- A leading string followed by other statements is a module docstring and is not echoed; a program that is *just* a string literal echoes like a notebook cell.

An echoed value lands in **both** output channels at its execution position, exactly as if it had been passed to a single-argument `print`: its `repr` goes to `result.stdout`, and with `snapshot_prints=True` the raw object is appended to `result.prints` as a `(value,)` tuple. Interleaving with real prints is preserved in both channels, and consumers that render `result.prints` downstream (e.g. with a budgeted renderer) handle displays and prints identically:

```python
with sandbox(Policy(timeout=5.0), echo="all", snapshot_prints=True) as sb:
    result = sb.exec("1\nprint('two')\n3")

result.stdout    # '1\ntwo\n3\n'
result.prints    # [(1,), ('two',), (3,)]
```

`echo` works with all isolation levels, and `result.stdout` remains capped by `Policy.max_stdout` -- a huge echoed repr is tail-truncated like any other output. Displayed expressions pass through the same attribute/policy gates as all other code, and each display fires a checkpoint like a `print` call.

### Per-exec override

`exec()`/`aexec()` accept their own `echo=` to override the sandbox's construction-time mode for a single call (`None`, the default, keeps it). One sandbox can serve two surfaces -- a notebook-style caller and a script-semantics caller -- without paying for two sandboxes, which under process isolation would mean two worker processes:

```python
with sandbox(Policy(timeout=5.0)) as sb:      # constructed quiet
    sb.exec("41 + 1", echo="last").stdout     # "42\n"  — REPL surface
    sb.exec("41 + 1").stdout                  # ""      — script surface
```

The override is per-call and crosses the process boundary (the worker applies it for that execution only). Invalid values raise `ValueError` host-side, before any code runs -- on the calling task for `aexec`.

## Error handling

All errors are captured on `result.error` without crashing the host:

```python
result = sandbox.exec("x = 1 / 0")
assert isinstance(result.error, ZeroDivisionError)
```

This includes validation errors (unsupported syntax, reserved names, etc.):

```python
result = sandbox.exec("from os import *")
assert isinstance(result.error, StValidationError)
```

When a validation error occurs, no code executes -- `result.namespace` is empty, `result.stdout` is `""`, and `result.ticks` is `0`.

### Sandbox errors

All sandbox-specific errors inherit from `StError`:

```
StError
├── StValidationError   # invalid AST (before execution)
├── StTimeout           # wall-clock timeout exceeded
│   └── StDeadline      # a process worker outran its hard deadline and was killed
├── StTickLimit         # tick limit exceeded
├── StCancelled         # sandbox.cancel() called
└── StLostWrite         # a file closed implicitly failed to save (also an OSError)
```

`MemoryError` (stdlib) is raised when the memory limit is exceeded. Reporting one must not cost more memory, so a result whose error is a `MemoryError` carries no namespace and no print snapshots, whatever `keep` says. `result.dropped` names what was withheld; `stdout`, `stderr` and the error with its traceback come back as usual. The execution's module is released at once rather than kept registered for the next executions.

`StLostWrite` is described under [Writes lost at an implicit close](filesystem.md#writes-lost-at-an-implicit-close).

```python
from sandtrap import StError, StValidationError, StTimeout, StTickLimit, StCancelled
```

All errors appear on `result.error`. Check `isinstance(result.error, StValidationError)` to distinguish code that was rejected before execution from code that failed at runtime.

### A budget for one execution

`exec()`/`aexec()` accept `timeout=`, which replaces the policy's wall-clock budget for that call only (`None`, the default, keeps it). It can lengthen or shorten the budget but not remove it, so only a positive, finite number of seconds is taken:

```python
result = sb.exec(setup_source, timeout=120.0)   # this call alone gets two minutes
result = sb.exec("while True: pass")            # back to the policy's
```

A callback the code hands the host keeps the budget of the execution that made it.

## Cancellation

Cancel a running execution from another thread:

```python
import threading

timer = threading.Timer(1.0, sb.cancel)
timer.start()

result = sb.exec("while True: pass")
assert isinstance(result.error, StCancelled)
```

`cancel()` is safe to call from any thread. The sandbox raises `StCancelled` at the next checkpoint.

The other in-process limits work the same way. `timeout`, `tick_limit`, and `cancel()` are checked only at checkpoints -- loop iterations, function entries, comprehension steps -- so none of them can interrupt a call that is already running. A granted `time.sleep` is different: sandboxed code gets a sleep that waits in slices of at most 50 ms and raises `StCancelled` or `StTimeout` between them. A long C call or a catastrophic regex holds the thread until it returns, and the timeout fires at the next checkpoint after that: in-process it is best-effort between checkpoints, not a deadline. `memory_limit` is the one exception, and only on Linux: there it also installs an `RLIMIT_AS` address-space cap, so the kernel can refuse an allocation and raise `MemoryError` inside a C call without waiting for a checkpoint; on macOS and Windows it is checkpoint-only like the rest (see [Memory limits](security.md#memory-limits)). `isolation="process"` is what can actually kill a runaway worker: at a [deadline](process.md#a-hard-deadline), or with [`cancel(grace=...)`](process.md#cancellation).
