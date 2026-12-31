"""Evidence checks and event identity for Tibo's public announcements."""

from __future__ import annotations

import calendar
import re
import unicodedata
from datetime import datetime, timezone
from hashlib import sha256

from packages.core.tibo_sections import event_section
from packages.core.tibo_feed import HANDLE, TRUSTED
from packages.core.tibo_render import has_time_expression, timing_text, validate_timing_quote

TYPES = frozenset(
    {
        "usage_reset",
        "banked_reset",
        "feature_release",
        "quota_change",
        "plan_change",
        "deadline_change",
        "service_update",
    }
)
PHASES = frozenset(
    {
        "scheduled",
        "started",
        "rolling_out",
        "completed",
        "live",
        "delayed",
        "corrected",
        "cancelled",
    }
)
FIELDS = ("products", "audience", "changes", "actions", "background")
_URL = re.compile(r"https?://\S+", re.I)
_CQ = re.compile(r"\[cq\s*:|https?://|[\x00-\x08\x0b\x0c\x0e-\x1f\x7f\u202a-\u202e\u2066-\u2069]", re.I)
_MODEL = re.compile(
    r"(?<![a-z])gpt[- ](?:[a-z]+[- ])?\d+(?:\.\d+)*(?:[- ](?:astra|sol|cyber|mini|nano|pro|codex(?:-max)?))?(?![a-z0-9])|(?<![a-z])gpt[- ]ada(?![a-z])",
    re.I,
)
_PLAN = re.compile(r"(?<![a-z])(?:plus|pro|business(?: standard)?|enterprise|edu|team)(?![a-z])", re.I)
_FACTOR = re.compile(r"(?<![\d.])(\d+(?:\.\d+)?)\s*(?:[x×](?![a-z0-9])|倍|[%％])", re.I)
_CLOCK = re.compile(
    r"(?<!\d)(?:[0-2]?\d:\d\d(?:\s*[ap]\.?m\.?)?|\d{1,2}\s*[ap]\.?m\.?)\s*(?:PST|PDT|PT|ET|EST|EDT|JST|UTC|GMT|Pacific Time|Eastern Time)\b",
    re.I,
)
_RELEASE = re.compile(
    r"\b(?:releas\w*|introduc\w*|launche?[sd]?|roll(?:ing|ed)? out|available|deployed|shipping|shipped|live (?:for|in|now)|now (?:available|supports?|open|on|in)|access to|can now|now you can|expanded|expanding|announc\w*|extended|until|deadline|delayed|effective|free for|doubled|increas\w*)\b|上线|发布|开放|延期|额度",
    re.I,
)
_RESET = re.compile(r"reset(?:ting|s)?\b|rate limits?|usage limit|propagat\w*|back to \d+%|重置", re.I)
_PROGRESS = re.compile(
    r"pressed|propagat\w*|all set|done now|rolled out|(?:give it|takes?) \d+|it is time", re.I
)
_NUMBER = re.compile(r"\d+(?:\.\d+)*")
_WORD_NUM = dict(zip("zero one two three four five six seven eight nine ten".split(), map(str, range(11))))


class InvalidFacts(ValueError):
    """A bounded, locally produced correction hint. Do not include provider output."""


def norm(s):
    return " ".join(unicodedata.normalize("NFKC", s).replace("‐", "-").casefold().split())


def cleaned(raw, limit=220):
    if not isinstance(raw, str) or len(raw) > limit or _CQ.search(raw):
        raise InvalidFacts("正文或字段格式错误，不要输出链接、CQ 码或过长内容")
    s = " ".join(raw.split()).replace("**", "").strip()
    if not s:
        raise InvalidFacts("缺少必要字段")
    return s


def _source(sid, kind, text, author, url, stamp, trusted=True):
    return dict(id=sid, kind=kind, text=text, author=author, url=url, published_at=stamp, trusted=trusted)


def primary(post):
    result = [_source("target", "target", post.text, HANDLE, post.url, post.published_at)]
    if post.quoted_text:
        author = post.quoted_author
        match = re.fullmatch(r"https://x\.com/([a-z0-9_]+)/status/([1-9]\d{16,19})", post.quote_url, re.I)
        trusted = bool(match and author.lower() in TRUSTED and match[1].lower() == author.lower())
        stamp = ((int(match[2]) >> 22) + 1288834974657) / 1000 if trusted else None
        result.append(_source("quote", "quote", post.quoted_text, author, post.quote_url, stamp, trusted))
    return result


