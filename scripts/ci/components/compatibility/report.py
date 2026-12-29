# Copyright (c) Microsoft Corporation.
# Licensed under the MIT License.
"""Write the result as Markdown, for a comment on the issue about the pull request (PR) and the page of the run."""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any

from markup import cell, code, code_block
from packages import counted, some_of
from rules import KINDS, LIBRARY_KINDS, REPLACED
from verdict import ARCHITECTURES, SKIPPED, TITLES

# GitHub allows 65,536 characters in a comment. If a report is longer, its lists get shorter. If
# that is not enough, each finding is only one line.
MAX_LENGTH = 60_000
LIMITS = (60, 25, 10, 4, 1)
FOLD = 12
# With more differences of one kind that need no attention, they become one entry.
SIMILAR = 5
MAX_UNFINISHED = 3
# How many days the workflow keeps the JSON result.
KEPT = 90
# A link to a pull request or an issue on github.com would show up there as a mention.
LINKS = "https://redirect.github.com"
MEANING = {
    "FAIL": ("CAUTION", "FAIL: proven incompatibility."),
    "INCONCLUSIVE": ("WARNING", "INCONCLUSIVE: the check could not finish."),
    "REVIEW": ("IMPORTANT", "REVIEW: a person has to judge this change."),
    "PASS": ("TIP", "PASS: no compatibility problem found."),
}
NOT_COVERED = {
    "Behavior.": "This compares names, types and package metadata. A function that keeps its name and types, but does "
    "something else, goes unnoticed. The tests of the packages (`%check`) do not run here either.",
    "Other interfaces.": "Those of Python, Java, Rust, Go and Haskell packages, command-line options, file formats and "
    "network protocols are not compared.",
    "Packages from elsewhere.": "Which programs of customers use a library is unknown. So a break in a public library "
    "counts even if no Azure Linux package uses the broken part.",
    "Headers in full.": "They are compared by their words, without compiling them. A change in a template or macro is "
    "found, but its consequences are not computed. If a condition is too complicated, or depends on another package, "
    "the parts behind it count as visible. Three changes go unnoticed: a header no longer includes another one, it "
    "defines a macro differently before it includes another one, or it has a new `#error`, for example because it "
    "needs a newer C++ standard.",
    "Types of some functions.": "For some functions, only the declaration in the headers is compared, not the compiled "
    "type. This happens if two functions have the same code, because the debug information often describes only one of "
    "them, or if libabigail reports something impossible about a C++ method, such as a static destructor.",
}


def link(result: dict[str, Any], kind: str, value: str, text: str) -> str:
    """Link to something in the repository of the pull request without mentioning it there."""
    return f"[{text}]({LINKS}/{result['pull_request']['repository']}/{kind}/{value})"


def pull_request_name(result: dict[str, Any]) -> str:
    """Name the pull request. Most are from microsoft/azurelinux, so only others say where they are from."""
    pull = result["pull_request"]
    prefix = "" if pull["repository"] == "microsoft/azurelinux" else f"{pull['repository']} "
    return f"{prefix}PR {pull['number']}"


def title(result: dict[str, Any]) -> str:
    """Write the heading of the report, because other workflows comment on the same issue."""
    names = []
    for name, component in result["components"].items():
        version = next(iter(_versions(component, "after")), "").rpartition("-")[0]
        names.append(code(f"{name} {'removed' if component['change'] == 'deleted' else version}"))
    changed = f" ({', '.join(names)})" if names else ""
    return f"Compatibility of {pull_request_name(result)}{changed}: {result['result']}"


def _fold(summary: str, lines: list[str]) -> list[str]:
    """Hide lines behind a summary."""
    return ["<details>", f"<summary>{summary}</summary>", "", *lines, "", "</details>"]


def _enumerate(names: list[str], limit: int) -> str:
    """List names in one line."""
    return some_of(list(map(code, names)), limit)


def _time(text: str) -> str:
    """Show a time."""
    return f"{datetime.fromisoformat(text):%Y-%m-%d %H:%M} UTC"


def _event(result: dict[str, Any]) -> str:
    """Say what happened at the time that decides which packages count as published."""
    return "this PR was merged" if result["pull_request"]["state"] == "merged" else "this check started"


def _versions(component: dict[str, Any], side: str) -> dict[str, list[str]]:
    """List the versions of a component on a side of the comparison, each with its architectures."""
    versions: dict[str, list[str]] = {}
    for arch, known in component["versions"].items():
        if version := known.get(side):
            versions.setdefault(version, []).append(arch)
    return versions


