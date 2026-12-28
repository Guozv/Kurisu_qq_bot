"""Local curriculum comparison. Never copy transcript prose or marks into the result."""

from __future__ import annotations

import re
import unicodedata
from collections import Counter, defaultdict
from dataclasses import dataclass
from decimal import Decimal

# Match only the supported left-to-right layout. A title alone does not identify
# a supplement, and guessing the column order can turn a mark into credits.
_HEAD = re.compile(
    r"(?:课程名称|科目名称|课程名|科目)(?:课程代码|课程性质|性质|类别|课程类别|学时|课程编号)*学分(?:考试|考核|总评|最终|修读)?(?:成绩|分数|结果|状态)"
)
_CODE = r"[A-Za-z]{1,8}[0-9]{2,5}(?:[A-Za-z])?"
_CREDIT = r"(?:[0-9]|[12][0-9])(?:\.[0-9]{1,2})?"
_MARK = (
    r"未通过|不通过|不及格|不合格|未修读|缓考|缺考|旷考|在修|修读中|退课|弃考|取消|"
    r"免修|免考|免听|转认|认定|重修|补考|合格|通过|及格|已修|优秀|良好|中等|优|良|中|[A-DF][+-]?|[PF]"
)
_PAIR = re.compile(
    rf"(?<!\S)(?P<credit>{_CREDIT})(?: +(?P<number>100(?:\.0+)?|[0-9]{{1,2}}(?:\.[0-9]+)?)| *(?P<mark>{_MARK}))(?=$|[ (])"
)
_PRIVATE = re.compile(
    r"姓名|学号|电话|证件|邮箱|密码|身份证|绩点|验证码|地址|出生|联系方式|签名|网址|https?|@|[0-9]{6}", re.I
)
_TERM = re.compile(r"(?:(?:20\d\d\s*[-~至]\s*20\d\d\s*)?学年\s*)?第\s*[0-9一二三四五六七八]+\s*学期")
_PUNCT = re.compile(r"^(?:[\u3400-\u9fffA-Za-z0-9 （）()+./·-]){1,80}$")


def _lines(parts):
    """Use page/row numbers only. Labels may contain private sheet names."""
    for i, (label, body) in enumerate(parts, 1):
        pos = re.search(r"第\s*([0-9]{1,5})\s*([页行])", label)
        location = f"第{pos[1]}{pos[2]}" if pos else f"段{i}"
        for raw in unicodedata.normalize("NFKC", body).splitlines():
            raw = re.sub(r"(?:^|\|)\s*[A-Z]{1,3}=", " ", raw)
            line = " ".join(raw.replace("|", " ").split())
            if line:
                yield location, line


@dataclass(frozen=True)
class _Record:
    name: str
    code: str
    credit: Decimal
    status: str
    location: str


def _records(parts):
    reading = False
    for loc, line in _lines(parts):
        if _HEAD.search(line.replace(" ", "")):
            reading = True
            continue
        if not reading:
            continue
        line = _TERM.sub(" ", line)
        offset = 0
        for pair in _PAIR.finditer(line):
            prefix = line[offset : pair.start()].strip()
            offset = pair.end()
            if not prefix or _PRIVATE.search(prefix) or not _PUNCT.fullmatch(prefix):
                continue
            if re.search(r"合计|总计|学分(?!析)|课程名称|备注", prefix):
                continue
            code = re.search(rf"(?<!\w)({_CODE})(?!\w)", prefix)
            if code:
                prefix = prefix[: code.start()] + prefix[code.end() :]
            prefix = re.sub(r"(?:^| )(?:必修|选修|限选|任选|专业选修|专业必修)(?=$| )", "", prefix)
            name = re.sub(r"^[0-9]{1,3}[. ]+", "", prefix.strip())
            if not re.search(r"[\u3400-\u9fffA-Za-z]", name):
                continue
            if pair["number"]:
                passed = Decimal(pair["number"]) >= 60
                status = "通过" if passed else "未通过"
            else:
                mark = pair["mark"].strip()
                if (
                    mark in {"通过", "合格", "已修", "及格", "优秀", "良好", "中等", "优", "良", "中", "P"}
                    or mark[0] in "ABCD"
                ):
                    status = "通过"
                elif mark in {"未通过", "不通过", "不及格", "不合格", "F", "缺考", "旷考"}:
                    status = "未通过"
                elif mark in {"在修", "修读中"}:
                    status = "在修"
                else:
                    status = "待核对"
            yield _Record(name, code[1].upper() if code else "", Decimal(pair["credit"]), status, loc)


