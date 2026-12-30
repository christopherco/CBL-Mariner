# Copyright (c) Microsoft Corporation.
# Licensed under the MIT License.
"""Run one job of the tests on the host. The job is in the environment variable TASK.

run.py image    build the image of the code to test
run.py restore  get the published data that an earlier run collected
run.py collect  add what was published since then
run.py run      run the tests and write what came out to results/

This prints text from packages, so the workflow turns off commands for the runner first, with
../pull-request-tests/stop-commands.sh.

A job writes results/tasks/ID.json at the end. Without it, the summary says that the job did not finish.
"""

from __future__ import annotations

import gzip
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import time
from collections import Counter
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
RESULTS = Path("results")
DATA, ARCHIVE = Path("data"), Path("data.tar.zst")
COMPATIBILITY = "scripts/ci/components/compatibility"
CONTAINER = f"code/{COMPATIBILITY}/container.sh"
# What gets collected must not depend on the code to test, so this is the one next to these tests.
COLLECTOR = HERE.parent / "compatibility"
IMAGE = "localhost/compatibility"
# The job gets 350 minutes. The rest of them is for everything around the replays.
LIMIT = 320 * 60
# What the output has if the server with the packages is the problem. It is worth another try.
UNREACHABLE = re.compile(
    r"download failed|failed to download|librepo error|returned error: 5\d\d|curl: ", re.IGNORECASE
)
UNPUBLISHED = re.compile(r"is not published for")
PASSED = re.compile(r"^.*\b\d+ passed\b.*$", re.MULTILINE)
TESTS = re.compile(r"(\d+) (passed|failed|errors?|skipped|xfailed|xpassed|warnings?)\b")
MAX_DETAIL = 300
# Data that is older gets stored again, because GitHub deletes it after 90 days.
KEEP_DAYS = 30
MAX_HITS = 200


def run_logged(command: list[str], log: Path, limit: float) -> int | str:
    """Run something and write its output to a file. Return its exit code, or that it took too long."""
    log.parent.mkdir(parents=True, exist_ok=True)
    with log.open("ab") as stream:
        try:
            return subprocess.run(
                command, check=False, stdout=stream, stderr=subprocess.STDOUT, timeout=limit
            ).returncode
        except subprocess.TimeoutExpired:
            # The containers do not end with the command that started them.
            running = subprocess.run(["docker", "ps", "--quiet"], check=True, capture_output=True, encoding="utf-8")
            if containers := running.stdout.split():
                subprocess.run(["docker", "kill", *containers], check=False, stdout=subprocess.DEVNULL)
            return "timeout"


def is_plain(path: Path) -> bool:
    """Tell whether something is a file, and no link. That could lead from a container to a file of the host."""
    try:
        return stat.S_ISREG(path.lstat().st_mode)
    except FileNotFoundError:
        return False


def keep_plain_files(directory: Path) -> None:
    """Remove everything from the output of a container that is neither a file nor a directory."""
    for place, directories, files in os.walk(directory):
        for name in [*directories, *files]:
            path = Path(place) / name
            if path.is_symlink() or not (path.is_dir() or is_plain(path)):
                path.unlink()


def show(log: Path, lines: int = 60) -> None:
    """Print the end of a log."""
    print("\n".join(log.read_text(encoding="utf-8", errors="replace").splitlines()[-lines:]), flush=True)


def end_of(log: Path) -> str:
    """Return the last line of a log that says something."""
    lines = [line.strip() for line in log.read_text(encoding="utf-8", errors="replace").splitlines() if line.strip()]
    return lines[-1][:MAX_DETAIL] if lines else "no output"


def python(script: str, *arguments: str, volumes: dict[str, str], network: bool = False) -> list[str]:
    """Return the command that runs a script of these tests in the image, without any rights."""
    command = ["docker", "run", "--rm", "--cap-drop=ALL", "--security-opt=no-new-privileges"]
    command += ["--user", f"{os.getuid()}:{os.getgid()}", "--env", "HOME=/tmp"]
    # As in container.sh: a tool that needs too much memory must not take down the runner with all results.
    memory = os.sysconf("SC_PAGE_SIZE") * os.sysconf("SC_PHYS_PAGES") * 9 // 10
    command += ["--memory", str(memory), "--memory-swap", str(memory)]
    command += [] if network else ["--network=none"]
    for source, target in {str(HERE / "image"): "/tests:ro", **volumes}.items():
        command += ["--volume", f"{Path(source).resolve()}:{target}"]
    return [*command, IMAGE, "python3", f"/tests/{script}", *arguments]


