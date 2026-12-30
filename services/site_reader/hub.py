"""The browser never selects an account, action, or task. HUB reads expose selected columns only."""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
import hmac
import os
import re
from types import SimpleNamespace
from urllib.parse import urlsplit, unquote

import httpx

from packages.core.link_intent import _PRIVATE_DATA
from packages.core.link_reader import LinkReader
from packages.core.memory_privacy import redact_privacy
from packages.core.site_reader import TARGETS
from . import academic

HOME = "https://hubs.hust.edu.cn/"
APP = {"hub.hust.edu.cn", "hubs.hust.edu.cn", academic.EXAM_HOST}
SSO = {"pass.hust.edu.cn"}
HOSTS = APP | SSO
STATIC = {"stylesheet", "script", "image", "font"}
BLOCK = re.compile(
    r"logout|delete|remove|drop|update|upload|write|insert|submit|save|enroll|addcourse|withdraw|selectcourse|confirm|change|send|cancel|register|modify|choose|tuike|xuanke|退课|报名|提交|选课",
    re.I,
)
READ = re.compile(
    r"(?:^/$|index|main|portal|student|home|menu|info|detail|list|query|view|find|get|notice|announcement|news|score|grade|credit|exam|course|schedule|table|calendar|kcb|cjcx|cjxx|ksap|xf(cx|tj)|tzgg|grkb|^/\w+\.html?$)",
    re.I,
)
LOGIN = re.compile(r"login|认证登录|身份认证|重新登录|请先登录|登录超时|登录过期", re.I)
SENSITIVE = re.compile(
    r"学号|身份证|验证码|姓名|密码|https?://|[\w.+-]+@[\w-]+\.|[uU]\d{6,}|\[CQ:|(?<!\d)\d{7,}", re.I
)
LABELS = {
    "notice": (
        ["标题", "通知标题", "公告标题", "通知名称", "通知内容", "公告名称"],
        ["日期", "发布部门", "发布时间", "发布日期", "通知内容"],
    ),
    "grade": (["课程名称", "课程名"], ["学年", "学期", "学年学期", "成绩", "总成绩", "总评成绩", "最终成绩"]),
    "credit": (
        ["课程名称", "课程名", "课程类别", "课程分类", "学分类别"],
        ["学年", "学期", "学年学期", "已修学分", "获得学分", "学分", "通过学分", "要求学分"],
    ),
    "timetable": (
        ["课程名称", "课程名"],
        [
            "周次",
            "日期",
            "起始时间",
            "上课时间",
            "上课地点",
            "星期",
            "节次",
            "教学周",
            "上课周次",
            "时间",
            "地点",
            "教室",
        ],
    ),
    "exam": (
        ["课程名称", "课程名", "考试科目"],
        ["考试时间", "考试日期", "考试教室", "考试地点", "考试教室", "考场", "考试场次", "考试校区"],
    ),
}
IDENTITY = {"学年", "学年学期", "学期"}
FIELD = {
    "grade": {"成绩", "总成绩", "总评成绩", "最终成绩"},
    "credit": {"已修学分", "获得学分", "学分", "通过学分"},
    "timetable": {"时间", "上课时间", "节次", "星期"},
    "exam": {"考试时间", "考试日期", "考试场次"},
}
WIDTH = 1280
HEIGHT = 840


class Rejected(Exception):
    """Only a member of this small set of error labels reaches the client."""


def address(url):
    parsed = urlsplit(url)
    if (
        parsed.scheme != "https"
        or parsed.netloc not in HOSTS
        or any(ch.isspace() or ord(ch) < 32 or ch == "\\" for ch in url)
        or len(url) > 4096
    ):
        raise Rejected("blocked")
    return parsed


