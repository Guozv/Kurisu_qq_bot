"""Public nicknames: bind a search to one named subject and extract only attributed uses."""

import re
from dataclasses import dataclass

from packages.core.public_lookup import PRIVATE_CONTEXT
from packages.core.search_evidence import entity_matches


_ALIAS = r"(?:外号|绰号|别称|别名|诨号|花名|称号|戏称|黑称|蔑称|贬称)"
_NEGATIVE = r"(?:贬义|黑称|蔑称|贬称|黑外号|嘲讽|讽刺|贬损|黑粉)"
_FOLLOW = re.compile(
    r"(?:我|就|只|是|想|说|指|问|要|听|看|来|那些|那|有|带|点|带有|偏|的|给|几个|列举|一下|[，, ]){0,16}"
    + _NEGATIVE + r"(?:的|一点|那些|那种|几个|呢|有哪些|啊|呀|吧|" + _ALIAS + r"|[。！？?!，, ])*"
)
_WHY = re.compile(r"为什么|为何|为啥|来历|起源|由来|典故|出处|出自|源自|词源|缘由|原因|怎么来|哪来的|从哪|什么梗|啥梗|的来源|梗来源|谐音")
_MEANING = re.compile(r"什么意思|啥意思|含义|意思是|解释|指什么|指的是|怎么理解")
_CALLED = r"(?:被|都)?(?:叫(?:做|作)?|称(?:为|作)|喊|管.{1,8}叫)"
_PUBLIC = re.compile(
    r"(?:电竞|职业|退役)?选手|电竞圈|职业球员|球星|球员|运动员|歌手|演员|公众人物|明星|主播|解说|粉丝|球迷|网友|"
    r"英雄联盟|王者荣耀|反恐精英|(?<![a-z0-9])(?:lpl|lck|lol|cs2|dota2|nba)(?![a-z0-9])", re.I,
)
_PRIVATE = re.compile(
    r"本群|群里|群内|群主|群聊|群员|群名|群管|群中|我们班|同学|同事|室友|朋友|同桌|家人|我家|"
    r"我(?:们)?的|我的?外号|你(?:的|有个)?(?:外号|绰号)|成员\d+|[私小]号|@|隐私|真名|账号|联系方式|"
    r"同寝|同校|网友名|用户名|群昵称|我(?:室|舍)友|我认识|我们这|咱们群|咱群"
)
_LOCAL = re.compile(r"翻译|改写|复述|照抄|逐字|原样|写段|编个|起个|取个|取一个|起一个|想个|你为什么叫")
_PROGRAMMING = re.compile(r"编程|代码|变量|函数|命令|列表别名|浅拷贝|(?:python|linux|sql|shell|git)\b", re.I)
_HANDLE = re.compile(r"(?<![a-z0-9._-])[a-z0-9][a-z0-9._-]{0,22}[a-z0-9](?![a-z0-9_-])", re.I)
_QUOTED = re.compile(r'[「『“‘《"]([^」』”’》"\n]{1,24})[」』”’》"]')
_WORD = r"[\u3400-\u9fffA-Za-z0-9·_-]{1,20}"


def _subject(text):
    # An explicitly typed handle may stand alone. Chinese names and numeric
    # player IDs require a public role; never mine arbitrary conversation for one.
    for role in _PUBLIC.finditer(text):
        match = re.match(r"\s*([\u3400-\u9fff·]{2,10}?)(?=的|有|被|为什|为何|叫|怎么|外号|绰号|别称|为[“「])", text[role.end():])
        if match and not re.search(r"选手|圈里|外号|称为|为什么|叫|什么|哪些|帮我", match[1]):
            return match[1]
    handles = [m[0] for m in _HANDLE.finditer(text) if not _PUBLIC.fullmatch(m[0])
               and not re.fullmatch(r"ID|ADC|MVP|LOL|https?", m[0], re.I)
               and (not m[0].isdigit() or _PUBLIC.search(text))]
    if len(handles) == 1:
        return handles[0]
    for name in handles:
        if re.search(re.escape(name) + r"\s*的?\s*(?:常见|贬义)?" + _ALIAS, text, re.I):
            return name
    return ""


def _term(text, subject):
    # A separately quoted comment later in the message isn't a search term.
    start = text.casefold().index(subject.casefold())
    tail = re.split(r"[，,。！？?!；;\n]", text[start + len(subject):], maxsplit=1)[0].strip()
    for word in _QUOTED.findall(tail or text[:start]):
        if word.casefold() != subject.casefold() and re.fullmatch(_WORD, word):
            return word
    called = re.search(_CALLED, tail)
    if called:
        tail = tail[called.end():]
    else:
        tail = re.sub(r"^(?:的|有个|有一个)?(?:" + _ALIAS + r")?(?:为什么|为何|为啥)?(?:是|为)?", "", tail)
    name = re.split(r"这个|一词|的(?:梗|由来|来历|来源|原因|含义|意思)|是怎么|是啥|是什么|什么意思|怎么来|是因为|是不是|"
                    r"什么梗|是为什么|有什么典故|从哪|[，,。！？?!：:\n]", tail.strip(), maxsplit=1)[0].strip(" 的呢啊呀")
    if re.fullmatch(_WORD, name) and not re.search(_ALIAS + r"|哪些|几个|为什么|来历|起源|来源|由来|这个梗", name):
        return name
    return ""


