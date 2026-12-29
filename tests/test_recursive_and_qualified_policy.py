"""Recursive-registration filter propagation and dotted (qualified) patterns.

Two previously-silent policy gaps:

1. Submodule objects reached by attribute traversal carried NO
   registration, so ``numpy.random.seed(0)`` escaped an exclude that
   ``from numpy.random import seed`` enforced. Submodules of a
   ``recursive=True`` registration now inherit the parent registration.

2. Patterns containing dots never matched (predicates saw only the bare
   member name), so agex-style ``"DataFrame.eval"`` / ``"pandas.core*"``
   excludes were inert. Members are now also checked as
   ``Owner.attr`` (every class in the MRO) and ``package.module.attr``.
"""

import logging
import logging.handlers  # noqa: F401 - bound on logging, as a loaded library is
import os
import sys
import textwrap
import time
import types
import urllib

import pytest

from sandtrap import MemberSpec, Policy, Sandbox


def _sandbox(**module_kwargs) -> Sandbox:
    policy = Policy()
    policy.module(urllib, recursive=True, **module_kwargs)
    return Sandbox(policy)


# -- recursive filter propagation (the numpy.random.seed hole) ----------------


def test_recursive_exclude_applies_to_submodule_attr_access():
    sb = _sandbox(exclude=("_*", "*._*", "urlsplit"))
    # attribute traversal path — previously ALLOWED
    result = sb.exec("import urllib.parse\nurllib.parse.urlsplit('http://x/y')")
    assert result.error is not None
    assert "urlsplit" in str(result.error)


def test_recursive_exclude_from_import_parity():
    sb = _sandbox(exclude=("_*", "*._*", "urlsplit"))
    result = sb.exec("from urllib.parse import urlsplit")
    assert result.error is not None
    # non-excluded members stay importable both ways
    result = sb.exec(
        "from urllib.parse import urlparse\n"
        "import urllib.parse\n"
        "a = urlparse('http://x/y').path\n"
        "b = urllib.parse.urlparse('http://x/y').path\n"
    )
    assert result.error is None
    assert result.namespace["a"] == result.namespace["b"] == "/y"


def test_recursive_default_excludes_cover_submodule_privates():
    sb = _sandbox()  # default exclude ("_*", "*._*")
    result = sb.exec("import urllib.parse\nurllib.parse._coerce_args")
    assert result.error is not None


def test_private_submodule_import_blocked_like_attr_traversal():
    sb = _sandbox()  # default exclude ("_*", "*._*")
    # xml.parsers-style private submodules: import path must match the
    # attr-traversal verdict (both routes gated by the bare "_*")
    result = sb.exec("import urllib.error as e\nimport urllib._nonexistent")
    assert result.error is not None
    assert "not allowed" in str(result.error) or "ImportError" in repr(result.error)


# -- dotted patterns: module paths ---------------------------------------------


def test_dotted_exclude_blocks_submodule_traversal_and_import():
    sb = _sandbox(exclude=("_*", "*._*", "urllib.request*"))
    result = sb.exec("import urllib.request")
    assert result.error is not None
    result = sb.exec("import urllib\nurllib.request")
    assert result.error is not None
    # sibling submodule unaffected
    result = sb.exec("import urllib.parse\nx = urllib.parse.quote('a b')")
    assert result.error is None
    assert result.namespace["x"] == "a%20b"


def test_dotted_exclude_targets_one_member_by_full_path():
    sb = _sandbox(exclude=("_*", "*._*", "urllib.parse.quote"))
    result = sb.exec("import urllib.parse\nurllib.parse.quote('a b')")
    assert result.error is not None
    result = sb.exec("from urllib.parse import quote")
    assert result.error is not None
    result = sb.exec("import urllib.parse\nx = urllib.parse.unquote('a%20b')")
    assert result.error is None
    assert result.namespace["x"] == "a b"


# -- nested registrations: most-specific parent wins ----------------------------


