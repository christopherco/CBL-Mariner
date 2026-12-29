# Copyright (c) Microsoft Corporation.
# Licensed under the MIT License.
"""Show all pull requests with their problems, tests and runs on web pages.

  dashboard.py BRANCH DIRECTORY

Pull Request Status writes these pages from the same `Overview` of each pull request as its
issue. So both always say the same about what is open, fixed or outdated. The command line
writes them from the data on a branch, to look at a change of this program. It does not know
which runs have not finished.

Nearly all texts are foreign. So everything is escaped, except for what is `Html` already, and
the pages forbid the browser to run or load anything. Even their filter needs no script.
"""

from __future__ import annotations

import argparse
import base64
import copy
import hashlib
import html
import itertools
import json
import re
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import TYPE_CHECKING, Any

from data import Data
from github import NotFoundError, api, repository
from issue import UPSTREAM
from markup import QUIET_HOST, one_line, readable, split
from overview import MODES, RESULTS, SUBJECTS, UNCONFIRMED, Overview, when
from problems import in_order, is_unchecked, label
from records import ARCHITECTURES

if TYPE_CHECKING:
    from collections.abc import Iterable, Sequence

    from data import Pull
    from problems import Problem

GITHUB = "https://github.com"
STYLE = Path(__file__).with_suffix(".css").read_text(encoding="utf-8")
# Only this one style takes effect.
STYLE_HASH = base64.b64encode(hashlib.sha256(STYLE.encode()).digest()).decode()
POLICY = f"default-src 'none'; base-uri 'none'; form-action 'none'; style-src 'sha256-{STYLE_HASH}'"
GROUPS = {"attention": "Needs attention", "merged": "Merged with open problems", "rest": "Others"}
PULLS = ("Pull request", *SUBJECTS.values())
PROBLEMS = ("Problem", "Shown by", "Seen in", "State")
RUNS = ("Run", "Finished", "Commit", "Result", "AI credits", "Links")
# What a result says about the pull request, in the words of the page.
MARKS = {
    "failed": "FAILED",
    "unconfirmed": "to judge",
    "known": "old bug",
    "unknown": "no result",
    "skipped": "skipped",
    "passed": "passed",
}


class Html(str):
    """Text that is HTML already."""

    __slots__ = ()


BREAK = Html("<br>")


def escape(text: str) -> Html:
    """Keep text from taking effect, unless it is HTML already."""
    return text if isinstance(text, Html) else Html(html.escape(readable(text)))


def join(parts: Iterable[str], separator: str = "") -> Html:
    """Put texts together."""
    return Html(escape(separator).join(map(escape, parts)))


def element(tag: str, *content: str, **attributes: str) -> Html:
    """Create an element. Attributes such as `class_` end with an underscore, because Python needs their names."""
    names = (name.rstrip("_").replace("_", "-") for name in attributes)
    values = (html.escape(readable(value)) for value in attributes.values())
    fields = "".join(f' {name}="{value}"' for name, value in zip(names, values, strict=True))
    return Html(f"<{tag}{fields}>{join(content)}</{tag}>")


def prose(text: str) -> Html:
    """Show foreign text on one line, with the code between backticks."""
    return join(element("code", part) if index % 2 else part for index, part in enumerate(split(text)))


def own(text: str) -> Html:
    """Convert a text of `Overview` without foreign parts. It only uses these three forms of Markdown."""
    text = html.escape(text.replace(QUIET_HOST, GITHUB))
    text = re.sub(r"\[([^\]]+)\]\((https://[^)]+)\)", r'<a href="\2">\1</a>', text)
    text = re.sub(r"\*\*([^*]+)\*\*", r"<b>\1</b>", text)
    return Html(re.sub(r"`([^`]+)`", r"<code>\1</code>", text))


def link(text: str, address: str) -> Html:
    """Link to another site, if there is an address. One that could run something does not count."""
    return element("a", text, href=address) if address.startswith("https://") else escape(text)


def pill(text: str, kind: str) -> Html:
    """Show a state in its color."""
    return element("span", text, class_=f"pill {kind}")


def row(names: Iterable[str], cells: Iterable[str], **attributes: str) -> Html:
    """Create a row of a table. On a narrow screen, its cells are below each other, with these names."""
    columns = (element("td", cell, data_name=name) for name, cell in zip(names, cells, strict=True))
    return element("tr", *columns, **attributes)


def table(names: Iterable[str], *bodies: Html, kind: str) -> Html:
    """Create a table."""
    head = element("tr", *(element("th", name, scope="col") for name in names))
    return element("table", element("thead", head), *bodies, class_=kind)


