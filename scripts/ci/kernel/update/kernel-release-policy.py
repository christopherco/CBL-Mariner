# Copyright (c) Microsoft Corporation.
# Licensed under the MIT License.
"""Calculate the manual package release for a changed kernel package."""

from __future__ import annotations


def next_package_release(previous_version: str, target_version: str, previous_release: int) -> int:
    """Return the release for an intentional package-content change."""
    if previous_release < 1:
        raise ValueError("previous_release must be positive")
    return 1 if previous_version != target_version else previous_release + 1
