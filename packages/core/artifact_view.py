"""Read-only projections of one owner result. No unscoped library fallback."""

from __future__ import annotations

import asyncio
from contextlib import closing
import hashlib
import json
from pathlib import Path
import re
import time

from packages.core import agent_mode, owner_tools
from packages.core.document_outline import build_outline, pdf_bookmarks
from packages.core.document_text import MAX_PDF_PAGES, MAX_SIZE, PICTURES, ExtractionError, parse
from packages.core.pdf_delivery import name_for_export
from packages.core.personal_delivery import route, state
from packages.core.private_documents import MAX_HITS, VISIBLE, _keywords, _semantic_matches, _trigrams
from packages.core.private_hybrid import configured, options, private_scope
from packages.core.profile_memory import ProfileError, packed
from packages.core.semantic_memory import DIM, MODEL, terms
from scripts.sandbox_host import ALLOWED_OUTPUT, OUTPUT_BYTES

_UNAVAILABLE = "这份生成文件已失效或不在当前项目中，请到「工具与权限」核对。"
_LOCATION = re.compile(r"^第 (\d+) 页(.*)$")


def _check(condition):
    if not condition:
        raise ProfileError(_UNAVAILABLE, 409)


def _binding(c, s, aid, project, now, *, body=False):
    """Return a serializable permission snapshot. Never retain bytes or filenames in it."""
    _check(configured(s) and route(c, s) and isinstance(aid, str) and 0 < len(aid) <= 128)
    _check(type(project) is int and 0 <= project < 2**63)
    cfg = options(c, s)
    mode = agent_mode.current(c, s)
    scope = private_scope(s)
    _check(cfg["documents"] and mode["enabled"] and cfg["active"] in (0, project))
    _check(state(c, "features", "personal_agent", True) and state(c, "features", "chat", s.chat_enabled))
    row = c.execute(
        """SELECT a.name,a.created,a.expires,a.docs,length(a.body) AS size,e.digest,e.pages,e.policy,e.mode,e.pin"""
        + (",a.body" if body else ",CASE WHEN e.artifact IS NULL THEN a.body END AS body")
        + """ FROM owner_artifacts a LEFT JOIN owner_pdf_exports e ON e.artifact=a.id
        WHERE a.id=? AND a.scope=? AND a.expires>?""",
        (aid, scope, now),
    ).fetchone()
    _check(row and 0 < row["size"] <= MAX_SIZE)
    docs = json.loads(row["docs"])
    _check(isinstance(docs, list) and len(docs) <= 5)
    projects = set()
    source_names = []
    expiry = row["expires"]
    for ref in docs:
        _check(isinstance(ref, dict) and set(ref) == {"id", "version"})
        _check(all(type(n) is int and 0 < n < 2**63 for n in ref.values()))
        source = c.execute(
            f"""SELECT project,expires,name FROM private_documents d WHERE {VISIBLE}
                AND d.id=? AND d.version=? AND d.status='ready'""",
            (scope, now, ref["id"], ref["version"]),
        ).fetchone()
        _check(source)
        projects.add(source["project"])
        source_names.append(source["name"])
        if source["expires"] is not None:
            expiry = min(expiry, source["expires"])
    _check((projects - {0}) == ({project} if project else set()))
    ext = Path(row["name"]).suffix.lower()[1:]
    pages = []
    if ext == "pdf":
        _check(len(docs) == 1 and row["pages"] and row["digest"])
        name_for_export(row["name"])
        _check(source_names[0].lower().endswith(".pdf"))
        _check((row["policy"], row["mode"], row["pin"]) == (cfg["revision"], mode["revision"], cfg["active"]))
        pages = json.loads(row["pages"])
        _check(isinstance(pages, list) and 1 <= len(pages) <= MAX_PDF_PAGES)
        _check(all(type(p) is int and 1 <= p <= MAX_PDF_PAGES for p in pages))
        _check(pages == sorted(set(pages)))
        if body:
            _check(hashlib.sha256(row["body"]).hexdigest() == row["digest"])
    else:
        _check(row["pages"] is None and ALLOWED_OUTPUT.fullmatch(row["name"]) and row["size"] <= OUTPUT_BYTES)
        tools = owner_tools.policy(c, s)
        _check(tools["python"])
        if body and ext in PICTURES:
            signature = b"\x89PNG\r\n\x1a\n" if ext == "png" else b"\xff\xd8\xff"
            _check(row["body"].startswith(signature))
    snapshot = dict(
        id=aid,
        scope=scope,
        project=project,
        sources=docs,
        expires=expiry,
        pages=pages,
        policy=cfg["revision"],
        pin=cfg["active"],
        mode=mode["revision"],
        created=row["created"],
        size=row["size"],
        digest=row["digest"],
        format=ext,
    )
    if ext != "pdf":
        snapshot["tools"] = tools["revision"]
        # Sandbox outputs do not have a stored content digest. Bind resumed
        # calculations to the same bytes, even if a replacement has equal size.
        snapshot["digest"] = hashlib.sha256(row["body"]).hexdigest()
    return snapshot, row


