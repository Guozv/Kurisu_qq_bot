"""Owner-only temporary files and project documents. No group SQL or global document cache."""

from __future__ import annotations

import asyncio
import hashlib
import json
import re
import secrets
import unicodedata
from contextlib import closing
from statistics import median

from packages.core.document_text import MAX_SIZE, SUPPORTED, ExtractionError, parse
from packages.core.private_hybrid import owner, options
from packages.core.profile_memory import ProfileError, number, state
from packages.core.semantic_memory import DIM, MODEL, terms

SCHEMA = """
CREATE TABLE IF NOT EXISTS private_documents(
 id INTEGER PRIMARY KEY AUTOINCREMENT, scope TEXT NOT NULL, project INTEGER NOT NULL,
 name TEXT NOT NULL, size INTEGER NOT NULL, body BLOB NOT NULL, uploaded REAL NOT NULL,
 expires REAL, version INTEGER NOT NULL DEFAULT 1, status TEXT NOT NULL DEFAULT 'queued',
 progress INTEGER NOT NULL DEFAULT 0, info TEXT NOT NULL DEFAULT '', lease TEXT DEFAULT '',
 until_at REAL DEFAULT 0, reply TEXT NOT NULL DEFAULT '');
CREATE INDEX IF NOT EXISTS doc_scope ON private_documents(scope, project, expires);
CREATE TABLE IF NOT EXISTS private_outlines(
 doc INTEGER PRIMARY KEY REFERENCES private_documents(id) ON DELETE CASCADE,
 version INTEGER NOT NULL, outline TEXT NOT NULL);
CREATE TRIGGER IF NOT EXISTS invalidate_outline AFTER UPDATE OF version ON private_documents
 WHEN OLD.version!=NEW.version BEGIN DELETE FROM private_outlines WHERE doc=OLD.id; END;
CREATE TABLE IF NOT EXISTS private_imports(
 scope TEXT NOT NULL, source TEXT NOT NULL, doc INTEGER, PRIMARY KEY(scope,source));
CREATE TABLE IF NOT EXISTS private_passages(
 id INTEGER PRIMARY KEY, doc INTEGER NOT NULL REFERENCES private_documents(id) ON DELETE CASCADE,
 location TEXT NOT NULL, body TEXT NOT NULL, model TEXT, vector BLOB);
CREATE INDEX IF NOT EXISTS passage_doc ON private_passages(doc,id);
CREATE VIRTUAL TABLE IF NOT EXISTS private_passage_fts USING fts5(tokens);
CREATE TRIGGER IF NOT EXISTS passage_expire AFTER DELETE ON private_passages BEGIN
 DELETE FROM private_passage_fts WHERE rowid=OLD.id;
END;
CREATE TRIGGER IF NOT EXISTS doc_expire AFTER DELETE ON private_documents BEGIN
 UPDATE private_imports SET doc=NULL WHERE doc=OLD.id AND scope=OLD.scope;
END;
"""
FIELDS = "id,name,project,version,size,status,expires,uploaded,progress,info"
VISIBLE = """d.scope=? AND (d.expires IS NULL OR d.expires>?)
 AND (d.project=0 OR EXISTS (SELECT 1 FROM private_projects p
 WHERE p.id=d.project AND p.scope=d.scope AND p.status='active'))"""
EXPLICIT = re.compile(r"(?:文件|资料|文档|论文)\s*[#＃]\s*(\d{1,18})")
MORE = re.compile(r"\s*(?:[,，、]|和|以及|与|跟)\s*[#＃]\s*(\d{1,18})")
MAX_HITS = 5


