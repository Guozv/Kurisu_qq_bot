"""One consistent view of model selection, separate from business authorization."""

from __future__ import annotations

from dataclasses import dataclass, asdict, replace
import hashlib
import json
import time

from packages.core import reasoning_policy as tiers
from packages.core import relay_v2
from packages.core.model_center import catalog
from packages.core.profile_errors import ProfileError

PHASE = 5


@dataclass(frozen=True)
class ModelPolicy:
    provider: str
    model: str
    effort: str = ""
    fallback: str = "original"
    backup_provider: str = ""
    backup_model: str = ""
    seconds: int | None = None
    input_limit: int | None = None
    output_limit: int | None = None


@dataclass(frozen=True)
class ResolvedRoute:
    task: str
    scope: str
    policy: ModelPolicy
    origin: str
    override: bool
    revision: int
    status: str
    reason: str
    managed: bool = False


def packed(payload):
    return json.dumps(payload, sort_keys=True, ensure_ascii=False, separators=(",", ":"))


def _unpack(value, default=None):
    try:
        return json.loads(value)
    except (TypeError, ValueError, RecursionError):
        return default


def _safe_name(value, fallback):
    return value.strip()[:80] if isinstance(value, str) and value.strip() else fallback


class Snapshot:
    """Loaded from a single read snapshot. No remote calls and no per-row database reads."""

    def __init__(self, c, s, *, now=None):
        self.bot = str(s.bot_qq)
        self.owner = f"{self.bot}:{s.owner_qq}"
        self.private = f"{self.bot}:private:{s.owner_qq}"
        self.now = time.time() if now is None else now
        self.rows = {
            (ns, k): _unpack(v)
            for ns, k, v in c.execute(
                """SELECT namespace,key,value FROM state
            WHERE namespace IN ('access','chat_backend','gpt_reasoning','gpt_tiering','gptlang',
            'hybrid','private_agent_policy','agent_autonomous','personal_execution','chat_controls',
            'agent_limits','model_probes','model_catalog','model_limits','features','relay')
            OR (namespace='admin_workspace' AND key IN (?,?))""",
                (self.bot + ":models", self.bot + ":groups"),
            )
        }
        self.facts = catalog.role_facts(s)
        saved = self.get(catalog.NS, self.bot, {})
        for k in (*self.facts.keys(), "vectors", "image"):
            if k in saved:
                self.facts[k] = saved[k]
        self.groups = {
            str(g)
            for g in self.get("access", "groups", list(s.group_ids))
            if type(g) is int and 0 < g < 2**63
        }
        self.relay = self.get("relay", self.owner, {})
        self.v2 = relay_v2.normalize_v2_config(self.relay.get("v2"))
        self.sources = self.relay.get("sources", {})
        self.rules = self.relay.get("rules", {})
        self.base_chat = self.get("chat_backend", "default", self.facts["backend"])
        if self.base_chat not in ("gpt", "deepseek"):
            self.base_chat = self.facts["backend"]
        self.hybrid = self.facts["hybrid"] and self.get("hybrid", self.bot, {}).get("enabled", True)
        self.private_policy = self.get("private_agent_policy", self.private, {})
        self.autonomous = self.get("agent_autonomous", self.private, {}).get("enabled", False)
        self.providers = catalog.providers(self)
        self.limits = self.get("model_limits", self.bot, {})
        self.routes = {
            (scope, task): _unpack(raw, {})
            for scope, task, raw in c.execute(
                "SELECT scope,task,config FROM model_routes WHERE bot=?", (s.bot_qq,)
            )
        }
        self.revision = c.execute(
            "SELECT coalesce(max(revision),0) FROM model_changes WHERE bot=?", (s.bot_qq,)
        ).fetchone()[0]

    def get(self, ns, k, default=None):
        value = self.rows.get((ns, str(k)))
        if value is None or (isinstance(default, (dict, list)) and not isinstance(value, type(default))):
            return default
        return value

    def scopes(self):
        groups = self.get("admin_workspace", self.bot + ":groups", {}).get("items", [])
        names = {str(x.get("id")): x.get("name") for x in groups if isinstance(x, dict)}
        result = {
            "global": {"id": "global", "name": "全局默认", "kind": "global"},
            "private": {"id": "private", "name": "主人私聊", "kind": "private"},
        }
        for kind, values in (("group", self.groups), ("source", self.sources), ("rule", self.rules)):
            for key in sorted(values):
                if kind == "rule":
                    name = _safe_name(self.rules[key].get("name"), "搬运规则 " + key)
                else:
                    name = _safe_name(names.get(key), "群 " + key)
                ident = f"{kind}:{key}"
                result[ident] = {"id": ident, "name": name, "kind": kind}
        return result

    def revision_token(self):
        """Ignore traffic and poll timestamps while detecting edits from legacy entry points."""
        config = {
            ns + ":" + key: v
            for (ns, key), v in self.rows.items()
            if ns not in ("admin_workspace", "model_catalog", "relay") and not key.endswith(":runtime")
        }
        config["relay"] = (
            self.relay.get("revision"),
            [(k, row.get("rev"), row.get("text_rev")) for k, row in sorted(self.sources.items())],
            [(k, row.get("rev")) for k, row in sorted(self.rules.items())],
            self.v2.get("config_version"),
            self.v2["gpt_daily_limit"],
            self.v2["gpt_hourly_limit"],
        )
        config["models"] = {
            k: (d["selected"], sorted(m["id"] for m in d["models"])) for k, d in self.providers.items()
        }
        return hashlib.sha256(packed([self.bot, self.revision, self.facts, config]).encode()).hexdigest()

    def _chat(self, scope):
        local = self.get("chat_backend", scope)
        return local if local in ("deepseek", "gpt") else self.base_chat

    def _effort(self, spec, scope, provider):
        effort = spec.effort
        if provider != "gpt":
            return effort if provider == "deepseek" and effort in ("enabled", "disabled") else ""
        if effort == "relay":
            return self.v2["gpt_reasoning_effort"]
        if effort not in ("direct", "automatic", "deep"):
            return effort if effort in tiers.LEVELS else "provider_default"
        global_policy = self.get(tiers.NS, self.bot, {})
        key = self.private if scope == "private" else f"{self.bot}:{scope}"
        local = self.get(tiers.NS, key, {})
        values = {**tiers.DEFAULTS, **global_policy, **local}
        if effort == "deep":
            return values["deep"]
        if values["mode"] == "original" or not (global_policy or local):
            return self.get("gpt_reasoning", self.bot, {}).get(effort, self.facts["effort"])
        if values["mode"] == "fixed":
            return values["fixed"]
        return values["automatic"] if effort == "automatic" else "smart"

    def group_ticket(self, gid, task):
        cfg = self.get("hybrid", self.bot + ":group:" + gid, {})
        return bool(
            self.hybrid
            and gid in self.groups
            and cfg.get("mode") == "hybrid"
            and cfg.get("tasks", {}).get(task) is True
        )

    def private_ticket(self, task):
        f = self.private_policy
        return bool(
            self.hybrid
            and f.get("private_qwen")
            and f.get("qwen_" + task, True)
            and self.get("features", "personal_agent", True)
            and (task != "file" or f.get("documents", True))
            and (task != "memory" or f.get("memory", True) and f.get("learning", True))
        )

    def legacy(self, spec, scope):
        """Map the existing backend, task toggles and per-source preferences without changing them."""
        default = spec.default
        origin, local = "任务默认", False
        note = ""
        if spec.scope == "private":
            scope = "private"
        kind, _, target = scope.partition(":")
        chat = self._chat(scope)
        key = default
        if key in ("chat", "chat_vision", "private"):
            if self.autonomous and spec.id == "private.agent":
                key, origin = "gpt", "主人自主助手"
            else:
                key = chat if chat == "gpt" or default != "chat_vision" else "vision"
                local = self.get("chat_backend", scope) in ("deepseek", "gpt")
                origin = (
                    "群独立设置" if local and kind == "group" else "私聊独立设置" if local else "全局对话后端"
                )
        elif key == "gptlang":
            key = self.get("gptlang", "backend", "deepseek")
            origin = "龙语默认后端"
        elif key == "gpt_or_deepseek":
            key = "gpt" if self.providers["gpt"]["status"] in ("ready", "limited") else "deepseek"
        elif key.startswith("hybrid."):
            sub = key.split(".")[1]
            if kind == "group" and self.group_ticket(target, sub):
                key, origin, local = "qwen", "本群分流", True
            elif sub == "judge":
                key = chat
                local = self.get("chat_backend", scope) in ("deepseek", "gpt")
                origin = "群独立设置" if local else "跟随对话后端"
            else:
                key, origin = ("summary" if sub in ("url", "memory") else "deepseek"), "原任务路径"
        elif key.startswith("aux."):
            sub = key.split(".")[1]
            if sub != "file" and self.private_ticket(sub):
                key, origin = "qwen", "私人辅助授权"
            elif sub in ("memory", "file"):
                key = "deepseek"
            else:
                key, note = "qwen", "未启用此项私人辅助"
        elif key == "relay.intake":
            key = relay_v2.effective_intake_model(self.v2, target)
            local = kind == "source" and target in self.v2["source_intake_models"]
            origin = "来源独立设置" if local else "搬运初评默认"
        elif key == "relay.outbound":
            rule = self.rules.get(target, {}) if kind == "rule" else {}
            key = relay_v2.effective_outbound_model(rule, self.v2)
            local = bool(rule and (rule.get("model") or rule.get("outbound_model")))
            origin = "规则独立设置" if local else "搬运复评默认"
        elif key == "relay.blind":
            key = self.relay.get("blind", {}).get("model") or "qwen"
            origin = "盲测选定结果"
        if key in ("paused", "local"):
            note = "当前流程已暂停" if key == "paused" else "此规则沿用初评，无需复评"
            key = ""
        if kind == "source":
            source = self.sources.get(target, {})
            if not source.get("models") or not source.get("enabled"):
                note = "来源未启用或未授权模型处理"
        if kind == "rule" and not self.rules.get(target, {}).get("enabled"):
            note = "规则未启用"
        if spec.id.startswith("private.") and not self.get("features", "personal_agent", True):
            note = "个人助手未启用"
        if spec.id == "private.agent" and not self.autonomous:
            note = "未启用自主助手"
        if spec.id in ("private.chat", "private.vision") and self.autonomous:
            note = "当前私聊由自主助手处理"
        if spec.id == "sticker.classify":
            note = "兼容入口，日常收录由表情描述完成"
        if spec.id == "model.probe":
            note = "请在提供方页手动检测"
            key = ""
        if spec.id == "chat.vision_query":
            note = "当前未接入业务，仅保留接口"
        if spec.role == "pixiv":
            note = "由独立下载服务管理"
        provider = "deepseek" if key in ("vision", "summary", "pixiv") else key
        model = self.providers.get(provider, {}).get("selected", "")
        if key == "summary":
            model = self.facts["summary"] or model
        if key == "vision":
            model = self.facts["vision"] or model
        if key == "pixiv":
            model = self.facts["pixiv"] or self.facts["vision"] or model
        return ModelPolicy(provider, model, self._effort(spec, scope, provider)), origin, local, note

    def resolve(self, spec, scope):
        policy, origin, override, note = self.legacy(spec, scope)
        from .policy import concrete, invalid

        if spec.scope == "private":
            scope = "private"
        if spec.id == "chat.tools":
            from .tasks import TASKS

            return replace(self.resolve(TASKS["chat.direct"], scope), task=spec.id, origin="跟随本轮对话模型")
        raw = self.routes.get((scope, spec.id))
        if raw is not None:
            origin = "模型中心默认" if scope == "global" else "模型中心独立设置"
            override = True
        elif not override or scope == "global":
            raw = self.routes.get(("global", spec.id))
            if raw is not None:
                origin = "模型中心默认"
        if raw is not None:
            policy = concrete(self, spec, scope, ModelPolicy(**raw))
            note = note or invalid(self, spec, scope, policy.provider, policy.model)
            if policy.backup_provider and not note:
                note = invalid(self, spec, scope, policy.backup_provider, policy.backup_model)
                if note:
                    note = "备用不可用 · " + note
        status = self.providers.get(policy.provider, {}).get("status", "unknown")
        if note:
            status = (
                ("limited" if note.startswith("备用不可用") else "unavailable")
                if raw is not None
                else "disabled"
            )
        return ResolvedRoute(
            spec.id, scope, policy, origin, override, self.revision, status, note, raw is not None
        )


