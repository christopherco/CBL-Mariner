# Copyright (c) Microsoft Corporation.
# Licensed under the MIT License.
"""Sample results, and a stand-in for GitHub."""

from __future__ import annotations

import io
import json
import re
import subprocess
import zipfile
from typing import Any

HEAD = "a" * 40
OLDER = "b" * 40


def make_record(run: int, **changes: Any) -> dict[str, Any]:  # noqa: ANN401 - any field of a record
    """Describe a run of the tests in which everything passed. A higher number means a later run."""
    return {
        "version": 1,
        "workflow": "tests",
        "mode": "agent",
        "stopped_early": False,
        "held_back": False,
        "repository": "microsoft/azurelinux",
        "number": 7,
        "run": run,
        "attempt": 1,
        "commit": HEAD,
        "started": f"2026-01-{run:02}T00:00:00Z",
        "finished": f"2026-01-{run:02}T00:00:00Z",
        "result": "passed",
        "verdict": "Passed",
        "complete": True,
        "headline": "All 1 tests passed",
        "review": [],
        "problems": [],
        "report": f"https://github.com/owner/fork/issues/5#{run}",
        "logs": f"https://github.com/owner/fork/logs/{run}",
        "credits": 1,
        "tests": [make_test("new", "passed")],
    } | changes


def make_test(name: str, *levels: str, **changes: Any) -> dict[str, Any]:  # noqa: ANN401 - any field of a test
    """Describe a test by its levels on x86_64 and aarch64."""
    results = {
        arch: {"pull-request": "passed", "published": "passed", "level": level, "log": f"https://example.org/{name}"}
        for arch, level in zip(("x86_64", "aarch64"), levels, strict=False)
    }
    details = {"fixed": False, "origin": "new", "reason": f"Reason of {name}"}
    how = {"minutes": 10, "fresh": False, "reboot": False}
    return {"name": name, **details, **how, "results": results} | changes


def both(script: bytes) -> dict[str, bytes]:
    """Use the same script on both architectures."""
    return {"x86_64": script, "aarch64": script}


class FakeGitHub:
    """Answer requests from a table, and note every request and change."""

    def __init__(self) -> None:
        """Start with an empty repository."""
        self.answers: dict[str, Any] = {"repos/owner/fork": {"default_branch": "main"}, "repos/owner/fork/labels": []}
        self.requests: list[str] = []
        self.issues: list[dict[str, Any]] = []
        self.rendered = "<p>harmless</p>"
        self.broken: set[str] = set()
        self.changes: list[tuple[str, dict[str, Any]]] = []

    def add_issue(self, number: int, body: str, *labels: str, state: str = "OPEN") -> None:
        """Add an issue that a workflow has created."""
        nodes = [{"name": label} for label in labels]
        self.issues.append({"number": number, "title": "x", "body": body, "state": state, "labels": {"nodes": nodes}})

    def add_artifact(self, run: int, name: str, files: dict[str, str]) -> None:
        """Add an artifact to a run."""
        content = io.BytesIO()
        with zipfile.ZipFile(content, "w") as archive:
            for path, text in files.items():
                archive.writestr(path, text)
        entry = {"id": run, "expired": False, "created_at": "2026-01-01T00:00:00Z"}
        self.answers[f"repos/owner/fork/actions/runs/{run}/artifacts?name={name}"] = {"artifacts": [entry]}
        self.answers[f"repos/owner/fork/actions/artifacts/{run}/zip"] = content.getvalue()

    def answer(self, path: str, body: dict[str, Any] | None) -> Any:  # noqa: ANN401 - whatever GitHub returns
        """Answer one request."""
        place, _, query = path.partition("?")
        self.requests.append(place)
        if place in self.broken:
            raise KeyError(place)
        if place == "markdown":
            return self.rendered.encode()
        if place == "graphql":
            start = int((body or {})["variables"]["cursor"] or 0)
            page = {"hasNextPage": start + 2 < len(self.issues), "endCursor": str(start + 2)}
            found = {"nodes": self.issues[start : start + 2], "pageInfo": page}
            return {"data": {"repository": {"issues": found}}}
        if body:
            return self.change(place, body)
        if "page=" in query and "page=1" not in query.split("&"):
            return []
        if place.endswith("/artifacts"):
            return self.answers.get(path, {"artifacts": []})
        return self.open_pulls(place) if place == "repos/microsoft/azurelinux/pulls" else self.answers[place]

    def open_pulls(self, place: str) -> list[dict[str, Any]]:
        """List pull requests. Unlike the answer about a single one, this does not say whether it was merged."""
        pulls = {path: answer for path, answer in self.answers.items() if path.startswith(f"{place}/")}
        entries = [pull | {"number": int(path.rpartition("/")[2])} for path, pull in pulls.items()]
        return [{key: entry[key] for key in entry.keys() - {"merged"}} for entry in entries if entry["state"] == "open"]

    def change(self, place: str, body: dict[str, Any]) -> Any:  # noqa: ANN401 - whatever GitHub returns
        """Change something, and show that in later answers."""
        self.changes.append((place, body))
        if place == "repos/owner/fork/issues":
            self.add_issue(100 + len(self.issues), body["body"])
            self.issues[-1]["title"] = body["title"]
            return {"number": self.issues[-1]["number"]}
        if found := re.fullmatch(r"repos/owner/fork/issues/(\d+)", place):
            [entry] = [entry for entry in self.issues if entry["number"] == int(found[1])]
            entry |= {key: value for key, value in body.items() if key in {"title", "body"}}
            entry["state"] = body["state"].upper()
            entry["labels"] = {"nodes": [{"name": label} for label in body.get("labels", [])]}
        return self.answers.get(place, {})

    def call(self, *arguments: str, text: bytes | None) -> subprocess.CompletedProcess[bytes]:
        """Stand in for the command-line tool."""
        try:
            answer = self.answer(arguments[0], json.loads(text) if text else None)
        except KeyError:
            return subprocess.CompletedProcess(arguments, 1, b"", b"gh: Not Found (HTTP 404)")
        output = answer if isinstance(answer, bytes) else json.dumps(answer).encode()
        return subprocess.CompletedProcess(arguments, 0, output)
