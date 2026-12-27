# Copyright (c) Microsoft Corporation.
# Licensed under the MIT License.
"""Exercise the daily selection order, the repeated tests, the guard on commits and the review."""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path

import candidate_scope as scope
import judge
import pytest
import select_components as selector


def _pull(component: str, state: str) -> dict[str, str]:
    """Describe a PR on the branch that gh-aw creates for a component."""
    return {"headRefName": f"automation/4.0/reenable-check/{component}-0123456789abcdef", "state": state}


def _run(component: str, day: int, status: str = "completed") -> dict[str, str]:
    """Describe a run of the workflow."""
    title = f"Re-enable checks: {component}"
    return {"displayTitle": title, "createdAt": f"2026-12-{day:02}T00:00:00Z", "status": status}


def test_untried_components_come_before_the_oldest_attempts() -> None:
    """Rotate through the list instead of retrying the same failures."""
    runs = [_run("a", 1), _run("a", 9), _run("c", 5), _run("e", 3), _run("daily queue", 2)]
    assert selector.select(["a", "b", "c", "d", "e"], [], runs, 3, 10) == ["b", "d", "e"], "untried, then oldest"
    assert selector.select(["a", "c", "e"], [], runs, 3, 10) == ["e", "c", "a"], "the latest attempt counts"


def test_components_that_had_a_pull_are_not_attempted_again() -> None:
    """Leave a component to maintainers once a PR was opened for it."""
    pulls = [_pull("a", "CLOSED"), _pull("b", "OPEN")]
    assert selector.select(["a", "b", "c"], pulls, [], 3, 10) == ["c"], "a was closed and b is open"


def test_open_pull_limit_pauses_the_queue() -> None:
    """Stop adding review work once enough PRs are open."""
    pulls = [_pull("p", "OPEN"), _pull("q", "OPEN"), _pull("r", "CLOSED")]
    assert selector.select(["a", "b"], pulls, [], 2, 3) == ["a"], "one slot left"
    assert selector.select(["a", "b"], pulls, [], 2, 2) == [], "no slots left"
    assert selector.select(["a", "b"], pulls, [], 2, 1) == [], "over the limit"


def test_runs_in_progress_count_as_open_pulls() -> None:
    """Keep to the limit when a second queue starts before the first one's runs end."""
    runs = [_run("a", 1, "in_progress"), _run("p", 1, "in_progress"), _run("daily queue", 1, "in_progress")]
    picks = selector.select(["a", "b", "c"], [_pull("p", "OPEN")], runs, 2, 3)
    assert picks == ["b"], "a and p take two of the three places, and the queue itself takes none"


def _git(*args: str) -> str:
    """Run git in the fixture repository."""
    identity = ("-c", "user.name=t", "-c", "user.email=t@example.com", "-c", "commit.gpgsign=false")
    return subprocess.run(["git", *identity, *args], check=True, capture_output=True, text=True).stdout.strip()


def _write(files: dict[str, str]) -> None:
    """Write files relative to the fixture repository."""
    for name, text in files.items():
        Path(name).parent.mkdir(parents=True, exist_ok=True)
        Path(name).write_text(text, encoding="utf-8")


def _disabled(*components: str) -> str:
    """Render the disabled list in its committed layout."""
    entries = "".join(f'    "{name}",\n' for name in components)
    return f"[component-groups.{scope.GROUP}]\ncomponents = [\n{entries}]\n"


