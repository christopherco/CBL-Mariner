# Copyright (c) Microsoft Corporation.
# Licensed under the MIT License.
"""Test kernel package release policy independently from candidate preparation."""

from __future__ import annotations

import runpy
from pathlib import Path

UPDATE_DIR = Path(__file__).resolve().parents[1]
policy = runpy.run_path(str(UPDATE_DIR / "kernel-release-policy.py"))
next_package_release = policy["next_package_release"]


def test_version_change_resets_manual_release() -> None:
    """A new upstream kernel version restarts the manual package release."""
    assert next_package_release("6.18.66.2", "6.18.68.1", 2) == 1


def test_same_version_content_change_increments_manual_release() -> None:
    """A packaging-only change advances the existing manual package release."""
    previous_release = 2
    assert next_package_release("6.18.68.1", "6.18.68.1", previous_release) == previous_release + 1


def test_kconfig_retry_does_not_recompute_package_release() -> None:
    """Internal retry attempts stay within the already prepared candidate."""
    refresh = (UPDATE_DIR / "refresh-kernel-retry.sh").read_text()
    assert "azl_pkgrelease" not in refresh
    assert "kernel-release-policy.py" not in refresh