def sources_for(post, extras):
    sources = primary(post)
    for ref in extras:
        if not isinstance(ref, dict) or ref.get("kind") not in {"related", "article", "image"}:
            continue
        if not isinstance(ref.get("id"), str) or ref["id"] in {s["id"] for s in sources}:
            continue
        if str(ref.get("author", "")).lstrip("@").lower() not in TRUSTED:
            continue
        sources.append({**ref, "trusted": True})
    return sources


def utc(stamp):
    return datetime.fromtimestamp(stamp, timezone.utc).isoformat() if stamp else None


def materials(sources):
    return [
        dict(
            id=s["id"],
            kind=s["kind"],
            text=s.get("text", ""),
            author=s.get("author", ""),
            published_utc=utc(s.get("published_at")),
            can_cite=s["trusted"],
            direct_article=s.get("direct", False) and s["kind"] == "article",
        )
        for s in sources
    ]


def _authority(sources):
    return " ".join(
        _URL.sub("", s["text"])
        for s in sources
        if s["trusted"] and (s["id"] == "target" or (s["id"] == "quote" and s["author"].lower() != HANDLE))
    )


def screening_hint(post):
    """Only escalate to a reader. These signals never authorize a notification."""
    text = _authority(primary(post))
    if _RESET.search(text) or _PROGRESS.search(text) or _FACTOR.search(text):
        return "quota"
    if (
        _RELEASE.search(text)
        or post.images
        or post.quote_images
        or post.links
        or post.quote_links
        or post.reply_url
        or post.reply_author
    ):
        return "review"
    return ""


def _instants(event, posted):
    """Clock anchors in the same local timezone, independent of prose/qualifiers."""
    instants = []
    for t in event.get("timing", []):
        when = timing_text(t["quote"], t.get("published_at", posted), future=t.get("future", False))
        if match := re.search(r"20\d\d-\d\d-\d\d \d\d:\d\d", when):
            instants.append(match[0])
    return instants


def prior_events(rows):
    """Expose stable references for the editor, including pre-upgrade records."""
    result = []
    for item in rows:
        if not item.get("notify"):
            continue
        events = item.get("events") or [
            {
                "phase": item.get("phase"),
                "event_type": item.get("kind"),
                "headline": item.get("summary", ""),
                "timing": [{"quote": item["timing_quote"]}] if item.get("timing_quote") else [],
            }
        ]
        for i, e in enumerate(events):
            ref = f"{item['id']}:{i}"
            result.append(
                {
                    "id": ref,
                    "published_at": item["published_at"],
                    "event_key": e.get("event_key", ref),
                    "headline": e["headline"],
                    "event_type": e["event_type"],
                    "section": event_section(e),
                    "phase": e["phase"],
                    "products": e.get("products", []),
                    "changes": e.get("changes", []),
                    "audience": e.get("audience", []),
                    "timing": [t["quote"] for t in e.get("timing", [])],
                    "beijing_times": _instants(e, item["published_at"]),
                    "text_key": item.get("text_key", ""),
                    "origin": e.get("origin", ""),
                    "article": e.get("article", ""),
                }
            )
    return result


def _citation(item, sources):
    if not isinstance(item, dict) or not isinstance(item.get("source"), str):
        raise InvalidFacts("证据须标明来源编号")
    sid = item["source"]
    source = sources.get(sid)
    quote = item.get("quote")
    if (
        not source
        or not source["trusted"]
        or not isinstance(quote, str)
        or not 2 <= len(quote.strip()) <= 640
        or norm(quote) not in norm(source["text"])
    ):
        raise InvalidFacts("证据必须是可信资料原文中连续存在的片段，请保留原文标点、大小写和数字")
    return {"source": sid, "quote": quote.strip()}


def _numbers(text):
    text = norm(_URL.sub("", text))
    text = re.sub(r"\b(an?|one)\s+(hour|minute|day|week|month|year)\b", r"1 \2", text)
    numbers = set(_NUMBER.findall(text))
    numbers.update(_WORD_NUM[token] for token in re.findall(r"[a-z]+", text) if token in _WORD_NUM)
    return numbers


def _entities(text):
    text = norm(_URL.sub("", text))
    return {s.replace(" ", "").replace("-", "") for s in _MODEL.findall(text)} | {
        "plan:" + s for s in _PLAN.findall(text)
    }


