"""Tests for ``cancel(grace=...)``: a cancel that kills the worker of an
execution still running a moment later."""

from __future__ import annotations

import math
import re
import sys
import threading
import time

import pytest

from sandtrap import (
    IsolationUnavailable,
    Policy,
    RpcProxyMarker,
    StCancelled,
    sandbox,
)

ISOLATIONS = ("process", "kernel")

# Killing and reaping a worker, on a loaded CI machine.
SLACK = 3.0

# Minutes inside one C call: a regex that backtracks for as good as ever.
STUCK = "import re\nre.match('(a+)+$', 'a' * 60 + 'b')\nok = True"


class Slow:
    """A host-time registration: its calls run in the worker."""

    def wait(self, seconds: float) -> str:
        time.sleep(seconds)
        return "done"


def _sandbox(isolation="process", **kwargs):
    policy = Policy(timeout=30.0)
    policy.module(re)
    policy.module(time)
    policy.cls(Slow, name="Slow", host_time=True)
    try:
        return sandbox(policy, isolation=isolation, **kwargs)
    except IsolationUnavailable as e:
        pytest.skip(f"kernel isolation unavailable: {e}")


def _cancelled(sb, source, *, after=0.3, graces=(0.3,), **kwargs):
    """Run ``source``, cancelled ``after`` seconds in with each grace;
    the result and how long after the cancels it came."""
    at = []

    def cancel():
        at.append(time.monotonic())
        for grace in graces:
            sb.cancel(grace=grace)

    timer = threading.Timer(after, cancel)
    timer.start()
    try:
        result = sb.exec(source, **kwargs)
        ended = time.monotonic()
    finally:
        timer.join()
    return result, ended - at[0]


def _timers():
    return [t for t in threading.enumerate() if t.name == "sandtrap-cancel"]


@pytest.mark.parametrize("isolation", ISOLATIONS)
def test_code_stuck_in_a_c_call_is_killed_after_the_grace(isolation):
    with _sandbox(isolation) as sb:
        result, took = _cancelled(sb, STUCK)
        assert isinstance(result.error, StCancelled)
        assert "0.3s later, so its worker was killed" in str(result.error)
        assert "ok" not in result.namespace
        assert 0.3 <= took < 0.3 + SLACK
        again = sb.exec("x = 1 + 1")
        assert again.error is None
        assert again.namespace["x"] == 2
        assert sb.generation == 2


def test_code_that_stops_in_time_keeps_its_worker_and_output():
    with _sandbox() as sb:
        result, took = _cancelled(
            sb, "print('before')\nwhile True: pass", graces=(20.0,)
        )
        assert isinstance(result.error, StCancelled)
        assert "killed" not in str(result.error)
        assert result.stdout == "before\n"
        assert took < SLACK
        assert sb.exec("x = 1").error is None
        assert sb.generation == 1
    assert not _timers()


def test_no_grace_never_kills():
    with _sandbox() as sb:
        result, took = _cancelled(
            sb, "h.wait(1.5)\nok = True", graces=(None,), namespace={"h": Slow()}
        )
        assert took > 1.0
        assert "killed" not in str(result.error)
        assert sb.worker_alive


def test_a_grace_of_zero_kills_at_once():
    with _sandbox() as sb:
        result, took = _cancelled(sb, STUCK, graces=(0,))
        assert isinstance(result.error, StCancelled)
        assert took < SLACK


@pytest.mark.parametrize("graces", [(20.0, 0.3), (0.3, 20.0), (0.3, None)])
def test_the_earliest_kill_stands(graces):
    with _sandbox() as sb:
        result, took = _cancelled(sb, STUCK, graces=graces)
        assert isinstance(result.error, StCancelled)
        assert "0.3s later" in str(result.error)
        assert took < 0.3 + SLACK


def test_a_grace_does_not_reach_the_next_execution():
    with _sandbox() as sb:
        result, _ = _cancelled(sb, "while True: pass", graces=(0.5,))
        assert isinstance(result.error, StCancelled)
        after = sb.exec("h.wait(1.2)\nok = True", namespace={"h": Slow()})
        assert after.error is None
        assert after.namespace["ok"] is True
        assert sb.generation == 1


def test_a_cancel_with_nothing_running_does_nothing():
    with _sandbox() as sb:
        sb.cancel(grace=0)
        assert not _timers()
        assert sb.exec("x = 1").error is None
        assert sb.generation == 1
    sb.cancel(grace=0)  # nor once it is shut down


def test_a_cancel_while_the_worker_starts_ends_the_execution():
    """The signal reaches no execution then: the code must not run as if
    nothing had been said."""
    ran = []

    def prepare(sb):
        if sb.generation == 2:
            sb.cancel()

    class Host:
        def note(self):
            ran.append(1)

    with _sandbox(
        on_worker_start=prepare,
        rpc_handlers={"host": lambda method, args, kwargs: Host().note()},
    ) as sb:
        _cancelled(sb, STUCK, graces=(0,))
        note = {"host": RpcProxyMarker(target="host")}
        result = sb.exec("host.note()", namespace=note)
        assert isinstance(result.error, StCancelled)
        assert ran == []
        assert sb.exec("host.note()", namespace=note).error is None
        assert ran == [1]


def test_a_worker_killed_during_an_rpc_call_ends_once_the_handler_returns():
    with _sandbox(
        rpc_handlers={"host": lambda method, args, kwargs: time.sleep(1.0)}
    ) as sb:
        result, took = _cancelled(
            sb,
            "host.work()\nok = True",
            graces=(0.1,),
            namespace={"host": RpcProxyMarker(target="host")},
        )
        assert isinstance(result.error, StCancelled)
        assert 0.5 < took < 1.0 + SLACK
        assert sb.exec("x = 1").error is None


def test_a_deadline_still_stands_after_a_cancel():
    with _sandbox() as sb:
        result, took = _cancelled(sb, STUCK, graces=(20.0,), deadline=0.8)
        assert type(result.error).__name__ == "StDeadline"
        assert took < 0.8 + SLACK
    assert not _timers()


@pytest.mark.skipif(sys.platform != "linux", reason="supervision needs Linux")
def test_a_supervised_worker_is_killed_with_its_tree():
    with _sandbox(supervise_tree=True) as sb:
        result, took = _cancelled(sb, STUCK)
        assert isinstance(result.error, StCancelled)
        assert took < 0.3 + 1.0 + SLACK
        assert sb.exec("x = 1").error is None
        assert sb.drain().status == "confirmed"


@pytest.mark.parametrize("grace", [-1, math.inf, math.nan])
def test_a_bad_grace_is_refused(grace):
    with _sandbox() as sb:
        with pytest.raises(ValueError, match="grace"):
            sb.cancel(grace=grace)


@pytest.mark.parametrize("grace", [True, False, "1"])
def test_a_grace_that_is_no_number_is_refused(grace):
    with _sandbox() as sb:
        with pytest.raises(TypeError, match="grace"):
            sb.cancel(grace=grace)


def test_in_process_there_is_no_worker_to_kill():
    sb = _sandbox("none")
    with pytest.raises(ValueError, match="process or kernel isolation"):
        sb.cancel(grace=1.0)
    # refused before it cancels anything
    assert sb.exec("x = 1").error is None
