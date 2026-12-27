"""Bounded, strictly text-only llama.cpp projections and SSE parsing."""
from __future__ import annotations

import json
import re
import time


def size(text):
    # Conservative estimate for mixed Chinese/ASCII. Separately enforce a
    # worst-case UTF-8 byte ceiling to leave room for the chat template.
    return sum(1.5 if ord(ch) > 127 else .45 for ch in text)


def fit(call, task, config):
    if task not in {"judge", "sticker", "url"}:
        return
    call.max_tokens = config[task+"_output"]
    headroom = config["context"] - 768 - call.max_tokens
    limit = min(config[task+"_input"], headroom)
    data = call.payload
    for _ in range(40):
        raw = call.system + json.dumps(data, ensure_ascii=False)
        if len(raw.encode()) <= headroom and size(raw) <= limit:
            return
        if task == "url" and len(data.get("page_text", "")) > 100:
            page = data["page_text"]
            ratio = min(.9, headroom/len(raw.encode()), limit/size(raw))
            cut = max(80, int(len(page)*ratio*.95))
            boundary = max(page.rfind(c, int(.8*cut), cut) for c in "。！？.\n")
            data.update(page_text=page[:boundary+1 if boundary>0 else cut], truncated=True)
        elif task == "sticker" and len(data.get("candidates", [])) > 2:
            data["candidates"].pop()
        elif data.get("recent"):
            data["recent"].pop(0)
        else:
            raise ValueError("task input exceeds budget")
    raise ValueError("unbounded task")


async def _lines(response):
    buf = bytearray()
    size = 0
    async for chunk in response.aiter_bytes():
        size += len(chunk)
        if size > 512 * 1024:
            raise ValueError("stream too large")
        buf.extend(chunk)
        while (end := buf.find(b"\n")) >= 0:
            yield buf[:end].decode()
            del buf[:end+1]
    if buf:
        yield buf.decode()


async def stream_result(response, trace):
    parts, reason, usage = [], None, {}
    async for line in _lines(response):
        if not line.startswith("data:"):
            continue
        value = line[5:].strip()
        if value == "[DONE]":
            break
        frame = json.loads(value)
        if frame.get("usage"):
            usage = frame["usage"]
        timings = frame.get("timings") or {}
        if not usage and "prompt_n" in timings and "predicted_n" in timings:
            usage = {"prompt_tokens": timings["prompt_n"], "completion_tokens": timings["predicted_n"]}
        for choice in frame.get("choices") or []:
            delta = choice.get("delta") or {}
            if delta.get("reasoning_content") or delta.get("reasoning"):
                trace["thinking"] = True
            if delta.get("tool_calls"):
                raise ValueError("unexpected tool")
            if delta.get("content"):
                trace.setdefault("first", time.monotonic())
                parts.append(delta["content"])
            if choice.get("finish_reason"):
                reason = choice["finish_reason"]
    if not reason:
        raise ValueError("incomplete stream")
    return {"choices": [{"message": {"content": "".join(parts)}, "finish_reason": reason}], "usage": usage}


def relevant_rows(rows, req, limit=20):
    words = set(re.findall(r"[a-z0-9]{2,}|[\u3400-\u9fff]{2}", req.text.casefold()))
    def score(pair):
        pos, row = pair
        same = row.get("speaker_id") == req.user_id
        reply = req.reply_message_id is not None and str(row.get("message_id")) == str(req.reply_message_id)
        return pos + 12 * same + 100 * reply + 8 * min(3, sum(w in str(row.get("text","")).casefold() for w in words))
    selected = sorted(enumerate(rows), key=score, reverse=True)[:limit]
    return [r for _, r in sorted(selected)]
