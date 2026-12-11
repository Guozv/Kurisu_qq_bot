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

ROOT = Path(__file__).resolve().parents[1]
STORE = ROOT / "deploy/production"
POINTER = STORE / "pointers.json"
OPTIONAL = {"speech": "speech", "chatgpt-web": "webchat", "napcat": "legacy-napcat"}
ACTIVE = ("flaresolverr", "qqbot", "hltv-mcp", "steam", "gmail", "ddl", "maintenance",
          "bilibili", "pixiv", "hustrun")
ROLES = (*ACTIVE, *OPTIONAL)
POLICY = set(ACTIVE) | {"speech", "chatgpt-web"}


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
                   "-p", "myllm-qqbot", "-f", str(path / "compose.yaml"), "-f", str(path / "images.yaml"),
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
    for role in ROLES:
        c = docker_json("inspect", f"myllm-qqbot-{role}-1")[0]
        if c["Config"]["Labels"].get("com.docker.compose.service") != role:
            raise ValueError("container identity mismatch")
        path = secret / (role + ".env")
        capture_env(path, c)
        result[role] = {**pin(role, c["Config"]["Image"], fixed=c["Image"]),
                        "env_file": str(path.relative_to(ROOT))}
    return result


def stage(name, base, predecessor, images, env_files=()):
    dest = folder(name)
    if dest.exists():
        raise ValueError("release already exists")
    entries = meta(folder(predecessor)) if predecessor else capture(name)
    for pair in images:
        role, ref = pair.split("=", 1)
        if role not in POLICY:
            raise ValueError("unsupported image role")
        entries[role].update(pin(role, ref))
    for pair in env_files:
        role, file = pair.split("=", 1)
        source = (ROOT / file).resolve(strict=True)
        if role not in POLICY or not source.is_relative_to((ROOT / "secrets").resolve()):
            raise ValueError("provide a protected role env file")
        dest_env = ROOT / "secrets/release-env" / name / (role + ".env")
        dest_env.parent.mkdir(mode=0o700, exist_ok=True, parents=True)
        with dest_env.open("xb") as output:
            dest_env.chmod(0o600)
            output.write(source.read_bytes())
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
        check(path)
        for file in path.iterdir():
            file.chmod(0o444)
        path.rename(dest)
    print("staged", name)


def check(path):
    services = config(path)
    entries = meta(path)
    if set(entries) != set(ROLES) or set(services) != set(ROLES):
        raise ValueError("incomplete release")
    for role, item in entries.items():
        actual = docker_json("image", "inspect", item["image"])[0]["Id"]
        if actual != item["id"] or services[role]["image"] != item["image"]:
            raise ValueError(f"{role} image identity mismatch")
        if set(services[role].get("profiles", [])) != ({OPTIONAL[role]} if role in OPTIONAL else set()):
            raise ValueError(f"{role} profile mismatch")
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
    result = subprocess.run(["docker", "inspect", "-f", "{{.State.Running}}", f"myllm-qqbot-{role}-1"],
                            text=True, capture_output=True)
    return result.returncode == 0 and result.stdout.strip() == "true"


def activate(target, *, dry=False):
    refs = pointer()
    old, new = folder(refs["current"]), folder(target)
    a, b = check(old), check(new)
    roles = [r for r in POLICY if a[r] != b[r] and (r in ACTIVE or active_optional(r))]
    print("affected", ", ".join(sorted(roles)) or "(none)", flush=True)
    if dry or old == new:
        return
    try:
        start(new, roles)
    except BaseException:
        start(old, roles)
        raise
    point(target, old.name)


def main():
    p = argparse.ArgumentParser()
    cmds = p.add_subparsers(dest="cmd", required=True)
    st = cmds.add_parser("stage")
    st.add_argument("name")
    st.add_argument("--base", type=Path, default=ROOT / "compose.yaml")
    st.add_argument("--from", dest="source")
    st.add_argument("--image", action="append", default=[])
    st.add_argument("--env", action="append", default=[])
    init = cmds.add_parser("adopt")
    init.add_argument("current")
    init.add_argument("previous")
    for op in ("check", "activate", "rollback", "rollback-check"):
        sub = cmds.add_parser(op)
        sub.add_argument("name", nargs="?" if op != "activate" else None)
    rec = cmds.add_parser("start")
    rec.add_argument("roles", nargs="*")
    a = p.parse_args()
    STORE.mkdir(exist_ok=True, parents=True)
    if a.cmd in {"check", "rollback-check"}:
        if a.cmd == "check":
            check(folder(a.name or pointer()["current"]))
        else:
            activate(a.name or pointer()["previous"], dry=True)
        print("verified")
        return
    with (ROOT / "data/deploy.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        if a.cmd == "stage":
            stage(a.name, a.base, a.source or (pointer()["current"] if POINTER.exists() else None),
                  a.image, a.env)
        elif a.cmd == "adopt":
            if POINTER.exists():
                raise ValueError("already adopted")
            check(folder(a.current))
            check(folder(a.previous))
            point(a.current, a.previous)
        elif a.cmd in {"activate", "rollback"}:
            activate(a.name or pointer()["previous"])
        else:
            path = folder(pointer()["current"])
            check(path)
            start(path, a.roles or ACTIVE, keep=True)


if __name__ == "__main__":
    try:
        main()
    except (ValueError, OSError, RuntimeError, KeyError) as exc:
        print(f"Release operation stopped: {exc}", file=sys.stderr)
        sys.exit(1)