def scope_kind(scope):
    return scope.partition(":")[0]


def compatible(spec, scope):
    return scope == "global" or spec.scope == scope_kind(scope)


def limits(snapshot):
    cfg = snapshot.get("agent_limits", snapshot.owner, {})
    v2 = snapshot.v2
    from packages.core.qwen_slots import effective_limit

    concurrency = effective_limit(
        snapshot.get("chat_controls", snapshot.bot, {}), snapshot.facts["concurrency"]
    )

    def field(key, name, value, unit, detail, href):
        return dict(id=key, name=name, value=value, unit=unit, detail=detail, href=href)

    return [
        field(
            "agent_daily", "后台 GPT 每日上限", cfg.get("limit", 0), "次", "0 表示不限制", "/system/analytics"
        ),
        field(
            "agent_warn",
            "后台 GPT 每日提醒",
            cfg.get("warn", 40),
            "次",
            "按北京时间统计",
            "/system/analytics",
        ),
        field(
            "relay_daily", "搬运 GPT 每日上限", v2["gpt_daily_limit"], "次", "0 表示禁止调用", "/relay/models"
        ),
        field(
            "relay_hourly",
            "搬运 GPT 每小时上限",
            v2["gpt_hourly_limit"],
            "次",
            "按北京时间整点重置",
            "/relay/models",
        ),
        field(
            "local_context",
            "Qwen 上下文",
            min(
                snapshot.facts["context"],
                snapshot.get("chat_controls", snapshot.bot, {}).get("context", 8192),
            ),
            "tokens",
            "运行上限受模型服务器限制",
            "/system/models/hybrid",
        ),
        field("local_slots", "Qwen 服务并发", concurrency, "路", "不超过部署上限", "/system/models/hybrid"),
        field(
            "qoder_daily",
            "Qoder CN 每日上限",
            snapshot.limits.get("daily"),
            "次",
            "使用前先设置上限",
            "/system/models/providers",
        ),
        field(
            "qoder_hourly",
            "Qoder CN 每小时上限",
            snapshot.limits.get("hourly"),
            "次",
            "使用前先设置上限",
            "/system/models/providers",
        ),
    ]


