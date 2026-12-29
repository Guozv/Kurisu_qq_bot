"""Group related relay items locally before any model sees them."""

from __future__ import annotations

import re
from itertools import islice

from packages.core.group_memory_store import _terms

MAX_ITEMS = 40
WINDOW = 15 * 60
_FILLER = set(
    "今天 明天 昨天 怎么 为什么 这个 那个 一个 我们 你们 什么 时候 真的 哈哈 哈哈哈 现在 感觉 可以 不是 就是".split()
)
_FOLLOW = re.compile(r"^(?:所以|结果|然后|但是|其实|原来|不对|因为|没想到|笑死|确实|哈哈|啊[？?]|[？?!！]+)")


def _body(row):
    return " ".join(n["text"] for n in row["nodes"]).strip()[:1000]


def _related(row, text, terms, thread, words, adjacent):
    prev = thread[-1]
    gap = row["at"] - prev["at"]
    same = row["uid"] == prev["uid"]
    shared = len(terms.intersection(words))
    if shared:
        return 4 * min(shared, 4) + same + (gap <= 90)
    # Don't bridge concurrent conversations solely by adjacency or author.
    if adjacent and gap <= 45:
        if _FOLLOW.match(text) or (same and not text):
            return 3
        if (
            not same
            and _body(prev).endswith(("?", "？", "吗", "呢"))
            and re.match(r"^(?:我|你|是|不|没|行|好|有|能|当然|可以|看情况|取决于)", text)
        ):
            return 2
    return 0


def cluster(items: list[dict]) -> list[list[dict]]:
    """Each original appears at most once. Explicit replies outrank local text affinity."""
    threads, parents, vocabulary = {}, {}, {}
    by_mid = {(r["gid"], r["mid"]): r for r in items if r.get("mid")}

    def chronology(row):
        # QQ timestamps have one-second precision. Resolve ties along explicit reply edges.
        depth = 0
        while (
            row.get("reply")
            and depth < MAX_ITEMS
            and (parent := by_mid.get((row["gid"], row["reply"])))
            and parent["at"] == row["at"]
        ):
            depth += 1
            row = parent
        return row["at"], depth

    for row in sorted(items, key=chronology):
        if row.get("excluded") or row.get("incomplete"):
            continue
        gid = row["gid"]
        reply = row.get("reply")
        chosen = parents.get((gid, reply)) if reply else None
        if chosen and (len(chosen) >= MAX_ITEMS or row["at"] - chosen[0]["at"] > WINDOW):
            chosen = None
        text = _body(row)
        terms = _terms(text) - _FILLER
        if not reply and row["kind"] not in ("forward", "card", "link"):
            best = 0
            for i, thread in enumerate(islice(reversed(threads.values()), MAX_ITEMS)):
                if row["at"] - thread[-1]["at"] > WINDOW:
                    break
                if (
                    thread[0]["gid"] != gid
                    or len(thread) >= MAX_ITEMS
                    or row["at"] - thread[0]["at"] > WINDOW
                    or thread[0]["kind"] == "forward"
                ):
                    continue
                score = _related(row, text, terms, thread, vocabulary[thread[0]["id"]], i == 0)
                if score > best:
                    best, chosen = score, thread
        if chosen is None:
            chosen = []
        else:
            del threads[chosen[0]["id"]]
        chosen.append(row)
        key = chosen[0]["id"]
        threads[key] = chosen
        vocabulary.setdefault(key, set()).update(terms)
        if row.get("mid"):
            parents[gid, row["mid"]] = chosen
    return list(threads.values())
