"""Pin and activate one complete Compose release without recreating unrelated services."""
import argparse
import fcntl
import hashlib
import json
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

PROJECT = "myllm-qqbot"
ROOT = Path(__file__).resolve().parents[1]
STORE = ROOT / "deploy/production"
POINTER = STORE / "pointers.json"
OPTIONAL = {"speech": "speech", "napcat": "legacy-napcat"}
# Older immutable release pairs must still validate for rollback. These
# profiles never belong to a new capture, staged release or start policy.
RETIRED_PROFILES = {"chatgpt-web": "webchat"}
ACTIVE = ("flaresolverr", "qqbot", "hltv-mcp", "steam", "gmail", "ddl", "maintenance",
          "bilibili", "pixiv", "hustrun")
OLD_ROLES = (*ACTIVE, *OPTIONAL)
LEGACY_JOBS = ("steam", "ddl", "maintenance")
OPTIONAL_V2 = {**OPTIONAL, **dict.fromkeys(LEGACY_JOBS, "legacy-workers"), "hltv-mcp": "mcp"}
ROLES = (*OLD_ROLES, "worker")
POLICY = {"worker"} | set(ACTIVE) | {"speech"}
PROTECTED_HYBRID_KEYS = (
    "HYBRID_ENABLED",
    "LOCAL_LLM_BASE_URL",
    "LOCAL_LLM_API_KEY",
    "LOCAL_LLM_MODEL",
    "LOCAL_LLM_MAX_CONCURRENCY",
    "LOCAL_LLM_CONNECT_TIMEOUT",
)


def command(*args):
    proc = subprocess.run(args, cwd=ROOT, text=True, capture_output=True)
    if proc.returncode:
        raise RuntimeError(f"{args[0]} {args[1]} failed (exit {proc.returncode})")
    return proc.stdout


def docker_json(*args):
    return json.loads(command("docker", *args))


def folder(name):
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,95}", name):
        raise ValueError("invalid release name")
    return STORE / name


def meta(path):
    first = (path / "images.yaml").read_text().splitlines()[0]
    return json.loads(first.removeprefix("x-kurisu-release: "))


def pointer():
    return json.loads(POINTER.read_text())


def point(current, previous):
    # The lock protects writers; readers see both references from one generation.
    temp = POINTER.with_suffix(".tmp")
    temp.write_text(json.dumps({"current": current, "previous": previous}, indent=2) + "\n")
    temp.replace(POINTER)


def compose(path, *args, profiles=False):
    opts = ["--profile", "*"] if profiles else []
    return command("docker", "compose", "--project-directory", str(ROOT), "--env-file", str(ROOT / ".env"),
                   "-p", PROJECT, "-f", str(path / "compose.yaml"), "-f", str(path / "images.yaml"),
                   *opts, *args)


def config(path):
    return json.loads(compose(path, "config", "--format", "json", profiles=True))["services"]


def pin(role, image, *, fixed=None):
    info = docker_json("image", "inspect", fixed or image)[0]
    iid = info["Id"]
    ref = next((d for d in info.get("RepoDigests") or [] if d.startswith("ghcr.io/flaresolverr/flaresolverr@")), None) if role == "flaresolverr" else None
    ref = ref or f"kurisu-pinned/{role}:id-{iid.split(':')[1]}"
    if "@" not in ref:
        command("docker", "image", "tag", iid, ref)
    return {"image": ref, "id": iid, "source": image}


def capture_env(path, container):
    base = docker_json("image", "inspect", container["Image"])[0]["Config"]
    inherited = dict(e.split("=", 1) for e in base.get("Env") or [])
    entries = []
    for line in container["Config"].get("Env") or []:
        key, value = line.split("=", 1)
        if inherited.get(key) != value:
            if "\n" in value or "\r" in value:
                raise ValueError("multiline runtime environment needs a separately provisioned raw file")
            entries.append(line)
    path.write_text("".join(x + "\n" for x in entries))
    path.chmod(0o600)


