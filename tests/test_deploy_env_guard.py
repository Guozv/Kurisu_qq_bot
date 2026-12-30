import json
import sys

import pytest

from deploy import manifest

FULL_HYBRID_ENV = {
    "HYBRID_ENABLED": "true",
    "LOCAL_LLM_BASE_URL": "https://secret-qwen.internal.example/v1",
    "LOCAL_LLM_API_KEY": "sk-super-secret-hybrid-key-987654",
    "LOCAL_LLM_MODEL": "qwen2.5-secret-model-72b",
    "LOCAL_LLM_MAX_CONCURRENCY": "4",
    "LOCAL_LLM_CONNECT_TIMEOUT": "12.5",
}


def _services(env, role="qqbot"):
    return {role: {"image": "img", "environment": env}}


def test_enabled_all_six_present_passes():
    assert manifest.check_env_regression(_services(FULL_HYBRID_ENV), _services(dict(FULL_HYBRID_ENV))) == []


def test_enabled_missing_api_key_fails_without_leaking_value():
    new_env = {k: v for k, v in FULL_HYBRID_ENV.items() if k != "LOCAL_LLM_API_KEY"}
    regressed = manifest.check_env_regression(_services(FULL_HYBRID_ENV), _services(new_env))
    assert regressed == ["LOCAL_LLM_API_KEY"]
    with pytest.raises(ValueError) as exc_info:
        manifest._guard_env_regression(_services(FULL_HYBRID_ENV), _services(new_env))
    msg = str(exc_info.value)
    assert msg == "qqbot protected hybrid env keys missing or emptied: LOCAL_LLM_API_KEY"
    for value in FULL_HYBRID_ENV.values():
        if len(value) > 2:
            assert value not in msg


@pytest.mark.parametrize("empty_value", ["", "   ", None])
def test_enabled_emptied_base_url_fails_without_leaking_value(empty_value):
    new_env = {**FULL_HYBRID_ENV, "LOCAL_LLM_BASE_URL": empty_value}
    regressed = manifest.check_env_regression(_services(FULL_HYBRID_ENV), _services(new_env))
    assert regressed == ["LOCAL_LLM_BASE_URL"]
    with pytest.raises(ValueError) as exc_info:
        manifest._guard_env_regression(_services(FULL_HYBRID_ENV), _services(new_env))
    msg = str(exc_info.value)
    assert "LOCAL_LLM_BASE_URL" in msg
    assert FULL_HYBRID_ENV["LOCAL_LLM_BASE_URL"] not in msg


@pytest.mark.parametrize("missing_mode", ["drop", "empty", "whitespace", "none"])
def test_enabled_missing_or_emptied_hybrid_enabled_fails(missing_mode):
    new_env = dict(FULL_HYBRID_ENV)
    if missing_mode == "drop":
        new_env.pop("HYBRID_ENABLED")
    elif missing_mode == "empty":
        new_env["HYBRID_ENABLED"] = ""
    elif missing_mode == "whitespace":
        new_env["HYBRID_ENABLED"] = "  \t "
    else:
        new_env["HYBRID_ENABLED"] = None
    assert manifest.check_env_regression(_services(FULL_HYBRID_ENV), _services(new_env)) == ["HYBRID_ENABLED"]


@pytest.mark.parametrize("truthy", ["1", "true", "TRUE", " True ", "yes", "on", True, 1])
def test_hybrid_enabled_truthy_variants(truthy):
    old_env = {**FULL_HYBRID_ENV, "HYBRID_ENABLED": truthy}
    new_env = {k: v for k, v in FULL_HYBRID_ENV.items() if k != "HYBRID_ENABLED"}
    assert manifest.check_env_regression(_services(old_env), _services(new_env)) == ["HYBRID_ENABLED"]


def test_enabled_missing_all_six_fails_listing_all_six_without_leaking_secrets():
    regressed = manifest.check_env_regression(_services(FULL_HYBRID_ENV), _services({}))
    assert regressed == sorted(manifest.PROTECTED_HYBRID_KEYS)
    with pytest.raises(ValueError) as exc_info:
        manifest._guard_env_regression(_services(FULL_HYBRID_ENV), _services({}))
    msg = str(exc_info.value)
    assert msg == (
        "qqbot protected hybrid env keys missing or emptied: "
        + ", ".join(sorted(manifest.PROTECTED_HYBRID_KEYS))
    )
    for key, value in FULL_HYBRID_ENV.items():
        if key != "HYBRID_ENABLED":
            assert value not in msg


