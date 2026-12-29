# Copyright (c) Microsoft Corporation.
# Licensed under the MIT License.
"""Configure imports, and replace GitHub."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import github
from samples import FakeGitHub


@pytest.fixture
def fake(monkeypatch: pytest.MonkeyPatch) -> FakeGitHub:
    """Replace GitHub, for a workflow that runs from the default branch."""
    stand_in = FakeGitHub()
    monkeypatch.setattr(github, "call", stand_in.call)
    for name, value in {
        "GITHUB_EVENT_NAME": "schedule",
        "GITHUB_REF_NAME": "main",
        "GITHUB_REPOSITORY": "owner/fork",
        "GITHUB_RUN_ATTEMPT": "2",
        "GITHUB_RUN_ID": "1",
    }.items():
        monkeypatch.setenv(name, value)
    return stand_in
