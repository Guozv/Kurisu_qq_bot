"""Bounded checks on the full cited utterance, never just the selected substring.

These checks can disprove specific claims. They are not a general entailment model.
Uncertain claims remain pending and are not injected into normal replies.
"""

from __future__ import annotations

import re
import unicodedata

from .group_memory_policy import is_joke

TERMINAL = frozenset(
    {
        "contradiction",
        "value_mismatch",
        "actor_mismatch",
        "unsupported_joke",
        "duplicate_claim",
        "no_support",
        "superseded",
    }
)
_AMBIGUOUS = re.compile(
    r"听说|据说|传闻|据传|网传|有人说|好像|大概|也许|或许|说不定|猜测|可能|貌似|不确定|如果|假如|要是|万一|假设|据称|转述|(?:小.|他|她|他们)说"
)
_PROPOSE = re.compile(
    r"要不|不如|提议|建议|想不想|考虑一下|怎么样|行不行|可不可以|能否|是否|好不好|[吗嘛么][呢啊呀]?[?？]?$|[?？]"
)
_NEG = re.compile(
    r"并非|绝非|从未|从不|不再|并不|其实不|不是|不要|没(?:有|去|说|答应|同意|参加|报名|确认)|未(?:同意|确认|答应|参加|报名)|拒绝|否认|不(?=喜欢|爱|想|打|去|来|会|能|行|参加|确定|考虑|报名|同意|支持|愿意|做|在|用)|不去了|去不了|来不了|没法|不能"
)
_RHETORICAL = re.compile(
    r"怎么(?:会|可能)|哪(?:会|能|有|可能)|谁(?:说|会|敢)|难道|才不|才没|不是不|并非不|不可能不|不见得"
)
_NOT_CANCELLED = re.compile(r"(?:不(?:会|用|是)?|并未|尚未|未|没(?:有)?)取消")
_CANCEL = re.compile(r"取消|作废|不办了|不去了|停办|终止|解散|停课|不开了|撤销")
_RESCHEDULE = re.compile(r"推迟|延期|延后|改期|暂缓")
_JOKE = re.compile(r"我是(?:马云|秦始皇).{0,12}(?:转|打钱|v我)|骗你的|说笑的|开个玩笑|滑稽|\[狗头\]", re.I)
_SELF = re.compile(
    r"(?:^|[。！,!，\s])(?:我(?:自己|本人)?|本人|俺)(?:喜欢|爱|不|是|在|参加|报名|准备|决定|讨厌|打算|想|支持|愿意|考虑|拒绝|同意|计划|偏好)"
)
_FLAG = re.compile(r"(?:(?:确定|已经|已定|照常|肯定|一定)(?!不)|确认举行|照旧)")
_WEEK = re.compile(r"(?:星期|周|礼拜)([一二三四五六日天])")
_LOCATION = re.compile(
    r"(?:[东南西北中][一二三四五六七八九十百\d]{1,4}(?:教|号)?楼|[A-Za-z]?\d{2,4}教室|[一二三四五六七八九十\d]+号楼|光谷广场|街道口|[东西南北]操场|[东西南北]校区)"
)
_NUMBER = re.compile(
    r"(?<![\d.])(\d+(?:\.\d+)?)\s*(元|人|位|名|个|次|分(?!钟)|小时|分钟|天|公里|千米|米|GB|TB|MB|%|块钱|块)",
    re.I,
)
_CLOCK = re.compile(r"(?<!\d)([01]?\d|2[0-3])[:：]([0-5]\d)(?!\d)")
_CN_CLOCK = re.compile(
    r"(?P<period>早上|上午|下午|晚上|傍晚|中午|凌晨)?(?P<hour>[零一二两三四五六七八九十]{1,3}|\d{1,2})[时点](?P<minutes>半|\d{1,2}分?)?"
)
CALENDAR_DATE = re.compile(
    r"(?<![\da-zA-Z.])(?<!版本)(?:(\d{4})[年./-])?(\d{1,2})[月./-](\d{1,2})[号日]?"
    r"(?![\d.]|\s*(?:元|块|万|千克|公斤|毫升|厘米|米|公里|分|秒|小时|倍|%|GB|TB|MB))",
    re.I,
)
_RELATIVE = re.compile(r"大后天|前天|昨天|今天|今晚|明天|明早|明晚|后天")
_WEEK_SPAN = re.compile(r"(上上|上|这|本|下下|下)(?:周|星期|礼拜)[一二三四五六日天]")
_REPLACEMENT = re.compile(r"(?:改成|改至|改为|改到|换成|换到|换为|更正为|调整为|延期到|推迟到)")
_SPLIT = re.compile(r"[，,。!！;；\n]|但是|不过|而是|其实|只是|改为|改成|改到|换到|换成")
_DIGITS = dict(zip("零一二三四五六七八九两", [*range(10), 2], strict=True))