def _factors(text):
    return {(m[1], "%" if "%" in m[0] else "x") for m in _FACTOR.finditer(norm(text))}


_PLATFORM = re.compile(r"(?<![a-z])(?:windows|mac(?:os)?|ios|android|linux)(?![a-z])", re.I)


def _platforms(text):
    return {"mac" if name.lower() == "macos" else name.lower() for name in _PLATFORM.findall(text)}


def _fact_check(body, cited, product_context):
    """A new number or a scoped claim can't borrow evidence from another event."""
    if not _platforms(body) <= _platforms(product_context):
        raise InvalidFacts("平台必须有本条原文证据")
    for name in ("ChatGPT", "Codex", "Skydive"):
        if name.casefold() in body.casefold() and name.casefold() not in product_context.casefold():
            raise InvalidFacts("产品、平台或适用人群必须能从该条原文证据中确认")
    # Chinese month names are numeric even when the source spells them out.
    # Don't make the month number available for unrelated quantities.
    for n in range(1, 13):
        if re.search(rf"\b(?:{calendar.month_name[n]}|{calendar.month_abbr[n]})\b", cited, re.I):
            body = re.sub(rf"(?<!\d){n}\s*月", "", body)
    if not _numbers(body) <= _numbers(cited):
        raise InvalidFacts("数字未出现在该事件的引文中，请更正或补齐精确引文")
    if not _entities(body) <= _entities(cited) or not _factors(body) <= _factors(cited):
        raise InvalidFacts("模型名、套餐或倍率与该事件证据不符")
    if re.search("所有(?:人|用户)|全体用户|全部用户|全员", body) and not re.search(
        r"\b(?:everyone|all (?:users|(?:chatgpt |codex )?users)|every user|everybody)\b|所有用户|全体用户",
        cited,
        re.I,
    ):
        raise InvalidFacts("未明确全员适用，不能推断所有用户获益")


def _essential(text):
    """Explicit names, plan labels, quantities and deadlines that often get lost."""
    text = _URL.sub("", text)
    plans = set()
    for m in _PLAN.finditer(text):
        if m[0] in {"Plus", "Pro", "Business", "Business Standard", "Enterprise", "Edu", "Team"}:
            plans.add("plan:" + m[0].lower())
    models = {s.lower().replace(" ", "").replace("-", "") for s in _MODEL.findall(text)}
    return plans | models


