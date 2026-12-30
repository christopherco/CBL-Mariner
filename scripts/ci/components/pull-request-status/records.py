# Copyright (c) Microsoft Corporation.
# Licensed under the MIT License.
"""Read what a run found from its artifacts.

They can contain text from pull requests, packages and agents. So only what has the expected
form gets through. Nothing in it is ever run here.
"""

from __future__ import annotations

import contextlib
import io
import json
import re
import zipfile
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any

from github import api, repository, request
from issue import UPSTREAM

if TYPE_CHECKING:
    from collections.abc import Iterator

ARCHITECTURES = ("x86_64", "aarch64")
SIZE_LIMIT = 5_000_000
# A record, and the scripts by test and architecture.
Found = tuple[dict[str, Any], dict[str, dict[str, bytes]]]


class MalformedError(RuntimeError):
    """An artifact is not what it should be. Reading it again does not help."""


@contextlib.contextmanager
def _untrusted() -> Iterator[None]:
    """Blame the artifact if it cannot be read."""
    try:
        yield
    except RuntimeError:
        raise
    except Exception as error:
        # The message can contain text from the artifact, and the log must not.
        raise MalformedError(type(error).__name__) from error


@dataclass(frozen=True)
class Workflow:
    """A workflow whose results count."""

    name: str
    subject: str
    mode: str


CHECK = "check-compatibility.lock.yml"
WORKFLOWS = {
    "test-upstream-pull-request.lock.yml": Workflow("Test Upstream Pull Request", "tests", "agent"),
    "repeat-pull-request-tests.yml": Workflow("Repeat Pull Request Tests", "tests", "repeat"),
    CHECK: Workflow("Check Compatibility", "compatibility", "script"),
}

# The compatibility check has no verdict of its own if a pull request changes no package.
NOTHING = "NOTHING TO CHECK"

# This version of the repository may not have this one yet.
REPEAT = Path(__file__).resolve().parents[4] / ".github/workflows/repeat-pull-request-tests.yml"