@pytest.mark.parametrize("old_flag", [None, "", "0", "false", "no", "off"])
def test_disabled_and_empty_missing_passes(old_flag):
    old_env = {} if old_flag is None else {"HYBRID_ENABLED": old_flag, "LOCAL_LLM_API_KEY": ""}
    assert manifest.check_env_regression(_services(old_env), _services({})) == []


def test_disabled_but_local_llm_set_and_dropped_fails():
    old_env = {
        "HYBRID_ENABLED": "false",
        "LOCAL_LLM_BASE_URL": "https://secret-qwen.internal.example/v1",
        "LOCAL_LLM_API_KEY": "sk-super-secret-hybrid-key-987654",
    }
    new_env = {"HYBRID_ENABLED": ""}
    regressed = manifest.check_env_regression(_services(old_env), _services(new_env))
    assert regressed == ["LOCAL_LLM_API_KEY", "LOCAL_LLM_BASE_URL"]


def test_missing_role_or_none_environment():
    assert manifest.check_env_regression({}, {}) == []
    assert manifest.check_env_regression({"qqbot": None}, {"qqbot": {"environment": None}}) == []
    assert manifest.check_env_regression(
        _services(FULL_HYBRID_ENV, role="worker"),
        _services({}, role="worker"),
        role="worker",
    ) == sorted(manifest.PROTECTED_HYBRID_KEYS)


def test_activate_blocks_env_regression_before_retire_or_start(tmp_path, monkeypatch):
    monkeypatch.setattr(manifest, "STORE", tmp_path)
    monkeypatch.setattr(manifest, "POINTER", tmp_path / "pointers.json")
    manifest.point("old", "earlier")
    for name in ("old", "new"):
        (tmp_path / name).mkdir()
    base = {r: {"image": r, "profiles": [manifest.OPTIONAL[r]] if r in manifest.OPTIONAL else []}
            for r in manifest.OLD_ROLES}
    old_services = {**base, "qqbot": {"image": "qq-old", "environment": dict(FULL_HYBRID_ENV)}}
    dropped_env = {k: v for k, v in FULL_HYBRID_ENV.items() if k != "LOCAL_LLM_API_KEY"}
    new_services = {**base, "qqbot": {"image": "qq-new", "environment": dropped_env}}
    monkeypatch.setattr(manifest, "check", lambda path: old_services if path.name == "old" else new_services)
    monkeypatch.setattr(manifest, "active_optional", lambda _: False)
    retired, started = [], []
    monkeypatch.setattr(manifest, "retire", lambda path, roles: retired.append((path.name, set(roles))))
    monkeypatch.setattr(manifest, "start", lambda path, roles: started.append((path.name, set(roles))))

    with pytest.raises(ValueError, match="LOCAL_LLM_API_KEY") as exc_info:
        manifest.activate("new")
    assert FULL_HYBRID_ENV["LOCAL_LLM_API_KEY"] not in str(exc_info.value)
    assert not retired and not started
    assert manifest.pointer() == {"current": "old", "previous": "earlier"}

    with pytest.raises(ValueError, match="LOCAL_LLM_API_KEY"):
        manifest.activate("new", dry=True)

    manifest.activate("new", allow_hybrid_env_drop=True)
    assert started == [("new", {"qqbot"})]
    assert manifest.pointer() == {"current": "new", "previous": "old"}


def test_activate_noop_when_old_equals_new(tmp_path, monkeypatch):
    monkeypatch.setattr(manifest, "STORE", tmp_path)
    monkeypatch.setattr(manifest, "POINTER", tmp_path / "pointers.json")
    manifest.point("same", "earlier")
    (tmp_path / "same").mkdir()
    services = {r: {"image": r} for r in manifest.OLD_ROLES}
    monkeypatch.setattr(manifest, "check", lambda path: services)
    called = []
    monkeypatch.setattr(manifest, "check_env_regression", lambda *a, **kw: called.append(1) or ["HYBRID_ENABLED"])
    manifest.activate("same")
    assert not called


