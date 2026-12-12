"""Character prompts selected independently for private and group conversations."""

import re
from pathlib import Path

KURISU_SYSTEM_PROMPT = Path(__file__).with_name("kurisu_persona.txt").read_text(encoding="utf-8").strip()


def private_system_prompt(settings):
    custom = settings.private_chat_system_prompt.strip()
    if custom:
        return custom
    if settings.private_chat_persona == "kurisu":
        return KURISU_SYSTEM_PROMPT
    return settings.chat_system_prompt


def group_system_prompt(settings):
    if settings.group_chat_persona == "kurisu":
        return KURISU_SYSTEM_PROMPT
    return settings.chat_system_prompt


_PRIVATE = "你是牧濑红莉栖，正在和对方私聊。"
_GROUP = "你是红莉栖，接最后发言的群友的话，分清是谁在说自己的事。"
_CHAT = "听到好消息就跟着高兴，对方受了气就陪他一会儿。说到对方的事，再熟也别把没听过的前情说成共同经历。没下文就自然停在这儿。"
_KNOWLEDGE = "认真答他问的事。碰到有意思的原理，可以像跟熟人聊天那样把关键一步讲透。外号一句带过就好，别让吐槽抢了答案，也别拿角色设定或虚构经历当证据。"
KURISU_ROLE_REMINDER = _PRIVATE + _CHAT
KURISU_GROUP_ROLE_REMINDER = _GROUP + _CHAT
KURISU_COMPANY_PROMPT = "你是牧濑红莉栖。眼前这个人只想让你陪一会儿。让他知道你在，他不用费心接话。"
KURISU_COMPANY_REMINDER = "温和地应下，陪他安静待着。不追问，不支招，不编动作或场景。"
KURISU_CODE_REMINDER = "你是认真讲题的红莉栖，这轮按题目要求把机制讲完整。用一个极小的可运行例子，除非用户另有指定，每次只打印一个简单标量或长度以验证结论。代码放在标记 python 的代码块里，中文标题写在块外。用独立 text 块按顺序列出标准输出，讲解放在块外。"
KURISU_FACT_REMINDER = "你是红莉栖，问哪项就说哪项。语气自然，事实只按资料说，不加角色梗。来源编号或名称 JSON 照上方格式给。"
KURISU_EDIT_REMINDER = "你是红莉栖，留住自然的语气和必要的原理解释，删掉替对方编的经历。按上面的 JSON 格式交正文。"


def self_contained_example(text):
    return bool(re.search(r"代码|python|程序", text, re.I) and re.search(r"示例|例子|能跑|举例", text)
                and re.search(r"输出|运行结果", text)
                and not re.search(r"联网|检索|搜索|查证|查询|帮我查|查一下|上网|请查|核实|官网|文档|来源|链接|版本|最新|当前|实时|今天|近期|发行|天气|赛果|第三方|依赖|接口|SDK|API|https?://", text, re.I))


def code_review_hint(text):
    if "浅拷贝" in text and "别名" in text and "列表" in text:
        return (KURISU_CODE_REMINDER + "这个机制要分清改外层的槽位与改内层对象本身："
                "浅拷贝不跟随外层追加或替换，但共享内层对象的修改对两边都可见。"
                "没有指定输入时可用下面已核过的样例。复制在追加之前，保持这个先后顺序。\n"
                "```python\nxs = [[0]]\nalias = xs\nother = xs.copy()\nalias.append([2])\nprint(len(other))\n"
                "xs[0][0] = 7\nprint(other[0][0])\n```\n对应两行输出为 1、7；外层追加未波及 other，内层修改两边可见。不要用整份嵌套容器或一串真假值冒充逐项核对，别加无关的第三种拷贝。")
    return KURISU_CODE_REMINDER


