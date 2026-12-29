"""Private Xiaohongshu web login and public-note reader."""

import re

KEY = re.compile(r"[a-f0-9]{32}")
ERRORS = frozenset(
    {
        "expired",
        "blocked",
        "unavailable",
        "changed",
        "challenge",
        "closed",
        "busy",
        "unverified",
        "restricted",
    }
)


class Rejected(Exception):
    """Only allowlisted codes cross the socket boundary."""