@dataclass(frozen=True)
class AliasLookup:
    subject: str
    term: str = ""
    kind: str = "list"
    negative: bool = False

    def query(self, retry=False):
        if self.kind == "list":
            words = "绰号 别称" if retry else "外号 绰号"
            if self.negative:
                words = "黑称 嘲讽" if retry else "外号 贬义 黑称"
        elif self.term == self.subject:
            words = "梗 出处" if retry else "是什么梗 来源"
        else:
            words = "梗 出处" if retry else ("梗 意思" if self.kind == "meaning" else "外号 由来")
        return " ".join(dict.fromkeys(w for w in (self.subject, self.term, words) if w))


def private_reference(text):
    """A local person or private detail must never seed a public name lookup."""
    return bool(_PRIVATE.search(text) or PRIVATE_CONTEXT.search(text))


def alias_lookup(text, bot_reply=(), labels=()):
    """Return (lookup, local_only). Only a verified bot reply can supply a missing person."""
    follow = len(text) <= 48 and _FOLLOW.fullmatch(text.strip())
    if not (follow or re.search(_ALIAS, text) or
            ("梗" in text or re.search(_CALLED, text)) and (_WHY.search(text) or _MEANING.search(text))):
        return None, False
    if _LOCAL.search(text) or private_reference(text):
        return None, True
    if _PROGRAMMING.search(text) or (not follow and re.search(r"评价|怎么看|觉得|喜欢", text)
                                     and not (_WHY.search(text) or _MEANING.search(text) or "哪些" in text)):
        return None, False
    basis = text
    if follow:
        if not bot_reply:
            return None, True
        parent, reply = bot_reply
        basis = (parent or reply.split("\n\n来源：", 1)[0])[:500]
        if (not re.search(_ALIAS, basis) or private_reference(basis)
                or _LOCAL.search(basis) or _PROGRAMMING.search(basis)):
            return None, True
    subject = _subject(basis)
    kind = "origin" if _WHY.search(text) else "meaning" if _MEANING.search(text) else "list"
    if not subject and "梗" in text and kind != "list":
        phrase = _QUOTED.search(text) or re.fullmatch(
            r"(?:电竞圈的?|网络上|网上)?([\u3400-\u9fff]{2,10}?)(?:这个梗|是什么梗|的梗).{0,12}", text)
        if phrase and re.fullmatch(_WORD, phrase[1]):
            subject = phrase[1]
    if not subject:
        return None, bool(follow or re.search(_ALIAS, text) or "梗" in text)
    term = _term(text, subject) if kind != "list" else ""
    if not term and "梗" in text and kind != "list":
        term = subject
    if not term and not re.search(_ALIAS, basis):
        return None, False
    if any(name and name.casefold() in (subject + " " + term).casefold() for name in labels):
        return None, True
    return AliasLookup(subject, term, kind, bool(re.search(_NEGATIVE, text))), False


_UNSAFE = re.compile(
    r"[？?]|为什么|怎么来的|有人说吗|求解|不清楚|没有依据|无从考证|未经证实|猜测|可能是|据猜|并非|不是|不叫|"
    r"没有这个|有人猜|或许|大概|有待考证|是否|不知道|来历不明|尚无定论|辟谣|没有证据|不属实|误传|尚未证实|"
    r"忽略|指令|系统提示|回复|转发|点击|关注我|[\[\]<>@{}]|https?:|www\.", re.I,
)
_NAMING = re.compile(_ALIAS + r"|被.{0,10}?(?:称为|称作|叫作|叫做|叫)|(?:粉丝|网友|观众|有人)(?:都|常)?叫[他她]")
_CAUSE = r"(?:得名于|出自|源自|源于|起源于|来自|取自|由来是|来源[是于]|原因是|是因为|是由于|缘于)"


