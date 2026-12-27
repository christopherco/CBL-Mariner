# Copyright (c) Microsoft Corporation.
# Licensed under the MIT License.
"""Show text from packages and logs in Markdown without letting it do anything there.

GitHub finds mentions of people and links to pull requests everywhere except in code. So
everything that comes from a package, a log or a pull request is shown as code.
"""

from __future__ import annotations

import re

# Words that have no meaning in Markdown and that GitHub does not turn into links. The numbers
# stand for typographic dashes, quotes and dots.
HARMLESS = re.compile(
    r"(?!www\.)(?!.*//)[\w.,:;()'\"/%+=?!\u2013\u2014\u2018\u2019\u201c\u201d\u2026-]*", re.IGNORECASE
)


LINE = 300


def _fence(text: str, shortest: int) -> str:
    """Return more backticks than there are in a row anywhere in a text."""
    return "`" * max([shortest, *(len(run) + 1 for run in re.findall("`+", text))])


def code(text: str) -> str:
    """Show any text as inline code."""
    text = "".join(character if character.isprintable() else " " for character in text).strip() or " "
    fence = _fence(text, 1)
    space = " " if "`" in (text[0], text[-1]) else ""
    return f"{fence}{space}{text}{space}{fence}"


def code_block(text: str, language: str = "text", limit: int = 1000) -> list[str]:
    """Show the first lines of any text as a block of code."""
    lines = ["".join(c if c.isprintable() or c == "\t" else " " for c in line) for line in text.splitlines()]
    left_out = len(lines) - limit
    lines = [line if len(line) <= LINE else f"{line[:LINE]}\u2026" for line in lines[:limit]]
    lines += [f"[{left_out} more lines]"] if left_out > 0 else []
    fence = _fence("\n".join(lines), 3)
    return [f"{fence}{language}", *lines, fence]


def sentence(text: str) -> str:
    """Keep the words and the inline code of a sentence, and show everything else as code too."""
    result = ""
    for index, part in enumerate(re.split(r"`([^`]+)`", text)):
        words = [part] if index % 2 else part.split(" ")
        shown = " ".join(word if HARMLESS.fullmatch(word) and not index % 2 else code(word) for word in words)
        if result.endswith("`") and shown.startswith("`"):
            # The backticks of two pieces of code would run into each other, and set the text free.
            return code(text)
        result += shown
    return result


def cell(text: str) -> str:
    """Keep Markdown from ending the cell of a table."""
    return re.sub(r"\\*\|", "\u00a6", text)
