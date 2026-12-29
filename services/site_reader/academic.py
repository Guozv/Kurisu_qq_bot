"""Known read-only student views on the two HTTPS HUB frontends."""

from __future__ import annotations

import re
from datetime import datetime
from zoneinfo import ZoneInfo
from urllib.parse import parse_qsl
from urllib.parse import urlsplit

GRADE = "/academicServices/personalAchievement/index"
TIMETABLE = "/basicInformation/scheduleInformation/index"
EXAM = "/ksapController/urlUserKs"
EXAM_HOST = "mhub.hust.edu.cn"
PORTAL = "hubs.hust.edu.cn"
EXAM_LOGIN = f"https://{EXAM_HOST}/cas/login"
EXAM_PAGE = f"https://{EXAM_HOST}{EXAM}"
VIEWS = {"grade": GRADE, "credit": GRADE, "exam": EXAM, "timetable": TIMETABLE}
TILES = {"grade": "成绩查询", "credit": "成绩查询", "exam": "考试查询", "timetable": "课表查询"}


def view(url, target):
    u = urlsplit(url)
    return (
        u.scheme == "https"
        and u.netloc == (EXAM_HOST if target == "exam" else PORTAL)
        and target in VIEWS
        and u.path == VIEWS[target]
        and not u.query
        and not u.fragment
    )


def daily(url):
    u = urlsplit(url)
    if u.scheme != "https" or u.netloc != PORTAL or u.fragment:
        return None
    key = {"/schedule/selectZzc": "dateTime", "/schedule/getStudentScheduleByDate": "DATE"}.get(u.path)
    pairs = parse_qsl(u.query, keep_blank_values=True)
    if not key or len(pairs) != 1 or pairs[0][0] != key:
        return None
    value = pairs[0][1]
    if not re.fullmatch(r"\d{4}-\d\d-\d\d", value):
        return None
    return u.path, value


def permitted(saved, url):
    if url in saved["allowed"]:
        return True
    # Only a bound daily timetable may roll its observed DATE to today's Beijing date.
    if saved["target"] != "timetable" or not view(saved["url"], "timetable"):
        return False
    candidate = daily(url)
    if not candidate or candidate[1] != datetime.now(ZoneInfo("Asia/Shanghai")).date().isoformat():
        return False
    return any((day := daily(old)) and day[0] == candidate[0] for old in saved["allowed"])


def incidental(url, method):
    # These are never needed to read a table. They are never sent in a replay.
    u = urlsplit(url)
    return (
        u.scheme == "https"
        and u.netloc == PORTAL
        and (u.path, method) in {("/student/grxx/showPhoto", "GET"), ("/news/saveFavorites", "POST")}
    )


async def load(page, target):
    if target not in ("grade", "credit") or not view(page.url, target):
        return
    # Only the current term's plain read button. Never click a form submitter,
    # cross-term query, link, or an arbitrary selector from a web page.
    await page.locator(".el-table").first.wait_for(timeout=5500)
    if await page.locator(".el-table__body-wrapper tbody tr:visible").count():
        return
    button = page.locator("button.el-button[type=button]:visible").filter(
        has_text=re.compile(r"^\s*查询成绩\s*$")
    )
    # The normal query is a type=button inside an Element UI form.
    # Wait for the selected term before clicking, then wait for actual body rows.
    inputs = page.locator(".el-select input:visible")
    if await inputs.count():
        await page.wait_for_function(
            "()=>Array.from(document.querySelectorAll('.el-select input')).some(i=>i.getClientRects().length && i.value.trim())",
            timeout=5000,
        )
    if await button.count() == 1 and await button.evaluate(
        "b=>b.type==='button'&&!b.disabled&&!b.hasAttribute('formaction')"
    ):
        await button.click(timeout=3000)
    await page.locator(".el-table__body-wrapper tbody tr:visible").first.wait_for(timeout=6500)


async def exam_rows(page):
    # Mobile HUB uses repeated labelled cards. Explicit labels delimit records.
    # Don't read any other field into the result (including student identifiers).
    await page.get_by_text(re.compile(r"^考试日期\s*[:：]")).first.wait_for(timeout=6000)
    return await page.evaluate(r"""()=>{
        const wanted=['课程名称','考试教室','考试日期'];
        const lines=document.body.innerText.split(/\n/).map(x=>x.trim()).filter(Boolean);
        const rows=[];let inRecord=false, row={};
        for(let i=0;i<lines.length && i<12000;i++){
            const match=/^(学期|课程名称|考试教室|考试日期)\s*[:：]\s*(.*)$/.exec(lines[i]);
            if(!match)continue;
            if(match[1]==="学期"){row={};inRecord=true;continue;}
            if(!inRecord)continue;
            const value=match[2] || lines[i+1] || '';
            if(!value || /[:：]$/.test(value) || value.length>250)continue;
            row[match[1]]=value;
            if(match[1]==="考试日期"){
                if(!row['课程名称'])return [];
                rows.push(wanted.map(k=>row[k]||''));
                inRecord=false;
            }
        }
        return rows.length&&rows.length<=500 ? [wanted,...rows]:[];
    }""")


def project_credit(tables):
    # Only used on the exact personalAchievement view. Discard the grade
    # before creating the companion credit grant or its evidence hashes.
    result = []
    for table in tables:
        if not table:
            continue
        labels = ["".join(v.split()) for v in table[0]]
        if labels != ["课程名称", "成绩", "学分", "备注"] or any(len(r) != 4 for r in table):
            continue
        result.append([[r[0], r[2]] for r in table])
    return result
