"""Run one operator-pinned, pure Python analysis on a frozen input, on Linux."""
import hashlib
import json
import subprocess
import tempfile
from pathlib import Path

# No shell, tracker, workspace, home, network, inherited environment or service
# sockets. Only trusted, reviewed programs. The output is data, never a report
# command. stdout is a new file descriptor in the run's private directory.
PREFIX = [
    "/usr/bin/bwrap", "--unshare-all", "--unshare-user", "--disable-userns",
    "--die-with-parent", "--new-session", "--cap-drop", "ALL",
    "--ro-bind", "/usr/lib", "/usr/lib", "--ro-bind", "/usr/lib64", "/usr/lib64",
    "--symlink", "usr/lib", "/lib", "--symlink", "usr/lib64", "/lib64",
    "--ro-bind", "/usr/bin/python3", "/usr/bin/python3",
]
BOOT = """import resource,runpy
for k,v in [(resource.RLIMIT_FSIZE,1048576),(resource.RLIMIT_AS,536870912),
            (resource.RLIMIT_CPU,120),(resource.RLIMIT_CORE,0),(resource.RLIMIT_NPROC,0)]:
    resource.setrlimit(k,(v,v))
runpy.run_path('/task.py',run_name='__main__')
"""


def frozen(recipe, key, limit):
    with Path(recipe[key]).open("rb") as src:
        body = src.read(limit + 1)
    if len(body) > limit or hashlib.sha256(body).hexdigest() != recipe[key + "_sha256"]:
        raise ValueError("snapshot file too large or changed")
    return body


def execute(recipe, directory, timeout):
    dest = directory / "result.json"
    tmp = directory / "pending"
    with tempfile.TemporaryFile() as script, tempfile.TemporaryFile() as src:
        script.write(frozen(recipe, "script", 256 * 1024))
        src.write(frozen(recipe, "input", 64 * 1024 * 1024))
        script.seek(0)
        src.seek(0)
        cmd = PREFIX + ["--ro-bind-data", str(script.fileno()), "/task.py",
                        "--remount-ro", "/", "--clearenv", "--", "/usr/bin/python3", "-ISB", "-c", BOOT]
        with tmp.open("xb") as out:
            subprocess.run(cmd, env={}, pass_fds=(script.fileno(),), stdin=src, stdout=out,
                           stderr=subprocess.DEVNULL, check=True, timeout=min(timeout, 180))
    if not isinstance(json.loads(tmp.read_bytes()), dict):
        raise ValueError("expected a JSON object")
    tmp.replace(dest)
    return dest
