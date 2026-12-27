"""Conservative subject/attribute parsing. Every relation belongs to a versioned memory."""

from __future__ import annotations

import re
from types import SimpleNamespace

from packages.core.profile_memory import ProfileError

SCHEMA = """
CREATE TABLE IF NOT EXISTS private_facts(
 memory INTEGER PRIMARY KEY REFERENCES private_memories(id) ON DELETE CASCADE,
 subject TEXT NOT NULL, attribute TEXT NOT NULL, value TEXT NOT NULL, category TEXT NOT NULL,
 confidence REAL NOT NULL, since REAL NOT NULL, until_at REAL, successor INTEGER REFERENCES private_memories(id) ON DELETE SET NULL);
CREATE INDEX IF NOT EXISTS private_subject_lookup ON private_facts(subject,attribute);
"""
# Shared keywords do not outweigh an explicit project name. Unique keywords
# naming a *different* subject do disqualify automatic assignment.
_DEVICE = re.compile(
    r"显卡|电脑|笔记本|本子|服务器|主机|手机|机器|设备|台式|工作站|游戏本|laptop|GPU|CPU", re.I
)
_GPU = re.compile(
    r"^(?P<subject>[^，,；;。\n]{1,48}?)(?:的?显卡|的?GPU)?\s*(?P<verb>已经换成|现在改用|已换成|改为|改成|换成了?|现在是|升级到|使用|搭载|用的?是?|是|为|[:：])?\s*(?P<value>(?:(?:RTX|GTX)\s*)?(?:[12345]0[56789]0|[12345]0[56789]0Ti)(?:\s*(?:Ti|super|laptop))?)\s*[。.]?$",
    re.I,
)
_FACT = re.compile(
    r"^([^，,；;。\n]{1,48}?)\s*的\s*(显卡|处理器|内存|硬盘|操作系统|系统|模型|框架|版本|用途|主人|负责人|设备|所属项目|配置|显示器|研究方向|身份|职业|关系|CPU|GPU|显存)\s*(?:已?改[成为]|换成了?|现在是|升级到|使用|是|为|[:：])\s*([^\n，,；;。]{1,100})[。.]?$",
    re.I,
)
_CORRECT = re.compile(r"(?:已?改[成为]|换成|现在是|现在改用|升级到|更正为)")


def parse_fact(text):
    if re.search(r"大概|可能|也许|好像|如果|不确定|[?？]|(?:不是|没有|并非)", text):
        return
    gpu = _GPU.fullmatch(text)
    if match := _FACT.fullmatch(text):
        subject, attr, value = match.groups()
    elif gpu and (_DEVICE.search(gpu["subject"]) or "显卡" in text or "GPU" in text.upper() or gpu["verb"]):
        subject, attr, value = gpu["subject"], "显卡", gpu["value"]
        subject = re.sub(r"的?(?:显卡|GPU)$", "", subject, flags=re.I)
    else:
        return
    subject = subject.strip()
    if not subject or re.search("和|以及|、|还有|分别", subject):
        return
    if attr.upper() in ("CPU", "GPU"):
        attr = {"CPU": "处理器", "GPU": "显卡"}[attr.upper()]
    category = (
        "设备" if _DEVICE.search(subject) else ("项目" if attr in ("负责人", "版本", "用途") else "人物")
    )
    return subject, attr, value.strip(), category


def split_subjects(text):
    parts = [p.strip() for p in re.split(r"[，,；;。\n]|(?:以及|而且)", text) if p.strip()]
    if 2 <= len(parts) <= 10 and all(parse_fact(p) for p in parts):
        return parts
    return [text]


def sync_fact(mem, c, mid, *, confirmed=False):
    current = c.execute("SELECT * FROM private_memories WHERE id=? AND scope=?", (mid, mem.scope)).fetchone()
    if not current or current["kind"] != "semantic":
        return
    fields = parse_fact(current["text"])
    if not fields:
        c.execute("DELETE FROM private_facts WHERE memory=?", (mid,))
        return
    subject, attr, value, category = fields
    now = mem.clock()
    c.execute(
        """INSERT OR REPLACE INTO private_facts(memory,subject,attribute,value,category,confidence,since)
         VALUES(?,?,?,?,?,?,?)""",
        (mid, subject, attr, value, category, 1.0 if current["origin"] == "owner" else 0.7, now),
    )
    if current["status"] != "active":
        return
    conflicts = c.execute(
        """SELECT m.id FROM private_memories m JOIN private_facts f ON m.id=f.memory
        WHERE m.scope=? AND m.project=? AND m.status='active' AND m.id!=?
              AND lower(f.subject)=lower(?) AND f.attribute=? AND lower(f.value)!=lower(?)""",
        (mem.scope, current["project"], mid, subject, attr, value),
    ).fetchall()
    if not conflicts:
        return
    if not confirmed and not (current["origin"] == "owner" and _CORRECT.search(current["text"])):
        c.execute("UPDATE private_memories SET status='pending',version=version+1 WHERE id=?", (mid,))
        return
    for row in conflicts:
        c.execute(
            "UPDATE private_memories SET status='invalid',version=version+1,updated=? WHERE id=?",
            (now, row[0]),
        )
        c.execute("UPDATE private_facts SET until_at=?,successor=? WHERE memory=?", (now, mid, row[0]))
    mem._invalidate(c, mem._options(c))


def save_explicit(mem, c, req, cfg, text, source):
    if len(text) > 600:
        raise ProfileError("一次最多保存 600 字。")
    parts = split_subjects(text)
    pending = False
    saved = []
    for idx, part in enumerate(parts):
        target = req if len(parts) == 1 else SimpleNamespace(text=part, reply_message_id=None)
        # Never inherit a conversation pin for several independent subjects.
        pid = mem._match(c, target, cfg if len(parts) == 1 else {**cfg, "active": 0})
        ambiguous = pid is None
        if len(parts) > 1 and not pid:
            ambiguous = True
        key = source
        if source and idx:
            key = f"{source}.{idx}"
            mem._register(c, key)
        kind = "procedure" if re.search("模板|流程|以后(?:回答|回复|写)|格式要求", part) else "semantic"
        mid = mem._save(c, pid or 0, kind, part, "owner", source=key, ambiguous=ambiguous)
        saved.append("#" + str(mid))
        pending |= (
            c.execute("SELECT status FROM private_memories WHERE id=?", (mid,)).fetchone()[0] == "pending"
        )
    return ("有信息待确认归属或存在冲突，编号 " if pending else "已记住，编号 ") + "、".join(saved) + "。"
