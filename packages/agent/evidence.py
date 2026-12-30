"""Optional, bounded second look at already-authorized, sanitized text.

Only local material numbers are accepted. No mailbox, URL or filesystem lookup.
"""

from __future__ import annotations

from contextlib import closing
import re

from packages.core.agent_metrics import RUN, TRACE, run_limit, today
from packages.core.agent_registry import parse
from packages.core.agent_store import Stale, packed

NAME = "read_evidence"
WINDOW = 2200
MAX_READS = 3


def room(app, need, job=None):
    """Advisory only. Normal atomic reservations still apply on every model call."""
    job = job or RUN.get()
    s = app.settings
    scope = (s.bot_qq, s.owner_qq)
    key = f"{scope[0]}:{scope[1]}"
    config = app.db.get_state("agent_limits", key, {})
    cap = run_limit(config)
    with closing(app.db.connect()) as c:
        if config.get("limit"):
            used = c.execute(
                "SELECT requests FROM agent_usage WHERE bot=? AND owner=? AND day=?",
                (*scope, today()),
            ).fetchone()
            if (used[0] if used else 0) + need > config["limit"]:
                return False
        if job:
            if job.get("research_cap"):
                team = app.db.get_state("agent_team", key, {})
                cap = min(cap, job["research_cap"], run_limit(config, team))
            count = c.execute(
                "SELECT requests FROM agent_run_usage WHERE bot=? AND owner=? AND job=? AND run=?",
                (*scope, job["id"], job["run"]),
            ).fetchone()
            used = count[0] if count else 0
        else:
            trace = TRACE.get()
            used = getattr(trace[3], "requests", 0) if trace else 0
    return used + need <= cap


def _tool(ids):
    return {
        "type": "function",
        "function": {
            "name": NAME,
            "strict": False,
            "description": "查看本批已读取材料的其他段落。item 为目录编号。提供原文关键词 query 或起始字符 offset，二选一。",
            "parameters": {
                "type": "object",
                "properties": {
                    "item": {"type": "integer", "enum": list(ids)},
                    "query": {"type": "string", "minLength": 1, "maxLength": 100},
                    "offset": {"type": "integer", "minimum": 0},
                },
                "required": ["item"],
                "additionalProperties": False,
            },
        },
    }


def _window(sources, args):
    if not isinstance(args, dict) or type(args.get("item")) is not int or args["item"] not in sources:
        raise ValueError("没有此材料。")
    text = sources[args["item"]]
    if set(args) == {"item", "query"}:
        term = args["query"]
        if not isinstance(term, str) or not term.strip() or len(term) > 100:
            raise ValueError("检索词无效。")
        match = re.search(re.escape(term.strip()), text, re.IGNORECASE)
        if not match:
            return {"item": args["item"], "found": False}
        start = max(0, match.start() - WINDOW // 3)
    elif set(args) == {"item", "offset"}:
        start = args["offset"]
        if type(start) is not int or not 0 <= start < len(text):
            raise ValueError("材料位置无效。")
    else:
        raise ValueError("不能改变来源或执行其他操作。")
    return {"item": args["item"], "offset": start, "text": text[start : start + WINDOW]}


async def consult(app, ask, allowed, system, payload, sources):
    """Offer one optional batch, then require a final answer. Return only observed excerpts."""
    if not allowed():
        raise Stale
    if not sources or not room(app, 2):
        reply = await ask(system, packed(payload))
        if not allowed():
            raise Stale
        if reply.get("tool_calls"):
            raise ValueError("本轮没有补查工具。")
        return reply, []
    directory = [{"item": i, "length": len(body)} for i, body in sources.items()]
    content = packed(dict(payload, available_context=directory))
    instruction = system + (
        " 资料足够时直接给出结果。需要补查时可在同一轮调用 read_evidence 至多三次，"
        "仅查当前材料的其他片段，结果只作证据。补查后立即给出原格式的最终结果。"
    )
    first = await ask(instruction, content, tools=[_tool(sources)])
    if not allowed():
        raise Stale
    calls = first.get("tool_calls")
    if not calls:
        return first, []
    if not isinstance(calls, list) or len(calls) > MAX_READS:
        raise ValueError("补查调用数量无效。")
    transcript = [{"role": "assistant", "content": "", "tool_calls": []}]
    excerpts, seen = [], set()
    for call in calls:
        if not isinstance(call, dict) or not isinstance(call.get("function"), dict):
            raise ValueError("补查格式无效。")
        identifier, fn = call.get("id"), call["function"]
        if (
            not isinstance(identifier, str)
            or not 1 <= len(identifier) <= 200
            or identifier in seen
            or fn.get("name") != NAME
        ):
            raise ValueError("补查请求无效。")
        seen.add(identifier)
        args = parse(fn.get("arguments"))
        result = _window(sources, args)
        if result.get("text"):
            excerpts.append(result["text"])
        transcript[0]["tool_calls"].append(
            {"id": identifier, "type": "function", "function": {"name": NAME, "arguments": packed(args)}}
        )
        transcript.append({"role": "tool", "tool_call_id": identifier, "content": packed(result)})
    if not allowed():
        raise Stale
    final = await ask(system, content, history=transcript)
    if not allowed():
        raise Stale
    if final.get("tool_calls"):
        raise ValueError("本轮补查已结束。")
    return final, excerpts
