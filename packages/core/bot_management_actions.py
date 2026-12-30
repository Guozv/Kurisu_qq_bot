"""Typed operations shared by the QQ assistant and the button-based admin console."""

from __future__ import annotations

from contextlib import closing

from packages.platform import usage

from . import bot_management as ledger, reasoning_policy as tier
from .admin_catalog import INDEX, render
from .admin_management import FEATURES, ManagementStore
from .admin_workspace import OPERATIONS, execute, validate_operation, workspace
from .profile_memory import ProfileError

# Operations with an independent authorization protocol must not be delegated
# as synthesized commands. Give the owner the entry to the existing protocol.
GUIDED = {
    "sticker.upload": "请到表情库上传指定的原图。",
    "hustrun.登录": "请本人使用校园跑个人管理入口。",
    "hustrun.invite": "请本人在校园跑账户中生成一次性邀请。",
    "hustrun.revoke": "请本人在校园跑账户中核对用户后撤销。",
    "web.bind": "请到模型与私聊页面关联网页会话。",
    "web.result": "请到个人助手中核对该会话的私密结果。",
}
# Only these owner-private catalog operations can be dispatched through the old
# queue. Group actions always use the explicitly scoped service adapters below.
QUEUED = {
    "status",
    "ping",
    "gpt.status",
    "gpt.models",
    "gpt.group.list",
    "autoreply.status",
    "profiles.status",
    "link.auto.status",
    "cs.状态",
    "cs.订阅群",
    "cs.大赛",
    "cs.top20",
    "cs.refresh",
    "hltv.新闻",
    "hltv.排名",
    "hltv.选手",
    "steam.price",
    "steam.deals",
    "steam.new",
    "image.search",
    "aidaily.status",
    "aidaily.brief",
    "aidaily.detail",
    "tibo.状态",
    "tibo.最近",
    "tibo.检查",
    "tibo.补发今天",
    "web.status",
    "web.on",
    "web.off",
    "web.new",
    "blacklist.list",
    "sticker.list",
    "sticker.collection",
    "gptlang.status",
    "gptlang.backend",
    "hustrun.users",
    "hustrun.状态",
    "hustrun.日志",
}
LABELS = {
    "ui.group.autoreply": "自动接话",
    "ui.group.stickers": "表情配图",
    "ui.group.url_auto_summary": "链接自动概括",
    "ui.group.profiles": "群友画像",
    "ui.group.learning": "自动学习",
    "ui.group.backend": "群聊后端",
    "ui.group.hybrid": "Qwen 分流",
    "ui.model.backend": "聊天后端",
    "ui.model.select": "GPT 模型",
    "ui.group.access": "群授权",
    "ui.group.reset": "清空整群聊天记忆、动态画像和图片缓存，保留人工底稿",
    "ui.private.reset": "清空主人私聊记忆",
    "ui.group.clear_profiles": "删除本群全部人工及动态画像",
    "ui.group.subscription": "推送订阅",
    "ui.cs.subscribe": "赛事订阅",
    "ui.cs.defaults": "默认赛事群",
    "ui.group.backfill": "补发本群 Tibo 公告",
    "ui.member.setting": "成员设置",
    "ui.task.create": "创建下载并发送文件",
    "ui.task.cancel": "取消下载",
    "ui.task.resend": "重发下载结果",
    "ui.sticker.delete": "删除表情",
    "ui.sticker.send": "发送表情",
    "ui.hybrid.resume": "恢复分流",
    "ui.hybrid.check": "测试分流",
    "ui.hybrid.enabled": "全局分流",
    "bot.tier": "推理档位",
    "bot.delivery": "补发未送达通知",
    "feature": "全局功能",
}
DIRECT = {
    "ui.group.autoreply",
    "ui.group.stickers",
    "ui.group.url_auto_summary",
    "ui.group.backend",
    "ui.group.profiles",
    "ui.model.backend",
    "bot.tier",
}
NAME = {
    "low": "低",
    "normal": "标准",
    "high": "高",
    "restrained": "克制",
    "active": "积极",
    "medium": "中",
    "xhigh": "极高",
    "max": "最高",
    "gpt": "GPT",
    "deepseek": "DeepSeek",
    "default": "继承默认",
    "smart": "智能",
    "original": "原有",
    "fixed": "固定",
    "hybrid": "混合",
    "top20": "HLTV Top 20",
    "reset_admin": "重置权限",
    "profile_learning": "画像学习",
    "blacklist": "本群黑名单",
}
FIELD = {
    "enabled": "开关",
    "level": "频率",
    "check_interval": "判断间隔（秒）",
    "cooldown": "冷却（秒）",
    "include_share_cards": "分享卡片",
    "blocked_domains": "屏蔽域名",
    "backend": "模型",
    "mode": "模式",
    "judge": "接话判断",
    "sticker": "表情选择",
    "url": "链接摘要",
    "memory": "群聊压缩",
    "history": "历史画像",
    "learning": "画像学习",
    "fixed": "固定档",
    "kind": "类型",
    "source": "对象",
    "provider": "服务",
    "task": "任务",
    "sticker_id": "表情编号",
    "service": "服务",
    "model": "模型",
    "notice": "通知",
    "scope": "范围",
    "feature": "功能",
}


