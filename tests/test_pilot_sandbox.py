"""The pilot's container holds, tested by trying to break it (DEVOPS-CON-12)."""

import errno
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent / "pilot"))
import sandbox  # noqa: E402
from sandbox import Envelope, SandboxRefused  # noqa: E402


def _available() -> bool:
    if not (shutil.which("bwrap") and shutil.which("systemd-run")):
        return False
    probe = ["systemd-run", "--user", "--scope", "-q", "bwrap", "--unshare-all"]
    env = {**os.environ, "XDG_RUNTIME_DIR": f"/run/user/{os.getuid()}"}
    return (
        subprocess.run(
            probe + ["--ro-bind", "/", "/", "true"], env=env, capture_output=True
        ).returncode
        == 0
    )


pytestmark = pytest.mark.skipif(
    not _available(), reason="needs bubblewrap and a systemd user session"
)
SMALL = Envelope(wall_clock_s=20, memory_mb=128, workspace_mb=32, tmp_mb=32, pids=32)


@pytest.fixture
def source(tmp_path):
    (tmp_path / "hello.txt").write_text("hello")
    return tmp_path


def python(source, code, envelope=SMALL, **kwargs):
    return sandbox.run(["/usr/bin/python3", "-c", code], source, envelope, **kwargs)


def test_runs_on_a_copy_and_returns_files(source):
    code = "open('hello.txt','a').write('!'); print('hi')"
    result = python(source, code, collect=["hello.txt"])
    assert (result.exit_code, result.log) == (0, "hi\n")
    assert result.files == {"hello.txt": b"hello!"}
    assert (source / "hello.txt").read_text() == "hello"
    assert result.termination_confirmed and not result.timed_out
    assert all(result.enforced["isolation"].values())
    assert result.enforced["limits"]["memory.max"] == str(128 * 1024 * 1024)


def test_exit_code_and_missing_output_are_reported(source):
    result = python(source, "raise SystemExit(3)", collect=["report.md"])
    assert result.exit_code == 3
    assert result.collect_error == "not produced: report.md"


def test_host_files_and_environment_are_invisible(source, monkeypatch):
    monkeypatch.setenv("SECRET_THING", "x")
    result = python(
        source,
        "import os; print(sorted(os.listdir('/')), dict(os.environ));"
        "print([p for p in ('/home','/root','/var','/run','/etc/shadow','/sys',"
        f"'/var/run/docker.sock', {str(Path.home())!r}) if os.path.exists(p)])",
    )
    assert "SECRET_THING" not in result.log
    assert result.log.splitlines()[-1] == "[]"


def test_only_its_own_processes_are_visible(source):
    code = "import os; print(len([p for p in os.listdir('/proc') if p.isdigit()]))"
    assert int(python(source, code).log) <= 3


def test_no_network(source):
    code = """
import socket
for target in (("1.1.1.1", 443), ("100.100.100.100", 53), ("172.17.0.1", 22)):
    try:
        socket.create_connection(target, 2); print("CONNECTED", target)
    except OSError as exc:
        print("refused")
"""
    assert python(source, code).log.split() == ["refused"] * 3


def test_cannot_regain_privileges(source):
    code = """
import subprocess
for cmd in (["unshare", "-Ur", "id"], ["mount", "-t", "tmpfs", "x", "/tmp"],
            ["bwrap", "--ro-bind", "/", "/", "id"], ["su", "-c", "id"]):
    print(subprocess.run(cmd, capture_output=True).returncode != 0)
"""
    assert python(source, code).log.split() == ["True"] * 4


def test_memory_limit(source):
    result = python(source, "x = bytearray(400 * 1024 * 1024); print('survived')")
    assert "survived" not in result.log and result.exit_code != 0
    assert result.termination_confirmed


@pytest.mark.parametrize("path", ["big", "/tmp/big"])
def test_disk_limits(source, path):
    code = f"f = open({path!r}, 'wb')\nfor _ in range(64): f.write(bytes(1024 * 1024))"
    result = python(source, code)
    assert result.exit_code == 1 and "No space left" in result.log


def test_process_limit(source):
    code = """
import os, time
n = 0
try:
    for _ in range(200):
        if os.fork() == 0: time.sleep(30); os._exit(0)
        n += 1
except OSError:
    pass
print(n)
"""
    result = python(source, code)
    assert 0 < int(result.log) < 32
    assert result.termination_confirmed  # the sleeping children too


def test_time_limit_kills_everything(source):
    code = "import subprocess, time; subprocess.Popen(['sleep','60']); time.sleep(60)"
    result = python(source, code, Envelope(wall_clock_s=2, memory_mb=128))
    assert result.timed_out and result.exit_code is None
    assert result.termination_confirmed and result.duration_s < 10


def test_output_is_capped(source):
    small = Envelope(wall_clock_s=20, max_output_bytes=1000)
    result = python(source, "print('x' * 10**6)", small)
    assert len(result.log) == 1000 and result.log_truncated


@pytest.mark.parametrize("path", ["../x", "/etc/passwd", "a/../../x", ""])
def test_collect_paths_stay_inside(source, path):
    with pytest.raises(ValueError):
        python(source, "pass", collect=[path])


def test_a_link_to_another_file_is_not_collected(source):
    code = "import os; os.symlink('/etc/passwd', 'link')"
    assert python(source, code, collect=["link"]).files == {}


@pytest.mark.parametrize("missing", ["MemoryMax", "MemorySwapMax", "TasksMax", "CPU"])
def test_refuses_when_a_limit_is_not_in_effect(source, monkeypatch, missing):
    marker = "import sys; print('RAN')"
    real = sandbox.scope_properties
    monkeypatch.setattr(
        sandbox,
        "scope_properties",
        lambda env: [p for p in real(env) if not p.startswith(missing)],
    )
    with pytest.raises(SandboxRefused, match="limits not in effect"):
        python(source, marker)


def test_refuses_when_isolation_is_not_in_effect(source, monkeypatch):
    real = subprocess.Popen

    def shared_network(cmd, **kwargs):
        if "--unshare-all" in cmd:
            cmd.insert(cmd.index("--unshare-all") + 1, "--share-net")
        return real(cmd, **kwargs)

    monkeypatch.setattr(sandbox.subprocess, "Popen", shared_network)
    with pytest.raises(SandboxRefused, match="no_network"):
        python(source, "print('RAN')")


@pytest.mark.parametrize("code", [errno.ENOENT, errno.ENODEV])
def test_a_removed_cgroup_counts_as_gone(monkeypatch, code):
    def read_text(self):
        raise OSError(code, "removed")

    monkeypatch.setattr(Path, "read_text", read_text)
    assert sandbox._gone("/sys/fs/cgroup/any")


def test_an_unreadable_cgroup_does_not_count_as_gone(monkeypatch):
    def read_text(self):
        raise PermissionError(errno.EACCES, "no")

    monkeypatch.setattr(Path, "read_text", read_text)
    with pytest.raises(PermissionError):
        sandbox._gone("/sys/fs/cgroup/any")
