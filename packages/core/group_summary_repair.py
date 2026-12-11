import collections
import json
import re

SOURCE = "成员原话回退，非事实总结"
LABEL = "成员原话（未经核实）"
KEYS = {"source", "previous_summary", "member_quotes"}
GROUP = re.compile(r"[1-9]\d*:group:[1-9]\d*\Z")

def wrapper(text):
    try:
        obj = json.loads(text)
    except (ValueError, TypeError, RecursionError):
        return None
    if (isinstance(obj, dict) and set(obj) == KEYS and obj["source"] == SOURCE
            and isinstance(obj["previous_summary"], str)
            and isinstance(obj["member_quotes"], list)
            and len(obj["member_quotes"]) <= 2
            and all(isinstance(q, str) and len(q) <= 220 for q in obj["member_quotes"])):
        return obj
    return None

def convert(raw, counts):
    if not raw:
        return raw
    def review():
        counts["review_scopes"] += 1
        return raw
    if len(raw) > 16000:
        return review()
    try:
        doc = json.loads(raw)
    except (ValueError, TypeError, RecursionError):
        return review()
    if not isinstance(doc, dict) or type(doc.get("version")) is not int or doc["version"] != 1:
        return review()
    members = doc.get("members")
    if not isinstance(members, list) or len(members) > 20 or not isinstance(doc.get("unattributed", ""), str):
        return review()
    if SOURCE in doc.get("unattributed", ""):
        return review()
    seen = set()
    changes = trunc = 0
    for m in members:
        if not isinstance(m, dict):
            return review()
        sid, text = m.get("speaker_id"), m.get("summary")
        if type(sid) is not int or sid < 1 or sid in seen or not isinstance(text, str):
            return review()
        seen.add(sid)
        if text.startswith(LABEL + "\n"):
            continue
        node = wrapper(text)
        if node is None:
            if SOURCE in text or '"previous_summary"' in text:
                counts["review_members"] += 1   # Keep this leaf verbatim; exclude it from rendering.
            continue
        newest = []
        for _ in range(8):
            for q in reversed(node["member_quotes"]):
                q = " ".join(q.split()).strip()[:220]
                if q and q not in newest:
                    newest.append(q)
            older = node["previous_summary"]
            node = wrapper(older)
            if node is None:
                if older:
                    trunc += 1       # Unverified legacy prefix; never attach it as a fact.
                break
        else:
            trunc += 1
        # Rebuild only from explicit member_quotes, with the enclosing member's own ID.
        if not newest:
            return review()
        m["summary"] = LABEL + "\n" + "\n".join("「" + q + "」" for q in reversed(newest[:2]))
        changes += 1
    if not changes:
        return raw
    out = json.dumps(doc, ensure_ascii=False, separators=(",", ":"))
    if len(out) > 4000:
        return review()
    counts["changed_members"] += changes
    counts["old_prefixes_skipped"] += trunc
    return out

def migrate(con, apply=False):
    counts = collections.Counter()
    con.execute("BEGIN IMMEDIATE" if apply else "BEGIN")
    try:
        for scope, old in con.execute("SELECT scope,summary FROM conversations WHERE scope LIKE '%:group:%'").fetchall():
            if not GROUP.fullmatch(scope):
                continue
            counts["groups"] += 1
            new = convert(old, counts)
            if new == old:
                continue
            counts["changed_groups"] += 1
            if apply:
                hit = con.execute("UPDATE conversations SET summary=? WHERE scope=? AND summary=?",
                                  (new, scope, old)).rowcount
                if hit != 1:
                    raise RuntimeError("snapshot changed")
        con.commit() if apply else con.rollback()
    except BaseException:
        con.rollback()
        raise
    return dict(counts)