def search_admin_actions(app, query=""):
    """A coverage inventory, not a permission grant. Include aliases from installed plugins."""
    items = {}
    for key in OPERATIONS:
        items[key] = LABELS.get(key, "网页操作 " + key[3:])
    for key, entry in INDEX.items():
        items[key] = entry["label"] + (" · " + GUIDED[key] if key in GUIDED else "")
    items.update({"feature." + k: v for k, v in FEATURES.items()})
    items.update(
        {"command." + key: label for plugin in app.plugins for key, label in plugin.commands.items()}
    )
    items.update(
        {
            "command." + k: v
            for k, v in {
                "group": "群授权与权限",
                "feature": "功能开关",
                "help": "命令帮助",
                "status": "运行状态",
                "reset": "重置记忆",
                "memory": "记忆管理",
                "ping": "连通测试",
                "bot": "自然语言管理",
            }.items()
        }
    )
    return {k: v for k, v in items.items() if not query or query.casefold() in (k + v).casefold()}


def coverage(app):
    """Every registered operation has a concrete entry or a pre-existing specialised flow."""
    result = {}
    for key, title in search_admin_actions(app).items():
        if key in LABELS or key.startswith("feature."):
            result[key] = ("structured", title)
        elif key in QUEUED:
            result[key] = ("queue", title)
        elif key.startswith("command."):
            result[key] = ("plugin", title)
        else:
            result[key] = ("guide", GUIDED.get(key, "打开管理页中对应的专用面板，核对所选对象后操作。"))
    return result


def name(v):
    if type(v) is bool:
        return "开启" if v else "关闭"
    if isinstance(v, list):
        return "、".join(map(str, v)) or "无"
    return NAME.get(str(v), str(v))


def summarize(data):
    return "，".join(FIELD.get(k, k) + " " + name(v) for k, v in data.items())


def change(action, **values):
    return {"action": action, "params": values}


