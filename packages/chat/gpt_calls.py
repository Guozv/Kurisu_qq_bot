"""Validate an entire GPT batch before invoking any tool."""

import json
from typing import Any


def parse_batch(tool_calls, seen_call_ids, offered_names, ddl_tool):
    # Pre-scan duplicate call IDs so collisions reject BOTH sides regardless of batch order.
    seen_ids_in_batch: set[str] = set()
    dup_ids_in_batch: set[str] = set()
    for raw_call in tool_calls:
        if isinstance(raw_call, dict) and isinstance(raw_call.get("id"), str) and raw_call["id"]:
            cid = raw_call["id"]
            if cid in seen_ids_in_batch or cid in seen_call_ids:
                dup_ids_in_batch.add(cid)
            seen_ids_in_batch.add(cid)

    outputs: list[tuple[str, str]] = [("", "")] * len(tool_calls)
    non_ddl_indices: list[int] = []
    ddl_indices: list[int] = []
    parsed_calls: dict[int, tuple[str, str, Any]] = {}
    for idx, call in enumerate(tool_calls):
        if not isinstance(call, dict):
            outputs[idx] = ("invalid", "工具调用格式无效。")
            continue
        call_id = call.get("id")
        fn = call.get("function") or {}
        fn_name = fn.get("name") if isinstance(fn, dict) and isinstance(fn.get("name"), str) else ""
        fallback_id = call_id if isinstance(call_id, str) and call_id else (fn_name or f"call_{idx}")
        if (
            not isinstance(call_id, str)
            or not call_id
            or call_id in seen_call_ids
            or call_id in dup_ids_in_batch
        ):
            if fn_name == "manage_ddl" and ddl_tool is not None:
                ddl_tool.record_invalid_call("重复或无效的工具调用编号。")
            outputs[idx] = (
                fallback_id,
                json.dumps({"ok": False, "error": "重复或无效的工具调用编号。"}, ensure_ascii=False),
            )
            continue
        seen_call_ids.add(call_id)
        if call.get("type") != "function" or fn_name not in offered_names:
            if fn_name == "manage_ddl" and ddl_tool is not None:
                ddl_tool.record_invalid_call(f"不允许调用工具：{fn_name}")
            outputs[idx] = (
                call_id,
                json.dumps({"ok": False, "error": f"不允许调用工具：{fn_name}"}, ensure_ascii=False),
            )
            continue
        raw_args = fn.get("arguments")
        if raw_args is None:
            raw_args = "{}"
        if isinstance(raw_args, str):
            if len(raw_args) > 4096:
                if fn_name == "manage_ddl" and ddl_tool is not None:
                    ddl_tool.record_invalid_call("工具参数过长。")
                outputs[idx] = (
                    call_id,
                    json.dumps({"ok": False, "error": "工具参数过长。"}, ensure_ascii=False),
                )
                continue
            try:
                args = json.loads(raw_args)
            except Exception:
                if fn_name == "manage_ddl" and ddl_tool is not None:
                    ddl_tool.record_invalid_call("工具参数 JSON 无效。")
                outputs[idx] = (
                    call_id,
                    json.dumps({"ok": False, "error": "工具参数 JSON 无效。"}, ensure_ascii=False),
                )
                continue
        elif isinstance(raw_args, dict):
            if len(json.dumps(raw_args, ensure_ascii=False)) > 4096:
                if fn_name == "manage_ddl" and ddl_tool is not None:
                    ddl_tool.record_invalid_call("工具参数过长。")
                outputs[idx] = (
                    call_id,
                    json.dumps({"ok": False, "error": "工具参数过长。"}, ensure_ascii=False),
                )
                continue
            args = raw_args
        else:
            if fn_name == "manage_ddl" and ddl_tool is not None:
                ddl_tool.record_invalid_call("工具参数格式无效。")
            outputs[idx] = (
                call_id,
                json.dumps({"ok": False, "error": "工具参数格式无效。"}, ensure_ascii=False),
            )
            continue
        parsed_calls[idx] = (call_id, fn_name, args)
        if fn_name == "manage_ddl":
            ddl_indices.append(idx)
        else:
            non_ddl_indices.append(idx)

    seen_call_ids.update(dup_ids_in_batch)
    batch_ddl_titles = tuple(
        parsed_calls[i][2]["title"]
        for i in ddl_indices
        if isinstance(parsed_calls[i][2], dict) and isinstance(parsed_calls[i][2].get("title"), str)
    )
    return parsed_calls, outputs, non_ddl_indices, ddl_indices, batch_ddl_titles