def is_transcript(parts) -> bool:
    """A supported table header followed by at least one plausible course row."""
    return next(_records(parts), None) is not None


# No programme-specific credit or direction thresholds. The plan's own table,
# not its by-semester example or a transcript footer, determines the minima.
_SECTIONS = {
    "素质教育基础课程": "素质教育",
    "学科(专业)基础课程": "学科基础",
    "学科基础课程": "学科基础",
    "专业基础课程": "专业基础",
    "专业(必修)核心课程": "专业核心",
    "专业核心课程": "专业核心",
    "专业选修课程": "专业",
    "集中实践": "集中实践",
}
_PLAN_ROW = re.compile(
    rf"^(?:[0-9]{{1,3}}[ .]+)?(.{{1,60}}?) +({_CODE}) +(必修|选修) +({_CREDIT})(?: |$)(.*)"
)
_TOTAL = re.compile(
    r"(?:(.+?) )?(必修|选修|合计) ([0-9]{1,3}(?:\.[0-9]{1,2})?) [0-9]{1,4}(?:\+[0-9]{1,2}W|W)? [0-9]{1,3}(?:\.[0-9]{1,2})?%?"
)
_TERM_TITLE = re.compile(
    r"^(第[一二三四五六七八九十0-9]{1,2}学年[春秋上下]季?学期|第[一二三四五六七八九十0-9]{1,2}学期)$"
)
_DIRECTION = re.compile(r"^([\u3400-\u9fff]{1,14})类选修课程$")
_NEEDED = re.compile(r"(?:方向中的|至少覆盖|至少涵盖)([一二两三四五六七八九十1-9])个方向")
_NUMBER = "零一二三四五六七八九十"
_DIRECTION_COUNT = "专业选修方向数"


def _key(name):
    compact = re.sub(r"\s+", "", name).casefold()
    compact = re.sub(r"(?:\(?重修\)?|\(?补考\)?)$", "", compact)
    return re.sub(r"\(本研衔接\)$", "", compact)


def _alias(name):
    # These transformations are only for finding possible aliases, never
    # evidence for an automatic equivalence or an award of credit.
    return re.sub(r"(?<=[\u3400-\u9fff])[a-d](?=\(|$)", "", _key(name).replace("及", "与"))


def _fmt(value):
    return format(value.normalize(), "f")


def _category(section, nature):
    return section + nature if section else nature


def _heading(line):
    text = re.sub(r"^\([一二三四五六七八九十0-9]+\)", "", line)
    return next(
        (label for title, label in _SECTIONS.items() if text == title or text.startswith(title + "(")), ""
    )


@dataclass
class _Course:
    code: str
    name: str
    credit: Decimal
    category: str
    location: str
    direction: str = ""
    term: str = ""


