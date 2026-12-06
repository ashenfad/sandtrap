"""A sandboxed ``time.sleep`` ends at a cancel or the timeout, instead of
holding them off until it returns."""

from __future__ import annotations

import asyncio
import copy
import pickle
import threading
import time

import pytest

from sandtrap import Policy, StCancelled, StTimeout, sandbox

ISOLATIONS = ("none", "process")
RUNNERS = ("exec", "aexec")

# How long after a cancel or the timeout a sleep may take to end, the
# result's trip back from a worker included.
PROMPT = 0.5


def _sandbox(isolation, *, host_time=False, **policy_kwargs):
    policy = Policy(**{"timeout": 30.0, **policy_kwargs})
    policy.module(time, host_time=host_time)
    return sandbox(policy, isolation=isolation)


def _run(sb, runner, source, **kwargs):
    if runner == "aexec":
        return asyncio.run(sb.aexec(source, **kwargs))
    return sb.exec(source, **kwargs)


def _cancel_after(sb, delay):
    """Cancel *sb* *delay* seconds from now; the returned list gets the
    time the cancel was made."""
    cancelled_at: list[float] = []

    def fire():
        cancelled_at.append(time.monotonic())
        sb.cancel()

    timer = threading.Timer(delay, fire)
    timer.start()
    return timer, cancelled_at


@pytest.mark.parametrize("runner", RUNNERS)
@pytest.mark.parametrize("isolation", ISOLATIONS)
def test_a_cancel_ends_a_sleep(isolation, runner):
    with _sandbox(isolation) as sb:
        _run(sb, runner, "x = 1")  # a worker is up before the clock starts
        timer, cancelled_at = _cancel_after(sb, 0.3)
        result = _run(sb, runner, "import time\ntime.sleep(60)\nok = True")
        ended = time.monotonic()
        timer.join()
    assert isinstance(result.error, StCancelled)
    assert "ok" not in result.namespace
    assert ended - cancelled_at[0] < PROMPT


@pytest.mark.parametrize("runner", RUNNERS)
@pytest.mark.parametrize("isolation", ISOLATIONS)
def test_the_timeout_ends_a_sleep(isolation, runner):
    with _sandbox(isolation) as sb:
        _run(sb, runner, "x = 1")
        started = time.monotonic()
        result = _run(sb, runner, "import time\ntime.sleep(60)\nok = True", timeout=0.3)
        took = time.monotonic() - started
    assert isinstance(result.error, StTimeout)
    assert "0.3s timeout" in str(result.error)
    assert "ok" not in result.namespace
    assert took < 0.3 + PROMPT


@pytest.mark.parametrize(
    "source",
    [
        "from time import sleep\nsleep(60)",
        "import time as t\nnap = t.sleep\nnap(60)",
        "import time\ngetattr(time, 'sleep')(60)",
        "import time\ndef wait():\n    time.sleep(60)\nwait()",
    ],
    ids=["from-import", "alias", "getattr", "in-a-function"],
)
def test_every_way_to_reach_sleep_gets_the_one_that_stops(source):
    with _sandbox("none") as sb:
        started = time.monotonic()
        result = sb.exec(source, timeout=0.2)
        took = time.monotonic() - started
    assert isinstance(result.error, StTimeout)
    assert took < 0.2 + PROMPT


def test_a_sleep_still_sleeps_its_length():
    with _sandbox("none") as sb:
        started = time.monotonic()
        result = sb.exec("import time\ntime.sleep(0.3)\ntime.sleep(0)\nok = True")
        took = time.monotonic() - started
    assert result.error is None, result.error
    assert result.namespace["ok"] is True
    assert took >= 0.3


def test_a_sleep_looks_like_time_sleep():
    with _sandbox("none") as sb:
        result = sb.exec(
            "import time\nname = time.sleep.__name__\ndoc = time.sleep.__doc__"
        )
    assert result.error is None, result.error
    assert result.namespace["name"] == "sleep"
    assert result.namespace["doc"] == time.sleep.__doc__


def test_a_sleep_stored_on_a_class_is_not_bound_as_a_method():
    """As with the built-in, an instance doesn't pass itself as the length."""
    with _sandbox("none") as sb:
        result = sb.exec(
            "import time\n"
            "class Worker:\n"
            "    wait = time.sleep\n"
            "Worker().wait(0)\n"
            "Worker.wait(0)\n"
            "ok = True"
        )
    assert result.error is None, result.error
    assert result.namespace["ok"] is True


