# Copyright (c) Microsoft Corporation.
# Licensed under the MIT License.
"""Check that the pages say the same as the issues, and that foreign text on them stays text."""

from __future__ import annotations

import base64
import hashlib
import html
import re
import threading
from html.parser import HTMLParser
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, HTTPServer
from typing import TYPE_CHECKING, Any

import dashboard
import pytest
from data import Pull
from overview import Overview, counted
from samples import HEAD, OLDER, make_record, make_test

if TYPE_CHECKING:
    from pathlib import Path

pytestmark = pytest.mark.usefixtures("fake")

FAILED = make_record(1, tests=[make_test("a", "failed", "failed")])
CHECKED = make_record(5, workflow="compatibility", mode="script", tests=[], report="https://example.org/check")
GONE = {"title": "`lib.so` is gone", "url": "", "tests": []}
RUNNING = {"run": 10, "subject": "tests", "mode": "repeat", "started": "2026-01-10T00:00:00Z", "commit": None}
STOPPED = {"held_back": True, "stopped_early": True, "complete": False}
ATTEMPT = {"run": 8, "commit": HEAD, "started": "2026-01-02T00:00:00Z", "ended": "2026-01-02T01:00:00Z"}


def _page(
    directory: Path, *runs: dict[str, Any], number: int = 7, running: tuple[dict[str, Any], ...] = (), **info: object
) -> dashboard.Page:
    """Show some runs."""
    pull = Pull(directory, "microsoft/azurelinux", number)
    pull.info |= {"title": "fix(foo): bar", "author": "someone", "state": "open", "head": HEAD, "issue": 5, **info}
    pull.runs = list(runs)
    return dashboard.Page(Overview(pull, list(running), trial=False))


def _text(markup: str) -> str:
    """Return what a browser shows."""
    return " ".join(html.unescape(re.sub(r"<style>.*</style>|<[^>]*>", " ", markup, flags=re.DOTALL)).split())


def _table(page: dashboard.Page, title: str) -> list[list[str]]:
    """Return the text of all cells below a heading."""
    rows = page.text.split(f"<h2>{title}</h2>")[1].split("</table>")[0].split("</tr>")[:-1]
    return [[_text(cell) for cell in re.findall(r"<t[dh][ >].*?</t[dh]>", row, re.DOTALL)] for row in rows]


@pytest.mark.parametrize(
    ("runs", "running", "info"),
    [
        ([make_record(1), CHECKED], (), {}),
        ([FAILED], (), {}),
        ([FAILED, CHECKED | {"problems": [GONE, GONE]}], (), {}),
        ([FAILED, make_record(2, mode="repeat", tests=[make_test("a", "passed", "passed")])], (), {}),
        ([FAILED | {"commit": OLDER}, CHECKED], (RUNNING,), {}),
        ([make_record(1), CHECKED | {"commit": OLDER}], (), {}),
        ([make_record(1, commit=OLDER)], (), {"repeats": [ATTEMPT | {"conclusion": "failure"}]}),
        ([make_record(1, **STOPPED), CHECKED | {"review": [GONE]}], (), {}),
        ([make_record(1, repository="owner/fork", number=9, commit=OLDER)], (), {}),
        ([make_record(1), CHECKED | {"review": [GONE]}], (), {"state": "merged"}),
        ([], (RUNNING,), {}),
    ],
)
def test_pages_say_the_same_as_the_issue(
    tmp_path: Path, runs: list[dict[str, Any]], running: tuple[dict[str, Any], ...], info: dict[str, Any]
) -> None:
    """Give nobody who looks at only one of them a wrong idea."""
    page = _page(tmp_path, *runs, running=running, **info)
    lines = page.overview.body.split("\n### ")[0].splitlines()[1:]
    issue = re.sub(r"\*\*|`|\]\([^)]*\)|\[", "", "".join(line for line in lines if not line.startswith("|")))
    banner = page.text.split('class="banner ')[1].split(">", 1)[1].split("</div>")[0]
    assert _text(banner).replace(" ", "") == issue.replace(" ", "")

    title = page.overview.title.split(": PR 7")[0]
    states = re.findall(r'<span class="pill \w+">([^<]*)<', page.row)
    counts = [int(state.split()[0]) for state in states if "problem" in state]
    if counts or "problem" in title:
        assert f" {counted(sum(counts), 'problem')}" in title
    elif runs:
        assert any(f" {state}" in title for state in states), "one of the workflows has the worst result"
    for state in ("outdated", "running"):
        assert (state in title) == (state in states)