def build_image() -> None:
    """Build the image of the code to test. It tries again on its own."""
    log = Path("build.log")
    if status := run_logged(["bash", CONTAINER, "build"], log, LIMIT):
        show(log)
        raise SystemExit(f"The image could not be built: {status}")


def replay(source: str, arch: str, limit: float) -> dict[str, Any]:
    """Replay one update, and keep its results where verdict.py looks for them."""
    target = RESULTS / "replays" / source / f"comparison-{arch}"
    target.mkdir(parents=True)
    work, log = Path("replay"), target / "replay.log"
    status = run_logged(["bash", CONTAINER, "replay", source, str(work)], log, limit)
    problem = "" if status == 0 else f"exit code {status}: {end_of(log)}" if status != "timeout" else "it took too long"
    texts = [problem]
    for name in ("plan.json", "result.json", "transactions.json"):
        if is_plain(work / name):
            shutil.copy(work / name, target / name)
            content = json.loads((target / name).read_text(encoding="utf-8"))
            for check in [content, *content.get("checks", {}).values()]:
                texts += check.get("unfinished", [])
    # Some of it belongs to root, because the installation runs as root in its container.
    subprocess.run(["sudo", "rm", "-rf", str(work)], check=True)
    content = log.read_text(encoding="utf-8", errors="replace")
    is_absent = status not in {0, "timeout"} and UNPUBLISHED.search(content) is not None
    return {
        "problem": problem,
        "absent": is_absent,
        "unreachable": not is_absent and any(map(UNREACHABLE.search, texts)),
    }


def run_replays(task: dict[str, Any]) -> dict[str, Any]:
    """Replay some updates one after the other. Try those again for which the server did not answer."""
    end = time.monotonic() + LIMIT
    for source in task["sources"]:
        directory = RESULTS / "replays" / source / f"comparison-{task['arch']}"
        start, attempts = time.monotonic(), 0
        status: dict[str, Any] = {"problem": "there was no time left for it in this job", "absent": False}
        for pause in (0, 300):
            if end - time.monotonic() <= pause:
                break
            time.sleep(pause)
            shutil.rmtree(directory, ignore_errors=True)
            status = replay(source, task["arch"], end - time.monotonic())
            attempts += 1
            if not status["unreachable"]:
                break
        directory.mkdir(parents=True, exist_ok=True)
        status |= {"seconds": round(time.monotonic() - start), "attempts": attempts}
        (directory / "status.json").write_text(json.dumps(status), encoding="utf-8")
        print(source, status, flush=True)
        if status["problem"] and attempts:
            show(directory / "replay.log")
    return {}


def count_tests(status: int | str, log: Path) -> dict[str, Any]:
    """Read the result of pytest."""
    text = log.read_text(encoding="utf-8", errors="replace")
    counts = Counter()
    if summary := PASSED.findall(text):
        counts.update({kind: int(number) for number, kind in TESTS.findall(summary[-1])})
    failed = re.findall(r"^(?:FAILED|ERROR) (\S+)", text, re.MULTILINE)
    show(log)
    return {"exit_code": status, **counts, "failures": failed or ([end_of(log)] if status else [])}


def run_unit(task: dict[str, Any]) -> dict[str, Any]:
    """Run all unit tests in the image, and those that work without it on Ubuntu, where the report gets written."""
    del task
    options = ["-q", "-rfE", "--color=no"]
    log = RESULTS / "unit" / f"{os.uname().machine}.log"
    image = count_tests(run_logged(["bash", CONTAINER, "test", *options], log, LIMIT), log)
    log = log.with_suffix(".ubuntu.log")
    commands = [
        [sys.executable, "-m", "venv", "venv"],
        ["venv/bin/pip", "--quiet", "install", "--requirement", f"code/{COMPATIBILITY}/tests/requirements.txt"],
        ["venv/bin/python", "-m", "pytest", *options, f"code/{COMPATIBILITY}/tests"],
    ]
    status: int | str = 0
    for command in commands:
        status = status or run_logged(command, log, LIMIT)
    return {"image": image, "ubuntu": count_tests(status, log)}


