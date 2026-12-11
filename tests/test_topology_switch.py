import pytest
from deploy import manifest


def model(combined):
    optional = manifest.OPTIONAL_V2 if combined else manifest.OPTIONAL
    roles = manifest.ROLES if combined else manifest.OLD_ROLES
    return {r: {"image": r, "profiles": [optional[r]] if r in optional else []} for r in roles}


@pytest.mark.parametrize("reverse", [True, False])
def test_job_ownership_handoff_is_ordered_and_reversible(tmp_path, monkeypatch, reverse):
    monkeypatch.setattr(manifest, "STORE", tmp_path)
    monkeypatch.setattr(manifest, "POINTER", tmp_path / "pointers.json")
    old, new = ("combined", "separate") if reverse else ("separate", "combined")
    manifest.point(old, new)
    monkeypatch.setattr(manifest, "check", lambda p: model(p.name == "combined"))
    monkeypatch.setattr(manifest, "active_optional", lambda r: False)
    events = []
    monkeypatch.setattr(manifest, "retire", lambda p, r: events.append(("stop", set(r))))
    monkeypatch.setattr(manifest, "start", lambda p, r: events.append(("start", set(r))))
    manifest.activate(new)
    singles = {"steam", "ddl", "maintenance", "hltv-mcp"}
    assert events == ([("stop", {"worker"}), ("start", singles)] if reverse
                      else [("stop", singles), ("start", {"worker"})])
    assert manifest.pointer()["current"] == new


def test_partial_activation_drops_worker_before_restoring_producers(tmp_path, monkeypatch):
    monkeypatch.setattr(manifest, "STORE", tmp_path)
    monkeypatch.setattr(manifest, "POINTER", tmp_path / "pointers.json")
    manifest.point("old", "earlier")
    monkeypatch.setattr(manifest, "check", lambda p: model(p.name == "new"))
    monkeypatch.setattr(manifest, "active_optional", lambda r: False)
    events = []
    monkeypatch.setattr(manifest, "retire", lambda p, r: events.append(("stop", set(r))))

    def start(path, roles):
        events.append(("start", set(roles)))
        if path.name == "new":
            raise RuntimeError("fixture not ready")
    monkeypatch.setattr(manifest, "start", start)
    with pytest.raises(RuntimeError):
        manifest.activate("new")
    assert events[-2:] == [("stop", {"worker"}), ("start", {"steam", "ddl", "maintenance", "hltv-mcp"})]
    assert manifest.pointer()["current"] == "old"