def clock_values(text: str) -> list[str]:
    times = [f"{int(h):02d}:{m}" for h, m in _CLOCK.findall(text)]
    for period, h, m in _CN_CLOCK.findall(text):
        if h.isdecimal():
            hour = int(h)
        elif "十" in h:
            first, _, last = h.partition("十")
            hour = _DIGITS.get(first, 1) * 10 + _DIGITS.get(last, 0)
        else:
            hour = _DIGITS.get(h, 99)
        if period in {"下午", "晚上", "傍晚"} and hour < 12:
            hour += 12
        if period == "凌晨" and hour == 12:
            hour = 0
        minute = 30 if m == "半" else int(m.rstrip("分") or "0")
        if hour <= 23 and minute < 60:
            times.append(f"{hour:02d}:{minute:02d}")
    return times


def values(text: str) -> dict[str, set]:
    """Compare like-for-like values only. Time changes and event identity are separate decisions."""
    text = unicodedata.normalize("NFKC", text)
    dates = CALENDAR_DATE.findall(text)
    result = {
        "relative": {
            "今天" if v == "今晚" else "明天" if v in ("明早", "明晚") else v for v in _RELATIVE.findall(text)
        },
        "period": {"本" if v == "这" else v for v in _WEEK_SPAN.findall(text)},
        "year": {year for year, _, _ in dates if year},
        "weekday": {x.replace("天", "日") for x in _WEEK.findall(text)},
        "date": {(int(m), int(d)) for _, m, d in dates if 0 < int(m) < 13 and 0 < int(d) < 32},
        "time": set(clock_values(text)),
        "location": set(_LOCATION.findall(text)),
    }
    for n, unit in _NUMBER.findall(text):
        unit = {"块": "元", "块钱": "元", "位": "人", "名": "人", "千米": "公里"}.get(unit, unit)
        result.setdefault("amount_" + unit.lower(), set()).add(n)
    return result


def mismatched(said: str, summary: str) -> bool:
    known = values(said)
    # An explicit replacement supersedes only the fields it changed.
    if _REPLACEMENT.search(said):
        revised = values(_REPLACEMENT.split(said)[-1])
        known.update({key: numbers for key, numbers in revised.items() if numbers})
        summary = _REPLACEMENT.split(summary)[-1]
    return any(known.get(key) and not selected <= known[key] for key, selected in values(summary).items())


def _focus(text: str, summary: str) -> str:
    # Restrict polarity checks to a matching clause. "喜欢跑步，不喜欢游泳" has two signs.
    clauses = [s for s in _SPLIT.split(text) if s]
    if len(clauses) < 2:
        return text

    def overlap(part):
        return sum(part[i : i + 2] in summary for i in range(len(part) - 1))

    return max(reversed(clauses), key=overlap)


def polarity_error(text: str, summary: str) -> bool:
    focus = _focus(text, summary)
    if _NOT_CANCELLED.search(text) and "取消" in summary and not _NOT_CANCELLED.search(summary):
        return True
    if _NEG.search(summary) and not _NEG.search(text) and not _CANCEL.search(text):
        # Opposite direction: an affirmative quote must not acquire a negation.
        if re.search(r"不(?:喜欢|想|打算|同意|支持|爱|考虑|愿意|参加|打|去|用|在)", summary):
            return True
    if _CANCEL.search(text) and not _CANCEL.search(summary):
        if not re.search(r"(?:未|没|不|没有)取消", text) and (
            _CANCEL.search(focus) or _FLAG.search(summary) or re.search(r"(?:^|[，,。])取消了", text)
        ):
            return True
    if _RESCHEDULE.search(text) and _FLAG.search(summary) and not _RESCHEDULE.search(summary):
        return True
    if _NEG.search(focus) and not (_NEG.search(summary) or _CANCEL.search(summary)):
        return True
    return False


