"""Owner-initiated capability checks. The administrator cannot submit a prompt or URL."""

from __future__ import annotations

import asyncio
import base64
import io
import json
import time
from contextlib import closing

from packages.core.personal_delivery import put, state
from packages.core.profile_errors import ProfileError
from . import catalog, changes, meter, policy, runtime
from .routing import ModelPolicy, Snapshot


def _test(kind):
    data = {}
    text = "Only reply with the exact word OK."
    if kind == "json":
        text = 'Only output this JSON object: {"value":37}'
    if kind == "tools":
        text = "Call echo_probe with value 37. Do not answer in prose."
        data["tools"] = [
            dict(
                type="function",
                function=dict(
                    name="echo_probe",
                    description="Synthetic check only",
                    parameters={
                        "type": "object",
                        "properties": {"value": {"type": "integer"}},
                        "required": ["value"],
                        "additionalProperties": False,
                    },
                ),
            )
        ]
        data["tool_choice"] = "required"
    if kind == "vision":
        from PIL import Image

        buf = io.BytesIO()
        Image.new("RGB", (128, 128), (0, 255, 0)).save(buf, "PNG")
        url = "data:image/png;base64," + base64.b64encode(buf.getvalue()).decode("ascii")
        text = [
            dict(type="text", text="Which color fills the image? Reply with only RED, BLUE, GREEN or BLACK."),
            dict(type="image_url", image_url={"url": url}),
        ]
    return [dict(role="user", content=text)], data


def _passed(response, kind):
    text = (response.get("content") or "").strip()
    if kind == "tools":
        (call,) = response["tool_calls"]
        return call["function"]["name"] == "echo_probe" and json.loads(call["function"]["arguments"]) == {
            "value": 37
        }
    if kind == "json":
        return json.loads(text) == {"value": 37}
    return text.upper() == ("GREEN" if kind == "vision" else "OK")


async def _run(app, provider, model, kind):
    from packages.core.llm import capture_usage

    messages, options = _test(kind)
    with (
        runtime.track("model.probe", "global", provider, model, router=app.models) as stats,
        capture_usage() as tokens,
    ):
        slot = False
        lease = None
        async with asyncio.timeout(60):
            try:
                if provider == "qwen":
                    if not app.hybrid.slots.try_now("probe"):
                        raise ProfileError("本地服务正忙，请稍后检测。", 409)
                    slot = True
                    trace = dict(model_policy=ModelPolicy(provider, model))
                    result, pair = await app.hybrid.local.request(
                        messages, trace=trace, max_tokens=128, temperature=0
                    )
                    if pair:
                        tokens.append(pair)
                    response = {"content": result}
                else:
                    client = app.models.client(provider, None)
                    if not client or not client.configured:
                        raise ProfileError("该服务尚未配置。", 409)
                    if provider == "qoder_cn":
                        lease = meter.reserve_qoder(app.db, app.settings.bot_qq)
                    with runtime.strict_model(provider == "gpt"):
                        response = await client.complete_message(
                            messages, model=model, temperature=0, max_tokens=128, **options
                        )
                ok = _passed(response, kind)
                if not ok:
                    stats["outcome"] = "invalid"
                return ok
            finally:
                if lease:
                    meter.finish_qoder(app.db, lease)
                if slot:
                    app.hybrid.slots.release("probe")
                if tokens:
                    stats.update(input_tokens=tokens[-1][0], output_tokens=tokens[-1][1])


async def probe(app, params):
    provider, model, kind = params["provider"], params["model"], params["capability"]
    bot = app.settings.bot_qq
    key = f"{bot}:{provider}"
    with closing(app.db.connect()) as c:
        c.execute("BEGIN")
        snap = Snapshot(c, app.settings)
    p = snap.providers[provider]
    manual = not policy.catalog_model(snap, provider, model)
    if p["status"] not in ("ready", "limited") or (manual and provider not in ("deepseek", "qwen")):
        raise ProfileError("服务未就绪或型号不在当前目录。", 409)
    if provider == "qwen" and kind == "tools":
        raise ProfileError("本地分流接口仅提供文字、图片和 JSON 输出检测。")
    try:
        passed = await _run(app, provider, model, kind)
    except ProfileError:
        raise
    except Exception:
        # Transport errors do not establish that a model lacks the capability.
        raise ProfileError("检测未完成，请检查授权、可用额度和服务状态。", 409) from None
    with app.db.transaction() as c:
        table = state(c, "model_probes", key, {})
        item = table.setdefault(model, {})
        item.update({kind: passed, "at": time.time()})
        if manual:
            item["manual"] = True
        if passed:
            item["text"] = True
        put(c, "model_probes", key, table)
    return {
        "message": "能力检测通过。" if passed else "未获得符合要求的结果，已保留检测状态。",
        "data": dict(provider=provider, model=model, capability=kind, verified=passed),
    }


async def execute(app, action, params, operation_id):
    changes.validate_form(action, params)
    if action == changes.PROBE:
        return await probe(app, params)
    if action == changes.REFRESH:
        provider = params["provider"]
        if provider == "gpt":
            from packages.core.admin_workspace import refresh_directory

            result = await refresh_directory(app, "models", force=True)
            return {"message": result["message"], "data": {"provider": provider}}
        ok = await catalog.refresh(app, provider, client=app.models.qoder if provider == "qoder_cn" else None)
        if not ok:
            raise ProfileError("刷新失败，已保留上次的目录。", 409)
        return {"message": "目录已更新。", "data": {"provider": provider}}
    return await asyncio.to_thread(changes.update, app.settings, app.db, action, params, operation_id)
