"""Compatibility and authority for a model selection. Never parse user messages here."""

from __future__ import annotations

from dataclasses import asdict, replace

from packages.core.profile_errors import ProfileError
from packages.core.reasoning_policy import LEVELS

from . import catalog
from .routing import ModelPolicy, scope_kind
from .tasks import TASKS


READ_ONLY = {
    "model.probe": "请在提供方页手动检测",
    "sticker.classify": "兼容接口，当前收录使用表情描述一次完成识别",
    "tibo.announcement": "兼容入口，正式播报使用下方分阶段配置",
    "chat.tools": "工具选择由本轮对话模型完成",
    "chat.vision_query": "仅保留接口，当前没有业务调用",
    "relay.blind": "对照试验分别调用原服务，需保持可比性",
    "relay.probe": "探测使用待验证的本地服务",
    "hybrid.probe": "探测使用待验证的本地服务",
    "pixiv.review": "独立审核服务使用专用部署配置",
    "research.search": "联网适配器跟随检索服务的部署",
    "gmail.summary": "使用主人队列时由私人助手整理邮件，兼容模式按服务部署配置",
    "private.memory_item": "仅在原有单条记忆授权下使用指定服务",
}


def module_for(task):
    spec = TASKS.get(task) if isinstance(task, str) else None
    if not spec:
        return None
    if task.startswith("sticker."):
        return "stickers"
    if spec.scope == "private":
        return "agent"
    if spec.scope == "group":
        return "groups"
    if task.startswith("relay."):
        return "relay"
    return "system"


def edit_reason(spec):
    from .routing import PHASE

    if not spec.phase:
        return "专用服务，随部署维护"
    if spec.phase > PHASE:
        return "本阶段只读"
    return READ_ONLY.get(spec.id, "")


def modes(spec):
    if spec.id.startswith("relay."):
        return ("original", "wait")
    if spec.default.startswith("aux.") or "web" in spec.capabilities:
        return ("original", "stop")
    if spec.default.startswith("hybrid."):
        return ("original", "stop", "backup")
    if spec.id.startswith(("memory.", "tibo.", "private.goal", "private.research", "private.patrol")):
        return ("original", "wait", "stop", "backup")
    return ("original", "stop", "backup")


def available(snap, spec, scope, provider):
    if provider not in spec.providers:
        return "任务不支持该接口"
    info = snap.providers[provider]
    if info["status"] not in ("ready", "limited"):
        return info["detail"]
    if provider == "qoder_cn":
        if not all(snap.limits.get(k, 0) > 0 for k in ("daily", "hourly")):
            return "先在提供方页设置 Qoder CN 每日和每小时上限"
    if spec.id.startswith("relay."):
        if scope != "global":
            _, _, _, note = snap.legacy(spec, scope)
            if note:
                return note
        if provider == "gpt" and not snap.v2.get("gpt_enabled", True):
            return "搬运尚未启用 GPT"
    elif provider == "qwen":
        if spec.default.startswith("hybrid."):
            if scope_kind(scope) != "group" or not snap.group_ticket(scope[6:], spec.default.split(".")[1]):
                return "请在已单独授权该分流任务的群中配置"
        elif spec.default.startswith("aux.") and not snap.private_ticket(spec.default.split(".")[1]):
            return "当前未授予此项私人分流权限"
    if spec.default.startswith("aux.") and spec.default not in ("aux.file", "aux.memory"):
        if not snap.private_ticket(spec.default.split(".")[1]):
            return "未启用此项私人辅助"
    return ""


def catalog_model(snap, provider, ident):
    info = snap.providers[provider]
    return next((m for m in info["models"] if m["id"] == (ident or info["selected"])), None)


def capability_reason(snap, spec, provider, entry):
    if not entry:
        return "指定型号已下架或尚未验证"
    verified = set(entry.get("verified", ()))
    model = entry["id"]
    errors = set(entry.get("failed", ()))
    if errors.intersection(spec.capabilities):
        return "该型号最近的所需能力检测失败，请重新检测"
    if "web" in spec.capabilities and provider != "gpt" and spec.id != "research.search":
        return "需要模型服务的原生联网能力"
    if provider == "gpt":
        # The Responses transport provides the web and function interfaces.
        return "目录声明不支持图片" if "vision" in spec.capabilities and entry["vision"] is False else ""
    if provider == "qwen" and spec.id.startswith("relay.") and model != snap.providers["qwen"]["selected"]:
        return "搬运仅使用本地服务实际部署的型号"
    if "vision" in spec.capabilities:
        if entry["vision"] is False:
            return "目录声明不支持图片"
        deployed = (provider == "deepseek" and model == snap.facts["vision"] and snap.facts["visual"]) or (
            provider == "qwen"
            and model == snap.providers["qwen"]["selected"]
            and spec.id.startswith("relay.")
        )
        if not (entry["vision"] or "vision" in verified or deployed):
            return "请先验证图片理解能力"
    if "tools" in spec.capabilities and "tools" not in verified:
        if provider != "deepseek" or model not in (snap.facts["model"], snap.facts["vision"]):
            return "请先验证工具调用能力"
    if provider == "qoder_cn" and "json" in spec.capabilities and "json" not in verified:
        return "请先验证 JSON 回复能力"
    return ""


