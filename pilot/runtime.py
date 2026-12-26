"""Isolated single-process DCT intake rehearsal. See pilot/RUNTIME.md."""

import argparse
import fcntl
import os
from pathlib import Path


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--state", type=Path, required=True)
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--intake-test-only", action="store_true")
    args = parser.parse_args()
    os.umask(0o077)
    state = args.state
    state.mkdir(mode=0o700, parents=True, exist_ok=True)
    if (
        state.is_symlink()
        or state.stat().st_uid != os.getuid()
        or state.stat().st_mode & 0o077
    ):
        parser.error("use a private, user-owned state directory (0700)")
    os.chdir(state)
    if Path(".env").exists() or Path("ledger.sqlite3").is_symlink():
        parser.error("state must contain neither .env nor a linked ledger")

    # Never inherit an operator's shared key, credentials or production database.
    settings = {
        "DCT_AGENT_KEYS": os.environ.get("DCT_AGENT_KEYS", ""),
        "DCT_ALLOWED_REPO_PREFIXES": os.environ.get("DCT_ALLOWED_REPO_PREFIXES", ""),
        "DATABASE_URL": "sqlite:///./ledger.sqlite3",
        "HOME": os.getcwd(),
        "PATH": os.defpath,
    }
    os.environ.clear()
    os.environ.update(settings)

    import uvicorn

    from devops_control_tower.auth import _load_agent_keys
    from devops_control_tower.db import cwom_models, models  # noqa: F401
    from devops_control_tower.db.base import Base, get_engine

    if not _load_agent_keys(settings["DCT_AGENT_KEYS"]):
        parser.error("set DCT_AGENT_KEYS with a valid pilot identity")
    if not settings["DCT_ALLOWED_REPO_PREFIXES"].strip():
        parser.error("set DCT_ALLOWED_REPO_PREFIXES for the pilot")

    with Path("runtime.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            parser.error("another pilot owns this ledger")
        # Use the test schema for this fixed-revision rehearsal only.
        Base.metadata.create_all(get_engine())
        from devops_control_tower.api import app
        from pilot.objective import install_intake_gate

        if not args.intake_test_only:
            install_intake_gate(app, Path("snapshot.json"))
        uvicorn.run(
            app,
            host="127.0.0.1",
            port=args.port,
            proxy_headers=False,
            access_log=False,
        )


if __name__ == "__main__":
    main()
