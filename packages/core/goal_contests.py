"""Conservative extraction from public contest announcements, never from a search summary."""

from __future__ import annotations

from datetime import datetime, timezone
import re
import unicodedata

from .agent_metrics import ZONE
from .goal_event_facts import fingerprint
from .goal_tools import safe_text


def accepts(spec):
    if "screening" in spec:
        return spec["screening"] == "cash_contest"
    # Preserve the existing verification contract of previously authorized, untyped subscriptions.
    objective = spec.get("objective", "")
    return bool(re.search("奖金|现金", objective) and re.search("比赛|竞赛|赛事|挑战赛|黑客松", objective))


_FIELDS = (
    re.compile(r"算法|编程|程序设计|algorithm(?:ic)?|programming", re.I),
    re.compile(
        r"人工智能|(?<![a-z])AI(?![a-z])|机器学习|深度学习|大模型|数据挖掘|计算机视觉|"
        r"machine learning|deep learning|artificial intelligence|computer vision|\bLLMs?\b",
        re.I,
    ),
    re.compile(r"运筹|组合优化|调度优化|路径优化|operations research|optimi[sz]ation", re.I),
)
_EVENT = re.compile(r"比赛|大赛|赛事|竞赛|挑战赛|黑客松|hackathon|competition|challenge|contest", re.I)
_LIST = re.compile(
    r"合集|汇总|盘点|一览|大全|导航|榜单|推荐(?!系统|算法)|日历|列表|往届|回顾|获奖名单|汇编|精选|"
    r"\d+场|(?:competitions|challenges|contests|hackathons)\b|roundup|calendar",
    re.I,
)
_CLOSED = re.compile(
    r"(?:报名|注册|赛事|比赛|竞赛)(?:现已|已经|已|均已)(?:结束|截止|关闭|取消)|停止报名|"
    r"未开放报名|尚未开放|已完赛|已结束|已截止|已过期|已关闭报名|已取消|圆满落幕|获奖公示|报名通道已关闭|registration (?:is )?closed|competition (?:has )?ended",
    re.I,
)
_OPEN = re.compile(
    r"报名中|正在报名|开放报名|报名已开启|报名(?:现已|正式)开放|即日起(?:可|开始)?报名|"
    r"registration (?:is )?(?:now )?open\b",
    re.I,
)
_NUMBER = r"(?:\d{1,3}(?:,\d{3}){1,3}|\d{1,12})(?:\.\d{1,2})?\s*[万千亿kK]?"
_MONEY = rf"(?:{_NUMBER}\s*(?:人民币|美元|欧元|英镑|元)|(?:人民币|USD|CNY|RMB|[$¥€£])\s*{_NUMBER}(?:元)?)"
_AWARD = (
    r"(?:总?现金奖金|总奖金|奖金池?|现金奖励|奖池|一等奖|冠军奖金|cash prizes?|prize (?:pool|money)|prizes?)"
)
_PRIZE = re.compile(
    rf"(?:{_AWARD}[:为是达共计约含高至有总额\s]*(?:of |不低于|不少于)?{_MONEY}|(?<![0-9.,-]){_MONEY}\s*(?:的|in\s+)?{_AWARD})",
    re.I,
)
_NEGATIVE = re.compile(
    r"非现金|无(?:任何|现金)?奖金|不(?:设|含|提供|发放)(?:现金|奖金)|无现金|"
    r"不兑(?:换)?现金|不可提现|不予兑现|奖品券|购物卡|话费|虚拟奖励|拟设|预计|尚未确定|往届|上届|去年|"
    r"待定|另行通知|等值|价值|代金券|礼品卡|算力券|积分|优惠券|实物|抵用券|代币|虚拟币|奖金待确认|"
    r"京东\s*E?卡|购物券|消费券|奖品|奖学金|学费|抵扣|储值卡|充值卡|礼券|"
    r"no (?:cash|prizes?)|non[- ]cash|credits?|gift cards?|vouchers?|\bTBD\b",
    re.I,
)
_MOMENT = (
    r"(?:(?P<year>20\d\d)[年./-])?(?P<month>\d{1,2})[月./-](?P<day>\d{1,2})(?:日|号)?"
    r"(?:\s*(?:北京时间|T)?\s*(?P<hour>\d{1,2})(?::(?P<minute>\d{2})(?::00)?|[点时](?:(?P<min>\d{1,2})分)?))?"
    r"(?:\s*\(?(?P<tz>UTC|GMT|Z|北京时间)\)?)?"
)
# A submission, judging or payment deadline cannot establish eligibility to enter.
_DEADLINE = re.compile(
    r"(?:(?:报名|注册|参赛报名)(?:截止|截至)(?:日期|时间|日)?|报名时间[至到]|"
    r"(?:registration|entry|sign.up) deadline|registration closes)"
    r"(?:[:为至到于\s]|延长至|延期至|延至|调整为|北京时间)*" + _MOMENT,
    re.I,
)
_REVERSE_DEADLINE = re.compile(
    r"(?:报名|注册)(?:将于|于|时间为)?\s*" + _MOMENT + r"\s*(?:截止|结束|关闭)",
    re.I,
)
_STUDENTS = re.compile(
    r"(?:全国|国内|中国(?:大陆|境内)?|全球|世界各地|境内)(?:各(?:地|类)?)?(?:普通)?(?:高校|大学|高等院校)?"
    r"(?:全日制)?(?:在读|在校)?(?:本科(?:生|学生)|大学生|高校学生|高校在校生|在校学生|在校生)"
    r"|(?:面向|开放给)(?:全球公众|所有人|全球所有人|全球选手)(?:开放|参赛|报名)?"
    r"|(?:不限国籍|全球)(?:的)?(?:在校)?本科生"
    r"|(?:undergraduates? (?:worldwide|in (?:mainland )?china)|open to (?:everyone|all) worldwide)",
    re.I,
)
_SOLO = re.compile(
    r"(?:个人|单人|独立)(?:可|可独立|独立|方式|形式|线上|在线)?(?:参赛|参加比赛|参加竞赛)"
    r"|(?:个人|单人)(?:或|和|/|、)(?:团队|组队|多人)(?:均可)?参赛"
    r"|(?:每队|队伍|团队|参赛)(?:人数)?[: ]*(?:为|限)?1(?:\s*[-~至到]\s*\d+)?\s*人"
    r"|个人赛|individual participation|solo entries|compete individually|team size[: ]+1\b",
    re.I,
)
_REMOTE = re.compile(
    r"(?:全程|全部|完全)?(?:线上|在线)(?:个人|单人)?(?:进行|参赛|赛制|比赛|举办|竞赛|赛(?!道)|完成|参与|提交参赛)"
    r"|全程(?:均)?(?:为|采用)?(?:线上|在线)|(?:参赛方式|比赛形式|比赛方式|赛制)[: ]*(?:线上|在线)"
    r"|(?:fully|entirely) online|online (?:competition|contest|challenge|participation)|remote participation",
    re.I,
)
_RESTRICTIONS = re.compile(
    r"(?:只限|仅限?|限于|只(?:面向|接受))(?:(?:在读|在校|全日制|面向|接受|高校|国内|全国|中国)){0,3}"
    r"(?:本校|企业|高校教师|研究生|硕士|博士|境外|海外|国外|团队|组队)|"
    r"(?:研究生|境外|海外|国外|团队)(?:专属|限定)|(?:资格|规则|参赛条件)(?:尚未公布|待定)|"
    r"(?:不含|不面向|不接受|不允许|不支持|不可|不得|禁止|不开放|排除|拒绝|不包括).{0,12}(?:本科|大陆|中国|国内|线上|个人|单人|独立)|"
    r"(?:本科生|大陆|中国|国内|个人|单人|独立)(?:选手|学生|报名|参赛)?(?:不得|除外|禁止|不能|不被允许|不允许|不可|不接受|不支持)|"
    r"(?:自动|统一|强制)组队|(?:报名|注册)后(?:还)?(?:需|必须)(?:加入|组成|组建)?(?:队伍|团队|组队)|"
    r"(?<!无)(?<!不)(?:必须|须|需|仅限?|只能|强制|要求)(?:自行|以|由)?(?:组建|组成|加入|建立)?(?:\d+人)?(?:组队|团队|团体|队伍)|"
    r"(?:组队|团队|每队|队伍|参赛人数)[^0-9.,。]{0,8}(?:至少|不少于|最少|最低|限|为|:)?\s*[2-9二三四五六七八九十](?:\s*[-~到至]\s*\d+)?\s*人|"
    r"(?<!无需)(?<!不要求)(?<!无)(?<!不含)线下|必须到场|现场(?:参赛|决赛|答辩)|"
    r"teams only|must (?:form|join) a team|(?<!under)graduate students only|excluding china|in.person required|on.site final|"
    r"(?:no|not open to|excludes?) (?:solo|individual|undergraduate|china|mainland china)|"
    r"(?:solo entries|individual participation|china) (?:not allowed|excluded|not permitted)",
    re.I,
)


