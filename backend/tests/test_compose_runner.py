"""ComposeRunner 보안/명령 구성 테스트 (임의 셸 금지, 경로 제한)."""
from __future__ import annotations

import subprocess

from app.docker_client import ComposeRunner


def _project(tmp_path):
    (tmp_path / "compose.yaml").write_text("services: {}\n", encoding="utf-8")
    return tmp_path


def test_validate_and_up_use_fixed_arguments_without_shell(tmp_path, monkeypatch):
    calls = []

    class Proc:
        returncode = 0
        stdout = "ok"
        stderr = ""

    def fake_run(args, **kwargs):
        calls.append((args, kwargs))
        return Proc()

    monkeypatch.setattr(subprocess, "run", fake_run)
    project = _project(tmp_path)
    runner = ComposeRunner(timeout=30)

    assert runner.validate(str(project), "compose.yaml", "sherpa").ok
    assert runner.up(str(project), "compose.yaml", "sherpa").ok

    assert calls[0][0] == [
        "docker", "compose", "-p", "sherpa", "-f", "compose.yaml", "config", "--quiet"]
    assert calls[1][0] == [
        "docker", "compose", "-p", "sherpa", "-f", "compose.yaml",
        "up", "-d", "--remove-orphans"]
    for _, kwargs in calls:
        assert kwargs["shell"] is False
        assert kwargs["cwd"] == str(project)
        assert kwargs["timeout"] == 30


def test_rejects_compose_path_traversal_and_injection(tmp_path):
    project = _project(tmp_path)
    runner = ComposeRunner()
    for bad in ("../compose.yaml", "/etc/passwd", "-f", ""):
        result = runner.validate(str(project), bad, "sherpa")
        assert result.ok is False


def test_rejects_invalid_project_name(tmp_path):
    project = _project(tmp_path)
    runner = ComposeRunner()
    for bad in ("../x", "Sherpa", "a b", "-p"):
        assert runner.up(str(project), "compose.yaml", bad).ok is False


def test_missing_docker_is_reported_without_shell(tmp_path, monkeypatch):
    project = _project(tmp_path)
    runner = ComposeRunner()

    def missing(*args, **kwargs):
        raise FileNotFoundError

    monkeypatch.setattr(subprocess, "run", missing)
    result = runner.validate(str(project), "compose.yaml", "sherpa")
    assert result.ok is False
    assert result.returncode == 127
    assert "docker executable not found" in result.stderr


def test_timeout_is_reported(tmp_path, monkeypatch):
    project = _project(tmp_path)
    runner = ComposeRunner(timeout=1)

    def timeout(*args, **kwargs):
        raise subprocess.TimeoutExpired(cmd="docker compose", timeout=1)

    monkeypatch.setattr(subprocess, "run", timeout)
    result = runner.up(str(project), "compose.yaml", "sherpa")
    assert result.ok is False
    assert result.returncode == 124