def test_nested_recursive_registration_nearest_parent_wins():
    import xml
    import xml.etree

    # grandparent excludes fromstring; the nearer recursive parent
    # does not — the nearest registration governs xml.etree.ElementTree
    policy = Policy()
    policy.module(xml, recursive=True, exclude=("_*", "*._*", "fromstring"))
    policy.module(xml.etree, recursive=True)
    sb = Sandbox(policy)
    result = sb.exec(
        "import xml.etree.ElementTree\n"
        "tag = xml.etree.ElementTree.fromstring('<a/>').tag\n"
    )
    assert result.error is None
    assert result.namespace["tag"] == "a"

    # without the nearer registration, the grandparent's exclude applies
    policy2 = Policy()
    policy2.module(xml, recursive=True, exclude=("_*", "*._*", "fromstring"))
    sb2 = Sandbox(policy2)
    result = sb2.exec(
        "import xml.etree.ElementTree\nxml.etree.ElementTree.fromstring('<a/>')\n"
    )
    assert result.error is not None


def test_nested_non_recursive_parent_blocks_descendants():
    import xml
    import xml.etree

    policy = Policy()
    policy.module(xml, recursive=True)
    policy.module(xml.etree)  # non-recursive: its submodules are NOT exposed
    sb = Sandbox(policy)

    result = sb.exec("import xml.etree")  # the registered module itself: fine
    assert result.error is None
    # ...but its submodules don't fall back to the recursive grandparent
    result = sb.exec("import xml.etree.ElementTree")
    assert result.error is not None


# -- dotted patterns: class-qualified members ----------------------------------


class Robot:
    def __init__(self, name):
        self.name = name

    def greet(self):
        return f"hi from {self.name}"

    def self_destruct(self):  # pragma: no cover - must stay uncalled
        return "boom"


class Android(Robot):
    pass


def test_class_qualified_exclude_on_instances():
    policy = Policy()
    policy.cls(Robot, exclude=("_*", "Robot.self_destruct"))
    sb = Sandbox(policy)

    result = sb.exec("r = Robot('Hal')\nmsg = r.greet()")
    assert result.error is None
    assert result.namespace["msg"] == "hi from Hal"

    result = sb.exec("Robot('Hal').self_destruct()")
    assert result.error is not None
    assert "self_destruct" in str(result.error)


def test_class_qualified_exclude_matches_through_mro():
    policy = Policy()
    policy.cls(Android, exclude=("_*", "Robot.self_destruct"))
    sb = Sandbox(policy)

    result = sb.exec("a = Android('Data')\nmsg = a.greet()")
    assert result.error is None
    # pattern names the base class; the instance is the subclass
    result = sb.exec("Android('Data').self_destruct()")
    assert result.error is not None


# -- bare patterns keep their existing meaning ----------------------------------


def test_bare_include_still_matches_bare_names():
    policy = Policy()
    policy.cls(Robot, include=["greet"])
    sb = Sandbox(policy)
    result = sb.exec("msg = Robot('Hal').greet()")
    assert result.error is None
    result = sb.exec("Robot('Hal').self_destruct()")
    assert result.error is not None


# -- a library's own imports --------------------------------------------------


def test_a_recursive_grant_does_not_hand_out_what_the_library_imports():
    # logging.handlers imports os, socket and pickle; logging imports sys
    policy = Policy()
    policy.module(logging, recursive=True)
    sb = Sandbox(policy)
    for code in (
        "import logging.handlers\nlogging.handlers.pickle",
        "import logging.handlers\ngetattr(logging.handlers, 'socket')",
        "import logging\nlogging.sys.modules",
        "from logging.handlers import pickle",
        "from logging import sys as s",
        "import logging.handlers.pickle\nlogging.handlers.pickle",
        "import logging.sys as s",
        "from logging.handlers.pickle import loads",
    ):
        assert sb.exec(code).error is not None, code


def test_a_recursive_grant_still_hands_out_its_submodules():
    policy = Policy()
    policy.module(logging, recursive=True)
    result = Sandbox(policy).exec(
        "import logging.handlers\n"
        "from logging import handlers\n"
        "same = logging.handlers is handlers\n"
        "size = handlers.DEFAULT_TCP_LOGGING_PORT\n"
    )
    assert result.error is None, result.error
    assert result.namespace["same"] is True


def test_an_import_that_is_granted_itself_stays_reachable():
    policy = Policy()
    policy.module(logging, recursive=True)
    policy.module(time)
    result = Sandbox(policy).exec("import logging\nx = logging.time.time() > 0")
    assert result.error is None, result.error
    assert result.namespace["x"] is True


