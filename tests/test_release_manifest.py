import pytest

from deploy import manifest


def test_activation_updates_only_changed_running_roles(tmp_path, monkeypatch):
    monkeypatch.setattr(manifest, "STORE", tmp_path)
    monkeypatch.setattr(manifest, "POINTER", tmp_path / "pointers.json")
    manifest.point("old", "earlier")
    for name in ("old", "new"):
        (tmp_path / name).mkdir()
    a = {r: {"image": r, "profiles": [manifest.OPTIONAL[r]] if r in manifest.OPTIONAL else []}
         for r in manifest.OLD_ROLES}
    b = {**a, "qqbot": {"image": "changed"}, "speech": {**a["speech"], "image": "optional"}}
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
    monkeypatch.setattr(manifest, "check", lambda path: {r: {"image": path.name if r == "hltv-mcp" else r} for r in manifest.OLD_ROLES})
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


def test_separate_search_credentials_bind_only_to_chat_runtime(tmp_path, monkeypatch):
    monkeypatch.setattr(manifest, "ROOT", tmp_path)
    bind = dict(type="bind", source=str(tmp_path / "secrets/kurisu-search"), target="/app/secrets/kurisu-search")
    service = dict(volumes=[bind], environment={"CHATGPT_SEARCH_ENABLED":"true"})
    manifest._search_mount("qqbot", service)
    manifest._search_mount("qqbot", {})  # rollback to a version without the feature
    with pytest.raises(ValueError, match="missing"):
        manifest._search_mount("qqbot", dict(service,volumes=[]))
    for role in ("worker", "gmail", "chatgpt-web"):
        with pytest.raises(ValueError, match="invalid"):
            manifest._search_mount(role, service)
    for invalid in (dict(bind, read_only=True), dict(bind, source=str(tmp_path/"secrets")),
                    dict(bind, source=str(tmp_path/"secrets/gmail")),dict(bind,target="/app/data")):
        with pytest.raises(ValueError, match="invalid"):
            manifest._search_mount("qqbot",dict(service,volumes=[invalid]))
