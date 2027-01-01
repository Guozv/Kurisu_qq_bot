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
from packages.agent import experience

from . import agent_metrics, agent_mode
from .agent_store import Stale
from .search_evidence import network_restrictions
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
    exclusive: bool = False  # A terminal reply or resource import must be requested on its own.
    needs_network: bool = False  # Private network reads are not public lookups.
    cacheable: bool = True
    retry_safe: bool = False  # Explicit opt-in for side-effect-free, local evidence only.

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
    from packages.agent import acceptance, graph, work
    from . import agent_actions, agent_quiz, agent_sources, agent_web, private_images

    return [
        *agent_sources.TOOLS,
        *agent_actions.TOOLS,
        agent_quiz.PRIVATE_DRAFT,
        *agent_web.TOOLS,
        *private_images.TOOLS,
        *work.TOOLS,
        acceptance.TOOL,
        graph.TOOL,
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

    def __init__(self, app, req, authorize, *, read_only=False, catalog=None, spoken=""):
        self.app, self.req, self.authorize = app, req, authorize
        self.mid = "qq:" + str(req.message_id)
        self.read_only = read_only
        # A denial from either current input must survive mixed text + voice.
        # Never promote quotes, file text or history to owner instructions.
        self.restrictions = network_restrictions(req.text) | network_restrictions(spoken)
        self.offline = "*" in self.restrictions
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
        if len(entries) != len(self.catalog) or self.catalog.keys() & {
            "discover_tools",
            "read_tool",
            "read_private_context",
        }:
            raise ValueError("duplicate agent tool")
        self.discovery = Tool(
            "catalog",
            "discover_tools",
            "按 names 或 categories 加载完整参数定义。只读工具的简要用法见 read_tool。",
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
        if t.name == "draft_quiz" and not (
            getattr(self.req, "_autonomous_revision", None) is not None
            and self.app.db.get_state("features", "quiz", True)
            and self.app.db.get_state("features", "bot_management", True)
        ):
            return False
        if t.name in {"verify_work", "revise_work"} and not self.work:
            return False
        if self.work and t.name in {"plan_work", "resume_work"}:
            return False
        if self.read_only and (not t.retry_safe or t.write or t.exclusive or t.public or t.needs_network):
            return False
        if t.name in {"list_images", "view_images", "get_reply_context"}:
            return bool(self.pictures and self.pictures.offered(t.name))
        if t.write and not self.req.text.strip():
            return False
        if t.public or t.needs_network:
            domain = "public" if t.public or t.category == "research" else t.category
            if self.offline or domain in self.restrictions:
                return False
        return True

    def specs(self):
        from packages.agent import graph

        # Generate the index from the active catalog, including optional plugins.
        # Never mutate a Tool's cached schema, which can be shared across turns.
        offered, directory, reads = [], {}, {}
        for t in self.catalog.values():
            if not self.enabled(t):
                continue
            direct_read = graph.bindable(t)
            if direct_read and not t.common:
                reads[t.name] = ""  # A previously loaded read still accepts the original call form.
            if (
                self.read_only
                or t.common
                or t.category in self.loaded
                or t.name in self.loaded_names
                or (t == self.read_page and self.pages)
            ):
                spec = t.spec()
                if self.work and direct_read:
                    params = spec["function"]["parameters"]
                    spec["function"]["parameters"] = dict(
                        params,
                        properties=dict(
                            params["properties"],
                            work_step=dict(
                                type="integer",
                                minimum=1,
                                maximum=len(self.work["checks"]),
                                description="本次读取对应的就绪步骤编号。无关的前置查询可省略。",
                            ),
                        ),
                    )
                offered.append(spec)
            else:
                summary = t.description.split("。", 1)[0][:34]
                if direct_read:
                    reads[t.name] = f"{t.name}({', '.join(t.required)}) {summary}"
                label = t.name if direct_read else f"{t.name} {summary.split('，', 1)[0][:16]}"
                directory.setdefault(t.category, []).append(label)
        if directory:
            listing = "；".join(f"{k}：{', '.join(v)}" for k, v in directory.items())
            for spec in offered:
                if spec["function"]["name"] == self.discovery.name:
                    spec["function"]["description"] += " 尚未加载的工具：" + listing
        if reads and not self.read_only:
            offered.append(
                {
                    "type": "function",
                    "function": {
                        "name": "read_tool",
                        "description": "按名称直接调用只读工具。args 是参数对象，无参数可省略。未展开的工具在括号中列出必填项。"
                        + "；".join(filter(None, reads.values())),
                        "parameters": {
                            "type": "object",
                            "properties": {
                                "name": {"type": "string", "enum": list(reads)},
                                "args": {"type": "object", "properties": {}, "additionalProperties": True},
                            },
                            "required": ["name"],
                            "additionalProperties": False,
                        },
                        "strict": False,
                    },
                }
            )
        return offered

    def resolve_calls(self, calls, specs):
        """Expand only reads offered in this exact request. Keep normal batch validation."""
        functions = {s["function"]["name"]: s["function"] for s in specs}
        reader = functions.pop("read_tool", None)
        offered = set(functions)
        resolved = []
        for call in calls:
            fn = call["function"]
            if reader and fn["name"] == "read_tool":
                try:
                    obj = parse(fn.get("arguments"))
                    if Draft202012Validator(reader["parameters"]).is_valid(obj):
                        name = obj["name"]
                        tool = self.catalog[name]
                        if not tool.write and not tool.exclusive and self.enabled(tool):
                            body = json.dumps(obj.get("args", {}), ensure_ascii=False, allow_nan=False)
                            call = dict(call, function=dict(fn, name=name, arguments=body))
                            offered.add(name)
                            # Supply the exact schema on the next turn, including on a bad argument.
                            self.loaded_names.add(name)
                except (TypeError, ValueError, RecursionError, OverflowError):
                    pass
                # Invalid wrappers stay unoffered and block the batch without executing it.
            resolved.append(call)
        return resolved, offered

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
        if name in self.catalog:
            self.refs.setdefault("traces", []).append(
                dict(
                    tool=name,
                    sequence=number,
                    ms=round(1000 * (time.monotonic() - started)),
                    status=status,
                    step=self.refs.get("steps", {}).get(number),
                )
            )
        try:
            agent_metrics.record_tool(
                self.app, self.req, name, number, round(1000 * (time.monotonic() - started)), status
            )
        except Exception as exc:
            log.warning("Agent trace skipped (%s)", type(exc).__name__)

    async def call(self, t, raw, number):
        from packages.agent import graph

        started = time.monotonic()
        status = "invalid"
        outcome = None  # Rejected and cached calls never enter the handler.
        try:
            try:
                args = parse(raw)
                try:
                    graph.bind(self, t, args, number)
                except ValueError as exc:
                    return error(str(exc))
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
            if number in self.refs.get("steps", {}):
                self.refs.setdefault("step_keys", {})[key] = self.refs["steps"][number]
            if self.pictures and self.pictures.is_lookup(t.name):
                self.pictures.stats["lookups"] += 1
            if key in self.cache:
                status = "skipped"
                return self.cache[key]
            failure = self.refs.get("failed_calls", {}).get(key)
            if self.work and failure in {"network", "uncertain", "permission", "unavailable", "repeat"}:
                status = "skipped"
                return dict(error(experience.HINTS["repeat"]), reason="repeat", previous=failure)
            if self.calls > 32:
                return error("本轮工具调用次数已用完。")
            if t.write:
                if self.written or not _claim(self):
                    return error("本条消息已有操作记录，结果待核对，请勿再次提交。")
                self.written = True
            if not t.public and t != self.discovery:
                self.private = True
            status = "error"
            if self.work and not t.write and t.category != "work":
                self.refs.setdefault("read_order", []).append(t.name)
                self.refs.setdefault("method_steps", {})[t.name] = self.refs.get("steps", {}).get(number)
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
                if t.cacheable:
                    self.cache[key] = result
            if result.get("pending"):
                status = "pending"
            outcome = result["ok"]
            if not outcome and self.work:
                return experience.failed(self, t, key, result)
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
            result = error(self.receipt or "工具暂时不可用，请检查来源或换用其他可用方法。")
            if self.work and "key" in locals():
                code = (
                    "uncertain"
                    if t.write
                    else ("network" if isinstance(exc, (OSError, TimeoutError)) else "unavailable")
                )
                return experience.failed(self, t, key, result, code)
            return result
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
        if self.work and not result.get("ok") and "reason" not in result:
            reason = experience.classify(result.get("error", ""))
            result = dict(result, reason=reason, next_action=experience.HINTS[reason])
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