def _published(components: dict[str, dict[str, Any]]) -> dict[tuple[str, str], list[tuple[str, str]]]:
    """Sort components by what customers can get of them by now, and for which architecture if that differs.

    A build can be published for one architecture before the other one.
    """
    groups: dict[tuple[str, str], list[tuple[str, str]]] = {}
    for name, component in components.items():
        states: dict[tuple[str, str], list[str]] = {}
        for arch, known in component["versions"].items():
            new, now = known.get("after", ""), known.get("now", "")
            state = "pending" if known["pending"] else "own" if now == new else "later"
            # Without a new build, the PR removes the component, or its build failed.
            if new or now:
                states.setdefault((state if new else "other", now), []).append(arch)
        for (state, now), found in states.items():
            where = "" if len(found) == len(ARCHITECTURES) else found[0]
            groups.setdefault((state, where), []).append((name, now))
    return groups


def _availability(components: dict[str, dict[str, Any]]) -> str:
    """Say which builds customers can get by now of the components that a merged PR changes, as far as that is known."""
    texts: list[str] = []
    order = ("own", "later", "pending", "other")
    for (state, where), entries in sorted(_published(components).items(), key=lambda group: order.index(group[0][0])):
        builds = ", ".join(f"{code(name)} {code(now)}" for name, now in entries if now)
        is_one, place = len(entries) == 1, f" for {where}" if where else ""
        customers = f"customers with {where}" if where else "customers"
        if state == "own":
            texts.append(f"and its {f'build {builds} is' if is_one else f'builds {builds} are'} published{place}")
        elif state == "later":
            text = f"a later build, {builds}, is" if is_one else f"later builds, {builds}, are"
            texts.append(f"and {text} published{place}")
        elif state == "other":
            texts.append(f"and {customers} get {builds} today")
        elif texts and where and all(now for _, now in entries):
            # What is published for the other architecture is in front of this.
            texts.append(f"but {customers} still get {builds}")
        else:
            which = f" of {', '.join(code(name) for name, _ in entries)}" if len(components) > 1 else ""
            texts.append(f"but its {f'build{which} is' if is_one else f'builds{which} are'} not published yet{place}")
            texts[-1] += f". {customers.capitalize()} still get {builds}" if builds else ""
    sentences = [f"This PR is already merged{', ' if texts else ''}{''.join(texts[:1])}."]
    for text in texts[1:]:
        clause = text.partition(" ")[2]
        sentences.append(f"{clause[0].upper()}{clause[1:]}.")
    return " ".join(sentences)


def _introduction(result: dict[str, Any], comment: str, address: str) -> list[str]:
    """Say what the result is, what comes next, and what this is about."""
    alert, meaning = MEANING[result["result"]]
    pull = result["pull_request"]
    checked = link(result, "pull", str(pull["number"]), pull_request_name(result))
    subject = f", {code(pull['title'])}," if pull["title"] else ""
    lines = [f"# {title(result)}", "", f"> [!{alert}]", f"> **{meaning}** {result['reason']}", ""]
    explanation = "No AI has explained these findings. To get that, start the check again with `explain` switched on."
    if comment:
        explanation = (
            f"An AI explains the cause and the smallest fix {comment}, usually a few minutes after this report."
        )
    lines += [explanation, ""] if result["findings"] else []
    about = f"A script decided this result, not an AI. It checked {checked}{subject} on {_time(result['checked_at'])}."
    if pull["state"] == "merged":
        about += f" {_availability(result['components'])}"
    if address:
        about += f" This report is also [a comment on the issue about this PR]({address})."
    return [*lines, about, ""]


