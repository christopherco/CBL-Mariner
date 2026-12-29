# Copyright (c) Microsoft Corporation.
# Licensed under the MIT License.
"""Test that text and files of a pull request (PR) have no effect on the runner itself.

This runs the scripts of the workflow and container.sh, with stand-ins for all programs that
print something from the PR.
"""

from __future__ import annotations

import os
import platform
import re
import shutil
import subprocess
from pathlib import Path
from textwrap import dedent

import pytest
from pull_request import REFUSED

CONTAINER = Path(__file__).resolve().parents[1] / "container.sh"
# In the image of the comparison, only the helpers are there, and these tests get skipped.
REPOSITORY = (CONTAINER.parent / "../../../..").resolve()
WORKFLOW = REPOSITORY / ".github/workflows/check-compatibility.md"
STEP = re.compile(r"^ {6}- name: (.+)\n(?:(?! {6}- ).*\n)*? {8}run: (?:\|\n((?: {10}.*\n)+)|(.*)\n)", re.MULTILINE)
# These print nothing from the PR, except for the last one: it only puts that into an annotation with the right escapes.
OTHERS = {
    "Look up the pull request",
    "Remove Azure Linux 4.0",
    "Find or create the issue about the pull request",
    "Tell Pull Request Status that this run is done",
    "Publish the report",
}
SCRIPTS = {
    name: dedent(block or line)
    for name, block, line in STEP.findall(WORKFLOW.read_text(encoding="utf-8") if WORKFLOW.is_file() else "")
    if name not in OTHERS
}
# The runner obeys this wherever it is in a line, and then suppresses all outputs of the job that say "true".
COMMAND = "text ##[add-mask]true%0A"
NOISY = f"""#!/bin/sh
echo '{COMMAND}'
echo '{COMMAND}' >&2
"""
NOTES = """#!/bin/sh
echo "$(basename "$0") $*" >> "$NOTES"
"""
VERSION = "5899a1c0ffbb2ac06bcb243d332d26645d116318"

pytestmark = pytest.mark.skipif(
    not all(map(shutil.which, ("awk", "bash", "openssl"))), reason="needs the tools of GitHub's runners"
)


@pytest.fixture
def workspace(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Create the files that the steps start from."""
    for name in ("bin", "builds", "candidate", "plan"):
        (tmp_path / name).mkdir()
    (tmp_path / "scripts").symlink_to(REPOSITORY / "scripts")
    (tmp_path / "candidate/.azldev-version").write_text(f"{VERSION}\n", encoding="utf-8")
    (tmp_path / "plan/plan.json").write_text("{}", encoding="utf-8")
    monkeypatch.setenv("PATH", f"{tmp_path / 'bin'}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setenv("NOTES", str(tmp_path / "notes"))
    return tmp_path


def stand_in(workspace: Path, script: str, *programs: str) -> None:
    """Replace programs with a script."""
    for name in programs:
        (workspace / "bin" / name).write_text(script, encoding="utf-8")
        (workspace / "bin" / name).chmod(0o755)


def test_steps_are_found() -> None:
    """Otherwise, the next test would have nothing to do."""
    if not WORKFLOW.is_file():
        pytest.skip("the workflow is not here")
    assert {"Build the changed components", "Compare them with the published packages", "Decide"} <= SCRIPTS.keys()


@pytest.mark.parametrize("name", SCRIPTS)
def test_the_runner_obeys_no_command_of_the_pull_request(workspace: Path, name: str) -> None:
    """Commands are off from the first line on, and both streams are one, because the runner mixes them up.

    They stay off, because a container can still print something after its step was stopped.
    """
    stand_in(workspace, NOISY, "docker", "git", "jq", "python3")
    command = ["bash", "-e", "-c", SCRIPTS[name]]
    environment = os.environ | {"ARCH": platform.machine(), "SIDE": "after"}
    run = subprocess.run(command, check=True, capture_output=True, encoding="utf-8", cwd=workspace, env=environment)
    first, *lines = run.stdout.splitlines()
    assert re.fullmatch("::stop-commands::[0-9a-f]{32}", first)
    assert COMMAND in lines
    assert first.replace("stop-commands::", "") + "::" not in lines
    assert not run.stderr


def test_version_of_azldev(workspace: Path) -> None:
    """The image gets the one that the checkout names."""
    stand_in(workspace, NOTES, "docker")
    subprocess.run(["bash", str(CONTAINER), "azldev", str(workspace / "candidate")], check=True)
    assert f"--build-arg AZLDEV_VERSION={VERSION} " in (workspace / "notes").read_text(encoding="utf-8")


@pytest.mark.parametrize(
    "text", [None, "", "\n", "1 2\n", "1\n2\n", "v1/x\n", "$(id)\n", f"{COMMAND}\n", "v1\u00e9\n", "link", "directory"]
)
def test_other_versions_are_refused(workspace: Path, text: str | None) -> None:
    """A link could lead to any file of the runner. Nothing gets built, and waiting would not help."""
    stand_in(workspace, NOTES, "docker", "sleep")
    file = workspace / "candidate/.azldev-version"
    file.rename(workspace / "file-of-the-runner")
    if text == "link":
        file.symlink_to(workspace / "file-of-the-runner")
    elif text == "directory":
        file.mkdir()
    elif text is not None:
        file.write_text(text, encoding="utf-8")
    for task in ("version", "azldev"):
        command = ["bash", str(CONTAINER), task, str(workspace / "candidate")]
        run = subprocess.run(command, check=False, capture_output=True, encoding="utf-8")
        assert run.returncode == REFUSED
        assert "one version of azldev" in run.stderr
    assert not (workspace / "notes").exists()