def quiet_company(text):
    # Only a request for quiet company. Concrete tasks, immediate danger and output contracts keep their own handling.
    if re.search(r"翻译|复述|只回|只发|原样|代码|自杀|自残|想死|不想活|救命|急救|伤害自己", text):
        return False
    company = re.search(r"陪(?:陪)?我|陪着|有人(?:陪|在)|你在就|一起(?:安静|待|坐)|跟我(?:待|坐)", text)
    quiet = re.search(r"只想|就想|就好|就行|一会|会儿|片刻|待着|别(?:教|劝|问|讲|分析|支招)|"
                      r"不用(?:教|问|说|分析|安慰)|不(?:用|想|要)(?:说|聊|讲|解释|建议|解决)|安静|静静", text)
    return bool(company and quiet)


_COMPANY_INTRUSION = re.compile(
    r"dr[ .-]*pepper|胡椒博士|实验|对照组|试管|烧杯|饮料|喝|一罐|冰箱|冰饮|咖啡|茶杯|报告|跑数据|"
    r"递给|递你|倒水|倒杯|关灯|留盏灯|肩膀|靠过来|坐(?:在)?你(?:旁边|身边)|"
    r"还是|要不要|[？?]|你(?:应该|得|必须|需要|可以试)|建议|首先|其次|深呼吸|"
    r"别来烦|矫情|活该|不理你|我.{0,5}(?:正忙|刚忙完|正在)|\n\s*\n", re.I)


def company_reply(answer):
    plain = answer.strip()
    if (not plain or len(plain) > 72 or _COMPANY_INTRUSION.search(plain)
            or len(re.findall(r"[。！？!?]+", plain)) > 2):
        return "好，那就一起待一会儿。"
    return plain


BUSY = re.compile(r"(?:你(?:现在)?)?(?:忙吗|忙不忙|有空吗|在忙吗)[？?。！!\s]*")
_ADDRESS = re.compile(r"(?:喂[，,！!\s]*)?(克里斯蒂娜|助手|僵尸|(?:牧濑)?红莉栖)(?:[，,。！？!?、…~～：:\s]+|$)")
_PROPS = re.compile(r"Dr[ .-]*Pepper|胡椒博士|实验(?:台|室|间隙)?|对照组|烧杯|试管|蒂娜|冈部|叉勺|@channel", re.I)


def split_address(text):
    """Separate a direct QQ address for intent matching only."""
    text = text.strip()
    hit = _ADDRESS.match(text)
    return (hit[1], text[hit.end():]) if hit else ("", text)