def admitted(request, manual):
    u = address(request.url)
    path = unquote(u.path)
    if request.method == "POST":
        return (
            manual
            and u.netloc in SSO
            and re.fullmatch(r"/cas/(?:login|captcha|authcode|verify)(?:/\w+)?", path, re.I) is not None
        )
    if request.method != "GET":
        return False
    if u.netloc == academic.PORTAL and u.path == "/base/ui/json/shuchu.json" and not u.query:
        return request.resource_type in {"xhr", "fetch"}
    if u.netloc == academic.EXAM_HOST:
        # Only the verified, manually opened exam flow can perform this
        # additional SSO step. An unattended read can never start a login.
        if manual and request.resource_type=="document" and request.url==academic.EXAM_LOGIN:
            return True
        if BLOCK.search(unquote(request.url)):
            return False
        if request.resource_type in STATIC:
            return bool(re.search(r"\.(png|svg|gif|webp|jpe?g|css|js|mjs|woff2?|ttf|ico)$", path, re.I))
        return request.resource_type == "document" and academic.view(request.url, "exam")
    if request.resource_type in STATIC:
        return bool(
            manual
            or (
                u.netloc in APP
                and not BLOCK.search(unquote(request.url))
                and re.search(r"\.(png|svg|gif|webp|jpe?g|css|js|mjs|woff2?|ttf|ico)$", path, re.I)
            )
        )
    if request.resource_type not in {"document", "xhr", "fetch"}:
        return False
    if u.netloc in SSO:
        return manual and path.startswith("/cas/") and not BLOCK.search(path)
    if BLOCK.search(unquote(request.url)):
        return False
    if manual:
        return True
    return bool(
        READ.search(path)
        and not re.search("ticket=|token=|password=|login|/cas/", unquote(request.url), re.I)
    )


SCHEDULE = {"timetable", "exam"}
SECTION = {"教学班", "教学班号", "课程号", "课程编号", "班序号", "课次", "课次号", "场次号"}
TERM = re.compile(
    r"(?:19|20)\d{2}(?:[-—/至](?:19|20)\d{2})?(?:学年)?(?:[|—/\-]?第?[一二三上下春秋夏冬123](?:季)?(?:学期)?)"
)


def _fingerprint(salt, value):
    return hmac.digest(salt, value.encode(), "sha256").hex()


def _term(values, proof):
    period = values.get("学年学期") or values.get("学年", "") + values.get("学期", "")
    period = re.sub(r"\s+", "", period)
    visible = proof.get("term", "")
    if not period:
        period = visible
    if not TERM.fullmatch(period) or (visible and visible != period):
        return ""
    return period