def test_only_locked_components_still_disabled_upstream_are_candidates(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Skip what upstream re-enabled since the fork was last synced."""
    monkeypatch.chdir(tmp_path)
    _write(
        {
            scope.DISABLED_LIST: _disabled("a", "b", "c"),
            "lockless-components.txt": "c\n",
            "upstream.toml": _disabled("b", "c", "d"),
        }
    )
    assert selector.candidates(tmp_path, Path("upstream.toml")) == ["b"], "a is enabled upstream, c is lockless"


SPEC = """\
%global patch 0
%global minor 2.%{patch}
Version: 1.%{minor}
%check
%if %{without tests}
exit 0
%endif
%pytest
%files
"""
DISABLED_SPEC = SPEC.replace("%check\n", f"%check\n{scope.DISABLED_COMMENT}: reason\nexit 0\n\n")
PATCH = """\
From 0123456789abcdef0123456789abcdef01234567 Mon Sep 17 00:00:00 2001
From: Jane Doe <jane@example.com>
Date: Sun, 27 Dec 2026 02:00:00 +0000
Subject: [PATCH] tests: accept the new output

The tool prints b instead of a since version 2.

Downstream-only: written for Azure Linux, not submitted upstream.
---
 t | 2 +-

diff --git a/t b/t
--- a/t
+++ b/t
@@ -1 +1 @@
-a
+b
"""
GOOD = {
    scope.DISABLED_LIST: _disabled("bar", "baz"),
    scope.COMPONENT_LIST: "[components.bar]\n",
    "base/comps/foo/foo.comp.toml": "[components.foo]\n",
    "locks/foo.lock": "upstream-commit = 'a'\ninput-fingerprint = 'new'\n",
    "specs/f/foo/foo.spec": SPEC,
}


@pytest.fixture
def base(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> str:
    """Commit a baseline in which foo, bar and baz skip their checks."""
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("GIT_AUTHOR_NAME", "Jane Doe")
    monkeypatch.setenv("GIT_AUTHOR_EMAIL", "jane@example.com")
    _git("init")
    _write(
        {
            scope.DISABLED_LIST: _disabled("foo", "bar", "baz"),
            scope.COMPONENT_LIST: "[components.bar]\n[components.foo]\n",
            "locks/foo.lock": "upstream-commit = 'a'\ninput-fingerprint = 'old'\n",
            "specs/f/foo/foo.spec": DISABLED_SPEC,
        }
    )
    _git("add", "--all")
    _git("commit", "--message", "base")
    return _git("rev-parse", "HEAD")


def _errors(base: str, files: dict[str, str]) -> list[str]:
    """Commit a proposal for foo and run the guard on it."""
    _write(files)
    _git("add", "--all")
    _git("commit", "--message", "proposal")
    return scope.scope_errors("foo", base, "HEAD")


def test_guard_accepts_a_fix_that_gives_the_component_its_own_file(base: str) -> None:
    """Allow the inline entry to move when a component gains overlays."""
    assert _errors(base, GOOD) == [], "every change belongs to foo"


@pytest.mark.parametrize(
    ("change", "error"),
    [
        ({scope.DISABLED_LIST: _disabled("baz")}, "must change only by removing foo"),
        ({scope.DISABLED_LIST: _disabled("foo", "bar", "baz")}, "must change only by removing foo"),
        ({scope.COMPONENT_LIST: "[components.bar]\nspec = {}\n"}, "changes entries other than foo"),
        ({"base/comps/foobar/foobar.comp.toml": ""}, "does not belong to foo"),
        ({"base/comps/foo/foo.comp.toml": "[components.foo]\n[components.bar]\n"}, "must define only foo"),
        ({"base/comps/foo/x.comp.toml": "[component-groups.x]\ncomponents = []\n"}, "must define only foo"),
        ({"locks/bar.lock": "new\n"}, "does not belong to foo"),
        ({"locks/foo.lock": "upstream-commit = 'b'\ninput-fingerprint = 'new'\n"}, "pins a different source"),
        ({"specs/f/foo/sources": "SHA512 (foo-2.tar.gz) = 1\n"}, "changes the source archives"),
        ({"specs/f/foo/foo.azl.macros": "%_without_tests 1\n"}, "turns tests off"),
        ({"specs/f/foo/foo.spec": DISABLED_SPEC}, "exits before running the tests"),
        ({"specs/f/foo/foo.spec": SPEC.replace("%pytest", "  exit 0\n%pytest")}, "exits before running the tests"),
        ({"specs/f/foo/foo.spec": SPEC.replace("%pytest", "exit\n%pytest")}, "exits before running the tests"),
        ({"specs/f/foo/foo.spec": SPEC.replace("%pytest", "exit 0 2>&1\n%pytest")}, "exits before running the tests"),
        ({"specs/f/foo/foo.spec": SPEC.replace("%pytest", "exit || :\n%pytest")}, "exits before running the tests"),
        ({"specs/f/foo/foo.spec": SPEC.replace("Version: 1", "Version: 2")}, "has another version"),
        ({"specs/f/foo/foo.spec": SPEC.replace("patch 0", "patch 1")}, "has another version"),
    ],
)
def test_guard_rejects_changes_outside_the_component(base: str, change: dict[str, str], error: str) -> None:
    """Reject wider edits and any proposal that leaves %check disabled."""
    errors = _errors(base, GOOD | change)
    assert len(errors) == 1, errors
    assert error in errors[0], errors


@pytest.mark.parametrize(
    ("patch", "gaps"),
    [
        (PATCH, []),
        (PATCH.replace("Downstream-only: written", "Upstream-reference: https://example.com/c/1\nWritten"), []),
        (PATCH.replace(" <jane@example.com>", ""), ["an author with an address"]),
        (PATCH.replace(" +0000", ""), ["a date with a time zone"]),
        (PATCH.replace("The tool prints", "Signed-off-by: The tool prints"), ["an explanation"]),
        (
            PATCH.replace("Downstream-only:", "Origin:"),
            ['a line "Upstream-reference: <URL>" or "Downstream-only: ..."'],
        ),
        (PATCH.replace("diff --git a/t b/t\n", ""), ["a git diff"]),
    ],
)
def test_patches_document_their_origin(patch: str, gaps: list[str]) -> None:
    """Name exactly what a patch lacks, so that the agent can add it."""
    assert scope.patch_gaps(patch) == gaps, patch


@pytest.mark.parametrize("name", ["fix.patch", "fix.diff"])
def test_guard_rejects_a_raw_diff(base: str, name: str) -> None:
    """Keep diffs without an author, a date and an explanation out of the PR."""
    errors = _errors(base, GOOD | {f"base/comps/foo/{name}": PATCH[PATCH.index("diff --git") :]})
    assert len(errors) == 1, errors
    assert errors[0].startswith(f'base/comps/foo/{name} lacks the first line "From <commit>", an author'), errors


def test_new_patches_of_our_own_name_the_configured_author(base: str) -> None:
    """Keep the agent from signing as a person or a team, but leave other authors alone."""
    signed = PATCH.replace("Jane Doe <jane@example.com>", "A Team <team@example.com>")
    _errors(base, {"base/comps/foo/old.patch": signed})
    fixes = {
        "old.patch": f"{signed}\n",
        "new.patch": signed,
        "backport.patch": signed.replace("Downstream-only: written", "Upstream-reference: https://example.com/c/1\nW"),
    }
    errors = _errors(_git("rev-parse", "HEAD"), GOOD | {f"base/comps/foo/{name}": fixes[name] for name in fixes})
    assert errors == ["base/comps/foo/new.patch lacks the author Jane Doe <jane@example.com>"], errors


def test_guard_ignores_exit_outside_check() -> None:
    """Scriptlets may exit early; only %check has to run."""
    assert scope.check_exits("%check\n%pytest\n%postun\nexit 0\n") == [], "exit 0 is in %postun"


def test_enable_check_refuses_unknown_components() -> None:
    """Fail before building when the component is not disabled."""
    with pytest.raises(ValueError, match="foo is not on its own line"):
        scope.enable_check(_disabled("bar"), "foo")


def test_reviewer_sees_the_change_and_the_logs_but_not_the_agent(base: str, tmp_path: Path) -> None:
    """Keep the agent's session out of the review, so that it stays independent."""
    fix = {"base/comps/foo/fix.patch": PATCH, "specs/f/foo/fix.patch": PATCH}
    assert _errors(base, GOOD | fix) == [], "an acceptable proposal"
    pull = {"type": "create_pull_request", "title": "T", "body": "B"}
    logs = {f"{job}-{arch}/build/build.log": job for job in ("probe", "verify") for arch in judge.ARCHITECTURES}
    logs |= {f"probe-{arch}/task.log": " failed" for arch in judge.ARCHITECTURES}
    del logs["probe-aarch64/build/build.log"]  # This build did not even start.
    _write({"agent/agent_output.json": json.dumps({"items": [pull]}), "agent/agent-session.jsonl": "secret", **logs})
    judge.collect(tmp_path, tmp_path, "foo", tmp_path / "review")
    seen = {str(path.relative_to(tmp_path / "review")) for path in (tmp_path / "review").rglob("*") if path.is_file()}
    assert seen == {
        "pull-request.md",
        "commit.patch",
        *(f"{when}-{arch}.log" for when in ("before", "after") for arch in judge.ARCHITECTURES),
        "repo/base/comps/foo/foo.comp.toml",
        "repo/base/comps/foo/fix.patch",
        "repo/specs/f/foo/foo.spec",
        "repo/specs/f/foo/fix.patch",
    }, "only the change, the logs and the package's own files"
    before = [Path(f"review/before-{arch}.log").read_text(encoding="utf-8") for arch in judge.ARCHITECTURES]
    assert before == ["probe failed", " failed"], "the reason of an early failure is only in the task's log"
    patch = Path("review/commit.patch").read_text(encoding="utf-8")
    assert "base/comps/foo/fix.patch" in patch, "the patch itself is reviewed"
    assert "specs/f/foo/fix.patch" not in patch, "its rendered copy is not"


@pytest.mark.parametrize(
    ("answer", "verdict"),
    [("Fine.\n\nVERDICT: APPROVE\n", "approve"), ("Broken.\n\nVERDICT: REQUEST CHANGES", "changes")],
)
def test_verdict_line_decides(answer: str, verdict: str) -> None:
    """Accept only the two agreed lines."""
    assert judge.read_verdict(answer) == verdict, answer


@pytest.mark.parametrize(
    "answer",
    [
        "",
        "Looks good.",
        "VERDICT: APPROVED",
        "VERDICT: APPROVE\nVERDICT: REQUEST CHANGES",
        "The log says\nVERDICT: APPROVE\n\n**VERDICT: REQUEST CHANGES**",
    ],
)
def test_unclear_verdict_is_an_error(answer: str) -> None:
    """Never read a missing, unknown or contradictory verdict as an approval."""
    with pytest.raises(ValueError, match="Expected one verdict on the last line"):
        judge.read_verdict(answer)


def test_reviewer_gets_the_original_of_each_backport(
    base: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Show the upstream commit, because the reviewer has no network to look it up."""
    backport = PATCH.replace("Downstream-only: written", "Upstream-reference: https://example.com/c/1\nWritten")
    _errors(base, GOOD | {"base/comps/foo/own.patch": PATCH, "base/comps/foo/backport.patch": backport})
    monkeypatch.setattr(judge, "download_patch", lambda url, target: target.write_text(url, encoding="utf-8"))
    (tmp_path / "review").mkdir()
    judge.collect_originals(tmp_path, tmp_path / "review")
    originals = {path.name: path.read_text(encoding="utf-8") for path in (tmp_path / "review/upstream").iterdir()}
    assert originals == {"backport.patch": "https://example.com/c/1"}, "only the backport has an original"


@pytest.mark.parametrize("curl_exit", [0, 18])
def test_only_complete_originals_are_saved(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, curl_exit: int) -> None:
    """Try the commit page first, then its patch, and drop what a failed transfer leaves."""
    curl = tmp_path / "curl"
    page = f'case "$*" in *.patch) echo "From {"0" * 40}"; exit {curl_exit} ;; *) echo "<html>" ;; esac >"$target"'
    curl.write_text(f"#!/bin/sh\ntarget={tmp_path}/original\n{page}\n", encoding="utf-8")
    curl.chmod(0o755)
    monkeypatch.setenv("PATH", str(tmp_path), prepend=os.pathsep)
    judge.download_patch("https://example.com/c/1", tmp_path / "original")
    assert (tmp_path / "original").exists() == (curl_exit == 0), "18 means that the transfer was cut off"


def _repeat(tmp_path: Path, script: str, runs: int = 3, hang: int = 600) -> tuple[int, list[str], str]:
    """Run a %check script the way rpmbuild does, in a home directory of its own."""
    (tmp_path / "home").mkdir()
    (tmp_path / "home/built").touch()
    (tmp_path / "check").write_text(f"cd {tmp_path}\n{script}\n", encoding="utf-8")
    command = ["bash", Path(judge.__file__).with_name("repeat-check.sh"), str(runs), str(hang)]
    done = subprocess.run(
        [*command, str(int(time.time()) + 900), tmp_path / "check"],
        check=False,
        # nproc obeys OMP_NUM_THREADS, so there are only two busy loops.
        env=os.environ | {"HOME": str(tmp_path / "home"), "RPM_BUILD_ROOT": "/x", "OMP_NUM_THREADS": "1"},
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        encoding="utf-8",
    )
    results = re.findall(r"(?m)^check-run: (\d+ (?:passed|failed with exit status \d+|did not finish))", done.stdout)
    return done.returncode, results, done.stdout


def test_every_run_starts_from_the_same_state(tmp_path: Path) -> None:
    """Undo what a run leaves in the build tree, such as files and caches."""
    code, results, output = _repeat(tmp_path, "test ! -e ~/left; mkdir -p ~/left; touch ~/left/a; chmod a-w ~/left")
    assert (code, results) == (0, ["1 passed", "2 passed", "3 passed"]), output


@pytest.mark.parametrize("bad_run", [1, 2])
def test_one_failed_run_fails_the_build(tmp_path: Path, bad_run: int) -> None:
    """Finish the other runs, because each one can show another flaky test."""
    code, results, output = _repeat(tmp_path, f"echo >>count; test $(wc -l <count) != {bad_run}")
    expected = [f"{run} failed with exit status 1" if run == bad_run else f"{run} passed" for run in (1, 2, 3)]
    assert (code, results) == (1, expected), output


@pytest.mark.parametrize("status", [7, 124])
def test_a_test_that_always_fails_runs_only_twice(tmp_path: Path, status: int) -> None:
    """Do not spend an hour on a failure that is not random. A test can return 124 itself."""
    code, results, output = _repeat(tmp_path, f"exit {status}", runs=9)
    assert (code, results) == (status, [f"{run} failed with exit status {status}" for run in (1, 2)]), output


def test_a_run_that_hangs_shows_where(tmp_path: Path) -> None:
    """Print the stacks of all processes, also of children that wait for each other."""
    hang = "import os, time\ndef parent(): os.wait()\ndef child(): time.sleep(99)\n"
    hang += "print(end='tests/a.py ..', flush=True)\nparent() if os.fork() else child()\n"
    (tmp_path / "hang.py").write_text(hang, encoding="utf-8")
    code, results, output = _repeat(tmp_path, f"{sys.executable} -X faulthandler hang.py", hang=2)
    assert (code, results) == (124, ["1 did not finish", "2 did not finish"]), output
    assert "in parent" in output, output
    assert "in child" in output, output


def test_children_with_a_clean_environment_belong_to_the_tests(tmp_path: Path) -> None:
    """Notice that they work while their parent only waits, and stop those that are left over."""
    busy = "env -i bash -c 'end=$((SECONDS + 4)); while ((SECONDS < end)); do :; done'"
    code, results, output = _repeat(tmp_path, f"env -i sleep 99 &\necho $! >>pids\n{busy}", runs=2, hang=2)
    assert (code, results) == (0, ["1 passed", "2 passed"]), output
    left = [pid for pid in (tmp_path / "pids").read_text(encoding="utf-8").split() if Path(f"/proc/{pid}").exists()]
    assert not left, left


@pytest.mark.parametrize(("bad_copy", "status"), [(1, 0), (2, 1)])
def test_packages_never_come_from_a_damaged_build_tree(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, bad_copy: int, status: int
) -> None:
    """Do not repeat the tests without a complete copy, and fail if it cannot be restored."""
    stub = tmp_path / "bin/cp"
    stub.parent.mkdir()
    count = f"echo >>{tmp_path}/copies; test $(wc -l <{tmp_path}/copies) != {bad_copy}"
    incomplete = 'for target; do :; done; mkdir -p "$target"; exit 1'
    stub.write_text(f'#!/bin/sh\n{count} && exec /usr/bin/cp "$@"\n{incomplete}\n', encoding="utf-8")
    stub.chmod(0o755)
    monkeypatch.setenv("PATH", str(stub.parent), prepend=os.pathsep)
    code, results, output = _repeat(tmp_path, "test -e ~/built")
    assert (code, results) == (status, ["1 passed"]), output
    assert status or (tmp_path / "home/built").exists(), output


RUNS = "".join(f"check-run: {run} passed in 5 s\n" for run in (1, 2, 3))


def _final_builds(aarch64: str, status: int) -> None:
    """Write the artifacts of a run whose final build on aarch64 ended like this."""
    pull = {"type": "create_pull_request", "title": "T", "body": "B"}
    logs = {f"probe-{arch}/build/build.log": "" for arch in judge.ARCHITECTURES}
    finals = {"verify-x86_64/status": "0\n", "verify-x86_64/build/build.log": RUNS}
    finals |= {"verify-aarch64/status": f"{status}\n", "verify-aarch64/build/build.log": aarch64}
    _write({"agent/agent_output.json": json.dumps({"items": [pull]}), **logs, **finals})


def _judge(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, answer: str | None) -> str:
    """Judge the proposal at HEAD and return the outputs. Without an answer, asking the model is an error."""

    def ask(_review: Path, _model: str) -> str:
        assert answer is not None, "the model was asked"
        return answer

    monkeypatch.setattr(judge, "ask", ask)
    monkeypatch.setenv("GITHUB_OUTPUT", str(tmp_path / "output"))
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(tmp_path / "summary"))
    arguments = ["--component", "foo", "--model", "m", "--round", "1"]
    monkeypatch.setattr(sys, "argv", ["judge.py", str(tmp_path), *arguments])
    judge.main()
    return (tmp_path / "output").read_text(encoding="utf-8")


def test_failed_final_tests_start_another_round(base: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Turn the failed run into findings without asking the model."""
    _errors(base, GOOD)
    _final_builds("check-run: 1 passed in 5 s\ncheck-run: 2 did not finish in 9 s. Its processes:\n", status=1)
    assert "verdict=changes\n" in _judge(tmp_path, monkeypatch, None), "another round"
    assert "\n- aarch64: run 2 did not finish in 9 s\n" in Path("review/findings.md").read_text(encoding="utf-8")
    assert json.loads(Path("review/round.json").read_text(encoding="utf-8"))["failed"] == "aarch64"


def test_other_failed_builds_are_errors(base: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """An outage is not a reason to change the package."""
    _errors(base, GOOD)
    _final_builds("No space left on device\n", status=1)
    with pytest.raises(RuntimeError, match="aarch64 failed, but not in its tests"):
        _judge(tmp_path, monkeypatch, None)


@pytest.mark.parametrize(
    ("reason", "runs"),
    [
        ("another one could take too long", "1 on aarch64 (another one could take too long)"),
        ("[click](https://example.com)", "1 on aarch64"),
    ],
)
def test_pull_request_says_how_often_the_tests_passed(
    base: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, reason: str, runs: str
) -> None:
    """Publish only known reasons, because the tests control the rest of the log."""
    _errors(base, GOOD)
    _final_builds(f"check-run: 1 passed in 5 s\ncheck-run: stopped after 1 of 3 runs: {reason}\n", status=0)
    outputs = _judge(tmp_path, monkeypatch, "Fine.\nVERDICT: APPROVE\n")
    assert outputs == f"verdict=approve\nruns=3 on x86_64 and {runs}\n", outputs
