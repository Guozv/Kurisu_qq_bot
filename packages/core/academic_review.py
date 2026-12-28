"""Local curriculum comparison. Never copy transcript prose or marks into the result."""

from __future__ import annotations

import re
import unicodedata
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
            if re.search(r"合计|总计|学分|课程名称|成绩|备注", prefix):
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
