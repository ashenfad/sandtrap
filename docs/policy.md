# Policy & Registration

The `Policy` object defines what sandboxed code is allowed to access. The sandbox starts with no access to external libraries, modules, or host functions -- you register exactly what you want to expose.

## Policy options

```python
from sandtrap import Policy

policy = Policy(
    timeout=30.0,        # wall-clock seconds (default 30, None to disable)
    tick_limit=None,     # max checkpoint ticks (None to disable)
    memory_limit=None,   # MB of additional RSS headroom (None to disable)
    max_stdout=None,     # max chars of captured stdout and stderr (None for unlimited)
    stdout_keep="tail",  # past max_stdout keep the "tail", or both "ends"
    allow_network=False, # allow socket operations (default False)
)
```

### Per-execution environment variables

If the policy already grants the standard `os` module, passing
`environ=` to `exec` or `aexec` supplies a private dictionary for
`os.environ` and `os.getenv` for that call. This also works inside
workspace modules and isolated workers.

```python
import os
from sandtrap import Policy, sandbox

policy = Policy()
policy.module(os, include=("getcwd",))
with sandbox(policy) as sb:
    result = sb.exec("import os; print(os.getenv('COLOR'))", environ={"COLOR": "green"})
```

Pass string keys and values. The mapping starts with only those entries.
Changing a value affects subsequent reads within this execution. The
caller's mapping and process environment stay unchanged. Omitting
`environ` preserves the existing policy. This feature covers direct reads
by sandbox code. Libraries executing their own trusted Python continue
to use their usual process environment.

### Script exit status

Passing `argv` or `stdin` to an execution provides a synthetic `sys` with
`argv`, `stdin`, `stdout`, and `stderr`. Host helpers can call
`sandtrap.current_sys()` to obtain this object, or `None` when unavailable.

With `Policy(allow_exit=True)`, the synthetic module also exposes
`sys.exit()`. It unwinds the script through context managers and finally
blocks. The worker remains available for the next call. An explicit exit
sets `result.exit_code` to the integer passed, zero if omitted or `None`,
or one for other values, whose text goes to captured stderr. The exit
itself leaves `result.error` unset. Ordinary calls have `exit_code=None`.

### max_stdout and stdout_keep

`max_stdout` caps how much of stdout and of stderr an execution captures. Past it, `stdout_keep="tail"` (the default) keeps the most recent `max_stdout` characters after a `... [earlier output truncated]` marker. `stdout_keep="ends"` keeps the first half and the last half, with a marker counting what was left out between them:

```
line 0
line 1
... [12345 characters omitted] ...
line 998
line 999
```

The start says what a run was doing and the end how it finished; the tail alone loses the first. Either way, the captured text never grows past the cap, however much the code writes, and a write costs what it writes.

### timeout vs tick_limit

`timeout` is wall-clock time. It protects the host from runaway sandboxes but penalizes I/O wait time (LLM calls, sub-agent delegation, etc.).

`tick_limit` counts Python-level control flow steps -- each loop iteration, function entry, and comprehension step is one tick. It's deterministic and I/O-agnostic: waiting 30 seconds on a network call costs zero ticks. C-extension work (numpy, pandas, json) also costs zero ticks since it doesn't hit Python checkpoints.

For agent workloads, a generous `timeout` (safety net) plus a tighter `tick_limit` (abuse prevention) is recommended.

The timeout bounds the code, not the host it calls. Time inside a call to a registration marked `host_time=True` (on `fn`, `cls`, `module`, or a `MemberSpec`) doesn't count against it, and under process isolation neither does an RPC to the parent. Mark the host's own objects, where a call may wait on an LLM or a sub-agent, not libraries: the sandbox can't tell the two apart, and a library's work is the code's. While a host call is outstanding the clock is paused, so code the host calls back into is bounded by `tick_limit` and `cancel()` rather than the timeout. Embedder code can mark a block the same way with `sandtrap.host_time()`. Under process isolation the parent's wait for an unresponsive worker stops with the clock, so a long host call in the worker is not mistaken for a hung one.