def _complete(post, events, sources, prior):
    # Only the current announcement and officially quoted news are mandatory.
    # Related documents, history and institutional boilerplate are not a checklist.
    # A follow-up can quote the original announcement to add one platform.
    # For that case the user wants just the delta and a line of previous context.
    if post.quote_url and any(p.get("origin") == post.quote_url for p in prior):
        sources = [s for s in sources if s["id"] != "quote"]
    authority = _authority(sources)
    words = " ".join(_words(e) for e in events)
    proof = " ".join(c["quote"] for e in events for c in e["evidence"])
    times = " ".join(t["quote"] for e in events for t in e["timing"])
    if _platforms(authority) - _platforms(words):
        raise InvalidFacts("保留正文及直接引用的官方公告明确列出的各个平台")
    if _essential(authority) - _entities(words):
        raise InvalidFacts("遗漏正文或直接引用的官方模型名、版本、套餐。保留原文产品全名，历史事实放在背景")
    if not _factors(authority) <= _factors(words):
        raise InvalidFacts("遗漏额度倍率或百分比，请保留数字与单位并区分背景")
    for clock in _CLOCK.finditer(authority):
        if norm(clock[0]) not in norm(times):
            raise InvalidFacts("有明确钟点的公告须提供带时区的 timing 引文，保留时间限定词")
    # Bound unspecific clock mentions to the exact clause. The Python clock
    # converter alone decides whether the day can be inferred.
    for m in re.finditer(
        r"\b(?:until|through|expires?(?: on)?)\s+(?:[A-Z][a-z]{2,9}\s+\d{1,2}(?:st|nd|rd|th)?|20\d\d-\d\d-\d\d)\b",
        authority,
        re.I,
    ):
        if norm(m[0]) not in norm(times):
            raise InvalidFacts("保留有效期至何日的原文 timing 引文")
    for m in re.finditer(
        r"\b(\d+|one|an?)\s+(?:new\s+)?(minutes?|hours?|days?|weeks?|months?|years?|voices?)\b",
        authority,
        re.I,
    ):
        qty = _WORD_NUM.get(m[1].lower(), "1" if m[1].lower() in {"an", "a"} else m[1])
        # 'a week' in 'an hour a week' is the period, not a second entitlement.
        if m[1].lower() in {"an", "a"} and not re.search(
            r"(?:up to|for|each|every|per)\s*$", authority[: m.start()], re.I
        ):
            continue
        unit = {
            "minute": "分钟",
            "hour": "小时",
            "day": "天",
            "week": "周",
            "month": "月",
            "year": "年",
            "voice": "声音|语音|声线|音色|人声",
        }[m[2].lower().rstrip("s")]
        if not re.search(rf"(?<!\d){qty}\s*(?:个|种|款|条)?(?:新)?(?:{unit})", words) and norm(
            m[0]
        ) not in norm(times):
            raise InvalidFacts("请用阿拉伯数字保留时长、次数、数量和对应单位，时限用 timing 表示")
    if re.search(r"\b(?:per|a|each) week\b", authority, re.I) and "周" not in words:
        raise InvalidFacts("漏掉每周这一使用周期")
    if (
        re.search(r"\bfree\b", authority, re.I)
        and re.search(r"up to|included|until", authority, re.I)
        and not re.search("免费|不额外计费|不扣|不收费", words)
    ):
        raise InvalidFacts("须保留免费、包含用量等适用条件")
    for low, high in re.findall(r"\b(\d+)\s*[-–—]\s*(\d+)\s+(?:minutes?|hours?|days?)", authority, re.I):
        if not re.search(rf"{low}\s*[-–—~至到]\s*{high}", words + " " + times):
            raise InvalidFacts("持续时间范围必须保留上下限")
    for number in re.findall(
        r"\b(\d+|one|two|three|four|five)\s+(?:manual |banked |extra |additional )*resets?\b", authority, re.I
    ):
        quantity = _WORD_NUM.get(number.lower(), number)
        count_pattern = "(?:1|一)" if quantity == "1" else quantity
        if not re.search(rf"(?<!\d){count_pattern}\s*(?:次|个|枚)", words):
            raise InvalidFacts("保留原文明确的重置次数，使用阿拉伯数字")
    if not proof.strip():
        raise InvalidFacts("缺少事实依据")


def _words(event):
    return " ".join([event["headline"], *(s for name in FIELDS for s in event[name]), event["time_hint"]])


_NEGATIVE = re.compile(
    r"\b(?:no (?:more |new )?(?:usage )?resets?|not (?:going to |a )?(?:reset|happen)|won['’]t (?:be )?reset|could you|can we|when (?:will|is)|wish (?:we|you)|please reset|if we reset)\b|不会重置|没有重置",
    re.I,
)
_MANUAL = re.compile(
    r"\b(?:manual(?:ly)?|banked|on[- ]demand|reset credits?|use (?:it|them) (?:when|at))\b|手动|储存的?重置",
    re.I,
)


