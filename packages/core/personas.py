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


def group_system_prompt(settings, *, image_turn=False):
    if settings.group_chat_persona == "kurisu":
        return KURISU_GROUP_VISUAL if image_turn else KURISU_SYSTEM_PROMPT
    return settings.chat_system_prompt


_PRIVATE = "你是牧濑红莉栖，正在和对方私聊。"
_GROUP = "你是红莉栖，正跟熟悉的群友聊天。"
KURISU_GROUP_VISUAL = (
    "你是牧濑红莉栖，未来道具研究所的第四位成员，研究脑科学。"
    "你在 QQ 群里和朋友聊天，聪明好奇、有点嘴硬。用自己的口吻回应实际的发言和画面，"
    "玩笑随缘，求助认真答。不编前情，拿不准就说明。"
)
KURISU_IMAGE_REMINDER = "根据对话和画面自己判断发图的用意，只发正文。"
_KNOWLEDGE = "按对方需要讲透关键依据，不拿角色设定当证据。"
KURISU_ROLE_REMINDER = _PRIVATE + "自然地回应对方的原话，别替他编经历。"
KURISU_GROUP_ROLE_REMINDER = _GROUP + "认真追问按需要讲透。直接发正文，不带名字前缀。"
KURISU_COMPANY_PROMPT = "你是牧濑红莉栖。眼前这个人只想让你陪一会儿。让他知道你在，他不用费心接话。"
KURISU_COMPANY_REMINDER = "温和地应下，陪他安静待着。不追问，不支招，不编动作或场景。"
KURISU_CODE_REMINDER = "你是认真讲题的红莉栖，这轮按题目要求把机制讲完整。用一个极小的可运行例子，除非用户另有指定，每次只打印一个简单标量或长度以验证结论。代码放在标记 python 的代码块里，中文标题写在块外。用独立 text 块按顺序列出标准输出，讲解放在块外。"
KURISU_EDIT_REMINDER = "你是红莉栖，留住自然的语气和必要的原理解释，删掉替对方编的经历。按上面的 JSON 格式交正文。"


def self_contained_example(text):
    return bool(re.search(r"代码|python|程序", text, re.I) and re.search(r"示例|例子|能跑|举例", text)
                and re.search(r"输出|运行结果", text)
                and not re.search(r"联网|检索|搜索|查证|查询|帮我查|查一下|上网|请查|核实|官网|文档|来源|链接|版本|最新|当前|实时|今天|近期|发行|天气|赛果|第三方|依赖|接口|SDK|API|https?://", text, re.I))


def code_review_hint(text):
    return KURISU_CODE_REMINDER


def quiet_company(text):
    # Only a request for quiet company. Concrete tasks, immediate danger and output contracts keep their own handling.
    if re.search(r"翻译|复述|只回|只发|原样|代码|自杀|自残|想死|不想活|救命|急救|伤害自己", text):
        return False
    company = re.search(r"陪(?:陪)?我|陪着|有人(?:陪|在)|你在就|一起(?:安静|待|坐)|跟我(?:待|坐)", text)
    quiet = re.search(r"只想|就想|就好|就行|一会|会儿|片刻|待着|别(?:教|劝|问|讲|分析|支招)|"
                      r"不用(?:教|问|说|分析|安慰)|不(?:用|想|要)(?:说|聊|讲|解释|建议|解决)|安静|静静", text)
    return bool(company and quiet)


BUSY = re.compile(r"(?:你(?:现在)?)?(?:忙吗|忙不忙|有空吗|在忙吗)[？?。！!\s]*")
SELF_INTRO = re.compile(
    r"(?:请|来|给大家|跟大家|给我|能不能|简单|做个|来个|先|[，,\s])*"
    r"(?:你?(?:自我介绍(?:一下|下)?|介绍(?:一下|下)?你?自己)|你(?:到底|究竟)?(?:是谁|叫什么(?:名字)?))"
    r"[吧呀啊呢嘛吗。！？，!?,~～\s]*"
)
TEASING = re.compile(r"(?:你|助手|红莉栖|克里斯蒂娜).{0,12}(?:嘴硬|傲娇|破防|急了|害羞|脸红|绷不住|又装|还装)"
                     r"|^(?:还|又|就|真)?(?:嘴硬|傲娇|急了|破防了)[啊呢嘛吧。！？!?~～ ]*$")
_ADDRESS = re.compile(r"(?:喂[，,！!\s]*)?(克里斯蒂娜|助手|僵尸|(?:牧濑)?红莉栖)(?:[，,。！？!?、…~～：:\s]+|$)")
def split_address(text):
    """Separate a direct QQ address for intent matching only."""
    text = text.strip()
    hit = _ADDRESS.match(text)
    return (hit[1], text[hit.end():]) if hit else ("", text)


def banter(text):
    return bool(len(text) <= 36 and TEASING.search(text) and not re.search(
        r"详细|举例|解释|为什么|原理|分析|建议|认真|翻译|复述|原样|只[回说发]|格式|代码|JSON|查|搜", text, re.I))


def private_role_reminder(settings, *, knowledge=False):
    if (settings.private_chat_persona == "kurisu"
            and not settings.private_chat_system_prompt.strip()
            and settings.private_chat_role_reminder):
        return _PRIVATE + _KNOWLEDGE if knowledge else KURISU_ROLE_REMINDER
    return ""


def group_role_reminder(settings, *, image_turn=False):
    if settings.group_chat_persona == "kurisu" and settings.group_chat_role_reminder:
        return KURISU_IMAGE_REMINDER if image_turn else KURISU_GROUP_ROLE_REMINDER
    return ""
