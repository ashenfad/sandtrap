"""Patterns read attributes through the gate, and otherwise match as Python's do."""

import asyncio
import sys
import textwrap

import pytest

from sandtrap import Policy, Sandbox, StValidationError, sandbox


class Robot:
    x = 1
    _secret = 2

    def bad(self):
        return "ran"


class Holder:
    pass


class Meta(type):
    def __instancecheck__(cls, obj):
        return True


class Anything(metaclass=Meta):
    pass


HOLDER = Holder()


def holder():
    return HOLDER


@pytest.fixture
def policy():
    policy = Policy(timeout=10)
    policy.cls(Robot, exclude=("_*", "bad"))
    policy.cls(Holder)
    policy.cls(Anything)
    policy.fn(holder)
    return policy


@pytest.fixture
def run(policy):
    def run(code, **kwargs):
        return Sandbox(policy, **kwargs).exec(textwrap.dedent(code))

    return run


REFUSED = {
    "excluded": "match Robot():\n case Robot(bad=f): x = f()",
    "private": "match Robot():\n case Robot(_secret=f): x = f",
    "globals": "match (lambda: 1):\n case object(__globals__=g): x = g",
    "class": "match 1:\n case int(__class__=c): x = c",
    "match_args": (
        "class R(Robot):\n __match_args__ = ('bad',)\nmatch R():\n case R(f): x = f()"
    ),
    "nested": "match [{'k': Robot()}]:\n case [{'k': Robot(bad=f)}]: x = f()",
    "alternative": "match Robot():\n case 1 | Robot(bad=_): x = 1",
    "not first": (
        "match Robot():\n case Robot(x=2): x = 0\n case Robot(bad=f): x = f()"
    ),
    "any class": "match Robot():\n case Anything(bad=f): x = f()",
    "class body": "class C:\n match Robot():\n  case Robot(bad=f): x = f()",
}


@pytest.mark.parametrize("code", REFUSED.values(), ids=REFUSED)
@pytest.mark.parametrize("isolation", ["none", "process"])
def test_a_pattern_reads_nothing_the_gate_refuses(policy, code, isolation):
    with sandbox(policy, isolation=isolation) as sb:
        result = sb.exec(code)
    assert isinstance(result.error, AttributeError)
    assert "is not accessible on" in str(result.error)
    assert "x" not in result.namespace


def test_a_refusal_names_the_line_of_the_pattern(run):
    result = run("""\
        r = Robot()
        match r:
            case 1:
                pass
            case Robot(bad=f):
                pass
        """)
    assert "(line 5)" in str(result.error)


def test_an_attribute_that_is_not_there_is_no_match(run):
    result = run("""\
        match Robot():
            case Robot(nope=1):
                x = "matched"
            case Robot(x=v):
                x = v
        """)
    assert result.error is None
    assert result.namespace["x"] == 1


def test_str_format_from_a_pattern_is_the_safe_one(run):
    result = run("match '{0.__class__}':\n case str(format=f): x = f(1)")
    assert result.error is not None


def test_dotted_names_in_patterns(run):
    # these did not compile: a dotted name becomes a call to the gate
    result = run("""\
        class NS:
            ONE = 1
            R = Robot
        out = []
        for s in (1, Robot(), {1: 2}, 5):
            match s:
                case NS.ONE: out.append("one")
                case NS.R(): out.append("robot")
                case {NS.ONE: v}: out.append(v)
                case _: out.append("other")
        """)
    assert result.error is None
    assert result.namespace["out"] == ["one", "robot", 2, "other"]


SAME_AS_PYTHON = {
    "positions and names": """
        match P(1, P(2, 3)):
            case P(a, P(y=b)): out = (a, b)
        """,
    "a builtin binds the subject": """
        out = []
        for s in (True, 5, "a", 1.5, [1], {"k": 1}):
            match s:
                case bool(b): out.append(("bool", b))
                case int(i): out.append(("int", i))
                case str(t) | list([t]): out.append(("text", t))
                case dict({"k": k, **rest}): out.append((k, rest))
                case _: out.append(None)
        """,
    "a guard sees the names": """
        out = []
        for s in (P(1), P(2)):
            match s:
                case P(x=v) if v > 1: out.append(v)
                case P() as whole if (w := whole.x): out.append(-w)
        """,
    "names stay bound when the guard fails": """
        match P(1):
            case P(x=v) if False: pass
        out = v
        """,
    "names stay unbound when the pattern fails": """
        v = "before"
        match P(1, 2):
            case P(x=v, y=3): pass
        out = v
        """,
    "a star in the middle": """
        match [P(1), 2, 3, P(4)]:
            case [P(a), *mid, P(b)]: out = (a, mid, b)
        """,
    "text is not a sequence": """
        match "ab":
            case [str(a), str(b)]: out = "sequence"
            case str(s): out = s
        """,
    "a class body": """
        class C:
            local = P
            match P(1):
                case local(x=v): found = v
        out = C.found
        """,
    "a generator and a closure": """
        def gen(items):
            for item in items:
                match item:
                    case P(x=v):
                        yield (lambda: v)()
        out = list(gen([P(1), 2, P(3)]))
        """,
    "global and nonlocal names": """
        g = 0
        def f():
            global g
            n = 0
            def inner():
                nonlocal n
                match P(5, 6):
                    case P(g_, n): return g_
            inner()
            match P(7):
                case P(x=g): pass
            return n
        out = (f(), g)
        """,
    "recursion": """
        def total(t):
            match t:
                case P(a, b): return total(a) + total(b)
                case int(n): return n
        out = total(P(P(1, 2), P(3, P(4, 5))))
        """,
    "too many positions": """
        try:
            match P(1):
                case P(1, 2, 3): pass
        except TypeError as e: out = str(e)
        """,
    "a name given twice": """
        try:
            match P(1):
                case P(1, x=1): pass
        except TypeError as e: out = str(e)
        """,
    "not a class": """
        K = 1
        try:
            match P(1):
                case K(x=1): pass
        except TypeError as e: out = type(e)  # the words differ by version
        """,
    "a getter that raises": """
        class B:
            @property
            def x(self): raise ValueError("boom")
        try:
            match B():
                case B(x=1): pass
        except ValueError as e: out = str(e)
        """,
}
SETUP = """
class P:
    __match_args__ = ("x", "y")
    def __init__(self, x, y=0): self.x = x; self.y = y
"""


