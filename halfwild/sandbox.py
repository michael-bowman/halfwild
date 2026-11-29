"""Linux isolation for agent CLIs and repository-supplied verification commands."""

import os
import shutil
import subprocess
import tempfile
from pathlib import Path


def command(work, argv, *, home=None, mounts=(), env=None, claude_dir=None):
    bwrap = shutil.which("bwrap")
    if not bwrap:
        raise RuntimeError("install bubblewrap for live execution")
    args = [bwrap, "--die-with-parent", "--unshare-all", "--new-session"]
    if home:
        args.append("--share-net")
    args.extend(["--clearenv", "--ro-bind", "/usr", "/usr"])
    for item in ("bin", "sbin", "lib", "lib64"):
        path = Path("/") / item
        if path.is_symlink():
            args.extend(["--symlink", os.readlink(path), str(path)])
        elif path.exists():
            args.extend(["--ro-bind", str(path), str(path)])
    for item in (
        "/etc/resolv.conf",
        "/etc/nsswitch.conf",
        "/etc/hosts",
        "/etc/ssl/certs",
        "/etc/ld.so.cache",
        "/etc/passwd",
        "/etc/group",
    ):
        if Path(item).exists():
            args.extend(["--ro-bind", item, item])
    args.extend(
        ["--dev", "/dev", "--proc", "/proc", "--tmpfs", "/tmp", "--dir", "/home"]
    )
    if home:
        args.extend(["--bind", str(home), "/home/agent"])
        if claude_dir is not None:
            args.extend(["--bind", str(claude_dir), "/home/agent/.claude"])
    else:
        args.extend(["--dir", "/home/agent"])
    for dst, src in mounts:
        if not dst.startswith("/opt/") or ".." in Path(dst).parts:
            raise ValueError("runtime mount must be under /opt")
        args.extend(
            ["--ro-bind", str(Path(src).expanduser().resolve(strict=True)), dst]
        )
    args.extend(
        ["--ro-bind" if home else "--bind", str(work), "/work", "--chdir", "/work"]
    )
    settings = {
        "HOME": "/home/agent",
        "PATH": "/usr/local/bin:/usr/bin:/bin",
        "LANG": "C.UTF-8",
        "TMPDIR": "/tmp",
        "TERM": "dumb",
        **(env or {}),
    }
    for key, value in settings.items():
        args.extend(["--setenv", key, value])
    return args + ["--", *argv]


def verify(work, test):
    # Verification may generate files or rewrite sources. Never publish from this copy.
    with tempfile.TemporaryDirectory(dir=work.parent) as tmp:
        isolated = Path(tmp) / "source"
        shutil.copytree(work, isolated)
        cp = subprocess.run(
            command(isolated, test),
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=180,
        )
        return cp.returncode