class _Elements(HTMLParser):
    """List all elements, with the names of their attributes."""

    def __init__(self, page: str) -> None:
        """Read a page."""
        super().__init__()
        self.found: list[tuple[str, ...]] = []
        self.feed(page)

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        """Note an element."""
        self.found.append((tag, *(name for name, _ in attrs)))


@pytest.mark.parametrize(
    ("harmless", "hostile"),
    [
        ("Harmless", "</title></style><script>alert(1)</script><img src=x onerror=alert(1)>"),
        ("Harmless", "\" onclick=\"alert(1)\" ' onclick='alert(1)"),
        ("Harmless", "[x](https://example.org) **x** &lt;b&gt;"),
        ("Harmless `code`", "Hostile `</code><script>alert(1)</script>`"),
    ],
)
def test_foreign_text_stays_text(tmp_path: Path, harmless: str, hostile: str) -> None:
    """Show all of it, and let nothing in it take effect, even if somebody edits the data by hand."""
    address = "javascript:alert(1)//https://example.org"
    pages = []
    for text in (harmless, hostile):
        tests = [make_test(name, "failed", reason=text) for name in ("described", "other")]
        for test in tests:
            test["results"]["x86_64"] |= {"pull-request": text, "log": address}
        problem = {"title": text, "url": address, "tests": ["described"]}
        fields = {"problems": [problem], "headline": text, "report": address, "logs": address}
        page = _page(
            tmp_path,
            make_record(1, tests=tests, **fields),
            CHECKED | fields | {"review": [problem]},
            title=text,
            author=text,
        )
        pages.append(page.text + dashboard.front([page], trial=False))
    before, after = pages
    assert _Elements(after).found == _Elements(before).found
    places = [_text(page).count(text.replace("`", "")) for page, text in ((before, harmless), (after, hostile))]
    assert places[0] == places[1] > 0, "all of it is there"
    assert "javascript:" not in " ".join(re.findall(r'href="([^"]*)"', after))


def test_hidden_characters_are_left_out(tmp_path: Path) -> None:
    """Do not let a title turn around the text after it, and keep it within a sensible length."""
    page = _page(tmp_path, title=f"a\u202eb\x1b[31m\x00c {'x' * 1000}")
    assert re.search(r"<h1>abc x{200,400} \[\.\.\.\]</h1>", page.text)


def test_browser_uses_the_style_and_nothing_else(tmp_path: Path) -> None:
    """Have a second barrier, in case that some text gets out of its place."""
    page = _page(tmp_path, FAILED).text
    head, style, _ = re.split("</?style>", page)
    policy = html.unescape(re.findall(r'http-equiv="Content-Security-Policy" content="([^"]*)"', head)[0])
    rules = dict(rule.split(" ", 1) for rule in policy.split("; "))
    digest = base64.b64encode(hashlib.sha256(style.encode()).digest()).decode()
    others = dict.fromkeys(("default-src", "base-uri", "form-action"), "'none'")
    assert rules == {**others, "style-src": f"'sha256-{digest}'"}