def invalid(snap, spec, scope, provider, model):
    problem = available(snap, spec, scope, provider)
    if problem:
        return problem
    return capability_reason(snap, spec, provider, catalog_model(snap, provider, model))


def choices(snap, spec, scope):
    for p in spec.providers:
        reason = available(snap, spec, scope, p)
        models = []
        for m in snap.providers[p]["models"]:
            msg = capability_reason(snap, spec, p, m)
            models.append(dict(id=m["id"], name=m["name"], usable=not msg, reason=msg))
        yield dict(provider=p, enabled=not reason, reason=reason, models=models)


def parse(spec, raw):
    if (
        not isinstance(raw, dict)
        or "provider" not in raw
        or set(raw) - ModelPolicy.__dataclass_fields__.keys()
    ):
        raise ProfileError("请检查模型策略字段。")
    p = ModelPolicy(**{"model": "", **raw})
    if not all(
        type(x) is str for x in (p.provider, p.model, p.effort, p.fallback, p.backup_provider, p.backup_model)
    ):
        raise ProfileError("提供方、型号和策略必须是文本。")
    if p.fallback not in modes(spec):
        raise ProfileError("此任务不支持该回退方式。")
    if p.fallback == "backup":
        if not p.backup_provider or (p.provider, p.model) == (p.backup_provider, p.backup_model):
            raise ProfileError("请指定与主模型不同的备用型号。")
        if p.backup_provider == "qwen":
            raise ProfileError("本地 Qwen 只能作为原授权分流的主模型。")
    elif p.backup_provider or p.backup_model:
        raise ProfileError("未选择备用策略时不能设置备用型号。")
    for provider, model in ((p.provider, p.model), (p.backup_provider, p.backup_model)):
        if (provider and provider not in spec.providers) or (model and not catalog.model_id(model)):
            raise ProfileError("提供方或型号无效。")
        if provider == "qoder_cn" and not model:
            raise ProfileError("请明确选择 Qoder CN 的型号。")
    if not p.provider:
        raise ProfileError("请选择提供方。")
    efforts = {"gpt": LEVELS, "deepseek": {"enabled", "disabled"}}
    if p.effort and p.effort not in efforts.get(p.provider, ()):
        raise ProfileError("当前模型不支持此推理档位。")
    cap = 180 if "qoder_cn" in (p.provider, p.backup_provider) else 300
    for field, lo, hi in [(p.seconds, 1, cap), (p.input_limit, 256, 1048576), (p.output_limit, 8, 16384)]:
        if field is not None and (type(field) is not int or not lo <= field <= hi):
            raise ProfileError("超时或 Token 预算无效。")
    if p.output_limit is not None and p.provider not in ("deepseek", "qwen"):
        raise ProfileError("当前服务无法限制最大输出。")
    return p


def concrete(snap, spec, scope, p):
    def model(provider, ident):
        if ident or not provider:
            return ident
        legacy = snap.legacy(spec, scope)[0]
        if provider == legacy.provider and legacy.model:
            return legacy.model
        return snap.providers.get(provider, {}).get("selected", "")

    return replace(
        p,
        model=model(p.provider, p.model),
        backup_model=model(p.backup_provider, p.backup_model),
        effort=p.effort or snap._effort(spec, scope, p.provider),
    )


def validate(snap, spec, scope, raw):
    if edit_reason(spec):
        raise ProfileError("此任务当前只读。", 403)
    if raw is None:
        return None
    p = parse(spec, raw)
    actual = concrete(snap, spec, scope, p)
    for provider, model in ((p.provider, actual.model), (p.backup_provider, actual.backup_model)):
        if provider:
            if error := invalid(snap, spec, scope, provider, model):
                raise ProfileError(error, 409)
            context = catalog_model(snap, provider, model)["context_length"]
            if context and p.input_limit and p.input_limit + (p.output_limit or 0) > context:
                raise ProfileError("输入输出预算超过所选型号的上下文。")
    if p.fallback == "backup" and (p.provider, actual.model) == (p.backup_provider, actual.backup_model):
        raise ProfileError("主备最终解析为相同型号，无法形成回退。")
    return asdict(p)
