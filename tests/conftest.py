"""Shared test configuration: import paths and an isolated corrections log."""

import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent

for path in (str(REPO_ROOT / "src"), str(REPO_ROOT / "editor")):
    if path not in sys.path:
        sys.path.insert(0, path)

import pytest  # noqa: E402
import roster_corrections  # noqa: E402


@pytest.fixture(autouse=True)
def isolated_corrections(tmp_path, monkeypatch):
    """Point the corrections log at a per-test directory."""
    corrections_dir = tmp_path / "corrections"
    corrections_dir.mkdir()
    monkeypatch.setattr(roster_corrections, "CORRECTIONS_DIR", corrections_dir)
    return corrections_dir