def test_most_urgent_ones_come_first(tmp_path: Path) -> None:
    """Start with what somebody has to look at, and do not lose merged problems."""
    old = make_record(1, commit=OLDER)
    pulls = [(FAILED, "open"), (make_record(1), "open"), (old, "open"), (FAILED, "merged"), (FAILED, "closed")]
    pages = [_page(tmp_path, run, number=number, state=state) for number, (run, state) in enumerate(pulls, 1)]
    text = _text(dashboard.front(pages, trial=False))
    assert "All (5) Needs attention (2) Merged with open problems (1) Others (2)" in text
    assert re.findall(r"#\d", text) == ["#3", "#1", "#4", "#5", "#2"]
    assert re.search("Needs attention fix.*Merged with open problems fix.*Others fix", text)


def test_links_work_without_a_server(tmp_path: Path) -> None:
    """Let people open the files from an artifact."""
    described = {"title": "It crashes", "url": "https://example.org/", "tests": ["crash", "hang"]}
    tests = [make_test(name, level) for name, level in {"crash": "failed", "hang": "failed", "odd": "known"}.items()]
    stopped = make_record(1, **STOPPED, tests=[make_test("lost", "failed")])
    page = _page(tmp_path, stopped, make_record(2, problems=[described], tests=tests), CHECKED | {"review": [GONE]})
    dashboard.write(tmp_path / "pages", [page, _page(tmp_path, number=8)], trial=True)
    internal = 0
    for file in (tmp_path / "pages").rglob("*.html"):
        text = file.read_text(encoding="utf-8")
        ids = re.findall(r' id="([^"]*)"', text)
        assert len(ids) == len({*ids})
        for address in re.findall(r' href="([^"]*)"', text):
            path, _, place = address.partition("#")
            if not address.startswith("https://"):
                internal += 1
                assert (file.parent / path).is_file() if path else place in ids, address
    assert internal > len(tests), "there are such links"


def test_problems_lead_to_their_tests_and_runs(tmp_path: Path) -> None:
    """Show which test of which run has found what, and what became of it."""
    described = {"title": "It `crashes`", "url": "https://example.org/", "tests": ["crash"]}
    lost = make_test("lost", "failed", "failed", reason="")
    stopped = make_record(1, commit=OLDER, **STOPPED, tests=[lost])
    first = make_record(
        2,
        commit=OLDER,
        problems=[described],
        tests=[make_test("crash", "known", "known"), make_test("gone", "failed", "failed"), make_test("odd", "known")],
    )
    levels = {"crash": ("passed", "known"), "gone": ("passed", "passed"), "odd": ("known",), "new": ("failed",)}
    second = make_record(3, mode="repeat", tests=[make_test(name, *level) for name, level in levels.items()])
    old = {"commit": OLDER, "started": "2026-01-04T00:00:00Z", "report": "https://example.org/old"}
    before = CHECKED | old | {"problems": [GONE, {"title": "A symbol is gone", "url": "", "tests": []}]}
    after = CHECKED | {"problems": [GONE], "review": [{"title": "A macro is gone"}]}
    page = _page(tmp_path, stopped, first, second, before, after)
    assert _table(page, "Problems")[1:] == [
        ["It crashes Explanation", "crash on aarch64", "Run 3 , Run 2", "Open"],
        ["new fails What it checks: Reason of new", "new on x86_64", "Run 3", "New"],
        ["lib.so is gone", "Compatibility check", "Report", "Open"],
        [f"lost fails {dashboard.UNCONFIRMED}", "lost", "Run 1", "To judge"],
        ["A macro is gone", "Compatibility check", "Report", "To judge"],
        ["gone fails What it checks: Reason of gone", "gone", "Run 2", "Fixed in aaaaaaa"],
        ["A symbol is gone", "Compatibility check", "Report", "Fixed in aaaaaaa"],
    ]
    problems = page.text.split("<h2>")[1]
    assert re.findall(r'href="([^"]*)">Report', problems) == [*[CHECKED["report"]] * 2, old["report"]]
    assert ["lost", "\N{EN DASH}", "\N{EN DASH}", "to judge", ""] in _table(page, "Tests by run")
    assert [row[:3] for row in _table(page, "Runs")[1:]] == [
        ["Compatibility check", "2026-01-05 00:00 UTC", "aaaaaaa"],
        ["Compatibility check", "2026-01-05 00:00 UTC", "bbbbbbb"],
        ["Run 3 Repeated tests", "2026-01-03 00:00 UTC", "aaaaaaa"],
        ["Run 2 Tests chosen by an agent", "2026-01-02 00:00 UTC", "bbbbbbb"],
        ["Run 1 Tests chosen by an agent", "2026-01-01 00:00 UTC", "bbbbbbb"],
    ]


