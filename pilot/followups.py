"""Rotate routine runner observations without changing task authorization."""
from __future__ import annotations

import json
import os
import tempfile
from pathlib import Path
from time import monotonic
from typing import Callable, Iterator, List

MAX_RECORDS = 24
WINDOW_SECONDS = 90


def previous_id(cursor: Path) -> str:
    if cursor.is_symlink() or (cursor.exists() and not cursor.is_file()):
        raise ValueError("unusable cursor")
    if not cursor.exists():
        return ""
    with cursor.open("rb") as f:
        data = f.read(4097)
    if len(data) > 4096:
        raise ValueError("invalid cursor size")
    last = json.loads(data)
    if not isinstance(last, str) or not last:
        raise ValueError("invalid cursor")
    return last


def advance(cursor: Path, task_id: str) -> None:
    file = tempfile.NamedTemporaryFile(dir=cursor.parent, delete=False)
    try:
        with file:
            file.write(json.dumps(task_id).encode("ascii"))
        os.replace(file.name, cursor)
    finally:
        Path(file.name).unlink(missing_ok=True)


def routine_batch(
    ids: List[str], directory: Path, on_error: Callable[[], None]
) -> Iterator[str]:
    """Start no more work after the window. Never cancel a call in progress."""
    if not ids:
        return
    cursor = directory / "follow.after"
    writable = True
    try:
        last = previous_id(cursor)
    except (OSError, ValueError, RecursionError):
        on_error()
        writable = False
        last = ""
    # Compare with the previous ID even if it has since left the set.
    order = sorted(ids, key=lambda name: (name <= last, name))
    deadline = monotonic() + WINDOW_SECONDS
    for index, task_id in enumerate(order[:MAX_RECORDS]):
        if monotonic() >= deadline:
            break
        if writable:
            try:
                # If an external call stalls across a service restart, the next
                # tick can begin with the following record.
                advance(cursor, task_id)
            except OSError:
                on_error()
                writable = False
        if monotonic() >= deadline:
            # The save alone may cross the deadline. Leave this record first
            # next time, even when a full cycle takes a whole number of ticks.
            if writable:
                try:
                    advance(cursor, order[index - 1])
                except OSError:
                    on_error()
            break
        yield task_id
