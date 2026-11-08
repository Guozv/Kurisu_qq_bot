"""Read-only, identity-bound school records; GPS and identity fields never leave this service."""

import asyncio
import hashlib
import json
import logging
import math
import re
import time
from datetime import datetime
from decimal import Decimal, InvalidOperation
from zoneinfo import ZoneInfo

import httpx

from .runtime import home
from hustrun.config import load_auth_config
from hustrun.http_client import build_headers
from hustrun.signer import PythonSigner

MESSAGES = {
    "auth": "校园跑登录凭据不可用，请重新完成校园账号登录。",
    "access": "当前账号无权读取校园跑记录，请重新获取个人登录链接。",
    "scope": "学校返回的记录与当前账号不一致，已停止展示。",
    "source": "学校记录接口暂时不可用，请稍后刷新。",
    "source_access": "学校记录接口拒绝了本次访问，请稍后重试。",
    "format": "学校记录接口返回了无法识别的数据，请稍后重试。",
    "network": "连接学校记录接口超时或失败，请稍后刷新。",
    "page": "页码无效，请选择当前记录范围内的页码。",
    "term": "未能确认学校当前学期，请稍后重试。",
}
PAGE_SIZE = 20
BASE_URL = "https://petzjk.hust.edu.cn/cgapp-server"
PATHS = {
    "records": "/api/l/v7/sportlist",
    "summary": "/api/l/v6/termSportTotal",
    "terms": "/api/l/v6/termlist",
}


class RecordsError(Exception):
    def __init__(self, code):
        self.code = code
        super().__init__(MESSAGES[code])


def text(value, limit=200):
    if not isinstance(value, (str, int, float)) or isinstance(value, bool):
        return ""
    return re.sub(r"[\x00-\x1f\x7f]", " ", str(value)).strip()[:limit]


def number(value):
    if isinstance(value, bool) or value is None:
        return None
    try:
        result = Decimal(str(value))
        return (
            format(result.quantize(Decimal(".001")), "f")
            if result.is_finite() and 0 <= result < 100000
            else None
        )
    except (InvalidOperation, ValueError):
        return None


def record_status(row):
    # App 1.1.0 ExerciseRecordAdapter: result=-1 invalid; otherwise
    # checkStatus=1 valid, =0 pending; considerStatus=1 means appeal pending.
    result = str(row.get("isValid"))
    status = str(row.get("checkStatus"))
    if result != "-1" and status == "1":
        return "valid", "有效"
    if result != "-1" and status == "0":
        return "pending", "待审"
    if str(row.get("considerStatus")) == "1":
        return "appeal", "复议中"
    if result == "-1" or status in {"-1", "-2"}:
        return "invalid", "无效"
    return "unknown", "状态待确认"


def project(row):
    status, label = record_status(row)
    return {
        "begin_time": text(row.get("beginTime"), 32),
        "end_time": text(row.get("endTime"), 32),
        "distance_km": number(row.get("odometer")),
        "valid_distance_km": number(row.get("validOdometer")),
        "duration": text(row.get("activeTime"), 24),
        "status": status,
        "status_label": label,
        "check_status": text(row.get("checkStatus"), 8),
        "reason": text(row.get("isValidReason") or row.get("checkResult") or row.get("tip"), 300),
    }


def timestamp(value):
    try:
        stamp = datetime.fromisoformat(value)
        if stamp.tzinfo is None:
            stamp = stamp.replace(tzinfo=ZoneInfo("Asia/Shanghai"))
        return stamp.timestamp()
    except (TypeError, ValueError, OverflowError):
        return None


def order(row):
    return timestamp(row["begin_time"]) or 0


def current_term(data):
    if not isinstance(data, list):
        raise RecordsError("term")
    candidates = [
        t
        for t in data
        if isinstance(t, dict)
        and (t.get("isCurrentTerm") is True or str(t.get("isCurrentTerm")).lower() in {"1", "true"})
    ]
    if len(candidates) != 1:
        raise RecordsError("term")
    term = candidates[0]
    start, end = timestamp(term.get("stadate")), timestamp(term.get("enddate"))
    name = text(term.get("name"), 120)
    if start is None or end is None or start >= end or not name:
        raise RecordsError("term")
    return {"name": name, "start": text(term["stadate"], 32), "end": text(term["enddate"], 32)}, start, end