@pytest.mark.parametrize(
    ("before", "after", "state", "report"),
    [([GONE], [], "Fixed in aaaaaaa", "https://example.org/old"), ([], [GONE], "New", CHECKED["report"])],
)
def test_same_title_from_two_tools(
    tmp_path: Path, before: list[dict[str, Any]], after: list[dict[str, Any]], state: str, report: str
) -> None:
    """Keep apart what the tests and the compatibility check have found, even if both call it the same."""
    details = {"problems": [GONE | {"tests": ["a"]}], "tests": [make_test("a", "failed", "failed")]}
    runs = [make_record(1, commit=OLDER, **details), make_record(2, **details)]
    old = {"commit": OLDER, "started": "2026-01-04T00:00:00Z", "report": "https://example.org/old"}
    page = _page(tmp_path, *runs, CHECKED | old | {"problems": before}, CHECKED | {"problems": after})
    assert _table(page, "Problems")[1:] == [
        ["lib.so is gone", "a", "Run 2 , Run 1", "Open"],
        ["lib.so is gone", "Compatibility check", "Report", state],
    ]
    assert f'<a href="{report}">Report' in page.text.split("<h2>")[1]
    assert page.overview.body.count("- New: ") == (state == "New"), "the issue says the same"


def test_test_can_show_several_problems(tmp_path: Path) -> None:
    """Link to each of them, and call it an old bug where the pull request is not to blame."""
    titles = "It hangs", "It crashes"
    described = [{"title": title, "url": "", "tests": ["a"]} for title in titles]
    old = make_record(1, commit=OLDER, tests=[make_test("a", "known", "known")])
    page = _page(tmp_path, old, make_record(2, problems=described, tests=[make_test("a", "failed", "known")]))
    assert _table(page, "Problems")[1:] == [[title, "a on x86_64", "Run 2", "New"] for title in titles]
    results = "FAILED x86_64 old bug aarch64", "old bug"
    assert _table(page, "Tests by run")[1:] == [["a", *results, "Reason of a Shows: It hangs Shows: It crashes"]]
    rows = dict(re.findall(r'<tr id="(problem-\d)">.*?<b>([^<]*)</b>', page.text, flags=re.DOTALL))
    assert re.findall(r'Shows: <a href="#(problem-\d)">([^<]*)', page.text) == [*rows.items()]


def test_old_bug_can_be_left_of_a_fixed_problem(tmp_path: Path) -> None:
    """Say neither that it was fixed where it still fails, nor that the run that has fixed it had it."""
    described = {"title": "It crashes", "url": "", "tests": ["a"]}
    first = make_record(1, commit=OLDER, problems=[described], tests=[make_test("a", "known", "failed")])
    page = _page(tmp_path, first, make_record(2, mode="repeat", tests=[make_test("a", "known", "passed")]))
    assert _table(page, "Problems")[1:] == [["It crashes", "a", "Run 1", "Fixed in aaaaaaa"]]
    results = "old bug x86_64 passed aarch64", "old bug x86_64 FAILED aarch64"
    assert _table(page, "Tests by run")[1:] == [["a", *results, "Reason of a Shows: It crashes"]]