def safe_name(name):
    if not isinstance(name, str):
        raise ProfileError("缺少文件名。")
    name = unicodedata.normalize("NFKC", name).strip()
    if (
        not 1 < len(name) <= 160
        or name.startswith(".")
        or "." not in name
        or name.rsplit(".", 1)[-1].lower() not in SUPPORTED
        or any(unicodedata.category(ch).startswith("C") for ch in name)
        or re.search(r"[/\\:]|\[CQ", name, re.I)
    ):
        raise ProfileError("请检查文件名与文件类型。支持 PDF、Office 开放格式、文本、代码、表格和图片。")
    return name


def _tokens(s):
    return sorted({t for t in terms(s) if t.isalnum() and len(t) <= 64})


# Keep stored bigrams compatible with existing FTS5 rows. Avoid treating ordinary
# question words ("需要", "多少"...) as evidence for a topic in a longer query.
_QUESTION = re.compile(
    r"(?:知识库|资料|文档|文件)(?:里|中)(?:的|说|提到)?|"
    r"需要|应该|怎么|如何|哪[个些里儿]|什么|多少|多久|知道|请问|时候|是否|能否|可以|一下|帮我|请帮|在[哪何]"
)


def _keywords(query):
    words = _tokens(_QUESTION.sub(" ", query))
    return (words or _tokens(query))[:50]


def _trigrams(text):
    return {run[i : i + 3] for run in re.findall(r"[\u3400-\u9fff]{3,}", text) for i in range(len(run) - 2)}


def _semantic_matches(scores):
    """Retain strong evidence, plus distinctive neighbors inside the selected project."""
    if not scores:
        return []
    ordered = sorted(scores, key=scores.get, reverse=True)
    peak = scores[ordered[0]]
    # A tiny set cannot establish a background similarity. Never force a nearest
    # neighbor for an unrelated question. Limit softer matches to a tight cluster.
    cutoff = 0.58
    if len(scores) >= 8 and peak >= 0.52:
        cutoff = min(cutoff, max(0.50, peak - 0.07, median(scores.values()) + 0.10))
    return [
        pid for i, pid in enumerate(ordered[:60]) if scores[pid] >= 0.58 or (i < 3 and scores[pid] >= cutoff)
    ]