def _compared(result: dict[str, Any]) -> list[str]:
    """Say what the two sides of the comparison are."""
    pull, commits = result["pull_request"], result["commits"]
    merged = pull["state"] == "merged"
    published = "Published at the merge" if merged else "Published"
    lines = ["## What was compared", ""]
    if result["components"]:
        lines += [f"| Component | {published} | 4.0 without this PR | 4.0 with this PR |", "|---|---|---|---|"]
    else:
        lines.append("Nothing. The check ended before it could build anything.")
    # If no comparison could read the repositories, nobody knows what is there.
    is_known = any(evidence.get("repositories") for evidence in result["evidence"].values())

    def listed(versions: dict[str, list[str]]) -> str:
        places = [f" on {found[0]}" if len(versions) > 1 else "" for found in versions.values()]
        return ", ".join(f"{code(version)}{place}" for version, place in zip(versions, places, strict=True))

    planned = {("added", "before"): "not there", ("deleted", "after"): "removed"}
    missing = {"published": "nothing", "before": "no build", "after": "no build"}
    for name, component in result["components"].items():
        cells = [
            listed(_versions(component, side))
            or planned.get((component["change"], side))
            or (text if is_known else "not known")
            for side, text in missing.items()
        ]
        lines.append(f"| {' | '.join(map(cell, [code(name), *cells]))} |")
    lines.append("")
    if result["components"] and not is_known:
        lines.append("- **Versions:** they are not known, because the packages could not be read.")
    if result["components"]:
        which = f"that was built before {_event(result)} ({_time(result['published_as_of'])})"
        lines.append(f"- **{published}:** the highest version of each package in the production repositories {which}.")
    if commits["before"]:
        shown = link(result, "commit", commits["before"], commits["before"][:10])
        lines.append(f"- **Without this PR:** commit {shown}.")
    if commit := commits["after"] if merged else pull["head"]:
        how = "" if merged or not commits["after"] else ", merged into the commit above"
        lines.append(f"- **With this PR:** commit {link(result, 'commit', commit, commit[:10])}{how}.")
    return [*lines, *(f"- **Note:** {note}" for note in result["notes"]), ""]


def _items(finding: dict[str, Any], limit: int) -> list[str]:
    """List what changed. Long lists are folded."""
    items = finding["items"]
    names = list(dict.fromkeys(item["name"] for item in items))
    everywhere = finding["architectures"]
    if all(not item["detail"] and item["architectures"] == everywhere for item in items):
        return [] if len(names) == 1 and code(names[0]) in finding["title"] else [_enumerate(names, limit * 4)]
    if len(items) == 1 and code(names[0]) in finding["title"]:
        # The title can also name the library that took the place of a lost one.
        detail = items[0]["detail"]
        if detail.startswith(REPLACED) and code(detail.removeprefix(REPLACED)) in finding["title"]:
            return []
    lines = []
    for item in items[:limit]:
        only = "" if item["architectures"] == everywhere else f" ({' and '.join(item['architectures'])} only)"
        if "\n" in item["detail"]:
            language = "diff" if finding["kind"] == "scriptlet" or finding["check"] == "headers" else "text"
            lines += ["", f"{code(item['name'])}{only}:", "", *code_block(item["detail"], language, limit), ""]
        else:
            lines.append(f"- {code(item['name'])}{only}" + (f": {code(item['detail'])}" if item["detail"] else ""))
    if len(items) > limit:
        lines += ["", f"The JSON result has {len(items) - limit} more."]
    return _fold(f"Show {counted(len(names), 'change')}", lines) if len(lines) > FOLD else lines


def _users(finding: dict[str, Any], limit: int) -> list[str]:
    """Say which published packages are affected, if this kind of finding tells."""
    users, customers, is_header = finding["users"], finding["customers"], finding["check"] == "headers"
    if not customers and not is_header:
        return []
    texts = {name: f"{code(name)} ({_enumerate(used, 5)})" for name, used in users.items()}
    modules = [texts.pop(name) for name in finding["unlinked"] or ()]
    if not users and finding["unknown"]:
        text = f"not known, because {finding['unknown']}"
    elif not texts and finding["kind"] in LIBRARY_KINDS:
        text = "No other published Azure Linux package is linked to it"
    elif not texts:
        # Others can be linked to the library without using what changed.
        is_complete = is_header or (finding["unlinked"] == [] and not finding["unchecked"])
        text = f"None of the other published Azure Linux packages{'' if is_complete else ' that are linked to it'}"
    elif is_header:
        text = f"{_enumerate(list(users), limit)}. Whether they use what changed is not checked"
    else:
        text = some_of([*texts.values()], limit)
        text += f", and maybe others, because {finding['unknown']}" if finding["unknown"] else ""
    if users and finding["is_ambiguous"]:
        text += (
            ". But they may use other functions with the same names, because libabigail does not say which ones changed"
        )
    label = f"Packages that need {code(finding['package'])} to build" if is_header else "Used by"
    lines = [f"- **{label}:** {text}." + (f" {customers}" if customers and not users else "")]
    if modules:
        text = "They get these from the program that loads them, and that usually has the library."
        lines.append(f"- **Imported by modules that are not linked to it:** {some_of(modules, limit)}. {text}")
    if finding["unchecked"]:
        text = "packages need this component without being linked to the library, which are too many to look into."
        lines.append(f"- **Imported by modules that are not linked to it:** not known. {finding['unchecked']} {text}")
    return lines