# The form of status.json, which `report.py status` writes. A field in a tuple can be missing. If
# there is None in the tuple, it can be null instead.
NAME = re.compile(r"[a-z0-9][a-z0-9-]{1,49}")
TIME = re.compile(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ")
OUTCOME = re.compile(r"[A-Za-z ]{1,80}")
ADDRESS = re.compile(r"(https://[^\s<>()\[\]\"'`|]+)?")
OUTCOMES = {
    "pull-request": (OUTCOME, None),
    "published": (OUTCOME, None),
    "level": re.compile("failed|unknown|known|passed"),
    "log": ADDRESS,
    # The version of the script. The build has none, and the first runs did not note it.
    "script": (re.compile("[0-9a-f]{64}"),),
}
# Whether the script is from an earlier run, which the first runs did not note either. If the same test
# ended differently in the same run, that comes with the result that counts.
RESULT = OUTCOMES | {"repeated": (bool,), "unstable": (OUTCOMES,)}
RECORD = {
    "version": int,
    "workflow": re.compile("tests"),
    "mode": re.compile("agent|repeat"),
    "stopped_early": bool,
    "held_back": bool,
    "repository": str,
    "number": int,
    "run": int,
    "attempt": int,
    "commit": re.compile("[0-9a-f]{40}"),
    "started": TIME,
    "finished": TIME,
    "result": re.compile("problems|unclear|passed"),
    "verdict": str,
    "complete": bool,
    # The architectures that could not be tested, and the numbers of the runs whose tests it knew. The
    # first runs did not note either.
    "untested": ([re.compile("x86_64|aarch64")],),
    "earlier": ([int],),
    "headline": str,
    "review": [{"title": str}],
    "problems": [{"title": str, "url": ADDRESS, "tests": [NAME]}],
    "report": ADDRESS,
    "logs": ADDRESS,
    "credits": int,
    "tests": [
        {
            "name": NAME,
            "fixed": bool,
            "origin": re.compile("fixed|new|changed|repeated"),
            "reason": str,
            "minutes": int,
            "fresh": bool,
            "reboot": bool,
            "results": {"x86_64": (RESULT,), "aarch64": (RESULT,)},
        }
    ],
}


def fit(value: Any, form: Any, place: str = "status.json") -> Any:  # noqa: ANN401 - any JSON
    """Return the expected fields of a value. Fields that nobody knows are left out."""
    if isinstance(value, str):
        # JSON can contain halves of characters, which no file can.
        value = value.encode(errors="replace").decode()
    if isinstance(form, tuple):
        return None if value is None and None in form else fit(value, form[0], place)
    if isinstance(form, dict) and isinstance(value, dict):
        missing = {key for key, inner in form.items() if isinstance(inner, tuple) and None not in inner} - value.keys()
        fields = {key: inner for key, inner in form.items() if key not in missing}
        return {key: fit(value.get(key), inner, f"{place}: {key}") for key, inner in fields.items()}
    if isinstance(form, list) and isinstance(value, list):
        return [fit(entry, form[0], place) for entry in value]
    if isinstance(form, re.Pattern) and isinstance(value, str) and form.fullmatch(value):
        return value
    if isinstance(form, type) and type(value) is form:
        return value
    raise MalformedError(f"{place} has an unexpected form")


def subject(run: dict[str, Any]) -> tuple[str, int] | None:
    """Tell from its title which pull request a run is about, if it is one that has an issue."""
    title = run["display_title"].strip()
    found = re.search(r"([\w.-]+/[\w.-]+)(?:#|/pull/)(\d{1,9})\b", title) or re.search(r"()[\s#](\d{1,9})$", title)
    names = {"": UPSTREAM, UPSTREAM.lower(): UPSTREAM, repository().lower(): repository()}
    name = names.get(found[1].lower()) if found else None
    return (name, int(found[2])) if found and name else None


def workflow(run: dict[str, Any]) -> Workflow | None:
    """Tell which of the workflows a run belongs to."""
    return WORKFLOWS.get(run["path"].partition("@")[0].removeprefix(".github/workflows/"))


def _artifact(run: dict[str, Any], name: str) -> zipfile.ZipFile | None:
    """Download an artifact of a run, if it has one."""
    found = api(f"repos/{repository()}/actions/runs/{run['id']}/artifacts?name={name}")["artifacts"]
    newest = max(
        (entry for entry in found if not entry["expired"]), key=lambda entry: entry["created_at"], default=None
    )
    if newest is None:
        return None
    return zipfile.ZipFile(io.BytesIO(request(f"repos/{repository()}/actions/artifacts/{newest['id']}/zip")))


def _read(archive: zipfile.ZipFile, path: str) -> bytes:
    """Read a file from an artifact, unless it is far too large."""
    if archive.getinfo(path).file_size > SIZE_LIMIT:
        raise MalformedError(f"{path} is too large")
    return archive.read(path)


@_untrusted()
def tested_commit(run: dict[str, Any]) -> str | None:
    """Tell which commit a run is about, once it knows that itself."""
    if workflow(run) == WORKFLOWS[CHECK]:
        plan = _plan(run)
        return fit(plan["head"], RECORD["commit"], "plan.json") if plan else None
    archive = _artifact(run, "pull-request")
    return json.loads(_read(archive, "pull-request.json"))["head"]["sha"] if archive else None


def _tests(run: dict[str, Any]) -> Found | None:
    """Read the results and the scripts of a run of the tests."""
    archive = _artifact(run, "status")
    if archive is None:
        return None
    record = fit(json.loads(_read(archive, "status.json")), RECORD)
    if record["run"] != run["id"]:
        raise MalformedError("status.json is about another run")
    for time in ("started", "finished"):
        # The form does not rule out February 30.
        datetime.fromisoformat(record[time])
    files = set(archive.namelist())
    scripts: dict[str, dict[str, bytes]] = {}
    for name in (test["name"] for test in record["tests"]):
        for arch in ARCHITECTURES:
            # The first runs saved one script for all architectures.
            for path in (f"tests/{name}/script.sh", f"tests/{name}/{arch}.sh"):
                if path in files:
                    scripts.setdefault(name, {})[arch] = _read(archive, path)
    return record, scripts


def _plan(run: dict[str, Any]) -> dict[str, Any] | None:
    """Read what the compatibility check finds out about a pull request before it builds anything."""
    archive = _artifact(run, "plan")
    return json.loads(_read(archive, "plan.json")) if archive else None


def _check(run: dict[str, Any], pull: dict[str, Any], **details: object) -> Found:
    """Describe a run of the compatibility check in the same form as those of the tests."""
    record = {
        "version": 1,
        "workflow": "compatibility",
        "mode": "script",
        "stopped_early": False,
        "held_back": False,
        "repository": pull["repository"],
        "number": pull["number"],
        "run": run["id"],
        "attempt": run["run_attempt"],
        "commit": pull["head"],
        "logs": f"{run['html_url']}#artifacts",
        "credits": 0,
        "tests": [],
        **details,
    }
    return fit(record, RECORD | {"workflow": str, "mode": str}, "result.json"), {}


def _nothing_to_check(run: dict[str, Any]) -> Found | None:
    """Tell whether the compatibility check has no result because no package changes. That is an answer, too.

    The plan only lists the changed packages, even if there are none, once the check has looked.
    So it does not do that if the check has rejected its input or broken off.
    """
    plan = _plan(run)
    if plan is None or plan.get("components") != {}:
        return None
    return _check(
        run,
        plan,
        started=run["updated_at"],
        finished=run["updated_at"],
        result="passed",
        verdict=NOTHING,
        complete=True,
        headline="The pull request changes no package, so there is nothing to check.",
        review=[],
        problems=[],
        # There is no report, but this page can say more.
        report=run["html_url"],
    )


def _compatibility(run: dict[str, Any]) -> Found | None:
    """Convert the result of the compatibility check."""
    archive = _artifact(run, "result")
    if archive is None:
        return _nothing_to_check(run)
    result = json.loads(_read(archive, "result.json"))
    verdict = result["result"]
    titles: dict[str, list[dict[str, Any]]] = {"fail": [], "review": []}
    for finding in result["findings"]:
        titles.setdefault(finding["level"], []).append({"title": finding["title"], "url": "", "tests": []})
    unfinished = [
        entry for check in result["checks"].values() for arch in check.values() for entry in arch["unfinished"]
    ]
    checked = f"{datetime.fromisoformat(result['checked_at']).astimezone(UTC):%Y-%m-%dT%H:%M:%SZ}"
    return _check(
        run,
        result["pull_request"],
        started=checked,
        finished=checked,
        result={"FAIL": "problems", "PASS": "passed"}.get(verdict, "unclear"),
        verdict=verdict,
        complete=verdict != "INCONCLUSIVE" and not unfinished,
        headline=f"{verdict}: {result['reason']}",
        review=titles["review"],
        problems=titles["fail"],
        report="",
    )


@_untrusted()
def read(run: dict[str, Any]) -> Found | None:
    """Read the record of a finished run, and the scripts of its tests. Not every run leaves one."""
    found = workflow(run)
    if found is None:
        raise MalformedError("this workflow has no results that count")
    answer = _tests(run) if found.subject == "tests" else _compatibility(run)
    # A build that breaks out of its container could upload results of its own. The title comes
    # from whoever started the run.
    if answer and (answer[0]["repository"], answer[0]["number"]) != subject(run):
        raise MalformedError("they are about another pull request than the title of the run")
    return answer