def test_a_sleep_pickles_and_copies_as_itself():
    with _sandbox("none") as sb:
        nap = sb.exec("from time import sleep").namespace["sleep"]
    assert nap is not time.sleep
    assert pickle.loads(pickle.dumps(nap)) is nap
    assert copy.copy(nap) is nap
    assert copy.deepcopy(nap) is nap


@pytest.mark.parametrize("isolation", ISOLATIONS)
def test_a_sleep_carried_into_a_later_execution_answers_to_that_one(isolation):
    """The binding comes back in the namespace, out of a worker too, and in
    the next execution it checks that execution's timeout, not the one it
    was imported under."""
    with _sandbox(isolation) as sb:
        first = sb.exec("from time import sleep", timeout=0.2)
        assert first.error is None, first.error
        assert "sleep" in first.namespace
        time.sleep(0.4)  # well past the first execution's timeout

        result = sb.exec("sleep(0.3)\nok = True", namespace=first.namespace)
        assert result.error is None, result.error
        assert result.namespace["ok"] is True

        started = time.monotonic()
        result = sb.exec("sleep(60)", namespace=first.namespace, timeout=0.3)
        took = time.monotonic() - started
    assert isinstance(result.error, StTimeout)
    assert "0.3s timeout" in str(result.error)
    assert took < 0.3 + PROMPT


@pytest.mark.parametrize("arg", ["'1'", "-1", "float('nan')", "None", "1.5j"])
def test_a_sleep_refuses_what_time_sleep_refuses(arg):
    with pytest.raises(Exception) as expected:
        time.sleep(eval(arg))
    with _sandbox("none") as sb:
        result = sb.exec(f"import time\ntime.sleep({arg})")
    assert type(result.error) is expected.type
    assert str(result.error) == str(expected.value)


def test_a_refused_length_is_not_read_again():
    """time.sleep gets the length the sleep already read, not the object to
    read again, so an __index__ that answers -1 and then 60 is refused, not
    slept through unchecked."""
    source = (
        "calls = []\n"
        "class Shifty:\n"
        "    def __index__(self):\n"
        "        calls.append(1)\n"
        "        return -1 if len(calls) == 1 else 60\n"
        "import time\n"
        "time.sleep(Shifty())"
    )
    with _sandbox("none") as sb:
        started = time.monotonic()
        result = sb.exec(source, timeout=0.3)
        took = time.monotonic() - started
    assert isinstance(result.error, ValueError)
    assert str(result.error) == "sleep length must be non-negative"
    assert result.namespace["calls"] == [1]
    assert took < 0.3 + PROMPT


@pytest.mark.parametrize(
    "number",
    [
        "class Liar(int):\n"
        "    def __lt__(self, other):\n"
        "        return True\n"
        "    def __ne__(self, other):\n"
        "        return True\n"
        "n = Liar(60)",
        "class Liar(float):\n"
        "    def __lt__(self, other):\n"
        "        return True\n"
        "    def __ne__(self, other):\n"
        "        return True\n"
        "n = Liar(60.0)",
    ],
    ids=["int", "float"],
)
def test_a_number_subclass_cannot_talk_its_way_past_the_checks(number):
    """Comparisons that claim a length of 60 is negative or NaN don't send
    it to the real sleep: the sleep compares the plain number."""
    with _sandbox("none") as sb:
        started = time.monotonic()
        result = sb.exec(f"{number}\nimport time\ntime.sleep(n)", timeout=0.3)
        took = time.monotonic() - started
    assert isinstance(result.error, StTimeout)
    assert took < 0.3 + PROMPT


def test_a_sleep_takes_no_ticks():
    """The slices it waits in are one call, not steps of the code."""
    with _sandbox("none", tick_limit=5) as sb:
        result = sb.exec("import time\ntime.sleep(0.3)\nok = True")
    assert result.error is None, result.error
    assert result.namespace["ok"] is True


def test_a_host_time_sleep_ends_at_a_cancel():
    """A host-time registration keeps the sleep off the clock, so the
    timeout leaves it alone, but a cancel still ends it."""
    with _sandbox("none", host_time=True, timeout=0.2) as sb:
        result = sb.exec("import time\ntime.sleep(0.4)\nok = True")
        assert result.error is None, result.error
        assert result.namespace["ok"] is True

        timer, cancelled_at = _cancel_after(sb, 0.3)
        result = sb.exec("import time\ntime.sleep(60)\nok = True")
        ended = time.monotonic()
        timer.join()
    assert isinstance(result.error, StCancelled)
    assert ended - cancelled_at[0] < PROMPT