def _eligibility(objective, text):
    required = (
        (r"本科|大学生", _STUDENTS),
        (r"个人|单人|独立", _SOLO),
        (r"线上|在线|远程", _REMOTE),
    )
    rules = [rule for requirement, rule in required if re.search(requirement, objective)]
    if rules and _RESTRICTIONS.search(text):
        return
    details = []
    for rule in rules:
        match = rule.search(text)
        if not match:
            return
        if not any(match[0] in existing for existing in details):
            details.append(match[0])
    return details


def _prize(text):
    for match in _PRIZE.finditer(text):
        context = text[max(0, match.start() - 24) : match.end() + 16]
        if _NEGATIVE.search(context) or not re.search("[1-9]", match[0]):
            continue
        return match[0].strip()


def _registration(text, published, now):
    dates = [*_DEADLINE.finditer(text), *_REVERSE_DEADLINE.finditer(text)]
    today = datetime.fromtimestamp(now, ZONE)
    if not dates:
        if not _OPEN.search(text) or (published and published.year < today.year):
            return
        if re.search(r"截止|截至|deadline|registration closes", text, re.I):
            return
        return 0, "报名开放，截止时间待核对", ""
    cutoffs = set()
    for m in dates:
        if not m["year"] and not published:
            return
        if re.search(r"暂定|预计|拟于|可能|评审|颁奖|投票|答辩", text[max(0, m.start() - 8) : m.start()]):
            return
        if re.match(r"\s*(?:[+-]\d|[A-Z]{2,4}\b|下午|上午|晚上|当地时间)", text[m.end() :]):
            return
        tz = timezone.utc if m["tz"] and m["tz"] != "北京时间" else ZONE
        try:
            date = datetime(
                int(m["year"] or published.year),
                int(m["month"]),
                int(m["day"]),
                int(m["hour"] or 0),
                int(m["minute"] or m["min"] or 0),
                tzinfo=tz,
            ).astimezone(ZONE)
        except ValueError:
            return
        if m["hour"]:
            if date.timestamp() <= now:
                return
            cutoffs.add((date.timestamp(), "", str(date.year)))
        else:
            # A date alone is evidence of a day, not a precise time for a DDL.
            if date.date() <= today.date():
                return
            cutoffs.add((0, f"截止日期 {date:%Y-%m-%d}，具体时间待核对", str(date.year)))
    if len(cutoffs) == 1:
        return cutoffs.pop()


