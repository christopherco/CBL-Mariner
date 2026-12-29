# Copyright (c) Microsoft Corporation.
# Licensed under the MIT License.
"""Show foreign text in Markdown on GitHub without letting it do anything there.

Titles of pull requests, names, logs and what an agent writes must not break the layout,
mention people or show up on other issues.
"""

from __future__ import annotations

import re

# Links through this host do not show up on the pages that they lead to.
QUIET_HOST = "https://redirect.github.com"
PLAIN_LIMIT = 300


def readable(text: str) -> str:
    """Show text the way a terminal ends up with it: without control characters or old progress bars."""
    text = re.sub(r"\x1b(\[[0-?]*[ -/]*[@-~]|\][^\x07\x1b]*(\x07|\x1b\\)|[ -/]*[0-~])", "", text)
    text = "\n".join(line.rstrip("\r").rsplit("\r", 1)[-1] for line in text.split("\n"))
    return "".join(character for character in text if character in "\n\t" or character.isprintable())


def one_line(text: str) -> str:
    """Join the lines of a text."""
    return " ".join(readable(text).split())


def quiet(text: str) -> str:
    """Keep text from mentioning people, showing up on other issues and containing HTML.

    GitHub recognizes mentions and references even when they are escaped, but not with an
    invisible character in them.
    """

    def defuse(match: re.Match[str]) -> str:
        if match[0][:4].lower() == "http":
            return re.sub(r"^https?://(www\.)?github\.com(?![\w.-])", QUIET_HOST, match[0], flags=re.IGNORECASE)
        return f"{match[0]}\u200b"

    url = r"https?://[^\s<>()\[\]\"'`]+"
    mention = r"(?<![a-z0-9])@(?=[a-z0-9])"
    # The last form works with and without a host in front of it, but not in a complete address.
    reference = r"#(?=\d)|\bgh-(?=\d)|/(?:issues|pull|discussions)/(?=\d)"
    tag = r"<(?=[a-z/!?])(?!https?:)"
    return re.sub(f"{url}|{mention}|{reference}|{tag}", defuse, text, flags=re.IGNORECASE)


def pull_link(name: str, number: int) -> str:
    """Link to a pull request without leaving a trace there."""
    return f"[pull request {number}]({QUIET_HOST}/{name}/pull/{number}) of {name}"


def _short(text: str) -> str:
    """Put text on one line and limit its length."""
    text = one_line(text)
    return f"{text[:PLAIN_LIMIT]} [...]" if len(text) > PLAIN_LIMIT else text


def _escape(text: str) -> str:
    """Keep any Markdown in one line of text from taking effect."""
    return re.sub(r"([\\`*_~\[\]<>&|$])", r"\\\1", quiet(text))


def plain(text: str) -> str:
    """Show text on one line, without any Markdown in it taking effect."""
    return _escape(_short(text))


def split(text: str) -> list[str]:
    """Put text on one line, and take turns between what is outside and what is code between backticks."""
    text = _short(text)
    parts = text.split("`")
    return parts if len(parts) % 2 and all(part.strip() for part in parts[1::2]) else [text]


def inline(text: str, *, in_table: bool = False) -> str:
    """Show text on one line, in which only pieces of code between backticks take effect."""
    parts = split(text)
    # In a table, a bar ends the cell even within code.
    pieces = [part.replace("|", r"\|") if in_table else part for part in parts[1::2]]
    parts[1::2] = [f"`{piece}`" for piece in pieces]
    parts[::2] = map(_escape, parts[::2])
    return "".join(parts)


def code(text: str, language: str) -> str:
    """Put text into a code block that it cannot close."""
    fence = "`" * (max([2, *map(len, re.findall("`+", text))]) + 1)
    return f"{fence}{language}\n{text}\n{fence}"
