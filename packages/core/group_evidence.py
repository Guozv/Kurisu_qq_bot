"""Evidence for this turn only. Claim IDs and issued source IDs survive page reranking."""
from dataclasses import dataclass


@dataclass(frozen=True, repr=False)
class Point:
    id: int
    need: str
    fact: str = ""
    conditions: str = ""
    sources: tuple[int, ...] = ()
    missing: str = ""
    hltv: bool = False
    quotes: tuple[str, ...] = ()

    @property
    def supported(self):
        return bool(self.fact and (self.sources or self.hltv))

    def metric(self):
        return dict(id=self.id, sources=tuple(dict.fromkeys(self.sources)), hltv=self.hltv, supported=self.supported,
                    conditional=bool(self.conditions), gap=bool(self.missing))

    def render(self):
        text = self.fact
        if self.conditions and self.conditions not in text:
            text += "\n适用条件或例外：" + self.conditions
        return text


def _string(obj, key, limit):
    value = obj.get(key)
    return value.strip()[:limit] if isinstance(value, str) else ""


def index_passages(evidence):
    """Bind model-selectable labels to actual body text. Titles never receive a label."""
    indexed, rows = {}, []
    for row in evidence.get("网页摘录", ()):
        entry = dict(row)
        text = entry.pop("text")
        parts = {}
        start = 0
        while start < len(text):
            # Avoid cutting a short sentence or table row between snippets.
            end = min(len(text), start + 420)
            if end < len(text):
                split = max(text.rfind(mark, start + 200, end) for mark in ("\n", "。", ". ", "！", "？"))
                if split > start:
                    end = split + 1
            label = f"s{row['source']}p{len(parts)+1}"
            body = text[start:end].strip()
            if body:
                parts[label] = body
                indexed[label] = (row["source"], body)
            start = end
        rows.append({**entry, "passages": parts})
    return {**evidence, "网页摘录": rows}, indexed


def _bind(item, indexed):
    if "passages" not in item:
        return item
    labels = item["passages"]
    if not isinstance(labels, list) or len(labels) > 5 or any(
            not isinstance(k, str) or k not in indexed for k in labels):
        return {}
    refs = [indexed[label][0] for label in labels]
    if "sources" in item and (item["sources"] != refs or any(type(i) is not int for i in item["sources"])):
        return {}
    return {**item, "sources": refs, "quotes": [indexed[label][1] for label in labels]}


def _supported(refs, quotes, passages, legacy):
    if not isinstance(refs, list) or not 1 <= len(refs) <= 5:
        return False
    if any(type(n) is not int or n not in passages or not passages[n].strip() for n in refs):
        return False
    if legacy and quotes is None:
        return True
    # A title, an invented excerpt or a quote attributed to a different page
    # cannot stand in for actual support. The model judges relevance separately.
    if not isinstance(quotes, list) or len(quotes) != len(refs):
        return False
    for n, quote in zip(refs, quotes, strict=True):
        if not isinstance(quote, str) or not 1 <= len(quote.strip()) <= 420:
            return False
        if "".join(quote.split()) not in "".join(passages[n].split()):
            return False
    return True


def check_points(result, needs, passages, hltv_ok=False, *, previous=(), indexed=None):
    """Discard bad bindings individually, keep unresolved requirements visible."""
    legacy = "claims" not in result
    raw = [dict(result, id=1)] if legacy else result["claims"]
    rows = {}
    if isinstance(raw, list):
        for data in raw[:8]:
            if not isinstance(data, dict):
                continue
            i = data.get("id")
            if type(i) is int and 1 <= i <= 8:
                rows[i] = data if i not in rows else {}  # Ambiguous assignment.
    prior = {p.id: p for p in previous}
    expected = set(range(1, len(needs) + 1)) | set(rows) | set(prior)
    points = []
    for i in sorted(expected):
        item = _bind(rows.get(i, {}), indexed or {})
        old = prior.get(i)
        if (i not in rows and old and old.supported and old.quotes
                and _supported(list(old.sources), list(old.quotes), passages, False)):
            # Carry forward only exact, still-present support. Explicit corrections win.
            points.append(old)
            continue
        need = needs[i-1] if i <= len(needs) else _string(item, "point", 96) or (old.need if old else "")
        fact = _string(item, "fact", 1200)
        refs = item.get("sources", [])
        direct = hltv_ok and refs == [] and (legacy or item.get("hltv") is True)
        missing = _string(item, "missing", 180)
        if fact and (direct or _supported(refs, item.get("quotes"), passages, legacy)):
            points.append(Point(i, need, fact, _string(item, "conditions", 320),
                                tuple(refs), missing, direct, () if direct else tuple(item.get("quotes") or ())))
        else:
            points.append(Point(i, need, missing=missing or need or f"第{i}项缺少可核对的原文"))
    return tuple(points)


def metrics(turn):
    data = turn.decision.metrics()
    if turn.page_counts is not None:
        data["history_count"], data["today_count"] = turn.page_counts
    asked = max(len(turn.decision.needs), len(turn.points), int(bool(turn.count)))
    data.update(tool_stage=turn.tool_stages, tools=turn.tool_names,
                web_calls=turn.web_calls, blocked_queries=turn.blocked_queries,
                opened_count=len(turn.opened_pages),
                read_failures=len(turn.failed_pages), asked=asked,
                supported=sum(point.supported for point in turn.points),
                gap_count=sum(bool(point.missing) for point in turn.points) + asked - len(turn.points),
                claims=[point.metric() for point in turn.points], draft_changed=turn.draft_changed,
                review_mode=turn.review_mode, edit_reasons=turn.review_changes, refreshed=turn.refreshed,
                public_candidates=len(turn.topics), public_bound=len(turn.active_topics),
                evidence_conflict=turn.evidence_conflict or "preserved_score" in turn.review_changes
                or "conflict" in turn.review_changes or bool(turn.bundle and turn.bundle.state == "conflicting"),
                local_maps=sum(len(t.facts.get("maps", ())) for t in turn.active_topics))
    if turn.backup_status:
        data["secondary"] = turn.backup_status
    if turn.backup_mode:
        data["secondary_mode"] = turn.backup_mode
    if turn.backup_changed:
        data["secondary_changed"] = True
    data["chat_backend"] = getattr(turn, "chat_backend", "deepseek")
    if turn.search_errors:
        data["search_errors"] = [code if code in {"timeout", "busy", "unavailable", "no_results", "balance",
                                                 "unauthorized", "invalid_response"} else "other"
                                 for code in turn.search_errors]
    if (turn.want_links or turn.linked_sources) and turn.points:
        data["linked_sources"] = turn.linked_sources
    return data
