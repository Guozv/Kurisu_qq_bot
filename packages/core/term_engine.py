"""In-process native experiment, gated independently of all model routes."""

from __future__ import annotations
import os
from packages.core.group_memory_store import _terms

# The paired benchmark must qualify the native path before automatic selection.
QUALIFIED = False
_last_engine = "Python"


def engine():
    return _last_engine


def overlaps(docs, query, topic, *, mode=None):
    global _last_engine
    mode = mode or os.getenv("KURISU_TERMS", "auto")
    q, t = _terms(query), _terms(topic)
    if mode == "rust" or (mode == "auto" and QUALIFIED):
        try:
            import kurisu_terms

            def fold(value):
                return value.casefold().translate({28: 32, 29: 32, 30: 32, 31: 32})

            result = kurisu_terms.overlaps([fold(v) for v in docs], fold(query), fold(topic))
            if (
                type(result) is list
                and len(result) == len(docs)
                and all(type(row) is tuple and len(row) == 2 for row in result)
                and all(
                    type(a) is type(b) is int and 0 <= a <= len(q) and 0 <= b <= len(t) for a, b in result
                )
            ):
                _last_engine = "Rust"
                return result
        except (ImportError, AttributeError, TypeError, ValueError, OSError, RuntimeError, OverflowError):
            pass
    _last_engine = "Python"
    return [(len(tokens & q), len(tokens & t)) for tokens in map(_terms, docs)]