def _check_reset(event, sources):
    if event["event_type"] not in {"usage_reset", "banked_reset"}:
        return
    claims = []
    for c in event["evidence"]:
        source = sources[c["source"]]
        if c["source"] != "target" and (
            source["kind"] == "related" or source["author"].lower() == HANDLE and source["kind"] != "image"
        ):
            continue
        original = norm(source["text"])
        quote = norm(c["quote"])
        # Include the nearest negation/request even if the model dropped it.
        for match in re.finditer(re.escape(quote), original):
            start, end = match.span()
            before = re.split(r"[.?!。！？;]", original[:start])[-1]
            after = "" if quote[-1] in ".?!。！？;" else re.split(r"(?<=[.?!。！？;])", original[end:])[0]
            snippet = before + quote + after
            for sentence in re.split(r"(?<=[.?!。！？;])\s+", snippet):
                sentence = re.sub(r"\bsee you tomorrow\b", "", sentence, flags=re.I)
                if (
                    _RESET.search(sentence)
                    or _PROGRESS.search(sentence)
                    or (
                        re.search(r"\b(?:another|next|second) one\b", sentence)
                        and re.search(r"\breset\b[^?!.]{0,180}[!.]\s*$", original[:start])
                    )
                    or re.search(r"\blimits? (?:were |have been )?restored\b", sentence, re.I)
                ):
                    claims.append(sentence)
    title = event["headline"]
    if event["phase"] not in {"cancelled", "corrected", "delayed"}:
        claims = [text for text in claims if not _NEGATIVE.search(text) and not text.endswith(("?", "？"))]
    if not claims:
        raise InvalidFacts("须有当前肯定式重置证据。不能把旧引用、提问、否定或告别语当作重置通知")
    current = " ".join(claims)
    if _PROGRESS.search(current) and not _RESET.search(current):
        event["indirect"] = True
    if (
        _MANUAL.search(current)
        and event["event_type"] == "usage_reset"
        and not re.search(r"\bautomatically\b|\b(?:another|next) reset\b", current, re.I)
    ):
        raise InvalidFacts("手动发放次数不能写成自动恢复，须使用 banked_reset")
    if event["event_type"] == "banked_reset" and (
        not _MANUAL.search(current) or not re.search(r"手动|自行|机会|次数|储备|可用重置", _words(event))
    ):
        raise InvalidFacts("手动重置次数发放需明确使用方式和依据")
    if event["phase"] in {"scheduled", "started", "rolling_out"} and re.search(
        "已(?:全部|全面)?(?:恢复|完成|重置完)", title
    ):
        raise InvalidFacts("预告或进行中不能写作已完成")
    if (
        event["phase"] in {"completed", "live"}
        and re.search(r"\b(?:will|going to|tomorrow|scheduled)\b", current, re.I)
        and not re.search(
            r"\b(?:done|already|finished|completed|landed|restored|pressed|propagated|back to 100%)",
            current,
            re.I,
        )
    ):
        raise InvalidFacts("尚未发生的重置不能写成已完成")


def _limit_reset_scope(event):
    """A model listed only in a retrospective is not the scope of a future reset.

    If the product name is already preserved in a separate background sentence,
    remove an unsupported title prefix without losing the original information.
    Keep the evidence and never attempt to rewrite an arbitrary sentence.
    """
    if event["event_type"] != "usage_reset" or event["phase"] != "scheduled":
        return
    title = event["headline"]
    name = _MODEL.match(title)
    if not name or not re.match(r"\s*(?:的)?(?:使用)?额度", title[name.end() :]):
        return
    model = name[0]
    if model not in event["products"] or model not in " ".join(event["background"]):
        return
    if any(norm(model) in norm(c["quote"]) and "background" not in c["field"] for c in event["evidence"]):
        return
    event["headline"] = title[name.end() :].lstrip().removeprefix("的")
    event["products"].remove(model)


def _attach_day(text, quote):
    """Bind a separate relative-day sentence to an immediately following deadline."""
    if not _CLOCK.search(quote) or re.search(r"\b(?:yesterday|tomorrow|today)\b", quote, re.I):
        return quote
    # E.g. 'Tomorrow there is another one. Lands by 4pm PST.' The relative
    # day is already explicit. Never infer the current day for this deadline.
    match = re.search(
        r"\b(?:tomorrow|today)\b[^.!?\n]{0,100}\b(?:another one|reset|rollout|next one)\b"
        r"[^.!?\n]{0,90}\.\s+(?:it\s+)?(?:lands?|arrives?|starts?|finishes?|will (?:land|finish))\s+"
        r"(?:by\s+)?\d{1,2}(?::\d\d)?\s*(?:[ap]\.?m\.?)?\s*[a-z]{2,4}\b",
        text,
        re.I,
    )
    if match and norm(quote).rstrip(".") in norm(match[0]) and len(_CLOCK.findall(match[0])) == 1:
        return match[0]
    return quote


