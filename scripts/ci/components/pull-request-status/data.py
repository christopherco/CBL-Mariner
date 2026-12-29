# Copyright (c) Microsoft Corporation.
# Licensed under the MIT License.
"""Keep the results of all runs on a branch of their own.

    without-result.json             finished runs of the last days that nobody has to look at again
    pulls/<owner>/<repository>/<number>/
      pull.json                     title, author, trust, state, newest commit, issue, started repeats
      runs/<run>-<attempt>.json     what each run found
      tests/<name>/<arch>.sh        the newest version of each test that can be repeated
      tests/<name>/script.sh        the first tests have this for each architecture without a file of its own
      tests/<name>/test.json        how to repeat it, and when: tests can depend on earlier ones

Only Pull Request Status writes to this branch. The workflows that test pull requests read it.
The texts in it are from pull requests, packages and an agent, so whoever shows them has to
escape them.
"""

from __future__ import annotations

import itertools
import json
import subprocess
from typing import TYPE_CHECKING, Any

from problems import is_unchecked
from records import ARCHITECTURES

if TYPE_CHECKING:
    from pathlib import Path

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


class Pull:
    """The files about one pull request."""

    def __init__(self, directory: Path, name: str, number: int) -> None:
        """Read what is known."""
        self.directory, self.name, self.number = directory, name, number
        empty = {"repository": name, "number": number, "repeats": []}
        self.info: dict[str, Any] = empty | _read(directory / "pull.json")
        self.runs = sorted(map(_read, directory.glob("runs/*.json")), key=lambda run: run["finished"])

    @property
    def tests(self) -> dict[str, dict[str, Any]]:
        """The tests that can be repeated."""
        return {file.parent.name: _read(file) for file in self.directory.glob("tests/*/test.json")}

    def _repeats(self, *, with_result: bool) -> list[dict[str, Any]]:
        """List the repeats for the newest commit that left a complete result, or those that did not."""
        done = {run["run"] for run in self.runs if run["complete"]}
        repeats = [entry for entry in self.info["repeats"] if entry["commit"] == self.info["head"]]
        return [entry for entry in repeats if (entry["run"] in done) == with_result]

    @property
    def last_repeat(self) -> str:
        """When the last repeat for the newest commit began that left a result, if there is one."""
        return max((entry["started"] for entry in self._repeats(with_result=True)), default="")

    @property
    def attempts(self) -> list[dict[str, Any]]:
        """The repeats for the newest commit since then, except for those that a newer commit had canceled."""
        failed = [entry for entry in self._repeats(with_result=False) if entry["conclusion"] != "replaced"]
        return [entry for entry in failed if entry["started"] > self.last_repeat]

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
        checked = {test["name"] for run in self.runs for test in run["tests"] if not is_unchecked(run, test)}
        taken = checked | self.tests.keys()
        names = {test["name"]: test["name"] for test in record["tests"]}

        def fits(name: str, new: dict[str, bytes]) -> bool:
            saved = self._scripts(name)
            return name not in taken or any(saved.get(arch) == script for arch, script in new.items())

        for name in [test["name"] for test in record["tests"] if test["origin"] == "new"]:
            numbered = (f"{name[:46]}-{number}" for number in itertools.count(2))
            unused = (other for other in numbered if other not in {*names, *names.values()})
            names[name] = next(o for o in itertools.chain([name], unused) if fits(o, scripts.get(name, {})))
        return names

    def add(self, record: dict[str, Any], scripts: dict[str, dict[str, bytes]]) -> None:
        """Add the record of a run, and keep the newest version of each test for each architecture."""
        # If only its last jobs ran again, this is about the same tests. Otherwise, both attempts count.
        same = [run for run in self.runs if (run["run"], run["started"]) == (record["run"], record["started"])]
        for run in same:
            (self.directory / "runs" / f"{run['run']}-{run['attempt']}.json").unlink()
        self.runs = [run for run in self.runs if run not in same]
        names = self._names(record, scripts)
        scripts = {names[name]: script for name, script in scripts.items()}
        record = record | {
            "tests": [test | {"name": names[test["name"]]} for test in record["tests"]],
            "problems": [
                problem | {"tests": [names.get(name, name) for name in problem["tests"]]}
                for problem in record["problems"]
            ],
        }
        _write(self.directory / "runs" / f"{record['run']}-{record['attempt']}.json", record)
        known = self.tests
        # Runs can come in any order. One that only repeated a test does not have a newer version of it.
        later = [run for run in self.runs if run["started"] > record["started"] and not run["held_back"]]
        written = {test["name"] for run in later for test in run["tests"] if test["origin"] in {"new", "changed"}}
        replaced = known.keys() & written
        self.runs = sorted([*self.runs, record], key=lambda run: run["finished"])
        for test in record["tests"]:
            name = test["name"]
            if test["fixed"] or name not in scripts or name in replaced:
                continue
            earlier = known.get(name, {"position": max((t["position"] for t in known.values()), default=0) + 1})
            # An architecture can be missing only because its packages did not build this time.
            architectures = {*test["results"], *earlier.get("architectures", [])}
            known[name] = {
                "position": earlier["position"],
                **{field: test[field] for field in ("reason", "minutes", "fresh", "reboot")},
                "architectures": sorted(architectures, reverse=True),
            }
            _write(self.directory / "tests" / name / "test.json", known[name])
            newest = scripts[name]
            for arch in architectures:
                # A correction also applies to an architecture that could not be tested this time.
                if arch in newest or arch not in test["results"]:
                    script = newest.get(arch, next(iter(newest.values())))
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
