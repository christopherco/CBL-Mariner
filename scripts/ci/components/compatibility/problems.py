# Copyright (c) Microsoft Corporation.
# Licensed under the MIT License.
"""Say in the report why a part of the check has no result."""

from __future__ import annotations

from markup import code


class UnfinishedError(Exception):
    """A part of the check could not finish. The message says why, for people who read the report."""


def describe(error: Exception) -> str:
    """Say why something failed. An error that nobody foresaw appears the way Python shows it."""
    return str(error) if isinstance(error, UnfinishedError) else code(f"{type(error).__name__}: {error}")
