from __future__ import annotations

from pathlib import Path

import pytest

from factory.models import ExecResult, ExecSpec
from factory.sandbox import DockerSandbox, SandboxConfig
from factory.sandbox.cli import build_argv, doctor_checks, stacks
from factory.sandbox.docker import SandboxError, detect_stack, filter_env
from tests.fakes import FakeProc, make_config, make_services

HOST_ENV = {"GITHUB_TOKEN": "t0k", "LANG": "C.UTF-8", "PATH": "/usr/bin", "GOFLAGS": "-mod=mod"}


def sbx(proc: FakeProc | None = None, **cfg: object) -> DockerSandbox:
    return DockerSandbox(
        proc or FakeProc(),
        SandboxConfig(kind="docker", **cfg),
        owner=lambda p: "1000:1001",
        host_env=HOST_ENV,
    )


def spec(tmp_path: Path, **kw: object) -> ExecSpec:
    kw.setdefault("argv", ("go", "test", "./..."))
    return ExecSpec(cwd=tmp_path, **kw)  # type: ignore[arg-type]


def pairs(argv: list[str], flag: str) -> list[str]:
    return [argv[i + 1] for i, a in enumerate(argv) if a == flag]


def test_argv_isolation_flags(tmp_path: Path) -> None:
    (tmp_path / "go.mod").write_text("module x\n")
    argv = sbx(cpus=1.5, memory="1g", pids_limit=256).argv(spec(tmp_path), "factory-sbx-1")
    assert argv[:3] == ["docker", "run", "--rm"]
    assert pairs(argv, "--network") == ["none"]
    assert pairs(argv, "--cpus") == ["1.5"] and pairs(argv, "--memory") == ["1g"]
    assert pairs(argv, "--pids-limit") == ["256"] and pairs(argv, "--user") == ["1000:1001"]
    assert pairs(argv, "--name") == ["factory-sbx-1"] and "--read-only" in argv
    assert pairs(argv, "--cap-drop") == ["ALL"] and pairs(argv, "--security-opt") == ["no-new-privileges"]
    vols = pairs(argv, "-v")
    assert f"{tmp_path.resolve()}:/work" in vols
    assert "factory-gomod:/cache/gomod" in vols and "factory-gocache:/cache/gocache" in vols
    assert argv[-4:] == ["factory-go:latest", "go", "test", "./..."]


def test_network_default_and_shell_spec(tmp_path: Path) -> None:
    argv = sbx().argv(
        spec(tmp_path, argv=None, shell="go test ./... | tail -5", network="default", image="python"), "n"
    )
    assert pairs(argv, "--network") == ["bridge"]
    assert argv[-4:] == ["factory-python:latest", "sh", "-c", "go test ./... | tail -5"]  # one argv element
    with pytest.raises(SandboxError):
        sbx().argv(spec(tmp_path, shell="x"), "n")  # argv and shell


def test_env_allowlist_strips_secrets_and_host_env(tmp_path: Path) -> None:
    s = sbx(pass_env=["LANG", "GITHUB_TOKEN", "PATH"])
    argv = s.argv(
        spec(
            tmp_path,
            image="go",
            env={
                "BASE": "abc",
                "API_KEY": "k",
                "DB_PASSWORD": "p",
                "GOFLAGS": "-race",
                "RANDOM": "r",
                "my_secret": "s",
            },
        ),
        "n",
    )
    assert pairs(argv, "-e") == [
        "HOME=/tmp",
        "BASE",
        "GOFLAGS",
        "LANG",
    ]  # names only: values stay out of argv
    _, env = s.command(spec(tmp_path, image="go", env={"BASE": "abc", "API_KEY": "k"}), "n")
    assert env == {"BASE": "abc", "LANG": "C.UTF-8"}
    assert not any(v in " ".join(argv) for v in ("t0k", "abc", "-race", "C.UTF-8", "/usr/bin"))


def test_filter_env_reports_dropped_names() -> None:
    kept, dropped = filter_env(
        {"CI": "1", "AWS_SECRET_ACCESS_KEY": "x", "Token": "y", "FOO": "z"}, ["CI", "*"]
    )
    assert kept == {"CI": "1", "FOO": "z"} and dropped == ["AWS_SECRET_ACCESS_KEY", "Token"]


def test_image_resolution(tmp_path: Path) -> None:
    s = sbx(images={"go": "registry.local/go:1.23"}, default_stack="node")
    assert s.image_for(spec(tmp_path))[0] == "factory-node:latest"
    (tmp_path / "go.mod").write_text("module x\n")
    assert s.image_for(spec(tmp_path)) == ("registry.local/go:1.23", "go")
    assert s.image_for(spec(tmp_path, image="ghcr.io/x/y:1")) == ("ghcr.io/x/y:1", None)
    assert detect_stack(tmp_path / "nope") is None
    with pytest.raises(SandboxError):
        sbx().image_for(spec(tmp_path / "nope"))


@pytest.mark.parametrize(
    "m", ["/a:/b,ro", "rel/path:/x", "/var/run/docker.sock:/s", "/a:rel", "/a:/b:zz", "x"]
)
def test_bad_mounts_rejected(tmp_path: Path, m: str) -> None:
    with pytest.raises(SandboxError):
        sbx().argv(spec(tmp_path, image="go", mounts=(m,)), "n")