def table_data(target, tables, salt, local=False, *, proof=None):
    proof = proof or {}
    keys, fields = LABELS[target]
    candidates = []
    for table in tables:
        if not table:
            continue
        head = [re.sub(r"\s+", "", s) for s in table[0]]
        key = next((k for k in keys if k in head), None)
        if not key or (target in FIELD and not FIELD[target].intersection(head)):
            continue
        if target != "grade" and FIELD["grade"].intersection(head):
            # A separate grant is required for any transcript.
            continue
        if target == "timetable" and FIELD["exam"].intersection(head):
            continue
        rows = []
        terms = set()
        if len(head) != len(set(head)) and target in SCHEDULE:
            raise Rejected("changed")
        if len(table) > 501:
            raise Rejected("changed")
        if (
            target in SCHEDULE
            and len(table) == 2
            and proof.get("empty")
            and proof.get("total") == 0
            and re.fullmatch(r"暂无数据|暂无记录|暂无课程|暂无考试|无数据", "".join(table[1]).strip())
        ):
            table = table[:1]
        for cells in table[1:]:
            if len(cells) != len(head):
                raise Rejected("changed")
            chosen = {
                k: " ".join(v.split()) for k, v in zip(head, cells, strict=True) if k == key or k in fields
            }
            if not chosen.get(key) or (target in FIELD and not any(chosen.get(f) for f in FIELD[target])):
                raise Rejected("changed")
            if any(len(v) > 250 or SENSITIVE.search(v) or _PRIVATE_DATA.search(v) for v in chosen.values()):
                raise Rejected("changed")
            title = redact_privacy(chosen.pop(key), limit=100)
            if not title:
                raise Rejected("changed")
            line = " · ".join(f"{k} {redact_privacy(v, limit=250)}" for k, v in chosen.items() if v)
            if local:
                rows.append(title + (" · " + line if line else ""))
                continue
            # Bind hashes to an opaque grant so that an exposed fingerprint cannot
            # be used to guess one of a hundred scores or join different accounts.
            item = title + "|" + "|".join(v for k, v in chosen.items() if k in IDENTITY)
            ref = hmac.digest(salt, item.encode(), "sha256").hex()
            if target in ("grade", "credit"):
                line = (
                    TARGETS[target]
                    + "记录 · "
                    + hmac.digest(salt, (item + "|" + line).encode(), "sha256").hex()[:18]
                )
            record = dict(key=ref, title=title, text=line or title, url=HOME, date="")
            if target in SCHEDULE:
                values = {
                    k: "".join(v.split()) for k, v in zip(head, cells, strict=True) if k in IDENTITY | SECTION
                }
                period = _term(values, proof)
                terms.add(period)
                # Include section/lesson references only inside the grant-keyed hash.
                # Never expose class IDs, student identifiers or transcripts.
                section = "|".join(f"{k}={values[k]}" for k in sorted(SECTION & values.keys()))
                record["key"] = _fingerprint(salt, "|".join((target, period, title, section)))
            rows.append(record)
        if target in SCHEDULE:
            if not rows and proof.get("total") == 0 and proof.get("empty") is True:
                terms.add(_term({}, proof))
                rows.append(dict(key="empty", empty=True, title="当前列表为空", text="", url=HOME, date=""))
            period = next(iter(terms)) if len(terms) == 1 else None
            complete = bool(period and proof.get("full") is True and len(table) - 1 == proof.get("total"))
            grouped = {}
            for row in rows:
                row.update(
                    column=target,
                    term=_fingerprint(salt, target + "|" + period) if period else "",
                    complete=complete,
                )
                grouped.setdefault(row["key"], []).append(row)
            # Repeated meetings without an explicit lesson number are assigned
            # stable slots in display-independent order. Other courses are unaffected.
            for keyval, group in grouped.items():
                group.sort(key=lambda r: r["text"])
                for number, entry in enumerate(group):
                    if number and group[number - 1]["text"] == entry["text"]:
                        raise Rejected("changed")
                    entry["course"] = keyval
                    entry["key"] = _fingerprint(salt, f"{keyval}|{number}")
        if rows:
            candidates.append(rows)
    if len(candidates) != 1:
        raise Rejected("changed")
    results = candidates[0]
    if not local and len({r["key"] for r in results}) != len(results):
        raise Rejected("changed")
    return results