def _curriculum(parts):
    courses = {}
    limits = {}
    issues = set()
    ambiguous = set()
    section = direction = term = ""
    table = ""

    def limit(name, value, loc):
        value = Decimal(value)
        if value > 400:
            return
        if name in limits and limits[name][0] != value:
            ambiguous.add(name)
            issues.add(f"方案内的{name}要求不一致")
        limits[name] = value, loc

    for loc, line in _lines(parts):
        text = line.replace(" ", "")
        if "课程性质学分学时学分占比" in text:
            table, section = "distribution", ""
            continue
        if "课外学时学分修读要求" in text or "课外必修课程学时学分修读要求" in text:
            table, section = "outside", "课外"
            continue
        if "教学进程学期计划表" in text or _TERM_TITLE.fullmatch(text):
            table, section, direction = "schedule", "", ""
            term = text if _TERM_TITLE.fullmatch(text) else ""
            continue
        if "教学进程计划表" in text:
            table, section = "courses", ""
            continue
        if m := _NEEDED.search(text):
            count = int(m[1]) if m[1].isdigit() else _NUMBER.index(m[1].replace("两", "二"))
            limit(_DIRECTION_COUNT, count, loc)
        if m := re.search(r"专业选修课程.{0,30}总分至少(\d{1,3}(?:\.\d{1,2})?)学分", text):
            limit("专业选修", m[1], loc)
        if m := re.search(r"美育类课程(\d{1,2}(?:\.\d{1,2})?)学分", text):
            limit("美育", m[1], loc)
        if title := _heading(text):
            if text.startswith("(") or table != "distribution":
                table = "courses"
            section, direction = title, ""
            continue
        if m := _DIRECTION.fullmatch(text):
            table, section, direction = "courses", "专业", m[1]
            continue
        if table == "distribution":
            if m := _TOTAL.fullmatch(line):
                name, nature, total = m.groups()
                if nature == "合计" and not name:
                    limit("课内合计", total, loc)
                    table, section = "", ""
                elif nature != "合计":
                    group = _heading(name.replace(" ", "")) if name else section
                    if group:
                        limit(_category(group, nature), total, loc)
                continue
        if table == "outside":
            if m := re.fullmatch(r"合计 ([0-9]{1,3}(?:\.\d{1,2})?) \d{1,4}", line):
                limit("课外必修", m[1], loc)
                table, section = "", ""
            continue
        if table == "courses" and section:
            if m := re.fullmatch(r"(必修|选修)要求合计 ([0-9]{1,3}(?:\.\d{1,2})?)(?: .*|$)", line):
                limit(_category(section, m[1]), m[2], loc)
                continue
        row = _PLAN_ROW.fullmatch(line)
        if not row:
            continue
        name, code, nature, amount, _ = row.groups()
        if _PRIVATE.search(name) or not _PUNCT.fullmatch(name):
            continue
        code = code.upper()
        name = re.sub(r"\(\s*[0-9]+\s*[-–—~至]\s*[0-9]+\s*学期\s*\)", "", name).strip()
        record = _Course(code, name, Decimal(amount), _category(section, nature), loc, direction, term)
        previous = courses.get(code)
        if not previous:
            courses[code] = record
        elif (
            _key(previous.name) != _key(name)
            or previous.credit != record.credit
            or not previous.category.endswith(nature)
        ):
            ambiguous.add(code)
            issues.add("培养方案中有同码课程的名称、性质或学分不一致")
        elif table == "schedule":
            previous.term = term
        elif (
            not record.credit and nature == "必修" and "集中实践必修" in (record.category, previous.category)
        ):
            # Zero-credit mandatory labs may be listed with the lecture AND
            # as a practice requirement. Keep exactly one record by code.
            if record.category == "集中实践必修":
                courses[code] = record
        elif previous.category != record.category or previous.direction != direction:
            ambiguous.add(code)
            issues.add("培养方案中有同码课程归属冲突")
    for key in ambiguous:
        limits.pop(key, None)
        courses.pop(key, None)
    return courses, limits, issues


