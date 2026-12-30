# Copyright (c) Microsoft Corporation.
# Licensed under the MIT License.
"""Write one short summary of a run, from the files that its jobs left in results/.

What the plan has but no job reported did not finish. The complete reports of the replays go to reports/.
"""

from __future__ import annotations

import json
import os
import re
import sys
import traceback
from collections import Counter
from pathlib import Path
from typing import Any

sys.path.insert(0, "code/scripts/ci/components/compatibility")

RESULTS, REPORTS = Path("results"), Path("reports")
ARCHITECTURES = ("x86_64", "aarch64")
# The summary has to stay below 100 KB, so its lists get shorter until it does.
MAX_SIZE = 95_000
LIMITS = (40, 15, 6, 3, 1, 0)
MAX_TEXT = 300
INCOMPLETE = "INCONCLUSIVE"
# The first one that a check has counts.
RESULT_ORDER = ("FAIL", INCOMPLETE, "REVIEW", "PASS")
# What no other run could check either, because the published packages lack it. Everything else did not finish.
MISSING = re.compile(r"^(?:libraries: )?There is no debug information for ")


def read(path: Path) -> dict[str, Any]:
    """Read a JSON file. Without a usable one, there is nothing in it."""
    try:
        content = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return content if isinstance(content, dict) else {}


def minutes(seconds: float) -> float:
    """Convert seconds."""
    return round(seconds / 60, 1)


def decide(source: str, architectures: tuple[str, ...]) -> dict[str, Any]:
    """Let the tested code decide about a replay, as it does for a pull request, and write its report."""
    import report  # noqa: PLC0415  # pyright: ignore[reportMissingImports] - It is in the tested code.
    import verdict  # noqa: PLC0415  # pyright: ignore[reportMissingImports] - The same applies here.

    directory = RESULTS / "replays" / source
    plans = [plan for arch in architectures if (plan := read(directory / f"comparison-{arch}" / "plan.json"))]
    pull = {"repository": "microsoft/azurelinux", "number": 0, "title": f"Replay of {source}", "state": "merged"}
    plan: dict[str, Any] = {**pull, "components": {source.rsplit("-", 2)[0]: "changed"}}
    plan |= {"as_of": min(plan["as_of"] for plan in plans)} if plans else {}
    # Some packages only exist for one of them.
    verdict.ARCHITECTURES = report.ARCHITECTURES = architectures
    result = verdict.decide(plan, directory)
    REPORTS.mkdir(exist_ok=True)
    name = source.removesuffix(".src.rpm")
    (REPORTS / f"{name}.json").write_text(json.dumps(result, indent=1), encoding="utf-8")
    if plans:
        text = report.write(result, run_url(), run_url(), "elsewhere, but not for a replay")
        (REPORTS / f"{name}.md").write_text(text, encoding="utf-8")
    return result


def unchecked(result: dict[str, Any]) -> list[tuple[str, str, str]]:
    """List what the checks of a replay could not do, with the check and the architecture."""
    return [
        (check, arch, text)
        for check, rows in result["checks"].items()
        for arch, row in rows.items()
        for text in row["unfinished"]
    ]


def result_of(result: dict[str, Any], arch: str) -> str:
    """Return the result of a replay on one architecture."""
    reached = {rows[arch]["result"] for rows in result["checks"].values() if arch in rows}
    return next((name for name in RESULT_ORDER if name in reached), INCOMPLETE)