class RecordsService:
    def __init__(self, store, *, client=None, clock=time.time, auth_loader=None):
        self.store, self.client, self.clock = store, client, clock
        self.auth_loader = auth_loader or (
            lambda u: load_auth_config(str(home(store.s, u["qq"], u["revision"]) / "config.yaml"))
        )
        self.cache, self.locks = {}, {}
        self.slots = asyncio.Semaphore(3)
        logging.getLogger("httpx").setLevel(logging.WARNING)

    async def get(self, client, auth, signer, path, params):
        if path not in PATHS.values() or auth.server_url.rstrip("/") != BASE_URL:
            raise RecordsError("source")
        request = client.build_request("GET", BASE_URL + path, params=params, timeout=10)
        request.headers.clear()
        request.headers["Host"] = request.url.netloc.decode("ascii")
        try:
            headers = build_headers(
                auth,
                path,
                signer,
                signing_target=path + ("?" + request.url.query.decode("ascii") if request.url.query else ""),
            )
        except ValueError:
            raise RecordsError("auth") from None
        request.headers.update(headers)
        try:
            response = await client.send(request, stream=True, auth=None, follow_redirects=False)
            try:
                if response.status_code == 401:
                    raise RecordsError("auth")
                if response.status_code == 403:
                    raise RecordsError("source_access")
                if response.status_code != 200:
                    raise RecordsError("source")
                body = bytearray()
                async for chunk in response.aiter_bytes():
                    body.extend(chunk)
                    if len(body) > 8 * 1024 * 1024:
                        raise RecordsError("format")
                data = json.loads(body)
            finally:
                await response.aclose()
        except httpx.HTTPError:
            raise RecordsError("network") from None
        except (ValueError, UnicodeError):
            raise RecordsError("format") from None
        if not isinstance(data, dict):
            raise RecordsError("format")
        if str(data.get("code")) == "2001":
            raise RecordsError("auth")
        if data.get("success") is False or data.get("code") not in (0, 200, "0", "200"):
            raise RecordsError("source")
        return data.get("data")

    async def fetch(self, auth):
        async def run(client):
            with PythonSigner() as signer:
                term, start, end = current_term(await self.get(client, auth, signer, PATHS["terms"], {}))
                # School API: type=1 current semester; type=0 historical records.
                raw = await self.get(client, auth, signer, PATHS["records"], {"xh": auth.xh, "type": 1})
                if not isinstance(raw, list) or len(raw) > 10000 or any(not isinstance(r, dict) for r in raw):
                    raise RecordsError("format")
                if any(
                    "xh" in r and str(r["xh"]).strip().casefold() != auth.xh.strip().casefold() for r in raw
                ):
                    raise RecordsError("scope")
                projected = [project(r) for r in raw]
                rows = sorted(
                    (
                        r
                        for r in projected
                        if (stamp := timestamp(r["begin_time"])) is not None and start <= stamp <= end
                    ),
                    key=order,
                    reverse=True,
                )
                summary, notices = None, []
                if len(rows) != len(raw):
                    notices.append("已排除不属于本学期或日期无法确认的记录。")
                try:
                    data = await self.get(client, auth, signer, PATHS["summary"], {"xh": auth.xh})
                    if not isinstance(data, dict) or not isinstance(data.get("datas"), list):
                        raise RecordsError("format")
                    summary = {
                        "metrics": [
                            {
                                "label": text(m.get("des"), 60),
                                "value": text(m.get("value"), 60),
                                "unit": text(m.get("unit"), 20),
                            }
                            for m in data["datas"][:20]
                            if isinstance(m, dict)
                        ],
                        "tips": text(data.get("tips"), 200),
                    }
                except RecordsError as exc:
                    if exc.code in {"auth", "access", "scope"}:
                        raise
                    notices.append("记录查询成功，学校学期汇总暂不可用。")
                return {
                    "records": rows,
                    "summary": summary,
                    "notices": notices,
                    "checked_at": self.clock(),
                    "term": term,
                }

        if self.client is not None:
            return await run(self.client)
        async with httpx.AsyncClient(trust_env=False, follow_redirects=False) as client:
            return await run(client)

    async def query(self, qq, page=1, refresh=False):
        if type(page) is not int or not 1 <= page <= 1000 or type(refresh) is not bool:
            raise RecordsError("page")
        user = self.store.require(qq)
        auth = self.auth_loader(user)
        if user["token_exp"] <= self.clock() or not auth.token or not auth.secret or auth.is_token_expired:
            raise RecordsError("auth")
        scope = (self.store.bot, qq, user["revision"], user["account"])
        key = ("current-term-v1", *scope, hashlib.sha256(auth.token.encode()).hexdigest())
        lock = self.locks.setdefault(scope, asyncio.Lock())
        try:
            async with asyncio.timeout(35), lock:
                cached = self.cache.get(key)
                age = self.clock() - cached["checked_at"] if cached else 1e9
                hit = bool(
                    cached
                    and 0 <= age < (5 if refresh else 60)
                    and (timestamp(cached["term"]["end"]) or 0) >= self.clock()
                )
                if not hit:
                    async with self.slots:
                        cached = await self.fetch(auth)
                    self.cache[key] = cached
                    if len(self.cache) > 64:
                        self.cache.pop(min(self.cache, key=lambda k: self.cache[k]["checked_at"]))
                current = self.store.require(qq)
                if current["revision"] != user["revision"] or current["account"] != user["account"]:
                    raise RecordsError("access")
                rows = cached["records"]
                pages = max(1, math.ceil(len(rows) / PAGE_SIZE))
                if page > pages:
                    raise RecordsError("page")
                return {
                    "ok": True,
                    "source": "学校校园跑接口",
                    "checked_at": cached["checked_at"],
                    "cached": hit,
                    "page": page,
                    "pages": pages,
                    "page_size": PAGE_SIZE,
                    "total": len(rows),
                    "term": cached["term"],
                    "records": rows[(page - 1) * PAGE_SIZE : page * PAGE_SIZE],
                    "summary": cached["summary"],
                    "notices": cached["notices"],
                }
        except RecordsError as exc:
            if exc.code == "auth":
                try:
                    current_user = self.store.require(qq)
                    same_token = self.auth_loader(current_user).token == auth.token
                except Exception:
                    same_token = False
                if same_token:
                    with self.store.db.transaction() as c:
                        c.execute(
                            "UPDATE hust_users SET token_exp=0 WHERE bot=? AND qq=? AND revision=? AND account=? AND token_exp=?",
                            (self.store.bot, qq, user["revision"], user["account"], user["token_exp"]),
                        )
            raise
        except TimeoutError:
            raise RecordsError("network") from None