def _today(finding: dict[str, Any], limit: int) -> list[str]:
    """Say which of the broken packages work again with everything that is published today, if that is known."""
    verb = "built" if finding["kind"] == "source-broken" else "installed"
    names = {state: [name for name, works in finding["today"].items() if works is state] for state in (True, False)}
    if len(finding["today"]) == 1:
        texts = [
            f"With the packages of today, it can be {verb} again" if names[True] else f"It still cannot be {verb} today"
        ]
    else:
        texts = (
            [f"With the packages of today, these can be {verb} again: {_enumerate(names[True], limit)}"]
            if names[True]
            else []
        )
        texts += [f"These still cannot be {verb} today: {_enumerate(names[False], limit)}"] if names[False] else []
    return [f"- **Today:** {'. '.join(texts)}."] if finding["today"] else []


def _not_described(finding: dict[str, Any], limit: int) -> list[str]:
    """Say what else changed types affect. The details only show each of them at the first function that uses it."""
    others = [symbol for symbol in finding["symbols"] if symbol not in finding["described"]]
    if not finding["described"] or not others:
        return []
    several = len({item["name"] for item in finding["items"]}) > 1
    text = "Each change is only shown once. Some also affect" if several else "The same change also affects"
    return ["", f"{text} {_enumerate(others, min(limit, 10))}."]


def _finding(heading: str, finding: dict[str, Any], limit: int, *, is_caused: bool = True) -> list[str]:
    """Describe a finding: what changed, what that means, where, and who is affected if the PR causes it."""
    where = [code(finding["package"])] if finding["package"] else []
    where.append(" and ".join(finding["architectures"]))
    lines = [f"### {heading}{finding['title']}", "", *([finding["effect"], ""] if finding["effect"] else [])]
    lines.append(f"- **Where:** {', '.join(where)}.")
    if symbols := finding["outdated"] or finding["symbols"]:
        at_least = "at least " if finding["unknown"] else ""
        lines.append(f"- **Affected functions and variables:** {at_least}{_enumerate(symbols, limit)}.")
    items = _items(finding, limit)
    affected = _users(finding, limit) + _today(finding, limit) if is_caused else []
    return [*lines, *affected, "", *(["Details:", "", *items, *_not_described(finding, limit)] if items else []), ""]


def _in_short(findings: list[dict[str, Any]], space: int) -> list[str]:
    """Describe each finding in one line. If there is not enough space even for that, the rest is only counted."""
    lines = []
    for number, finding in enumerate(findings, start=1):
        architectures = " and ".join(finding["architectures"])
        line = f"{number}. **{finding['level'].upper()}:** {finding['title']} ({architectures})."
        space -= len(line) + 1
        if space < 0:
            lines += ["", f"There are {len(findings) - number + 1} more."]
            break
        lines.append(line)
    return [*lines, "", "This report would be too long with all details. The JSON result has them.", ""]


def _findings(result: dict[str, Any], limit: int, space: int) -> list[str]:
    """Describe everything that counts, worst first."""
    lines = ["## Findings", ""]
    if not result["findings"]:
        unfinished = result["result"] == "INCONCLUSIVE"
        return [*lines, "None, but not every check finished." if unfinished else "None.", ""]
    if not limit:
        return lines + _in_short(result["findings"], space)
    for number, finding in enumerate(result["findings"], start=1):
        lines += _finding(f"{number}. {finding['level'].upper()}: ", finding, limit)
    return lines


def _listed(findings: list[dict[str, Any]], limit: int) -> list[str]:
    """List the differences that need no attention. Many of the same kind become one entry."""
    kinds: dict[str, list[dict[str, Any]]] = {}
    for finding in findings:
        kinds.setdefault(finding["kind"], []).append(finding)
    lines = []
    for kind, same in kinds.items():
        if len(same) == 1 or len(same) <= min(limit, SIMILAR):
            texts = [(finding["title"], sorted({item["name"] for item in finding["items"]})) for finding in same]
        else:
            names = sorted({finding["subject"] or finding["package"] for finding in same})
            texts = [(KINDS[kind].many.format(count=len(names)), names)]
        shown = min(limit, 10)
        lines += [f"- {text}: {_enumerate(names, shown)}" if names and shown else f"- {text}." for text, names in texts]
    noun = "difference, which needs" if len(findings) == 1 else "differences, which need"
    return [*_fold(f"{len(findings)} other {noun} no attention", lines), ""] if findings else []


