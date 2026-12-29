# Copyright (c) Microsoft Corporation.
# Licensed under the MIT License.
"""Find out which two states of Azure Linux 4.0 a pull request (PR) differs in.

This runs on the GitHub runner itself. It only reads from GitHub and moves git objects
around, and runs nothing from the PR. The result is a plan that all later jobs follow:

    repository, number, title   the PR
    state, head                 open, closed or merged, and its newest commit
    as_of                       only packages that were built before this time count as published
    before, after               the two commits. GitHub does not have "after" for an open PR, so it is in after.bundle
    changes_azldev              whether the PR also changes the version of azldev, which builds the packages
    changes_channels            whether it changes the repositories that later builds go to
    specs                       the packages whose specs it changes. Production builds from these
    components                  what the PR changes: added, changed or deleted, by name
    notes                       what a reader has to know about the PR
    problem                     why there is nothing to compare, if so
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import tempfile
import time
from datetime import datetime
from pathlib import Path
from typing import Any
from urllib.parse import unquote

from actions import NotFoundError, add_summary, api, api_list, set_output
from markup import code, sentence
from packages import some_of

UPSTREAM = "microsoft/azurelinux"
REPOSITORIES = (UPSTREAM, "christopherco/CBL-Mariner")
BRANCH = "4.0"
MAX_COMPONENTS = 5
MAX_SHOWN = 100
KERNEL = re.compile(r"kernel(-(?!srpm-macros$).+)?")
LINK = re.compile(r"(?:https://)?github\.com/([\w.-]+/[\w.-]+)/pull/(\d{1,9})(?:[/?#].*)?", re.IGNORECASE)
NUMBER = re.compile(r"#?(\d{1,9})")
# How GitHub writes the number of a PR in another repository.
REFERENCE = re.compile(r"([\w.-]+/[\w.-]+)#(\d{1,9})")
HERE = Path(__file__).resolve().parent
MERGE_SCRIPT = HERE.parent / "prepare_base_promotion_merge.sh"
# Says which repository the packages of each component go to when they are built the next time.
CHANNELS = "base/comps/components-publish-channels.toml"
VERSION = ".azldev-version"
# The directory of a package has its name, with %2B for a plus sign. It can also be a link.
SPEC = re.compile(r"specs/[^/]+/([^/]+)(?:/.*)?", re.DOTALL)
# Where the files of a package are from which azldev makes these, and its lock file.
SOURCE = re.compile(r"base/comps/([\w.+-]+)/")
LOCK = re.compile(r"locks/([\w.+-]+)\.lock")
# Who wrote a commit: name, e-mail, time and subject. Rebasing keeps that.
Origin = tuple[str, str, int, str]
# The exit code of container.sh if it refuses the PR.
REFUSED = 3


class RejectedError(Exception):
    """This input cannot be checked. The message tells the user why."""


class UnfinishedError(Exception):
    """The PR can be checked, but there is no result. The message tells the user why."""


def parse(text: str) -> tuple[str, int]:
    """Read the number of a PR, or a link to one."""
    text = " ".join(text.split())
    if number := NUMBER.fullmatch(text):
        return UPSTREAM, int(number[1])
    link = LINK.fullmatch(text) or REFERENCE.fullmatch(text)
    if not link:
        shown = text if len(text) <= MAX_SHOWN else f"{text[:MAX_SHOWN]}..."
        raise RejectedError(f"'{shown}' is neither the number of a pull request nor a link to one.")
    for repository in REPOSITORIES:
        if link[1].lower() == repository.lower():
            return repository, int(link[2])
    raise RejectedError(f"This check covers pull requests of {' and '.join(REPOSITORIES)}, but not of {link[1]}.")


def identify(text: str) -> dict[str, Any]:
    """Look up the PR."""
    repository, number = parse(text)
    try:
        pull = api(f"repos/{repository}/pulls/{number}")
    except NotFoundError:
        raise RejectedError(f"{repository} has no pull request {number}.") from None
    branch = pull["base"]["ref"]
    if branch != BRANCH:
        raise RejectedError(f"PR {number} is for the branch {branch}. This check only covers Azure Linux {BRANCH}.")
    merged = pull["merged_at"]
    return {
        "repository": repository,
        "number": number,
        "title": pull["title"],
        "state": "merged" if merged else pull["state"],
        "head": pull["head"]["sha"],
        "after": pull["merge_commit_sha"] if merged else "",
        "as_of": int(datetime.fromisoformat(merged).timestamp() if merged else time.time()),
    }


def _git(checkout: Path, *arguments: str) -> str:
    """Run git in the checkout, before anything from the PR could change its configuration."""
    command = ["git", "-C", str(checkout), *arguments]
    return subprocess.run(command, check=True, stdout=subprocess.PIPE, encoding="utf-8").stdout.strip()


def _landed(checkout: Path, commit: str) -> tuple[str, Origin]:
    """Read when a commit landed on the branch, and who wrote it."""
    fields = "--format=%ct%x00%an%x00%ae%x00%at%x00%B"
    landed, name, email, written, message = _git(checkout, "show", "--no-patch", fields, commit).split("\0")
    return landed, (name, email, int(written), message.partition("\n")[0].strip())


def before_merge(checkout: Path, plan: dict[str, Any]) -> str:
    """Return the newest commit on the branch that does not belong to a merged PR.

    A PR is usually rebased, so each of its commits lands as a new one, and GitHub often only
    knows where the last of them comes from. The others landed at the same time, and still
    have the author, the author date and the subject of a commit in the PR. That alone is not
    enough, because one of these commits can have landed earlier with another PR.
    """
    repository, number, merge = plan["repository"], plan["number"], plan["after"]
    commits: set[str] = set()
    origins: set[Origin] = set()
    for entry in api_list(f"repos/{repository}/pulls/{number}/commits"):
        author, message = entry["commit"]["author"], entry["commit"]["message"]
        written = int(datetime.fromisoformat(author["date"]).timestamp())
        commits.add(entry["sha"])
        origins.add((author["name"], author["email"], written, message.partition("\n")[0].strip()))

    landed, origin = _landed(checkout, merge)
    if merge not in commits and origin not in origins:
        # If the PR was squashed into a new commit, GitHub knows that.
        pulls = api(f"repos/{repository}/commits/{merge}/pulls?per_page=100")
        if number not in {pull["number"] for pull in pulls}:
            raise RejectedError(
                f"GitHub names a commit of another pull request as the merge commit of PR {number}, so this check "
                "cannot tell what the PR changed."
            )
    commit = merge
    while True:
        commit = _git(checkout, "rev-parse", f"{commit}^1")
        when, origin = _landed(checkout, commit)
        if commit not in commits and (when != landed or origin not in origins):
            return commit


def choose_commits(plan: dict[str, Any], checkout: Path) -> None:
    """Add the commits without and with the PR to the plan, and check out the latter."""
    tip = _git(checkout, "rev-parse", "HEAD")
    if plan["state"] == "merged":
        command = ["git", "-C", str(checkout), "merge-base", "--is-ancestor", plan["after"], tip]
        if subprocess.run(command, check=False).returncode:
            raise UnfinishedError(f"The merge commit of this PR is not on the {BRANCH} branch.")
        plan["before"] = before_merge(checkout, plan)
        _git(checkout, "switch", "--quiet", "--detach", plan["after"])
        return
    _git(checkout, "fetch", "--quiet", "--no-tags", "origin", f"refs/pull/{plan['number']}/head")
    plan |= {"before": tip, "head": _git(checkout, "rev-parse", "FETCH_HEAD")}
    command = ["bash", str(MERGE_SCRIPT), plan["before"], plan["head"]]
    merge = subprocess.run(command, check=False, cwd=checkout, capture_output=True, encoding="utf-8")
    if merge.returncode:
        if "does not merge cleanly" not in merge.stderr:
            raise RuntimeError(f"The PR could not be merged: {merge.stderr}")
        raise UnfinishedError(f"This PR conflicts with the current {BRANCH} branch, so there is nothing to build.")
    plan["after"] = merge.stdout.strip()


def without_effect(paths: list[str], specs: list[str]) -> str:
    """Say of which packages the PR changes files, but neither the spec nor the lock file."""
    sources = {match[1] for match in map(SOURCE.match, paths) if match}
    names = sorted(sources - {match[1] for match in map(LOCK.fullmatch, paths) if match} - {*specs})
    if not names:
        return ""
    listed = some_of(list(map(code, names)), MAX_COMPONENTS)
    one = len(names) == 1
    lacking = f"{'its spec' if one else 'their specs'} in `specs/` nor {'its lock file' if one else 'their lock files'}"
    name = names[0] if one else "<name>"
    commands = f"{code(f'azldev comp update -p {name}')} and {code(f'azldev comp render -p {name}')}"
    return (
        f"This PR changes files of {listed}, but neither {lacking}. If {'the' if one else 'a'} package should change, "
        f"run {commands}, because this check and the builds in production only go by these two."
    )


def look_at_files(checkout: Path, before: str, after: str) -> dict[str, Any]:
    """Ask git what the PR changes, because nothing in the PR has an influence on that."""
    paths = _git(checkout, "diff", "--name-only", "--no-renames", "-z", before, after).split("\0")
    specs = sorted({unquote(spec[1]) for spec in map(SPEC.fullmatch, paths) if spec})
    note = without_effect(paths, specs)
    return {
        "changes_azldev": VERSION in paths,
        "changes_channels": CHANNELS in paths,
        "specs": specs,
        "notes": [note] if note else [],
    }


def find_changes(plan: dict[str, Any], checkout: Path, scratch: Path) -> list[dict[str, Any]]:
    """Let azldev compare the two commits in a container.

    This takes the version of azldev that 4.0 names. The PR could name one that sees no changes.
    """

    def run(task: str, *arguments: Path | str, refusal: str = "") -> int:
        status = subprocess.run(["bash", HERE / "container.sh", task, *arguments], check=False).returncode
        if refusal and status == REFUSED:
            raise RejectedError(f"PR {plan['number']} {refusal}, so nothing of it is built.")
        return status

    before, after = plan["before"], plan["after"]
    trusted, output = scratch / "azldev", scratch / "output"
    trusted.mkdir()
    (trusted / VERSION).write_text(_git(checkout, "show", f"{before}:{VERSION}"), encoding="utf-8")
    refusal = f"does not name a version of azldev in {VERSION}"
    if run("version", checkout, refusal=refusal) or run("azldev", trusted):
        raise UnfinishedError("azldev could not be installed. The log of the run says why.")
    if run("changes", checkout, output, before, after, refusal="does not pass the check of where sources come from"):
        raise UnfinishedError(
            "This PR also changes the version of azldev, so this check cannot tell which packages it changes."
            if plan["changes_azldev"]
            else "azldev could not compare the two commits. The log of the run says why."
        )
    return json.loads((output / "changes/changed-components.json").read_text(encoding="utf-8"))


def list_components(number: int, changes: list[dict[str, Any]]) -> dict[str, str]:
    """Read which components azldev sees a change in, and refuse what this check does not cover."""
    components = {
        change["component"]: change["changeType"] for change in changes if change["changeType"] != "unchanged"
    }
    if any(KERNEL.fullmatch(name) for name in components):
        raise RejectedError(f"PR {number} changes the kernel, which this check does not cover.")
    if len(components) > MAX_COMPONENTS:
        raise RejectedError(
            f"PR {number} changes {len(components)} components. This check covers at most {MAX_COMPONENTS}."
        )
    return dict(sorted(components.items()))


def check_specs(specs: list[str], components: dict[str, str]) -> None:
    """Stop if the PR changes a package without azldev noticing it.

    azldev only compares the fingerprints in the lock files, and these come from the PR too.
    """
    if unnoticed := [code(name) for name in specs if name not in components]:
        raise UnfinishedError(
            f"This PR changes the specs of {some_of(unnoticed, MAX_COMPONENTS)}, but azldev sees no change there, "
            "because it only compares lock files. So nothing was checked. If the lock files are out of date, "
            "`azldev comp update` refreshes them."
        )


def main() -> int:
    """Write the plan step by step, because the workflow has to check out the repository in between."""
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("step", choices=("identify", "commits", "components"))
    parser.add_argument("--plan", type=Path, required=True, help="directory of the plan")
    parser.add_argument("--checkout", type=Path)
    args = parser.parse_args()
    path = args.plan / "plan.json"
    plan: dict[str, Any] = {} if args.step == "identify" else json.loads(path.read_text(encoding="utf-8"))

    try:
        if args.step == "identify":
            plan = identify(os.environ["PULL_REQUEST"])
            args.plan.mkdir(parents=True, exist_ok=True)
            set_output("repository", plan["repository"])
            set_output("number", str(plan["number"]))
            set_output("report", "true")
        elif args.step == "commits":
            choose_commits(plan, args.checkout)
            _git(args.checkout, "branch", "--force", "after", plan["after"])
            bundle = (args.plan / "after.bundle").resolve()
            _git(args.checkout, "bundle", "create", "--quiet", str(bundle), f"{plan['before']}..after")
            difference = f"--output={(args.plan / 'change.diff').resolve()}"
            commits = (plan["before"], plan["after"])
            _git(args.checkout, "diff", "--no-color", difference, *commits)
            plan |= look_at_files(args.checkout, *commits)
            set_output("before", plan["before"])
        else:
            with tempfile.TemporaryDirectory() as directory:
                changes = find_changes(plan, args.checkout, Path(directory))
            components = list_components(plan["number"], changes)
            check_specs(plan["specs"], components)
            plan["components"] = components
            set_output("status", "ready" if components else "unchanged")
            if not components:
                text = f"PR {plan['number']} changes no package, so there is nothing to check."
                if plan["changes_channels"]:
                    text += " It changes the repositories that later builds go to, which this check does not cover."
                text = " ".join([text, *plan["notes"]])
                set_output("report", "false")
                # A later step shows this, because the runner obeys no commands in this one.
                set_output("notice", text.replace("`", ""))
                add_summary(text)
    except RejectedError as error:
        # The last step of the job fails with this.
        set_output("rejected", str(error))
        set_output("report", "false")
        add_summary(sentence(str(error)))
        return 0
    except UnfinishedError as error:
        set_output("status", "inconclusive")
        plan["problem"] = str(error)
    path.write_text(json.dumps(plan, indent=1, sort_keys=True), encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
