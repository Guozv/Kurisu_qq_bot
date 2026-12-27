"""No Docker daemon required. Integration checks are performed by --self-test on the host."""

import asyncio
import base64
import sys
import stat

import pytest

from scripts import sandbox_host as sandbox


DIGEST = "sha256:" + "a" * 64


def test_immutable_invocation_and_limits(tmp_path):
    args = sandbox.docker_args("/usr/bin/docker", DIGEST, "demo", tmp_path)
    assert args[-1] == DIGEST
    assert {
        "--pull=never",
        "--read-only",
        "--user=65534:65534",
        "--cap-drop=ALL",
        "--security-opt=no-new-privileges",
        "--cpus=2",
        "--memory=2g",
        "--memory-swap=2g",
        "--network=none",
        "--pids-limit=64",
    } <= set(args)
    assert len([x for x in args if x.startswith("type=bind")]) == 1
    assert f"type=bind,source={tmp_path},target=/input,readonly" in args
    with pytest.raises(ValueError):
        sandbox.docker_args("docker", "latest", "demo", tmp_path)
    with pytest.raises(ValueError):
        sandbox.docker_args("docker", DIGEST, "demo", tmp_path / ",target=/data")


@pytest.mark.parametrize(
    "name",
    [
        "../secret",
        "/bin/sh",
        "file.csv",
        "input1.csv/../x",
        "input1..txt",
        "input6.csv",
        "input1.csv\n",
        "input1.sh;ls",
    ],
)
def test_rejects_job_paths(name):
    with pytest.raises(ValueError):
        sandbox.decode_files([dict(name=name, data="YQ==")])


@pytest.mark.parametrize(
    "name", ["../secret", "/secret", "bad.exe", "bad.svg", "bad.html", "x.xlsm", ".hidden.csv"]
)
def test_untrusted_output(name):
    with pytest.raises(ValueError):
        sandbox.check_result({"text": "", "files": [dict(name=name, data="YQ==")]})


def test_decode_size_and_duplicates(monkeypatch):
    monkeypatch.setattr(sandbox, "OUTPUT_BYTES", 2)
    a = dict(name="A.csv", data="YWI=")
    b = dict(name="B.csv", data="YQ==")
    assert sandbox.decode_files([a], output=True) == {"A.csv": b"ab"}
    for item in [[a, b], [b, b], [dict(name="ok.txt", data="???")], [dict(b, url="https://example.org")]]:
        with pytest.raises(ValueError):
            sandbox.decode_files(item, output=True)


async def test_rejects_extra_fields_and_big_input():
    for job in [dict(code="x", files=[], args=["--privileged"]), dict(code="x" * 24577, files=[])]:
        with pytest.raises(ValueError):
            await sandbox.execute("unused", DIGEST, job)


async def test_host_only_mounts_supplied_bytes(tmp_path, monkeypatch):
    seen = []

    def fake_command(docker, image, name, path):
        seen.append(path)
        assert stat.S_IMODE(path.stat().st_mode) == 0o555
        assert [p.name for p in path.iterdir()] == ["input1.csv"]
        assert stat.S_IMODE((path / "input1.csv").stat().st_mode) == 0o444
        # The stub reads but never executes the job.
        return [
            sys.executable,
            "-c",
            "import sys,json;print(json.dumps(dict(files=[], text=sys.stdin.read())))",
        ]

    monkeypatch.setattr(sandbox, "docker_args", fake_command)
    code = 'print("中文")'
    result = await sandbox.execute(
        "unused",
        DIGEST,
        dict(code=code, files=[dict(name="input1.csv", data=base64.b64encode(b"A").decode())]),
    )
    assert result == {"files": [], "text": code}
    assert not seen[0].exists()


@pytest.mark.skipif(sys.platform != "linux", reason="SO_PEERCRED is Linux-only")
async def test_private_socket_and_offline(tmp_path, monkeypatch):
    directory = tmp_path / "calc"
    assert await sandbox.request(directory, "1+1", {}) == {"error": "unavailable"}

    async def fake(docker, image, job):
        assert job["code"] == "print(123)"
        assert sandbox.decode_files(job["files"]) == {"input1.csv": b"x"}
        return {"text": "123", "files": []}

    monkeypatch.setattr(sandbox, "execute", fake)
    task = asyncio.create_task(sandbox.serve(directory, "docker", DIGEST))
    try:
        for _ in range(100):
            if (directory / sandbox.SOCKET).is_socket():
                break
            await asyncio.sleep(0.01)
        assert (directory / sandbox.SOCKET).stat().st_mode & 0o077 == 0
        assert await sandbox.request(directory, "print(123)", {"input1.csv": b"x"}) == dict(
            text="123", files=[]
        )
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


def test_fixed_service_status_only(monkeypatch):
    from types import SimpleNamespace

    def inspect(*args, **kwargs):
        argv = args[0]
        assert argv[:2] == ["docker", "inspect"] and "kurisu-neronet" in argv
        return SimpleNamespace(
            stdout="/myllm-qqbot-qqbot-1 running healthy\n/unrelated running healthy\n/kurisu-neronet running"
        )

    monkeypatch.setattr(sandbox.subprocess, "run", inspect)
    assert sandbox.inspect_services("docker") == {"qqbot": "healthy", "neronet": "running"}