def capture(name):
    secret = ROOT / "secrets/release-env" / name
    secret.mkdir(parents=True, mode=0o700, exist_ok=False)
    result = {}
    for role in OLD_ROLES:
        c = docker_json("inspect", f"{PROJECT}-{role}-1")[0]
        if c["Config"]["Labels"].get("com.docker.compose.service") != role:
            raise ValueError("container identity mismatch")
        path = secret / (role + ".env")
        capture_env(path, c)
        result[role] = {**pin(role, c["Config"]["Image"], fixed=c["Image"]),
                        "env_file": str(path.relative_to(ROOT))}
    return result


def _env_non_empty(env, key):
    value = env.get(key)
    return value is not None and bool(str(value).strip())


def check_env_regression(old_services: dict, new_services: dict, *, role: str = "qqbot") -> list[str]:
    old_env = (old_services.get(role) or {}).get("environment") or {}
    new_env = (new_services.get(role) or {}).get("environment") or {}
    hybrid_was_on = str(old_env.get("HYBRID_ENABLED", "")).strip().lower() in {"1", "true", "yes", "on"}
    missing = []
    for key in PROTECTED_HYBRID_KEYS:
        if key == "HYBRID_ENABLED":
            if hybrid_was_on and not _env_non_empty(new_env, key):
                missing.append(key)
        elif _env_non_empty(old_env, key) and not _env_non_empty(new_env, key):
            missing.append(key)
    return sorted(missing)


def _guard_env_regression(old_services: dict, new_services: dict, *, role: str = "qqbot",
                          allow_drop: bool = False) -> None:
    if allow_drop:
        return
    missing = check_env_regression(old_services, new_services, role=role)
    if missing:
        raise ValueError(f"{role} protected hybrid env keys missing or emptied: {', '.join(missing)}")


