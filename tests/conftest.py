"""Test setup for the umeter.nl integration."""

from __future__ import annotations

import sys
from pathlib import Path

# Make `custom_components` importable when pytest runs from the repo root.
sys.path.insert(0, str(Path(__file__).parent.parent))

pytest_plugins = "pytest_homeassistant_custom_component"
