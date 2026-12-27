# Copyright (c) Microsoft Corporation.
# Licensed under the MIT License.
"""Test that preparation only ends quietly when nothing is left to do."""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "prepare-kernel-bump.sh"
OLD, NEW = "6.18.68.1", "6.18.71.2"


def git(repo: Path, *arguments: str) -> None:
    """Run git in the test repository."""
    identity = ["-c", "user.name=test", "-c", "user.email=test@example.com"]
    subprocess.run(["git", *identity, *arguments], cwd=repo, check=True, capture_output=True)


@pytest.mark.parametrize(
    ("kernel", "headers", "code", "message"),
    [
        (OLD, "6.18.66.2", 1, "pins are missing or differ: kernel '6.18.68.1', kernel-headers '6.18.66.2'"),
        ("6.12.1.1", "6.12.1.1", 1, "changes the kernel series, which requires a maintainer"),
        (OLD, OLD, 1, f"The tag rolling-lts/azl4/{NEW} no longer exists"),
        (NEW, NEW, 0, f"No candidate: 4.0 already has kernel {NEW}"),
    ],
)
def test_a_due_version_that_cannot_be_prepared_fails(
    tmp_path: Path, kernel: str, headers: str, code: int, message: str
) -> None:
    """The first job found work, so stopping here must fail unless 4.0 gained the version meanwhile."""
    repo = tmp_path / "repo"
    for component, version in (("kernel", kernel), ("kernel-headers", headers)):
        config = repo / "base" / "comps" / component / f"{component}.comp.toml"
        config.parent.mkdir(parents=True)
        config.write_text(f'origin = {{ uri = "https://x/archive/rolling-lts/azl4/{version}.tar.gz" }}\n')
    git(repo, "init", "--quiet")
    git(repo, "add", ".")
    git(repo, "commit", "--quiet", "--message", "base")
    offline = tmp_path / "bin" / "git"
    offline.parent.mkdir()
    offline.write_text(f'#!/bin/sh\n[ "$1" = ls-remote ] || exec {shutil.which("git")} "$@"\n')
    offline.chmod(0o755)
    environment = {
        **os.environ,
        "PATH": f"{offline.parent}{os.pathsep}{os.environ['PATH']}",
        "BASELINE_SHA": "HEAD",
        "TARGET_VERSION": NEW,
        "IS_PR": "false",
        "GITHUB_OUTPUT": str(tmp_path / "output"),
    }
    result = subprocess.run(
        ["bash", SCRIPT], cwd=repo, env=environment, check=False, capture_output=True, text=True
    )
    assert result.returncode == code
    assert message in result.stdout + result.stderr
    assert not (tmp_path / "output").exists()
