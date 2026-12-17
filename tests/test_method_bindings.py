"""Method replacement is a trusted, execution-local operation."""

import asyncio
from contextvars import copy_context

import pytest

from sandtrap import (
    Policy,
    RpcProxyMarker,
    Sandbox,
    VirtualFS,
    override_methods,
    sandbox,
)
from sandtrap.clock import current_clock


class Store:
    class Model:
        pass

    def __init__(self, value):
        self.value = value

    def read(self):
        return self.value


def run_with(fn, **replacements):
    with override_methods(replacements):
        return fn()


def policy():
    p = Policy()
    p.fn(run_with)
    p.allow_method_overrides("db", module="host")
    return p


@pytest.mark.parametrize("isolation", ["none", "process"])
def test_class_attributes_keep_their_identity_during_overrides(isolation):
    with sandbox(policy(), isolation=isolation) as sb:
        result = sb.exec(
            """
from host import db

def check():
    class Row(db.Model):
        pass
    assert isinstance(Row(), db.Model)
    assert db.Model is expected
    return db.read()

class Fake:
    def read(self):
        return "fake"

assert check() == "real"
assert run_with(check, db=Fake()) == "fake"
assert check() == "real"
""",
            namespace={"expected": Store.Model},
            modules={"host": {"db": Store("real")}},
            keep=(),
        )
    assert result.error is None, result.error


@pytest.mark.parametrize("isolation", ["none", "process"])
def test_warm_imports_and_cached_methods_across_requests(isolation):
    fs = VirtualFS({})
    fs.write(
        "/helper.py",
        b"""\
from host import db as store
import host
saved = store.read
calls = []
def report():
    calls.append(1)
    return saved(), host.db.read(), len(calls)
""",
    )
    calls = []

    def handle(method, args, kwargs):
        calls.append(method)
        return "real"

    if isolation == "process":
        db = RpcProxyMarker("database", methods=("read",))
    else:
        db = Store("real")

    with sandbox(
        policy(),
        isolation=isolation,
        filesystem=fs,
        rpc_handlers={"database": handle} if isolation == "process" else None,
    ) as sb:
        result = sb.exec(
            """
import helper
class Fake:
    def __init__(self, value):
        self.value = value
    def read(self):
        return self.value

def inner():
    assert helper.report() == ("B", "B", 2)
    raise ValueError("boom")

def outer():
    assert db.read() == "A"
    assert helper.report() == ("A", "A", 1)
    try:
        run_with(inner, db=Fake("B"))
    except ValueError as exc:
        assert str(exc) == "boom"
    else:
        assert False
    return helper.store.read

saved = run_with(outer, db=Fake("A"))
assert saved() == "real"
assert helper.report() == ("real", "real", 3)
assert db.read() == "real"
""",
            namespace={"db": db},
            modules={"host": {"db": db}},
            keep=(),
        )
        assert result.error is None, result.error
        second = sb.exec(
            "from host import db\nv = db.read()", modules={"host": {"db": db}}
        )
        assert second.error is None
        assert second.namespace["v"] == "real"
    if isolation == "process":
        assert calls == ["read"] * 5


def test_registration_and_scope_validation():
    p = policy()
    with pytest.raises(ValueError, match="module"):
        p.allow_method_overrides("db", module="a.b")
    with pytest.raises(ValueError, match="Conflicting"):
        p.allow_method_overrides("db", module="another")
    with pytest.raises(ValueError, match="name"):
        p.allow_method_overrides("a.b")
    with pytest.raises(RuntimeError, match="No active"):
        run_with(lambda: None, db=Store("fake"))
    p.allow_method_overrides("second")
    sb = Sandbox(p)
    obj = Store("real")
    for stmt, ns, message in [
        ("run_with(db.read, typo=db)", {"db": obj}, "Unknown"),
        ("run_with(db.read, second=db)", {"db": obj}, "Unknown"),
        ("run_with(db.read, db=db)", {"db": obj}, "replacement"),
        ("run_with(db.read, db=None)", {"db": obj, "second": obj}, "Multiple"),
    ]:
        result = sb.exec(stmt, namespace=ns)
        assert isinstance(result.error, ValueError)
        assert message in str(result.error)


