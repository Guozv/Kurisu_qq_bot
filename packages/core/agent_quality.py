"""Owner feedback and weekly counts. No prompt, mail, query or model-answer storage."""

from __future__ import annotations

from collections import Counter
from contextlib import closing
from datetime import datetime
import hashlib
import json
import re
import time
from urllib.parse import urlsplit

from packages.core.agent_metrics import ZONE
from packages.core.link_intent import normalize_link_url
from packages.core.personal_delivery import delivery_token, route, state, preference
from packages.core.private_hybrid import owner, private_scope

WEEK = 7 * 86400
SCHEMA = """
CREATE TABLE IF NOT EXISTS agent_feedback(
 id INTEGER PRIMARY KEY AUTOINCREMENT,bot INTEGER NOT NULL,owner INTEGER NOT NULL,at REAL NOT NULL,
 category TEXT NOT NULL,choice TEXT NOT NULL,target TEXT NOT NULL,nonce TEXT NOT NULL,removed INTEGER DEFAULT 0,
 UNIQUE(bot,owner,nonce));
CREATE INDEX IF NOT EXISTS agent_feedback_scope ON agent_feedback(bot,owner,category,id);
CREATE TABLE IF NOT EXISTS agent_turn_receipts(
 bot INTEGER,owner INTEGER,receipt TEXT,turn INTEGER,at REAL,PRIMARY KEY(bot,owner,receipt));
CREATE TABLE IF NOT EXISTS agent_outcomes(
 bot INTEGER,owner INTEGER,job TEXT,run INTEGER,at REAL,reason TEXT,PRIMARY KEY(bot,owner,job,run));
CREATE INDEX IF NOT EXISTS agent_outcomes_date ON agent_outcomes(bot,owner,at);
CREATE TABLE IF NOT EXISTS agent_daily_counts(
 bot INTEGER,scope TEXT,day INTEGER,n INTEGER NOT NULL,PRIMARY KEY(bot,scope,day));
CREATE TABLE IF NOT EXISTS agent_weekly(
 bot INTEGER,owner INTEGER,week INTEGER,stats TEXT NOT NULL,PRIMARY KEY(bot,owner,week));
"""

# Count private turns before the normal seven-day detail expiry. A Monday
# collection delayed by a restart still has the full week of numeric totals.
TALLY = """
CREATE TRIGGER IF NOT EXISTS agent_private_tally AFTER INSERT ON gpt_tier_turns
WHEN NEW.scope LIKE '%:private:%'
BEGIN
 INSERT INTO agent_daily_counts(bot,scope,day,n)
 VALUES(NEW.bot,NEW.scope,CAST((NEW.at+28800)/86400 AS INTEGER)*86400-28800,1)
 ON CONFLICT(bot,scope,day) DO UPDATE SET n=n+1;
END;
INSERT OR IGNORE INTO agent_daily_counts(bot,scope,day,n)
 SELECT bot,scope,CAST((at+28800)/86400 AS INTEGER)*86400-28800,count(*)
 FROM gpt_tier_turns WHERE scope LIKE '%:private:%' GROUP BY 1,2,3;
"""

FORGET = """
CREATE TRIGGER IF NOT EXISTS feedback_on_forget AFTER DELETE ON private_memories
BEGIN
 UPDATE agent_feedback SET removed=1 WHERE category='reply' AND bot||':private:'||owner=OLD.scope
 AND target=OLD.id||':'||OLD.version;
END;
CREATE TRIGGER IF NOT EXISTS feedback_on_revision AFTER UPDATE OF version ON private_memories
WHEN NEW.version!=OLD.version
BEGIN
 UPDATE agent_feedback SET removed=1 WHERE category='reply' AND bot||':private:'||owner=OLD.scope
 AND target=OLD.id||':'||OLD.version;
END;
"""

# Distinguish a completed check with no change (no report) from a cancelled or
# still-pending job. Retries, lease transfers and pauses never increment run.
OUTCOME_TRIGGER = """
CREATE TRIGGER IF NOT EXISTS agent_finish_stats AFTER UPDATE OF run ON agent_jobs
WHEN NEW.run=OLD.run+1
BEGIN
 INSERT OR IGNORE INTO agent_outcomes VALUES(NEW.bot,NEW.owner,NEW.id,OLD.run,NEW.updated,
 CASE WHEN NEW.reason IN ('source','service','timeout','invalid','budget','run_limit','') THEN NEW.reason ELSE 'other' END);
END;
"""

