"""Workflow and Compose settings that nothing else in the suite would notice breaking."""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest
import yaml


def _docs_check_script(repo_root: Path) -> str:
    workflow = yaml.safe_load(
        (repo_root / ".github/workflows/docs-change-check.yml").read_text(encoding="utf-8")
    )
    [step] = [step for step in workflow["jobs"]["check"]["steps"] if step.get("id") == "check"]
    return step["run"]


@pytest.mark.skipif(os.name == "nt", reason="the workflow step is a bash script")
@pytest.mark.parametrize("exit_code", [0, 1, 2])
def test_the_docs_check_records_its_exit_code(repo_root: Path, tmp_path: Path, exit_code: int) -> None:
    """The review issue opens on ``exit_code == '2'``, so a 2 has to be written down."""

    fake_uv = tmp_path / "uv"
    fake_uv.write_text(f"#!/bin/sh\nexit {exit_code}\n", encoding="utf-8")
    fake_uv.chmod(0o755)
    output = tmp_path / "output"
    output.touch()
    subprocess.run(
        ["bash", "-e", "-c", _docs_check_script(repo_root)],
        env={**os.environ, "PATH": f"{tmp_path}:{os.environ['PATH']}", "GITHUB_OUTPUT": str(output)},
        check=False,
        cwd=tmp_path,
    )
    assert output.read_text(encoding="utf-8").strip() == f"exit_code={exit_code}"


def test_compose_publishes_only_the_gateway_and_the_page(repo_root: Path) -> None:
    """The workers and the database have no authentication worth the name."""

    compose = yaml.safe_load((repo_root / "docker/docker-compose.yml").read_text(encoding="utf-8"))
    public = {
        name
        for name, service in compose["services"].items()
        for port in service.get("ports", [])
        if not str(port).startswith("127.0.0.1:")
    }
    assert public == {"api", "web"}
