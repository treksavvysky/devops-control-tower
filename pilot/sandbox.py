"""A minimal rootless container for the pilot (DEVOPS-CON-12).

Bubblewrap isolates the command; a systemd user scope limits it. No root and no
Docker socket. Inside: a non-root user without capabilities, a read-only
system, no network, an empty environment, and a private size-limited
/workspace that starts as a copy of the source.

Strict only: every limit is read back before the command starts, and if one
isn't in effect the command never runs (SandboxRefused). Afterwards the
sandbox's cgroup is checked, so ``termination_confirmed`` is an observation.

Not covered: no seccomp filter, and the host's /usr is visible (read-only).
"""
from __future__ import annotations

import errno
import io
import json
import os
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
import uuid
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence

MB = 1024 * 1024


class SandboxRefused(RuntimeError):
    """A requested control could not be enforced. The command did not run."""


@dataclass(frozen=True)
class Envelope:
    wall_clock_s: int = 300
    memory_mb: int = 1024  # includes /workspace and /tmp, which live in memory
    workspace_mb: int = 256
    tmp_mb: int = 128
    pids: int = 128
    cpus: float = 1.0
    max_output_bytes: int = 2 * MB  # each: stdout+stderr, collected files


@dataclass
class Result:
    exit_code: Optional[int]
    timed_out: bool
    termination_confirmed: bool
    duration_s: float
    log: str
    log_truncated: bool
    files: Dict[str, bytes]
    collect_error: Optional[str]
    enforced: Dict[str, Any] = field(default_factory=dict)

    def report(self) -> Dict[str, Any]:
        data = asdict(self)
        del data["log"]
        data["files"] = {name: len(body) for name, body in self.files.items()}
        return data


def scope_properties(env: Envelope) -> List[str]:
    return [
        f"MemoryMax={env.memory_mb * MB}",
        "MemorySwapMax=0",
        f"TasksMax={env.pids}",
        f"CPUQuota={round(env.cpus * 100)}%",
        f"RuntimeMaxSec={env.wall_clock_s + 10}",  # backstop to our own deadline
    ]


# Runs in the scope, before bubblewrap: are the cgroup limits really set?
_LAUNCH = r"""
import json, os, sys
want, fd, argv = json.loads(sys.argv[1]), int(sys.argv[2]), sys.argv[3:]
group = open("/proc/self/cgroup").read().strip().split("::", 1)[1]
base = "/sys/fs/cgroup" + group
def read(name):
    try:
        return open(f"{base}/{name}").read().strip()
    except OSError as exc:
        return f"unreadable: {exc}"
got = {name: read(name) for name in want}
quota, _, period = got["cpu.max"].partition(" ")
if quota.isdigit() and period.isdigit():
    got["cpu.max"] = str(round(int(quota) / int(period) * 100))
bad = sorted(k for k in want if got[k] != want[k])
os.write(fd, (json.dumps({"cgroup": base, "limits": got, "bad": bad}) + "\n").encode())
if bad:
    sys.exit(97)
os.execvp(argv[0], argv)
"""

# First process inside the sandbox: check the isolation, run the command, then
# send back the requested files.
_INIT = r"""
import json, os, shutil, socket, subprocess, sys, tarfile, tempfile, threading
fd, out = int(sys.argv[1]), int(sys.argv[2])
sizes = json.loads(sys.argv[3])
collect, ports = json.loads(sys.argv[4]), json.loads(sys.argv[5])
patch, argv = sys.argv[6], sys.argv[7:]
os.set_inheritable(fd, False); os.set_inheritable(out, False)
status = dict(l.split(":\t", 1) for l in open("/proc/self/status").read().splitlines()
              if ":\t" in l)
def writable(path):
    try:
        open(path + "/.probe", "w").close()
        return True
    except OSError:
        return False
def size(path):
    disk = os.statvfs(path)
    return disk.f_blocks * disk.f_frsize
checks = {
    "non_root": os.getuid() != 0,
    "no_capabilities": all(int(status[c], 16) == 0
                           for c in ("CapEff", "CapPrm", "CapInh", "CapBnd", "CapAmb")),
    "no_new_privileges": status["NoNewPrivs"].strip() == "1",
    "system_read_only": not any(writable(p) for p in ("/", "/usr", "/etc", "/src")),
    "no_network": [n for _, n in socket.if_nameindex()] == ["lo"],
    "disk_limited": all(size(path) <= most for path, most in sizes.items()),
}
os.write(fd, (json.dumps(checks) + "\n").encode())
if not all(checks.values()):
    sys.exit(98)
def pump(a, b):
    try:
        while data := a.recv(65536):
            b.sendall(data)
        b.shutdown(socket.SHUT_WR)
    except OSError:
        pass
def forward(server, path):
    while True:
        inside, _ = server.accept()
        outside = socket.socket(socket.AF_UNIX)
        try:
            outside.connect(path)
        except OSError:
            inside.close()
            continue
        for ends in ((inside, outside), (outside, inside)):
            threading.Thread(target=pump, args=ends, daemon=True).start()
for port, path in ports.items():
    server = socket.create_server(("127.0.0.1", int(port)))
    threading.Thread(target=forward, args=(server, path), daemon=True).start()
shutil.copytree("/src", "/workspace", symlinks=True, dirs_exist_ok=True)
try:
    code = subprocess.run(argv, stdin=subprocess.DEVNULL).returncode
except OSError as exc:
    print(f"cannot start {argv[0]}: {exc}", file=sys.stderr)
    code = 127
os.write(fd, (json.dumps({"exit_code": code}) + "\n").encode())
def changes(path):
    # /workspace against /src, in a repository the command has not seen.
    # Untracked files that .gitignore names (caches) are left out.
    home = tempfile.mkdtemp()
    env = {"PATH": "/usr/bin:/bin", "HOME": home, "GIT_CONFIG_NOSYSTEM": "1"}
    def git(tree, *args):
        return subprocess.run(
            ["git", "--git-dir", home + "/git", "--work-tree", tree, *args], cwd=tree,
            env=env, check=True, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE
        ).stdout
    git("/src", "init", "-q")
    git("/src", "add", "--force", "--all", ".")
    before = git("/src", "write-tree").decode().strip()
    git("/workspace", "add", "--all", ".")
    with open(path, "wb") as f:
        f.write(git("/workspace", "diff", "--cached", "--binary", "--no-ext-diff",
                    "--no-textconv", before))
with os.fdopen(out, "wb") as f, tarfile.open(fileobj=f, mode="w|") as tar:
    for name in collect:
        if os.path.isfile(name) and not os.path.islink(name):
            tar.add(name, recursive=False)
    if patch:
        made = tempfile.mkdtemp() + "/patch"
        try:
            changes(made)
            tar.add(made, arcname=patch)
        except (OSError, subprocess.CalledProcessError) as exc:
            print(f"no patch: {exc}", file=sys.stderr)
"""