def _parse_event(raw, sources):
    if not isinstance(raw, dict):
        raise InvalidFacts("事件必须为对象")
    kind = raw.get("event_type")
    phase = raw.get("phase")
    if not isinstance(kind, str) or not isinstance(phase, str) or kind not in TYPES or phase not in PHASES:
        raise InvalidFacts("事件类型或阶段错误")
    if kind == "feature_release" and phase == "scheduled":
        raise InvalidFacts("仅有未来愿景的功能不作为已上线公告")
    e = dict(event_type=kind, phase=phase, headline=cleaned(raw.get("headline"), 95))
    section = raw.get("section", event_section(e))
    if section not in ("reset", "product"):
        raise InvalidFacts("公告板块只能是 reset 或 product")
    e["section"] = section
    if not re.search(r"[\u3400-\u9fff]", e["headline"]):
        raise InvalidFacts("标题要说清中文结论")
    for field in FIELDS:
        values = raw.get(field, [])
        if not isinstance(values, list) or len(values) > 10:
            raise InvalidFacts("信息字段必须是短句字符串数组")
        e[field] = list(dict.fromkeys(cleaned(v) for v in values))
    e["time_hint"] = cleaned(raw["time_hint"], 110) if raw.get("time_hint") else ""
    if has_time_expression(" ".join([e["headline"], *(s for field in FIELDS for s in e[field])])):
        raise InvalidFacts("正文不可写具体钟点、时区或相对日期；请改用 timing 引文")
    if e["time_hint"] and has_time_expression(e["time_hint"].replace("明天见", "")):
        raise InvalidFacts("time_hint 只表达不确定性，不得自行算日期")
    evidence = raw.get("evidence")
    if not isinstance(evidence, list) or not 1 <= len(evidence) <= 18:
        raise InvalidFacts("每项事件需给出精确原文证据")
    e["evidence"] = []
    for item in evidence:
        c = _citation(item, sources)
        c["field"] = cleaned(item.get("field", "headline"), 120)
        e["evidence"].append(c)
    for citation in e["evidence"]:
        src = sources[citation["source"]]
        if src["kind"] == "article" and src.get("direct"):
            # Compare official announcement permalinks independently from tracking parameters.
            e["article"] = re.split(r"[?#]", src["url"], 1)[0].rstrip("/")
            break
    if not e.get("article") and not any(
        (c["source"] == "target" and _URL.sub("", c["quote"]).strip())
        or sources[c["source"]]["kind"] in {"quote", "image"}
        for c in e["evidence"]
    ):
        raise InvalidFacts("不能只把关联背景作为本条新公告")
    cited = " ".join(c["quote"] for c in e["evidence"])
    # Product names can occur in an adjacent sentence of the same short
    # official post. Numbers and benefits still need event-specific evidence.
    product_context = " ".join(
        sources[c["source"]]["text"] if c["source"] in ("target", "quote") else c["quote"]
        for c in e["evidence"]
    )
    _fact_check(_words(e), cited, product_context)
    _check_reset(e, sources)
    _limit_reset_scope(e)
    times = raw.get("timing", [])
    if not isinstance(times, list) or len(times) > 5:
        raise InvalidFacts("每项时间须独立列出")
    e["timing"] = []
    for row in times:
        t = _citation(row, sources)
        if type(row.get("future", False)) is not bool:
            raise InvalidFacts("时间方向必须为布尔值")
        t["label"] = cleaned(row.get("label", "时间"), 22)
        if has_time_expression(t["label"]) or re.search(r"\d", t["label"]):
            raise InvalidFacts("时间标签不能包含自行推算的数字")
        t["published_at"] = sources[t["source"]].get("published_at")
        prospective = row.get("future", False) or (
            phase == "scheduled" and bool(re.search(r"\b(?:by|will|landing|before)\b", t["quote"], re.I))
        )
        t["future"] = (
            prospective
            and phase not in {"completed", "cancelled"}
            and not re.search(r"\b(?:was|had|yesterday|already|ago|last (?:week|night))\b", t["quote"], re.I)
        )
        source = sources[t["source"]]
        if (
            t["source"] != "target"
            and source["author"].lower() == HANDLE
            and source["kind"] in {"quote", "related"}
        ):
            raise InvalidFacts("不能将 Tibo 旧帖的时间套到新一轮事件")
        # A relative day by itself is not an actionable timestamp. Never turn
        # a sign-off into a deadline. Keep accompanying uncertainty in time_hint.
        if re.fullmatch(
            r"(?:today|tomorrow|in the new year|next year|soon|see you tomorrow)[. !]*", t["quote"], re.I
        ):
            if not e["time_hint"] and not times[1:]:
                e["time_hint"] = "原文未给出确切的执行时刻。"
            continue
        t["quote"] = _attach_day(source["text"], t["quote"])
        if not validate_timing_quote(t["quote"], source["text"], t["published_at"], future=t["future"]):
            raise InvalidFacts(
                "每条 timing.quote 只给一项日期、钟点或时长，须包含完整日期、限定词和偏移；模糊提示只放 time_hint"
            )
        e["timing"].append(t)
    return e


def _fingerprint(text):
    return sha256(norm(text).encode()).hexdigest()