def document(title: str, *content: str, trial: bool) -> str:
    """Create a page."""
    warning = element("p", "This is a trial, and its data can be made up.", class_="banner unclear") if trial else ""
    workflow = link("Pull Request Status", f"{GITHUB}/{repository()}/actions/workflows/pull-request-status.yml")
    end = element("footer", workflow, " updates these pages and the issues from the same data.")
    parts = [
        '<!doctype html>\n<html lang="en">\n<meta charset="utf-8">',
        '<meta name="viewport" content="width=device-width, initial-scale=1">',
        # Other people do not expect to find their pull requests here.
        '<meta name="robots" content="noindex">',
        f'<meta http-equiv="Content-Security-Policy" content="{POLICY}">',
        element("title", one_line(title)),
        f"<style>{STYLE}</style>",
        *map(escape, filter(None, (warning, *content, end))),
        "</html>\n",
    ]
    return "\n".join(parts)


def path(pull: Pull) -> str:
    """Where the page about a pull request is."""
    return f"{pull.name}/{pull.number}.html"


class Page:
    """The page about one pull request, and its row in the list of all."""

    def __init__(self, overview: Overview) -> None:
        """Write both."""
        self.overview, self.pull = overview, overview.pull
        # Everything on the page refers to the runs of the tests by these names.
        numbers = itertools.count(1)
        self.runs = [
            run | {"name": f"Run {next(numbers)}" if run["workflow"] == "tests" else ""} for run in self.pull.runs
        ]
        # The one that counts most comes first.
        self.columns = in_order((run for run in self.runs if run["name"]), overview.head)[::-1]
        self.path = path(self.pull)
        self.row, self.text = self._row(), self._text()

    @property
    def group(self) -> str:
        """How urgent the pull request is."""
        if self.overview.is_open:
            return "attention" if self.overview.result != "passed" or self.overview.outdated else "rest"
        return "merged" if self.pull.info["state"] == "merged" and self.overview.result == "problems" else "rest"

    @property
    def _number(self) -> str:
        """The number of the pull request, with its repository if that is not the usual one."""
        return f"{'' if self.pull.name == UPSTREAM else self.pull.name}#{self.pull.number}"

    @property
    def _about(self) -> str:
        """The author and state of the pull request."""
        return f" by {self.pull.info['author'].removesuffix('[bot]')} · {self.pull.info['state']}"

    def _row(self) -> Html:
        """Show the pull request in the list of all."""
        newest = max((f" · {run['finished'][:10]}" for run in self.runs), default="")
        title = element("a", prose(self.pull.info["title"]), href=self.path)
        about = element("div", self._number, self._about, newest, class_="muted")
        return row(PULLS, (join((title, about)), *map(self._result, SUBJECTS)))

    def _result(self, subject: str) -> Html:
        """Sum up what one of the workflows found, by the same rules as for everything together."""
        pull = copy.copy(self.pull)
        pull.runs = [run for run in pull.runs if run["workflow"] == subject]
        running = [run for run in self.overview.running if run["subject"] == subject]
        part = Overview(pull, running, trial=self.overview.trial)
        if subject != "tests":
            # It can finish before the saved tests have run.
            part.waiting = 0
        pills = [pill(part.summary, part.result)] if part.newest else []
        pills += [pill(name, name) for name in ("outdated", "running") if name in part.labels]
        return join(pills, " ") or element("span", "not run", class_="muted")

    def _text(self) -> str:
        """Write the page."""
        overview, info = self.overview, self.pull.info
        about: list[str] = [link(self._number, f"{GITHUB}/{self.pull.name}/pull/{self.pull.number}"), self._about]
        if info.get("issue"):
            about += [" · ", link(f"Issue {info['issue']}", f"{GITHUB}/{repository()}/issues/{info['issue']}")]
        results = (element("span", name, " ", self._result(subject)) for subject, name in SUBJECTS.items())
        state = (element("p", own(text)) for text in (overview.state, *overview.others))
        sections = []
        if problems := join(self._problems()):
            sections += [element("h2", "Problems"), table(PROBLEMS, element("tbody", problems), kind="stacked")]
        if tests := join(self._tests()):
            heads = [
                join((link(run["name"], run["report"]), self._commit(run["commit"]), run["finished"][:10]), BREAK)
                for run in self.columns
            ]
            matrix = table(("Test", *heads, "What it checks"), element("tbody", tests), kind="matrix")
            legend = "Each result links to its log. An old bug fails with the published packages too."
            sections += [element("h2", "Tests by run"), element("p", legend, class_="muted")]
            sections += [element("div", matrix, class_="scroll")]
        if runs := join(self._history()):
            sections += [element("h2", "Runs"), table(RUNS, element("tbody", runs), kind="stacked")]
        return document(
            f"PR {self.pull.number}: {info['title']}",
            element("nav", element("a", "All pull requests", href="../../index.html")),
            element("h1", prose(info["title"])),
            element("p", *about, class_="muted"),
            element("p", *results, class_="results"),
            element("div", *state, class_=f"banner {overview.result}"),
            *sections,
            trial=overview.trial,
        )

    def _commit(self, sha: str) -> Html:
        """Link to a commit of the pull request."""
        return link(element("code", sha[:7]), f"{GITHUB}/{self.pull.name}/commit/{sha}")

    def _problems(self) -> Iterable[Html]:
        """List the open problems, then those that a person has to judge, then the fixed ones."""
        overview = self.overview
        check = overview.newest.get("compatibility", {"review": []})

        def new_or_open(found: Problem | str) -> Html:
            return pill("New" if found in overview.new else "Open", "problems")

        for problem in overview.open:
            yield self._problem(problem, new_or_open(problem))
        for title in overview.breaks:
            yield self._finding(title, new_or_open(title))
        for problem in overview.problems:
            if problem.state == "unconfirmed":
                yield self._problem(problem, pill("To judge", "unclear"))
        for entry in check["review"]:
            yield self._finding(entry["title"], pill("To judge", "unclear"))
        for title, commit, problem in overview.fixed:
            state = join((pill("Fixed", "passed"), " in ", self._commit(commit)))
            yield self._problem(problem, state) if problem else self._finding(title, state)

    def _problem(self, problem: Problem, state: Html) -> Html:
        """Show a problem that the tests found, and the runs in which they failed."""
        notes: list[str] = [link("Explanation", problem.url)] if problem.url else []
        notes += [prose(f"What it checks: {problem.reason}")] if problem.reason else []
        notes += [UNCONFIRMED] if problem.state == "unconfirmed" else []
        about = join((element("b", prose(problem.title)), *(element("div", note, class_="muted") for note in notes)))
        tests = join((element("a", element("code", name), href=f"#test-{name}") for name in problem.tests), " ")
        # Where a fixed one still fails, that is an old bug.
        place = f" on {problem.architectures[0]}" if len(problem.architectures) == 1 and not problem.is_fixed else ""
        seen = []
        for run in self.columns:
            logs = [
                result["log"]
                for test in run["tests"]
                if test["name"] in problem.tests
                for arch, result in test["results"].items()
                if self.overview.level(run, test["name"], arch, result) == "failed"
            ]
            seen += [element("span", link(run["name"], logs[0]), class_="run")] if logs else []
        cells = about, join((tests, place)), join(seen, ", "), state
        return row(PROBLEMS, cells, id=self._anchor(problem))

    def _anchor(self, problem: Problem) -> str:
        """Name the row of a problem. Several can have the same test."""
        return f"problem-{self.overview.problems.index(problem) + 1}"

    def _finding(self, title: str, state: Html) -> Html:
        """Show what the compatibility check found, with the last report that has it."""
        checks = in_order((run for run in self.runs if run["workflow"] == "compatibility"), self.overview.head)
        reports = [
            run["report"] for run in checks for entry in (*run["problems"], *run["review"]) if entry["title"] == title
        ]
        return row(PROBLEMS, (element("b", prose(title)), "Compatibility check", link("Report", reports[-1]), state))

    def _tests(self) -> Iterable[Html]:
        """Show each test with its results in all runs, and with the problems that it shows."""
        for name, test in self.overview.tests.items():
            purpose = [prose(test["reason"])]
            problems = [problem for problem in self.overview.problems if name in problem.tests]
            for problem in problems:
                # The title of one that nobody described would only repeat the name of the test.
                if (problem.state != "old" or problem.is_fixed) and problem.reason is None:
                    place = f"#{self._anchor(problem)}"
                    purpose.append(element("div", "Shows: ", element("a", prose(problem.title), href=place)))
            is_doubted = any(problem.state == "unconfirmed" for problem in problems)
            cells = (self._cell(run, name, is_doubted=is_doubted) for run in self.columns)
            head = element("th", element("code", name), scope="row")
            yield element("tr", head, *cells, element("td", *purpose), id=f"test-{name}")

    def _cell(self, run: dict[str, Any], name: str, *, is_doubted: bool) -> Html:
        """Show how a test ended in a run, only once if both architectures agree."""
        test = next((test for test in run["tests"] if test["name"] == name), None)
        if test is None:
            return element("td", "\N{EN DASH}", class_="muted")
        results: dict[str, dict[str, Any]] = test["results"]
        found: dict[str, dict[str, str]] = {}
        for arch, result in results.items():
            level = self.overview.level(run, name, arch, result)
            if result["pull-request"] == "skipped":
                level = "skipped"
            if level == "failed" and is_doubted and is_unchecked(run, test):
                level = "unconfirmed"
            found.setdefault(level, {})[arch] = result["log"]
        lines = []
        for level, logs in found.items():
            mark = link(element("span", MARKS[level], class_=f"mark {level}"), next(iter(logs.values())))
            lines.append(mark if len(logs) == len(ARCHITECTURES) else join((mark, " ", element("small", *logs))))
        lines += [
            element("small", link("unstable", result["unstable"]["log"]), f" {arch}")
            for arch, result in results.items()
            if "unstable" in result
        ]
        details = (f"{arch}: {label(result['pull-request'], result['published'])}" for arch, result in results.items())
        return element("td", join(lines, BREAK), title="\n".join(details))

    def _history(self) -> Iterable[Html]:
        """List all runs, the newest first."""
        for run in reversed(self.runs):
            source = self.overview.source(run)
            kind = element("span", MODES[run["mode"]], own(f" for {source}" if source else ""), class_="muted")
            links = [link(name, run[name.lower()]) for name in ("Report", "Logs") if run[name.lower()]]
            links.append(link("Run", f"{GITHUB}/{repository()}/actions/runs/{run['run']}"))
            cells = (
                join((run["name"], BREAK, kind)) if run["name"] else kind,
                when(run["finished"]),
                self._commit(run["commit"]),
                join((RESULTS[run["result"]], " ", prose(run["headline"]))),
                # The compatibility check does not say what its text has cost.
                str(run["credits"]) if run["name"] else "",
                join(links, " · "),
            )
            yield row(RUNS, cells)


