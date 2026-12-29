"""Turn an agent's patch into a draft pull request. Never merges.

The patch is untrusted. It is applied to a fresh clone, so no hook or setting
from an earlier run is in play, and it is refused if it touches anything that
could widen what runs on GitHub with more than the tests' rights.
"""
from __future__ import annotations

import subprocess
import tempfile
from pathlib import Path
from typing import Callable, List, Optional, Sequence, Tuple

REFUSED_DIRS = (".github",)
REFUSED_NAMES = (".gitmodules", ".gitattributes")
REFUSED_MODES = ("120000", "160000")  # symbolic link, submodule


class Refused(RuntimeError):
    """The patch is not published. A person can still read it."""


def git(tree: Path, *args: str) -> str:
    done = subprocess.run(
        ["git", "-C", str(tree), "-c", "core.hooksPath=/dev/null", *args],
        capture_output=True,
        text=True,
    )
    if done.returncode != 0:
        raise RuntimeError(f"git {args[0]} failed: {done.stderr.strip()[:300]}")
    return done.stdout


def staged(tree: Path) -> List[Tuple[str, str, str]]:
    """(old mode, new mode, path) for every staged change."""
    fields = git(tree, "diff", "--cached", "--raw", "-z", "--no-renames").split("\0")
    changes = []
    for meta, path in zip(fields[0::2], fields[1::2]):
        old, new = meta.lstrip(":").split()[:2]
        changes.append((old, new, path))
    return changes


def check(changes: Sequence[Tuple[str, str, str]]) -> None:
    if not changes:
        raise Refused("the patch changes nothing")
    for old, new, path in changes:
        parts = path.lower().split("/")
        if parts[0] in REFUSED_DIRS or parts[-1] in REFUSED_NAMES:
            raise Refused(f"the patch changes {path}")
        if old in REFUSED_MODES or new in REFUSED_MODES:
            raise Refused(f"the patch changes a link or submodule: {path}")


def commit_patch(
    source: Path, commit: str, patch: Path, branch: str, message: str, into: Path
) -> List[str]:
    """Clone ``source`` into ``into`` and commit the patch on ``branch``."""
    subprocess.run(
        ["git", "clone", "-q", "--no-local", "--no-checkout", str(source), str(into)],
        check=True,
        capture_output=True,
    )
    # A clone takes only the source's local branches. The runner's clone is kept
    # up to date by fetching, so newer commits sit under its remote-tracking refs.
    git(into, "fetch", "-q", str(source), "+refs/remotes/*:refs/remotes/source/*")
    git(into, "checkout", "-q", "-b", branch, commit)
    git(into, "apply", "--index", "--whitespace=nowarn", str(patch.resolve()))
    changes = staged(into)
    check(changes)
    git(into, "commit", "-q", "-m", message)
    return [path for _, _, path in changes]


def quiet(text: str) -> str:
    """An agent's words must not notify anyone."""
    return text.replace("@", "@\u200b")


def publish(
    *,
    source: Path,
    slug: str,
    base: str,
    commit: str,
    patch: Path,
    branch: str,
    title: str,
    body: str,
    before_push: Optional[Callable[[str], None]] = None,
) -> Tuple[str, str]:
    """Push ``branch`` and open a draft pull request. Returns (address, commit)."""
    with tempfile.TemporaryDirectory(prefix="dct-publish-") as tmp:
        tree = Path(tmp, "tree")
        commit_patch(source, commit, patch, branch, title, tree)
        head = git(tree, "rev-parse", "HEAD").strip()
        if before_push is not None:
            before_push(head)
        git(tree, "push", "-q", f"https://github.com/{slug}.git", f"HEAD:{branch}")
    done = subprocess.run(
        ["gh", "pr", "create", "--draft", "--repo", slug, "--head", branch]
        + ["--base", base, "--title", title, "--body-file", "-"],
        input=quiet(body),
        capture_output=True,
        text=True,
    )
    if done.returncode != 0:
        raise RuntimeError(f"gh pr create failed: {done.stderr.strip()[:300]}")
    return done.stdout.strip().splitlines()[-1], head