def _gh(*arguments: str) -> str:
    """Ask GitHub."""
    return subprocess.run(["gh", "api", *arguments], check=True, stdout=subprocess.PIPE, encoding="utf-8").stdout


def restore(task: dict[str, Any]) -> None:
    """Download what an earlier run collected. Without it, everything gets collected again."""
    DATA.mkdir()
    repository = f"repos/{os.environ['GITHUB_REPOSITORY']}/actions/artifacts"
    try:
        found = json.loads(_gh(f"{repository}?name={task['data']}&per_page=50"))["artifacts"]
        # A pull request from another repository could have an artifact with this name too.
        own = [
            artifact
            for artifact in found
            if not artifact["expired"]
            and artifact["workflow_run"]["head_repository_id"] == artifact["workflow_run"]["repository_id"]
        ]
        if not own:
            print("No earlier run has collected this data.")
            return
        newest = max(own, key=lambda artifact: artifact["created_at"])
        print(f"Using what run {newest['workflow_run']['id']} collected on {newest['created_at']}", flush=True)
        with Path("data.zip").open("wb") as stream:
            subprocess.run(["gh", "api", f"{repository}/{newest['id']}/zip"], check=True, stdout=stream)
        subprocess.run(["unzip", "-q", "data.zip"], check=True)
        subprocess.run(["tar", "--zstd", "-xf", str(ARCHIVE), "-C", str(DATA)], check=True)
        if datetime.now(UTC) - datetime.fromisoformat(newest["created_at"]) < timedelta(days=KEEP_DAYS):
            (DATA / "recent").touch()
    except (subprocess.CalledProcessError, KeyError, ValueError) as error:
        print(f"The data of an earlier run cannot be used, so it gets collected again: {error}")
        shutil.rmtree(DATA)
        DATA.mkdir()
    finally:
        Path("data.zip").unlink(missing_ok=True)
        ARCHIVE.unlink(missing_ok=True)


def collect(task: dict[str, Any]) -> None:
    """Add what was published since then, and pack everything if that is worth a new artifact."""
    is_recent = (DATA / "recent").exists()
    (DATA / "recent").unlink(missing_ok=True)
    (DATA / "collected.json").unlink(missing_ok=True)
    volumes = {str(COLLECTOR): "/code:ro", str(DATA): "/data"}
    status = subprocess.run(python("collect.py", task["kind"], volumes=volumes, network=True), check=False).returncode
    keep_plain_files(DATA)
    if status or not (DATA / "collected.json").is_file():
        print(f"Collecting the data stopped with exit code {status}")
        return
    collected = json.loads((DATA / "collected.json").read_text(encoding="utf-8"))
    if collected["new"] or not is_recent:
        subprocess.run(["tar", "--zstd", "-cf", str(ARCHIVE), "-C", str(DATA), "."], check=True)
        print(f"{ARCHIVE.stat().st_size / 1e6:.0f} MB of data")
        with Path(os.environ["GITHUB_OUTPUT"]).open("a", encoding="utf-8") as stream:
            stream.write("changed=true\n")


def examine(part: str, code: str, output: Path) -> dict[tuple[str, ...], dict[str, Any]]:
    """Run a check on all updates with the code of one commit. Return what it says about each of them."""
    volumes = {f"{code}/{COMPATIBILITY}": "/code:ro", str(DATA): "/data:ro", str(output.parent): "/output"}
    start = time.monotonic()
    subprocess.run(python("examine.py", part, f"/output/{output.name}", volumes=volumes), check=True)
    keep_plain_files(output.parent)
    print(f"{code}: {time.monotonic() - start:.0f} seconds", flush=True)
    with output.open(encoding="utf-8") as stream:
        rows = {tuple(row["update"]): row for row in map(json.loads, stream)}
    with output.open("rb") as source, gzip.open(f"{output}.gz", "wb") as target:
        shutil.copyfileobj(source, target)
    output.unlink()
    return rows


def differences(new: dict[tuple[str, ...], Any], old: dict[tuple[str, ...], Any]) -> list[dict[str, Any]]:
    """List what only one of two commits says, for each package."""
    result = []
    for update in sorted(new.keys() | old.keys()):
        sides = [rows.get(update, {}).get("packages", {}) for rows in (new, old)]
        for package in sorted(sides[0].keys() | sides[1].keys()):
            now, before = ({tuple(entry) for entry in side.get(package, ())} for side in sides)
            if now != before:
                entry = {"component": update[0], "from": update[1], "to": update[2], "package": package}
                result.append(entry | {"added": sorted(now - before), "lost": sorted(before - now)})
    return result