class _Reader(threading.Thread):
    """Reads a pipe to its end, keeping at most ``limit`` bytes."""

    def __init__(self, fd: int, limit: int) -> None:
        super().__init__(daemon=True)
        self.fd, self.limit = fd, limit
        self.data, self.truncated = bytearray(), False
        self.start()

    def run(self) -> None:
        with os.fdopen(self.fd, "rb", buffering=0) as pipe:
            while chunk := pipe.read(65536):
                room = self.limit - len(self.data)
                self.data += chunk[:room]
                self.truncated |= len(chunk) > room


def _gone(cgroup: str) -> bool:
    """No process of the sandbox exists any more."""
    try:
        events = Path(cgroup, "cgroup.events").read_text()
    except OSError as exc:
        # ENODEV: the cgroup was removed between opening the file and reading it
        if exc.errno in (errno.ENOENT, errno.ENODEV):
            return True
        raise
    return "populated 0" in events


def _check_collect(paths: Sequence[str]) -> None:
    for path in paths:
        parts = Path(path).parts
        if not parts or Path(path).is_absolute() or ".." in parts:
            raise ValueError(f"collect path must be inside the workspace: {path!r}")


def _unpack(data: bytes) -> Dict[str, bytes]:
    with tarfile.open(fileobj=io.BytesIO(data), mode="r|") as tar:
        return {
            member.name: tar.extractfile(member).read()  # type: ignore[union-attr]
            for member in tar
            if member.isfile()
        }


