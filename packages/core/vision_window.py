"""Fit local image lookups in a bounded multimodal prompt without losing tool receipts."""

from __future__ import annotations


def add_images(messages, tool, start, *, before_question=False):
    """Slide over original pictures, then each tool selection in lookup order.

    DeepSeek's writer keeps the question last. GPT's Responses transcript instead
    requires every tool result to precede its associated extra user image parts.
    Never mutate shared message dicts (they can also be used for later review).
    """
    if len(tool.images) <= start:
        return
    detail = tool.supplement(start=start)
    order = list(range(len(messages)))
    if before_question:
        order.insert(0, order.pop())
    remaining = tool.limit - (len(tool.images) - start)
    for i in reversed(order):
        msg = messages[i]
        parts = msg.get("content")
        if msg.get("role") != "user" or not isinstance(parts, list):
            continue
        count = sum(p.get("type") == "image_url" for p in parts)
        omit = max(0, count - remaining)
        remaining = max(0, remaining - count)
        if not omit:
            continue
        kept = []
        for part in parts:
            if part.get("type") == "image_url" and omit:
                kept.append({"type": "text", "text": "[此处的原图已移出本次请求]"})
                omit -= 1
            else:
                kept.append(part)
        messages[i] = {**msg, "content": kept}
    messages.insert(-1 if before_question else len(messages), detail)
