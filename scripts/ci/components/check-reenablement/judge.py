# Copyright (c) Microsoft Corporation.
# Licensed under the MIT License.
"""Let an independent reviewer decide whether a verified commit may become a pull request.

Run it next to this run's artifacts: agent, probe-* and verify-*. Everything about the
review ends up in review/, which is also where another round starts from.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
ARCHITECTURES = ("x86_64", "aarch64")
RULES = (
    ".github/instructions/patch-review.instructions.md",
    "AGENTS.md",
    "base/comps/AGENTS.md",
    ".agents/skills/azldev-comp-toml",
    ".agents/skills/azldev-overlay-metadata",
    ".agents/skills/azldev-overlays",
)
UPSTREAM_REFERENCE = re.compile(rb"^Upstream-reference: (https://\S+)$", re.MULTILINE)
VERDICTS = {"VERDICT: APPROVE": "approve", "VERDICT: REQUEST CHANGES": "changes"}


def _git(checkout: Path, *args: str) -> bytes:
    """Read from a checkout without running its hooks or diff drivers."""
    return subprocess.run(
        ["git", "-C", checkout, "-c", "core.fsmonitor=false", *args], check=True, stdout=subprocess.PIPE
    ).stdout


def collect(artifacts: Path, checkout: Path, component: str, review: Path) -> None:
    """Gather what the reviewer may see, and nothing about how the agent worked or an earlier round."""
    review.mkdir()
    items = json.loads((artifacts / "agent/agent_output.json").read_text(encoding="utf-8"))["items"]
    pull = next(item for item in items if item["type"] == "create_pull_request")
    (review / "pull-request.md").write_text(f"# {pull['title']}\n\n{pull['body']}\n", encoding="utf-8")
    spec_dir = f"specs/{component[0].lower()}/{component}"
    show = ("show", "--no-ext-diff", "--no-textconv", "HEAD", "--", ".", f":(exclude){spec_dir}/*.patch")
    (review / "commit.patch").write_bytes(_git(checkout, *show))
    for arch in ARCHITECTURES:
        # Only the task's log says why a build failed before its tests, for example
        # because a dependency is missing. There may be no build log at all then.
        logs = [artifacts / f"probe-{arch}" / name for name in ("build/build.log", "task.log")]
        before = b"".join(log.read_bytes() for log in logs if log.exists())
        (review / f"before-{arch}.log").write_bytes(before)
        shutil.copy(artifacts / f"verify-{arch}/build/build.log", review / f"after-{arch}.log")

    for path in (*RULES, f"base/comps/{component}", spec_dir):
        source, target = checkout / path, review / "repo" / path
        target.parent.mkdir(parents=True, exist_ok=True)
        if source.is_dir():
            shutil.copytree(source, target)
        elif source.exists():
            shutil.copy(source, target)


def download_patch(url: str, target: Path) -> None:
    """Save an upstream commit as a patch, or nothing if there is no complete one."""
    options = ("--fail", "--silent", "--location", "--proto", "=https", "--max-time", "30")
    retry = ("--retry", "3", "--retry-all-errors", "--retry-max-time", "60")
    for address in (url, f"{url}.patch"):
        command = ["curl", *options, *retry, "--output", target, "--", address]
        curl_exit = subprocess.run(command, check=False).returncode
        if curl_exit == 0 and re.match(rb"From [0-9a-f]{40}", target.read_bytes()):
            return
    target.unlink(missing_ok=True)


def collect_originals(checkout: Path, review: Path) -> None:
    """Add the upstream commits behind new backports, to compare author, date and content."""
    (review / "upstream").mkdir()
    changed = _git(checkout, "diff", "-z", "--name-only", "--diff-filter=d", "HEAD^", "HEAD", "--", "base/comps")
    for path in filter(None, changed.decode().split("\0")):
        if source := UPSTREAM_REFERENCE.search((checkout / path).read_bytes()):
            download_patch(source[1].decode(), review / "upstream" / Path(path).name)


def ask(review: Path, model: str) -> str:
    """Run the reviewer with tools that can only read and search the review directory."""
    command = [
        "copilot",
        *("--model", model),
        "--reasoning-effort=high",
        "--available-tools=view,glob,grep,rg",  # GPT models get rg, Claude models grep.
        "--disable-builtin-mcps",
        "--no-ask-user",
        "--no-auto-update",
        "--no-custom-instructions",
        "--max-ai-credits=300",
        "--silent",
        *("--prompt", (HERE / "judge.md").read_text(encoding="utf-8")),
    ]
    return subprocess.run(command, cwd=review, check=True, stdout=subprocess.PIPE, text=True, encoding="utf-8").stdout


def read_verdict(answer: str) -> str:
    """Read the last line. Anything but one clear verdict there is an error, never an approval."""
    lines = answer.rstrip().splitlines() or [""]
    if lines[-1] not in VERDICTS or sum(line.startswith("VERDICT:") for line in lines) != 1:
        raise ValueError(f"Expected one verdict on the last line, found: {lines[-1]}")
    return VERDICTS[lines[-1]]


def main() -> int:
    """Review the commit at HEAD of a checkout and publish the verdict to GitHub Actions."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("checkout", type=Path, help="Azure Linux checkout with the proposed commit at HEAD")
    parser.add_argument("--component", required=True)
    parser.add_argument("--model", required=True)
    parser.add_argument("--round", type=int, required=True)
    args = parser.parse_args()

    review = Path("review")
    collect(Path(), args.checkout, args.component, review)
    collect_originals(args.checkout, review)
    # Not printed: the runner would obey workflow commands that the answer quotes.
    answer = ask(review, args.model)
    with Path(os.environ["GITHUB_STEP_SUMMARY"]).open("a", encoding="utf-8") as summary:
        # The answer can quote the package's output. Indented, it cannot add Markdown.
        summary.writelines(f"{line}\n" for line in (f"### Review, round {args.round}", ""))
        summary.writelines(f"    {line}\n" for line in answer.splitlines())
    verdict = read_verdict(answer)

    # Written last, because the reviewer must not learn that there was an earlier round.
    (review / "findings.md").write_text(answer, encoding="utf-8")
    base = _git(args.checkout, "rev-parse", "HEAD^").decode().strip()
    state = {"component": args.component, "base_sha": base, "round": args.round}
    (review / "round.json").write_text(json.dumps(state), encoding="utf-8")
    _git(args.checkout, "branch", "--force", "candidate", "HEAD")
    bundle = (review / "candidate.bundle").resolve()
    _git(args.checkout, "bundle", "create", "--quiet", str(bundle), f"{base}..candidate")
    with Path(os.environ["GITHUB_OUTPUT"]).open("a", encoding="utf-8") as output:
        output.write(f"verdict={verdict}\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
