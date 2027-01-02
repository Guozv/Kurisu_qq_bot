"""The bot owns credentials. The admin process reads a projection, never a client."""

from __future__ import annotations

import asyncio
import time
from pathlib import Path

from packages.core.model_center.qoder import QoderClient, QoderError, compatible_catalog, valid_model_id

NS = "model_catalog"
NAMES = {
    "gpt": "ChatGPT",
    "deepseek": "DeepSeek",
    "qwen": "本地 Qwen",
    "qoder_cn": "Qoder CN",
    "bge": "本地向量编码",
    "speech": "本地语音转写",
    "image": "海报生成",
}
CLOUD = ("gpt", "deepseek", "qwen", "qoder_cn")


def model_id(value):
    return value if valid_model_id(value) and not value.lower().startswith(("sk-", "ghp_")) else ""


def _text(value, default):
    if not isinstance(value, str) or not value.isprintable() or len(value) > 128:
        return default
    if any(x in value.lower() for x in ("bearer ", "sk-", "://", "api_key=", "<", ">")):
        return default
    return value


def _positive(value, *, fractional=False):
    kinds = (int, float) if fractional else (int,)
    if type(value) in kinds and 0 <= value < 2**53:
        return value
    return None


def describe(item):
    """Never echo the raw upstream record, an exception or a deployment path."""
    if not isinstance(item, dict) or not (ident := model_id(item.get("id"))):
        return None
    return {
        "id": ident,
        "name": _text(item.get("name"), ident),
        "vision": item.get("vision") if type(item.get("vision")) is bool else None,
        "context_length": _positive(item.get("context_length")),
        "credit_multiplier": _positive(item.get("credit_multiplier"), fractional=True),
        "verified": [],
    }


def role_facts(s):
    """Only explicitly public configuration belongs in the runtime inventory."""
    return dict(
        model=model_id(s.llm_model),
        summary=model_id(s.llm_summary_model),
        vision=model_id(s.vision_model),
        pixiv=model_id(s.pixiv_review_model),
        ds=bool(s.llm_base_url and s.llm_model),
        hybrid=s.hybrid_enabled,
        backend=s.chat_backend,
        local=model_id(s.local_llm_model),
        context=s.local_llm_context_tokens,
        concurrency=s.local_llm_max_concurrency,
        speech=s.speech_enabled,
        gpt=s.chatgpt_chat_enabled,
        effort=s.chatgpt_chat_reasoning_effort,
        visual=s.vision_enabled,
    )


async def refresh(app, provider, *, client=None):
    """Read a provider directory only. No completion or round-trip test here."""
    if provider not in ("deepseek", "qwen", "qoder_cn"):
        raise ValueError("unknown provider")
    s, db = app.settings, app.db
    key = f"{s.bot_qq}:{provider}"
    old = db.get_state(NS, key, {})
    now = time.time()
    try:
        async with asyncio.timeout(18):
            if provider == "qoder_cn":
                client = client or QoderClient()
                if not client.configured:
                    raise QoderError("unconfigured")
                entries = await client.catalog()
            elif provider == "qwen":
                if not s.hybrid_enabled or not s.local_llm_base_url:
                    raise QoderError("unconfigured")
                entries = await compatible_catalog(s.local_llm_base_url, s.local_llm_api_key)
            else:
                if not s.llm_base_url:
                    raise QoderError("unconfigured")
                entries = await compatible_catalog(s.llm_base_url, s.llm_api_key)
        if not entries:
            raise QoderError("empty_catalog")
        row = {"at": now, "models": entries[:512], "error": "", "attempted_at": now}
    except (QoderError, TimeoutError, OSError, ValueError) as exc:
        row = {
            "models": old.get("models", []),
            "at": old.get("at"),
            "error": "unconfigured" if getattr(exc, "code", "") == "unconfigured" else "unavailable",
            "attempted_at": now,
        }
    db.set_state(NS, key, row)
    return not row["error"]


async def background(app):
    from scripts.fetch_embeddings import vector_dir, FILES

    s, db = app.settings, app.db
    key = str(s.bot_qq)
    now = time.time()
    previous = db.get_state(NS, key, {})
    current = role_facts(s)
    current["vectors"] = all((vector_dir() / name).is_file() for name in FILES)
    current["image"] = (Path(s.chatgpt_search_dir) / "top20-image.key").is_file()
    if previous != current:
        db.set_state(NS, key, current)
    # A stale/missing directory is not sufficient reason to bill a test prompt.
    last = db.get_state(NS, key + ":qoder_cn", {})
    if now - last.get("attempted_at", 0) > (900 if last.get("error") else 3600):
        await refresh(app, "qoder_cn")


