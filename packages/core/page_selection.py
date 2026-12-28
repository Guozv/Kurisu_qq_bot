"""Owner PDF export intent and explicit physical or printed page selection."""

from __future__ import annotations

import re
import unicodedata

from packages.core.profile_memory import ProfileError

_EXPORT = re.compile(
    r"留下来|只留|单独留|只保留|保留.{0,26}(?:部分|章节|页面|页码|相关|第.{0,7}页)"
    r"|(?:提取|导出|拆分|截取|裁剪|裁切|筛出|抽出|摘出|另存).{0,24}(?:页|章|文件|PDF|副本|部分|专业|班)"
    r"|(?:生成|做成|另存为).{0,12}PDF"
    r"|(?:页|章|专业|班|部分|PDF).{0,16}(?:导出|单独提取|截取|另存|裁剪|拆出来|抽出来|保留)",
    re.I,
)
_DENY = re.compile(
    r"不要|不用|不必|无需|禁止|别(?:给|发|做|导|提|保存|保留|裁|留|再|只|帮|生成|把|替|抽|截)"
    r"|先别|暂不|不想|不允许|不(?:要|可|能|再|用|导出|保留|提取|发送|处理|生成)"
    r"|取消|停止|撤销|暂停|算了|作废|示例|举例|比如|假如|假设|如果|假定|如何|怎么|能不能|可不可以|是否"
    r"|提醒我|只(?:问|想知道|告诉)|为什么|仅讨论|讨论一下|有人说|[?]|吗(?:$|[。!])"
    r"|群发|转发|到.{0,8}群|(?:发给|发送给|转给|交给|给)(?!我|本人).{1,12}$"
    r"|do not|don't|never|cancel",
    re.I,
)
_TEXT = re.compile(
    r"(?:提取|截取|导出).{0,40}(?:文字|文本|页码(?:列表|$)|内容摘要|标题|数据|图片|插图|表格|截图|公式|原文|关键词|邮箱|名单|课程名称|OCR|Excel|CSV|TXT|Markdown)"
    r"|(?:讲|说明|解释|分析|概括|总结|简述).{0,8}如何",
    re.I,
)
_PRINT = re.compile(r"印刷|书上|正文页码|纸质|书页码")
_EXCLUDE = re.compile(r"除了?|以外|去掉|去除|排除|剔除|忽略|跳过|删掉|删除|不含|不包括|不保留")
_RELATIVE = re.compile(
    r"页(?:之?[前后]|以[前后]|往[前后]|开始|起|为止|结束|[上下]半|[左右]半|以[上下]|以内|前后)"
    r"|(?:前|后|倒数|连续|每|最多|共)(?:第)?\d+页|(?:首|尾|倒数|最后|末)(?:页|一页)"
    r"|(?:第)?[零一二两三四五六七八九十百千万〇]+页|页(?:及|与|和|到|至|加上)(?!第?\d)"
)
_RUN = re.compile(r"[第0-9页、,和及与到至~—–-]+")
_INTERVAL = re.compile(r"第?([0-9]{1,5})页?(?:[-~—–到至]第?([0-9]{1,5})页?)?")
_AMBIGUOUS = "请明确要保留的页码，例如「提取第 2–5 页和第 8 页」。原件未修改。"


def _normalized(text):
    return re.sub(r"\s+", "", unicodedata.normalize("NFKC", text))


def wants_export(text):
    """An affirmative request to create a PDF, not a text-only question or quotation."""
    text = _normalized(text)
    return bool(_EXPORT.search(text) and not _DENY.search(text) and not _TEXT.search(text))


def explicit_pages(outline, text):
    """Accept complete expressions only. Unrecognized page instructions never select a subset."""
    text = _normalized(text)
    printed = bool(_PRINT.search(text))
    total = outline["page_count"]
    if not printed:
        text = re.sub(r"(到|至|[-~—–])(?:最后一页|末页)", lambda m: m[1] + str(total) + "页", text)
    if _EXCLUDE.search(text) or _RELATIVE.search(text) or (printed and re.search("实际页|物理页", text)):
        raise ProfileError(_AMBIGUOUS)
    # A file identifier followed by punctuation is not part of a page list.
    text = re.sub(r"#\d+", "文件", text)
    numbers = set()
    for m in _RUN.finditer(text):
        run = m[0].strip(",、")
        if "页" not in run or not re.search(r"\d", run):
            continue
        if not run.endswith("页") or (m.start() and text[m.start() - 1] in ".+/"):
            raise ProfileError(_AMBIGUOUS)
        for term in re.split("[、,和与及]", run):
            parsed = _INTERVAL.fullmatch(term)
            if not parsed:
                raise ProfileError(_AMBIGUOUS)
            start = int(parsed[1])
            end = int(parsed[2] or parsed[1])
            if not 1 <= start <= end or end - start >= total or (not printed and end > total):
                raise ProfileError("页码超出文件范围或顺序有误，请提供 PDF 实际页码。")
            numbers.update(range(start, end + 1))
    if not numbers and re.search(r"(?:\d+页|第\d+(?:$|[-~—–到至、,和与及])|页码\d+)", text):
        raise ProfileError(_AMBIGUOUS)
    if numbers and printed:
        chosen = [p for p in outline["pages"] if p["printed"] in numbers]
        if len(chosen) != len(numbers) or {p["printed"] for p in chosen} != numbers:
            raise ProfileError("无法唯一对应印刷页码，请指定 PDF 实际页码。")
        return sorted(p["page"] for p in chosen)
    return sorted(numbers)
