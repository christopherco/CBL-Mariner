# Copyright (c) Microsoft Corporation.
# Licensed under the MIT License.
"""Keep the results of all runs on a branch of their own.

    without-result.json             finished runs of the last days that nobody has to look at again
    pulls/<owner>/<repository>/<number>/
      pull.json                     title, author, trust, state, newest commit, issue, repeats of the tests,
                                    compatibility checks
      runs/<run>-<attempt>.json     what each run found
      tests/<name>/<arch>.sh        the newest version of each test that can be repeated
      tests/<name>/script.sh        the first tests have this for each architecture without a file of its own
      tests/<name>/test.json        how to repeat it, and when: tests can depend on earlier ones

Only Pull Request Status writes to this branch. The workflows that test pull requests read it.
But a person can copy `runs/` and `tests/` of one pull request to another one, for example to
test the next update of a package in the same way. Each run still says which one it was about.
The texts in it are from pull requests, packages and an agent, so whoever shows them has to
escape them.
"""

from __future__ import annotations

import itertools
import json
import subprocess
from typing import TYPE_CHECKING, Any

from issue import UPSTREAM
from problems import is_unchecked, newest_versions, version, version_for, written
from records import ARCHITECTURES

if TYPE_CHECKING:
    from pathlib import Path

# The longest time limit that a test can have.
MAX_MINUTES = 60
BOT = ("-c", "user.name=github-actions[bot]", "-c", "user.email=41898282+github-actions[bot]@users.noreply.github.com")
# Take the token from GH_TOKEN, and from nowhere else.
LOGIN = ("-c", "credential.helper=", "-c", "credential.helper=!gh auth git-credential")


def _read(file: Path) -> dict[str, Any]:
    """Read a JSON file, if there is one."""
    try:
        return json.loads(file.read_text(encoding="utf-8")) if file.exists() else {}
    except ValueError as error:
        # People correct results by hand.
        raise RuntimeError(f"{'/'.join(file.parts[-5:])} is not valid JSON") from error


def _write(file: Path, content: dict[str, Any]) -> None:
    """Write a JSON file."""
    file.parent.mkdir(parents=True, exist_ok=True)
    file.write_text(json.dumps(content, indent=2, ensure_ascii=False) + "\n", encoding="utf-8", newline="\n")


def _noted(test: dict[str, Any], scripts: dict[str, bytes]) -> dict[str, Any]:
    """Note where a run has brought its own scripts for a test, and their versions. The first runs did not do that."""
    results = {
        arch: result
        | ({"script": version(scripts[arch]), "repeated": False} if arch in scripts else {"repeated": True})
        for arch, result in test["results"].items()
    }
    return test | {"results": results}


