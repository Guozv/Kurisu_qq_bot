import pytest

from deploy import manifest


def test_activation_updates_only_changed_running_roles(tmp_path, monkeypatch):
    monkeypatch.setattr(manifest, "STORE", tmp_path)
    monkeypatch.setattr(manifest, "POINTER", tmp_path / "pointers.json")
    manifest.point("old", "earlier")
    for name in ("old", "new"):
        (tmp_path / name).mkdir()
    a = {r: {"image": r} for r in manifest.ROLES}
    b = {**a, "qqbot": {"image": "changed"}, "speech": {"image": "optional"}}
    monkeypatch.setattr(manifest, "check", lambda path: a if path.name == "old" else b)
    monkeypatch.setattr(manifest, "active_optional", lambda _: False)
    starts = []
    monkeypatch.setattr(manifest, "start", lambda path, roles: starts.append((path.name, set(roles))))
    manifest.activate("new", dry=True)
    assert not starts and manifest.pointer()["current"] == "old"
    manifest.activate("new")
    assert starts == [("new", {"qqbot"})]
    assert manifest.pointer() == {"current": "new", "previous": "old"}


def test_failed_switch_restores_roles_and_preserves_pointer(tmp_path, monkeypatch):
    monkeypatch.setattr(manifest, "STORE", tmp_path)
    monkeypatch.setattr(manifest, "POINTER", tmp_path / "pointers.json")
    manifest.point("old", "earlier")
    monkeypatch.setattr(manifest, "check", lambda path: {r: path.name if r == "hltv-mcp" else r for r in manifest.ROLES})
    calls = []

    def start(path, roles):
        calls.append((path.name, set(roles)))
        if path.name == "new":
            raise RuntimeError("unhealthy")

    monkeypatch.setattr(manifest, "start", start)
    with pytest.raises(RuntimeError, match="unhealthy"):
        manifest.activate("new")
    assert calls == [("new", {"hltv-mcp"}), ("old", {"hltv-mcp"})]
    assert manifest.pointer() == {"current": "old", "previous": "earlier"}