async def inspect_page(page, target, salt, local, *, credit_rows=None):
    if address(page.url).netloc not in APP or LOGIN.search(urlsplit(page.url).path):
        raise Rejected("expired")
    if target == "exam" and academic.view(page.url, target):
        return table_data(target, [await academic.exam_rows(page)], salt, local)
    try:
        # Element UI can mount its header well before the first data row.
        await page.wait_for_selector(
            "table:not(.el-table table) tr, .el-table__body-wrapper tbody tr, table.el-table__body tbody tr",
            timeout=5500,
        )
    except Exception:
        if await page.locator("input[type=password]").count() or LOGIN.search(
            (await page.locator("body").inner_text(timeout=1200))[:300]
        ):
            raise Rejected("expired") from None
        raise Rejected("changed") from None
    # Compute evidence in the very same DOM snapshot as the table. A new
    # term loaded during a separate await cannot be bound to the old rows.
    tables, proof = await page.locator("table:visible").evaluate_all(
        r"""(tables,scheduled)=>{
        const rows=[], groups=new Map();
        const fixed='.el-table__fixed,.el-table__fixed-right,.el-table__fixed-header-wrapper,.el-table__fixed-body-wrapper';
        const visible=n=>n.getClientRects().length && getComputedStyle(n).visibility==='visible'
            && !n.closest('[aria-hidden=true],[hidden],.is-hidden');
        const cellText=c=>c.innerText.slice(0,251);
        for(const table of tables.slice(0,20)){
            if(table.closest(fixed))continue;
            const root=table.closest('.el-table');
            if(!root){
                rows.push(Array.from(table.rows).slice(0,502).map(row=>
                    Array.from(row.cells).slice(0,32).map(cellText)));
                continue;
            }
            if(!groups.has(root))groups.set(root,{heads:[],bodies:[]});
            const group=groups.get(root);
            if(table.matches('.el-table__header') || table.closest('.el-table__header-wrapper'))group.heads.push(table);
            if(table.matches('.el-table__body') || table.closest('.el-table__body-wrapper'))group.bodies.push(table);
        }
        // Do not infer a column by matching widths across unrelated tables.
        // Fixed columns are independent clones and a gutter is only scrollbar padding.
        if(groups.size && tables.length>20)return [[],{}];
        for(const {heads,bodies} of groups.values()){
            if(heads.length!==1 || bodies.length!==1 || heads[0]===bodies[0])return [[],{}];
            const head=heads[0],body=bodies[0];
            if(head.rows.length!==1 || body.rows.length>500 || !body.rows.length)return [[],{}];
            const header=Array.from(head.rows[0].cells);
            if(header.at(-1)?.classList.contains('gutter') && !header.at(-1).textContent.trim())header.pop();
            const simple=c=>c.colSpan===1 && c.rowSpan===1 && !c.querySelector('table');
            if(!header.length || header.length>32 || !header.every(c=>c.tagName==='TH' && simple(c)))return [[],{}];
            const mask=header.map(visible);
            const names=header.filter((c,i)=>mask[i]).map(cellText);
            const labels=names.map(s=>s.replace(/\s+/g,'')).filter(Boolean);
            if(labels.length!==new Set(labels).size)return [[],{}];
            const table=[names];
            for(const row of body.rows){
                const cells=Array.from(row.cells);
                if(!visible(row) || cells.length!==header.length || !cells.every((c,i)=>
                    c.tagName==='TD' && simple(c) && visible(c)===mask[i]))return [[],{}];
                table.push(cells.filter((c,i)=>mask[i]).map(cellText));
            }
            rows.push(table);
        }
        if(!scheduled)return [rows,{}];
        const text=document.body.innerText;
        const totals=Array.from(text.matchAll(/(?:共|总计|合计)\s*(\d+)\s*(?:条|项|门|条记录)/g),m=>Number(m[1]));
        const terms=Array.from(text.matchAll(/(?:19|20)\d{2}(?:[-—/至](?:19|20)\d{2})?学年\s*第?[一二三上下春秋夏冬123](?:季)?学期/g),m=>m[0].replace(/\s+/g,""));
        const blocked=/加载中|正在加载|请稍候|登录超时|请先登录|重新登录|系统异常|加载失败|第\s*\d+\s*页\s*共\s*(?:[2-9]|\d{2,})\s*页/.test(text)
            || Array.from(document.querySelectorAll('[aria-busy=true],button,a,input[type=password]')).some(n=>
                n.getClientRects().length && (n.getAttribute('aria-busy')==='true' || n.type==='password' ||
                /下一页|下页|加载更多/.test(n.innerText) && !n.disabled && n.getAttribute('aria-disabled')!=='true'));
        return [rows,{total:totals[0],term:terms[0]||'',empty:/暂无数据|暂无记录|暂无课程|暂无考试|无数据/.test(text),
            full:!blocked && tables.length<=20 && totals.length===1 && new Set(terms).size<=1}];
    }""",
        target in SCHEDULE,
    )
    if target == "credit" and academic.view(page.url, target):
        tables = academic.project_credit(tables)
    rows = table_data(target, tables, salt, local, proof=proof)
    if target == "credit" and credit_rows is not None:
        # Use the same projected cells as the fingerprints, never a second DOM read.
        credit_rows.extend(table_data(target, tables, salt, True, proof=proof))
    return rows


