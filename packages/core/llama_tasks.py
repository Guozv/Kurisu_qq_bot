"""Bounded, strictly text-only llama.cpp projections and SSE parsing."""
from __future__ import annotations

import json
import re
import time


def size(text):
    # Conservative estimate for mixed Chinese/ASCII. Separately enforce a
    # worst-case UTF-8 byte ceiling to leave room for the chat template.
    return sum(1.5 if ord(ch) > 127 else .45 for ch in text)


TASKS = ("judge", "sticker", "url")
SCHEMA = {
    "type": "object", "additionalProperties": False,
    "required": ["title", "summary", "tags"],
    "properties": {"title": {"type": "string"}, "summary": {"type": "string"},
                   "tags": {"type": "array", "items": {"type": "string"}}},
}


class InputLimit(ValueError):
    pass


class IncompleteStream(ValueError):
    pass


class BadCandidate(ValueError):
    pass


def constraints(task, count=8):
    if task == "url":
        return {"response_format": {"type": "json_schema", "json_schema": {
            "name": "url_summary", "strict": True, "schema": SCHEMA}}}
    options = ("REPLY", "SKIP") if task == "judge" else range(count+1)
    return {"grammar": "root ::= " + " | ".join(f'"{v}"' for v in options)}


def valid_shape(task, raw, count=8):
    if task == "judge":
        return raw in ("REPLY", "SKIP")
    if task == "sticker":
        return raw in {str(i) for i in range(count+1)}
    data = json.loads(raw)
    return (type(data) is dict and set(data) == {"title", "summary", "tags"} and
            all(isinstance(data[k], str) for k in ("title", "summary")) and
            isinstance(data["tags"], list) and all(isinstance(t, str) for t in data["tags"]))


def reduce_details(data):
    # Keep the suitability and exclusion criteria for every option before dropping a candidate.
    for key in ("style", "visual", "caption"):
        if any(key in c for c in data.get("candidates", [])):
            for c in data["candidates"]:
                c.pop(key, None)
            return True
    return False


def fit(call, task, config, *, slow=False):
    if task not in {"judge", "sticker", "url"}:
        return
    call.max_tokens = config[task+"_output"]
    headroom = config["context"] - 768 - call.max_tokens
    limit = min(config[task+"_input"], headroom)
    data = call.payload
    if task == "sticker" and slow:
        reduce_details(data)
        reduce_details(data)
    priority = list(call.recent_scores)
    for _ in range(40):
        raw = call.system + json.dumps(data, ensure_ascii=False)
        if len(raw.encode()) <= headroom and size(raw) <= limit:
            call.recent_scores = tuple(priority)
            return
        if task == "url" and len(data.get("page_text", "")) > 100:
            page = data["page_text"]
            ratio = min(.9, headroom/len(raw.encode()), limit/size(raw))
            cut = max(80, int(len(page)*ratio*.95))
            boundary = max(page.rfind(c, int(.8*cut), cut) for c in "。！？.\n")
            data.update(page_text=page[:boundary+1 if boundary>0 else cut], truncated=True)
        elif task == "sticker" and reduce_details(data):
            continue
        elif data.get("recent"):
            idx = priority.index(min(priority)) if priority else 0
            data["recent"].pop(idx)
            if priority:
                priority.pop(idx)
        elif task == "sticker" and len(data.get("candidates", [])) > 1:
            data["candidates"].pop()
        else:
            raise InputLimit("task input exceeds budget")
    raise InputLimit("unbounded task")


def compact_retry(call, task):
    """A rejected foreground request may retry once, only with a smaller projection."""
    data = call.payload
    if task == "url" and len(data.get("page_text", "")) > 100:
        text = data["page_text"]
        data.update(page_text=text[:max(80, len(text) // 2)], truncated=True)
    elif task == "sticker" and reduce_details(data):
        while reduce_details(data):
            pass
    elif recent := data.get("recent"):
        scores = list(call.recent_scores)
        for _ in range((len(recent) + 1) // 2):
            idx = scores.index(min(scores)) if len(scores) == len(recent) else 0
            recent.pop(idx)
            if scores:
                scores.pop(idx)
        call.recent_scores = tuple(scores)
    elif task == "sticker" and len(data.get("candidates", [])) > 1:
        # IDs and their decoder map stay in the original order.
        del data["candidates"][(len(data["candidates"]) + 1) // 2:]
    else:
        return False
    return True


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
                piece = delta["content"]
                if piece.strip():
                    trace.setdefault("first", time.monotonic())
                parts.append(piece)
            if choice.get("finish_reason"):
                reason = choice["finish_reason"]
    if not reason:
        raise IncompleteStream("incomplete stream")
    return {"choices": [{"message": {"content": "".join(parts)}, "finish_reason": reason}], "usage": usage}


def relevant_rows(rows, req, limit=20, *, scores=None):
    words = set(re.findall(r"[a-z0-9]{2,}|[\u3400-\u9fff]{2}", req.text.casefold()))
    def score(pair):
        pos, row = pair
        same = row.get("speaker_id") == req.user_id
        reply = req.reply_message_id is not None and str(row.get("message_id")) == str(req.reply_message_id)
        matches = min(3, sum(w in str(row.get("text", "")).casefold() for w in words))
        # Strict tiers, then term overlap and recency. Never serialize scores or identities.
        tier = 3 if reply else 2 if matches else 1 if same else 0
        return tier * 200 + matches * 40 + pos
    selected = sorted(enumerate(rows), key=score, reverse=True)[:limit]
    ordered = sorted(selected)
    if scores is not None:
        scores.extend(score(pair) for pair in ordered)
    return [r for _, r in ordered]