LABELS = {
    "brief": "研究报告尽量精简，保留关键数据、局限和引用。",
    "detail": "研究报告展开论证，注明依据与分歧。",
    "conclusion": "回答先给结论，再解释依据。",
    "concise": "回答简短，保留必要细节。",
    "service": "模型故障只合并汇总",
    "draft": "一般邮件改期只合并汇总",
    "avoid": "降低此来源的优先级",
    "deep": "这轮应当深度思考",
}
REPORT = re.compile(
    r"^(?:请|希望)?以后(?:的)?(?:研究)?报告(?:请|能)?(精简|短|简短|详细|长|具体)(?:一?点|一些)?[吧。！!]*$"
)
DEPTH = re.compile(
    r"^(?:刚才|刚刚|上次|上一轮|这个|上个)(?:那|这)?(?:个|次|条|一轮)?(?:问题|回答|回复|提问)?(?:应该|应当|需要|该|要)(?:认真|深入|深度)(?:思考|分析|推理|回答)[。！!]*$"
)
MUTE = re.compile(
    r"^(?:以后)?(这种|这类|这个|模型故障|服务故障|邮件改期)(?:通知|提醒)?(?:以后)?(?:别|不要|不用|无需)(?:再|给我)?单独(?:发|通知|推送|提醒|发给我)(?:了|我)?[。！!]*$"
)
SOURCE = re.compile(
    r"^(?:(https?://\S+?)\s+)?(?:这个|该|此)?(?:来源|网站|信源)(?:不太|不|没那么)(?:可靠|可信|靠谱)(?:[：: ]+(https?://\S+))?[。！!]*$"
)


def _hash(value):
    return hashlib.sha256(str(value).encode()).hexdigest()


def _scope(s):
    return s.bot_qq, s.owner_qq


def _table(c, name):
    return c.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)).fetchone()


def install(db):
    db.execute_script(SCHEMA)
    with closing(db.connect()) as c:
        if _table(c, "agent_jobs"):
            db.execute_script(OUTCOME_TRIGGER)
        if _table(c, "private_memories"):
            db.execute_script(FORGET)
        if _table(c, "gpt_tier_turns"):
            db.execute_script(TALLY)


def _enabled(c, s, flag="quality"):
    cfg = route(c, s)
    return bool(
        cfg
        and (cfg["bot"], cfg["owner"]) == _scope(s)
        and state(c, "features", "personal_agent", True)
        and preference(c, *_scope(s), flag)
    )


def _origin(url):
    return _hash(urlsplit(normalize_link_url(url)).hostname.lower().rstrip("."))


def low_trust(db, settings, url):
    try:
        digest = _origin(url)
    except (ValueError, TypeError, AttributeError):
        return False
    with closing(db.connect()) as c:
        return bool(
            _table(c, "agent_feedback")
            and _enabled(c, settings)
            and c.execute(
                "SELECT 1 FROM agent_feedback WHERE bot=? AND owner=? AND category='source' AND target=? AND removed=0",
                (*_scope(settings), digest),
            ).fetchone()
        )


def guidance(db, settings):
    """Fixed style vocabulary only. No untrusted text can enter a system prompt."""
    with closing(db.connect()) as c:
        if not _table(c, "agent_feedback") or not _enabled(c, settings):
            return ""
        choice = c.execute(
            "SELECT choice FROM agent_feedback WHERE bot=? AND owner=? AND category='report' AND removed=0 ORDER BY id DESC LIMIT 1",
            _scope(settings),
        ).fetchone()
        return LABELS.get(choice[0], "") if choice else ""


def digest_only(c, cfg):
    if not preference(c, cfg["bot"], cfg["owner"], "quality") or not _table(c, "agent_feedback"):
        return set()
    return {
        r[0]
        for r in c.execute(
            "SELECT choice FROM agent_feedback WHERE bot=? AND owner=? AND removed=0 AND category='quiet'",
            (cfg["bot"], cfg["owner"]),
        )
    }


def _quoted(c, s, req, kind):
    """Only the exact personal receipt can identify a notification or report."""
    if not req.reply_message_id:
        return
    row = c.execute(
        """SELECT p.* FROM personal_receipts r JOIN personal_packages p ON p.token=r.token
        WHERE p.bot=? AND p.owner=? AND p.kind=? AND r.mid=? AND p.created>?""",
        (*_scope(s), kind, str(req.reply_message_id), time.time() - DAY),
    ).fetchone()
    return row


DAY = 86400


