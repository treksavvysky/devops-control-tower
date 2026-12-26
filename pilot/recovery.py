"""Pilot stop controls, offline recovery and independent observer checks."""

import argparse
import fcntl
import hashlib
import json
import os
import re
import shutil
import sqlite3
import subprocess
import tempfile
import time
from contextlib import ExitStack, closing, contextmanager
from pathlib import Path

DATABASES = ("ledger.sqlite3", "dispatch.sqlite3", "authority.sqlite3")
DIGEST = r"[a-f0-9]{64}"


def _sync(directory):
    fd = os.open(directory, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _write(path, data=b""):
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as tmp:
        tmp.write(data)
        tmp.flush()
        os.fsync(tmp.fileno())
    os.replace(tmp.name, path)
    _sync(path.parent)


def _cancel_file(directory, task_key):
    return directory / ("cancelled-" + hashlib.sha256(task_key.encode()).hexdigest())


def mark_cancelled(directory, task_key):
    """Persist the stop request even when remote cancellation cannot be confirmed."""
    _write(_cancel_file(directory, task_key))


def check_controls(directory, task_key):
    for path, reason in (
        (directory / "paused", "paused"),
        (_cancel_file(directory, task_key), "cancelled"),
    ):
        try:
            path.lstat()
        except FileNotFoundError:
            continue
        raise RuntimeError(reason)


def heartbeat(directory):
    """Call only after the observer has read all required statuses successfully."""
    _write(directory / "heartbeat", str(time.time_ns()).encode())


def observe(directory, task_keys, transport):
    from pilot.dispatch import poll

    statuses = {key: poll(directory, key, transport) for key in task_keys}
    if not statuses:
        raise ValueError("empty observation")
    heartbeat(directory)
    return statuses


def monitor(source, state, notify):
    """Run on the independent observer. A failed notification retries next tick."""
    try:
        age = time.time_ns() - int(source.read_bytes())
        healthy = 0 <= age < 120 * 10**9
    except (OSError, ValueError):
        healthy = False
    alarm = state / "alarm"
    if healthy and alarm.exists():
        notify("DCT observer heartbeat recovered")
        alarm.unlink()
    elif not healthy and not alarm.exists():
        notify("DCT observer heartbeat missing, invalid or stale")
        _write(alarm)
    return healthy


@contextmanager
def _staged(target):
    if target.exists() or target.is_symlink():
        raise FileExistsError(target)
    with tempfile.TemporaryDirectory(dir=target.parent) as tmp:
        staged = Path(tmp)
        yield staged
        _sync(staged)
        staged.rename(target)
        _sync(target.parent)


def _digest(path):
    if not path.is_file() or path.is_symlink():
        raise ValueError("missing or linked backup content")
    with path.open("rb") as src:
        h = hashlib.sha256()
        for chunk in iter(lambda: src.read(65536), b""):
            h.update(chunk)
        return h.hexdigest()


def _database(path):
    return closing(sqlite3.connect(path.absolute().as_uri() + "?mode=ro", uri=True))


def _check(path):
    with _database(path) as db:
        if db.execute("PRAGMA integrity_check").fetchall() != [("ok",)]:
            raise ValueError("damaged SQLite database")
        if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table'").fetchone():
            raise ValueError("empty SQLite schema")
        if db.execute("PRAGMA foreign_key_check").fetchone():
            raise ValueError("inconsistent SQLite references")


def _evidence(ledger, verified):
    """Include verified receipts and every predecessor cited by the intake."""
    required = dict(verified)
    with _database(ledger) as db:
        for (raw,) in db.execute("SELECT inputs FROM tasks"):
            for key, digest in json.loads(raw).get("prior_receipts", {}).items():
                if required.setdefault(key, digest) != digest:
                    raise ValueError("conflicting evidence")
    if any(not re.fullmatch(DIGEST, digest) for digest in required.values()):
        raise ValueError("invalid evidence digest")
    return required


def check_evidence(directory, key, digest):
    from pilot.authority import Receipt

    if not re.fullmatch(DIGEST, digest):
        raise ValueError("invalid evidence digest")
    path = directory / "evidence" / f"{digest}.json"
    data = path.read_bytes()
    if path.is_symlink() or hashlib.sha256(data).hexdigest() != digest:
        raise ValueError("evidence changed during copy")
    receipt = Receipt.model_validate_json(data)
    try:
        with _database(directory / "dispatch.sqlite3") as db:
            row = db.execute(
                "SELECT request, job_id, state FROM attempts WHERE task_key=?", (key,)
            ).fetchone()
    except sqlite3.Error as exc:
        raise ValueError("unavailable dispatch history") from exc
    if (
        not row
        or receipt.task_key != key
        or receipt.job_id != row[1]
        or row[2] != "succeeded"
        or receipt.revision != json.loads(row[0])["expected_commit"]
    ):
        raise ValueError("unbound evidence")


def backup(directory, target):
    from pilot.authority import authenticated

    with ExitStack() as stack:
        for name in ("runtime.lock", "dispatch.lock"):
            lock = stack.enter_context((directory / name).open("a"))
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        _, _, history = authenticated(directory)
        with _staged(target) as dest:
            for name in DATABASES:
                if (directory / name).is_symlink():
                    raise ValueError("linked database")
                with _database(directory / name) as src:
                    with closing(sqlite3.connect(dest / name)) as out:
                        src.backup(out)
                _check(dest / name)
            (dest / "evidence").mkdir(mode=0o700)
            for key, digest in _evidence(
                dest / "ledger.sqlite3", history.verified
            ).items():
                name = f"evidence/{digest}.json"
                if _digest(directory / name) != digest:
                    raise ValueError("damaged evidence")
                _write(dest / name, (directory / name).read_bytes())
                check_evidence(dest, key, digest)
            for path in directory.glob("cancelled-*"):
                if re.fullmatch("cancelled-" + DIGEST, path.name):
                    _write(dest / path.name)
            files = {
                str(p.relative_to(dest)): _digest(p)
                for p in dest.rglob("*")
                if p.is_file()
            }
            manifest = dest / "manifest.json"
            _write(manifest, json.dumps(files, sort_keys=True).encode())
            return _digest(manifest)


def restore(source, target, pinned):
    """A saved manifest digest must come from outside the backup directory."""
    raw = (source / "manifest.json").read_bytes()
    if hashlib.sha256(raw).hexdigest() != pinned:
        raise ValueError("wrong backup manifest")
    files = json.loads(raw)
    if not set(DATABASES).issubset(files):
        raise ValueError("incomplete backup")
    with _staged(target) as dest:
        _write(dest / "paused")
        (dest / "evidence").mkdir(mode=0o700)
        for name, expected in files.items():
            if name not in DATABASES and not re.fullmatch(
                rf"cancelled-{DIGEST}|evidence/{DIGEST}\.json", name
            ):
                raise ValueError("unexpected backup path")
            if _digest(source / name) != expected:
                raise ValueError("backup checksum mismatch")
            shutil.copyfile(source / name, dest / name)
            with (dest / name).open("rb") as copied:
                os.fsync(copied.fileno())
            if _digest(dest / name) != expected:
                raise ValueError("backup changed during copy")
        for name in DATABASES:
            _check(dest / name)
        _sync(dest / "evidence")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--state", required=True, type=Path)
    commands = parser.add_subparsers(dest="action", required=True)
    commands.add_parser("pause")
    commands.add_parser("backup").add_argument("target", type=Path)
    load = commands.add_parser("restore")
    load.add_argument("source", type=Path)
    load.add_argument("digest")
    watch = commands.add_parser("monitor")
    watch.add_argument("heartbeat", type=Path)
    watch.add_argument("notifier", type=Path)
    args = parser.parse_args()
    if args.action == "pause":
        _write(args.state / "paused")
    elif args.action == "backup":
        print(backup(args.state, args.target))
    elif args.action == "restore":
        restore(args.source, args.state, args.digest)
    else:

        def send(message):
            subprocess.run(
                [str(args.notifier.resolve())],
                input=message.encode(),
                check=True,
                timeout=10,
            )

        if not monitor(args.heartbeat, args.state, send):
            raise SystemExit(2)


if __name__ == "__main__":
    main()
