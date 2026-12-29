# Copyright (c) Microsoft Corporation.
# Licensed under the MIT License.
"""Decide about the pull request (PR) and publish the report.

The workflow uploads the result as JSON between the two steps, so that the report can link to it.
"""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
from typing import Any

import issue
import report
import verdict
from actions import add_summary, annotate, run_url, set_output

RED = {"FAIL", "INCONCLUSIVE"}


def read_plan(path: Path) -> dict[str, Any]:
    """Read what the preparation found out. If it broke off, there is nothing to compare."""
    plan = {"repository": os.environ["PULL_REQUEST_REPOSITORY"], "number": int(os.environ["PULL_REQUEST_NUMBER"])}
    if path.is_file():
        plan |= json.loads(path.read_text(encoding="utf-8"))
    if not plan.get("components"):
        plan.setdefault("problem", "The preparation of the comparison failed. The log of the run says why.")
    return plan


def publish(result: dict[str, Any]) -> None:
    """Write the issue and the summary, and say in one sentence what came out."""
    pull, repository = result["pull_request"], os.environ["GITHUB_REPOSITORY"]
    urls = (run_url(), os.environ["RESULT_URL"])
    # Whoever starts the workflow can do without the AI.
    is_explained = os.environ.get("EXPLAIN") != "false"
    places = ("in a comment on the report issue", "in a comment below") if is_explained else ("", "")
    add_summary(report.write(result, *urls, places[0]))
    outcome = result["result"]
    first_line = issue.marker(pull["repository"], pull["number"])
    text = report.write(result, *urls, places[1])
    entry = issue.publish(repository, first_line, report.title(result), text, is_open=outcome != "PASS")
    set_output("explain", str(is_explained and bool(result["findings"])).lower())
    sentence = f"{outcome}: {result['reason'].replace('`', '')} Report: {entry['html_url']}"
    if outcome in RED:
        # The last step of the job fails with this.
        set_output("failure", sentence)
    else:
        annotate("warning" if outcome == "REVIEW" else "notice", sentence)


def main() -> int:
    """Run one of the two steps."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("step", choices=("decide", "publish"))
    parser.add_argument("--plan", type=Path, help="plan.json")
    parser.add_argument("--comparisons", type=Path, help="directory with the results of both architectures")
    parser.add_argument("--result", type=Path, required=True)
    args = parser.parse_args()

    if args.step == "publish":
        publish(json.loads(args.result.read_text(encoding="utf-8")))
    else:
        result = verdict.decide(read_plan(args.plan), args.comparisons)
        args.result.write_text(json.dumps(result, indent=1), encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
