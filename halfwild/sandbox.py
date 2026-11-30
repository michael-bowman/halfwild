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


LOG_LIMIT = 64 * 1024


def verify(work, test, *, timeout=180, log=None):
    """Run the project's test command on a disposable copy; return its exit code.

    Verification may generate files or rewrite sources, so the copy is never
    published. When ``log`` is given, the tail of combined output is kept there
    for the operator (inside the private run directory).
    """
    with tempfile.TemporaryDirectory(dir=work.parent) as tmp:
        isolated = Path(tmp) / "source"
        shutil.copytree(work, isolated)
        with tempfile.TemporaryFile() as output:
            try:
                cp = subprocess.run(
                    command(isolated, test),
                    stdin=subprocess.DEVNULL,
                    stdout=output,
                    stderr=subprocess.STDOUT,
                    timeout=timeout,
                )
                code = cp.returncode
            except subprocess.TimeoutExpired:
                code = None
            if log is not None:
                size = output.seek(0, 2)
                output.seek(max(0, size - LOG_LIMIT))
                tail = output.read()
                header = f"$ {' '.join(test)}\n" + (
                    f"[timed out after {timeout}s]\n" if code is None else f"[exit {code}]\n"
                )
                if size > LOG_LIMIT:
                    header += f"[showing last {LOG_LIMIT} of {size} bytes]\n"
                Path(log).write_bytes(header.encode() + tail)
        if code is None:
            raise TimeoutError(f"independent verification exceeded {timeout}s")
        return code