def run_data(task: dict[str, Any]) -> dict[str, Any]:
    """Run a check on all published updates with one or two commits, and compare what they say."""
    part = task["part"]
    target = RESULTS / part
    target.mkdir(parents=True)
    if not (DATA / "updates.json").is_file():
        return {"problems": ["The data could not be collected."]}
    problems = ["What was published since an earlier run could not be collected."]
    if (DATA / "collected.json").is_file():
        problems = json.loads((DATA / "collected.json").read_text(encoding="utf-8"))["problems"]
    tested = examine(part, "code", target / "tested.jsonl")
    result: dict[str, Any] = {
        "updates": len(tested),
        "with_findings": sum(any(row.get("packages", {}).values()) for row in tested.values()),
        "problems": problems,
    }
    rows = {"tested": tested}
    if Path("other").is_dir():
        rows["compared"] = examine(part, "other", target / "compared.jsonl")
        found = differences(tested, rows["compared"])
        (target / "differences.json").write_text(json.dumps(found, indent=1), encoding="utf-8")
        result["differences"] = found
    for name, side in rows.items():
        problems += [
            f"{' '.join(key)} with the {name} commit: {row['error']}" for key, row in side.items() if "error" in row
        ]
    return result


def run_question(task: dict[str, Any]) -> dict[str, Any]:
    """Run a script over the published data. Its answer has numbers, hits and problems."""
    target = RESULTS / "questions" / task["question"]
    target.mkdir(parents=True)
    if not (DATA / "collected.json").is_file():
        return {"problems": ["The data could not be collected completely."]}
    problems = json.loads((DATA / "collected.json").read_text(encoding="utf-8"))["problems"]
    volumes = {f"code/{COMPATIBILITY}": "/code:ro", str(DATA): "/data:ro", str(target): "/output"}
    log = RESULTS / "logs" / f"{task['id']}.log"
    command = python(f"questions/{task['question']}.py", "/output/answer.json", volumes=volumes, network=True)
    status = run_logged(command, log, LIMIT)
    keep_plain_files(target)
    show(log)
    if status or not (target / "answer.json").is_file():
        return {"problems": [*problems, f"The script stopped early: {status}, {end_of(log)}"]}
    answer = json.loads((target / "answer.json").read_text(encoding="utf-8"))
    return {
        "numbers": answer["numbers"],
        "number_of_hits": len(answer["hits"]),
        "hits": answer["hits"][:MAX_HITS],
        "problems": problems + answer["problems"],
    }


def run_libraries(task: dict[str, Any]) -> dict[str, Any]:
    """Compare the libraries of some updates, with plain abidiff as a second opinion."""
    target = RESULTS / "libraries"
    target.mkdir(parents=True)
    shared = Path("shared")
    shared.mkdir()
    large = ("/usr/share/dotnet", "/usr/local/lib/android", "/opt/ghc", "/opt/hostedtoolcache/CodeQL")
    subprocess.run(["sudo", "rm", "-rf", *large], check=True)
    volumes = {f"code/{COMPATIBILITY}": "/code:ro", str(shared): "/shared", str(target): "/output"}
    log = RESULTS / "logs" / f"{task['id']}.log"
    status = run_logged(python("second_opinion.py", *task["sources"], volumes=volumes, network=True), log, LIMIT)
    keep_plain_files(target)
    show(log)
    return {"problems": [f"It stopped early: {end_of(log)}"] if status else []}


PARTS = {
    "replays": run_replays,
    "headers": run_data,
    "unit": run_unit,
    "metadata": run_data,
    "libraries": run_libraries,
    "questions": run_question,
}


def main() -> int:
    """Run one step of a job."""
    task = json.loads(os.environ["TASK"])
    action = sys.argv[1]
    if action == "image":
        build_image()
    elif action == "restore":
        restore(task)
    elif action == "collect":
        collect(task)
    else:
        result = PARTS[task["part"]](task)
        result["seconds"] = round(time.time() - float(os.environ["STARTED"]))
        (RESULTS / "tasks").mkdir(parents=True)
        (RESULTS / "tasks" / f"{task['id']}.json").write_text(json.dumps(result), encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