def valid(c, settings, context, *, now=None):
    """For the initial request, render/search guards, and final delivery check."""
    try:
        ref = context.get("artifact", context)
        snapshot, _ = _binding(c, settings, ref["id"], ref["project"], time.time() if now is None else now)
        return (
            ref == snapshot
            and context.get("scope", snapshot["scope"]) == snapshot["scope"]
            and context.get("documents", snapshot["sources"]) == snapshot["sources"]
            and context.get("policy_revision", snapshot["policy"]) == snapshot["policy"]
            and context.get("project_pin", snapshot["pin"]) == snapshot["pin"]
            and context.get("mode_revision", snapshot["mode"]) == snapshot["mode"]
        )
    except (AttributeError, ValueError, TypeError, KeyError, ProfileError):
        return False


def _load(lib, aid, project):
    with closing(lib.db.connect()) as c:
        c.execute("BEGIN")
        lib._require(c)
        snapshot, row = _binding(c, lib.s, aid, project, lib.clock(), body=True)
        vectors = {}
        if snapshot["pages"] and getattr(lib.memory.semantic, "ready", False):
            # The only reusable source data are embeddings of identical chunks
            # on selected physical pages. Never search the full text index.
            for label, text, vector in c.execute(
                """SELECT location,body,vector FROM private_passages
                   WHERE doc=? AND model=? AND vector IS NOT NULL
                   AND substr(location,3,instr(location,' 页')-3)
                   IN (SELECT cast(value AS TEXT) FROM json_each(?))""",
                (snapshot["sources"][0]["id"], MODEL, packed(snapshot["pages"])),
            ):
                vectors[label, text] = vector
        return snapshot, row, vectors


