"""File operations shared by benchmark handoffs and the answer writer."""

from contextlib import contextmanager
from hashlib import file_digest, sha256 as hash_bytes
import json
import os
from pathlib import Path, PurePosixPath, PureWindowsPath
import stat
from tempfile import NamedTemporaryFile
import time

from comparison_evidence import require


def read_record(path, expected=None):
    contents = path.read_bytes()
    digest = hash_bytes(contents).hexdigest()
    require(expected is None or digest == expected.lower(), f"SHA-256 mismatch: {path}")
    value = json.loads(contents.decode("utf-8-sig"))
    require(isinstance(value, dict), f"Expected a JSON object in {path}")
    return value, digest


def sha256(path):
    with path.open("rb") as stream:
        return file_digest(stream, "sha256").hexdigest()


def json_bytes(value):
    return (json.dumps(value, ensure_ascii=False, indent=2, allow_nan=False) + "\n").encode("utf-8")


@contextmanager
def file_lock(path):
    with path.open("a+b") as lock:
        if os.name == "nt":
            import msvcrt

            lock.seek(0)
            msvcrt.locking(lock.fileno(), msvcrt.LK_LOCK, 1)
        else:
            import fcntl

            fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
        yield


def atomic_write(path, contents, *, replace=True):
    """Close a flushed sibling temporary file before installing it."""
    temp = None
    try:
        with NamedTemporaryFile(dir=path.parent, prefix=f".{path.name}-", suffix=".tmp",
                                delete=False) as stream:
            temp = Path(stream.name)
            stream.write(contents)
            stream.flush()
            os.fsync(stream.fileno())
        if not replace:
            os.link(temp, path)
            return
        for retry in range(24):
            try:
                os.replace(temp, path)
                return
            except PermissionError:
                if os.name != "nt" or retry == 23:
                    raise
                time.sleep(0.025)
    finally:
        if temp is not None:
            temp.unlink(missing_ok=True)


def portable_path(name):
    """Accept one canonical, portable spelling for a relative snapshot path."""
    require(isinstance(name, str) and name, "Expected a nonempty relative path")
    path = PurePosixPath(name)
    require(path.parts and not path.is_absolute() and path.as_posix() == name
            and not any(char in '\\:"*?|<>' or ord(char) < 32 for char in name)
            and all(part != ".." and not part.endswith((".", " "))
                    and not PureWindowsPath(part).is_reserved() for part in path.parts),
            f"Unsafe relative path: {name}")
    return path


def plain_node(path, kind):
    info = path.lstat()
    require(kind(info.st_mode) and not getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT,
            f"Unexpected file type or linked path: {path}")
    return info


def checked_file(root, name):
    *parents, leaf = portable_path(name).parts
    for part in parents:
        root /= part
        plain_node(root, stat.S_ISDIR)
    path = root / leaf
    plain_node(path, stat.S_ISREG)
    return path
