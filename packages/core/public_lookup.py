"""Recognize short requests to check a public product without exporting a conversation."""

import re
from dataclasses import dataclass

from packages.core.competition import CS_DOMAIN, DECIDING_MAP, MATCH_LANGUAGE, teams_in
from packages.core.search_evidence import RELEASE_QUESTION, entity_matches, python_release_request


SEARCH_NUDGE = re.compile(
    r"(?:你(?:就|还|怎么|难道|都|自己)?|难道|怎么|就|还)?(?:不会|不能|不懂|不知道|不可以|不肯|怎么不)"
    r"\s*(?:自己|主动)?\s*(?:去|上网|联网|用工具|在网上){0,3}\s*(?:搜(?:索|一搜)?|查(?:询|一查)?|检索)"
    r"(?:一下|一遍|查|搜|下|看|看看)?(?:吗|么|嘛|呢|啊|呀|吧|了|的)?[。！？?!，,.\s…]*"
)
CORRECTION = re.compile(
    r"(?:我|这里|刚才)?(?:说|指|问|讲)的是|(?:不是|说错了)[^，。！？\n]{1,30}[，,]\s*(?:我说的)?是"
)
EVALUATE = re.compile(
    r"评价|评测|怎么看|看法|怎么样|如何[？?。！!\s]*$|好用吗|值得买吗|靠谱吗|介绍一下|是什么|什么是"
)
PRIVATE_CONTEXT = re.compile(
    r"私聊|私人|私密|群号|群友|群成员|群昵称|群名片|网名|昵称|住址|[我你他她]家|电话|手机号码?|邮箱|微信|"
    r"身份证|账号|帐号|工号|学号|订单号|密码|验证码|令牌|密钥|内部代号|暗号|"
    r"群里.{0,8}(?:谁|那位|那个|叫)|我(?:的|们的)(?:同学|朋友|同事|室友)|碰头|集合地点|家庭地址|"
    r"(?<![a-z])(?:qq|token|secret|password|api[_ -]?key)(?![a-z])|https?://|\S+@\S+|"
    r"(?:[a-z]:[\\/]|/(?:home|root|Users|tmp|etc|var)/)|\d{5,}",
    re.I,
)
_IDENTIFIER = re.compile(
    r"(?<![a-z0-9_.-])([a-z][a-z0-9]{0,14}(?:[-_.+][a-z0-9]{1,14}){0,6})(?![a-z0-9_-])",
    re.I,
)
_DESCRIPTOR = re.compile(
    r"官网|官方|产品|模型|发布(?:日期|时间)?|评测|评价|测评|参数|性能|价格|版本|功能|介绍|文档|基准测试|"
    r"\b(?:review|official|model|release|price|benchmark|specs)\b",
    re.I,
)
_PUBLIC_CONTEXT = re.compile(
    r"《[^》\n]{2,60}》|教程|教学|游戏|新闻|电影|文档|赛事|比赛|天气|官网|公开|软件|产品|品牌|"
    r"厂商|模型|型号|版本|发布|评测|参数|价格|联机|战队|选手|HLTV|rating",
    re.I,
)
_PRODUCT_MATERIAL = re.compile(
    r"产品|品牌|型号|模型|厂商|官网|发布|评测|参数|售价|定价|性能|规格|开源|版本|"
    r"\b(?:product|release|model|review|benchmark|specs|launch|price|version)\b",
    re.I,
)


@dataclass(frozen=True)
class Product:
    identifier: str
    vendor: str = ""

    @property
    def topic(self):
        return (self.vendor + " " + self.identifier).strip()

    def keywords(self, proposed):
        """Allow the model to refine the property, never to append free-form quote text."""
        if not entity_matches(self.identifier, proposed):
            return None
        terms = list(dict.fromkeys(_DESCRIPTOR.findall(proposed)))[:3]
        return " ".join((self.topic, *terms))

    def plausible_source(self, text):
        # Without a vendor, a word and a separate ordinal in prose can be
        # an instruction or episode number. Require a product context then.
        if self.vendor or _PRODUCT_MATERIAL.search(text):
            return True
        if re.search(r"剧情|第.{1,5}(?:话|集|步|章)|\b(?:episode|chapter)\b", text, re.I):
            return False
        return self.identifier.casefold() in text.casefold()


