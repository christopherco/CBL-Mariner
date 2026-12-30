# Copyright (c) Microsoft Corporation.
# Licensed under the MIT License.
"""Sum up what is known about a pull request in the title, labels and text of its issue.

Other tools rely on some parts of the issue. The README lists them.
"""

from __future__ import annotations

from datetime import datetime
from typing import TYPE_CHECKING, Any

import records
from github import repository
from issue import TITLE_LIMIT, first_line, reference
from markup import QUIET_HOST, inline, one_line, pull_link, quiet
from problems import ICONS, STATES, find, in_order, label, newest

if TYPE_CHECKING:
    from collections.abc import Iterable

    from data import Pull
    from problems import Problem

RESULTS = {"problems": "❌", "unclear": "⚠️", "passed": "✅"}
SUBJECTS = {"tests": "Package tests", "compatibility": "Compatibility"}
MODES = {"agent": "Tests chosen by an agent", "repeat": "Repeated tests", "script": "Compatibility check"}
# GitHub accepts 65,536 characters.
BODY_LIMIT = 60_000
LIST_LIMIT = 30
OLD = "These tests fail with the published packages too, so the pull request is not to blame. What they check:"
UNCONFIRMED = "The test was not saved, because its agent stopped early or its text is held back."
LABELS = {
    "pr-status": ("5319e7", "Sums up the tests and checks of a pull request"),
    "problems": ("d73a4a", "The pull request has open problems"),
    "unclear": ("fbca04", "Something has not finished, or a person has to judge it"),
    "passed": ("0e8a16", "Nothing new was found"),
    "outdated": ("bfbfbf", "The pull request has changed since"),
    "running": ("1d76db", "A test or check is running"),
}


def counted(number: int, thing: str) -> str:
    """Say how many there are of something."""
    return f"{number} {thing}{'' if number == 1 else 's'}"


def when(time: str) -> str:
    """Show a time."""
    return f"{datetime.fromisoformat(time):%Y-%m-%d %H:%M} UTC"


def bounded(lines: list[str]) -> str:
    """Join the lines of a list, and leave out the last ones of a very long one."""
    left_out = len(lines) - LIST_LIMIT
    return "\n".join([*lines[:LIST_LIMIT], *([f"- {left_out} more, see the reports"] if left_out > 0 else [])])