def stage(name, base, predecessor, images, env_files=(), *, allow_hybrid_env_drop=False):
    dest = folder(name)
    if dest.exists():
        raise ValueError("release already exists")
    entries = meta(folder(predecessor)) if predecessor else capture(name)
    model = json.loads(command("docker", "compose", "--project-directory", str(ROOT),
                               "--env-file", str(ROOT / ".env"), "--profile", "*", "-f", str(base),
                               "config", "--format", "json"))
    for role in RETIRED_PROFILES:
        if role in model["services"]:
            raise ValueError("use the current compose file without retired services")
        entries.pop(role, None)
    contracts = model.get("x-kurisu-role-env", {})
    if "worker" in model["services"] and "worker" not in entries:
        entries["worker"] = dict(entries["steam"])
    for pair in images:
        role, ref = pair.split("=", 1)
        if role not in POLICY or role not in entries:
            raise ValueError("unsupported image role")
        entries[role].update(pin(role, ref))
    if "worker" in entries:
        chosen = entries["qqbot"]
        if any(pair.startswith("worker=") for pair in images) and entries["worker"]["id"] != chosen["id"]:
            raise ValueError("qqbot and worker must use the same application image")
        entries["worker"].update(pin("worker", chosen["source"], fixed=chosen["id"]))
    supplied = {}
    for pair in env_files:
        role, file = pair.split("=", 1)
        source = (ROOT / file).resolve(strict=True)
        if role not in POLICY or not source.is_relative_to((ROOT / "secrets").resolve()):
            raise ValueError("provide a protected role env file")
        supplied[role] = source
    for role in entries:
        if role not in supplied and role not in contracts:
            continue
        oldfile = ROOT / entries[role]["env_file"]
        source = supplied.get(role, oldfile)
        lines = source.read_text().splitlines()
        if role in contracts:
            allowed = {spec.split("=", 1)[0] for spec in contracts[role]}
            values = dict(line.split("=", 1) for line in lines if line and not line.startswith("#"))
            if role in supplied and values.keys() - allowed:
                raise ValueError(f"{role} environment contains unapproved keys")
            values = {k: v for k, v in values.items() if k in allowed}
            if role == "qqbot":
                values.setdefault("HLTV_TOOL_MODE", "local")
            lines = [key + "=" + value for key, value in sorted(values.items())]
        content = "".join(line + "\n" for line in lines)
        if oldfile.read_text() != content:
            dest_env = ROOT / "secrets/release-env" / name / (role + ".env")
            dest_env.parent.mkdir(mode=0o700, exist_ok=True, parents=True)
            if dest_env.exists() and dest_env.read_text() != content:
                raise ValueError(f"conflicting staged environment for {role}")
            if not dest_env.exists():
                with dest_env.open("x") as output:
                    dest_env.chmod(0o600)
                    output.write(content)
            entries[role]["env_file"] = str(dest_env.relative_to(ROOT))
    with tempfile.TemporaryDirectory(dir=STORE) as tmp:
        path = Path(tmp) / "bundle"
        path.mkdir()
        shutil.copyfile(base, path / "compose.yaml")
        rows = ["x-kurisu-release: " + json.dumps(entries, sort_keys=True), "services:"]
        for role, item in sorted(entries.items()):
            rows += [f"  {role}:", "    image: " + json.dumps(item["image"]),
                     "    env_file: !override " + json.dumps([{"path": "./" + item["env_file"], "format": "raw"}]),
                     "    environment: !reset {}"]
            if role in OPTIONAL:
                rows.append("    profiles: " + json.dumps([OPTIONAL[role]]))
        text = (path / "compose.yaml").read_text()
        old_mount = "./packages/core/solver_budget.py:/opt/kurisu/solver_health.py:ro"
        if old_mount in text:
            body = (ROOT / "packages/core/solver_budget.py").read_bytes()
            asset = STORE / "assets" / (hashlib.sha256(body).hexdigest() + ".py")
            asset.parent.mkdir(exist_ok=True)
            if not asset.exists():
                asset.write_bytes(body)
                asset.chmod(0o444)
            if asset.read_bytes() != body:
                raise ValueError("healthcheck asset identity mismatch")
            for index, row in enumerate(rows):
                if row == "  flaresolverr:":
                    rows.insert(index + 1, "    volumes: " + json.dumps([
                        "./" + str(asset.relative_to(ROOT)) + ":/opt/kurisu/solver_health.py:ro"]))
                    break
        (path / "images.yaml").write_text("\n".join(rows) + "\n")
        staged_services = check(path)
        if predecessor:
            _guard_env_regression(check(folder(predecessor)), staged_services,
                                  allow_drop=allow_hybrid_env_drop)
        for file in path.iterdir():
            file.chmod(0o444)
        path.rename(dest)
    print("staged", name)


def _search_mount(role, service):
    """Only the chat runtime can use the optional, independently authorized connection."""
    root = (ROOT / "secrets/kurisu-search").resolve()
    directory = "/app/secrets/kurisu-search"
    enabled = str(service.get("environment", {}).get("CHATGPT_SEARCH_ENABLED", "")).lower() in {"1", "true", "yes", "on"}
    mounted = False
    for bind in service.get("volumes", []):
        if bind.get("type") != "bind":
            continue
        source = Path(bind["source"]).resolve()
        if source.is_relative_to(root) or root.is_relative_to(source) or bind.get("target") == directory:
            if (role != "qqbot" or source != root or bind.get("target") != directory
                    or bind.get("read_only") or mounted):
                raise ValueError(f"{role} invalid ChatGPT connection mount")
            mounted = True
    if enabled and not mounted:
        raise ValueError(f"{role} missing ChatGPT connection mount")


