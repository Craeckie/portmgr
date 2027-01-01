"""`r` with PORTMGR_PUSH_REGISTRY: pull name and push address of a registry differ."""
import json
import subprocess
import textwrap

import pytest

from portmgr import wrapper
from portmgr.commands import push as push_cmd

REG = "registry.example"
PUSH = "registry.example:8443"
FILES = ["-f", ".portmgr-build.yml"]

STACK = textwrap.dedent("""
    services:
      web:
        build: ./web
        image: registry.example/web:${TAG}
      other:
        build: ./other
        image: other.example/thing
""").lstrip()

CONFIG = {"services": {
    "web": {"image": f"{REG}/web:1", "build": {"tags": [f"{REG}/web:latest"]}},
    "other": {"image": "other.example/thing", "build": {}},
}}


class Docker:
    """Fakes compose, buildx and plain docker; `fail` maps a command's start to its exit code."""

    def __init__(self, fail=None):
        self.calls = []
        self.fail = fail or {}

    def _run(self, kind, args, **kwargs):
        call = [kind, *[a for a in args if a not in FILES]]
        self.calls.append(" ".join(call))
        return next((code for start, code in self.fail.items()
                     if self.calls[-1].startswith(start)), 0)

    def install(self, monkeypatch):
        for name, kind in (("runCompose", "compose"), ("runBuildx", "buildx"),
                           ("runDocker", "docker")):
            monkeypatch.setattr(push_cmd, name,
                                lambda args, _kind=kind, **kw: self._run(_kind, args, **kw))

        def config(command, **kwargs):
            assert command == ["docker", "compose", *FILES, "config", "--format", "json"]
            return json.dumps(CONFIG).encode()
        monkeypatch.setattr(wrapper, "check_output", config)
        return self

    def without_builds(self):
        return [c for c in self.calls if not c.startswith("compose build")]


@pytest.fixture
def stack(tmp_path, monkeypatch):
    (tmp_path / "docker-compose.yml").write_text(STACK)
    monkeypatch.chdir(tmp_path)
    for name in ("PORTMGR_MULTI_PLATFORM", "PORTMGR_CLEAN_AFTER_PUSH", "COMPOSE_PROFILES"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("PORTMGR_PUSH_REGISTRY", f"{REG}={PUSH}")
    return tmp_path


def run_r():
    return push_cmd.func({"relative": "s"})


def test_pushes_to_the_push_address_and_removes_the_extra_tag(stack, monkeypatch):
    docker = Docker().install(monkeypatch)
    assert run_r() == 0
    assert docker.without_builds() == [
        f"docker tag {REG}/web:1 {PUSH}/web:1",
        f"docker push {PUSH}/web:1",
        f"docker rmi {PUSH}/web:1",
        f"docker tag {REG}/web:latest {PUSH}/web:latest",
        f"docker push {PUSH}/web:latest",
        f"docker rmi {PUSH}/web:latest",
        # an image of another registry is pushed as before
        "compose push --ignore-missing other",
    ]


@pytest.mark.parametrize("value", ["", f" {REG}/ = {PUSH}/ "])
def test_unset_and_untidy_values(stack, monkeypatch, value):
    monkeypatch.setenv("PORTMGR_PUSH_REGISTRY", value)
    docker = Docker().install(monkeypatch)
    assert run_r() == 0
    pushed = f"docker push {PUSH}/web:1" in docker.calls
    assert pushed == bool(value)
    assert ("compose push --ignore-missing web" in docker.calls) != bool(value)


def test_a_name_that_only_starts_like_the_registry_is_left_alone():
    assert wrapper.pushRef(f"{REG}.evil/web", (REG, PUSH)) == f"{REG}.evil/web"


@pytest.mark.parametrize("value", [REG, f"{REG}=", f"={PUSH}"])
def test_an_invalid_value_fails_before_building(stack, monkeypatch, capsys, value):
    monkeypatch.setenv("PORTMGR_PUSH_REGISTRY", value)
    docker = Docker().install(monkeypatch)
    assert run_r() != 0
    assert docker.calls == []
    assert "PORTMGR_PUSH_REGISTRY" in capsys.readouterr().out


@pytest.mark.parametrize("failing", [f"docker tag {REG}/web:1", f"docker push {PUSH}/web:1"])
def test_a_failed_push_fails_the_stack(stack, monkeypatch, capsys, failing):
    docker = Docker(fail={failing: 1}).install(monkeypatch)
    assert run_r() == 1
    assert "Error pushing web!" in capsys.readouterr().out
    # the next service is still built and pushed
    assert "compose push --ignore-missing other" in docker.calls


def test_the_extra_tag_goes_also_after_a_failed_push(stack, monkeypatch):
    docker = Docker(fail={f"docker push {PUSH}/web:1": 1}).install(monkeypatch)
    run_r()
    assert f"docker rmi {PUSH}/web:1" in docker.calls


def test_a_failed_compose_push_fails_the_stack_without_the_variable(stack, monkeypatch, capsys):
    monkeypatch.delenv("PORTMGR_PUSH_REGISTRY")
    Docker(fail={"compose push --ignore-missing web": 1}).install(monkeypatch)
    assert run_r() == 1
    assert "Error pushing web!" in capsys.readouterr().out


def test_a_config_that_can_not_be_read_fails_the_stack(stack, monkeypatch, capsys):
    docker = Docker().install(monkeypatch)

    def broken(command, **kwargs):
        raise subprocess.CalledProcessError(15, command)
    monkeypatch.setattr(wrapper, "check_output", broken)
    assert run_r() != 0
    assert docker.calls == []


def test_bake_tags_for_the_push_address(stack, monkeypatch):
    monkeypatch.setenv("PORTMGR_MULTI_PLATFORM", "linux/arm64")
    docker = Docker().install(monkeypatch)
    assert run_r() == 0
    assert docker.calls == [
        "buildx bake --pull --push --set *.platform=linux/arm64 "
        f"--set web.tags={PUSH}/web:1 --set web.tags={PUSH}/web:latest web",
        "buildx bake --pull --push --set *.platform=linux/arm64 other",
    ]