def run(
    argv: Sequence[str],
    source: Path,
    envelope: Envelope = Envelope(),
    collect: Sequence[str] = (),
    read_only: Sequence[Path] = (),
    env: Optional[Dict[str, str]] = None,
    services: Optional[Dict[int, Path]] = None,
    patch: str = "",
) -> Result:
    """Run ``argv`` on a private copy of ``source``. No shell is involved.

    ``collect`` names files to bring back. ``read_only`` directories (such as a
    toolchain) appear at the same path inside. ``services`` maps a port on the
    container's own loopback to a unix socket on the host: the only way out.
    ``patch`` names a file to return with everything the command changed.
    """
    _check_collect(collect)
    want = {
        "memory.max": str(envelope.memory_mb * MB),
        "memory.swap.max": "0",
        "pids.max": str(envelope.pids),
        "cpu.max": str(round(envelope.cpus * 100)),
    }
    unit = f"dct-pilot-{uuid.uuid4().hex}"
    status_r, status_w = os.pipe()
    out_r, out_w = os.pipe()
    log_r, log_w = os.pipe()

    with tempfile.TemporaryDirectory(prefix="dct-pilot-") as tmp:
        passwd = Path(tmp, "passwd")
        passwd.write_text("agent:x:65534:65534:agent:/workspace:/bin/sh\n")
        sizes = {"/workspace": envelope.workspace_mb * MB, "/tmp": envelope.tmp_mb * MB}
        # fmt: off
        bwrap = [
            "bwrap", "--unshare-all", "--unshare-user", "--disable-userns",
            "--uid", "65534", "--gid", "65534", "--cap-drop", "ALL",
            "--new-session", "--die-with-parent", "--clearenv",
            "--setenv", "PATH", "/usr/bin:/bin", "--setenv", "HOME", "/workspace",
            "--setenv", "LANG", "C.UTF-8",
            "--ro-bind", "/usr", "/usr", "--symlink", "usr/bin", "/bin",
            "--symlink", "usr/lib", "/lib", "--symlink", "usr/lib64", "/lib64",
            "--ro-bind", "/etc/ld.so.cache", "/etc/ld.so.cache",
            "--ro-bind", str(passwd), "/etc/passwd",
            "--proc", "/proc", "--dev", "/dev",
            "--size", str(sizes["/tmp"]), "--tmpfs", "/tmp",
            "--size", str(sizes["/workspace"]), "--tmpfs", "/workspace",
            "--ro-bind", str(source), "/src",
        ]
        # fmt: on
        for path in read_only:
            bwrap += ["--ro-bind", str(path), str(path)]
        for name, value in (env or {}).items():
            bwrap += ["--setenv", name, value]
        ports = {}
        for port, path in (services or {}).items():
            ports[port] = f"/run/service-{port}"
            bwrap += ["--bind", str(path), ports[port]]
        bwrap += ["--remount-ro", "/", "--chdir", "/workspace", "--"]
        bwrap += ["/usr/bin/python3", "-I", "-c", _INIT]
        bwrap += [str(status_w), str(out_w), json.dumps(sizes)]
        bwrap += [json.dumps(list(collect)), json.dumps(ports), patch]
        bwrap += argv

        scope = ["systemd-run", "--user", "--scope", "-q", "--collect", "--unit", unit]
        for prop in scope_properties(envelope):
            scope += ["-p", prop]
        scope += ["--", "/usr/bin/python3", "-I", "-c", _LAUNCH]
        scope += [json.dumps(want), str(status_w)] + bwrap

        started = time.monotonic()
        host_env = {
            "PATH": "/usr/bin:/bin",
            "XDG_RUNTIME_DIR": f"/run/user/{os.getuid()}",
        }
        process = subprocess.Popen(
            scope,
            stdin=subprocess.DEVNULL,
            stdout=log_w,
            stderr=log_w,
            env=host_env,
            pass_fds=(status_w, out_w),
        )
        for fd in (status_w, out_w, log_w):
            os.close(fd)
        limit = envelope.max_output_bytes
        status, log = _Reader(status_r, 65536), _Reader(log_r, limit)
        files = _Reader(out_r, limit + 64 * 1024)  # room for tar headers

        timed_out = False
        try:
            process.wait(timeout=envelope.wall_clock_s)
        except subprocess.TimeoutExpired:
            timed_out = True
        finally:
            # Also after a normal exit: nothing may outlive the command
            subprocess.run(
                ["systemctl", "--user", "kill", "--signal=KILL", f"{unit}.scope"],
                env=host_env,
                capture_output=True,
            )
        process.wait(timeout=30)
        duration = time.monotonic() - started
        for reader in (status, log, files):
            reader.join(timeout=10)

    text = log.data.decode("utf-8", "replace")
    lines = [json.loads(line) for line in status.data.decode().splitlines()]
    if not lines:
        raise SandboxRefused(f"the sandbox did not start: {text[-500:]}")
    if lines[0]["bad"]:
        raise SandboxRefused(f"limits not in effect: {lines[0]}")
    if len(lines) < 2:
        raise SandboxRefused(f"the isolation did not start: {text[-500:]}")
    failed = [name for name, ok in lines[1].items() if not ok]
    if failed:
        raise SandboxRefused(f"isolation not in effect: {', '.join(failed)}")

    deadline = time.monotonic() + 10
    while not (gone := _gone(lines[0]["cgroup"])) and time.monotonic() < deadline:
        time.sleep(0.05)

    collected: Dict[str, bytes] = {}
    collect_error = None
    if files.truncated:
        collect_error = "collected files exceed the output limit"
    elif files.data:
        try:
            collected = _unpack(bytes(files.data))
        except tarfile.TarError as exc:
            collect_error = f"unreadable output: {exc}"
    wanted = [*collect, *([patch] if patch else [])]
    missing = [p for p in wanted if p not in collected]
    if missing and not collect_error:
        collect_error = f"not produced: {', '.join(missing)}"

    return Result(
        exit_code=lines[2]["exit_code"] if len(lines) > 2 else None,
        timed_out=timed_out,
        termination_confirmed=gone,
        duration_s=round(duration, 2),
        log=text,
        log_truncated=log.truncated,
        files=collected,
        collect_error=collect_error,
        enforced={"limits": lines[0]["limits"], "isolation": lines[1]},
    )


if __name__ == "__main__":
    outcome = run(sys.argv[2:], Path(sys.argv[1]).resolve())
    print(outcome.log, end="")
    print(json.dumps(outcome.report(), indent=2), file=sys.stderr)
    sys.exit(outcome.exit_code if outcome.exit_code is not None else 1)
