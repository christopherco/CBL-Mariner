# Copyright (c) Microsoft Corporation.
# Licensed under the MIT License.
"""Check the inputs of a run, and split its parts into jobs."""

from __future__ import annotations

import json
import os
import re
import subprocess
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
QUESTIONS = HERE / "image" / "questions"
PARTS = ("replays", "headers", "unit", "metadata", "libraries")
RUNNERS = {"x86_64": "ubuntu-24.04", "aarch64": "ubuntu-24.04-arm"}
# The usual replays, with the results that they must have. They belong to the rules in ../compatibility on the same
# branch, so a commit that changes a rule on purpose also changes them.
EXPECTED = {
    "bind-9.18.50-6": "FAIL",  # bind-dyndb-ldap still needs the old libraries.
    "tree-sitter-0.26.7-3": "FAIL",  # The same applies to emacs,
    "varnish-7.7.3-6": "FAIL",  # and to varnish-modules.
    "wget2-2.3.0-7": "FAIL",  # A public library has a new name, but no package needs the old one.
    "python-alembic-1.20.0-2": "REVIEW",  # It conflicts with a package that it worked together with before.
    "cups-2.4.21-8": "REVIEW",  # Types changed that programs use.
    "libkcapi-1.5.1-1": "REVIEW",  # A function returns another type, but only in an old version of its symbol.
    "containernetworking-plugins-1.10.0-2": "REVIEW",  # It is compared with the package from cloud-native.
    "lcms2-2.16-10": "PASS",  # It only has another patch.
    "glibc-2.42-19": "PASS",  # It has a library without debug information, but only for cross compilers.
}
# With more updates than this, some share a job.
MAX_REPLAYS = 60
# The artifacts with the collected data. Increase the number if the data gets another form.
DATA = {"headers": "compat-data-headers-v2", "metadata": "compat-data-metadata-v1"}
# How the parts name a script in image/questions/, such as question:links.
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
        return [{"id": part, "name": part, "arch": "x86_64", "kind": part, "data": DATA[part]}]
    if part.startswith(QUESTION):
        name = part.removeprefix(QUESTION)
        text = (QUESTIONS / f"{name}.py").read_text(encoding="utf-8")
        kind = re.findall(r"^DATA: (headers|metadata)$", text, re.MULTILINE)[0]
        task = {"id": f"question-{name}", "name": f"question {name}", "part": "questions", "question": name}
        return [{**task, "arch": "x86_64", "kind": kind, "data": DATA[kind]}]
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
    expected = {} if sources else {source_name(name): result for name, result in EXPECTED.items()}
    sources = sources or [*expected]
    groups = [sources[number::MAX_REPLAYS] for number in range(min(MAX_REPLAYS, len(sources)))]
    for number, group in enumerate(groups):
        name = group[0].removesuffix(".src.rpm").removesuffix(".azl4")
        more = f" and {len(group) - 1} more" if len(group) > 1 else ""
        tasks += [
            {"id": f"{part}-{number}-{arch}", "name": f"replay {name}{more} ({arch})", "arch": arch, "sources": group}
            | {"expected": {source: expected[source] for source in group if source in expected}}
            for arch in RUNNERS
        ]
    return tasks


def plan() -> dict[str, str]:
    """Turn the inputs into the outputs of this job."""
    parts = re.split(r"[\s,]+", os.environ["PARTS"].strip())
    known = [*PARTS, *(f"{QUESTION}{path.stem}" for path in sorted(QUESTIONS.glob("*.py")))]
    if unknown := [part for part in parts if part not in known]:
        raise ValueError(f"there is no part {unknown[0]!r}, only {', '.join(known)}")
    names = os.environ["SOURCES"].replace(",", " ").split()
    if names and not {"replays", "libraries"} & {*parts}:
        raise ValueError("there is a list of updates, but only the parts replays and libraries use one")
    sources = list(dict.fromkeys(map(source_name, names)))
    tasks = [
        {"part": part, "runner": RUNNERS[task["arch"]], "data": "", "keep": False, **task}
        for part in known
        if part in parts
        for task in tasks_of(part, sources)
    ]
    # Several jobs can need the same data, but a run can only have one artifact with a name.
    for task in {task["data"]: task for task in reversed(tasks) if task["data"]}.values():
        task["keep"] = True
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
