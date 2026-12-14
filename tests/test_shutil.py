import pytest
from monkeyfs import ReadOnlyFS

from sandtrap import Policy, Sandbox, VirtualFS, sandbox
from sandtrap.fs import shutil


def _policy():
    policy = Policy()
    policy.module(shutil, name="shutil")
    return policy


@pytest.mark.parametrize("isolation", ["none", "process"])
def test_virtual_copies(isolation):
    fs = VirtualFS({})
    fs.write("/data/events", b"\xff\x00")
    fs.mkdir("/backup")
    with sandbox(_policy(), isolation=isolation, filesystem=fs) as sb:
        result = sb.exec("""
import shutil
assert shutil.copyfile("data/events", "/tmpfile") == "/tmpfile"
assert shutil.copy("/tmpfile", "/backup") == "/backup/tmpfile"
assert shutil.copyfile("data/events", "/backup/tmpfile") == "/backup/tmpfile"
try:
    shutil.copyfile("data/events", "/data/events")
except shutil.SameFileError:
    pass
else:
    raise AssertionError("same-file copy succeeded")
assert not hasattr(shutil, "copy2")
assert not hasattr(shutil, "rmtree")
assert not hasattr(shutil, "os")
""")
        assert result.error is None
    for path in ("/tmpfile", "/backup/tmpfile"):
        assert fs.read(path) == b"\xff\x00"


def test_requires_filesystem_and_respects_read_only():
    code = "import shutil; shutil.copyfile('/src', '/dst')"
    assert isinstance(Sandbox(_policy()).exec(code).error, RuntimeError)
    fs = VirtualFS({})
    fs.write("/src", b"source")
    sb = Sandbox(_policy(), filesystem=ReadOnlyFS(fs))
    assert isinstance(sb.exec(code).error, PermissionError)
    assert not fs.exists("/dst")


@pytest.mark.parametrize(
    "call, error",
    [
        ("copy('/src', '/')", shutil.SameFileError),
        ("copyfile('/src', './src')", shutil.SameFileError),
        ("copyfile('/missing', '/src')", FileNotFoundError),
        ("copyfile('/src', '/')", IsADirectoryError),
        ("copy('/', '/src')", IsADirectoryError),
        ("copy(0, '/src')", TypeError),
        ("copy('/src', '/dst', follow_symlinks=False)", NotImplementedError),
    ],
)
def test_copy_failures_preserve_data(call, error):
    fs = VirtualFS({})
    fs.write("/src", b"source")
    sb = Sandbox(_policy(), filesystem=fs)
    assert isinstance(sb.exec(f"import shutil; shutil.{call}").error, error)
    assert fs.read("/src") == b"source"
    assert not fs.exists("/dst")
