"""Strict object decoding for the pilot runner and executor."""
from typing import Any, Dict, List, Tuple


def distinct_fields(pairs: List[Tuple[str, Any]]) -> Dict[str, Any]:
    """Never let a later field silently replace a hold or repository."""
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise ValueError("duplicate field")
    return obj