def _link(post, e, raw, prior, text_key):
    """Bind continuations only to previous, visible events. Compare within a chain."""
    parent = raw.get("continues") or ""
    if parent and (not isinstance(parent, str) or parent not in prior):
        raise InvalidFacts("前情必须引用 recent_events 里真实存在的事件编号")
    if e.get("indirect"):
        # e.g. a bare "button pressed" only supports a tentative follow-up
        # when an announcement is identifiable. Never invent a new reset.
        if not parent:
            times = set(_instants(e, post.published_at))
            matches = {
                p["event_key"]: p["id"]
                for p in prior.values()
                if p["event_type"] == e["event_type"]
                and p["phase"] == "scheduled"
                and times.intersection(p["beijing_times"])
            }
            if len(matches) == 1:
                parent = next(iter(matches.values()))
        if not parent or prior[parent]["event_type"] != e["event_type"]:
            raise InvalidFacts("仅有暗示性进度，须关联到已知的同类公告，否则请跳过")
        e["headline"] = "据前文判断，" + e["headline"]
    if not parent and e.get("article"):
        # A link-only post often follows an earlier quote of the same release.
        # Require a matching article or full model identifier, not just "GPT".
        standalone = not _URL.sub("", post.text).strip() and not post.quoted_text
        names = {s for s in _entities(e["headline"]) if s.startswith("gpt")}
        for previous in reversed(list(prior.values())):
            if previous["event_type"] != e["event_type"]:
                continue
            same_article = previous.get("article") == e["article"]
            same_launch = (
                standalone
                and e["event_type"] == "feature_release"
                and e["phase"] == "live"
                and bool(names)
                and names <= _entities(previous["headline"])
                and previous["phase"] == "live"
                and raw.get("material_change") is not True
                and _platforms(e["headline"]) <= _platforms(previous["headline"])
            )
            if same_article or same_launch:
                parent = previous["id"]
                break
    if not parent:
        # A link to the same official announcement is strong identity evidence.
        # Tibo can quote an earlier reset to announce a *different* reset.
        if post.quoted_author.lower() in {"openai", "chatgpt", "openaidevs"} and post.quote_url:
            parent = next(
                (
                    p["id"]
                    for p in reversed(list(prior.values()))
                    if p["origin"] == post.quote_url and p["event_type"] == e["event_type"]
                ),
                "",
            )
    if not parent:
        return True
    old = prior[parent]
    chain = [p for p in prior.values() if p["event_key"] == old["event_key"]]
    last = chain[-1]
    e.update(event_key=old["event_key"], continues=last["id"], previous=last["headline"][:96])
    revised = bool(raw.get("material_change") is True)
    if revised:

        def specifics(title):
            return _entities(title), _numbers(title), _platforms(title)

        revised = (
            any(e[k] and e[k] != last[k] for k in ("changes", "audience", "products"))
            or any(new - old for new, old in zip(specifics(e["headline"]), specifics(last["headline"])))
            or bool(e["timing"] and [t["quote"] for t in e["timing"]] != last["timing"])
        )
    if last["text_key"] == text_key or (not revised and any(p["phase"] == e["phase"] for p in chain)):
        return False
    if (
        e["phase"] in {"scheduled", "started", "rolling_out"}
        and last["phase"] in {"live", "completed", "cancelled"}
        and not revised
    ):
        return False
    if e["phase"] == "rolling_out" and last["phase"] == "started" and not revised:
        return False
    return True


