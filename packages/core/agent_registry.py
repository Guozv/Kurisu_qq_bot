"""Per-request capability discovery. A catalog entry never grants permission."""

from __future__ import annotations

import asyncio
import json
import logging
import re
from contextlib import closing
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from functools import cached_property

from jsonschema import Draft202012Validator

from packages.platform import usage

from . import agent_metrics, agent_mode
from .agent_store import Stale
from .personal_hub import denied
from .private_hybrid import clean, owner

log = logging.getLogger(__name__)


@dataclass(frozen=True)
class Tool:
    category: str
    name: str
    description: str
    properties: dict
    required: list
    handler: Callable[..., Awaitable[dict]]
    common: bool = False
    write: bool = False
    public: bool = False
    parallel: bool = False
    timeout: int = 60

    @cached_property
    def schema(self):
        return dict(
            type="object", properties=self.properties, required=self.required, additionalProperties=False
        )

    @cached_property
    def validator(self):
        return Draft202012Validator(self.schema)

    def spec(self):
        return {
            "type": "function",
            "function": dict(
                name=self.name, description=self.description, parameters=self.schema, strict=False
            ),
        }


def tools():
    from packages.agent import acceptance, work
    from . import agent_actions, agent_sources, agent_web, private_images

    return [
        *agent_sources.TOOLS,
        *agent_actions.TOOLS,
        *agent_web.TOOLS,
        *private_images.TOOLS,
        *work.TOOLS,
        acceptance.TOOL,
    ]


def error(message):
    return {"ok": False, "error": message}


def _invalid_json(value):
    raise ValueError("nonfinite number")


def _unique(pairs):
    if len({k for k, _ in pairs}) != len(pairs):
        raise ValueError("duplicate key")
    return dict(pairs)


def parse(raw):
    if not isinstance(raw, str) or len(raw) > 24000:
        raise ValueError("invalid arguments")
    return json.loads(raw, parse_constant=_invalid_json, object_pairs_hook=_unique)


def _claim(turn):
    # One durable command per incoming message. Keep no arguments or result data.
    # The domain ledger owns the receipt. An interrupted write is never retried.
    with turn.app.db.transaction() as c:
        return (
            c.execute(
                "INSERT OR IGNORE INTO agent_action_claims VALUES(?,?,?,?)",
                (turn.req.bot_id, turn.req.user_id, turn.mid, time.time()),
            ).rowcount
            == 1
        )


def _release(turn):
    with turn.app.db.transaction() as c:
        c.execute(
            "DELETE FROM agent_action_claims WHERE bot=? AND owner=? AND mid=?",
            (turn.req.bot_id, turn.req.user_id, turn.mid),
        )