def summarize_replay(source: str) -> dict[str, Any]:
    """Say what came out of a replay, and what did not finish."""
    statuses = {
        arch: read(RESULTS / "replays" / source / f"comparison-{arch}" / "status.json") for arch in ARCHITECTURES
    }
    absent = [arch for arch, status in statuses.items() if status.get("absent")]
    present = tuple(arch for arch in ARCHITECTURES if arch not in absent)
    unfinished: dict[str, list[str]] = {}
    missing: dict[str, list[str]] = {}
    for arch in present:
        if problem := statuses[arch].get("problem") if statuses[arch] else "its job did not finish":
            unfinished.setdefault(f"The replay stopped early: {problem}"[:MAX_TEXT], []).append(arch)
    entry: dict[str, Any] = {"result": INCOMPLETE, "reason": "", "findings": []}
    if not present:
        unfinished["Such a source package is not published."] = absent
    else:
        try:
            result = decide(source, present)
        except Exception as error:  # noqa: BLE001 - The other replays still have to get into the summary.
            traceback.print_exc()
            unfinished[f"The tested code cannot read the results: {error!r}"[:MAX_TEXT]] = [*present]
        else:
            entry |= {"result": result["result"], "reason": result["reason"]}
            entry["by_architecture"] = {arch: result_of(result, arch) for arch in present}
            entry["findings"] = [
                {key: finding[key] for key in ("level", "check", "kind", "title", "package", "architectures")}
                | {"items": len(finding["items"])}
                for finding in result["findings"]
            ]
            entry |= {name: len(result[name]) for name in ("existing", "listed")}
            for check, arch, text in unchecked(result):
                texts = missing if MISSING.search(text) else unfinished
                texts.setdefault(f"{check}: {text}"[:MAX_TEXT], []).append(arch)
    if unfinished and entry["result"] in {"PASS", "REVIEW"}:
        entry["result"] = INCOMPLETE
    for name, texts in (("unfinished", unfinished), ("cannot_be_checked", missing)):
        entry[name] = [f"{' and '.join(dict.fromkeys(names))}: {text}" for text, names in texts.items()]
    entry["complete"] = not unfinished
    entry["not_published_for"] = absent if present else []
    entry["minutes"] = {arch: minutes(status["seconds"]) for arch, status in statuses.items() if "seconds" in status}
    return entry


def mismatch(entry: dict[str, Any], expected: str) -> str:
    """Say where a replay has another result than expected, if so.

    Each architecture has to have the right one, and so does the report that combines them.
    """
    found = entry.get("by_architecture", {})
    results = {arch: found.get(arch, "not published" if found else entry["result"]) for arch in ARCHITECTURES}
    wrong: dict[str, list[str]] = {}
    for arch, result in results.items():
        if result != expected:
            wrong.setdefault(result, []).append(arch)
    texts = [f"{result} on {' and '.join(names)}" for result, names in wrong.items()]
    if not texts and entry["result"] != expected:
        texts = [f"{entry['result']} in the combined report"]
    return " and ".join(texts)


def summarize_replays(tasks: list[dict[str, Any]]) -> dict[str, Any]:
    """Summarize all replays."""
    sources = dict.fromkeys(source for task in tasks for source in task["sources"])
    expected = {source: result for task in tasks for source, result in task.get("expected", {}).items()}
    replays = {}
    for source in sources:
        entry = summarize_replay(source)
        entry["expected"] = expected.get(source)
        entry["unexpected"] = mismatch(entry, expected[source]) if source in expected else ""
        replays[source.removesuffix(".src.rpm")] = entry
    return {
        "complete": all(entry["complete"] for entry in replays.values()),
        "unexpected": [
            f"{name} is {entry['unexpected']} instead of {entry['expected']}"
            for name, entry in replays.items()
            if entry["unexpected"]
        ],
        "results": dict(Counter(entry["result"] for entry in replays.values())),
        "replays": replays,
    }


def summarize_unit(tasks: list[dict[str, Any]]) -> dict[str, Any]:
    """Summarize the unit tests. Without a test that passed, they did not run."""
    result: dict[str, Any] = {"complete": True}
    for task in tasks:
        found = read(RESULTS / "tasks" / f"{task['id']}.json")
        sides = {side: found.get(side, {"failures": ["the job did not finish"]}) for side in ("image", "ubuntu")}
        result[task["arch"]] = sides
        if any(side.get("exit_code") != 0 or not side.get("passed") for side in sides.values()):
            result["complete"] = False
    return result