def validate(post, data, materials_in, prior, model):
    if not isinstance(data, dict) or type(data.get("notify")) is not bool or data.get("id") != post.id:
        raise InvalidFacts("必须返回目标 id 和布尔 notify")
    reason = cleaned(data.get("reason") or ("有公告依据" if data["notify"] else "未发现新的公告事实"), 180)
    sources = {s["id"]: s.copy() for s in materials_in}
    transcripts = data.get("image_text", [])
    if not isinstance(transcripts, list) or len(transcripts) > 4:
        raise InvalidFacts("图片转录应为至多四张已提供图片的数组")
    seen_images = set()
    for ref in transcripts:
        if not isinstance(ref, dict) or not isinstance(ref.get("source"), str):
            raise InvalidFacts("图片转录格式错误")
        if ref["source"] in seen_images:
            raise InvalidFacts("同一图片只能转录一次")
        seen_images.add(ref["source"])
        source = sources.get(ref["source"])
        if not source or source["kind"] != "image" or not source.get("image_url"):
            raise InvalidFacts("无法引用未提供的图片")
        source["text"] = cleaned(ref.get("text"), 1800)
    result = {
        "version": 2,
        "notify": False,
        "model": model,
        "reason": reason,
        "events": [],
        "sources": [
            {k: s.get(k) for k in ("id", "kind", "author", "url", "published_at", "trusted")}
            for s in sources.values()
        ],
    }
    if not data["notify"]:
        if data.get("events"):
            raise InvalidFacts("notify=false 与非空 events 冲突")
        return result
    rows = data.get("events")
    if not isinstance(rows, list) or not 1 <= len(rows) <= 6:
        raise InvalidFacts("每条公告应有 1 至 6 个事件")
    # Marketing figures about infrastructure throughput are not a change
    # to user limits or service availability.
    raw_news = _authority(materials_in)
    if (
        all(isinstance(row, dict) and row.get("event_type") == "service_update" for row in rows)
        and re.search(r"\b(?:TPM|compute|infrastructure|GPU fleet)\b", raw_news, re.I)
        and not re.search(
            r"\b(?:outage|back online|recovered|restored|downtime|degraded|incident|unavailable|maintenance|disruption|resolved|slower|interruption)\b",
            raw_news,
            re.I,
        )
    ):
        result["reason"] = "仅披露基础设施或需求数据，没有确认用户权益或可用性变化"
        return result
    parsed = [_parse_event(row, sources) for row in rows]
    _complete(post, parsed, materials_in, prior)
    if sum(len(_words(e)) for e in parsed) > 640:
        raise InvalidFacts("压缩重复措辞，保留事实，全篇控制在 640 字以内")
    anchors = [
        timing_text(t["quote"], t["published_at"], future=t["future"]) for e in parsed for t in e["timing"]
    ]
    result["text_key"] = _fingerprint(
        "\n".join([post.text, post.quoted_text, post.quote_url, *post.images, *post.quote_images, *anchors])
    )
    recent = {p["id"]: p for p in prior}
    if any(
        x["text_key"] == result["text_key"] and 0 <= post.published_at - x["published_at"] < 86400
        for x in prior
    ):
        result["reason"] = "同一公告已播报"
        return result
    seen = set()
    for raw, e in zip(rows, parsed):
        key = (e["event_type"], e["phase"], norm(e["headline"]), tuple(t["quote"] for t in e["timing"]))
        if key in seen:
            continue
        seen.add(key)
        if not _link(post, e, raw, recent, result["text_key"]):
            continue
        event_id = f"{post.id}:{len(result['events'])}"
        e.setdefault("event_key", event_id)
        if e.get("continues"):
            e["origin"] = recent[e["continues"]].get("origin", "")
            e.setdefault("article", recent[e["continues"]].get("article", ""))
        if post.quote_url and any(c["source"] == "quote" for c in e["evidence"]):
            e["origin"] = post.quote_url
        if not any((e["event_key"], e["phase"]) == (p["event_key"], p["phase"]) for p in result["events"]):
            result["events"].append(e)
    if not result["events"]:
        result["reason"] = "同一事件没有实质变化"
        return result
    first = result["events"][0]
    result.update(notify=True, kind=first["event_type"], phase=first["phase"], summary=first["headline"])
    return result


def fallback_allowed(result):
    """The fast path cannot announce a vaguely hinted gain, image or feature."""
    if not result.get("notify"):
        return False
    for e in result["events"]:
        direct = " ".join(c["quote"] for c in e["evidence"] if c["source"] in {"target", "quote"})
        if (
            e["event_type"] == "feature_release"
            or e.get("indirect")
            or not direct
            or any(
                s["kind"] == "image" and any(c["source"] == s["id"] for c in e["evidence"])
                for s in result["sources"]
            )
        ):
            return False
        if e["event_type"] in {"usage_reset", "banked_reset"}:
            if not re.search(r"\breset(?:s|ting)?\b|back to 100%|重置", direct, re.I):
                return False
            if _NEGATIVE.search(direct) and e["phase"] not in {"cancelled", "corrected", "delayed"}:
                return False
        elif not (
            _FACTOR.search(direct)
            or re.search(
                r"\b(?:deadline|until|delay\w*|correction|postponed|cancelled|extend\w*|expires?)\b",
                direct,
                re.I,
            )
        ):
            return False
    return True