def check(path):
    rendered = json.loads(compose(path, "config", "--format", "json", profiles=True))
    services = rendered["services"]
    entries = meta(path)
    expected = ROLES if "worker" in services else OLD_ROLES
    profiles = OPTIONAL_V2 if "worker" in services else OPTIONAL
    legacy = {role: profile for role, profile in RETIRED_PROFILES.items() if role in services}
    profiles = {**profiles, **legacy}
    expected = set(expected) | legacy.keys()
    if set(entries) != expected or set(services) != expected:
        raise ValueError("incomplete release")
    if "worker" in entries and entries["worker"]["id"] != entries["qqbot"]["id"]:
        raise ValueError("qqbot/worker image parity failed")
    for role, item in entries.items():
        actual = docker_json("image", "inspect", item["image"])[0]["Id"]
        if actual != item["id"] or services[role]["image"] != item["image"]:
            raise ValueError(f"{role} image identity mismatch")
        if set(services[role].get("profiles", [])) != ({profiles[role]} if role in profiles else set()):
            raise ValueError(f"{role} profile mismatch")
    if "worker" in entries:
        for role, specs in rendered["x-kurisu-role-env"].items():
            allowed = {spec.partition("=")[0] for spec in specs}
            if services[role].get("environment", {}).keys() - allowed:
                raise ValueError(f"{role} has undeclared environment entries")
        for role, service in services.items():
            _search_mount(role, service)
            binds = [v for v in service.get("volumes", []) if v.get("type") == "bind"]
            gmail = any(Path(v["source"]).resolve().is_relative_to((ROOT / "secrets/gmail").resolve())
                        or Path(v["source"]).resolve() == (ROOT / "secrets").resolve() for v in binds)
            if gmail != (role == "gmail"):
                raise ValueError(f"{role} OAuth mount mismatch")
            if any(Path(v["source"]).resolve() == (ROOT / "data").resolve() for v in binds):
                masks = {entry.partition(":")[0] for entry in service.get("tmpfs", [])
                         if "ro" in entry.partition(":")[2].split(",")}
                if not {"/app/data/releases", "/app/data/config-updates"} <= masks:
                    raise ValueError(f"{role} can see private archive directories")
    return services


def start(path, roles, *, keep=False):
    if not roles:
        return
    if any(role not in POLICY for role in roles):
        raise ValueError("unsupported start target")
    # Migrations in qqbot must finish before restarting dependent media workers.
    for group in (["flaresolverr"], ["qqbot"], [r for r in roles if r not in ("qqbot", "flaresolverr")]):
        group = [r for r in group if r in roles]
        if group:
            compose(path, "up", "-d", "--no-deps", "--no-build", "--pull", "never", "--wait",
                    "--wait-timeout", "150", *(["--no-recreate"] if keep else []), *group)


def active_optional(role):
    result = subprocess.run(["docker", "inspect", "-f", "{{.State.Running}}", f"{PROJECT}-{role}-1"],
                            text=True, capture_output=True)
    return result.returncode == 0 and result.stdout.strip() == "true"


def defaults(services):
    return {r for r, spec in services.items() if r in POLICY and not spec.get("profiles")}


def retire(path, roles):
    # Only obsolete app containers with bind-mounted data may be removed. The
    # old manifest, images, private env, all binds and all volumes are retained.
    for role in sorted(roles):
        if role not in {*LEGACY_JOBS, "worker", "hltv-mcp"}:
            raise ValueError("unsupported retirement")
        ids = compose(path, "ps", "--all", "--quiet", role, profiles=True).split()
        for cid in ids:
            c = docker_json("inspect", cid)[0]
            labels = c["Config"]["Labels"]
            if (labels.get("com.docker.compose.project") != PROJECT
                    or labels.get("com.docker.compose.service") != role
                    or any(m["Type"] == "volume" for m in c["Mounts"])):
                raise ValueError(f"unsafe retirement of {role}")
            command("docker", "stop", "--time", "75", cid)
            state = docker_json("inspect", cid)[0]["State"]
            if state["Running"] or state.get("OOMKilled") or state.get("ExitCode") == 137:
                raise RuntimeError(f"{role} did not drain")
            command("docker", "rm", cid)