class Library:
    def __init__(self, memory):
        self.memory = memory
        self.s, self.db, self.scope = memory.settings, memory.db, memory.scope
        self.clock = memory.clock
        self.wake = asyncio.Event()
        self.db.execute_script(SCHEMA)

    def _require(self, c, *, manage=False):
        self.memory._require()
        cfg = options(c, self.s)
        if not manage and (not cfg["documents"] or not state(c, "features", "personal_agent", True)):
            raise ProfileError("私人知识库或个人助手已暂停。", 403)
        return cfg

    def _visible(self):
        return self.scope, self.clock()

    def _get(self, c, doc, version=None, *, body=False, manage=False):
        self._require(c, manage=manage)
        where = "d.scope=? AND (d.expires IS NULL OR d.expires>?)" if manage else VISIBLE
        row = c.execute(
            f"SELECT {FIELDS}{',body' if body else ''} FROM private_documents d WHERE {where} AND d.id=?",
            (*self._visible(), number(doc)),
        ).fetchone()
        if not row:
            raise ProfileError("找不到文件，可能已过期、已删除或项目已归档。", 404)
        if version is not None and (type(version) is not int or row["version"] != version):
            raise ProfileError("文件版本已更新，请刷新。", 409)
        return dict(row)

    def add(self, name, data, *, project=0, permanent=False, source="", reply=""):
        name = safe_name(name)
        if not isinstance(data, bytes) or not 0 < len(data) <= MAX_SIZE:
            raise ProfileError("请上传 20 MiB 以内的非空文件。", 413)
        if type(permanent) is not bool:
            raise ProfileError("保存方式无效。")
        now = self.clock()
        with self.db.transaction() as c:
            self._require(c)
            pid = self.memory._project(c, project)
            digest = hashlib.sha256(source.encode()).hexdigest() if source else None
            if digest:
                prior = c.execute(
                    "SELECT doc FROM private_imports WHERE scope=? AND source=?", (self.scope, digest)
                ).fetchone()
                if prior:
                    if not prior[0]:
                        raise ProfileError("文件已清理，请重新发送。")
                    return self._get(c, prior[0])
            c.execute("DELETE FROM private_documents WHERE scope=? AND expires<=?", (self.scope, now))
            doc = c.execute(
                """INSERT INTO private_documents(scope,project,name,size,body,uploaded,expires,reply)
                          VALUES(?,?,?,?,?,?,?,?)""",
                (self.scope, pid, name, len(data), data, now, None if permanent else now + 86400, str(reply)),
            ).lastrowid
            if digest:
                c.execute("INSERT INTO private_imports VALUES(?,?,?)", (self.scope, digest, doc))
            row = self._get(c, doc)
        self.wake.set()
        return row

    def raw(self, doc, version):
        if type(version) is not int:
            raise ProfileError("请确认版本。")
        with closing(self.db.connect()) as c:
            r = self._get(c, doc, version, body=True)
            return r["name"], r["body"]

    def valid(self, docs):
        with closing(self.db.connect()) as c:
            return self.check(c, docs)

    def check(self, c, docs):
        try:
            for item in docs:
                self._get(c, item["id"], item["version"])
            return True
        except (ProfileError, TypeError, KeyError):
            return False

    def change(self, doc, version, action, project=None):
        if type(version) is not int:
            raise ProfileError("请确认文件版本。", 409)
        with self.db.transaction() as c:
            row = self._get(c, doc, version, manage=action == "delete")
            if action == "delete":
                c.execute("DELETE FROM private_documents WHERE id=? AND scope=?", (doc, self.scope))
                return
            if action not in ("save", "move", "parse") or (action == "move" and project is None):
                raise ProfileError("请指定正确的文件操作。")
            pid = row["project"] if project is None else self.memory._project(c, project)
            if action == "parse":
                c.execute("DELETE FROM private_passages WHERE doc=?", (doc,))
                c.execute(
                    "UPDATE private_documents SET status='queued',progress=0,info='' WHERE id=?", (doc,)
                )
            c.execute(
                """UPDATE private_documents SET project=?,expires=?,version=version+1,lease='',until_at=0,
                      status=CASE WHEN status='running' THEN 'queued' ELSE status END WHERE id=?""",
                (pid, None if action == "save" else row["expires"], doc),
            )
            self.wake.set()
            return self._get(c, doc)

    def resolve(self, req):
        """Only explicit IDs, original QQ message IDs or unambiguous exact file names."""
        if not owner(self.s, req):
            return []
        with closing(self.db.connect()) as c:
            self._require(c)
            ids = []
            for first in EXPLICIT.finditer(req.text):
                ids.append(int(first[1]))
                end = first.end()
                while more := MORE.match(req.text, end):
                    ids.append(int(more[1]))
                    end = more.end()
            if not ids and req.reply_message_id:
                ids = [
                    r[0]
                    for r in c.execute(
                        f"SELECT id FROM private_documents d WHERE {VISIBLE} AND reply=?",
                        (*self._visible(), str(req.reply_message_id)),
                    )
                ]
            if not ids:
                # A result may share its filename with a source. Only an explicit
                # document number may change a quote or result focus into a grant
                # for that source, even in routes that run before document chat.
                refs = getattr(req, "_file_focus", {}).get("refs", ())
                if req.reply_message_id or any(ref["kind"] == "artifact" for ref in refs):
                    return []
                # Do not grant access to report.csv when project-report.csv was named.
                # Keep only the longest explicitly named span, including Chinese names.
                text = req.text.casefold()
                spans = []
                for row in c.execute(
                    f"SELECT id,name FROM private_documents d WHERE {VISIBLE}", self._visible()
                ):
                    key = row["name"].casefold()
                    if key not in text:
                        continue
                    for part in re.finditer(
                        r"(?<![a-z0-9._/-])" + re.escape(key) + r"(?![a-z0-9._/-])", text
                    ):
                        spans.append((part.start(), part.end(), row))
                matches = []
                last_end = 0
                for start, end, row in sorted(spans, key=lambda v: (v[0], -v[1])):
                    if start < last_end:
                        continue
                    if sum((i, j) == (start, end) for i, j, _ in spans) > 1:
                        raise ProfileError("有同名文件，请指定文件编号。")
                    last_end = end
                    if row not in matches:
                        matches.append(row)
                    if len(matches) > 5:
                        raise ProfileError("一次最多指定 5 个文件。")
                ids = [r["id"] for r in matches]
            if len(ids) > 5:
                raise ProfileError("一次最多指定 5 个文件。")
            return [self._get(c, i) for i in dict.fromkeys(ids)]

    def list(self, project=None, offset=0, *, manage=False):
        with closing(self.db.connect()) as c:
            cfg = self._require(c, manage=manage)
            where = VISIBLE
            args = list(self._visible())
            if manage:
                where = "d.scope=? AND (d.expires IS NULL OR d.expires>?)"
            if project is not None:
                where += " AND project=?"
                args.append(self.memory._project(c, project, archived=manage))
            total = c.execute(f"SELECT count(*) FROM private_documents d WHERE {where}", args).fetchone()[0]
            rows = c.execute(
                f"SELECT {FIELDS} FROM private_documents d WHERE {where} ORDER BY uploaded DESC,id DESC LIMIT 30 OFFSET ?",
                (*args, offset),
            )
            return dict(
                items=[dict(r) for r in rows], total=total, enabled=cfg["documents"], revision=cfg["revision"]
            )

    def preview(self, doc, version, offset):
        with closing(self.db.connect()) as c:
            c.execute("BEGIN")
            row = self._get(c, doc, version)
            items = [
                dict(r)
                for r in c.execute(
                    "SELECT location,body FROM private_passages WHERE doc=? ORDER BY id LIMIT 11 OFFSET ?",
                    (doc, offset),
                )
            ]
            return dict(file=row, items=items[:10], more=len(items) > 10)

    def _expire(self):
        now = self.clock()
        with closing(self.db.connect()) as c:
            self.memory._require()
            if not c.execute(
                "SELECT 1 FROM private_documents WHERE scope=? AND expires<=? LIMIT 1", (self.scope, now)
            ).fetchone():
                return
        with self.db.transaction() as c:
            c.execute("DELETE FROM private_documents WHERE scope=? AND expires<=?", (self.scope, now))

    def _claim(self, ref=None):
        self._expire()
        now = self.clock()
        with closing(self.db.connect()) as c:
            self._require(c)
            due = c.execute(
                "SELECT 1 FROM private_documents WHERE scope=? AND (expires<=? OR status='queued' OR (status='running' AND until_at<=?)) LIMIT 1",
                (self.scope, now, now),
            ).fetchone()
            if not due:
                return
        with self.db.transaction() as c:
            c.execute("DELETE FROM private_documents WHERE scope=? AND expires<=?", (self.scope, now))
            self._require(c)
            selected = " AND d.id=? AND d.version=?" if ref else ""
            args = (ref["id"], ref["version"]) if ref else ()
            item = c.execute(
                f"""SELECT id,name,version,body FROM private_documents d WHERE {VISIBLE}{selected}
                AND (status='queued' OR (status='running' AND until_at<=?)) ORDER BY uploaded,id LIMIT 1""",
                (*self._visible(), *args, now),
            ).fetchone()
            if not item:
                return
            lease = secrets.token_hex(12)
            c.execute(
                "UPDATE private_documents SET status='running',lease=?,until_at=? WHERE id=?",
                (lease, now + 120, item["id"]),
            )
            return dict(item), lease

    def _finish(self, item, lease, result, error):
        rows = [
            (item["id"], name, body, " ".join(_tokens(name + " " + body)))
            for name, body in result.get("chunks", ())
        ]
        with self.db.transaction() as c:
            self._require(c)
            if not c.execute(
                f"""UPDATE private_documents AS d SET status=?,info=?,lease='',until_at=0
            WHERE {VISIBLE} AND d.id=? AND version=? AND lease=?""",
                (
                    "ready" if rows else "failed",
                    error or ("内容较长，部分未索引。" if result.get("truncated") else ""),
                    *self._visible(),
                    item["id"],
                    item["version"],
                    lease,
                ),
            ).rowcount:
                return False
            c.execute("DELETE FROM private_passages WHERE doc=?", (item["id"],))
            for doc, name, body, tokens in rows:
                idx = c.execute(
                    "INSERT INTO private_passages(doc,location,body) VALUES(?,?,?)", (doc, name, body)
                ).lastrowid
                c.execute("INSERT INTO private_passage_fts(rowid,tokens) VALUES(?,?)", (idx, tokens))
            c.execute("UPDATE private_documents SET progress=? WHERE id=?", (len(rows), item["id"]))
        return True

    async def parse_one(self, ref=None):
        """Parse only a selected upload during foreground chat, or the next queued item."""
        task = await asyncio.to_thread(self._claim, ref)
        if not task:
            return False
        item, lease = task
        result, error = {}, ""
        try:
            result = await parse(item["name"].rsplit(".", 1)[1].lower(), item["body"])
        except ExtractionError as e:
            error = str(e)
        return await asyncio.to_thread(self._finish, item, lease, result, error)

    async def tick(self):
        try:
            task = await self.parse_one()
            from packages.core.document_agent import index_next
            indexed = await index_next(self)
            saved = await self.embed()
            return bool(task or saved or indexed)
        except ProfileError:
            return False

    async def loop(self, foreground):
        import logging

        while True:
            self.wake.clear()
            try:
                if foreground():
                    await asyncio.to_thread(self._expire)
                elif await self.tick():
                    await asyncio.sleep(0.2)
                    continue
            except Exception as e:
                logging.getLogger(__name__).warning("Document task interrupted (%s)", type(e).__name__)
            try:
                await asyncio.wait_for(self.wake.wait(), timeout=8)
            except TimeoutError:
                pass

    async def embed(self):
        model = self.memory.semantic
        if not getattr(model, "ready", False):
            return 0

        def pending():
            with closing(self.db.connect()) as c:
                self._require(c)
                return c.execute(
                    f"""SELECT p.id,p.location,p.body,d.version,d.id AS doc FROM private_passages p
                 JOIN private_documents d ON d.id=p.doc WHERE {VISIBLE} AND (p.model IS NULL OR p.model!=?)
                 ORDER BY d.uploaded DESC,p.id LIMIT 8""",
                    (*self._visible(), MODEL),
                ).fetchall()

        rows = await asyncio.to_thread(pending)
        if not rows:
            return 0
        vectors = await model._encode([r["location"] + " " + r["body"] for r in rows], 2)
        if vectors is None or len(rows) != len(vectors):
            return 0

        def save():
            saved = 0
            with self.db.transaction() as c:
                self._require(c)
                for row, v in zip(rows, vectors, strict=True):
                    raw = v.astype("<f4").tobytes()
                    if len(raw) == DIM * 4 and 0.999 <= float(v @ v) <= 1.001:
                        saved += c.execute(
                            f"""UPDATE private_passages SET model=?,vector=? WHERE id=? AND doc IN
                         (SELECT id FROM private_documents d WHERE {VISIBLE} AND id=? AND version=?)""",
                            (MODEL, raw, row["id"], *self._visible(), row["doc"], row["version"]),
                        ).rowcount
            return saved

        return await asyncio.to_thread(save)

    async def search(self, query, project, docs=()):
        vector = None
        model = self.memory.semantic
        if getattr(model, "ready", False):
            matrix = await model._encode([query[:300]], 0.3)
            if matrix is not None and len(matrix):
                vector = matrix[0]
        return await asyncio.to_thread(self._search, query, project, docs, vector)

    def _search(self, query, project, docs, vector):
        with closing(self.db.connect()) as c:
            c.execute("BEGIN")
            self._require(c)
            where = VISIBLE + " AND d.status='ready'"
            args = list(self._visible())
            if docs:
                if not self.check(c, docs):
                    raise ProfileError("指定的资料已失效。", 409)
                where += " AND d.id IN (SELECT value FROM json_each(?))"
                args.append(json.dumps([d["id"] for d in docs]))
            else:
                where += " AND d.project=?"
                args.append(self.memory._project(c, project))
            tokens = _keywords(query)
            base = " FROM private_passages p JOIN private_documents d ON d.id=p.doc "
            candidates = {}
            if tokens:
                expr = " OR ".join('"' + token + '"' for token in tokens)
                rows = c.execute(
                    f"""SELECT p.id{base}JOIN private_passage_fts f ON f.rowid=p.id
                    WHERE {where} AND private_passage_fts MATCH ? ORDER BY rank LIMIT 100""",
                    (*args, expr),
                )
                for i, r in enumerate(rows):
                    candidates[r[0]] = 1 / (10 + i)
            cosines = {}
            if vector is not None:
                import numpy as np

                rows = c.execute(
                    f"SELECT p.id,p.vector{base}WHERE {where} AND p.model=? ORDER BY p.id DESC LIMIT 10000",
                    (*args, MODEL),
                )
                for row in rows:
                    cosines[row[0]] = float(np.frombuffer(row[1], dtype="<f4") @ vector)
                for i, pid in enumerate(_semantic_matches(cosines)):
                    candidates[pid] = candidates.get(pid, 0) + 1 / (10 + i)
            for item in docs:
                for i, r in enumerate(
                    c.execute(
                        "SELECT id FROM private_passages WHERE doc=? ORDER BY id LIMIT 3", (item["id"],)
                    )
                ):
                    candidates.setdefault(r[0], 0.001 / (i + 1))
            if not candidates:
                return []
            rows = c.execute(
                f"""SELECT d.id,d.version,d.name,d.project,p.location,p.body,p.id AS chunk
                    {base} WHERE {where} AND p.id IN (SELECT value FROM json_each(?))""",
                (*args, json.dumps(list(candidates))),
            )

            kw = set(tokens)
            triples = _trigrams(query)
            ranked = []
            for r in rows:
                text = r["location"] + " " + r["body"]
                exact = query.casefold() in text.casefold()
                shared = kw & terms(text)
                cosine = cosines.get(r["chunk"])
                # A single incidental Chinese bigram in a longer question is weak
                # evidence when the actual embedding also disagrees.
                if (
                    not docs
                    and not exact
                    and cosine is not None
                    and cosine < 0.42
                    and len(kw) >= 3
                    and len(shared) == 1
                    and re.fullmatch(r"[\u3400-\u9fff]{2}", next(iter(shared)))
                ):
                    continue
                score = (
                    candidates[r["chunk"]]
                    + 0.08 * len(shared) / max(1, len(kw))
                    + 0.06 * len(triples & _trigrams(text)) / max(1, len(triples))
                    + 0.15 * max(0.0, (cosine or 0.0) - 0.45)
                    + 0.1 * exact
                )
                ranked.append((score, r))
            ordered = [row for _, row in sorted(ranked, key=lambda item: item[0], reverse=True)]
            picked = []
            if docs:
                for d in docs:
                    first = next((r for r in ordered if r["id"] == d["id"]), None)
                    if first:
                        picked.append(first)
            for r in ordered:
                if len(picked) >= MAX_HITS:
                    break
                if r not in picked:
                    picked.append(r)
            return [dict(r) for r in picked]
