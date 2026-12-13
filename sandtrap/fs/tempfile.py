"""Opt-in tempfile subset. All operations go directly to the active filesystem."""

import io as _io
import os as _os
import posixpath as _path
import secrets as _secrets

from . import current_fs as _current_fs


def _fs():
    fs = _current_fs.get()
    if fs is None:
        raise RuntimeError("tempfile requires a sandbox filesystem")
    return fs


def gettempdir() -> str:
    fs = _fs()
    if not fs.isdir("/tmp"):
        fs.mkdir("/tmp", exist_ok=True)
    return "/tmp"


def _create(suffix, prefix, directory, *, file):
    fs = _fs()
    suffix = "" if suffix is None else _os.fspath(suffix)
    prefix = "tmp" if prefix is None else _os.fspath(prefix)
    for part in (prefix, suffix):
        if type(part) is not str or any(c in part for c in ("/", "\\", "\0")):
            raise ValueError("prefix and suffix must be simple file name fragments")
    base = gettempdir() if directory is None else _os.fspath(directory)
    if type(base) is not str:
        raise TypeError("dir must be a text path")
    if not _path.isabs(base):
        base = _path.join(fs.getcwd(), base)
    if not fs.isdir(base):
        raise FileNotFoundError(base)
    for _ in range(32):
        path = _path.join(base, prefix + _secrets.token_hex(12) + suffix)
        try:
            if file:
                # A virtual file may only materialize on close.
                with fs.open(path, "xb"):
                    pass
            else:
                fs.mkdir(path)
        except FileExistsError:
            continue
        return path
    raise FileExistsError("cannot allocate a unique temporary path")


def mkdtemp(suffix=None, prefix=None, dir=None) -> str:
    return _create(suffix, prefix, dir, file=False)


def _remove_tree(fs, path):
    if fs.islink(path) or not fs.isdir(path):
        fs.remove(path)
        return
    for child in fs.list(path):
        if child in ("", ".", "..") or "/" in child or "\\" in child:
            raise ValueError("invalid child name in filesystem listing")
        _remove_tree(fs, _path.join(path, child))
    # Implicit virtual directories may vanish with the last file.
    if fs.isdir(path):
        fs.rmdir(path)


class TemporaryDirectory:
    def __init__(
        self,
        suffix=None,
        prefix=None,
        dir=None,
        ignore_cleanup_errors=False,
        *,
        delete=True,
    ):
        self._path = mkdtemp(suffix, prefix, dir)
        self._ignore = ignore_cleanup_errors
        self._delete = delete
        self._cleaned = False

    @property
    def name(self) -> str:
        return self._path

    def __enter__(self):
        return self._path

    def __exit__(self, *exc):
        if self._delete:
            self.cleanup()

    def cleanup(self):
        if self._cleaned:
            return
        fs = _fs()
        try:
            if fs.islink(self._path) or fs.exists(self._path):
                _remove_tree(fs, self._path)
        except OSError:
            if not self._ignore:
                raise
        self._cleaned = True


class _NamedFile:
    """Buffer like a virtual file, publishing on flush as well as close."""

    def __init__(self, path, stream, buffer, mode, delete, delete_on_close):
        self._buffer = buffer
        self._path = path
        self._stream = stream
        self._delete = delete
        self._delete_on_close = delete_on_close
        self._mode = mode
        self._dirty = False

    @property
    def name(self):
        return self._path

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()
        if self._delete and not self._delete_on_close:
            self._unlink()

    def _unlink(self):
        try:
            _fs().remove(self._path)
        except FileNotFoundError:
            pass
        self._delete = False

    @property
    def mode(self):
        return self._mode

    def readable(self):
        return "+" in self._mode

    def write(self, data):
        n = self._stream.write(data)
        self._dirty = True
        return n

    def writelines(self, lines):
        for line in lines:
            self.write(line)

    def truncate(self, size=None):
        n = self._stream.truncate(size)
        self._dirty = True
        return n

    def flush(self):
        self._stream.flush()
        if self._dirty:
            with _fs().open(self._path, "wb") as out:
                out.write(self._buffer.getvalue())
            self._dirty = False

    def close(self):
        if self._stream.closed:
            return
        try:
            self.flush()
        finally:
            self._stream.close()
            if self._delete and self._delete_on_close:
                self._unlink()

    def __iter__(self):
        return self

    def __next__(self):
        if not self.readable():
            raise _io.UnsupportedOperation("not readable")
        return next(self._stream)

    def __getattr__(self, name):
        if name in ("read", "readline", "readlines"):
            if not self.readable():
                raise _io.UnsupportedOperation("not readable")
            return getattr(self._stream, name)
        if name in (
            "closed",
            "encoding",
            "errors",
            "seek",
            "tell",
            "seekable",
            "isatty",
            "writable",
        ):
            return getattr(self._stream, name)
        raise AttributeError(name)


def NamedTemporaryFile(
    mode="w+b",
    buffering=-1,
    encoding=None,
    newline=None,
    suffix=None,
    prefix=None,
    dir=None,
    delete=True,
    *,
    errors=None,
    delete_on_close=True,
) -> _NamedFile:
    if mode not in ("w+b", "wb+", "wb", "w", "w+", "wt", "w+t", "wt+"):
        raise ValueError("expected a temporary file write mode")
    if buffering != -1:
        raise ValueError("custom buffering is unavailable on virtual files")
    buffer = _io.BytesIO()
    if "b" in mode:
        if any(arg is not None for arg in (encoding, errors, newline)):
            raise ValueError("binary mode does not accept encoding, errors or newline")
        stream = buffer
    else:
        stream = _io.TextIOWrapper(
            buffer, encoding=encoding or "utf-8", errors=errors, newline=newline
        )
    path = _create(suffix, prefix, dir, file=True)
    return _NamedFile(path, stream, buffer, mode, delete, delete_on_close)
