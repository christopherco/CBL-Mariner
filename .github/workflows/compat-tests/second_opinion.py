# Copyright (c) Microsoft Corporation.
# Licensed under the MIT License.
# ruff: noqa: INP001 - This is started directly and not part of a package.
"""Compare published updates on x86_64, and look at their libraries with plain abidiff as a second opinion.

second_opinion.py SOURCE_RPM..

This runs in the image, with the code to test in /code. The metadata of the repositories is only
downloaded once, to /shared. Each update runs in a process of its own and leaves its results in
/output/SOURCE_RPM. The file row.json, which the summary needs, only exists if the comparison finished.
"""

from __future__ import annotations

import json
import re
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

sys.path.insert(0, "/code")

import compare  # pyright: ignore[reportMissingImports] - It is in the image.
import inputs  # pyright: ignore[reportMissingImports] - The same applies to these.
import libraries  # pyright: ignore[reportMissingImports]
import replay  # pyright: ignore[reportMissingImports]
import repositories  # pyright: ignore[reportMissingImports]
import verdict  # pyright: ignore[reportMissingImports]

ARCH = "x86_64"
SHARED, OUTPUT = Path("/shared"), Path("/output")
LIMIT = 40 * 60
LIMIT_OF_UPDATE = 150 * 60
REMOVED = re.compile(r"^  \[D\] '(.*?)'", re.MULTILINE)
MAX_REPORT = 300_000
ERROR, INCOMPATIBLE = 3, 8
fetch = repositories._fetch  # noqa: SLF001 - There is no other place to keep files between processes.


def _known(url: str) -> Path:
    """Return where a file of a repository is kept."""
    return SHARED / url.removeprefix(f"{repositories.SERVER}/")


def share(files: list[tuple[str, Path, int]]) -> str:
    """Download files, but take the metadata of a repository from another process if that has it."""
    missing = []
    for url, path, size in files:
        if "/repodata/" in url and _known(url).is_file():
            path.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy(_known(url), path)
        else:
            missing.append((url, path, size))
    return fetch(missing) if missing else ""


def keep(files: list[tuple[str, Path, int]]) -> str:
    """Download files, and keep them for other processes."""
    problem = fetch(files)
    for url, path, _ in files:
        if path.is_file():
            _known(url).parent.mkdir(parents=True, exist_ok=True)
            shutil.copy(path, _known(url))
    return problem


def share_metadata() -> None:
    """Download the metadata of all repositories."""
    repositories._fetch = keep  # noqa: SLF001 - See above.
    with tempfile.TemporaryDirectory() as cache:
        for name in repositories.REPOSITORIES:
            repositories.load(name, f"{name}/{ARCH}", Path(cache), None, files=True)
        for name in inputs.COMPLETE:
            for path in (f"{name}/srpms", f"{name}/debuginfo/{ARCH}"):
                repositories.load(name, path, Path(cache), None, files=False)


def describe(library: Any, side: Any, target: Path) -> str:  # noqa: ANN401 - These are classes of the tested code.
    """Describe a library without the versions that programs get by default. Return what went wrong."""
    debug = libraries._debug_directory(library, side)  # noqa: SLF001 - It has to be the same as in the check.
    command = ["abidw", "--debug-info-dir", debug, str(library.file)]
    options: dict[str, Any] = {"text": True, "errors": "replace", "timeout": LIMIT}
    with (
        tempfile.TemporaryFile("w+", encoding="utf-8", errors="replace") as raw,
        target.open("w", encoding="utf-8") as out,
    ):
        done = subprocess.run(command, check=False, stdout=raw, stderr=subprocess.PIPE, **options)
        if done.returncode:
            return f"abidw: exit code {done.returncode} {done.stderr[-300:]}"
        raw.seek(0)
        for line in raw:
            out.write(libraries.VERSIONED_NAME.sub(r"\1", libraries.VERSIONED_ENTRY.sub(r"\1", line)))
    return ""


def plain(old: tuple[Any, Any], new: tuple[Any, Any], scratch: Path) -> dict[str, Any]:
    """Compare a library with abidiff, without any filters."""
    files = [scratch / f"{number}.abi" for number in (1, 2)]
    try:
        if problem := describe(*old, files[0]) or describe(*new, files[1]):
            return {"problem": problem}
        command = ["abidiff", "--no-default-suppression", *map(str, files)]
        done = subprocess.run(command, check=False, capture_output=True, text=True, errors="replace", timeout=LIMIT)
    except subprocess.TimeoutExpired:
        return {"problem": "it took too long"}
    finally:
        for file in files:
            file.unlink(missing_ok=True)
    is_broken = done.returncode < 0 or done.returncode & ERROR
    return {
        "status": done.returncode,
        "problem": f"abidiff: exit code {done.returncode} {done.stderr[-300:]}" if is_broken else "",
        "removed": REMOVED.findall(done.stdout),
        "report": done.stdout[:MAX_REPORT],
    }