class Pull:
    """The files about one pull request."""

    def __init__(self, directory: Path, name: str, number: int) -> None:
        """Read what is known."""
        self.directory, self.name, self.number = directory, name, number
        empty = {"repository": name, "number": number, "repeats": [], "checks": []}
        self.info: dict[str, Any] = empty | _read(directory / "pull.json")
        self.runs = sorted(map(_read, directory.glob("runs/*.json")), key=lambda run: run["finished"])

    @property
    def argument(self) -> str:
        """What the workflows take as the name of the pull request."""
        return str(self.number) if self.name == UPSTREAM else f"{self.name}#{self.number}"

    @property
    def tests(self) -> dict[str, dict[str, Any]]:
        """The tests that can be repeated."""
        return {file.parent.name: _read(file) for file in self.directory.glob("tests/*/test.json")}

    @property
    def waiting(self) -> list[str]:
        """The tests whose newest version still needs a result for the newest commit on some architecture."""
        found = {
            (test["name"], arch, result.get("script"))
            for run in self.runs
            if run["commit"] == self.info["head"]
            for test in run["tests"]
            for arch, result in test["results"].items()
            if not is_unchecked(run, test) and (result["level"] != "unknown" or result["pull-request"] == "skipped")
        }
        return [
            name
            for name, test in self.tests.items()
            # The first runs did not note the version.
            if not all(
                found & {(name, arch, None), (name, arch, version(self._scripts(name)[arch]))}
                for arch in test["architectures"]
            )
        ]

    @property
    def attempts(self) -> list[dict[str, Any]]:
        """The runs that have ended with the newest commit, and that knew all tests."""
        agents = [run for run in self.runs if run["mode"] == "agent" and not run["held_back"]]
        # When each run that added or corrected a test has finished.
        added = {
            run["run"]: run["finished"]
            for run in agents
            if any(test["origin"] in {"new", "changed"} for test in run["tests"])
        }
        ended = {run["run"]: run | {"ended": run["finished"]} for run in self.runs if run["workflow"] == "tests"}
        # Pull Request Status knows when the repeats began, also without a result. One that had to make way
        # for another one had no chance to end.
        ended |= {
            entry["run"]: ended.get(entry["run"], {}) | entry
            for entry in self.info["repeats"]
            if entry["ended"] and entry["conclusion"] != "replaced"
        }

        def knew_all(run: dict[str, Any]) -> bool:
            if "earlier" in run:
                return added.keys() <= {run["run"], *run["earlier"]}
            # One that broke off does not say what it knew. So only the time can tell.
            return all(number == run["run"] or finished <= run["started"] for number, finished in added.items())

        found = [run for run in ended.values() if run["commit"] == self.info["head"] and knew_all(run)]
        return sorted(found, key=lambda run: run["ended"])

    @property
    def lacks_check(self) -> bool:
        """Whether somebody has checked the compatibility before, but nobody that of the newest commit."""
        checked = {run["commit"] for run in self.runs if run["workflow"] == "compatibility"}
        return bool(checked) and self.info["head"] not in checked

    @property
    def failed_checks(self) -> list[dict[str, Any]]:
        """The compatibility checks that have ended with the newest commit, but without any result."""
        answered = {run["run"] for run in self.runs}
        ended = [entry for entry in self.info["checks"] if entry["ended"] and entry["conclusion"] != "replaced"]
        found = [entry for entry in ended if entry["commit"] == self.info["head"] and entry["run"] not in answered]
        return sorted(found, key=lambda entry: entry["ended"])

    def _scripts(self, name: str) -> dict[str, bytes]:
        """Read the script of a test for each architecture."""
        found = {file.stem: file.read_bytes() for file in (self.directory / "tests" / name).glob("*.sh")}
        first = found.pop("script", None)
        return found if first is None else dict.fromkeys(ARCHITECTURES, first) | found

    def _names(self, record: dict[str, Any], scripts: dict[str, dict[str, bytes]]) -> dict[str, str]:
        """Find another name for each new test that has the name of a different one.

        An agent that does not know the earlier tests can choose the same name for something
        else. Then a pass of that would close a problem that it never looked for.
        """
        # All versions that each test has had, because a run can publish its old one again after a correction.
        had: dict[str, dict[str, set[str | None]]] = {
            name: {arch: {version(script)} for arch, script in self._scripts(name).items()} for name in self.tests
        }
        for run in self.runs:
            for test in (test for test in run["tests"] if not is_unchecked(run, test)):
                for arch, result in test["results"].items():
                    had.setdefault(test["name"], {}).setdefault(arch, set()).add(result.get("script"))
        names = {test["name"]: test["name"] for test in record["tests"]}

        def fits(name: str, new: dict[str, bytes]) -> bool:
            """Tell whether the name is free, or belongs to the same test: they agree wherever both have a script."""
            if name not in had:
                return True
            same = [version(script) in had[name][arch] for arch, script in new.items() if arch in had[name]]
            return bool(same) and all(same)

        for name in [test["name"] for test in record["tests"] if test["origin"] == "new"]:
            numbered = (f"{name[:46]}-{number}" for number in itertools.count(2))
            unused = (other for other in numbered if other not in {*names, *names.values()})
            names[name] = next(o for o in itertools.chain([name], unused) if fits(o, scripts.get(name, {})))
        return names

    def add(self, record: dict[str, Any], scripts: dict[str, dict[str, bytes]]) -> None:
        """Add the record of a run, and keep the newest version of each test for each architecture."""
        names = self._names(record, scripts)
        scripts = {names[name]: script for name, script in scripts.items()}
        tests = [
            # A repeated test can have the same name as the new one.
            test | {"name": names[test["name"]]} if test["origin"] == "new" else test
            for test in record["tests"]
        ]
        record = record | {
            "tests": [_noted(test, scripts[test["name"]]) if test["name"] in scripts else test for test in tests],
            "problems": [
                problem | {"tests": [names.get(name, name) for name in problem["tests"]]}
                for problem in record["problems"]
            ],
        }
        # If only its last jobs ran again, this is about the same tests. Otherwise, both attempts count.
        same = [run for run in self.runs if (run["run"], run["started"]) == (record["run"], record["started"])]
        for run in same:
            (self.directory / "runs" / f"{run['run']}-{run['attempt']}.json").unlink()
        _write(self.directory / "runs" / f"{record['run']}-{record['attempt']}.json", record)
        others = [run for run in self.runs if run not in same]
        self.runs = sorted([*others, record], key=lambda run: run["finished"])
        newest = newest_versions(self.runs)
        for name in [test["name"] for test in written([record]) if not test["fixed"]]:
            if name in scripts and name in newest:
                self._keep(name, newest[name], scripts[name], record)

    def _keep(
        self, name: str, newest: dict[str, str | None], scripts: dict[str, bytes], record: dict[str, Any]
    ) -> None:
        """Save the versions of a test that count now, after a new record has brought some scripts for it.

        Runs can come in any order, and each architecture can have the script of another one. So
        this goes by the records of all runs that have written the test.
        """
        known, saved = self.tests, self._scripts(name)
        entries = [test for test in written(self.runs) if test["name"] == name]
        earlier = known.get(name) or {
            "position": max((test["position"] for test in known.values()), default=0) + 1,
            "added_by": f"{record['run']}-{record['attempt']}",
            # A new test is also for an architecture that was broken when the agent chose it.
            "architectures": record.get("untested", []),
        }
        # In a record, one can be missing only because its packages did not build that time.
        architectures = {*earlier["architectures"], *(arch for test in entries for arch in test["results"])}
        wanted = {arch: version_for(newest, arch) for arch in architectures}
        uses = [
            (test, arch)
            for test in entries
            for arch, result in test["results"].items()
            if result.get("script") == wanted[arch]
        ]
        details = {
            "position": earlier["position"],
            "added_by": earlier.get("added_by"),
            "reason": entries[-1]["reason"],
            "reboot": any(test["reboot"] for test, _ in uses),
            # Nobody knows how long it takes where it could not be tested. An emulated VM is slow.
            "minutes": max(test["minutes"] for test, _ in uses)
            if {arch for _, arch in uses} == architectures
            else MAX_MINUTES,
            "fresh": any(test["fresh"] for test in entries) or earlier.get("fresh", False),
            "architectures": sorted(architectures, reverse=True),
        }
        _write(self.directory / "tests" / name / "test.json", details)
        found = {version(script): script for script in (*saved.values(), *scripts.values())}
        for arch, counting in wanted.items():
            # The first runs did not note their versions. Then the saved script stays.
            script = found.get(counting or "") or saved.get(arch) or next(iter(scripts.values()))
            if script != saved.get(arch):
                (self.directory / "tests" / name / f"{arch}.sh").write_bytes(script)

    def save(self) -> None:
        """Write what is known about the pull request itself."""
        _write(self.directory / "pull.json", self.info)


