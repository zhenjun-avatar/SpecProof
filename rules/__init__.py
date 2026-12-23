"""SpecProof versioned rules package (shipped in the wheel)."""

from pathlib import Path

RULES_DIR = Path(__file__).resolve().parent


def rules_dir() -> Path:
    """Return the installed or source-tree rules directory."""
    return RULES_DIR