def providers(snapshot):
    from scripts.fetch_embeddings import REVISION
    from services.speech_recognizer.model import MODEL_ID
    from packages.core.top20_art import MODEL as IMAGE_MODEL

    facts = snapshot.facts
    cache = snapshot.get("admin_workspace", snapshot.bot + ":models", {})
    catalog = cache.get("items")
    gpt = catalog if isinstance(catalog, dict) else {}
    enabled = snapshot.get("features", "gpt", facts["gpt"]) is True
    local = snapshot.get("hybrid", snapshot.bot + ":runtime", {})
    output = {}
    for provider, name in NAMES.items():
        item = snapshot.get(NS, snapshot.bot + ":" + provider, {})
        source = item.get("models", [])
        at = item.get("at")
        error = item.get("error")
        selected = ""
        status = "ready"
        detail = ""
        configured = []
        if provider == "gpt":
            source = gpt.get("models", [])
            at = cache.get("at")
            selected = model_id(gpt.get("selected"))
            if not enabled:
                status, detail = "disabled", "GPT 功能已关闭"
            elif not gpt.get("connected") or not selected:
                status, detail = "unavailable", "请检查 ChatGPT 授权和已选型号"
            elif cache.get("error"):
                status, detail = "limited", "目录刷新失败，当前显示上次成功结果"
            else:
                detail = "使用当前 ChatGPT 登录账号"
        elif provider == "deepseek":
            selected = facts["model"]
            configured = [selected, facts["summary"], facts["vision"]]
            if not facts["ds"] and not gpt.get("deepseek_configured"):
                status, detail = "unconfigured", "当前服务未配置兼容接口"
            elif error:
                status, detail = "limited", "目录不可用，已部署的型号仍可使用"
            else:
                detail = "兼容接口，按任务分别选择对话、摘要和视觉型号"
        elif provider == "qwen":
            selected = model_id(local.get("model")) or facts["local"]
            configured = [selected]
            if not local.get("available", facts["hybrid"]):
                status, detail = "disabled", "当前部署未开启本地分流"
            elif not local.get("configured", bool(selected)):
                status, detail = "unconfigured", "未配置本地推理服务"
            elif local.get("blocked") or local.get("paused_until", 0) > snapshot.now:
                status, detail = "limited", "分流暂时受限，查看分流统计或恢复设置"
            else:
                detail = "独立 llama.cpp 服务，依照各群、私人和来源授权处理"
        elif provider == "qoder_cn":
            if error == "unconfigured":
                status, detail = "unconfigured", "当前机器人未挂载内网服务密钥"
            elif error:
                status, detail = "unavailable", "内网服务目录不可用，请核对服务与登录态"
            elif not at:
                status, detail = "unknown", "等待机器人读取模型目录"
            else:
                detail = "内网网关转交 Qoder CN 云端。倍率来自目录，实际扣分和余额未知。"
        elif provider == "bge":
            selected = "bge-small-zh-v1.5:int8:" + REVISION + ":cls-v1"
            installed = facts.get("vectors")
            status = "ready" if installed else ("unavailable" if installed is False else "unknown")
            detail = "固定版本，本地编码。更换模型需要重建索引"
        elif provider == "speech":
            selected = MODEL_ID
            status = "unknown" if facts["speech"] else "disabled"
            detail = "独立语音服务，型号随部署更新"
        elif provider == "image":
            selected = IMAGE_MODEL
            status = "unknown" if facts.get("image") else "unconfigured"
            detail = "独立生图授权，型号随海报服务部署"
        if selected:
            configured.append(selected)
        rows = {}
        for raw in source if isinstance(source, list) else []:
            if rec := describe(raw):
                rows[rec["id"]] = rec
        for slug in configured:
            if slug and slug not in rows:
                rows[slug] = describe(dict(id=slug))
        if provider == "qwen" and selected in rows:
            rows[selected]["context_length"] = _positive(local.get("context_tokens", facts["context"]))
        probes = snapshot.get("model_probes", snapshot.bot + ":" + provider, {})
        for mid, validations in probes.items():
            if not model_id(mid) or not isinstance(validations, dict):
                continue
            if (
                mid not in rows
                and provider in ("deepseek", "qwen")
                and validations.get("manual")
                and validations.get("text")
            ):
                rows[mid] = describe({"id": mid})
            if mid not in rows:
                continue
            for field in ("text", "tools", "json", "vision"):
                if validations.get(field) is True:
                    rows[mid]["verified"].append(field)
                elif validations.get(field) is False:
                    rows[mid].setdefault("failed", []).append(field)
        if (
            provider == "gpt"
            and selected
            and source
            and not any(isinstance(m, dict) and m.get("id") == selected for m in source)
        ):
            rows.pop(selected, None)
            status, detail = "limited", "已选型号在最新目录中不存在，请手动选择可用型号"
        output[provider] = dict(
            id=provider,
            name=name,
            selected=selected,
            detail=detail,
            status=status,
            at=_positive(at, fractional=True),
            models=list(rows.values()),
        )
    return output