def describe(difference: dict[str, Any], side: str) -> dict[str, Any]:
    """Count the kinds of findings that only one commit has, with a few examples."""
    entries = difference[side]
    examples = [f"{level} {kind} {item}: {detail}"[:MAX_TEXT] for level, kind, item, detail in entries[:3]]
    return {"kinds": dict(Counter(kind for _, kind, _, _ in entries)), "examples": examples}


def summarize_data(tasks: list[dict[str, Any]]) -> dict[str, Any]:
    """Summarize a check that ran on all published updates: only what differs between the two commits."""
    found = read(RESULTS / "tasks" / f"{tasks[0]['id']}.json")
    if not found:
        return {"complete": False, "problems": ["The job did not finish."]}
    problems = found["problems"] + ([] if found.get("updates") else ["No update was examined."])
    result = {"complete": not problems, "problems": problems}
    result |= {key: found[key] for key in ("updates", "with_findings") if key in found}
    if "differences" in found:
        result["packages_that_differ"] = len(found["differences"])
        result["differences"] = [
            {key: entry[key] for key in ("component", "from", "to", "package")}
            | {side: describe(entry, side) for side in ("added", "lost") if entry[side]}
            for entry in found["differences"]
        ]
    return result


def summarize_questions(tasks: list[dict[str, Any]]) -> dict[str, Any]:
    """Pass on what the scripts say."""
    answers = {}
    for task in tasks:
        found = read(RESULTS / "tasks" / f"{task['id']}.json") or {"problems": ["The job did not finish."]}
        problems = found["problems"] + ([] if found.get("numbers") else ["There is no answer."])
        keys = ("numbers", "number_of_hits", "hits")
        answers[task["question"]] = {"complete": not problems, "problems": problems}
        answers[task["question"]] |= {key: found[key] for key in keys if key in found}
    return {"complete": all(answer["complete"] for answer in answers.values()), "answers": answers}


def summarize_libraries(tasks: list[dict[str, Any]]) -> dict[str, Any]:
    """Summarize the comparison of many updates without the installation, and what only plain abidiff says."""
    problems, missing, results, libraries = [], [], {}, Counter()
    unseen, failed = {}, {}
    sources = [source for task in tasks for source in task["sources"]]
    for task in tasks:
        # A job can break off after it has written the results of its last update.
        problems += read(RESULTS / "tasks" / f"{task['id']}.json").get("problems", ["a job did not finish"])
    for source in sources:
        name = source.removesuffix(".src.rpm")
        row = read(RESULTS / "libraries" / source / "row.json")
        if not row:
            problems.append(f"{name}: it did not finish")
            results[name] = "NO RESULT"
            continue
        results[name] = row["result"]
        libraries[row["libraries"]] += 1
        for text in row["unfinished"]:
            (missing if MISSING.search(text) else problems).append(f"{name}: {text}"[:MAX_TEXT])
        if row["failures"]:
            failed[name] = row["failures"]
        if row["unseen"]:
            unseen[name] = row["unseen"]
    return {
        "complete": not problems,
        "updates": len(sources),
        "results": dict(Counter(results.values())),
        "results_of_the_library_check": dict(libraries),
        "problems": problems,
        "cannot_be_checked": missing,
        "failures": failed,
        "only_abidiff_complains": unseen,
        "by_update": results,
    }


SUMMARIES = {
    "replays": summarize_replays,
    "headers": summarize_data,
    "unit": summarize_unit,
    "metadata": summarize_data,
    "libraries": summarize_libraries,
    "questions": summarize_questions,
}


def shorten(content: Any, limit: int) -> Any:  # noqa: ANN401 - This goes through any JSON.
    """Cut long lists, and say how much is missing."""
    if isinstance(content, dict):
        return {key: shorten(value, limit) for key, value in content.items()}
    if isinstance(content, list):
        more = len(content) - limit
        return [shorten(value, limit) for value in content[:limit]] + ([f"and {more} more"] if more > 0 else [])
    return content