class ArtifactView:
    """A single-turn view with no add/change methods and no access to parent bytes."""

    def __init__(self, lib, binding, doc, rows, outline, data):
        self.s, self.db, self.scope = lib.s, lib.db, lib.scope
        self.memory, self.clock = lib.memory, lib.clock
        self._lib = lib
        self._binding, self._doc, self._rows = binding, doc, rows
        self._data, self._outline = data, outline

    @property
    def artifact_context(self):
        return json.loads(packed(self._binding))

    def _require(self, c):
        cfg = self._lib._require(c)
        _check(valid(c, self.s, self._binding, now=self.clock()))
        return cfg

    def _authorize(self, doc):
        _check(all(doc.get(k) == self._doc[k] for k in ("artifact", "id", "version", "project")))
        with closing(self.db.connect()) as c:
            c.execute("BEGIN")
            self._require(c)

    def raw(self, doc, version):
        _check((doc, version) == (self._doc["id"], self._doc["version"]))
        self._authorize(self._doc)
        return self._doc["name"], self._data

    def parts(self, doc):
        self._authorize(doc)
        return [(label, text) for label, text, _ in self._rows]

    async def outline(self, doc):
        self._authorize(doc)
        return self._outline

    async def search(self, query, project, docs=()):
        _check(project == self._doc["project"] and len(docs) <= 1)
        doc = docs[0] if docs else self._doc
        self._authorize(doc)
        model = self.memory.semantic
        vector = None
        if getattr(model, "ready", False) and any(v for _, _, v in self._rows):
            encoded = await model._encode([query[:300]], 0.3)
            if encoded is not None and len(encoded):
                vector = encoded[0]
        ranked = await asyncio.to_thread(self._rank, query[:300], vector)
        self._authorize(doc)
        return ranked

    def _rank(self, query, vector):
        words, triples = set(_keywords(query)), _trigrams(query)
        cosines = {}
        if vector is not None:
            import numpy as np

            for i, (_, _, v) in enumerate(self._rows):
                if v and len(v) == DIM * 4:
                    cosines[i] = float(np.frombuffer(v, dtype="<f4") @ vector)
        strong = set(_semantic_matches(cosines))
        scores = []
        for i, (label, text, _) in enumerate(self._rows):
            full = label + " " + text
            matches = words & terms(full)
            exact = bool(query and query.casefold() in full.casefold())
            if not (matches or exact or i in strong):
                continue
            score = (
                0.1 * exact
                + 0.08 * len(matches) / max(1, len(words))
                + 0.06 * len(triples & _trigrams(full)) / max(1, len(triples))
                + 0.15 * max(0, cosines.get(i, 0) - 0.45)
            )
            scores.append((score, i))
        return [
            dict(self._doc, chunk=i + 1, location=self._rows[i][0], body=self._rows[i][1])
            for _, i in sorted(scores, key=lambda pair: -pair[0])[:MAX_HITS]
        ]


async def open_artifact(lib, artifact_id, project):
    """Open one existing output, including historical PDF exports. Never persist a second copy."""
    try:
        binding, row, vectors = await asyncio.to_thread(_load, lib, artifact_id, project)
        data, ext = row["body"], binding["format"]
        pages = binding["pages"]
        rows = []
        # Read the actual delivered copy even if all its pages are also indexed.
        # A stale page map must never make a parent passage available to the model.
        try:
            parsed = await parse(ext, data)
            clipped = parsed["truncated"]
            for loc, text in parsed["chunks"]:
                vector = None
                if pages:
                    match = _LOCATION.match(loc)
                    _check(match and 1 <= int(match[1]) <= len(pages))
                    original = f"第 {pages[int(match[1]) - 1]} 页"
                    vector = vectors.get((original + match[2], text))
                    loc = f"第 {match[1]} 页（原件{original}）" + match[2]
                rows.append((loc, text, vector))
        except ExtractionError:
            if ext not in PICTURES:
                raise
            clipped = True  # No text on a graph. Vision may still inspect the generated image.
        metadata = await pdf_bookmarks(data) if pages else {}
        if pages:
            _check(metadata["page_count"] == len(pages))
        parts = [(loc, text) for loc, text, _ in rows] if pages else []
        outline = await asyncio.to_thread(build_outline, parts, **metadata)
        outline["complete"] = not clipped
        for p, original in zip(outline["pages"], pages, strict=True):
            p["original"] = original
        src = binding["sources"][0] if binding["sources"] else {"id": 0, "version": 1}
        doc = dict(
            src,
            name=row["name"],
            size=len(data),
            uploaded=row["created"],
            expires=binding["expires"],
            artifact=artifact_id,
            sources=binding["sources"],
            status="ready",
            project=project,
            info="部分内容未能提取文字。" if clipped else "",
            progress=len(rows),
        )
        view = ArtifactView(lib, binding, doc, rows, outline, data)
        view._authorize(doc)
        return view, json.loads(packed(doc))
    except (TypeError, KeyError, ValueError, TimeoutError, OSError) as exc:
        raise ProfileError(_UNAVAILABLE, 409) from exc
