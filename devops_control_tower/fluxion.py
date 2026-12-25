"""Fluxion issue identifiers (DEVOPS-CON-6).

Fluxion tracks the work; DCT only records which issue an attempt is for. The
format is checked here, not whether the issue exists: DCT doesn't call Fluxion.
"""

from pydantic import StringConstraints
from typing_extensions import Annotated

# A product slug and a number: FLX-106, DEVOPS-CON-6, ECOSYSTEM--1
FluxionIssueId = Annotated[
    str,
    StringConstraints(pattern=r"^[A-Z][A-Z0-9-]*-[0-9]+$", max_length=64),
]