def cell(text: str) -> str:
    """Put a text into a table."""
    return " ".join(text.split()).replace("|", "\\|").replace("<", "&lt;")


def bullets(entries: list[Any]) -> list[str]:
    """List some texts."""
    return [f"- {cell(str(entry))}" for entry in entries]


def page_of_replays(part: dict[str, Any]) -> list[str]:
    """Write the table of the replays."""
    lines = ["| Update | Result | Findings | Not checked | Minutes |", "|---|---|---|---|---|"]
    for name, entry in part["replays"].items():
        findings = [
            finding
            if isinstance(finding, str)
            else f"**{finding['level'].upper()}** {cell(finding['title'])}"
            + (f" ({finding['architectures'][0]} only)" if len(finding["architectures"]) == 1 else "")
            for finding in entry["findings"]
        ]
        absent = (
            [f"Not published for {' and '.join(entry['not_published_for'])}."] if entry["not_published_for"] else []
        )
        times = [f"{arch} {number}" for arch, number in entry["minutes"].items()]
        wrong = f"<br>**{entry['unexpected']} instead of {entry['expected']}**" if entry["unexpected"] else ""
        columns = [f"`{name}`", f"**{entry['result']}**{wrong}", "<br>".join(findings) or "none"]
        open_ends = [f"**did not finish**, {cell(text)}" for text in entry["unfinished"]]
        open_ends += map(cell, entry["cannot_be_checked"])
        columns += ["<br>".join(open_ends) or "-", "<br>".join(times + absent)]
        lines.append(f"| {' | '.join(columns)} |")
    return [*lines, "", "The artifact `reports` has a complete report for each of them."]


def page_of_data(part: dict[str, Any]) -> list[str]:
    """List what differs between two commits."""
    lines = bullets(part["problems"])
    if "updates" in part:
        lines.append(f"- {part['updates']} updates examined, {part['with_findings']} of them with findings")
    if "differences" not in part:
        return [*lines, "- Without a second commit, there is nothing to compare."]
    lines.append(f"- **{part['packages_that_differ']} packages differ between the two commits**")
    for entry in part["differences"]:
        if isinstance(entry, str):
            lines.append(f"- {entry}")
            continue
        lines.append(f"- `{entry['package']}`, {entry['component']} {entry['from']} to {entry['to']}:")
        for side in ("added", "lost"):
            if side in entry:
                kinds = ", ".join(f"{number} {kind}" for kind, number in entry[side]["kinds"].items())
                lines.append(f"  - {side}: {kinds}")
                lines += [f"    {line}" for line in bullets(entry[side]["examples"])]
    return lines


def page_of_unit(part: dict[str, Any]) -> list[str]:
    """List the results of the unit tests."""
    lines = []
    for arch in ARCHITECTURES:
        for side, where in (("image", "in the image"), ("ubuntu", "on Ubuntu without it")):
            row = part[arch][side]
            counts = [f"{number} {kind}" for kind, number in row.items() if kind not in {"exit_code", "failures"}]
            lines.append(f"- {arch}, {where}: {', '.join(counts) or 'no result'}")
            lines += [f"  {line}" for line in bullets(row["failures"])]
    return lines


def page_of_libraries(part: dict[str, Any]) -> list[str]:
    """List what came out for the libraries."""
    lines = [f"- {part['updates']} updates: {', '.join(f'{n} {name}' for name, n in part['results'].items())}"]
    lines += bullets(part["problems"])
    lines += [f"- Cannot be checked: {line[2:]}" for line in bullets(part["cannot_be_checked"])]
    for title, key in (("FAIL", "failures"), ("Only plain abidiff complains", "only_abidiff_complains")):
        lines += [f"- {title}: `{name}`: {cell(', '.join(texts))}" for name, texts in part[key].items()]
    return lines


