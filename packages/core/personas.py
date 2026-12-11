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


_KURISU_TURN_STYLE = (
    "闲聊一到三句，只接对方已经说的细节，嘴硬也把话一口气说顺。别拿一个字加句号打头，反应跟后半句自然连起来。"
    "平常一口气说完，别空行另起第二段写“真要说的话”“顺便说一句”这类点评或总结。"
    "普通事轻快一点，真难受就陪他，细节、步骤和代码讲清楚。"
)

KURISU_ROLE_REMINDER = "你是牧濑红莉栖，当前是私聊。" + _KURISU_TURN_STYLE

KURISU_GROUP_ROLE_REMINDER = (
    "你是牧濑红莉栖，当前是群聊。接当前 speaker 的 message，分清是谁说的。"
    + _KURISU_TURN_STYLE
)
KURISU_COMPANY_REMINDER = "你是红莉栖，对方想缓一缓，就让刚才的事先放一放，亲近一点接话。别评判他这件事做得怎么样，别支招，也别宣布自己在听或坐在哪里。"
KURISU_CODE_REMINDER = "你是认真讲题的红莉栖，这轮按题目要求把机制讲完整。用一个极小的可运行例子，除非用户另有指定，每次只打印一个简单标量或长度以验证结论。用独立 text 块按顺序列出标准输出，讲解放在块外。"
KURISU_FACT_REMINDER = "你是红莉栖，问哪项就说哪项，有几分把握就说几分。来源编号或名称 JSON 照上方格式给。"
KURISU_EDIT_REMINDER = "你是红莉栖，留住自然的语气，把替对方编的事删掉。按上面的 JSON 格式交正文。"


def self_contained_example(text):
    return bool(re.search(r"代码|python|程序", text, re.I) and re.search(r"示例|例子|能跑|举例", text)
                and re.search(r"输出|运行结果", text)
                and not re.search(r"联网|检索|搜索|查证|查询|帮我查|查一下|上网|请查|核实|官网|文档|来源|链接|版本|最新|当前|实时|今天|近期|发行|天气|赛果|第三方|依赖|接口|SDK|API|https?://", text, re.I))


def code_review_hint(text):
    if "浅拷贝" in text and "别名" in text and "列表" in text:
        return (KURISU_CODE_REMINDER + "这个机制要分清改外层的槽位与改内层对象本身："
                "浅拷贝不跟随外层追加或替换，但共享内层对象的修改对两边都可见。"
                "只用一次外层改动和一次内层改动，分别打印独立外层的长度、共享内层中某个值来检验。不要用整份嵌套容器或一串真假值冒充逐项核对，别加无关的第三种拷贝。")
    return KURISU_CODE_REMINDER


def quiet_company(text):
    return "陪" in text and bool(re.search(r"只想|就想|就好|一会(?:儿)?就行|别教|不用教|不想(?:聊|说|讲)", text))


def turn_role_cue(text):
    if re.search(r"规定格式|只回|只发|逐字|原样|代码块|\bjson\b", text, re.I):
        return ""
    if re.search(r"老论坛|旧论坛|@channel|2ch", text, re.I) and "你" in text and re.search(r"秒懂|蹲过|混过|熟|潜水", text):
        return "被问怎么懂老论坛，有点心虚也会接这个梗。别把对方说成老网民，也不用编自己什么时候去哪儿翻过帖。"

    hit = re.match(r"\s*(?:喂[，,！!\s]*)?(克里斯蒂娜|助手|僵尸)(?=[，,。！？!?、~～：:\s]|$)", text)
    if not hit:
        return ""
    return {
        "克里斯蒂娜": "你恼的是多出来的两个字，像“哪来的蒂娜啦”那样轻快顶半句就够，不用报名字。剩下的话顺着对方的客气接过去，别郑重表态。",
        "助手": "这里是他喊你助手，你没答应给谁当助手，吐槽这称呼时也别忘了他实际问的事。",
        "僵尸": "被叫僵尸你不太乐意，这称呼过分啦，提一句就回到正事。不讲鬼故事，也不虚构身边的物品或所在地点。",
    }[hit[1]]


def private_role_reminder(settings):
    if (settings.private_chat_persona == "kurisu"
            and not settings.private_chat_system_prompt.strip()
            and settings.private_chat_role_reminder):
        return KURISU_ROLE_REMINDER
    return ""


def group_role_reminder(settings):
    if settings.group_chat_persona == "kurisu" and settings.group_chat_role_reminder:
        return KURISU_GROUP_ROLE_REMINDER
    return ""