def test_runs_are_side_by_side(tmp_path: Path) -> None:
    """Show every result in the column of its run, and hide no difference between the architectures."""
    described = [{"title": f"It {name}es", "url": "", "tests": [name]} for name in ("crash", "freez")]
    unstable = make_test("race", "passed", "passed")
    for result in unstable["results"].values():
        result["unstable"] = result | {"level": "failed"}
    skipped = make_test("only-arm", "unknown", "passed")
    skipped["results"]["x86_64"]["pull-request"] = "skipped"
    tests = [make_test("crash", "known", "known"), make_test("freez", "known", "known"), make_test("odd", "known")]
    first = make_record(1, commit=OLDER, problems=described, tests=tests)
    tests = [make_test("crash", "failed", "passed"), make_test("freez", "passed", "passed"), unstable, skipped]
    second = make_record(2, tests=tests)
    # It took so long that there was a new commit in the meantime.
    late = make_record(3, commit=OLDER, tests=[make_test("odd", "known", "unknown")])
    head, *rows = _table(_page(tmp_path, first, second, late), "Tests by run")
    assert [cell.split()[:3] for cell in head[1:4]] == [
        ["Run", "2", "aaaaaaa"],
        ["Run", "3", "bbbbbbb"],
        ["Run", "1", "bbbbbbb"],
    ]
    dash = "\N{EN DASH}"
    assert rows == [
        ["crash", "FAILED x86_64 passed aarch64", dash, "FAILED", "Reason of crash Shows: It crashes"],
        ["race", "passed unstable x86_64 unstable aarch64", dash, dash, "Reason of race"],
        ["odd", dash, "old bug x86_64 no result aarch64", "old bug x86_64", "Reason of odd"],
        ["freez", "passed", dash, "FAILED", "Reason of freez Shows: It freezes"],
        ["only-arm", "skipped x86_64 passed aarch64", dash, dash, "Reason of only-arm"],
    ]


def test_copied_run_says_what_it_was_about(tmp_path: Path) -> None:
    """Do not show it as if it was for this pull request."""
    copied = make_record(1, repository="owner/fork", number=9, commit=OLDER)
    page = _page(tmp_path, copied, make_record(2, mode="repeat"))
    agent = "Run 1 Tests chosen by an agent for pull request 9 of owner/fork"
    assert [cells[0] for cells in _table(page, "Runs")[1:]] == ["Run 2 Repeated tests", agent]
    assert '<a href="https://github.com/owner/fork/pull/9">' in page.text.split("<h2>Runs</h2>")[1]


def test_compatibility_check_does_not_wait_for_tests(tmp_path: Path) -> None:
    """Show its own result, although tests that somebody has copied have not run yet."""
    (tmp_path / "tests/new").mkdir(parents=True)
    (tmp_path / "tests/new/test.json").write_text('{"architectures": ["x86_64"]}', encoding="utf-8")
    (tmp_path / "tests/new/x86_64.sh").write_text("true", encoding="utf-8")
    page = _page(tmp_path, CHECKED)
    assert re.findall(r'<span class="pill \w+">([^<]*)<', page.row) == ["nothing new found"]
    assert "Not everything has finished" in _text(page.text)
    assert "1 test has no result for this commit yet." in _text(page.text)


class _Website(BaseHTTPRequestHandler):
    """Answer like GitHub Pages, whose cache says how old an answer is. Here, the address says that."""

    def do_GET(self) -> None:
        """Send the version, or an error if there is no age."""
        age = self.path.split("/")[1]
        self.send_response(HTTPStatus.OK if age.isdigit() else HTTPStatus.NOT_FOUND)
        self.send_header("Age", age if age.isdigit() else "0")
        self.end_headers()
        self.wfile.write(b"abc")


def test_answer_from_a_cache_does_not_count() -> None:
    """Rather publish the same once more than leave an old version there."""
    with HTTPServer(("127.0.0.1", 0), _Website) as server:
        threading.Thread(target=server.serve_forever, daemon=True).start()
        site = f"http://127.0.0.1:{server.server_port}"
        assert dashboard.published(f"{site}/0/") == "abc"
        assert not dashboard.published(f"{site}/7/")
        assert not dashboard.published(f"{site}/missing/")
        server.shutdown()