def dashboard(settings, db, scope="global", days=7):
    from contextlib import closing
    from . import changes, policy
    from .tasks import TASKS

    if days not in (1, 7, 30):
        raise ProfileError("请选择今天、7 天或 30 天。")
    with closing(db.connect()) as c:
        c.execute("BEGIN")
        snapshot = Snapshot(c, settings)
        history = changes.history(c, snapshot)
        from . import meter

        scopes = snapshot.scopes()
        if scope not in scopes:
            raise ProfileError("当前范围不存在或已撤销授权。", 403)
        totals = meter.usage(c, settings.bot_qq, scope, days, allowed_scopes=scopes)
    rows = []
    for spec in TASKS.values():
        if not compatible(spec, scope):
            continue
        route = snapshot.resolve(spec, scope)
        item = asdict(spec)
        if scope == "global" and spec.scope in ("group", "source", "rule"):
            overrides = sum(snapshot.resolve(spec, k).override for k in scopes if scope_kind(k) == spec.scope)
        else:
            overrides = 0
        explicit = (scope, spec.id) in snapshot.routes
        draft = asdict(route.policy)
        if not explicit:
            draft.update(effort="", model=route.policy.model if route.policy.provider == "qoder_cn" else "")
        else:
            draft = snapshot.routes[(scope, spec.id)]
        readonly = policy.edit_reason(spec)
        item["fallback"] = {"stop": "停止本次任务", "wait": "等待重试", "backup": "指定备用模型"}.get(
            route.policy.fallback, spec.fallback
        )
        rows.append(
            dict(
                item,
                **{k: v for k, v in asdict(route.policy).items() if k != "fallback"},
                overrides=overrides,
                override=route.override,
                origin=route.origin,
                reason=route.reason,
                status=route.status,
                editable=not readonly,
                read_only_reason=readonly,
                writable_module=policy.module_for(spec.id),
                explicit=explicit,
                options=list(policy.choices(snapshot, spec, scope)) if not readonly else [],
                fallback_modes=policy.modes(spec),
                policy=draft,
                usage=totals.get(spec.id),
            )
        )
    return dict(
        phase=PHASE,
        history=history,
        revision=snapshot.revision_token(),
        scope=scope,
        scopes=list(scopes.values()),
        days=days,
        providers=list(snapshot.providers.values()),
        tasks=rows,
        limits=limits(snapshot),
    )
