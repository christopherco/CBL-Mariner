# Copyright (c) Microsoft Corporation.
# Licensed under the MIT License.
"""Check what build.sh collects and when it is used again, with stand-ins for Docker and GitHub."""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest

HELPERS = Path(__file__).resolve().parents[1]
REUSE = ("bash", str(HELPERS / "reuse-build.sh"), "microsoft/azurelinux#7", "build", "reused")
PRIVATE = "for nobody else"
# Makes GitHub's runner suppress every output of the job that contains "foo". The encoded line
# break separates it from what git adds to the line.
MASK = "::add-mask::foo%0A"
# Leaves behind what a build does, symlinks to files outside of the checkout, and names that
# upload-artifact prints because they differ only in case.
DOCKER = f"""#!/usr/bin/env bash
set -euo pipefail
echo "$*" >> "$WORK/calls"
echo '{MASK}'
echo '{MASK}' >&2
if [[ "$1" == build ]]; then exit; fi
cd "$WORK/checkout/base"
rm --recursive --force build out
mkdir --parents build/work/foo/1/rpm-build-1 out/rpms/rpm-base
echo log > build/work/foo/1/rpm-build-1/build.log
echo package > out/rpms/rpm-base/foo.rpm
mkdir out/rpms/rpm-sdk
echo package > 'out/rpms/rpm-sdk/foo-1.0~rc1^2-3.x86_64.rpm'
for name in '##[add-mask]foo' '##[ADD-MASK]foo'; do
  mkdir "out/rpms/$name"
  echo package | tee "out/rpms/$name/foo.rpm" > "out/rpms/rpm-base/$name.rpm"
done
ln --symbolic "$WORK/outside/file.rpm" build/work/foo/1/rpm-build-1/root.log
ln --symbolic "$WORK/outside/file.rpm" out/rpms/rpm-base/bar.rpm
ln --symbolic "$WORK/outside" out/rpms/rpm-nvidia
"""
GH = """#!/usr/bin/env bash
set -euo pipefail
case "$*" in
  "api repos/owner/fork/actions/artifacts?name=build&"*) echo 2 ;;
  "api repos/owner/fork/actions/runs/2") echo "$RUN" ;;
  "run download 2 --name build --dir reused")
    cp --recursive result reused
    exit "${DOWNLOAD_STATUS:-0}" ;;
  *) exit 1 ;;
esac
"""

# A run that built packages which can be used again.
TRUSTED = {
    "path": ".github/workflows/test-upstream-pull-request.lock.yml",
    "event": "workflow_dispatch",
    "display_title": "Test microsoft/azurelinux#7",
    "repository": {"id": 4},
    "head_repository": {"id": 4},
}

pytestmark = pytest.mark.skipif(not shutil.which("jq"), reason="needs jq, which GitHub's runners have")


