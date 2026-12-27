# Copyright (c) Microsoft Corporation.
# Licensed under the MIT License.
"""Talk to GitHub: the API, and the outputs and annotations of a workflow run."""

from __future__ import annotations

import json
import os
import subprocess
import time
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from collections.abc import Iterator

ATTEMPTS = 4
PAGE = 100


class NotFoundError(Exception):
    """GitHub does not know what was asked for."""


def api(path: str, *options: str, body: dict[str, Any] | None = None) -> Any:  # noqa: ANN401 - Whatever GitHub returns.
    """Call the GitHub API. Only requests that change nothing are repeated if they fail."""
    command = ["gh", "api", path, *options] + ([] if body is None else ["--input", "-"])
    text = None if body is None else json.dumps(body)
    attempt = 1
    while True:
        result = subprocess.run(command, check=False, input=text, capture_output=True, encoding="utf-8")
        if result.returncode == 0:
            return json.loads(result.stdout or "null")
        if "(HTTP 404)" in result.stderr:
            raise NotFoundError(path)
        if body is not None or attempt == ATTEMPTS:
            raise RuntimeError(f"GitHub refused {path}: {result.stderr.strip()}")
        time.sleep(5 * attempt)
        attempt += 1


def api_list(path: str) -> Iterator[Any]:
    """Go through all pages of a list."""
    page = 1
    while entries := api(f"{path}{'&' if '?' in path else '?'}per_page={PAGE}&page={page}"):
        yield from entries
        if len(entries) < PAGE:
            return
        page += 1


def run_url() -> str:
    """Return the address of the page of this run."""
    server, repository, run = (os.environ[f"GITHUB_{name}"] for name in ("SERVER_URL", "REPOSITORY", "RUN_ID"))
    return f"{server}/{repository}/actions/runs/{run}"


def set_output(name: str, value: str) -> None:
    """Hand a value to later steps and jobs."""
    if "\n" in value:
        raise ValueError(f"The output {name} has several lines")
    with Path(os.environ["GITHUB_OUTPUT"]).open("a", encoding="utf-8") as stream:
        stream.write(f"{name}={value}\n")


def add_summary(text: str) -> None:
    """Add Markdown to the page of the run."""
    with Path(os.environ["GITHUB_STEP_SUMMARY"]).open("a", encoding="utf-8") as stream:
        stream.write(f"{text}\n")


def annotate(level: str, text: str) -> None:
    """Show a sentence at the top of the page of the run, which everybody can read there."""
    escaped = text.replace("%", "%25").replace("\r", "%0D").replace("\n", "%0A")
    print(f"::{level}::{escaped}", flush=True)
