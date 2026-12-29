"""Relay candidates are complete QQ forward bundles or standalone image messages."""

from __future__ import annotations

import re

# Relay delivery supports 50 nodes. Ordinary chat lookups have their own limits.
MAX_NODES = 50
GAME_SHARE = "[QQ 游戏分享]"


def _words(node):
    text = re.sub(r"https?://\S+|\[表情\]|\[提及群友\]", "", node["text"].replace(GAME_SHARE, ""), flags=re.I)
    return sum(ch.isalnum() for ch in text)


def eligible(item):
    """Reject legacy chat, captions, market stickers and incomplete cache entries."""
    nodes = item.get("nodes")
    if (
        item.get("excluded")
        or item.get("incomplete")
        or item.get("kind") not in ("forward", "image")
        or not isinstance(nodes, list)
        or not 1 <= len(nodes) <= MAX_NODES
    ):
        return False
    for node in nodes:
        if (
            not isinstance(node, dict)
            or not isinstance(node.get("text"), str)
            or not isinstance(node.get("images"), list)
            or not all(isinstance(ref, str) and ref for ref in node["images"])
            or not (node["text"].strip() or node["images"])
        ):
            return False
    images = any(n["images"] for n in nodes)
    if item["kind"] == "image":
        return images and not any(n["text"].strip() for n in nodes)
    # Older capture versions also stored top-level comments alongside nested forward nodes.
    # Refuse the entire entry if both are present instead of extracting a partial record.
    forwarded = [str(n.get("speaker", "")).startswith("f:") for n in nodes]
    if any(forwarded) and not all(forwarded):
        return False
    return images or any(_words(n) for n in nodes)


def text_candidate(item):
    """Only blind comparisons may omit pictures from a substantial forwarded conversation."""
    if item.get("kind") != "forward" or not eligible(item):
        return False
    if not any(n["images"] for n in item["nodes"]):
        return True
    sizes = [n for node in item["nodes"] if (n := _words(node))]
    return len(sizes) >= 2 and sum(sizes) >= 8


def cluster(items: list[dict]) -> list[list[dict]]:
    """Never combine separate messages, even explicit replies or matching authors."""
    return [[row] for row in sorted(filter(eligible, items), key=lambda item: item["at"])]
