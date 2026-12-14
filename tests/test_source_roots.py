import calendar
import pickle

import pytest

from sandtrap import Policy, Sandbox, VirtualFS


def make():
    policy = Policy(
        module_root="/project", extra_module_roots=("/project/shared", "/deps")
    )
    policy.module(calendar)
    fs = VirtualFS({})
    return Sandbox(pickle.loads(pickle.dumps(policy)), filesystem=fs), fs


def test_source_order_and_relative_imports():
    sb, fs = make()
    fs.write("/project/calendar.py", b"raise ValueError()")
    fs.write("/project/alpha.py", b"x=1")
    fs.write("/project/shared/alpha.py", b"x=2")
    fs.write("/project/shared/pkg/__init__.py", b"from .inner.tool import value")
    fs.write("/project/shared/pkg/data.py", b"key=9")
    fs.write("/project/shared/pkg/inner/__init__.py", b"")
    fs.write(
        "/project/shared/pkg/inner/tool.py",
        b"from ..data import key\nfrom extra import n\nvalue = n + key",
    )
    fs.write("/deps/pkg/__init__.py", b"raise ValueError()")
    fs.write("/deps/extra.py", b"n=3")
    out = sb.exec(
        "import calendar, alpha, pkg, extra\nanswer=calendar.isleap(2024),alpha.x,pkg.value,extra.__file__"
    )
    assert out.error is None
    assert out.namespace["answer"] == (True, 1, 12, "/deps/extra.py")


def test_lower_package_cannot_supply_a_missing_child():
    sb, fs = make()
    fs.write("/project/shared/pkg/__init__.py", b"x=1")
    fs.write("/deps/pkg/other.py", b"x=2")
    assert sb.exec("from pkg.other import x").error
    fs.write("/project/shared/pkg/other.py", b"x=3")
    assert sb.exec("from pkg.other import x").namespace["x"] == 3


def test_extra_roots_require_absolute_paths():
    with pytest.raises(ValueError):
        Policy(extra_module_roots=("subdir",))


def test_failed_package_does_not_fall_through_or_stick():
    sb, fs = make()
    fs.write("/project/shared/kit/__init__.py", b"raise ValueError('broken')")
    fs.write("/deps/kit/__init__.py", b"value = 42")
    assert sb.exec("import kit").error
    fs.remove("/project/shared/kit/__init__.py")
    assert sb.exec("from kit import value").namespace["value"] == 42


def test_regular_package_precedes_bare_directory():
    sb, fs = make()
    fs.write("/project/lib/local.py", b"x=0")
    fs.write("/deps/lib/__init__.py", b"from .data import x")
    fs.write("/deps/lib/data.py", b"x=1")
    assert sb.exec("from lib import x").namespace["x"] == 1
    assert sb.exec("import lib.local").error