@pytest.mark.parametrize("code", SAME_AS_PYTHON.values(), ids=SAME_AS_PYTHON)
def test_matches_as_python_does(run, code):
    code = SETUP + textwrap.dedent(code)
    python = {}
    exec(code, python)
    result = run(code)
    assert result.error is None
    assert result.namespace["out"] == python["out"]


def test_a_star_that_binds_nothing_reads_only_what_is_matched(run):
    result = run("""\
        class NoIter(list):
            def __iter__(self): raise ValueError("iterated")
        out = []
        match range(10**12):
            case [int(a), *_, int(b)]: out.append((a, b))
        match NoIter([1, 2, 3]):
            case [int(a), *_]: out.append(a)
        """)
    assert result.error is None
    assert result.namespace["out"] == [(0, 10**12 - 1), 1]


def test_match_in_async_code(policy):
    code = SETUP + textwrap.dedent("""
        async def get(v): return v
        match await get(P(1, 2)):
            case P(a, b) if await get(b) == 2: out = a
        """)
    result = asyncio.run(Sandbox(policy).aexec(code))
    assert result.error is None
    assert result.namespace["out"] == 1


@pytest.mark.parametrize(
    "case, message",
    [
        ("case Robot(x=a, y=a): pass", "multiple assignments to name 'a'"),
        ("case a: pass\n case Robot(x=1): pass", "makes remaining patterns"),
        ("case Robot(x=a) | 1: pass", "alternative patterns bind different names"),
        ("case Robot(x=1, x=2): pass", "attribute name repeated"),
    ],
)
def test_a_mistake_only_the_compiler_finds_is_still_an_error(run, case, message):
    result = run(f"match 1:\n {case}")
    assert isinstance(result.error, SyntaxError)
    assert message in str(result.error)


RESERVED = [
    "match 1:\n case __st_getattr__: pass",
    "match 1:\n case int() as __st_getattr__: pass",
    "match [1]:\n case [*__st_getattr__]: pass",
    "match {}:\n case {**__st_getattr__}: pass",
    "match 1:\n case int(real=__st_getattr__): pass",
    "try: pass\nexcept Exception as __st_getattr__: pass",
    "def f(__st_getattr__): pass",
    "def f(*, __st_getattr__): pass",
    "def f(*__st_getattr__): pass",
    "def f(**__st_getattr__): pass",
    "lambda __st_getattr__: 1",
    "def __st_getattr__(o, a): pass",
    "async def __st_getattr__(o, a): pass",
    "class __st_getattr__: pass",
    "import math as __st_getattr__",
    "from math import sin as __st_getattr__",
]
if sys.version_info >= (3, 12):
    RESERVED += [
        "def f[__st_getattr__](): pass",
        "class C[*__st_getattr__]: pass",
        "type __st_getattr__ = int",
    ]


@pytest.mark.parametrize("code", RESERVED)
def test_no_statement_binds_a_reserved_name(run, code):
    assert isinstance(run(code).error, StValidationError)


@pytest.mark.parametrize(
    "code",
    [
        "h = holder()\n*h._x, b = 1, 2",
        "h = holder()\n(a, [*h._x]) = 1, (2,)",
        "h = holder()\n[0 for h._x in [1]]",
        "h = holder()\nfor *h._x, b in [(1, 2)]: pass",
        "h = holder()\ndel (h._x, h._x)",
    ],
)
def test_no_target_sets_or_deletes_a_refused_attribute(run, code):
    HOLDER._x = "kept"
    assert run(code).error is not None
    assert HOLDER._x == "kept"


def test_nested_targets_are_set_in_order(run):
    result = run("""\
        class C: x = 0
        c = C()
        try:
            c.x, (a, b) = [1, [2]]
        except ValueError:
            first = c.x
        def later():
            yield n
            yield c.x
        n, c.x, (d, c.y), *(c.z, e) = 7, 8, later(), 9, 10
        out = (first, d, c.y, c.z, e)
        """)
    assert result.error is None
    assert result.namespace["out"] == (1, 7, 8, 9, 10)


def test_unpacking_into_attributes(run):
    result = run("""\
        class C: pass
        c = C()
        c.a, *c.rest, (c.b, d) = (i for i in (1, 2, 3, (4, 5)))
        out = (c.a, c.rest, c.b, d)
        del (c.a, [c.b])
        c.typed: int
        gone = (hasattr(c, "a"), hasattr(c, "b"), hasattr(c, "typed"))
        try:
            c.a, c.b = 1, 2, 3
        except ValueError as e:
            error = str(e)
        """)
    assert result.error is None
    assert result.namespace["out"] == (1, [2, 3], 4, 5)
    assert result.namespace["gone"] == (False, False, False)
    assert "too many values" in result.namespace["error"]