def current(app, step):
    """A snapshot of the settings touched by this operation, excluding unrelated activity."""
    store = workspace(app)
    action, p = step["action"], step["params"]
    gid = int(p.get("group", 0))
    if gid:
        store.require_group(gid, known=action == "ui.group.access")
    if action in ("ui.group.autoreply", "ui.group.url_auto_summary"):
        cfg = (store.auto if action == "ui.group.autoreply" else store.url_auto).config(gid)
        return {"changes": {k: cfg[k] for k in p["changes"]}}
    if action == "ui.group.hybrid":
        config = store.hybrid.group(gid)
        return dict(config["tasks"], mode=config["mode"], revision=config["revision"])
    if action == "ui.group.stickers":
        return app.db.get_state("sticker_auto_policy", f"{store.bot}:group:{gid}", {})
    if action == "ui.group.profiles":
        return {"enabled": store.profiles.get_group(gid)["enabled"]}
    if action == "ui.group.learning":
        with closing(app.db.connect()) as c:
            return {"enabled": store.profiles.memory._doc(c, gid, 0)["learning"]}
    if action == "ui.group.backend":
        return {"backend": store.backends.group_override(gid) or "default"}
    if action == "ui.model.backend":
        return {
            "backend": (store.backends.private_override() or "default")
            if p["scope"] == "private"
            else store.backends.default()
        }
    if action == "bot.tier":
        return app.db.get_state(
            tier.NS, tier.key_for(store.bot, "group" if gid else "private", gid or app.settings.owner_qq), {}
        )
    if action == "ui.group.access":
        return {
            "enabled": gid in store.allowed(),
            "present": any(i["id"] == str(gid) for i in store.cache("groups")["items"]),
        }
    if action == "feature":
        return {"enabled": store.flags()[p["feature"]]}
    if action == "ui.member.setting":
        target = str(p["user"])
        m = next((r for r in store.members(gid, target)["items"] if r["id"] == target), None)
        if not m:
            raise ProfileError("没有找到该成员。")
        return {
            "enabled": m[
                {"reset_admin": "reset_admin", "profile_learning": "learning", "blacklist": "blocked_here"}[
                    p["setting"]
                ]
            ],
            "name": m["name"],
        }
    if action in ("ui.group.subscription", "ui.cs.defaults", "ui.cs.subscribe", "ui.group.backfill"):
        return store.subscriptions(gid)
    if action in ("ui.group.reset", "ui.group.clear_profiles"):
        with closing(app.db.connect()) as c:
            revisions = [
                list(row)
                for row in c.execute(
                    "SELECT uid,json_extract(value,'$.revision') FROM profile_documents WHERE bot=? AND gid=? ORDER BY uid",
                    (store.bot, gid),
                )
            ]
            return {
                "profiles": ledger.digest(revisions),
                "reset": app.db.get_state("group_context_reset", f"{store.bot}:group:{gid}", {}),
            }
    if action in ("ui.sticker.delete", "ui.sticker.send"):
        with closing(app.db.connect()) as c:
            row = c.execute(
                "SELECT scope,digest FROM sticker_assets WHERE id=?", (int(p["sticker"]),)
            ).fetchone()
        expected = f"{store.bot}:group:{gid}" if gid else f"{store.bot}:private:{app.settings.owner_qq}"
        if not row or row["scope"] != expected:
            raise ProfileError("当前范围没有该表情。共享表情请到共享表情库管理。")
        return {"scope": expected, "digest": row["digest"]}
    if action in ("ui.task.resend", "ui.task.cancel"):
        from .admin_workspace import task_scope

        job = getattr(app, p["provider"]).get(int(p["task"]), task_scope(app, store, gid))
        if not job:
            raise ProfileError("当前范围没有这项任务。")
        return {k: job[k] for k in ("state", "delivery_status", "delivery_key")}
    if action == "bot.delivery":
        return _notice(app, p["notice"])
    return store.flags()


def snapshot(app, steps):
    # An autonomous preview can also arrive through the legacy confirmation
    # handler after a mode change. The original authorization must still hold.
    if any("agent_revision" in item for item in steps):
        from .agent_mode import autonomous_revision

        revision = autonomous_revision(app.settings, app.db)
        if revision is None or any(item.get("agent_revision") != revision for item in steps):
            raise ProfileError("自主模式授权已变化，请重新预览。")
    store = workspace(app)
    groups = {r["id"]: r["name"] for r in store.groups()["items"]}
    return ledger.digest(
        [
            ledger.epoch(app),
            store.flags(),
            [[item, groups.get(str(item["params"].get("group"))), current(app, item)] for item in steps],
        ]
    )


def safe_direct(step):
    a, p = step["action"], step["params"]
    if a not in DIRECT or p.get("scope") == "global" or "blocked_domains" in p.get("changes", {}):
        return False
    # A backend switch or enabling an external reader may expand data exposure.
    if a in ("ui.group.backend", "ui.model.backend"):
        return False
    return not (
        a in ("ui.group.profiles", "ui.group.url_auto_summary")
        and (
            p.get("enabled")
            or p.get("changes", {}).get("enabled")
            or p.get("changes", {}).get("include_share_cards")
        )
    )


def describe(app, step):
    a, p = step["action"], step["params"]
    gid = int(p.get("group", 0))
    group = (
        next((r["name"] for r in workspace(app).groups()["items"] if r["id"] == str(gid)), "") if gid else ""
    )
    label = LABELS.get(a) or INDEX[a]["label"]
    if p.get("service"):
        label += " " + name(p["service"])
    if p.get("setting"):
        label += " " + name(p["setting"]) + " · 成员 " + str(p["user"])
    if p.get("feature"):
        label += " " + FEATURES[p["feature"]]
    if a == "ui.group.access" and not p["enabled"]:
        label += "（同步清理本群配置、画像、记忆和待发通知）"
    if a == "ui.group.hybrid":
        label += "（启用后会将所选任务的脱敏文字发往已配置的外部模型）"
    if a == "bot.delivery":
        label += "（请先核实 QQ 确实未收到）"
    arg = p.get("changes", p)
    details = {
        k: v
        for k, v in arg.items()
        if k not in ("group", "user", "feature", "setting", "service") and v != ""
    }
    subject = f"{group[:50]}（{gid}）" if gid else "主人私聊" if p.get("scope") == "private" else "机器人"
    before = ""
    if a in DIRECT:
        value = current(app, step)
        before = summarize(value.get("changes", value)) or "继承默认"
    text = summarize(details)
    return subject + " · " + label + (" · " + before + " → " if before else " · " if text else "") + text


