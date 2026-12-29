# Copyright (c) Microsoft Corporation.
# Licensed under the MIT License.
"""Talk to GitHub through its command-line tool, which reads the token from GH_TOKEN."""

from __future__ import annotations

import json
import os
import subprocess
import time
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from collections.abc import Iterator

ATTEMPTS = 4
PAGE = 100


class NotFoundError(RuntimeError):
    """GitHub does not know what was asked for."""


def call(*arguments: str, text: bytes | None) -> subprocess.CompletedProcess[bytes]:
    """Run the command-line tool."""
    return subprocess.run(["gh", "api", *arguments], check=False, input=text, capture_output=True)


def request(path: str, *options: str, body: object = None, changes: bool | None = None) -> bytes:
    """Call the API. Only requests that change nothing are repeated when they fail."""
    if body is not None:
        options += ("--input=-",)
    if changes is None:
        changes = body is not None
    attempt = 1
    while True:
        result = call(path, *options, text=None if body is None else json.dumps(body).encode())
        if result.returncode == 0:
            return result.stdout
        reason = result.stderr.decode(errors="replace").strip()
        if "(HTTP 404)" in reason:
            raise NotFoundError(f"GitHub does not know {path}: {reason}")
        if changes or attempt == ATTEMPTS:
            raise RuntimeError(f"GitHub refused {path}: {reason}")
        time.sleep(5 * attempt)
        attempt += 1


def api(path: str, *options: str, body: object = None, changes: bool | None = None) -> Any:  # noqa: ANN401 - whatever GitHub returns
    """Call the API and read the JSON that it returns, if any."""
    return json.loads(request(path, *options, body=body, changes=changes) or b"null")


def graphql(query: str, **variables: object) -> dict[str, Any]:
    """Ask for exactly the fields of a query."""
    return api("graphql", body={"query": query, "variables": variables}, changes=False)["data"]


def pages(path: str, key: str = "") -> Iterator[Any]:
    """Go through all entries of a list. Some lists are in a field of the answer."""
    page = 1
    while True:
        answer = api(f"{path}{'&' if '?' in path else '?'}per_page={PAGE}&page={page}")
        entries = answer[key] if key else answer
        yield from entries
        if len(entries) < PAGE:
            return
        page += 1


def repository() -> str:
    """Return the repository that the workflow runs in."""
    return os.environ["GITHUB_REPOSITORY"]


def is_trial() -> bool:
    """Tell whether the workflow was started from another branch than the default one.

    Such a run may be about an unfinished version, so it must not touch real issues and data.
    """
    return os.environ["GITHUB_REF_NAME"] != api(f"repos/{repository()}")["default_branch"]
