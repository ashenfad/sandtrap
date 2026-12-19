"""An embedder can supply per-execution variables without changing the host."""

import os

import pytest

from sandtrap import Policy, sandbox


@pytest.mark.parametrize("isolation", ["none", "process"])
@pytest.mark.parametrize("asynchronous", [True, False])
@pytest.mark.asyncio
async def test_virtual_environ(isolation, asynchronous, monkeypatch):
    monkeypatch.setenv("ONLY_HOST", "private")
    policy = Policy()
    policy.module(os, include=("getcwd",))
    with sandbox(policy, isolation=isolation) as sb:

        async def execute(code, **kwargs):
            return (
                await sb.aexec(code, **kwargs)
                if asynchronous
                else sb.exec(code, **kwargs)
            )

        values = {"APP_ORIGIN": "http://local"}
        result = await execute(
            """
import os
from os import environ, getenv
assert environ is os.environ
assert dict(environ) == {"APP_ORIGIN":"http://local"}
assert os.getenv("ONLY_HOST") is None
assert getenv("ONLY_HOST",default="ok") == "ok"
os.environ["ONLY_HOST"]="changed"
assert getenv("ONLY_HOST")=="changed"
""",
            environ=values,
        )
        assert result.error is None, result.error
        assert values == {"APP_ORIGIN": "http://local"}
        assert os.getenv("ONLY_HOST") == "private"
        assert (
            await execute("import os; assert os.environ=={}", environ={})
        ).error is None
        for code in ("import os; print(os.environ)", "from os import getenv"):
            assert (await execute(code)).error is not None
        assert (await execute("import os; os.system", environ={})).error is not None


@pytest.mark.parametrize("isolation", ["none", "process"])
def test_virtual_environ_dynamic_names(isolation):
    policy = Policy()
    policy.module(os, include=("environ", "getenv"))
    with sandbox(policy, isolation=isolation) as sb:
        result = sb.exec(
            """
import os
class Name(str):
    pass
assert getattr(os, Name("environ")) is os.environ
assert getattr(os, Name("getenv"))("SANDTRAP_TEST_COLOR") == "blue"
""",
            environ={"SANDTRAP_TEST_COLOR": "blue"},
        )
        assert result.error is None, result.error


def test_virtual_environ_does_not_grant_import():
    with sandbox(Policy(), isolation="none") as sb:
        assert isinstance(sb.exec("import os", environ={}).error, ImportError)