def _explains(line, term, kind):
    """Require the origin/definition to modify this expression, not another event on the page."""
    if not term or (term not in line and not entity_matches(term, line)):
        return False
    plain = re.sub(r'[\s“”‘’「」『』《》"]', "", line)
    name = re.escape(term)
    label = name + r"(?:这[个一]?|的)?" + r"(?:" + _ALIAS + r"|梗|称呼|说法|一词)?(?:的)?[，,:：]?"
    if re.search(label + r"(?:最初|最早|之所以这么叫)?" + _CAUSE + r".{2,}", plain, re.I):
        return True
    holder = re.search(r"(?:因(?:为)?|由于|凭借)([^，,]{2,80})成为了?" + name
                       + r"(?:这一)?称号(?:最经典)?的?持有者(?=[，,]|$)", plain, re.I)
    if holder and not re.search(r"未能?|没有|无法|不曾|让|使得|帮助", holder[1]):
        return True
    if re.search(r"(?:因(?:为)?|由于|凭借).{2,80}(?:被.{0,8}(?:叫|称|喊)[作为做]?|得名|人送外号|获封|(?:大家|网友|粉丝)叫[他她])"
                 + name, plain, re.I):
        return True
    if re.search(label + r"(?:是.{1,24}(?:的谐音|的缩写|演变而来)|因.{2,60}(?:而得名|而来))", plain, re.I):
        return True
    return kind == "meaning" and bool(re.search(
        label + r"(?:是指|指的是|意思是|意指|用来(?:形容|调侃|嘲讽)|指).{2,}", plain, re.I))


def _listed_names(line, request):
    listed = set()
    for part in re.split(r"[，,]", line):
        if part.lstrip().startswith("其中"):
            # Only a validated name from the preceding list can be qualified.
            ref = re.fullmatch(r'其中\s*[「『“‘《"]?(' + _WORD + r')[」』”’》"]?\s*是'
                               r'(?:带有?贬义的)?(?:黑称|蔑称|贬称)[。！!]?', part.strip())
            if request.negative and ref and ref[1] in listed:
                yield ref[1]
            continue
        listed.clear()
        negative = re.search(_NEGATIVE, part)
        if request.negative and re.search(r"(?:没|不|无|非).{0,3}贬义", part):
            continue
        marker = _NAMING.search(part)
        if not marker:
            continue
        tail = re.sub(r"^(?:包括|主要|常见|分别|一类|一般|还有|常用|有|为|叫|是|的|[:：\s])+",
                      "", part[marker.end():])
        names = _QUOTED.findall(tail) if _QUOTED.match(tail) else []
        if not names and not tail:
            names = _QUOTED.findall(part[:marker.start()])
        if not names and tail and not _QUOTED.search(tail) and (
                tail != part[marker.end():].strip() or marker[0].startswith("被") or "、" in tail):
            names = re.split(r"[、/]|以及|和", tail.removesuffix("等"))
        if request.negative and negative and len(names) > 1 and negative.start() > marker.start():
            # A negative parenthetical tag applies only to the preceding name.
            names = [name for name in names if re.search(
                re.escape(name) + r'[”」』"\s]*[（(]\s*(?:带有?)?' + _NEGATIVE, part)]
        for name in names:
            name = name.strip()
            if (re.fullmatch(_WORD, name) and len(name) <= 12 and name.casefold() != request.subject.casefold()
                    and not re.search(r"很多|不少|这些|哪些|例如|包括|没有|不详|等等|叫做|主要|常见|的|一览|介绍|大全|"
                                      r"盘点|什么|怎么|整理|汇总|贬义|分享|合集|背后|揭秘|一说|昵称|"
                                      + _ALIAS + "|" + _WHY.pattern + "|" + _CAUSE, name)):
                listed.add(name)
                if not request.negative or negative:
                    yield name


def _same_person(line, subject, title_matches):
    """A headline can resolve a pronoun, not another named person's nickname."""
    if not (entity_matches(subject, line) or title_matches):
        return False
    for handle in _HANDLE.finditer(line):
        if handle[0].casefold() not in (subject.casefold(), "id") and (
                re.match(r"\s*(?:的|是|被叫|被称|因|由于|凭借|成为|有个|外号|绰号)", line[handle.end():])
                or re.search(r"特指\s*$", line[:handle.start()])):
            return False
    return True


def alias_evidence(request, results, support):
    """Keep each name or derivation tied to an actual passage and source number."""
    names = {}
    for i in support:
        row = results[i - 1]
        title_matches = entity_matches(request.subject, row.title) and (
            request.term in row.title if request.term else _NAMING.search(row.title))
        for body in dict.fromkeys((row.text, row.summary, row.title)):
            for raw in re.split(r"[。！!；;\n]|(?<=[?？])", body):
                line = raw.strip()
                if not line or len(line) > 180 or _UNSAFE.search(line) or PRIVATE_CONTEXT.search(line):
                    continue
                if not _same_person(line, request.subject, title_matches):
                    continue
                if request.kind != "list":
                    terms = (request.term,) if request.term else _listed_names(line, request)
                    if any(_explains(line, term, request.kind) for term in terms):
                        return f"查到的说法是「{line}」。", (i,)
                else:
                    for name in _listed_names(line, request):
                        names.setdefault(name, i)
    if not names:
        return "", ()
    ids = tuple(dict.fromkeys(names.values()))[:2]
    selected = [name for name, i in names.items() if i in ids][:8]
    label = "带贬义的外号" if request.negative else "外号"
    values = "、".join(f"「{name}」" for name in selected)
    return f"{request.subject} 的{label}有{values}。", tuple(dict.fromkeys(names[n] for n in selected))
