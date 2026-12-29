# Copyright (c) Microsoft Corporation.
# Licensed under the MIT License.
# ruff: noqa: INP001 - This is started directly and not part of a package.
"""Check the inputs of a run, and split its parts into jobs."""

from __future__ import annotations

import json
import os
import re
import subprocess
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
PARTS = ("replays", "headers", "unit", "metadata", "libraries")
RUNNERS = {"x86_64": "ubuntu-24.04", "aarch64": "ubuntu-24.04-arm"}
# bind, tree-sitter and varnish have to fail, and python-alembic needs a review.
KNOWN = "bind-9.18.50-6 tree-sitter-0.26.7-3 varnish-7.7.3-6 python-alembic-1.20.0-2"
# With more updates than this, some share a job.
MAX_REPLAYS = 60
# Increase this if the data gets another form.
DATA = "compat-data-{kind}-v1"
# How the parts name a script in questions/, such as question:links.
QUESTION = "question:"


def resolve(name: str, value: str) -> str:
    """Look up the full commit hash of a commit or branch."""
    if not re.fullmatch(r"[\w][\w./-]*", value) or ".." in value:
        raise ValueError(f"{name} is not the name of a commit or branch")
    command = ["gh", "api", f"repos/{os.environ['GITHUB_REPOSITORY']}/commits/{value}", "--jq", ".sha"]
    result = subprocess.run(command, check=False, capture_output=True, encoding="utf-8")
    if result.returncode or not re.fullmatch(r"[0-9a-f]{40}", result.stdout.strip()):
        raise ValueError(f"{name}: there is no commit {value}, or GitHub does not answer: {result.stderr.strip()}")
    return result.stdout.strip()


def source_name(text: str) -> str:
    """Complete the name of a source package, such as bind-9.18.50-6."""
    name = text.removesuffix(".src.rpm")
    name += "" if ".azl" in name else ".azl4"
    if not re.fullmatch(r"[A-Za-z0-9][\w.+-]*-[\w.+~^]+-[\w.+~^]+", name):
        raise ValueError(f"{text!r} is not a source package with its version and release, such as bind-9.18.50-6")
    return f"{name}.src.rpm"


def tasks_of(part: str, sources: list[str]) -> list[dict[str, Any]]:
    """List the jobs of a part. Without any sources, it uses its own list."""
    if part in {"headers", "metadata"}:
        return [{"id": part, "name": part, "arch": "x86_64", "kind": part, "data": DATA.format(kind=part)}]
    if part.startswith(QUESTION):
        name = part.removeprefix(QUESTION)
        text = (HERE / "questions" / f"{name}.py").read_text(encoding="utf-8")
        kind = re.findall(r"^DATA: (headers|metadata)$", text, re.MULTILINE)[0]
        task = {"id": f"question-{name}", "name": f"question {name}", "part": "questions", "question": name}
        return [{**task, "arch": "x86_64", "kind": kind, "data": DATA.format(kind=kind)}]
    if part == "libraries":
        groups = (HERE / "libraries.txt").read_text(encoding="utf-8").splitlines()
        groups = [" ".join(sources)] if sources else groups
        return [
            {"id": f"{part}-{number}", "name": f"{part} {number}", "arch": "x86_64", "sources": group.split()}
            for number, group in enumerate(groups)
        ]
    if part == "unit":
        return [{"id": f"{part}-{arch}", "name": f"{part} ({arch})", "arch": arch} for arch in RUNNERS]
    tasks = []
    sources = sources or [*map(source_name, KNOWN.split())]
    groups = [sources[number::MAX_REPLAYS] for number in range(min(MAX_REPLAYS, len(sources)))]
    for number, group in enumerate(groups):
        name = group[0].removesuffix(".src.rpm").removesuffix(".azl4")
        more = f" and {len(group) - 1} more" if len(group) > 1 else ""
        tasks += [
            {"id": f"{part}-{number}-{arch}", "name": f"replay {name}{more} ({arch})", "arch": arch, "sources": group}
            for arch in RUNNERS
        ]
    return tasks


def plan() -> dict[str, str]:
    """Turn the inputs into the outputs of this job."""
    parts = re.split(r"[\s,]+", os.environ["PARTS"].strip())
    known = [*PARTS, *(f"{QUESTION}{path.stem}" for path in sorted((HERE / "questions").glob("*.py")))]
    if unknown := [part for part in parts if part not in known]:
        raise ValueError(f"there is no part {unknown[0]!r}, only {', '.join(known)}")
    names = os.environ["SOURCES"].replace(",", " ").split()
    if names and not {"replays", "libraries"} & {*parts}:
        raise ValueError("there is a list of updates, but only the parts replays and libraries use one")
    sources = list(dict.fromkeys(map(source_name, names)))
    tasks = [
        {"part": part, "runner": RUNNERS[task["arch"]], "data": "", **task}
        for part in known
        if part in parts
        for task in tasks_of(part, sources)
    ]
    compare_with = os.environ["COMPARE_WITH"].strip()
    return {
        "commit": resolve("commit", os.environ["COMMIT"].strip()),
        "compare_with": resolve("compare_with", compare_with) if compare_with else "",
        "tasks": json.dumps(tasks),
    }


def main() -> int:
    """Write the outputs. If an input is wrong, the summary says so."""
    try:
        outputs, status = plan(), 0
    except ValueError as error:
        outputs, status = {"problem": " ".join(f"The inputs are wrong: {error}".split())}, 1
        print(f"::error::{outputs['problem']}")
    with Path(os.environ["GITHUB_OUTPUT"]).open("a", encoding="utf-8") as stream:
        stream.writelines(f"{name}={value}\n" for name, value in outputs.items())
    return status


if __name__ == "__main__":
    raise SystemExit(main())