Both are checked at checkpoints, and so is `sandbox.cancel()`. In-process that makes them cooperative: nothing interrupts a call while it is running (a granted `time.sleep` aside, which checks for a cancel and the timeout every 50 ms as it waits), so a long C call (a `pandas` merge over a huge frame) or a catastrophic regex holds the thread until it returns and the timeout fires only at the next checkpoint after that. Treat an in-process `timeout` as best-effort between checkpoints; `isolation="process"` is what puts the code in a worker the host can actually kill. `memory_limit` is checkpoint-checked too, but on Linux it additionally installs an `RLIMIT_AS` cap the kernel enforces mid-call (see [Memory limits](security.md#memory-limits)); on macOS and Windows it is checkpoint-only.

## Registering functions

```python
def my_helper(x):
    return x * 2

policy.fn(my_helper)
```

Decorator syntax:

```python
@policy.fn
def another_helper(x):
    return x + 1
```

With options:

```python
@policy.fn(name="fetch", network_access=True)
def fetch_url(url):
    ...
```

**Options**: `name` (override function name), `host_fs_access` (grant real filesystem access), `network_access` (grant network access), `host_time` (its calls don't count against the timeout; see [timeout vs tick_limit](#timeout-vs-tick_limit)).

Register functions that can be looked up by name — module-level functions,
builtins, classmethods, `functools.partial` of any of those. A **bound method or
callable instance** is deprecated here (it carries the object with it, and
crosses to a worker as a copy); see
[Exposing a live host object](#exposing-a-live-host-object).

## Registering classes

```python
policy.cls(MyClass)
```

Decorator syntax:

```python
@policy.cls
class MyClass:
    ...
```

With options:

```python
@policy.cls(constructable=False)
class MyClass:
    ...

policy.cls(MyClass, include="get_*")           # only expose get_* methods
policy.cls(MyClass, exclude="_*")              # hide private attrs (default)
policy.cls(MyClass, host_fs_access=True)       # methods get real filesystem access
```

**Options**: `name`, `constructable`, `include`, `exclude`, `configure`, `host_fs_access`, `network_access`, `host_time`.

A grant covers the host code that reading a member runs, as well as its calls:
a property getter, or a module's `__getattr__`, runs under the grants a call of
that member would get. A read that runs nothing, such as a stored value, takes
none.

## Registering modules

```python
import math

policy.module(math)
```

With filtering:

```python
import os.path

policy.module(os.path, include=("join", "basename", "dirname"))
```

Recursive registration exposes submodules:

```python
import json

policy.module(json, recursive=True)
```

**Options**: `name`, `include`, `exclude`, `configure`, `recursive`, `host_fs_access`, `network_access`, `host_time`.

## Exposing a live host object

Register the object's **class**, and bind the instance in the exec namespace:

```python
policy.cls(Service, include=("query", "describe"))

with sandbox(policy) as sb:
    sb.exec("rows = service.query('select 1')", namespace={"service": my_service})
```

The class registration carries the policy — member filters, and per-member
privileges via `configure` — while the instance itself never enters the policy.
Both halves matter:

- **The class crosses by name.** Classes pickle by reference, so the policy
  stays portable to a worker that wasn't forked from this process
  (`isolation="process"` / `"kernel"`; see
  [Process Sandbox](process.md) and [the forkserver design notes](forkserver-design.md)).
- **The instance crosses per call**, as a namespace value in-process, or as an
  RPC marker under process isolation — so the live object stays where it is.

A **narrowing wrapper** is the alternative: hand the sandbox a small class that
exposes only what you want, and skip the filters. That works, with one thing it
cannot do — a wrapper cannot grant itself network or host-filesystem access.
Privilege elevation comes from the policy registration and nowhere else, so a
method that has to make a real network call on the sandbox's behalf needs
`network_access=True` on the registration (or a `MemberSpec`), whatever the
object's shape.

Two limits worth knowing. Filters apply to the **bound object**, not to whatever
its methods return — a returned object gets the default rules unless its own
class is registered. And under process/kernel isolation the RPC bridge carries
**method calls only**, so an attribute grant like `include=("token",)` resolves
in-process but has nothing to deliver across a worker boundary.

> **Deprecated:** `policy.module(my_service, name="service")` registered a live
> object directly. It still works and now warns; it will be removed in 0.4.0.
> Under `isolation="process"`/`"kernel"` it never did what it looked like —
> fork handed the worker a **copy**, so mutations never reached the host object
> — and it makes the policy unpicklable, which blocks non-forked workers
> entirely. Migrate to the class registration above. Note that `import service`
> stops working for a live object: bind the name in the namespace instead.
> The same applies to `policy.fn(my_service.query)` — register the class and
> bind the instance rather than registering a bound method.

## Checking a policy is portable

`isolation="process"` / `"kernel"` send the policy to a worker that inherits no
memory, so every registration has to be reachable by name. `sandbox()` checks
at construction and raises `StPolicyNotPortable` — listing *every* problem, not
just the first, because a policy that can't be serialized is a configuration
mistake and you can only act on it where you wrote it.

`Policy.check_picklable()` runs the same check on demand, returning a list of
`PolicyProblem` — empty means portable:

```python
for problem in policy.check_picklable():
    print(problem)          # "'rec' (live-object grant): ... Register the class ..."

assert not policy.check_picklable()   # in a test, so drift fails in CI
```

Each carries `kind`, `name`, `detail`, and `remedy` separately if you want to
format them yourself.

Two things it can't decide for you: whether a class defined in `__main__` will
resolve (that depends on your entry point being import-safe — see
[Process Sandbox](process.md#what-the-default-costs-and-what-it-requires)), and
whether a value that crosses *by value* should have.

What crosses, and what doesn't:

| crosses by name | doesn't cross |
|---|---|
| module grants (re-imported in the worker) | lambdas and closures |
| module-level functions | bound methods, callable instances |
| classes defined at module level | classes defined inside a function |
| | modules built at runtime |
| | callable `include` / `exclude` predicates |
| | live objects (see the deprecation above) |

The check reasons about **importability**, not just picklability: a module
assembled at runtime pickles happily and then fails to load on the other side,
which is a much worse place to find out.

The escape hatch is `sandbox(..., start_method="fork")`, which inherits memory
so nothing needs to serialize — at the cost of the deadlock hazard described in
[Process Sandbox](process.md#why-not-fork).

## Pattern filtering

`include` and `exclude` accept:

- A glob string: `"get_*"`
- An iterable of globs: `("_*", "*._*")`
- A callable predicate: `lambda name: name.startswith("safe_")`

Defaults: `include="*"` (everything), `exclude="_*"` (private attributes hidden).

On unregistered objects, sandbox code can call single-underscore methods
such as `self._save()` defined in the same execution or its workspace
modules. This includes static and class methods. The gate binds the
function directly from the class, leaving private data, properties, and
host methods blocked. Private writes and deletions remain blocked.

`__name__`, `__qualname__`, `__module__`, and `__doc__` are exempt from both:
they name the registered class or module itself rather than selecting a member
of it, so `Widget.__name__` reads even under `include=("ping",)`. The exemption
grants the *name*, not a call into your code: the read is resolved statically
and refused unless the answer is a string your object already stores or one a
builtin type keeps in its own slot, so a registered class that computes
`__name__` through a metaclass property answers nothing and the property is
never invoked. `__doc__` may also answer `None`, which is what an object with
no docstring has; `__name__`, `__qualname__`, and `__module__` are strings or
they raise.

Patterns **without** a dot match the bare member name. Patterns
**with** a dot match owner-qualified names:

- `"DataFrame.eval"` — class-qualified; checked against every class in
  the object's MRO, so a pattern naming a base class covers subclasses.
- `"numpy.random.seed"`, `"pandas.core*"` — module-path-qualified;
  also applied to `import pandas.core.frame` under a recursive
  registration.

Callable predicates receive bare member names only.

A filter holds for a member however it is reached: on an instance, on the
class (`DataFrame.to_pickle(df, path)`), and through a class that sandboxed
code derives from the registered one, `super()` included. An override in the
derived class is the sandbox's own.

Filters on a `recursive=True` registration apply to its submodules
too — `policy.module(numpy, recursive=True, exclude=("_*", "*._*",
"numpy.random.seed"))` blocks `numpy.random.seed` by attribute access
and by `from numpy.random import seed` alike. Bare excludes gate the
terminal segment of submodule imports as well (the default `"_*"`
blocks `import numpy._core`).

A registration covers a library's own submodules, not the other modules it
imports. With `policy.module(matplotlib, recursive=True)`, sandboxed code can't
use `matplotlib.subprocess`, in any form, unless `subprocess` is registered
too. If a library re-exports a module from another package, register that
package: `plotly.colors.qualitative` needs `_plotly_utils.colors`.

## Per-member overrides

Use `MemberSpec` in the `configure` dict for fine-grained control:

```python
from sandtrap import MemberSpec

policy.module(
    my_module,
    configure={
        "write_file": MemberSpec(host_fs_access=True),
        "fetch": MemberSpec(network_access=True),
    },
)
```