async def resolve():
    reader = LinkReader(SimpleNamespace(network_fake_ip_ranges="198.18.0.0/15,fdfe:dcba:9876::/48"))
    async with httpx.AsyncClient(timeout=5, trust_env=False) as client:

        async def lookup(host):
            try:
                ips = await reader._resolve(client, host, 443)
                return next(ip for ip in ips if ":" not in ip)
            except Exception:
                return ""

        targets = sorted(HOSTS)
        ips = await asyncio.gather(*(lookup(host) for host in targets))
        return {h: v for h, v in zip(targets, ips, strict=True) if v}


@asynccontextmanager
async def login_boundary(ips):
    """Allow TLS to pinned campus servers only, even for redirects, popups and IP literals.

    Chromium may skip per-request interception on redirects. No request data is
    parsed after CONNECT. The browser performs its normal end-to-end TLS checks.
    """
    connections = set()

    async def pipe(source, dest):
        while chunk := await source.read(32768):
            dest.write(chunk)
            await dest.drain()

    async def relay(client, outgoing):
        incoming = None
        tasks = []
        current = asyncio.current_task()
        connections.add(current)
        try:
            async with asyncio.timeout(8):
                head = await client.readuntil(b"\r\n\r\n")
                first = head.split(b"\r\n", 1)[0]
                match = re.fullmatch(rb"CONNECT ([a-z.]+):443 HTTP/1\.[01]", first)
                host = match[1].decode("ascii") if match else ""
                if host not in HOSTS or host not in ips:
                    outgoing.write(b"HTTP/1.1 403 Forbidden\r\nConnection: close\r\n\r\n")
                    await outgoing.drain()
                    return
                response, incoming = await asyncio.open_connection(ips[host], 443)
                outgoing.write(b"HTTP/1.1 200 Connection Established\r\n\r\n")
                await outgoing.drain()
            tasks = [
                asyncio.create_task(pipe(client, incoming)),
                asyncio.create_task(pipe(response, outgoing)),
            ]
            await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        except (OSError, TimeoutError, asyncio.IncompleteReadError, asyncio.LimitOverrunError):
            pass
        finally:
            for task in tasks:
                task.cancel()
            if incoming:
                incoming.close()
            outgoing.close()
            await asyncio.gather(*tasks, return_exceptions=True)
            connections.discard(current)

    server = await asyncio.start_server(relay, "127.0.0.1", 0, limit=8192)
    try:
        async with server:
            yield server.sockets[0].getsockname()[1]
    finally:
        live = list(connections)
        for task in live:
            task.cancel()
        await asyncio.gather(*live, return_exceptions=True)


@asynccontextmanager
async def browser(playwright, *, saved=None):
    ips = await resolve()
    if "hubs.hust.edu.cn" not in ips:
        raise Rejected("network")
    if saved is None:
        async with login_boundary(ips) as port, launch(playwright, ips, saved, port) as result:
            yield result
    else:
        async with launch(playwright, ips, saved, None) as result:
            yield result