def analyze(plan_parts, transcript_parts):
    """Return scoped, JSON-safe evidence for *matched* requirements only.

    Transcript rows are used locally. No names originating from the transcript,
    grades, free-form notes, or raw source labels are included in the result.
    """
    courses, limits, issues = _curriculum(plan_parts)
    exact = defaultdict(list)
    aliases = defaultdict(list)
    for course in courses.values():
        exact[_key(course.name)].append(course)
        aliases[_alias(course.name)].append(course)

    unresolved = Counter()
    matched = defaultdict(list)
    candidates = set()
    rows = list(_records(transcript_parts))
    passed = [r for r in rows if r.status == "通过"]
    raw_credits = sum((r.credit for r in passed), Decimal(0))
    for record in rows:
        if record.code:
            options = [courses[record.code]] if record.code in courses else []
        else:
            options = exact[_key(record.name)]
        if not options:
            possible = aliases[_alias(record.name)]
            if len(possible) == 1 and possible[0].credit == record.credit:
                candidates.add(possible[0].name)
            else:
                unresolved["无唯一方案对应项"] += 1
            continue
        if len(options) != 1:
            unresolved["同名不同码"] += 1
            continue
        selected = options[0]
        if _key(record.name) != _key(selected.name) or record.credit != selected.credit:
            unresolved["课名或学分不一致"] += 1
            continue
        matched[selected.code].append(record)

    counted = {}
    totals = Counter()
    directions = set()
    grouped = defaultdict(list)
    other = defaultdict(list)
    duplicates = 0
    zero = 0
    for code, records in matched.items():
        course = courses[code]
        passes = [r for r in records if r.status == "通过"]
        if not passes:
            statuses = {r.status for r in records}
            if "待核对" in statuses:
                unresolved["免修、转认或结果待核对"] += 1
            state = "待核对" if "待核对" in statuses else "在修" if "在修" in statuses else "未通过"
            other[state].append(f"{course.name}(成绩单{records[0].location})")
            continue
        award = passes[0]
        counted[code] = course.credit
        duplicates += len(records) - 1
        zero += int(not course.credit)
        totals[course.category] += course.credit
        if course.direction and course.credit:
            directions.add(course.direction)
        grouped[course.category, course.location, award.location].append(
            f"{course.name} {_fmt(course.credit)}"
        )
    total = sum(counted.values(), Decimal(0))
    verified = bool(counted)
    for reason, count in unresolved.items():
        issues.add(f"{count} 条{reason}")
    if candidates:
        issues.add("可能的别名，未计入：" + "、".join(sorted(candidates)[:12]))
    if not courses:
        issues.add("培养方案缺少可识别的课程表")
    if not matched:
        issues.add("缺少能按课名或课程代码及学分核对的成绩单记录")

    brief = (
        f"已在成绩单和方案中核对出 {len(counted)} 门已通过课程，按课程去重后可对应 {_fmt(total)} 学分"
        + (f"（含 {zero} 门零学分课程）" if zero else "")
        + "。这里只统计一致匹配项，未匹配的课程还需核对。"
        if verified
        else "尚不能可靠核定已修学分，请核对成绩单和培养方案的课程名称及学分栏。"
    )
    evidence = [
        brief,
        f"成绩单{'、'.join(dict.fromkeys(row.location for row in rows))}共识别 {len(rows)} 条，"
        f"其中按通过初筛 {len(passed)} 条，逐行学分和 {_fmt(raw_credits)}。含未分类及可能重复的记录，不等于毕业认定学分。",
        "仅核对当前资料。百分制按 60 分及格初筛，判定结果应以教务认定为准。"
        "已匹配学分不是全部已修学分，差额不等于实际缺口。未列出的课程不能当作未修。",
    ]
    if duplicates:
        evidence.append(f"重复或重修记录合并 {duplicates} 条，同一课程只计一次。")
    for (group, plan_ref, record_ref), entries in grouped.items():
        evidence.append(
            f"已通过·{group}（方案{plan_ref}，成绩单{record_ref}，单位学分） " + "、".join(entries)
        )
    for status, items in other.items():
        evidence.append(f"{status}，未计入 " + "、".join(items))
    for name, (amount, loc) in limits.items():
        if name == _DIRECTION_COUNT:
            continue
        if amount > 0:
            evidence.append(f"方案{loc} {name}要求 {_fmt(amount)} 学分。")
    for name, amount in totals.items():
        msg = f"{name}已核对 {_fmt(amount)} 学分"
        if name in limits and limits[name][0] > 0:
            diff = max(Decimal(0), limits[name][0] - amount)
            msg += f"，与该项要求的差额 {_fmt(diff)} 学分"
        evidence.append(msg + "。")
    if directions or _DIRECTION_COUNT in limits:
        msg = f"已匹配的专业选修方向 {len(directions)} 个"
        if directions:
            msg += f"（{'、'.join(sorted(directions))}）"
        if _DIRECTION_COUNT in limits:
            amount, loc = limits[_DIRECTION_COUNT]
            msg += f"，方案{loc}要求至少 {_fmt(amount)} 个方向"
        evidence.append(msg + "。")
    if issues:
        evidence.append("待核对 " + "；".join(sorted(issues)))
    summary = []
    for name in ("专业选修", "集中实践选修"):
        if name in totals and name in limits and limits[name][0] > 0:
            required, loc = limits[name]
            delta = max(Decimal(0), required - totals[name])
            summary.append(
                f"{name}已核对 {_fmt(totals[name])} / {_fmt(required)} 学分，按已匹配项相差 {_fmt(delta)} 学分（方案{loc}）。"
            )
    if directions and _DIRECTION_COUNT in limits:
        count, loc = limits[_DIRECTION_COUNT]
        summary.append(
            f"已覆盖 {len(directions)} 个方向（{'、'.join(sorted(directions))}），方案{loc}要求至少 {_fmt(count)} 个。"
        )
    return dict(
        summary="\n".join(summary),
        verified=verified,
        brief=brief,
        evidence="\n".join(evidence),
        uncertain=sorted(issues),
        records=len(rows),
        passed_rows=len(passed),
        raw_credits=_fmt(raw_credits),
        matched=len(counted),
        credits=_fmt(total),
        totals={name: _fmt(amount) for name, amount in totals.items()},
        requirements={name: _fmt(r[0]) for name, r in limits.items()},
        directions=sorted(directions),
    )