def activate(target, *, dry=False, allow_hybrid_env_drop=False):
    refs = pointer()
    old, new = folder(refs["current"]), folder(target)
    a, b = check(old), check(new)
    if old != new:
        _guard_env_regression(a, b, allow_drop=allow_hybrid_env_drop)
    for role in RETIRED_PROFILES.keys() & (a.keys() - b.keys()):
        if active_optional(role):
            raise ValueError(f"stop the retired {role} service before activation")
    old_active, new_active = defaults(a), defaults(b)
    retired = old_active - new_active
    added = new_active - old_active
    changed = {r for r in POLICY & a.keys() & b.keys() if a[r] != b[r] and r not in retired
               and (r in new_active or active_optional(r))}
    planned = sorted(changed | added)
    print("stop", ", ".join(sorted(retired)) or "(none)", "start", ", ".join(planned) or "(none)", flush=True)
    if dry or old == new:
        return
    try:
        retire(old, retired)
        start(new, planned)
        point(target, old.name)
    except BaseException:
        retire(new, added)
        start(old, sorted((changed & old_active) | retired | (changed - added - new_active)))
        raise


def start_current(path, requested):
    model = check(path)
    roles = requested or sorted(defaults(model))
    if set(roles) & set(LEGACY_JOBS) and ("worker" in roles or active_optional("worker")):
        raise ValueError("stop the combined worker before starting a legacy producer")
    if "worker" in roles and any(active_optional(r) for r in LEGACY_JOBS):
        raise ValueError("stop the legacy producers before starting the combined worker")
    start(path, roles, keep=True)


def main():
    p = argparse.ArgumentParser()
    cmds = p.add_subparsers(dest="cmd", required=True)
    st = cmds.add_parser("stage")
    st.add_argument("name")
    st.add_argument("--base", type=Path, default=ROOT / "compose.yaml")
    st.add_argument("--from", dest="source")
    st.add_argument("--image", action="append", default=[])
    st.add_argument("--env", action="append", default=[])
    st.add_argument("--allow-hybrid-env-drop", action="store_true")
    init = cmds.add_parser("adopt")
    init.add_argument("current")
    init.add_argument("previous")
    for op in ("check", "activate", "rollback", "rollback-check"):
        sub = cmds.add_parser(op)
        sub.add_argument("name", nargs="?" if op != "activate" else None)
        if op == "activate":
            sub.add_argument("--allow-hybrid-env-drop", action="store_true")
    env_chk = cmds.add_parser("check-env")
    env_chk.add_argument("target", nargs="?")
    env_chk.add_argument("--from", dest="source")
    rec = cmds.add_parser("start")
    rec.add_argument("roles", nargs="*")
    a = p.parse_args()
    STORE.mkdir(exist_ok=True, parents=True)
    if a.cmd in {"check", "rollback-check", "check-env"}:
        if a.cmd == "check":
            check(folder(a.name or pointer()["current"]))
        elif a.cmd == "check-env":
            current = pointer()["current"] if (not a.source or not a.target) else None
            _guard_env_regression(check(folder(a.source or current)),
                                  check(folder(a.target or current)))
        else:
            activate(a.name or pointer()["previous"], dry=True)
        print("verified")
        return
    with (ROOT / "data/deploy.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        if a.cmd == "stage":
            stage(a.name, a.base, a.source or (pointer()["current"] if POINTER.exists() else None),
                  a.image, a.env, allow_hybrid_env_drop=a.allow_hybrid_env_drop)
        elif a.cmd == "adopt":
            if POINTER.exists():
                raise ValueError("already adopted")
            check(folder(a.current))
            check(folder(a.previous))
            point(a.current, a.previous)
        elif a.cmd in {"activate", "rollback"}:
            activate(a.name or pointer()["previous"],
                     allow_hybrid_env_drop=getattr(a, "allow_hybrid_env_drop", False))
        else:
            path = folder(pointer()["current"])
            start_current(path, a.roles)


if __name__ == "__main__":
    try:
        main()
    except (ValueError, OSError, RuntimeError, KeyError) as exc:
        print(f"Release operation stopped: {exc}", file=sys.stderr)
        sys.exit(1)