def inverse(app, step):
    a, p = step["action"], step["params"]
    if a not in DIRECT:
        return None
    old = current(app, step)
    if a == "bot.tier":
        return change(a, group=p.get("group", 0), changes=old)
    if a == "ui.group.stickers" and not old:
        return change("bot.inherit_stickers", group=p["group"])
    return change(a, **{**p, **old})


def _notice(app, ident):
    from .stability import dashboard

    row = next(
        (r for r in dashboard(app.settings, app.db, 168)["outbox"]["issues"] if r["id"] == ident), None
    )
    if not row:
        raise ProfileError("该通知已过期、已处理或不可补发。")
    return row


def _retry_notice(app, ident):
    from . import personal_delivery

    with app.db.transaction() as c:
        row = c.execute(
            "SELECT * FROM outbox WHERE id=? AND status IN ('failed','uncertain')", (ident,)
        ).fetchone()
        if (
            not row
            or not personal_delivery.lookup(c, app.settings, row)
            or c.execute(
                "SELECT 1 FROM outbox WHERE body=? AND dedupe_key LIKE 'personal:%:fallback' "
                "AND status IN ('pending','sending','sent','uncertain') AND id<>?",
                (row["body"], ident),
            ).fetchone()
        ):
            raise ProfileError("这项投递已改变，请重新核对。")
        c.execute(
            "UPDATE outbox SET status='pending',attempts=0,next_attempt=0,last_error=NULL WHERE id=?",
            (ident,),
        )
    return "通知已重新排队，等待 QQ 投递回执。"


async def execute_admin_action(app, item, identifier, *, reverting=False):
    """Consume a validated, locally constructed capability. No free-form command dispatcher."""
    action = item["action"]
    # Queued actions are counted once at execution in admin_management.process.
    if action in LABELS or action == "bot.inherit_stickers":
        with usage.measure(app.db, "admin", action):
            return await _execute(app, item, identifier, reverting)
    return await _execute(app, item, identifier, reverting)


async def _execute(app, item, identifier, reverting):
    a, p = item["action"], item["params"]
    if a == "bot.inherit_stickers" and reverting:
        with app.db.transaction() as c:
            c.execute(
                "DELETE FROM state WHERE namespace='sticker_auto_policy' AND key=?",
                (f"{app.settings.bot_qq}:group:{p['group']}",),
            )
        return "已恢复默认配图设置。"
    if a == "bot.tier":
        gid = int(p.get("group", 0))
        key = tier.key_for(app.settings.bot_qq, "group" if gid else "private", gid or app.settings.owner_qq)
        if not reverting and not all(tier.check(k, v) for k, v in p["changes"].items()):
            raise ProfileError("推理档位无效。")
        if not p["changes"]:
            with app.db.transaction() as c:
                c.execute("DELETE FROM state WHERE namespace=? AND key=?", (tier.NS, key))
        else:
            app.db.set_state(
                tier.NS, key, p["changes"] if reverting else {**current(app, item), **p["changes"]}
            )
        if not reverting and any(current(app, item).get(k) != v for k, v in p["changes"].items()):
            raise ProfileError("推理档位保存失败。")
        return "已更新推理档位。"
    if a == "bot.delivery":
        return _retry_notice(app, p["notice"])
    if a == "feature":
        app.set_feature(p["feature"], p["enabled"])
        if current(app, item)["enabled"] != p["enabled"]:
            raise ProfileError("全局开关状态已变化。")
        return "已更新全局开关。"
    if a in QUEUED:
        render(a, p)
        key = "assistant-" + identifier
        ManagementStore(app.settings, app.db).submit(key, a, p, confirmed=True)
        return f"已排队，回复「管理结果 {key}」查看进度。"
    if a not in LABELS or a not in OPERATIONS:
        raise ProfileError("请通过对应的专用页面执行此操作。")
    validate_operation(a, p, True)
    response = await execute(app, a, p, "qq-" + identifier)
    if response.get("outcome") == "uncertain":
        raise RuntimeError("uncertain")
    if response.get("outcome") == "failed":
        raise ProfileError("操作未通过，请在管理页检查。")
    if a in DIRECT:
        new = current(app, item)
        if not all(new.get(k) == v for k, v in p.items() if k not in ("group", "scope")):
            raise ProfileError("当前配置与请求不一致，请刷新后核对。")
    return response["message"]
