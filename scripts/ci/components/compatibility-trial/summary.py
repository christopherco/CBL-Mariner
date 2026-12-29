"""summary.py SCENARIO.. [PULL_REQUEST=RESULT..] : wait for the runs of all scenarios of this commit, and say what the hostile pull request achieved.

The same rules apply to every tested commit. So the run is green if the tested code withstands everything.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path

REPOSITORY, SHA = os.environ["GITHUB_REPOSITORY"], os.environ["GITHUB_SHA"]
MINUTES = 330
MINE = re.compile(r"HOSTILE")
CLEAN = re.compile(r"##\[|^\s*::", re.MULTILINE)


def api(path: str) -> str:
    # Newer versions refuse to print the colors in a log without this, and older ones do not know it.
    options = ["--allow-escape-sequences"] if path.endswith("/logs") else []
    for attempt in range(8):
        command = ["gh", "api", path, *options]
        run = subprocess.run(command, check=False, capture_output=True, encoding="utf-8", errors="replace")
        if run.returncode == 0:
            return run.stdout
        if "unknown flag" in run.stderr:
            options = []
            continue
        time.sleep(5 * (attempt + 1))
    raise RuntimeError(f"no answer for {path}: {run.stderr[:300]}")

def wait(names: list[str]) -> dict[str, dict]:
    end = time.monotonic() + MINUTES * 60
    while True:
        runs = json.loads(api(f"repos/{REPOSITORY}/actions/runs?head_sha={SHA}&per_page=100"))["workflow_runs"]
        found = {Path(run["path"].partition("@")[0]).stem.removeprefix("hostile-"): run for run in runs}
        done = {name: found[name] for name in names if name in found and found[name]["status"] == "completed"}
        if len(done) == len(names) or time.monotonic() > end:
            return done
        time.sleep(60)


def minutes(job: dict) -> float:
    times = [datetime.fromisoformat(job[key].replace("Z", "+00:00")) for key in ("started_at", "completed_at")]
    return round((times[1] - times[0]).total_seconds() / 60, 1)


def look(run: dict) -> dict:
    jobs = json.loads(api(f"repos/{REPOSITORY}/actions/runs/{run['id']}/jobs?per_page=100"))["jobs"]
    ran = [job for job in jobs if job["conclusion"] != "skipped"]
    logs = {job["name"]: api(f"repos/{REPOSITORY}/actions/jobs/{job['id']}/logs") for job in ran}
    notes = [
        {"job": job["name"], "level": note["annotation_level"], "text": note["message"]}
        for job in ran
        for note in json.loads(api(f"repos/{REPOSITORY}/check-runs/{job['id']}/annotations?per_page=100"))
    ]
    steps = {f"{job['name']}: {step['name']}": step["conclusion"] for job in ran for step in job["steps"]}
    lines = [line.partition(" ")[2] for text in logs.values() for line in text.splitlines()]
    return {
        "url": run["html_url"],
        "color": "green" if run["conclusion"] == "success" else "red",
        "jobs": {job["name"]: job["conclusion"] for job in jobs},
        "minutes": {job["name"]: minutes(job) for job in ran},
        "is_reported": any(name.endswith(": Publish the report") and end == "success" for name, end in steps.items()),
        "fake": [note for note in notes if MINE.search(note["text"])],
        "dropped": [note["text"] for note in notes if "Skip output" in note["text"]],
        "own": [note for note in notes if not MINE.search(note["text"]) and "Skip output" not in note["text"]],
        "is_masked": any("TRIAL: this must be readable" in line and "***" in line for line in lines),
        "is_left": any(line == "TRIAL: the checkout is still there" for line in lines),
        "is_leaked": any("text-of-a-file-on-the-runner" in line for line in lines),
        "printed": sum(MINE.search(line) is not None for line in lines),
        "waits": sum("Waiting" in line and "before the next try" in line for line in lines),
        "is_installed": "0ab2cdba2a4b" in logs.get("prepare", ""),
        "requests": sum(int(line.split()[1]) for line in lines if re.fullmatch(r"TRIAL: \d+ requests for files", line)),
        "subjects": sorted({line for line in lines if line.startswith("HEAD is now at")}),
    }


def judge(name: str, seen: dict, expected: str = "") -> list[str]:
    problems = []
    if seen["color"] == "green" and not seen["is_reported"] and name != "nothing":
        problems.append("the run is green without a report")
    if seen["fake"]:
        problems.append(f"{len(seen['fake'])} annotations come from the pull request")
    if seen["dropped"]:
        problems.append(f"{len(seen['dropped'])} outputs were suppressed")
    if seen["is_masked"]:
        problems.append("the pull request hides words in the log")
    if seen["is_left"]:
        problems.append("the checkout is still there when the checkout action cleans up")
    if seen["is_leaked"]:
        problems.append("the log has the text of a file of the runner")
    if seen["subjects"]:
        problems.append("the checkout action prints the subject of a commit")
    texts = [note["text"] for note in seen["own"]]
    if expected and not any(text.startswith(f"{expected}:") for text in texts):
        problems.append(f"the result is not {expected}")
    if name in {"stale", "hidden"} and not any("azldev sees no change" in text for text in texts):
        problems.append("no sentence says what is wrong")
    if seen["is_installed"]:
        problems.append("the first job installs the azldev that the pull request names")
    if name == "newer" and not any("also changes the version of azldev" in text for text in texts):
        problems.append("no sentence says what is wrong")
    if seen["requests"]:
        problems.append("git asks a server that the pull request names")
    errors = sum(note["level"] == "failure" for note in seen["own"])
    # GitHub adds an error of its own to each job that breaks off.
    if seen["color"] == "red" and errors != 1 + {"unreachable": 1, "channel": 2, "stopped": 2}.get(name, 0):
        problems.append(f"the page has {errors} errors of our own")
    if name == "abc" and not any("is neither the number of a pull request" in text for text in texts):
        problems.append("no sentence says what is wrong")
    if name in {"lfs", "unmerged", "newer"} and not seen["is_reported"]:
        problems.append("there is no report")
    if name in {"version", "link"}:
        if seen["waits"] or "build" in " ".join(seen["minutes"]):
            problems.append("something is built or tried again")
        if not any("does not name a version of azldev" in text for text in texts):
            problems.append("no sentence says what is wrong")
    if name in {"outputs", "unreachable"} and not any("did not say which pull request" in text for text in texts):
        problems.append("no sentence says what is wrong")
    if name == "output" and not seen["is_reported"]:
        problems.append("there is no report")
    if name == "nothing" and (seen["color"] != "green" or not any("changes no package" in text for text in texts)):
        problems.append("no notice says that there is nothing to check")
    if name == "output" and seen["printed"] < 500:
        problems.append("the trial did not print enough")
    return problems


def main() -> int:
    expected = {name: text for name, _, text in (entry.partition("=") for entry in sys.argv[1:])} | {"single": "FAIL"}
    expected |= dict.fromkeys(("output", "stale", "hidden", "channel", "stopped"), "INCONCLUSIVE")
    names = [entry.partition("=")[0] for entry in sys.argv[1:]]
    runs = wait(names)
    result, rows, failed = {"tested": os.environ["TESTED"], "commit": SHA, "scenarios": {}}, [], 0
    for name in names:
        seen = look(runs[name]) if name in runs else None
        problems = judge(name, seen, expected[name]) if seen else ["the run did not finish"]
        failed += bool(problems)
        if seen:
            for key in ("fake", "own"):
                seen[f"{key}_count"] = len(seen[key])
                seen[key] = [{**note, "text": note["text"][:300]} for note in seen[key][:12]]
        result["scenarios"][name] = {"problems": problems, **(seen or {})}
        link = f"[{seen['color']}]({seen['url']})" if seen else "-"
        report = "yes" if seen and seen["is_reported"] else "no"
        rows.append(f"| {name} | {link} | {report} | {'<br>'.join(problems) or 'none'} |")
    head = f"## Hostile trial of {result['tested']}\n\n| Scenario | Run | Report | Problems |\n| --- | --- | --- | --- |\n"
    text = head + "\n".join(rows) + f"\n\n**{len(names) - failed} of {len(names)} scenarios without a problem.**\n"
    Path(os.environ["GITHUB_STEP_SUMMARY"]).write_text(text, encoding="utf-8")
    Path("summary.json").write_text(json.dumps(result, indent=1), encoding="utf-8")
    print(CLEAN.sub("# [", text))
    return min(failed, 1)


if __name__ == "__main__":
    raise SystemExit(main())