def extract(settings, objective, evidence, body, now):
    title = evidence["title"]
    if not evidence["url"] or not _EVENT.search(title) or _LIST.search(title):
        return
    # Keep list pages from lending one contest another contest's prize or deadline.
    body = unicodedata.normalize("NFKC", body[:60000])
    body = re.split(
        r"相关推荐|相关赛事|更多赛事|其他赛事|其他比赛|related contests", body, maxsplit=1, flags=re.I
    )[0]
    if any(_LIST.search(line) and _EVENT.search(line) for line in body.splitlines()[:3]):
        return
    headings = re.findall(r"(?:^|[。;\n])\s*([^:。;\n]{1,50}(?:比赛|大赛|竞赛|挑战赛|黑客松))(?=:|\n)", body)
    if len(set(headings)) > 1 or any(h not in title and title not in h for h in headings):
        return
    text = " ".join((title + " " + body).split())
    interests = [field for field in _FIELDS if field.search(objective)]
    if interests and not any(field.search(title + " " + body[:500]) for field in interests):
        return
    qualifications = _eligibility(objective, text)
    if qualifications is None or _CLOSED.search(text):
        return
    prize = _prize(text)
    if not prize or safe_text(prize, settings, 100) != prize:
        return
    published = datetime.fromtimestamp(evidence["at"], ZONE) if evidence["at"] else None
    registration = _registration(text, published, now)
    if not registration:
        return
    due, cutoff, year = registration
    name = re.sub(r"^(?:关于|通知[: ]*|赛事详情[: ]*)", "", title)
    name = re.sub(
        r"\s*(?:[|_｜].*| - .*|(?:的)?(?:报名通知|报名公告|报名开启|报名中|官网|正式启动|通知|公告))$",
        "",
        name,
    )
    if not _EVENT.search(name):
        return
    edition = re.search(r"20\d\d", name)
    if edition:
        if not year and int(edition[0]) < datetime.fromtimestamp(now, ZONE).year:
            return
        year = edition[0]
    elif not year and published:
        year = str(published.year)
    normalized = re.sub(r"[\W_]+|20\d\d年?", "", name.casefold())
    details = [prize, cutoff, *qualifications]
    notice = safe_text(" · ".join(filter(None, details)), settings, 240)
    if not notice:
        return
    yield dict(
        kind="赛事",
        title=name,
        notice=notice,
        due=due,
        start=0,
        status="verified",
        identity=fingerprint("赛事", normalized, year),
        digest=fingerprint(re.sub(r"[,\s:]", "", prize.casefold()), due, cutoff),
        change=False,
        evidence=evidence,
    )