def test_a_submodule_under_another_name_stays_reachable():
    # os.path is posixpath or ntpath, by its own name
    policy = Policy()
    policy.module(os, recursive=True)
    sb = Sandbox(policy)
    for code in (
        "import os\nx = os.path.basename('a/b')",
        "import os.path\nx = os.path.basename('a/b')",
        "from os import path\nx = path.basename('a/b')",
        "from os.path import basename\nx = basename('a/b')",
    ):
        result = sb.exec(code)
        assert result.error is None, (code, result.error)
        assert result.namespace["x"] == "b"
    assert sb.exec("import os\nos.sys").error is not None


def test_a_renamed_grant_hands_out_its_submodules_and_nothing_else():
    policy = Policy()
    policy.module(logging, name="log", recursive=True, exclude=("_*", "SysLogHandler"))
    policy.module(os, name="system", recursive=True)
    sb = Sandbox(policy)
    for code in (
        "import log\nlog.handlers.MemoryHandler",
        "import log.handlers as h\nh.MemoryHandler",
        "from log import handlers\nhandlers.MemoryHandler",
        "from log.handlers import MemoryHandler",
        "import system\nsystem.path.basename('a/b')",
        "from system import path\npath.basename('a/b')",
    ):
        result = sb.exec(code)
        assert result.error is None, (code, result.error)
    for code in (
        "import log\nlog.sys",
        "import log\nlog.handlers.pickle",
        "from log.handlers import pickle",
        "import log.handlers.pickle as p",
        "import system\nsystem.sys",
        # the grant's filters hold in its submodules, as they do unrenamed
        "import log\nlog.handlers.SysLogHandler",
        "from log.handlers import SysLogHandler",
    ):
        assert sb.exec(code).error is not None, code


def test_a_renamed_grant_that_is_not_recursive_keeps_its_submodules():
    policy = Policy()
    policy.module(logging, name="log")
    sb = Sandbox(policy)
    assert sb.exec("import log\nlog.getLevelName(10)").error is None
    assert sb.exec("import log\nlog.handlers").error is not None


def test_an_include_list_holds_for_members_of_a_type_the_library_defines(monkeypatch):
    """numpy's functions are instances of a class numpy defines."""
    lib = types.ModuleType("fakelib")
    sub = types.ModuleType("fakelib.sub")

    class Function:
        def __call__(self):
            return "called"

    class Granted:
        pass

    Function.__module__ = Granted.__module__ = "fakelib"
    for module in (lib, sub):
        module.wanted, module.other = Function(), Function()
    lib.sub, lib.Function, lib.Granted = sub, Function, Granted
    monkeypatch.setitem(sys.modules, "fakelib", lib)
    monkeypatch.setitem(sys.modules, "fakelib.sub", sub)

    for name in ("fakelib", "fl"):
        policy = Policy()
        policy.module(lib, name=name, recursive=True, include="wanted")
        policy.cls(Granted)
        sb = Sandbox(policy)
        # a submodule stays reachable, and so does a class granted by itself
        for path in ("wanted()", "sub.wanted()", "Granted"):
            result = sb.exec(f"import {name}\n{name}.{path}")
            assert result.error is None, (name, path, result.error)
        for path in ("other", "sub.other", "Function"):
            result = sb.exec(f"import {name}\n{name}.{path}")
            assert isinstance(result.error, AttributeError), (name, path)


# -- a member reached through its class ----------------------------------------


def _library(**filters) -> Sandbox:
    """A library of two classes, granted recursively, or class by class."""
    module = types.ModuleType("st_class_filters")
    exec(
        textwrap.dedent(
            """
            class Frame:
                kind = "frame"
                def __init__(self): self.rows = 3
                @staticmethod
                def load(): return "ran"
                @classmethod
                def make(cls): return "ran"
                def dump(self): return "ran"
                def size(self): return self.rows
            class Wide(Frame): pass
            """
        ),
        module.__dict__,
    )
    policy = Policy()
    if filters.pop("by_class", False):
        policy.module(module, include=("Frame",))
        policy.cls(module.Frame, **filters)
    else:
        policy.module(module, recursive=True, **filters)
    sys.modules[module.__name__] = module
    return Sandbox(policy)