def front(pages: Sequence[Page], *, trial: bool) -> str:
    """Create the page with the list of all pull requests, the most urgent ones first."""
    choices = [element("label", Html('<input type="radio" name="show" id="all" checked>'), f"All ({len(pages)})")]
    bodies = []
    for group, name in GROUPS.items():
        found = [page for page in pages if page.group == group]
        found.sort(key=lambda page: (-page.pull.number, page.pull.name))
        rows = [page.row for page in found]
        rows = rows or [element("tr", element("td", "None at the moment", colspan="3", class_="muted"))]
        heading = element("tr", element("th", name, colspan="3", scope="rowgroup"))
        bodies.append(element("tbody", heading, *rows, class_=group))
        choice = Html(f'<input type="radio" name="show" id="{group}">')
        choices.append(element("label", choice, f"{name} ({len(found)})"))
    here, upstream = (link(name, f"{GITHUB}/{name}") for name in (repository(), UPSTREAM))
    return document(
        "Pull request tests",
        element("h1", "Pull request tests"),
        element("p", "What ", here, " found in pull requests of ", upstream, " and in its own", class_="muted"),
        element("fieldset", element("legend", "Show"), *choices),
        table(PULLS, *bodies, kind="stacked pulls"),
        trial=trial,
    )


def write(directory: Path, pages: Sequence[Page], *, trial: bool) -> str:
    """Write all pages into a new directory. Return their version, which only changes with them."""
    files = {"index.html": front(pages, trial=trial)} | {page.path: page.text for page in pages}
    version = hashlib.sha256(json.dumps(files, sort_keys=True).encode()).hexdigest()
    directory.mkdir()
    for name, text in (files | {"version.txt": version}).items():
        file = directory / name
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_text(text, encoding="utf-8", newline="\n")
    return version