def _source(c, s, req, match):
    url = match[1] or match[2]
    if match[1] and match[2]:
        raise ValueError("请每次指定一个来源。")
    if not url and (package := _quoted(c, s, req, "agent")):
        for report in c.execute(
            "SELECT source_key,sources FROM agent_reports WHERE bot=? AND owner=? AND job=?",
            (*_scope(s), package["source"]),
        ):
            if delivery_token(s, report["source_key"]) == package["token"]:
                data = json.loads(report["sources"])
                hosts = {_origin(d["url"]) for d in data if isinstance(d, dict) and d.get("url")}
                if len(hosts) == 1:
                    return next(iter(hosts))
                break
    if not url:
        raise ValueError("请指明一个公开网址，例如「这个来源不太可信 https://example.org」。")
    try:
        return _origin(url)
    except ValueError:
        raise ValueError("请使用不含凭据的公开网址。") from None


def _mute(c, s, req, match):
    if match[1] in ("模型故障", "服务故障"):
        return "service"
    if match[1] == "邮件改期":
        return "draft"
    if package := _quoted(c, s, req, "alert"):
        categories = {
            e[0]
            for e in c.execute(
                "SELECT category FROM personal_events WHERE bot=? AND owner=? AND token=? AND priority=1",
                (*_scope(s), package["token"]),
            )
        }
        if len(categories) == 1 and categories <= {"service", "draft"}:
            return next(iter(categories))
    raise ValueError(
        "请引用一条普通主动提醒，或明确说「模型故障提醒不用单独发」。紧急事项、已订阅通知与 DDL 不受影响。"
    )


def bind_turn(s, db, req, result, started):
    if not owner(s, req) or not result.receipts:
        return
    with closing(db.connect()) as c:
        if not _enabled(c, s) or not _table(c, "gpt_tier_turns"):
            return
        recent = c.execute(
            """SELECT id,at FROM gpt_tier_turns WHERE bot=? AND scope=? AND completed=1 AND requests>0 AND at>=?
          ORDER BY id DESC LIMIT 2""",
            (s.bot_qq, private_scope(s), started),
        ).fetchall()
    if len(recent) != 1:
        return
    with db.transaction() as c:
        c.executemany(
            "INSERT OR IGNORE INTO agent_turn_receipts VALUES(?,?,?,?,?)",
            [(*_scope(s), _hash(x), *recent[0]) for x in result.receipts],
        )


def _depth(c, s, req):
    if not _table(c, "gpt_tier_turns"):
        return None
    if req.reply_message_id:
        row = c.execute(
            "SELECT turn FROM agent_turn_receipts WHERE bot=? AND owner=? AND receipt=? AND at>?",
            (*_scope(s), _hash(req.reply_message_id), time.time() - DAY),
        ).fetchone()
        return row[0] if row else None
    row = c.execute(
        """SELECT id FROM gpt_tier_turns WHERE bot=? AND scope=? AND completed=1 AND requests>0 AND at>?
                     ORDER BY id DESC LIMIT 1""",
        (s.bot_qq, private_scope(s), time.time() - 900),
    ).fetchone()
    return row[0] if row else None


def _undo(c, s, memory, row):
    if row["category"] == "reply":
        ref, version = map(int, row["target"].split(":"))
        record = c.execute(
            "SELECT version FROM private_memories WHERE scope=? AND id=?", (memory.scope, ref)
        ).fetchone()
        if record and record["version"] == version:
            memory._record(c, "forget", item=ref, version=version)
        elif record:
            raise ValueError("这条偏好后来已修改，请在私人记忆中核对。")
    c.execute("UPDATE agent_feedback SET removed=1 WHERE id=? AND bot=? AND owner=?", (row["id"], *_scope(s)))


def undo(settings, db, memory, identifier):
    with db.transaction() as c:
        row = c.execute(
            "SELECT * FROM agent_feedback WHERE id=? AND bot=? AND owner=? AND removed=0",
            (identifier, *_scope(settings)),
        ).fetchone()
        if not row or not route(c, settings):
            raise ValueError("反馈不存在或已经撤销。")
        _undo(c, settings, memory, row)