_TRANSCRIPT_SIGNAL = re.compile(
    r"(?:本科生|研究生|学生)?成绩(?:单|表|一览表|汇总表)|平均学分绩点|"
    r"(?:课程名称|科目名称).{0,22}(?:学分.{0,12}(?:成绩|分数)|(?:成绩|分数).{0,12}学分)|"
    r"academictranscript|transcriptofrecords|(?:course|subject).{0,20}(?:credits?grade|gradecredits?)",
    re.I,
)


def sensitive(parts, name=""):
    """A weak signal may block disclosure. It cannot grant access or certify a match."""
    if re.search("成绩单|成绩表|transcript", name, re.I):
        return True
    return any(_TRANSCRIPT_SIGNAL.search(re.sub(r"[\s|]", "", text)) for _, text in parts) or is_transcript(
        parts
    )


def overview(parts):
    rows = list(_records(parts))
    if not rows:
        return "检测到成绩资料，但无法确认列顺序。请核对课程名、学分和成绩列，不会将原表交给模型。"
    passed = [r for r in rows if r.status == "通过"]
    total = sum((r.credit for r in passed), Decimal(0))
    return (
        f"本地识别 {len(rows)} 条课程记录，其中 {len(passed)} 条初筛通过，逐行合计 {_fmt(total)} 学分。"
        "百分制按 60 分初筛，重复和未分类记录仍需核对。若要继续选课分析，请引用培养方案或相应的摘选版。"
    )


def protected_input(c, item):
    """Prevent direct Python tool prompts or stdout from including academic records."""
    if sensitive([], item["name"]):
        return True
    if item.get("status") is None:
        return False
    if item["status"] != "ready":
        return True
    rows = c.execute(
        "SELECT location,body FROM private_passages WHERE doc=? ORDER BY id", (item["id"],)
    ).fetchall()
    return sensitive(rows)