def corrected_subject(text):
    correction = CORRECTION.search(text)
    if correction:
        text = text[correction.end() :]
        text = re.split(r"[，,。]\s*(?:而?不是|并非|不是什么)", text, maxsplit=1)[0]
    return text


def _product(text):
    if (
        PRIVATE_CONTEXT.search(text)
        or CS_DOMAIN.search(text)
        or teams_in(text)
        or MATCH_LANGUAGE.search(text)
        or DECIDING_MAP.search(text)
    ):
        return None
    # A standalone version belongs to its family, not to the surrounding chat.
    text = re.sub(r"(?<![a-z0-9])([a-z]{2,15})[ \t]+(?=\d{1,3}(?!\d))", r"\1", text, flags=re.I)
    identifiers = [
        m
        for m in _IDENTIFIER.finditer(text)
        if re.search(r"\d", m[1]) and not re.match(r"rating|bo\d|map\d", m[1], re.I)
    ]
    if len(identifiers) != 1:
        return None
    ident = identifiers[0]
    if len(ident[1]) < 3 and not _PUBLIC_CONTEXT.search(text):
        return None
    prefix = re.split(r"[，,。！？?!：:\n]|评价(?:一下|下)?|怎么看|介绍一下|什么是|查一下|帮我查", text[: ident.start()])[
        -1
    ]
    vendor = prefix.strip(" “「《").removesuffix("的").strip()
    if not re.fullmatch(r"[\u3400-\u9fff]{2,10}|[A-Za-z]{2,16}", vendor) or re.search(
        r"你|我|群|他|她|叫|这|那|刚|查|搜|知道|原来|应该|可能|感觉|请|模型|产品|"
        r"是|有|听说|今天|明天|昨天|一起|晚上|下午|已经|发布|最近|关于",
        vendor,
    ):
        vendor = ""
    return Product(ident[1], vendor)


def product_lookup(question, context, *, nudge):
    if nudge:
        # For the same identifier, the explicit correction can supply a vendor
        # the bot missed or misquoted. Never substitute an unrelated product.
        product = None
        for text in context[:2]:
            if PRIVATE_CONTEXT.search(text):
                continue
            candidate = _product(corrected_subject(text))
            if not candidate or (product and not entity_matches(product.identifier, candidate.identifier)):
                continue
            if candidate.vendor and re.search(r"我(?:说|指|问|讲)的是", text):
                return candidate
            if not product or not product.vendor:
                product = candidate
        return product
    subject = corrected_subject(question)
    release = RELEASE_QUESTION.search(question) and not python_release_request(question, "")
    if (release or CORRECTION.search(question) or EVALUATE.search(question)) and not re.search(
        r"第.{1,4}(?:集|话|步|章)|剧情|动画|翻译|润色|改写|复述|照抄|只回|原样|代码|算法|公式|原理",
        subject,
    ):
        return _product(subject)


def public_context(context):
    return tuple(t for t in context[:2] if _PUBLIC_CONTEXT.search(t) and not PRIVATE_CONTEXT.search(t))


def grounded_keywords(query, context):
    """On a bare nudge every substantive term must come from the immediate topic."""
    if PRIVATE_CONTEXT.search(query) or re.search(r"我|你|群里|说的|原话|刚才|他们|我们", query):
        return False
    terms = [w for w in query.casefold().split() if not _DESCRIPTOR.fullmatch(w)]
    anchors = public_context(context)
    return bool(terms and all(2 <= len(w) <= 32 and any(w in s.casefold() for s in anchors) for w in terms))