class Restricted:
    def read(self):
        return "unreachable"


def test_checks_both_receivers_and_does_not_transfer_host_time():
    class Check:
        def read(self):
            return current_clock.get().paused

    class Host(Check):
        pass

    p = policy()
    p.cls(Restricted, exclude=("read",))
    p.cls(Host, host_time=True)
    sb = Sandbox(p)
    for original, replacement in [(Host(), Restricted()), (Restricted(), Check())]:
        result = sb.exec(
            "run_with(lambda: db.read(), db=fake)",
            namespace={"db": original, "fake": replacement},
        )
        assert isinstance(result.error, AttributeError)
    result = sb.exec(
        "v = db.read(), run_with(db.read, db=fake), db.read()",
        namespace={"db": Host(), "fake": Check()},
    )
    assert result.error is None
    assert result.namespace["v"] == (True, False, True)


def test_copied_context_cannot_use_expired_override_or_hit_the_real_method():
    p = policy()

    @p.fn
    def probe(read):
        with override_methods({"db": Store("fake")}):
            ctx = copy_context()
            assert ctx.run(read) == "fake"
        with pytest.raises(RuntimeError, match="ended"):
            ctx.run(read)
        return read()

    result = Sandbox(p).exec("v = probe(db.read)", namespace={"db": Store("real")})
    assert result.error is None
    assert result.namespace["v"] == "real"


def test_concurrent_tasks_have_independent_overrides():
    p = policy()

    @p.fn
    async def check(read):
        async def task(name):
            with override_methods({"db": Store(name)}):
                await asyncio.sleep(0)
                return read()

        return await asyncio.gather(task("a"), task("b")), read()

    result = asyncio.run(
        Sandbox(p).aexec("v = await check(db.read)", namespace={"db": Store("real")})
    )
    assert result.error is None
    assert result.namespace["v"] == (["a", "b"], "real")


def test_async_child_cannot_extend_the_parent_scope():
    p = policy()

    @p.fn
    async def probe(read):
        ready = asyncio.Event()
        resume = asyncio.Event()

        async def child():
            with override_methods({}):
                ready.set()
                await resume.wait()
                return read()

        with override_methods({"db": Store("fake")}):
            task = asyncio.create_task(child())
            await ready.wait()
        resume.set()
        with pytest.raises(RuntimeError, match="ended"):
            await task
        return read()

    result = asyncio.run(
        Sandbox(p).aexec("v = await probe(db.read)", namespace={"db": Store("real")})
    )
    assert result.error is None
    assert result.namespace["v"] == "real"


def test_module_only_binding_and_unrelated_objects_are_independent():
    p = policy()
    p.allow_method_overrides("other")
    result = Sandbox(p).exec(
        """
from host import db
def check():
    return db.read(), other.read(), plain.read(), db.value
def nested():
    return run_with(check, other=Store("second"))
v = run_with(nested, db=Store("first"))
""",
        namespace={"Store": Store, "plain": Store("plain"), "other": Store("other")},
        modules={"host": {"db": Store("original")}},
    )
    assert result.error is None
    assert result.namespace["v"] == ("first", "second", "plain", "original")


def test_method_cannot_be_reused_in_another_execution():
    sb = Sandbox(policy())
    ns = sb.exec(
        "read = db.read\ndef lookup(): return db.read()", namespace={"db": Store("old")}
    ).namespace
    saved = ns["read"]
    for callback in (saved, ns["lookup"]):
        with pytest.raises(RuntimeError, match="outside"):
            callback()
    result = sb.exec(
        "run_with(saved, db=fake)",
        namespace={"db": Store("new"), "fake": Store("fake"), "saved": saved},
    )
    assert isinstance(result.error, RuntimeError)