class Overview:
    """What all runs together say about a pull request."""

    def __init__(
        self,
        pull: Pull,
        running: list[dict[str, Any]],
        broken: Iterable[dict[str, Any]] = (),
        *,
        trial: bool,
        dashboard: str = "",
    ) -> None:
        """Work out the state from the records of all finished runs, and from the runs that have not finished.

        Those that broke off change nothing, but the text mentions them. It also links to the
        page about the pull request on the dashboard, if there is one.
        """
        self.pull, self.running, self.broken, self.trial = pull, running, broken, trial
        self.more = [f"The [dashboard]({dashboard}) shows all runs side by side."] if dashboard else []
        self.head: str = pull.info["head"]
        # The last one of each kind stays.
        self.newest = {run["workflow"]: run for run in in_order(pull.runs, self.head)}
        self.problems = find(pull.runs, self.head)
        self.open, unconfirmed, self.old, fixed = (
            [problem for problem in self.problems if problem.state == state] for state in STATES
        )
        compatibility = self.newest.get("compatibility", {"problems": [], "review": []})
        self.breaks = [entry["title"] for entry in compatibility["problems"]]
        # What a person has to judge, with a log if there is one.
        self.review = [(entry["title"], "") for entry in compatibility["review"]]
        self.review += [
            (f"{problem.title}. {UNCONFIRMED}", log) for problem in unconfirmed for log in problem.tests.values()
        ]
        # An old bug can be left where the pull request was not to blame.
        fixed += [problem for problem in self.old if problem.is_fixed]
        # Their titles, and since which commit they are.
        # The compatibility check can use the same title, so a problem of the tests comes with it.
        self.fixed: list[tuple[str, str, Problem | None]] = [
            (problem.title, problem.since["commit"], problem) for problem in fixed
        ]
        self.fixed += [(title, commit, None) for title, commit in self._fixed_breaks()]
        self.outdated = [subject for subject, run in self.newest.items() if run["commit"] != self.head]
        self.waiting = len(pull.waiting)
        self._compare(fixed)

    def _fixed_breaks(self) -> list[tuple[str, str]]:
        """Find what the compatibility check found once but not anymore, and since which commit."""
        since: dict[str, str] = {}
        for run in in_order((run for run in self.pull.runs if run["workflow"] == "compatibility"), self.head):
            for title, commit in since.items():
                # An unfinished check could have missed something. If no package changes, that can be because
                # the same update is in Azure Linux by now, with the same problem.
                if run["complete"] and run["verdict"] != records.NOTHING and not commit:
                    since[title] = run["commit"]
            since.update((entry["title"], "") for entry in run["problems"])
        return [(title, commit) for title, commit in since.items() if commit]

    def _compare(self, fixed: list[Problem]) -> None:
        """Find out what has changed since the earlier commits. Before a second one, there is nothing to compare."""
        earlier = [run for run in self.pull.runs if run["commit"] != self.newest[run["workflow"]]["commit"]]
        compared = {run["workflow"] for run in earlier}
        tests = {name for problem in find(earlier) if problem.state == "open" for name in problem.tests}
        titles = {entry["title"] for run in earlier if run["workflow"] == "compatibility" for entry in run["problems"]}
        # Problems of the tests, and titles of what the compatibility check has found.
        self.new: list[Problem | str] = [
            problem for problem in self.open if "tests" in compared and not tests & problem.tests.keys()
        ]
        self.new += [title for title in self.breaks if "compatibility" in compared and title not in titles]
        self.fixed_now = sum(bool(tests & problem.tests.keys()) for problem in fixed)
        if "compatibility" in compared:
            commit = self.newest["compatibility"]["commit"]
            self.fixed_now += sum(since == commit for _, since in self._fixed_breaks())
        self.changes = f", {self.fixed_now or 'none'} fixed, {len(self.new) or 'none'} new" if compared else ""

    @property
    def unfinished(self) -> list[str]:
        """Say what has not finished, apart from tests of the newest commit."""
        reasons = []
        tests, agents = self.newest.get("tests"), [run for run in self.pull.runs if run["mode"] == "agent"]
        if not self.newest:
            reasons.append("No run has finished yet.")
        # Only another agent makes up for that, and no repeat.
        if agents and agents[-1]["held_back"]:
            reasons.append(
                "The agent stopped before it had run all tests that it wanted to."
                if agents[-1]["stopped_early"]
                else "The text of the agent is held back, because the check for threats did not clear it."
            )
        elif tests and not tests["complete"]:
            reasons.append("The newest run of the tests is incomplete.")
        if not self.newest.get("compatibility", {"complete": True})["complete"]:
            reasons.append("The compatibility check could not finish.")
        return reasons

    @property
    def is_finished(self) -> bool:
        """Whether nothing is missing. Otherwise, nobody can say that nothing is wrong."""
        return not (self.unfinished or self.waiting or "tests" in self.outdated)

    @property
    def result(self) -> str:
        """The result in one word."""
        if self.open or self.breaks:
            return "problems"
        return "passed" if self.is_finished and not self.review else "unclear"

    @property
    def summary(self) -> str:
        """The result in a few words."""
        if self.result == "problems":
            return counted(len(self.open) + len(self.breaks), "problem")
        if not self.is_finished:
            return "not finished"
        return "needs a review" if self.review else "nothing new found"

    @property
    def labels(self) -> set[str]:
        """The labels that belong to this state."""
        extra = {"outdated": self.outdated, "running": self.running}
        return {"pr-status", self.result, *(label for label, applies in extra.items() if applies)}

    @property
    def title(self) -> str:
        """The title of the issue. The list of issues and the pull request itself show it."""
        words = [self.summary]
        if self.outdated:
            # After a new commit, the compatibility check can end long before the tests.
            words.append("outdated" if len(self.outdated) == len(self.newest) else f"{self.outdated[0]} outdated")
        if self.running:
            words.append("running")
        about = f"PR {self.pull.number} {quiet(one_line(self.pull.info['title']))}"
        title = f"{'Trial: ' if self.trial else ''}{RESULTS[self.result]} {', '.join(words)}: {about}"
        # GitHub removes spaces at the end, and then every pass would change it again.
        return title[:TITLE_LIMIT].strip()

    @property
    def is_open(self) -> bool:
        """Whether the issue is open: as long as the pull request is."""
        return self.pull.info["state"] == "open"

    def _link(self, text: str, address: str) -> str:
        """Link to something without leaving a trace there, except for places on this issue."""
        here = f"https://github.com/{repository()}/issues/{self.pull.info['issue']}#"
        return f"[{text}]({address if address.startswith(here) else quiet(address)})" if address else text

    def _commit(self, sha: str) -> str:
        """Link to a commit of the pull request."""
        return f"[`{sha[:10]}`]({QUIET_HOST}/{self.pull.name}/commit/{sha})"

    def _run(self, text: str, run: int) -> str:
        """Link to the page of a run."""
        return f"[{text}]({QUIET_HOST}/{repository()}/actions/runs/{run})"

    def source(self, run: dict[str, Any]) -> str:
        """Link to the pull request that a run was about, if somebody has copied its results to this one."""
        about = run["repository"], run["number"]
        return "" if about == (self.pull.name, self.pull.number) else pull_link(*about)

    def _is_running(self, subject: str) -> bool:
        """Whether a run is busy with the newest commit. One that does not know its commit yet will take that."""
        return any(run["commit"] in {self.head, None} for run in self.running if run["subject"] == subject)

    def _attempts(self, attempts: list[dict[str, Any]]) -> str:
        """Link to the runs that could not test or check the newest commit."""
        links = (self._run(f"attempt {index}", entry["run"]) for index, entry in enumerate(attempts, 1))
        return f"{' and '.join(links)} ended without a result."

    def _by_hand(self) -> str:
        """Say what somebody has to start, if nothing starts by itself."""
        if not self.is_open or self.pull.info.get("trusted"):
            return ""
        tests = self._repeat() if self.pull.tests and records.REPEAT.exists() else self._test()
        links = {"tests": tests, "compatibility": self._check()}
        missing = {subject for subject in self.outdated if not self._is_running(subject)}
        workflows = " and ".join(link for subject, link in links.items() if subject in missing)
        return (
            f" Somebody has to start that by hand: **look at {self._changes()} first**, "
            f"then start {workflows} with `{self.pull.argument}`."
        )

    def _newest_commit(self, subject: str) -> str:
        """Say what is known about the newest commit, if it is not the one that the results are about."""
        text = f"The pull request is now at {self._commit(self.head)}"
        name, done, attempts = {
            "tests": ("tests are", "tested", self.pull.attempts),
            "compatibility": ("compatibility check is", "checked", self.pull.failed_checks),
        }[subject]
        if self._is_running(subject):
            return f"{text}, and its {name} running."
        if attempts:
            return f"{text}, which **could not be {done}**: {self._attempts(attempts)}"
        return f"{text}, which nobody has {done} yet.{self._by_hand()}"

    def _older_check(self) -> str:
        """Say why the compatibility check is not as far as the tests."""
        text = "The compatibility check is about an older commit"
        if self._is_running("compatibility"):
            return f"{text}, and is running again."
        if attempts := self.pull.failed_checks:
            return f"{text}, because the newest one **could not be checked**: {self._attempts(attempts)}"
        return f"{text}.{self._by_hand()}"

    @property
    def state(self) -> str:
        """Sum up everything in a few sentences. The dashboard relies on them having no foreign text."""
        name = reference(self.pull.name, self.pull.number, self.pull.info["author"], trial=self.trial)
        about = self.newest.get("tests") or self.newest.get("compatibility")
        if self.result == "problems":
            text = f"**{self.summary} open{self.changes}** in"
        elif not self.is_finished:
            text = "**Not everything has finished** for"
        elif self.review:
            text = f"**A person has to judge {counted(len(self.review), 'finding')}** in"
        else:
            fixed = f", {counted(self.fixed_now, 'problem')} fixed" if self.fixed_now else ""
            text = f"**Nothing new was found{fixed}** in"
        if about is None:
            sentences = [f"{text} {name}."]
        elif about["commit"] == self.head:
            sentences = [f"{text} commit {self._commit(self.head)}, the newest one of {name}."]
        else:
            source = self.source(about)
            where = f"{source}. This is about {name}" if source else name
            newest = self._newest_commit(about["workflow"])
            sentences = [f"{text} commit {self._commit(about['commit'])} of {where}.", newest]
        if sources := sorted({*map(self.source, self.pull.runs)} - {""}):
            sentences.append(f"It started with the tests and results of {' and '.join(sources)}.")
        sentences += self.unfinished
        if about and about["commit"] == self.head and self.waiting:
            verb = "has" if self.waiting == 1 else "have"
            sentences.append(f"{counted(self.waiting, 'test')} {verb} no result for this commit yet.")
        if about and about["commit"] == self.head and self.outdated:
            sentences.append(self._older_check())
        if self.pull.info["state"] != "open":
            sentences.append(f"The pull request is {self.pull.info['state']}.")
        return " ".join(sentences)

    def _table(self) -> str:
        """Show the newest result of each kind in its own words."""
        rows = [("", "Result", "Commit", "Finished", ""), ("---",) * 5]
        for subject, name in SUBJECTS.items():
            run = self.newest.get(subject)
            if run is None:
                rows.append((name, "not run", "", "", ""))
                continue
            commit = f"{self._commit(run['commit'])}{' (older)' if subject in self.outdated else ''}"
            links = " · ".join(
                self._link(*link) for link in (("Report", run["report"]), ("Logs", run["logs"])) if link[1]
            )
            headline = f"{RESULTS[run['result']]} {inline(run['headline'], in_table=True)}"
            rows.append((name, headline, commit, when(run["finished"]), links))
        return "\n".join(f"| {' | '.join(row)} |" for row in rows)

    @property
    def others(self) -> Iterable[str]:
        """Name the runs without a result that the state does not mention, again without foreign text."""
        state = self.state
        for run in self.running:
            yield f"⏳ {self._run(MODES[run['mode']], run['run'])}: running since {when(run['started'])}."
        for run in self.broken:
            # An agent repeats the tests too, but nothing else replaces its report.
            results = [
                known["finished"]
                for known in self.pull.runs
                if known["workflow"] == run["subject"] and known["mode"] in {"agent", run["mode"]}
            ]
            if run["ended"] > max(results, default="") and f"/actions/runs/{run['run']})" not in state:
                link = self._run(MODES[run["mode"]], run["run"])
                yield f"⚠️ {link}: started {when(run['started'])}, but ended without a result."

    def _problems(self) -> Iterable[str]:
        """List the open problems, with the logs that show them."""
        for problem in self.open:
            mark = "New: " if problem in self.new else ""
            explanation = f" ({self._link('explanation', problem.url)})" if problem.url else ""
            tests = ", ".join(self._link(f"`{name}`", log) for name, log in problem.tests.items())
            place = f" on {problem.architectures[0]}" if len(problem.architectures) == 1 else ""
            check = f" What it checks: {inline(problem.reason)}" if problem.reason else ""
            yield f"- {mark}**{inline(problem.title)}**{explanation}<br>Shown by {tests}{place}.{check}"
        for title in self.breaks:
            yield f"- {'New: ' if title in self.new else ''}**{inline(title)}**<br>Found by the compatibility check."

    def _outcome(self, result: dict[str, Any] | None) -> str:
        """Show a result of a test, and a contradicting one from the same run."""
        if result is None:
            return "not run"
        link = self._link(label(result["pull-request"], result["published"]), result["log"])
        other = f"<br>{self._outcome(result['unstable'])}" if "unstable" in result else ""
        return f"{ICONS[result['level']]} {link}{other}"

    def level(self, run: dict[str, Any], name: str, arch: str, result: dict[str, Any]) -> str:
        """Tell what a result says. The published packages are no excuse where the pull request is to blame."""
        is_fault = any((run["run"], run["attempt"], name, arch) in problem.faults for problem in self.problems)
        return "failed" if is_fault else result["level"]

    @property
    def tests(self) -> dict[str, dict[str, Any]]:
        """All tests with their newest results, the failures first."""
        tests = newest(self.pull.runs, self.head)
        ranks = {}
        for name, test in tests.items():
            results = test["results"].values()
            for arch, result in test["results"].items():
                result["level"] = self.level(result, name, arch, result)
            levels = {result["level"] for result in results if result["pull-request"] != "skipped"}
            test["unstable"] = any("unstable" in result for result in results)
            rank = min(map(list(ICONS).index, levels or {"unknown"}))
            ranks[name] = rank > 0, not test["unstable"], rank
        # Those that are equally bad stay in the order in which they ran.
        return {name: tests[name] for name in sorted(tests, key=ranks.__getitem__)}

    def _tests(self, room: int) -> str:
        """Show all tests, as long as there is room."""
        rows = [
            (
                f"`{name}`{' (unstable)' if test['unstable'] else ''}",
                *(self._outcome(test["results"].get(arch)) for arch in records.ARCHITECTURES),
                " ".join(map(self._commit, dict.fromkeys(result["commit"] for result in test["results"].values()))),
                inline(test["reason"], in_table=True),
            )
            for name, test in self.tests.items()
        ]
        table = [("Test", *records.ARCHITECTURES, "Commit", "What it checks"), ("---",) * 5, *rows]
        lines = [f"<details><summary>{counted(len(rows), 'test')}, each with its newest result</summary>", ""]
        for number, row in enumerate(table):
            line = f"| {' | '.join(row)} |"
            room -= len(line) + 1
            if room < 0:
                lines += ["", f"{len(table) - number} more did not fit here. See the reports."]
                break
            lines.append(line)
        return "\n".join([*lines, "", "</details>"])

    def _history(self) -> str:
        """List all runs, the newest first."""
        rows = [("Finished", "Run", "Commit", "Result"), ("---",) * 4]
        for run in self.pull.runs[: -LIST_LIMIT - 1 : -1]:
            source = self.source(run)
            what = f"{self._run(MODES[run['mode']], run['run'])}{f' for {source}' if source else ''}"
            result = self._link(f"{RESULTS[run['result']]} {inline(run['headline'], in_table=True)}", run["report"])
            rows.append((when(run["finished"]), what, self._commit(run["commit"]), result))
        return "\n".join(f"| {' | '.join(row)} |" for row in rows)

    def _changes(self) -> str:
        """Link to what the pull request changes."""
        return f"[the changes]({QUIET_HOST}/{self.pull.name}/pull/{self.pull.number}/files)"

    def _repeat(self) -> str:
        """Link to the workflow that repeats the tests."""
        page = f"{QUIET_HOST}/{repository()}/actions/workflows/{records.REPEAT.name}"
        return f"[Repeat Pull Request Tests]({page})"

    def _test(self) -> str:
        """Link to the workflow in which an agent chooses tests."""
        page = f"{QUIET_HOST}/{repository()}/actions/workflows/test-upstream-pull-request.lock.yml"
        return f"[Test Upstream Pull Request]({page})"

    def _check(self) -> str:
        """Link to the workflow that checks the compatibility."""
        page = f"{QUIET_HOST}/{repository()}/actions/workflows/{records.CHECK}"
        return f"[Check Compatibility]({page})"

    def _again(self) -> str:
        """Say how to run the tests again."""
        is_trusted = self.pull.info.get("trusted")
        text = (
            f"- To let an agent look for new problems, start {self._test()} with `{self.pull.argument}`. After "
            "the build, that takes from 20 minutes to two hours, and up to 500 AI credits."
        )
        if self.is_open and self.pull.tests and records.REPEAT.exists():
            text += (
                f"\n- After a new commit, the tests of the earlier runs repeat by themselves, without AI. "
                f"{self._repeat()} starts that by hand."
                if is_trusted
                else f"\n- {self._repeat()} repeats the tests of the earlier runs with the newest commit, without AI."
            )
        if self.is_open and "compatibility" in self.newest:
            text += (
                f"\n- After a new commit, the compatibility check repeats by itself, without AI. "
                f"{self._check()} starts that by hand."
                if is_trusted
                else f"\n- {self._check()} repeats the compatibility check with the newest commit."
            )
        if self.is_open and not is_trusted:
            text = (
                f"- **Look at {self._changes()} before you start anything.** Nothing starts by itself here, because "
                f"not everybody who can push to this branch is known to be trusted.\n{text}"
            )
        return text

    def _page(self) -> str:
        """Link to the page of the workflow that writes the issue."""
        return f"[Pull Request Status]({QUIET_HOST}/{repository()}/actions/workflows/pull-request-status.yml)"

    @property
    def own_text(self) -> str:
        """A short text for the issue without anything from pull requests, packages or agents."""
        line = first_line(self.pull.name, self.pull.number, trial=self.trial)
        reason = "The rest is left out, because it would notify people or show up elsewhere."
        text = f"{line}\n{self.state}\n\n{reason} The last run of {self._page()} says what it is."
        return "\n\n".join([text, *self.more])

    @property
    def body(self) -> str:
        """The text of the issue."""
        tests = newest(self.pull.runs, self.head)
        old = [
            f"- {self._link(f'`{name}`', log)}: {inline(tests[name]['reason'])}"
            for problem in self.old
            for name, log in problem.tests.items()
            if any(result["level"] == "known" for result in tests[name]["results"].values())
        ]
        fixed = [f"- {inline(title)}: fixed since {self._commit(commit)}" for title, commit, _ in self.fixed]
        logs = [f" ({self._link('log', log)})" if log else "" for _, log in self.review]
        review = [f"- {inline(title)}{log}" for (title, _), log in zip(self.review, logs, strict=True)]
        line = first_line(self.pull.name, self.pull.number, trial=self.trial)
        start = [f"{line}\n{self.state}", self._table(), *self.others, *self.more]
        sections = {
            "Open problems": bounded(list(self._problems())),
            "For a person to judge": bounded(review),
            "Fixed problems": bounded(fixed),
            "Old bugs": f"{OLD}\n\n{bounded(old)}" if old else "",
            "All tests": "",
            "All runs": self._history() if self.pull.runs else "",
            "Test again": self._again(),
        }
        page = self._page()
        end = f"<sub>{page} writes this text and overwrites other changes to it. The reports are in the comments.</sub>"
        if "tests" in self.newest:
            sections["All tests"] = self._tests(BODY_LIMIT - sum(map(len, [*start, *sections.values(), end])))
        return "\n\n".join([*start, *(f"### {title}\n\n{text}" for title, text in sections.items() if text), end])
