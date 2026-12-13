import pytest
from monkeyfs import ReadOnlyFS

from sandtrap import Policy, Sandbox, VirtualFS, sandbox
from sandtrap.fs import tempfile


def _policy():
    policy = Policy()
    policy.module(
        tempfile,
        name="tempfile",
        include=("TemporaryDirectory", "NamedTemporaryFile", "mkdtemp", "gettempdir"),
    )
    return policy


@pytest.mark.parametrize("isolation", ["none", "process"])
def test_tempfile(isolation):
    fs = VirtualFS({})
    with sandbox(_policy(), isolation=isolation, filesystem=fs) as sb:
        result = sb.exec("""
import tempfile
assert tempfile.gettempdir() == "/tmp"
with tempfile.TemporaryDirectory(prefix="data-", suffix=".d") as d:
    assert d.startswith("/tmp/data-") and d.endswith(".d")
    sub = tempfile.mkdtemp(dir=d)
    with open(sub + "/file", "w") as out:
        out.write("payload")
    with tempfile.NamedTemporaryFile(dir=d, mode="w+", encoding="utf-8") as f:
        f.write("héllo")
        f.flush()
        with open(f.name) as out:
            print(out.read())
with tempfile.NamedTemporaryFile(suffix=".bin", delete=False) as f:
    name = f.name
    f.write(b"bytes")
    f.seek(0)
    assert f.read() == b"bytes"
""")
        assert result.error is None
        assert result.stdout == "héllo\n"
        assert not fs.exists(result.namespace["d"])
        assert fs.read(result.namespace["name"]) == b"bytes"

        result = sb.exec("""
from tempfile import TemporaryDirectory, NamedTemporaryFile
with TemporaryDirectory(dir="/") as d:
    with NamedTemporaryFile() as f:
        name = f.name
        raise ValueError("failure")
""")
        assert isinstance(result.error, ValueError)
        assert not fs.exists(result.namespace["d"])
        assert not fs.exists(result.namespace["name"])


def test_requires_active_filesystem():
    result = Sandbox(_policy()).exec("import tempfile; tempfile.TemporaryDirectory()")
    assert isinstance(result.error, RuntimeError)


def test_restricted_filesystem():
    fs = VirtualFS({})
    fs.mkdir("/tmp")
    sb = Sandbox(_policy(), filesystem=ReadOnlyFS(fs))
    for call in ("TemporaryDirectory()", "NamedTemporaryFile()"):
        result = sb.exec(f"import tempfile; tempfile.{call}")
        assert isinstance(result.error, PermissionError)
    assert fs.list("/tmp") == []


def test_prefix_and_suffix_are_not_paths():
    fs = VirtualFS({})
    sb = Sandbox(_policy(), filesystem=fs)
    for option in ("prefix='../'", "suffix='/a'", "prefix='/root'"):
        result = sb.exec(f"import tempfile; tempfile.mkdtemp({option})")
        assert isinstance(result.error, ValueError)
    assert fs.list("/") == []


def test_explicit_cleanup_and_deferred_delete():
    fs = VirtualFS({})
    fs.mkdir("/work")
    fs.chdir("/work")
    result = Sandbox(_policy(), filesystem=fs).exec("""
import tempfile
t = tempfile.TemporaryDirectory(dir=".")
assert t.name.startswith("/work/")
with tempfile.NamedTemporaryFile(dir=t.name, mode="w+", delete_on_close=False) as f:
    f.writelines(["one\\n", "two\\n"])
    f.seek(0)
    assert list(f) == ["one\\n", "two\\n"]
    f.close()
    with open(f.name) as src:
        assert src.read() == "one\\ntwo\\n"
try:
    open(f.name)
except FileNotFoundError:
    print("deleted")
t.cleanup()
t.cleanup()
""")
    assert result.error is None
    assert result.stdout == "deleted\n"
    assert fs.list("/work") == []
    assert not fs.exists("/tmp")