def feedback(app, req):
    s, db = app.settings, app.db
    if not owner(s, req) or not req.message_id or req.attachments or req.forward_ids or req.share_cards:
        return
    text = req.text.strip()
    report = REPORT.fullmatch(text)
    quiet = MUTE.fullmatch(text)
    source = SOURCE.fullmatch(text)
    depth = DEPTH.fullmatch(text)
    styles = {
        "以后回答先说结论": "conclusion",
        "以后回答先给结论": "conclusion",
        "以后回答简短一点": "concise",
        "以后回答短一点": "concise",
    }
    style = styles.get(text.rstrip("。！!"))
    revert = text in ("撤销刚才的反馈", "撤销上一条反馈", "撤销刚才反馈")
    if not (report or quiet or source or depth or style or revert):
        return
    with db.transaction() as c:
        if not _enabled(c, s):
            return "反馈记录已暂停。"
        nonce = _hash(req.message_id)
        if c.execute(
            "SELECT 1 FROM agent_feedback WHERE bot=? AND owner=? AND nonce=?", (*_scope(s), nonce)
        ).fetchone():
            return "这条反馈已处理。"
        target = ""
        if revert:
            row = c.execute(
                "SELECT * FROM agent_feedback WHERE bot=? AND owner=? AND removed=0 ORDER BY id DESC LIMIT 1",
                _scope(s),
            ).fetchone()
            if not row:
                return "暂无可以撤销的反馈。"
            _undo(c, s, app.memory, row)
            category, choice = "undo", "undo"
        elif report:
            category, choice = "report", "detail" if report[1] in ("详细", "长", "具体") else "brief"
        elif quiet:
            category, choice = "quiet", _mute(c, s, req, quiet)
        elif source:
            category, choice, target = "source", "avoid", _source(c, s, req, source)
        elif depth:
            turn = _depth(c, s, req)
            if not turn:
                return "请引用需要纠正的近期私聊回复。"
            category, choice, target = "depth", "deep", str(turn)
        else:
            category, choice = "reply", style
        return _save_choice(c, app, nonce, category, choice, target)


def _save_choice(c, app, nonce, category, choice, target=""):
    """Persist a validated owner preference together with its linked memory."""
    s = app.settings
    revert = category == "undo"
    if category == "reply":
        identifier = app.memory._record(
            c, "create", kind="procedure", text=LABELS[choice], insert_only=True
        )
        if identifier is None:
            return "私人记忆中已保留相同偏好或候选，本次未改动。"
        version = c.execute(
            "SELECT version FROM private_memories WHERE scope=? AND id=?", (app.memory.scope, identifier)
        ).fetchone()[0]
        target = f"{identifier}:{version}"
    c.execute(
        "INSERT INTO agent_feedback(bot,owner,at,category,choice,target,nonce,removed) VALUES(?,?,?,?,?,?,?,?)",
        (*_scope(s), time.time(), category, choice, target, nonce, int(revert)),
    )
    return "已撤销上一条反馈。" if revert else "已记录反馈，可在「质量与反馈」中撤销。\n" + LABELS[choice]


FAILURES = {
    "timeout": "执行超时",
    "source": "资料未核验",
    "invalid": "内容格式或参数",
    "budget": "每日预算",
    "run_limit": "单轮限额",
    "service": "模型或来源不可用",
    "other": "其他异常",
}


def monday(stamp):
    today = datetime.fromtimestamp(stamp, ZONE).replace(hour=0, minute=0, second=0, microsecond=0)
    return int(today.timestamp() - today.weekday() * DAY)