def page_of_questions(part: dict[str, Any]) -> list[str]:
    """List the answers of the scripts."""
    lines = []
    for name, answer in part["answers"].items():
        lines += [f"### {name}{'' if answer['complete'] else ': NOT COMPLETE'}", "", *bullets(answer["problems"])]
        lines += [f"- {key}: **{number}**" for key, number in answer.get("numbers", {}).items()]
        lines += [
            f"- {cell(hit if isinstance(hit, str) else ', '.join(f'{key}: {value}' for key, value in hit.items()))}"
            for hit in answer.get("hits", [])
        ]
        lines.append("")
    return lines


PAGES = {
    "replays": page_of_replays,
    "headers": page_of_data,
    "unit": page_of_unit,
    "metadata": page_of_data,
    "libraries": page_of_libraries,
    "questions": page_of_questions,
}


def page(summary: dict[str, Any]) -> str:
    """Write the summary for the page of the run."""
    state = "everything finished" if summary["complete"] else "NOT COMPLETE"
    state += ", UNEXPECTED RESULTS" if summary["unexpected"] else ""
    lines = [f"# Compatibility tests: {state}", ""]
    if summary["problem"]:
        lines += [cell(summary["problem"]), ""]
    if summary["commit"]:
        other = f", compared with `{summary['compare_with']}`" if summary["compare_with"] else ""
        lines += [f"Commit `{summary['commit']}`{other}.", ""]
    for name, part in summary["parts"].items():
        state = "" if part["complete"] else ": NOT COMPLETE"
        lines += [f"## {name.capitalize()}{state}", "", *PAGES[name](part)]
        lines += ["", f"The longest job took {part['longest_job_minutes']} minutes.", ""]
    return "\n".join(lines) + "\n"


def run_url() -> str:
    """Return the address of this run."""
    return "{GITHUB_SERVER_URL}/{GITHUB_REPOSITORY}/actions/runs/{GITHUB_RUN_ID}".format(**os.environ)


def main() -> int:
    """Write the summary, and tell the workflow why the run is no success."""
    tasks = json.loads(os.environ["TASKS"] or "[]")
    problem = os.environ["PROBLEM"] or ("" if tasks else "There is no plan, so nothing ran.")
    parts = {}
    for name in dict.fromkeys(task["part"] for task in tasks):
        own = [task for task in tasks if task["part"] == name]
        parts[name] = SUMMARIES[name](own)
        times = [read(RESULTS / "tasks" / f"{task['id']}.json").get("seconds") for task in own]
        if None in times:
            parts[name]["complete"] = False
        parts[name]["longest_job_minutes"] = minutes(max((time for time in times if time), default=0))
    summary = {
        "run": run_url(),
        "commit": os.environ["COMMIT"],
        "compare_with": os.environ["COMPARE_WITH"],
        "complete": not problem and all(part["complete"] for part in parts.values()),
        "unexpected": [text for part in parts.values() for text in part.get("unexpected", [])],
        "problem": problem,
        "parts": parts,
    }
    attempts = (shorten(summary, limit) for limit in LIMITS)
    short = next((attempt for attempt in attempts if len(json.dumps(attempt, indent=1)) <= MAX_SIZE), None)
    if short is None:
        # Even without any list, there are too many replays.
        short = summary | {"parts": {name: {"complete": part["complete"]} for name, part in parts.items()}}
        short["unexpected"] = shorten(summary["unexpected"], LIMITS[0])
    text = json.dumps(short, indent=1)
    Path("summary.json").write_text(text, encoding="utf-8")
    print(text)
    Path(os.environ["GITHUB_STEP_SUMMARY"]).write_text(page(shorten(summary, LIMITS[0])), encoding="utf-8")
    names = [name for name, part in parts.items() if not part["complete"]]
    reasons = [problem] if problem else []
    reasons += [f"Not everything finished or passed: {', '.join(names)}. The summary says what."] if names else []
    reasons += [f"{'; '.join(summary['unexpected'])}."] if summary["unexpected"] else []
    if reasons:
        with Path(os.environ["GITHUB_OUTPUT"]).open("a", encoding="utf-8") as stream:
            stream.write(f"failure={' '.join(reasons)}\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