def second_opinion(data: Any) -> list[dict[str, Any]]:  # noqa: ANN401 - It is a class of the tested code.
    """Compare all public libraries."""
    published, build = data.pair("after")
    rows = []
    with tempfile.TemporaryDirectory(dir=data.work) as scratch:
        for library in libraries.public_libraries(published, compare.Surroundings(data.solver, "after")):
            row: dict[str, Any] = {"library": library.name, "package": library.package}
            successor = libraries.successor(library, build)
            if successor is None:
                row["gone"] = True
            elif library.elf.symbols:
                row |= plain((library, published), (successor, build), Path(scratch))
            rows.append(row)
    return rows


def summarize(result: dict[str, Any], rows: list[dict[str, Any]]) -> dict[str, Any]:
    """Say what the comparison found, and where only abidiff sees a difference in the libraries.

    Nothing gets installed here, so the result leaves that out.
    """
    checks = {
        name: verdict._check(raw)  # noqa: SLF001 - It reads the form that this commit writes.
        for name, raw in result["checks"].items()
        if name != "transactions"
    }
    check = checks["libraries"]
    reached = {part.result for part in checks.values()}
    findings = [*check.findings, *check.existing]
    known = {finding.subject for finding in findings} | {item for finding in findings for item, _ in finding.items}
    unseen = [
        f"{row['library']}: abidiff {row['status']}, {len(row['removed'])} removed"
        for row in rows
        if (row.get("status", 0) & INCOMPATIBLE or row.get("removed")) and row["library"] not in known
    ]
    problems = [f"plain abidiff for {row['library']}: {row['problem']}" for row in rows if row.get("problem")]
    return {
        "result": next((name for name in verdict.RESULTS if name in reached), "PASS"),
        "libraries": check.result,
        "failures": [f.title for part in checks.values() for f in part.findings if f.rule.level == "fail"],
        "unfinished": [f"{name}: {text}" for name, part in checks.items() for text in part.unfinished] + problems,
        "unseen": unseen,
    }


def examine(source: str) -> None:
    """Compare one update."""
    repositories._fetch = share  # noqa: SLF001 - See above.
    output = OUTPUT / source
    with tempfile.TemporaryDirectory() as directory:
        work = Path(directory)
        sys.argv = ["replay.py", "--arch", ARCH, "--output", str(work), source]
        replay.main()
        collected = []
        collect = inputs.collect

        def remember(*arguments: Any) -> Any:  # noqa: ANN401 - It passes them on.
            collected.append(collect(*arguments))
            return collected[-1]

        inputs.collect = remember
        (work / "work").mkdir()
        sys.argv = ["compare.py", "--arch", ARCH, "--plan", str(work / "plan.json"), "--builds", str(work / "builds")]
        sys.argv += ["--work", str(work / "work"), "--output", str(output / "result.json")]
        compare.main()

        def save(rows: list[dict[str, Any]], problems: list[str]) -> None:
            row = summarize(json.loads((output / "result.json").read_text(encoding="utf-8")), rows)
            row["unfinished"] += problems
            (output / "row.json").write_text(json.dumps(row), encoding="utf-8")

        # The second opinion can break off, but what the check says is known by now.
        save([], ["plain abidiff did not finish"])
        start = time.monotonic()
        rows = second_opinion(collected[0])
        print(f"second opinion: {time.monotonic() - start:.0f} seconds", flush=True)
        (output / "abidiff.json").write_text(json.dumps(rows, indent=1), encoding="utf-8")
        save(rows, [])


def main() -> int:
    """Compare all updates one after the other."""
    if sys.argv[1] == "--one":
        examine(sys.argv[2])
        return 0
    share_metadata()
    for source in sys.argv[1:]:
        start = time.monotonic()
        (OUTPUT / source).mkdir()
        command = [sys.executable, __file__, "--one", source]
        with (OUTPUT / source / "log.txt").open("w") as log:
            try:
                status: int | str = subprocess.run(
                    command, check=False, stdout=log, stderr=subprocess.STDOUT, timeout=LIMIT_OF_UPDATE
                ).returncode
            except subprocess.TimeoutExpired:
                status = "it took too long"
        print(f"{source}: {status}, {time.monotonic() - start:.0f} seconds", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