def summarize(c, s, start, end):
    scope = _scope(s)
    jobs = Counter()
    for row in c.execute(
        "SELECT reason,count(*) FROM agent_outcomes WHERE bot=? AND owner=? AND at>=? AND at<? GROUP BY reason",
        (*scope, start, end),
    ):
        jobs[row[0]] = row[1]
    success = jobs.pop("", 0)
    n = success + sum(jobs.values())
    notes = []
    patterns = []
    turns = 0
    if _table(c, "gpt_tier_turns"):
        turns = c.execute(
            "SELECT coalesce(sum(n),0) FROM agent_daily_counts WHERE bot=? AND scope=? AND day>=? AND day<?",
            (s.bot_qq, private_scope(s), start, end),
        ).fetchone()[0]
    if _table(c, "gpt_tier_corrections"):
        patterns = [
            dict(r)
            for r in c.execute(
                """SELECT intent,correction,route,count(*) AS count FROM gpt_tier_corrections
                    WHERE bot=? AND owner=? AND scope=? AND at>=? AND at<? GROUP BY intent,correction,route ORDER BY count(*) DESC""",
                (*scope, private_scope(s), start, end),
            )
        ]
    votes = dict(
        c.execute(
            """SELECT category,count(*) FROM agent_feedback WHERE bot=? AND owner=?
        AND removed=0 AND at>=? AND at<? GROUP BY category""",
            (*scope, start, end),
        )
    )
    if votes.get("depth") or any(r["correction"] == "question" for r in patterns):
        notes.append("回放容易漏判的追问与分析请求，复测后再决定是否调整升档规则。")
    if any(r["correction"] == "operation" for r in patterns):
        notes.append("检查被当成闲聊或求问的操作，优先核对项目、时间和审批条件。")
    if any(r["correction"] == "casual" for r in patterns):
        notes.append("复查玩笑、反问和日常表达中的误升档。")
    if votes.get("source") or jobs.get("source"):
        notes.append("补查原始出处，核对来源可用性和发布日期。")
    if jobs.get("service") or jobs.get("timeout"):
        notes.append("检查连接与重试耗时，必要时缩小单个研究任务的资料范围。")
    if jobs.get("invalid"):
        notes.append("检查任务参数以及报告引用格式。")
    if votes.get("quiet"):
        notes.append("先查看晚报合并效果，再决定是否调整提醒上限。")
    return dict(
        start=start,
        end=end,
        completed=n,
        success=success,
        rate=success / n if n else None,
        failed_by_reason=[
            dict(reason=FAILURES.get(reason, "其他异常"), count=count) for reason, count in jobs.most_common()
        ],
        turns=turns,
        patterns=patterns,
        votes=votes,
        advice=notes,
    )


def collect_week(settings, db, now=None):
    now = time.time() if now is None else now
    current = monday(now)
    with db.transaction() as c:
        c.execute(
            "DELETE FROM agent_turn_receipts WHERE bot=? AND owner=? AND at<=?",
            (*_scope(settings), now - DAY),
        )
        c.execute(
            "DELETE FROM agent_outcomes WHERE bot=? AND owner=? AND at<?",
            (*_scope(settings), current - 53 * WEEK),
        )
        c.execute(
            "DELETE FROM agent_daily_counts WHERE bot=? AND scope=? AND day<?",
            (settings.bot_qq, private_scope(settings), current - 53 * WEEK),
        )
        if not _enabled(c, settings, "weekly_quality"):
            return
        c.execute(
            "DELETE FROM agent_weekly WHERE bot=? AND owner=? AND week<?",
            (*_scope(settings), current - 52 * WEEK),
        )
        last = c.execute(
            "SELECT max(week) FROM agent_weekly WHERE bot=? AND owner=?", _scope(settings)
        ).fetchone()[0]
        first = max(last + WEEK, current - 52 * WEEK) if last else current - WEEK
        for start in range(first, current, WEEK):
            stats = summarize(c, settings, start, start + WEEK)
            c.execute(
                "INSERT OR IGNORE INTO agent_weekly VALUES(?,?,?,?)",
                (*_scope(settings), start, json.dumps(stats, ensure_ascii=False)),
            )


def dashboard(c, s, offset=0):
    current = time.time()
    start = monday(current)
    scope = _scope(s)
    votes = [
        dict(id=r[0], at=r[1], category=r[2], label=LABELS[r[3]])
        for r in c.execute(
            "SELECT id,at,category,choice FROM agent_feedback WHERE bot=? AND owner=? AND removed=0 ORDER BY id DESC LIMIT 41 OFFSET ?",
            (*scope, offset),
        )
    ]
    settings = {k: preference(c, *scope, k) for k in ("quality", "weekly_quality")}
    previous = [
        json.loads(r["stats"])
        for r in c.execute(
            "SELECT stats FROM agent_weekly WHERE bot=? AND owner=? ORDER BY week DESC LIMIT 52", scope
        )
    ]
    checked = None
    for r in c.execute(
        """SELECT a.value, b.value FROM state a JOIN state b ON a.key=b.key
        WHERE a.namespace='gpt_intent_report' AND b.namespace='gpt_intent_review' AND a.key LIKE ?""",
        (f"{s.bot_qq}:{s.owner_qq}:%",),
    ):
        saved = json.loads(r[0])
        if saved["revision"] == json.loads(r[1])["revision"]:
            info = saved["report"]
            if not checked or info["at"] > checked["at"]:
                checked = {
                    k: info[k]
                    for k in ("samples", "recall", "casual_false_upgrade_rate", "operation_accuracy", "at")
                }
    return dict(
        settings=settings,
        previous=previous,
        current=summarize(c, s, start, current),
        benchmark=checked,
        votes=votes[:40],
        more=len(votes) > 40,
    )