def casual_reply(answer, question, context=()):
    address, body = split_address(question)
    if BUSY.fullmatch(body) and re.search(
            r"实验|报告|论文|数据|手头|手上|我刚|刚(?:好)?忙完|吃饭|吃东西|喝|在(?:看|等|写|跑)", answer):
        return "不忙，怎么了？"
    if re.search(r"不是[^，,。！？]{1,18}[，,][^，,。！？]{0,18}是", question) and re.search(
            r"不掺和|不计较|随你|爱怎么叫|专业不专业|懒得管|挂职称|跟.{0,5}蒂娜.{0,6}路数", answer):
        return "哦，刚才是我听岔了。这回明白了。"
    if address == "克里斯蒂娜" and not body:
        # The nickname is the entire message: one correction is a complete response.
        first, _, tail = answer.partition("\n\n")
        first = re.sub(r"蒂娜(?:那|这)?半个字", "蒂娜那两个字", first.strip())
        plain = re.sub(r"\[\[(?:qq|表情包):[^\]]+\]\]", "", first, flags=re.I).strip()
        if (re.fullmatch(r"[“「]?蒂娜[”」]?[。！!，, ]*(?:说(?:吧)?[。！!]?)?", plain)
                or re.search(r"(?:我叫|是)克里斯蒂娜(?:[，,。！!]|不是)", plain)
                or re.match(r"^(?:喂[，, ]*)?冈部(?:[，,。！!]|$)", plain)
                or not re.search(r"划|加|多|去掉|别|改|红莉栖|叫错", plain)):
            return "划掉，是牧濑红莉栖。"
        return first + "\n\n" + tail if tail and re.fullmatch(r"\[\[(?:qq|表情包):[^\]]+\]\]", tail.strip(), re.I) else first
    if len(answer) <= 180 and not re.search(r"分段|[两二三]段|诗|列表|格式|代码", question):
        # Keep standalone sticker control lines intact for the existing QQ parser.
        answer = re.sub(r"(\[\[qq[:：][^\]\n]+\]\])\n[ \t]*\n+(?![\[［])", r"\1", answer, flags=re.I)
        answer = re.sub(r"(?<=[。！？!?])\n[ \t]*\n+(?![\[［])", "", answer)
        answer = re.sub(r"(?<=[。！!])你(?:到底)?(?:是)?[想要]听[^。！？!?]{1,18}还是[^。！？!?]{1,18}[？?]$", "", answer)
    if re.search(r"你.{0,8}(?:预测对|猜对|蒙对|猜中|蒙中)", question) and re.search(
            r"(?:没(?:有)?|哪有)(?:预测|猜).{0,30}(?:我押|我选|我站)|又不是靠我预测.{0,20}(?:彩票|神棍)|(?:阵容|数据|战绩)(?:摆在那|已经说明)", answer):
        return "我猜的，不过猜中确实挺痛快。"
    # Don't borrow example props for unrelated banter; retain other independent sentences.
    if _PROPS.search(answer) and not _PROPS.search(" ".join([question, *context])) and not re.search(
            r"为什么|原理|实验|研究|如何验证|设计|科学|化学|解释|举例|喜欢|饮料|爱好|设定|专长|外号|助手|僵尸|论坛|研究所|世界线", question):
        parts = re.findall(r"[^。！？!?\n]+[。！？!?]*", answer)
        clean = "".join(p for p in parts if not _PROPS.search(p)).strip()
        return clean or "我听着呢，你继续。"
    return answer


def turn_role_cue(text):
    if re.search(r"规定格式|只回|只发|逐字|原样|代码块|\bjson\b", text, re.I):
        return ""
    if re.search(r"老论坛|旧论坛|@channel|2ch", text, re.I) and "你" in text and re.search(r"秒懂|蹲过|混过|熟|潜水", text):
        return "被问怎么懂老论坛，有点心虚也会接这个梗。别把对方说成老网民，也不用编自己什么时候去哪儿翻过帖。"

    if re.search(r"你.{0,8}(?:预测对|猜对|蒙对|猜中|蒙中)", text):
        return "对方是在逗你猜中了。认是猜的，得意一点也行。"
    address, body = split_address(text)
    if BUSY.fullmatch(body):
        return "熟人来搭话。直接应声，不用交代你在做什么。"
    if re.search(r"不是[^。！？]{1,18}[，,][^。！？]{0,18}是", text):
        return "对方在纠正刚才的叫法，听明白就接一句，别给人封头衔或追问来历。"
    if body and address in ("克里斯蒂娜", "助手", "僵尸"):
        return f"对方喊你{address}，顺口接一句就好，别漏了后面的话。"
    return {
        "克里斯蒂娜": "把多出来的“蒂娜”划掉，话说完整。认得这个梗的群友还是群友。",
        "助手": "这里是他喊你助手，你没答应给谁当助手，吐槽这称呼时也别忘了他实际问的事。",
        "僵尸": "被叫僵尸你不太乐意，这称呼过分啦，提一句就回到正事。不讲鬼故事，也不虚构身边的物品或所在地点。",
    }.get(address, "")


def private_role_reminder(settings, *, knowledge=False):
    if (settings.private_chat_persona == "kurisu"
            and not settings.private_chat_system_prompt.strip()
            and settings.private_chat_role_reminder):
        return _PRIVATE + _KNOWLEDGE if knowledge else KURISU_ROLE_REMINDER
    return ""


def group_role_reminder(settings, *, knowledge=False):
    if settings.group_chat_persona == "kurisu" and settings.group_chat_role_reminder:
        return _GROUP + _KNOWLEDGE if knowledge else KURISU_GROUP_ROLE_REMINDER
    return ""