@pytest.fixture
def result(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Build a pull request that tries to get at files of the machine."""
    for name, script in {"docker": DOCKER, "gh": GH}.items():
        (tmp_path / "bin").mkdir(exist_ok=True)
        (tmp_path / "bin" / name).write_text(script, encoding="utf-8")
        (tmp_path / "bin" / name).chmod(0o755)
    (tmp_path / "outside").mkdir()
    (tmp_path / "outside/file.rpm").write_text(PRIVATE, encoding="utf-8")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("WORK", str(tmp_path))
    monkeypatch.setenv("PATH", f"{tmp_path / 'bin'}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setenv("GITHUB_REPOSITORY", "owner/fork")
    monkeypatch.setenv("RUN", json.dumps(TRUSTED))

    (tmp_path / "checkout/base").mkdir(parents=True)
    (tmp_path / "checkout/.azldev-version").symlink_to(tmp_path / "outside/file.rpm")
    (tmp_path / "checkout/.gitattributes").write_text(f"* {MASK}\n", encoding="utf-8")
    git = ("git", "-C", "checkout", "-c", "user.name=n", "-c", "user.email=e")
    for command in (("init", "--quiet"), ("add", "."), ("commit", "--quiet", "--message=m")):
        subprocess.run([*git, *command], check=True)
    subprocess.run(["bash", str(HELPERS / "build.sh"), "checkout", "result", "foo"], check=True)
    return tmp_path / "result"


def test_result_contains_only_files_of_the_checkout(result: Path) -> None:
    """Never publish a file of the machine, whatever the pull request links to."""
    files = {str(path.relative_to(result)): path.read_text(encoding="utf-8") for path in result.rglob("*.*")}
    assert files["logs/foo-build.log"] == "log\n", "the log of the build"
    packages = {name for name in files if name.startswith("packages/")}
    assert packages == {"packages/base/foo.rpm", "packages/builddeps/foo-1.0~rc1^2-3.x86_64.rpm"}, "real packages"
    assert PRIVATE not in "".join(files.values()), "neither through a file nor through a directory"
    assert PRIVATE not in Path("calls").read_text(encoding="utf-8"), "nor as the version of azldev"


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("7", "microsoft/azurelinux 7"),
        ("microsoft/azurelinux#7", "microsoft/azurelinux 7"),
        ("owner/fork#7", "owner/fork 7"),
        ("https://github.com/owner/fork/pull/7", "owner/fork 7"),
        ("https://github.com/owner/fork/pull/7/", "owner/fork 7"),
        ("https://github.com/owner/fork/pull/7/files?w=1#diff-0a", "owner/fork 7"),
        ("https://github.com/microsoft/azurelinux/pull/7#owner/fork#8", "microsoft/azurelinux 7"),
        ("someone/else#7", None),
        ("else/owner/fork#7", None),
        ("https://github.com.example.org/owner/fork/pull/7", None),
        ("https://github.com/owner/fork/issues/7", None),
        ("https://github.com/someone/else/pull/7/files", None),
        ("https://github.com/owner/fork/pull/7x/files", None),
        ("https://github.com/owner/fork/pull/7/files\n::add-mask::x", None),
        ("7/files", None),
        ("owner/fork#7/../8", None),
        ("owner/fork#", None),
        ("0", None),
        ("7\n8", None),
        ("$(id)", None),
        ("", None),
    ],
)
def test_only_pull_requests_of_two_repositories_are_accepted(text: str, expected: str | None) -> None:
    """Never build or address anything else, whatever somebody enters."""
    environment = os.environ | {"GITHUB_REPOSITORY": "owner/fork", "PULL_REQUEST": text}
    command = ["bash", "-c", 'set -euo pipefail; . "$0"; echo "$repository $number"', str(HELPERS / "parse-input.sh")]
    run = subprocess.run(command, check=False, env=environment, capture_output=True, text=True)
    assert (run.returncode == 0) == (expected is not None)
    if expected:
        assert run.stdout == f"{expected}\n"
    else:
        assert run.stdout.startswith("::error::"), "says why"
        assert len(run.stdout.splitlines()) == 1, "without repeating the text, which could be a command"


@pytest.mark.usefixtures("result")
@pytest.mark.parametrize(
    "command", [("build.sh", "checkout", "result", "foo"), ("checkout.sh", "owner/fork", "HEAD", "candidate")]
)
def test_the_runner_obeys_no_command_of_the_pull_request(
    command: tuple[str, ...], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Never let the pull request suppress the outputs of a job, for example."""
    monkeypatch.setenv("GIT_CONFIG_COUNT", "1")
    monkeypatch.setenv("GIT_CONFIG_KEY_0", f"url.{tmp_path / 'checkout'}.insteadOf")
    monkeypatch.setenv("GIT_CONFIG_VALUE_0", "https://github.com/owner/fork")
    run = subprocess.run(["bash", str(HELPERS / command[0]), *command[1:]], check=True, capture_output=True, text=True)
    first, *lines = run.stdout.splitlines()
    assert re.fullmatch("::stop-commands::[0-9a-f]{32}", first), "off before anything else is printed"
    assert first.replace("stop-commands::", "") + "::" not in lines, "and not on again before the step ends"
    assert any(line.startswith(MASK) for line in lines), "while there is a command"
    assert not run.stderr, "nothing outside of that, because the runner reads both independently"


@pytest.mark.parametrize(
    ("components", "changes", "expected"),
    [
        ("foo", {}, 0),
        ("foo bar", {}, 1),
        ("foo", {"builder": f"{'0' * 64}  build.sh\n"}, 1),
        ("foo", {"builder": ""}, 1),
        ("foo", {"status": "1\n"}, 1),
    ],
)
def test_packages_are_used_again_only_if_the_build_would_be_the_same(
    result: Path, components: str, changes: dict[str, str], expected: int
) -> None:
    """Never leave out a component, or test a changed build.sh with the packages of the old one."""
    for name, text in changes.items():
        (result / name).write_text(text, encoding="utf-8")
    run = subprocess.run([*REUSE, *components.split()], check=False)
    assert run.returncode == expected, "0 means that the packages are used"
    assert Path("reused/packages/base/foo.rpm").exists() == (expected == 0), "nothing may stay behind otherwise"


@pytest.mark.usefixtures("result")
@pytest.mark.parametrize(
    ("change", "expected"),
    [
        ({"path": ".github/workflows/repeat-pull-request-tests.yml"}, 0),
        ({"display_title": "Repeat the tests of microsoft/azurelinux#7"}, 0),
        ({"display_title": "Test https://github.com/microsoft/azurelinux/pull/7"}, 0),
        ({"display_title": "Test https://github.com/microsoft/azurelinux/pull/7/files#diff-0a"}, 0),
        ({"display_title": "Test https://github.com/owner/fork/pull/8#microsoft/azurelinux#7"}, 1),
        ({"display_title": "Something else"}, 1),
        ({"display_title": "Repeat the tests of microsoft/azurelinux#17"}, 1),
        ({"display_title": "Test owner/fork#7"}, 1),
        ({"path": ".github/workflows/other.yml"}, 1),
        ({"event": "pull_request"}, 1),
        ({"head_repository": {"id": 5}}, 1),
    ],
)
def test_packages_come_only_from_runs_that_nobody_else_can_start(
    monkeypatch: pytest.MonkeyPatch, change: dict[str, object], expected: int
) -> None:
    """Never test packages that another pull request has uploaded under the same name."""
    monkeypatch.setenv("RUN", json.dumps(TRUSTED | change))
    assert subprocess.run([*REUSE, "foo"], check=False).returncode == expected, "0 means that the packages are used"


@pytest.mark.usefixtures("result")
def test_a_download_that_breaks_off_leaves_nothing_behind(monkeypatch: pytest.MonkeyPatch) -> None:
    """Never add files of an earlier build to a new one."""
    monkeypatch.setenv("DOWNLOAD_STATUS", "1")
    assert subprocess.run([*REUSE, "foo"], check=False).returncode == 1, "the packages have to be built"
    assert not Path("reused").exists()
