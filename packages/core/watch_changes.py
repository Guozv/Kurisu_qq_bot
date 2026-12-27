"""Compare public source revisions. Only JobStore.finish commits a successful baseline."""

import json
import re
from collections import Counter
from hashlib import sha256

NOISE = re.compile(
    r"^(?:首页|返回顶部|联系我们|上一篇|下一篇|登录|注册|广告|导航|分享至.*|©.*|"
    r"home|sign in|sign up|menu|back to top|skip to content|advertisement|accept cookies|"
    r"访问量\s*[:：]\s*\d+|浏览次数\s*[:：]\s*\d+)$",
    re.I,
)


def _paragraphs(text):
    parts = []
    for line in text.splitlines():
        line = " ".join(line.split())
        if not line or NOISE.fullmatch(line):
            continue
        parts.extend(line[i : i + 360] for i in range(0, len(line), 360))
    return parts


def _difference(first, second):
    remaining = Counter(second)
    changed = []
    for p in first:
        if remaining[p]:
            remaining[p] -= 1
        else:
            changed.append(p)
    return changed


def revisions(sources, previous, *, github=False):
    try:
        before = json.loads(previous) if previous else {}
    except ValueError:
        before = {}
    old = before.get("sources", {}) if isinstance(before, dict) and before.get("format") == 2 else {}
    current = {}
    changes = []
    for src in sources:
        uid = src["url"]
        content = src["text"]
        lines = _paragraphs(content)
        if not lines:
            continue
        data = sha256(content.encode()).hexdigest() if github else lines
        current[uid] = data
        if previous and old.get(uid) != data:
            if github:
                changes.append(
                    {**src, "text": ("更新记录" if uid in old else "新增版本或提交") + "：" + content}
                )
            else:
                prior = old.get(uid, [])
                removed, added = _difference(prior, lines), _difference(lines, prior)
                if added or removed:
                    diff = "新增或修改\n" + "\n".join(added)[:8000] if added else ""
                    if removed:
                        diff += "\n旧版已移除\n" + "\n".join(removed)[:6000]
                    changes.append({**src, "text": diff})
    if sources and not current:
        raise ValueError("No substantive content")
    # Keep previous fingerprints across short removals and reordering. Never treat
    # omitted search hits as deletions, and never report unrelated old releases.
    if github:
        current.update({k: v for k, v in old.items() if k not in current})
        current = dict(list(current.items())[:500])
    else:
        for k, v in old.items():
            if k not in current and len(current) < 6:
                current[k] = v
    baseline = json.dumps({"format": 2, "sources": current}, separators=(",", ":"), ensure_ascii=False)
    return changes, baseline
