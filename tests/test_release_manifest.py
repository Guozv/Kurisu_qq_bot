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


def test_archived_bridge_can_be_checked_but_never_started(tmp_path, monkeypatch):
    import json

    role = "chatgpt-web"
    assert role not in manifest.ROLES and role not in manifest.POLICY
    assert role + ":" not in (manifest.ROOT / "compose.yaml").read_text().split("services:\n", 1)[1]
    with pytest.raises(ValueError, match="unsupported start"):
        manifest.start(tmp_path, [role])
    entries = {name: {"image": name, "id": name} for name in (*manifest.OLD_ROLES, role)}
    profiles = {**manifest.OPTIONAL, role: "webchat"}
    services = {name: {"image": name, "profiles": [profiles[name]] if name in profiles else []}
                for name in entries}
    monkeypatch.setattr(manifest, "compose", lambda *a, **kw: json.dumps({"services": services}))
    monkeypatch.setattr(manifest, "docker_json", lambda *a: [{"Id": a[-1]}])
    monkeypatch.setattr(manifest, "meta", lambda path: entries)
    assert manifest.check(tmp_path) == services
    services[role]["profiles"] = []
    with pytest.raises(ValueError, match="profile mismatch"):
        manifest.check(tmp_path)
    del services[role]
    with pytest.raises(ValueError, match="incomplete"):
        manifest.check(tmp_path)
    del entries[role]
    assert manifest.check(tmp_path) == services


def test_stage_drops_retired_role_without_copying_its_environment(tmp_path, monkeypatch):
    import json

    monkeypatch.setattr(manifest, "STORE", tmp_path)
    monkeypatch.setattr(manifest, "ROOT", tmp_path)
    old = tmp_path / "old"
    old.mkdir()
    bridge = "chatgpt-web"
    entries = {r: {"image": r, "id": r, "env_file": r + ".env"} for r in (*manifest.OLD_ROLES, bridge)}
    (old / "images.yaml").write_text("x-kurisu-release: " + json.dumps(entries))
    base = tmp_path / "base.yaml"
    base.write_text("services: {}\n")
    model = {"services": {r: {} for r in entries}}
    monkeypatch.setattr(manifest, "command", lambda *a: json.dumps(model))
    monkeypatch.setattr(manifest, "check", lambda path: {})
    with pytest.raises(ValueError, match="retired"):
        manifest.stage("invalid", base, "old", [])
    del model["services"][bridge]
    manifest.stage("new", base, "old", [])
    assert set(manifest.meta(tmp_path / "new")) == set(manifest.OLD_ROLES)
    assert manifest.meta(old) == entries