class Data:
    """The branch with all results."""

    def __init__(self, root: Path, remote: str, branch: str) -> None:
        """Get the branch, or start it if it does not exist yet."""
        self.root, self.remote, self.branch = root, remote, f"refs/heads/{branch}"
        root.mkdir()
        self._git("init", "--quiet", "--initial-branch=data")
        if self._git("ls-remote", remote, self.branch):
            self._git("fetch", "--quiet", "--depth=1", remote, self.branch)
            self._git("checkout", "--quiet", "-B", "data", "FETCH_HEAD")
        self.pulls: dict[tuple[str, int], Pull] = {}
        for directory in root.glob("pulls/*/*/*"):
            self.pull(f"{directory.parts[-3]}/{directory.parts[-2]}", int(directory.name))
        # By number and attempt.
        self.without_result = {tuple(run) for run in _read(root / "without-result.json").get("runs", [])}

    def _git(self, *arguments: str) -> str:
        """Run git on the branch."""
        command = ["git", "-C", str(self.root), *arguments]
        result = subprocess.run(command, check=False, capture_output=True, encoding="utf-8")
        if result.returncode:
            raise RuntimeError(f"git failed with the data: {result.stderr.strip()}")
        return result.stdout

    def pull(self, name: str, number: int) -> Pull:
        """Return what is known about a pull request."""
        if (name, number) not in self.pulls:
            self.pulls[name, number] = Pull(self.root / "pulls" / name / str(number), name, number)
        return self.pulls[name, number]

    def push(self) -> None:
        """Save all changes. This fails if someone else has changed the branch meanwhile."""
        _write(self.root / "without-result.json", {"runs": sorted(self.without_result)})
        self._git("add", "--all")
        if self._git("status", "--porcelain"):
            self._git(*BOT, "commit", "--quiet", "--message=Update the results of pull requests")
            self._git(*LOGIN, "push", "--quiet", self.remote, f"HEAD:{self.branch}")