@asynccontextmanager
async def launch(playwright, ips, saved, port):
    manual = saved is None
    network = (
        [f"--proxy-server=http://127.0.0.1:{port}", "--proxy-bypass-list=<-loopback>"]
        if manual
        else ["--no-proxy-server"]
    )
    proc = await playwright.chromium.launch(
        headless=True,
        env={k: os.environ[k] for k in ("PATH", "LANG", "TZ", "LD_LIBRARY_PATH", "HOME") if k in os.environ},
        args=[
            *network,
            "--disable-quic",
            "--disable-background-networking",
            "--disable-extensions",
            "--force-webrtc-ip-handling-policy=disable_non_proxied_udp",
            "--host-resolver-rules=MAP * ~NOTFOUND, EXCLUDE 127.0.0.1",
        ],
    )
    async with httpx.AsyncClient(timeout=9, trust_env=False, follow_redirects=False) as client:
        try:
            ctx = await proc.new_context(
                viewport=dict(width=WIDTH, height=HEIGHT),
                accept_downloads=False,
                storage_state=None if manual else saved["state"],
                service_workers="block",
                permissions=[],
            )
            await ctx.route_web_socket("**/*", lambda ws: ws.close())
            authorized = set()
            issues = set()
            budget = [450, 24 * 1024 * 1024]

            async def guard(route):
                req = route.request
                try:
                    budget[0] -= 1
                    if academic.incidental(req.url, req.method):
                        await route.abort()
                        return
                    if budget[0] < 0 or not admitted(req, manual):
                        raise Rejected("blocked")
                    u = address(req.url)
                    if manual:
                        if admitted(req, False):
                            authorized.add(req.url)
                        await route.continue_()
                        return
                    # Replay has no native network. Only previously observed GETs,
                    # with fresh public-address pinning and no cross-origin redirects.
                    if u.netloc != saved["host"] or not academic.permitted(saved, req.url):
                        raise Rejected("blocked")
                    authorized.add(req.url)
                    headers = await req.all_headers()
                    sent = {
                        k: v
                        for k, v in headers.items()
                        if k in {"cookie", "authorization", "accept", "user-agent", "x-requested-with"}
                    }
                    sent.update(host=u.netloc, **{"accept-encoding": "identity"})
                    message = httpx.Request(
                        "GET",
                        httpx.URL(req.url).copy_with(host=ips[u.netloc]),
                        headers=sent,
                        extensions={"sni_hostname": u.netloc},
                    )
                    res = await client.send(message, stream=True)
                    try:
                        if not res.is_success:
                            if res.status_code == 401 or (
                                res.is_redirect and LOGIN.search(res.headers.get("location", ""))
                            ):
                                issues.add("expired")
                            raise Rejected("changed")
                        body = bytearray()
                        async for chunk in res.aiter_bytes():
                            budget[1] -= len(chunk)
                            if budget[1] < 0 or len(body) + len(chunk) > 6 * 1024 * 1024:
                                raise Rejected("changed")
                            body.extend(chunk)
                        await route.fulfill(
                            body=bytes(body),
                            headers={
                                "Content-Type": res.headers.get("content-type", "application/octet-stream")
                            },
                        )
                    finally:
                        await res.aclose()
                except Exception:
                    if req.resource_type in ("document", "xhr", "fetch"):
                        issues.add("changed")
                    await route.abort()

            if manual:
                # Playwright skips route handlers for intermediate redirects.
                # Only record the final, successful document when its own GET
                # matches the same read policy as a standalone replay.
                def remember(response):
                    req = response.request
                    try:
                        if response.ok and req.resource_type == "document" and admitted(req, False):
                            authorized.add(req.url)
                    except Rejected:
                        pass

                ctx.on("response", remember)

            await ctx.route("**/*", guard)
            page = await ctx.new_page()
            page.set_default_timeout(6000)
            yield ctx, page, authorized, issues
        finally:
            await proc.close()


async def replay(pw, saved, *, local=False, include_day=False):
    async with browser(pw, saved=saved) as (_, page, used, issues):
        completed = set()
        if (
            include_day
            and not local
            and saved["target"] == "timetable"
            and academic.view(saved["url"], "timetable")
        ):

            def observed(request):
                if request.resource_type in {"xhr", "fetch"} and request.frame == page.main_frame:
                    if day := academic.daily(request.url):
                        completed.add(day)

            page.on("requestfinished", observed)
        try:
            await page.goto(saved["url"], wait_until="domcontentloaded", timeout=12000)
            await academic.load(page, saved["target"])
            rows = await inspect_page(page, saved["target"], bytes.fromhex(saved["salt"]), local)
        except Exception:
            if "expired" in issues:
                raise Rejected("expired") from None
            raise
        if "expired" in issues:
            raise Rejected("expired")
        if issues:
            raise Rejected("changed")
        # Never infer a date from the saved allowlist, a week lookup or a request
        # still in flight. Require one unambiguous, completed daily schedule read.
        if completed and academic.view(page.url, "timetable") and completed == {
            request for url in used if (request := academic.daily(url))
        }:
            days = {value for _, value in completed}
            if len(days) == 1 and any(path == "/schedule/getStudentScheduleByDate" for path, _ in completed):
                day = days.pop()
                for row in rows:
                    row["date"] = day
        # Keep only exact URLs exercised during the standalone read probe.
        saved["allowed"] = sorted(used)
        return rows
