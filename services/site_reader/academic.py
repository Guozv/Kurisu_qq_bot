"""Known read-only student views on the two HTTPS HUB frontends."""

from __future__ import annotations

import re
from urllib.parse import urlsplit

GRADE = "/academicServices/personalAchievement/index"
TIMETABLE = "/basicInformation/scheduleInformation/index"
EXAM = "/ksapController/urlUserKs"
EXAM_HOST = "mhub.hust.edu.cn"
PORTAL = "hubs.hust.edu.cn"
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
    if await button.count() == 1 and await button.evaluate("b=>!b.form && !b.closest('form') && !b.disabled"):
        await button.click(timeout=3000)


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