def website() -> str:
    """Return the address of the website on GitHub Pages, or nothing if that is off or shows something else."""
    try:
        site = api(f"repos/{repository()}/pages")
    except NotFoundError:
        return ""
    return f"{site['html_url'].rstrip('/')}/" if site["build_type"] == "workflow" else ""


def published(site: str) -> str:
    """Return the version on a website, or nothing if that is unknown. Publishing it once more does no harm."""
    options = ["--fail", "--silent", "--location", "--max-time", "30", "--write-out", "\n%header{age}"]
    command = ["curl", *options, f"{site}version.txt"]
    answer = subprocess.run(command, check=False, capture_output=True, encoding="utf-8").stdout
    version, _, age = answer.rpartition("\n")
    # GitHub can answer from a cache for ten minutes. In that time, another version can have been published.
    return version if age == "0" else ""


def main() -> None:
    """Write the pages from the data on a branch."""
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("branch", help="pull-request-data or pull-request-data-trial")
    parser.add_argument("directory", type=Path, help="New directory for the pages")
    args = parser.parse_args()

    trial = args.branch != "pull-request-data"
    with tempfile.TemporaryDirectory() as root:
        data = Data(Path(root) / "data", f"{GITHUB}/{repository()}", args.branch)
        pages = [Page(Overview(pull, [], trial=trial)) for pull in data.pulls.values() if "head" in pull.info]
    write(args.directory, pages, trial=trial)
    print(f"Open {args.directory / 'index.html'} in a browser.")


if __name__ == "__main__":
    try:
        main()
    except RuntimeError as error:
        sys.exit(str(error))
