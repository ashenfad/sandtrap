"""Opt-in file copies through the active filesystem, without host metadata."""

import os as _os
import posixpath as _path
from shutil import SameFileError

from . import current_fs as _current_fs


def _text_path(value):
    path = _os.fspath(value)
    if type(path) is not str:
        raise TypeError("expected a text path")
    return path


def _copy(src, dst, follow_symlinks, *, allow_directory):
    fs = _current_fs.get()
    if fs is None:
        raise RuntimeError("shutil requires a sandbox filesystem")
    if follow_symlinks is not True:
        raise NotImplementedError("only follow_symlinks=True is supported")

    source = _text_path(src)
    target = _text_path(dst)
    if fs.isdir(source):
        raise IsADirectoryError(source)
    if allow_directory and fs.isdir(target):
        dst = target = _path.join(target, _path.basename(source))
    if fs.isdir(target):
        raise IsADirectoryError(target)
    if fs.exists(target) and fs.samefile(source, target):
        raise SameFileError(f"{source!r} and {target!r} are the same file")

    # Read before opening any destination for writing. All path resolution
    # and permission checks belong to the active filesystem.
    fs.write(target, fs.read(source))
    return dst


def copyfile(src, dst, *, follow_symlinks=True):
    """Copy bytes to a file and return the destination."""
    return _copy(src, dst, follow_symlinks, allow_directory=False)


def copy(src, dst, *, follow_symlinks=True):
    """Copy bytes to a file or into a directory, without copying permissions."""
    return _copy(src, dst, follow_symlinks, allow_directory=True)