def test_stage_blocks_env_regression_before_rename(tmp_path, monkeypatch):
    store = tmp_path / "deploy/production"
    store.mkdir(parents=True)
    env_dir = tmp_path / "secrets/release-env/old"
    env_dir.mkdir(parents=True)
    old_env_file = env_dir / "qqbot.env"
    old_env_file.write_text("HYBRID_ENABLED=true\n")
    base_compose = tmp_path / "compose.yaml"
    base_compose.write_text("services: {}\n")
    (store / "old").mkdir()
    entries = {"qqbot": {"image": "qq-old", "id": "sha256:old", "source": "qq-old",
                         "env_file": str(old_env_file.relative_to(tmp_path))}}

    monkeypatch.setattr(manifest, "ROOT", tmp_path)
    monkeypatch.setattr(manifest, "STORE", store)
    monkeypatch.setattr(manifest, "POINTER", store / "pointers.json")
    monkeypatch.setattr(manifest, "meta", lambda path: {k: dict(v) for k, v in entries.items()})
    monkeypatch.setattr(manifest, "command", lambda *args: json.dumps({"services": {"qqbot": {}}}))

    old_services = _services(FULL_HYBRID_ENV)
    dropped_env = {k: v for k, v in FULL_HYBRID_ENV.items() if k != "LOCAL_LLM_API_KEY"}
    staged_services = _services(dropped_env)

    monkeypatch.setattr(
        manifest,
        "check",
        lambda path: old_services if path == store / "old" else staged_services,
    )

    with pytest.raises(ValueError, match="LOCAL_LLM_API_KEY") as exc_info:
        manifest.stage("new-bad", base_compose, "old", [])
    assert FULL_HYBRID_ENV["LOCAL_LLM_API_KEY"] not in str(exc_info.value)
    assert not (store / "new-bad").exists()

    manifest.stage("new-ok", base_compose, "old", [], allow_hybrid_env_drop=True)
    assert (store / "new-ok").exists()


def test_cli_check_env_subcommand(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(manifest, "STORE", tmp_path)
    monkeypatch.setattr(manifest, "POINTER", tmp_path / "pointers.json")
    manifest.point("old", "earlier")
    bad_env = {k: v for k, v in FULL_HYBRID_ENV.items() if k != "LOCAL_LLM_API_KEY"}
    services_by_name = {
        "old": _services(FULL_HYBRID_ENV),
        "good": _services(dict(FULL_HYBRID_ENV)),
        "bad": _services(bad_env),
    }
    monkeypatch.setattr(manifest, "check", lambda path: services_by_name[path.name])

    monkeypatch.setattr(sys, "argv", ["manifest.py", "check-env", "good"])
    manifest.main()
    assert capsys.readouterr().out.strip() == "verified"

    monkeypatch.setattr(sys, "argv", ["manifest.py", "check-env", "bad", "--from", "old"])
    with pytest.raises(ValueError) as exc_info:
        manifest.main()
    msg = str(exc_info.value)
    assert msg == "qqbot protected hybrid env keys missing or emptied: LOCAL_LLM_API_KEY"
    assert FULL_HYBRID_ENV["LOCAL_LLM_API_KEY"] not in msg

    monkeypatch.setattr(sys, "argv", ["manifest.py", "check-env"])
    manifest.main()
    assert capsys.readouterr().out.strip() == "verified"


def test_cli_allow_hybrid_env_drop_flags(tmp_path, monkeypatch):
    monkeypatch.setattr(manifest, "ROOT", tmp_path)
    monkeypatch.setattr(manifest, "STORE", tmp_path / "store")
    monkeypatch.setattr(manifest, "POINTER", tmp_path / "store/pointers.json")
    (tmp_path / "data").mkdir()
    (tmp_path / "store").mkdir()
    manifest.point("old", "earlier")

    seen = []
    monkeypatch.setattr(
        manifest,
        "activate",
        lambda target, *, dry=False, allow_hybrid_env_drop=False: seen.append(
            ("activate", target, dry, allow_hybrid_env_drop)
        ),
    )
    monkeypatch.setattr(
        manifest,
        "stage",
        lambda name, base, source, images, env_files, *, allow_hybrid_env_drop=False: seen.append(
            ("stage", name, source, allow_hybrid_env_drop)
        ),
    )

    monkeypatch.setattr(sys, "argv", ["manifest.py", "activate", "new", "--allow-hybrid-env-drop"])
    manifest.main()
    monkeypatch.setattr(sys, "argv", ["manifest.py", "activate", "new"])
    manifest.main()
    monkeypatch.setattr(sys, "argv", ["manifest.py", "stage", "new", "--allow-hybrid-env-drop"])
    manifest.main()
    monkeypatch.setattr(sys, "argv", ["manifest.py", "stage", "new"])
    manifest.main()

    assert seen == [
        ("activate", "new", False, True),
        ("activate", "new", False, False),
        ("stage", "new", "old", True),
        ("stage", "new", "old", False),
    ]
