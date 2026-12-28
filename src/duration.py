"""Duration parsing shared by the command line and the config file."""

from __future__ import annotations

import re

_DURATION_RE = re.compile(r"([0-9]+)([smh]?)")
_DURATION_MULTIPLIERS = {"": 1, "s": 1, "m": 60, "h": 3600}


def parse_duration(value: str) -> int:
    """Parse a duration (``900``, ``900s``, ``15m``, ``1h``) into seconds.

    Raises:
        ValueError: if value is not a non-negative integer with an optional
            s, m, or h suffix.
    """
    match = _DURATION_RE.fullmatch(value)
    if not match:
        raise ValueError(
            "duration must be a non-negative integer with optional "
            "s, m, or h suffix"
        )
    amount, unit = match.groups()
    return int(amount) * _DURATION_MULTIPLIERS[unit]