def assess(texts: list[str], summary: str, *, category: str, speaker: str = "", claim_subjects=()) -> str:
    """Return a stable diagnostic code. Empty means no local objection."""
    if not texts or not summary:
        return ""
    said = "\n".join(texts)
    if category != "meme" and (is_joke(said) or _JOKE.search(said)):
        return "unsupported_joke"
    if category in {"discussion", "meme"}:
        return ""
    if _RHETORICAL.search(said):
        return "uncertain"
    if _AMBIGUOUS.search(re.sub(r"(?:就)?按[他她]说的(?:办|来|做)", "", said)):
        return "hearsay"
    if _PROPOSE.search(said) and not any(_FLAG.search(t) and not _PROPOSE.search(t) for t in texts):
        return "proposal"
    if len(texts) == 1 and _SELF.search(said) and category == "fact" and speaker:
        if claim_subjects and speaker not in claim_subjects:
            return "actor_mismatch"
    if polarity_error(said, summary):
        return "contradiction"
    if mismatched(said, summary):
        return "value_mismatch"
    return ""


def check_item(item, messages, human_seqs):
    """Resolve *only* the validated sequence numbers, including for old provider envelopes."""
    seqs = item.get("evidence_seqs")
    item.pop("_uncertain", None)
    if not messages or not isinstance(seqs, list):
        return
    refs = [n for n in seqs if type(n) is int and n in human_seqs and 0 < n <= len(messages)]
    if not refs:
        return
    documents = [messages[n - 1] for n in dict.fromkeys(refs)]
    speaker = documents[0].get("speaker", "")
    subjects = item.get("subjects")
    if len(documents) == 1 and item.get("category") == "fact" and _SELF.search(documents[0]["text"]):
        # A model may omit subjects entirely. Match only explicit labels actually
        # present in this batch, never infer a name from a third party's account.
        summary = item["summary"].lstrip(" @")
        for row in messages:
            other = row.get("speaker", "")
            if other and other != speaker and summary.startswith(other) and other not in documents[0]["text"]:
                tail = summary[len(other) :].lstrip("：: ")
                if _SELF.match("我" + tail):
                    raise ValueError("actor_mismatch")
    issue = assess(
        [row["text"] for row in documents],
        item["summary"],
        category=str(item.get("category") or "fact"),
        speaker=speaker,
        claim_subjects=subjects if isinstance(subjects, list) else (),
    )
    if issue in TERMINAL:
        raise ValueError(issue)
    if (
        issue == "proposal"
        and re.search(r"商量|提议|建议|讨论|打算", item["summary"])
        and not _FLAG.search(item["summary"])
    ):
        item.update(category="discussion", correction=False)
        return
    if issue == "proposal" and len(documents) == 1 and not _FLAG.search(item["summary"]):
        # An adjacent response may agree to discuss a plan but cannot confirm it on behalf of everyone.
        following = documents[0]["seq"] + 1
        if (
            following in human_seqs
            and following <= len(messages)
            and re.match(r"^(?:算我一个|可以呀|我也去|好啊|我也参加)", messages[following - 1]["text"])
        ):
            item.update(
                category="discussion", summary=item["topic"] + "（有人提议，待确认）", correction=False
            )
            return
    if issue:
        item.update(conflict=True, correction=False, _uncertain=issue)


def neutralize(text, issues):
    """Do not keep an unverified assertion via the shorter parallel summary."""
    if not text or not issues:
        return text
    fragments = re.split(r"(?<=[；。！？;!\n])", text)
    kept = [
        frag
        for frag in fragments
        if not any(
            (len(topic) >= 2 and topic in frag) or (len(proposal) >= 3 and proposal.rstrip("。") in frag)
            for topic, proposal in issues
        )
    ]
    return "".join(kept).strip() or "本段讨论的结论尚未核实。"