SPELLINGS = [
    "Frame().{}",
    "Frame.{}",
    "getattr(Frame, '{}')",
    "type(Frame()).{}",
    "Mine().{}",
    "Mine.{}",
    "Mine().through_super()",
    "Mine().through_self()",
]


@pytest.mark.parametrize("by_class", [False, True])
@pytest.mark.parametrize("name", ["dump", "load", "make"])
@pytest.mark.parametrize("spelling", SPELLINGS)
def test_an_excluded_member_is_refused_however_it_is_reached(by_class, name, spelling):
    code = f"""
from st_class_filters import Frame

class Mine(Frame):
    def through_super(self): return super().{name}
    def through_self(self): return self.{name}

{spelling.format(name)}
"""
    for exclude in (("_*", "*._*", name), ("_*", f"Frame.{name}")):
        result = _library(exclude=exclude, by_class=by_class).exec(code)
        assert isinstance(result.error, AttributeError), result.error
        assert name in str(result.error)
    result = _library(by_class=by_class).exec(code)
    assert result.error is None, result.error


@pytest.mark.parametrize("by_class", [False, True])
def test_a_derived_class_keeps_what_is_its_own(by_class):
    sb = _library(exclude=("_*", "dump"), by_class=by_class)
    result = sb.exec(
        """
from st_class_filters import Frame

class Mine(Frame):
    colour = "red"
    def __init__(self):
        self.rows = 3
        self.extra = 1
    def dump(self): return "mine"
    def _step(self): return self.size() + self.extra
    def go(self): return self._step(), self.dump(), self.colour, self.kind

out = Mine().go(), Mine.dump(None), Mine.make()
"""
    )
    assert result.error is None, result.error
    assert result.namespace["out"] == ((4, "mine", "red", "frame"), "mine", "ran")


def test_a_derived_class_still_calls_the_librarys_init():
    result = _library(exclude=("_*", "dump")).exec(
        "from st_class_filters import Frame\n"
        "class Mine(Frame):\n"
        "    def __init__(self): super().__init__()\n"
        "n = Mine().size()"
    )
    assert result.error is None, result.error
    assert result.namespace["n"] == 3


def test_an_include_list_holds_for_the_class_too():
    sb = _library(include=("Frame", "size"))
    head = "from st_class_filters import Frame\n"
    assert sb.exec(head + "n = Frame.size(Frame())").error is None
    for code in ("Frame.load()", "class Mine(Frame): pass\nMine().dump()"):
        assert isinstance(sb.exec(head + code).error, AttributeError)
    result = sb.exec(
        head + "class Mine(Frame):\n"
        "    def go(self):\n"
        "        self.extra = self.size()\n"
        "        return self.extra\n"
        "n = Mine().go()"
    )
    assert result.error is None, result.error
    assert result.namespace["n"] == 3


def test_a_configured_member_is_reached_through_a_derived_class():
    sb = _library(
        exclude=("_*", "dump"), configure={"dump": MemberSpec()}, by_class=True
    )
    result = sb.exec(
        "from st_class_filters import Frame\n"
        "class Mine(Frame): pass\n"
        "out = Mine().dump(), Frame.dump(Frame())"
    )
    assert result.error is None, result.error


def test_the_nearest_registered_class_decides():
    # Android is registered in its own right, and lets the member through
    policy = Policy()
    policy.cls(Robot, exclude=("_*", "self_destruct"))
    policy.cls(Android)
    sb = Sandbox(policy)
    code = "class Mine({}): pass\nMine('x').self_destruct()"
    assert sb.exec(code.format("Android")).error is None
    assert sb.exec(code.format("Robot")).error is not None


def test_a_class_that_cannot_be_hashed_is_judged_like_any_other():
    class Meta(type):
        __hash__ = None

    class Plain(metaclass=Meta):
        shown = 1

    class Granted(metaclass=Meta):
        shown = 1
        hidden = 2

    policy = Policy()
    policy.cls(Granted, exclude="hidden")
    namespace = {"plain": Plain()}
    result = Sandbox(policy).exec(
        "class Derived(Granted): pass\nx = plain.shown + Derived().shown",
        namespace=namespace,
    )
    assert result.error is None
    assert result.namespace["x"] == 2
    result = Sandbox(policy).exec("class Derived(Granted): pass\nx = Derived().hidden")
    assert isinstance(result.error, AttributeError)
