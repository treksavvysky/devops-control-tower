"""Dedicated DCT review bridge. No generic SSH command or account fallback."""

import argparse
import json
import os
import subprocess
from hashlib import sha256
from pathlib import Path

from pilot import authority, dispatch, recovery
from pilot.objective import plan

STATE = Path("/var/lib/dct")
CONFIG = Path("/etc/dct")
LIMIT = 900


def _ssh(argv, payload):
    # Rebuild rather than interpolate a caller-supplied shell command.
    if argv == ["codex-job", "submit"]:
        if not payload:
            raise ValueError("missing request")
    elif (
        len(argv) == 4
        and argv[0] == "codex-job"
        and argv[1] in ("status", "result", "cancel")
        and argv[2] == "--request-id"
        and not payload
    ):
        from uuid import UUID

        if str(UUID(argv[3])) != argv[3]:
            raise ValueError("invalid request ID")
    else:
        raise ValueError("not a review operation")
    command = [
        "/usr/bin/ssh",
        "-F",
        "/dev/null",
        "-T",
        "-i",
        str(CONFIG / "review.key"),
        "-o",
        "BatchMode=yes",
        "-o",
        "IdentitiesOnly=yes",
        "-o",
        "IdentityAgent=none",
        "-o",
        "ForwardAgent=no",
        "-o",
        "ClearAllForwardings=yes",
        "-o",
        "ConnectTimeout=8",
        "-o",
        "StrictHostKeyChecking=yes",
        "-o",
        "UpdateHostKeys=no",
        "-o",
        "GlobalKnownHostsFile=/dev/null",
        "-o",
        f"UserKnownHostsFile={CONFIG / 'known_hosts'}",
        dispatch.ROUTE,
        *argv,
    ]
    proc = subprocess.run(
        command,
        input=payload,
        capture_output=True,
        timeout=75,
        env={"PATH": os.defpath},
    )
    if proc.returncode not in (0, 2):
        raise RuntimeError("no confirmed Atlas reply")
    reply = json.loads(proc.stdout)
    if not isinstance(reply, dict) or reply.get("ok") is not (proc.returncode == 0):
        raise ValueError("invalid Atlas response")
    return reply


def proposal(directory, task, transport):
    """Only emit the exact allowlist entry. Never install it on Atlas."""
    dispatch._approved(directory, task, transport)
    recovery.check_controls(directory, task["idempotency_key"])
    request = dispatch._request(directory, task)
    objective, grant, history = authority.current(directory)
    if plan(objective, grant, history)["task"] != task:
        raise ValueError("objective changed")
    return {
        request["request_id"]: {
            "sha256": sha256(dispatch.canonical(request)).hexdigest(),
            "expires": grant.expires.isoformat().replace("+00:00", "Z"),
        }
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="action", required=True)
    for name in ("proposal", "dispatch"):
        commands.add_parser(name)
    for name in ("status", "result", "cancel"):
        commands.add_parser(name).add_argument("key")
    commands.add_parser("observe").add_argument("keys", nargs="+")
    args = parser.parse_args()
    os.umask(0o077)
    transport = dispatch.Atlas(_ssh, dispatch.ROUTE, LIMIT)
    if args.action in {"proposal", "dispatch"}:
        task = plan(*authority.current(STATE))["task"]
        fn = proposal if args.action == "proposal" else dispatch.dispatch
        response = fn(STATE, task, transport)
    elif args.action == "observe":
        response = recovery.observe(STATE, args.keys, transport)
    else:
        fn = {
            "status": dispatch.poll,
            "result": dispatch.result,
            "cancel": dispatch.cancel,
        }[args.action]
        response = fn(STATE, args.key, transport)
    print(json.dumps(response))


if __name__ == "__main__":
    main()