class Turn:
    """A request-local registry, cache and resource bindings. Never shared across messages."""

    def __init__(self, app, req, authorize, *, read_only=False, catalog=None):
        self.app, self.req, self.authorize = app, req, authorize
        self.mid = "qq:" + str(req.message_id)
        self.read_only = read_only
        self.offline = denied(req.text)
        self.guards = []
        self.refs = {}
        self.pages = {}
        self.loaded = set()
        self.loaded_names = set()
        self.cache = {}
        self.calls = 0
        self.work = None
        self.verified = {}
        self.evidence = {}
        self.private = self.written = False
        self.success = set()
        self.media = None
        self.pictures = None
        self.receipt = ""
        self.web_sources = set()
        self.context = ""
        entries = list(tools() if catalog is None else catalog)
        if catalog is None:
            for plugin in getattr(getattr(app, "router", None), "plugins", ()):
                if getattr(plugin, "agent_tools", ()) and app.db.get_state(
                    "features", plugin.name, getattr(app.settings, plugin.name + "_enabled", True)
                ):
                    entries.extend(plugin.agent_tools)
        self.categories = sorted({t.category for t in entries})
        self.catalog = {t.name: t for t in entries}
        if len(entries) != len(self.catalog):
            raise ValueError("duplicate agent tool")
        self.discovery = Tool(
            "catalog",
            "discover_tools",
            "按 names 精确加载工具或按 categories 加载类别，可组合。下一轮才能调用。",
            {
                "categories": {
                    "type": "array",
                    "items": {"type": "string", "enum": self.categories},
                    "minItems": 1,
                    "maxItems": len(self.categories),
                    "uniqueItems": True,
                },
                "names": {
                    "type": "array",
                    "items": {"type": "string", "minLength": 1, "maxLength": 100},
                    "minItems": 1,
                    "maxItems": 12,
                    "uniqueItems": True,
                },
            },
            [],
            Turn.discover,
            common=True,
        )
        self.catalog[self.discovery.name] = self.discovery
        self.read_page = Tool(
            "memory",
            "read_private_context",
            "按页读取私人背景或被截断的工具结果，页码从 1 开始。",
            {"ref": {"type": "string", "maxLength": 24}, "page": {"type": "integer", "minimum": 1}},
            ["ref", "page"],
            Turn.page,
        )
        self.catalog[self.read_page.name] = self.read_page

    def guard(self, fn):
        self.guards.append(fn)

    def valid_resources(self):
        return all(fn() for fn in self.guards)

    def allowed(self):
        return (
            owner(self.app.settings, self.req)
            and bool(self.req.message_id)
            and self.app.valid(self.req)
            and (self.authorize is None or self.authorize())
            and self.valid_resources()
        )

    def enabled(self, t):
        if t.name == "verify_work" and not self.work:
            return False
        if self.work and t.name in {"plan_work", "resume_work"}:
            return False
        if self.read_only and (t.write or t.name not in {"discover_tools", "read_private_context"}):
            return False
        if t.name in {"list_images", "view_images", "get_reply_context"}:
            return bool(self.pictures and self.pictures.offered(t.name))
        # Searching/reading an email synchronously must not spawn an unsolicited
        # second job as a fallback. Explicit background work is a separate path.
        if t.name == "run_mail_workflow" and "read_mail" in self.success:
            return False
        if t.write and not self.req.text.strip():
            return False
        if self.offline and (
            t.public
            or t.category in ("mail", "academic")
            or t.name in ("start_research", "run_mail_workflow")
        ):
            return False
        return True

    def specs(self):
        # Generate the index from the active catalog, including optional plugins.
        # Never mutate a Tool's cached schema, which can be shared across turns.
        offered, directory = [], {}
        for t in self.catalog.values():
            if not self.enabled(t):
                continue
            if (
                t.common
                or t.category in self.loaded
                or t.name in self.loaded_names
                or (t == self.read_page and self.pages)
            ):
                offered.append(t.spec())
            else:
                directory.setdefault(t.category, []).append(t.name)
        if directory:
            listing = "；".join(f"{k}：{', '.join(v)}" for k, v in directory.items())
            for spec in offered:
                if spec["function"]["name"] == self.discovery.name:
                    spec["function"]["description"] += " 尚未加载的工具：" + listing
        return offered

    async def discover(self, args):
        categories = set(args.get("categories", ()))
        names = set(args.get("names", ()))
        if not (categories or names):
            return error("请选择工具名或类别。")
        visible = [t for t in self.catalog.values() if t != self.discovery and self.enabled(t)]
        if names - {t.name for t in visible}:
            return error("指定的工具不在本轮可用目录中，未加载。")
        selected = [t.name for t in visible if t.category in categories or t.name in names]
        self.loaded.update(categories)
        self.loaded_names.update(names)
        return {"ok": True, "tools": selected}

    def paginate(self, text):
        ref = f"R{len(self.pages) + 1}"
        self.pages[ref] = tuple(text[i : i + 2400] for i in range(0, len(text), 2400))
        return {"ref": ref, "pages": len(self.pages[ref])}

    async def page(self, args):
        pages = self.pages.get(args["ref"], ())
        pos = args["page"]
        if type(pos) is not int or not 1 <= pos <= len(pages):
            return error("当前资料或页码无效。")
        return {"ok": True, **args, "pages": len(pages), "data": pages[pos - 1]}

    def record(self, name, number, started, status):
        try:
            agent_metrics.record_tool(
                self.app, self.req, name, number, round(1000 * (time.monotonic() - started)), status
            )
        except Exception as exc:
            log.warning("Agent trace skipped (%s)", type(exc).__name__)

    async def call(self, t, raw, number):
        started = time.monotonic()
        status = "invalid"
        outcome = None  # Rejected and cached calls never enter the handler.
        try:
            try:
                args = parse(raw)
                bad = next(t.validator.iter_errors(args), None)
                encoded = json.dumps(args, sort_keys=True, ensure_ascii=False, allow_nan=False)
                encoded.encode()
                if bad is not None:
                    field = next(iter(bad.path), "参数")
                    return error(f"{field} 不符合工具参数定义（{bad.validator}），请按 schema 修正。")
            except (TypeError, ValueError, OverflowError, RecursionError):
                return error("参数必须是合法的 JSON 对象。")
            status = "denied"
            if not self.allowed() or not self.enabled(t):
                return error("工具权限已变化。")
            key = (t.name, encoded)
            if self.pictures and self.pictures.is_lookup(t.name):
                self.pictures.stats["lookups"] += 1
            if key in self.cache:
                status = "skipped"
                return self.cache[key]
            if self.calls > 32:
                return error("本轮工具调用次数已用完。")
            if t.write:
                if self.written or not _claim(self):
                    return error("本条消息已有操作记录，结果待核对，请勿再次提交。")
                self.written = True
            if not t.public and t != self.discovery:
                self.private = True
            status = "error"
            with agent_metrics.span("tool"):
                async with asyncio.timeout(t.timeout):
                    outcome = False
                    result = await t.handler(self, args)
            if not isinstance(result, dict) or type(result.get("ok")) is not bool:
                raise ValueError("missing tool outcome")
            if t.write and not result["ok"] and not result.get("uncertain") and not result.get("receipt"):
                _release(self)
                self.written = False
            if not self.allowed():
                raise Stale
            if result.get("receipt"):
                self.receipt = result["receipt"]
            status = "ok" if result["ok"] else "failed"
            if result["ok"]:
                self.success.add(t.name)
                # A second view may restore a picture evicted from the model input.
                if t.name not in {"view_images", "verify_work"}:
                    self.cache[key] = result
            if result.get("pending"):
                status = "pending"
            outcome = result["ok"]
            return result
        except (Stale, agent_metrics.BudgetExceeded):
            raise
        except asyncio.CancelledError:
            status = "cancelled"
            raise
        except Exception as exc:
            status = "timeout" if isinstance(exc, TimeoutError) else "error"
            log.warning("Agent tool %s failed (%s)", t.name, type(exc).__name__)
            if t.write:
                self.receipt = "本次操作状态待核对，未自动重复执行。"
            return error(self.receipt or "工具暂时不可用，请检查来源或换用其他可用方法。")
        finally:
            if outcome is not None:
                usage.record(self.app.db, "tool", t.name, started, outcome)
            self.record(t.name, number, started, status)

    def safe(self, text):
        # clean() also redacts ordinary URLs. The prefix lets us distinguish an
        # entirely redacted safe URL from the hard rejection of a credential.
        if not isinstance(text, str):
            return False
        if clean("资料 " + text, self.app.settings, limit=1):
            return True
        # Some generated hex IDs contain six decimal digits. Verify the reference
        # belongs to this owner before excluding it from the one-time-code scan.
        candidates = set(re.findall(r"(?<![a-zA-Z0-9])(?:g[0-9a-f]{12}|[0-9a-f]{10})(?![a-zA-Z0-9])", text))
        if not candidates or len(candidates) > 100:
            return False
        with closing(self.app.db.connect()) as c:
            for candidate in candidates:
                if c.execute(
                    "SELECT 1 FROM agent_jobs WHERE bot=? AND owner=? AND id=?",
                    (self.req.bot_id, self.req.user_id, candidate),
                ).fetchone():
                    text = text.replace(candidate, "<task>")
        return bool(clean("资料 " + text, self.app.settings, limit=1))

    def output(self, result):
        text = json.dumps(result, ensure_ascii=False, default=str, separators=(",", ":"))
        if not self.safe(text):
            return json.dumps(error("工具返回资料含敏感凭据或过长，已停止转交。"), ensure_ascii=False)
        if len(text) > 4200:
            text = json.dumps(
                {"ok": result["ok"], "excerpt": text[:2400], "partial": True, **self.paginate(text)},
                ensure_ascii=False,
            )
        return text


def active_request(chat, scope, user_id, message_id):
    from .personal_tools import CURRENT

    req = CURRENT.get()
    if not req or getattr(req, "_autonomous_revision", None) is None:
        return None
    if not (
        owner(chat.settings, req)
        and scope.kind == "private"
        and scope.bot_id == req.bot_id
        and scope.target_id == user_id == req.user_id
        and str(req.message_id) == str(message_id)
        and agent_mode.autonomous_revision(chat.settings, chat.db) == req._autonomous_revision
    ):
        raise Stale
    return req