def test_good_mounts_and_explicit_user(tmp_path: Path) -> None:
    argv = sbx(user="2000:2000", read_only_stacks=[]).argv(
        spec(tmp_path, image="go", mounts=("/data/fixtures:/fixtures:ro", "factory-x:/x")), "n"
    )
    assert "/data/fixtures:/fixtures:ro" in pairs(argv, "-v") and "factory-x:/x" in pairs(argv, "-v")
    assert pairs(argv, "--user") == ["2000:2000"] and "--read-only" not in argv


def test_timeout_kills_container(tmp_path: Path) -> None:
    proc = FakeProc().on(["docker", "run"], ExecResult(cmd=[], exit_code=124, timed_out=True))
    r = sbx(proc).exec(spec(tmp_path, image="go", timeout_s=3))
    assert r.timed_out
    run, kill = proc.calls
    assert run["timeout_s"] == 3 and run["env"] is None  # nothing allowlisted to pass
    name = pairs(run["argv"], "--name")[0]
    assert kill["argv"] == ["docker", "kill", name] and name.startswith("factory-sbx-")


def test_no_kill_when_finished_env_via_proc(tmp_path: Path) -> None:
    proc = FakeProc().on(["docker", "run"], exit_code=1, stdout="FAIL")
    r = sbx(proc).exec(spec(tmp_path, image="go", env={"CI": "1", "GITHUB_TOKEN": "x"}))
    assert r.exit_code == 1 and r.stdout == "FAIL" and len(proc.calls) == 1
    assert proc.calls[0]["env"] == {"CI": "1"} and "CI" in proc.calls[0]["argv"]


def test_plugin_provides_docker_sandbox(tmp_path: Path) -> None:
    cfg = make_config(tmp_path, plugins=["factory.sandbox"], sandbox={"kind": "docker", "memory": "3g"})
    s = make_services(tmp_path, cfg)
    assert isinstance(s.sandbox, DockerSandbox) and s.sandbox.cfg.memory == "3g"
    s.store.close()


def test_cli_helpers(tmp_path: Path) -> None:
    cfg = SandboxConfig()
    assert {"go", "python", "ruby", "node"} <= set(stacks(cfg))
    assert build_argv(cfg, "go")[:4] == ["docker", "build", "-t", "factory-go:latest"]
    proc = FakeProc().on(["docker", "version"], stdout="29.0\n").on(["docker", "image"], exit_code=1)
    checks = doctor_checks(cfg, proc)
    assert checks[0] == ("docker daemon", True, "29.0")
    assert all(not ok and "missing" in d for _, ok, d in checks[1:])
    down = doctor_checks(cfg, FakeProc().on(["docker", "version"], exit_code=1, stderr="no daemon"))
    assert down == [("docker daemon", False, "no daemon")]


def test_mount_normalised_and_home_state_denied(tmp_path: Path) -> None:
    cfg = SandboxConfig(kind="docker", deny_mounts=["/srv/secret"])
    env = {"HOME": "/home/u"}
    state = ("/srv/factory/state",)
    s = DockerSandbox(FakeProc(), cfg, owner=lambda p: "1:1", host_env=env, extra_deny=state)
    argv = s.argv(spec(tmp_path, image="go", mounts=("/data//fx/../fixtures:/fx:ro",)), "n")
    assert "/data/fixtures:/fx:ro" in pairs(argv, "-v")
    for bad in ("/home/u/.ssh:/k", "/home:/h", "/srv/secret/x:/x", "/srv/factory:/f", "/var:/v"):
        with pytest.raises(SandboxError):
            s.argv(spec(tmp_path, image="go", mounts=(bad,)), "n")


def test_root_owned_worktree_runs_as_nobody(tmp_path: Path) -> None:
    import os

    from factory.sandbox.docker import NOBODY, owner_of

    st = tmp_path.stat()
    expected = NOBODY if st.st_uid == 0 else f"{st.st_uid}:{st.st_gid}"
    assert owner_of(tmp_path) == expected
    if os.geteuid() == 0:  # tmp_path is root-owned here
        argv = DockerSandbox(FakeProc(), SandboxConfig(kind="docker")).argv(spec(tmp_path, image="go"), "n")
        assert pairs(argv, "--user") == [NOBODY]
    explicit = DockerSandbox(FakeProc(), SandboxConfig(kind="docker", user="0:0"))
    assert pairs(explicit.argv(spec(tmp_path, image="go"), "n"), "--user") == ["0:0"]


def test_containers_are_labelled_and_orphans_reaped(tmp_path: Path) -> None:
    import os
    import socket

    argv = sbx().argv(spec(tmp_path, image="go"), "n")
    me = f"{socket.gethostname()}:{os.getpid()}"
    assert pairs(argv, "--label") == ["factory.sandbox=1", f"factory.sandbox.owner={me}"]
    dead = f"{socket.gethostname()}:999999999"
    ps = f"c1 {me}\nc2 {dead}\nc3 otherhost:1\n"
    proc = FakeProc().on(["docker", "ps"], stdout=ps)
    assert sbx(proc).reap_orphans() == ["c2"]
    assert [c["argv"] for c in proc.calls[1:]] == [["docker", "kill", "c2"]]


def test_verify_variables_reach_the_container() -> None:
    """The verify block passes its cache, deps and interpreter paths this way; without them no dependency can
    be rebuilt and `python -c "$VERIFY_PYTEST"` runs nothing (exit 0, no tests)."""
    names = ("VERIFY_CACHE", "VERIFY_DEPS", "VERIFY_PYTHON", "VERIFY_PYTEST")
    kept, dropped = filter_env(dict.fromkeys(names, "x"), SandboxConfig().env_allow)
    assert sorted(kept) == sorted(names) and dropped == []
