"""Local-only reviewable file changes, limited to one existing workspace tree."""
import hashlib
import os
from pathlib import Path, PureWindowsPath
import stat
import tempfile
from decisions import validate


def reject_link(path):
    info = path.lstat()
    if stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & 0x400:
        raise ValueError("symbolic links and reparse points are unsupported")
    return info


def target(workspace, rel):
    if not workspace:
        raise ValueError("no workspace configured")
    root = Path(workspace).absolute()
    parts = rel.replace(chr(92), "/").split("/")
    if PureWindowsPath(rel).drive or any(
        p in ("", ".", "..") or p.endswith((" ", ".")) or PureWindowsPath(p).is_reserved()
        or any(ord(c) < 32 or c in '<>:"|?*' for c in p) for p in parts
    ):
        raise ValueError("expected a portable workspace-relative path")
    path = root.joinpath(*parts)
    for ancestor in reversed(path.parents):
        if not stat.S_ISDIR(reject_link(ancestor).st_mode):
            raise ValueError("parent must be an existing directory")
    return path


def fingerprint(path):
    try:
        info = reject_link(path)
    except FileNotFoundError:
        return None
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_size > 8 * 1024 * 1024:
        raise ValueError("only single-link regular files up to 8 MiB are supported")
    with path.open("rb") as stream:
        opened = os.fstat(stream.fileno())
        if not os.path.samestat(info, opened):
            raise ValueError("file changed while opening")
        digest = hashlib.sha256(stream.read(8 * 1024 * 1024 + 1)).hexdigest()
        final = os.fstat(stream.fileno())
    if info.st_mtime_ns != final.st_mtime_ns or info.st_size != final.st_size:
        raise ValueError("file changed while reading")
    return [digest, info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_mode]


def prepare(workspace, decision):
    validate(decision)
    if decision["action"] not in ("write", "delete"):
        raise ValueError("expected a file proposal")
    path = target(workspace, decision["path"])
    stamp = fingerprint(path)
    if decision["action"] == "delete" and stamp is None:
        raise ValueError("file to delete does not exist")
    return {**decision, "workspace": str(Path(workspace).absolute()), "before": stamp}


def apply(workspace, proposal):
    decision = {k: v for k, v in proposal.items() if k not in ("before", "workspace")}
    if prepare(workspace, decision) != proposal:
        raise ValueError("workspace or target changed since review")
    path = target(workspace, decision["path"])
    if decision["action"] == "delete":
        path.unlink()
        return
    with tempfile.NamedTemporaryFile(dir=path.parent, prefix=".lan-chat-", delete=False) as stream:
        tmp = Path(stream.name)
    try:
        with tmp.open("wb") as stream:
            stream.write(decision["content"].encode("utf-8"))
            stream.flush()
            os.fsync(stream.fileno())
        if proposal["before"] is not None:
            os.chmod(tmp, stat.S_IMODE(proposal["before"][-1]))
        if prepare(workspace, decision) != proposal:
            raise ValueError("workspace or target changed during confirmation")
        if proposal["before"] is None:
            os.link(tmp, path)  # Atomic create-if-absent.
        else:
            os.replace(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)