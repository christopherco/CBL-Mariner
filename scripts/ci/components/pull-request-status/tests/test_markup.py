# Copyright (c) Microsoft Corporation.
# Licensed under the MIT License.
"""Check that foreign text has no effect on GitHub. The tests of report.py check that for whole documents."""

from __future__ import annotations

import pytest
from markup import QUIET_HOST, inline, quiet


@pytest.mark.parametrize(
    ("text", "shown"),
    [
        ("`a_b` breaks *c*", r"`a_b` breaks \*c\*"),
        ("`#1` but #1", "`#1` but #\u200b1"),
        ("one ` only #1", "one \\` only #\u200b1"),
        ("empty `` pair", r"empty \`\` pair"),
        ("a\n`b\nc`", "a `b c`"),
    ],
)
def test_only_complete_pieces_of_code_take_effect(text: str, shown: str) -> None:
    """Keep the names in a title readable without trusting the rest of it."""
    assert inline(text) == shown


def test_github_links_nothing() -> None:
    """Break up everything that GitHub would turn into a mention or a reference."""
    for text in ("@me", "#1", "gh-1", "o/r#1", "o/r/issues/1", "github.com/o/r/pull/1", "x.y/o/r/discussions/1", "<b>"):
        assert "\u200b" in quiet(text), text
    assert quiet("https://github.com/o/r/issues/1") == f"{QUIET_HOST}/o/r/issues/1", "a link still has to work"
