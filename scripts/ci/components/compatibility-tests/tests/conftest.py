# Copyright (c) Microsoft Corporation.
# Licensed under the MIT License.
"""Configure imports for tests of the helpers."""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