def _existing(findings: list[dict[str, Any]], limit: int) -> list[str]:
    """Describe what the PR does not cause."""
    lines = ["## Differences that 4.0 already has without this PR", ""]
    lines += ["This PR does not cause them, so they do not count.", ""]
    if not findings:
        return []
    if not limit:
        return [*lines, f"There are {len(findings)}. The JSON result has them.", ""]
    for finding in findings:
        lines += _finding("", finding, min(limit, 10), is_caused=False)
    return lines


def _checks(result: dict[str, Any], limit: int) -> list[str]:
    """Show for every check and architecture that it ran, what came out and how much it looked at."""

    def show(row: dict[str, Any]) -> str:
        outcome = {"PASS": "PASS", SKIPPED: "Skipped"}.get(row["result"], f"**{row['result']}**")
        most = max(limit, MAX_UNFINISHED)
        more = len(row["unfinished"]) - most
        rest = [f"The JSON result has {more} more."] if more > 0 else []
        return cell("<br>".join(filter(None, [outcome, row["examined"], *row["unfinished"][:most], *rest])))

    lines = ["## Checks", "", f"| Check | {' | '.join(ARCHITECTURES)} |", f"|---|{'---|' * len(ARCHITECTURES)}"]
    for name, rows in result["checks"].items():
        lines.append(f"| {TITLES[name]} | {' | '.join(show(rows[arch]) for arch in ARCHITECTURES)} |")
    for log in result["logs"] if limit else []:
        summary = f"End of the log of the failed build on {log['architecture']}"
        end = "\n".join(log["text"].splitlines()[-limit:])
        lines += ["", *_fold(summary, [code(log["component"]), "", *code_block(end)])]
    return [*lines, ""]


def _evidence(result: dict[str, Any], run_url: str, result_url: str, limit: int) -> list[str]:
    """List everything that is needed to repeat the comparison."""
    end = datetime.fromisoformat(result["checked_at"]) + timedelta(days=KEPT)
    lines = [f"- [This run]({run_url})"]
    lines.append(f"- [The result as JSON]({result_url}) (until {end:%Y-%m-%d}), complete and with all checksums")
    counts = f"the number of packages in it that were built before {_event(result)}, with all their old versions"
    for arch, evidence in result["evidence"].items():
        if not evidence:
            continue
        tools = [f"{name} {version}" for name, version in evidence["tools"].items()]
        repositories = [f"{e['sha256']}  {e['url']}  {e['packages']} packages" for e in evidence["repositories"]]
        packages = [f"{e['sha256']}  {e['side']}/{e['file']}" for e in evidence["packages"]]
        lines += ["", f"**{arch}**", "", f"Tools: {', '.join(map(code, tools))}", ""]
        lines += [f"SHA-256 of each `repomd.xml`, and {counts}:", ""]
        lines += [*code_block("\n".join(repositories)), "", "SHA-256 of the packages:", ""]
        lines += code_block("\n".join(packages), limit=limit * 4)
    return _fold("Evidence", lines)


def write(
    result: dict[str, Any], run_url: str, result_url: str, comment: str = "in a comment below", address: str = ""
) -> str:
    """Write the report, as detailed as fits into a comment.

    It says where the explanation will be, if there is one, and where the comment is, if this is a copy of that.
    """

    def attempt(limit: int, space: int = 0) -> str:
        lines = _introduction(result, comment, address) + _compared(result)
        if result["checks"]:
            lines += _findings(result, limit, space) + _listed(result["listed"], limit)
        lines += _existing(result["existing"], limit)
        if result["checks"]:
            lines += _checks(result, limit)
        lines += ["## What this does not cover", ""]
        lines += [*(f"- **{what}** {text}" for what, text in NOT_COVERED.items()), ""]
        return "\n".join(lines + _evidence(result, run_url, result_url, limit))

    for limit in LIMITS:
        if len(text := attempt(limit)) <= MAX_LENGTH:
            return text
    # Without details, the findings get all the space that the rest leaves.
    return attempt(0, MAX_LENGTH - len(attempt(0)))
