"""Locate the SpecProof engine for Skill scripts in both repo and Linux installs."""

from __future__ import annotations

import os
import sys
from pathlib import Path


def ensure_specproof_importable() -> Path | None:
    """Make `engine` / `rules` importable.

    Search order:
      1. Already importable (wheel / venv / PYTHONPATH)
      2. SPECPROOF_HOME source tree or installed venv site-packages
      3. Walk parents for a SpecProof source checkout
    """
    try:
        import engine  # noqa: F401
        import rules  # noqa: F401

        return None
    except ImportError:
        pass

    candidates: list[Path] = []
    home = os.environ.get("SPECPROOF_HOME", "").strip()
    if home:
        root = Path(home).expanduser().resolve()
        candidates.append(root)
        venv_lib = root / "venv" / "lib"
        if venv_lib.is_dir():
            candidates.extend(sorted(venv_lib.glob("python*/site-packages")))

    here = Path(__file__).resolve()
    candidates.extend(here.parents)

    for cand in candidates:
        if (cand / "engine").is_dir() and (cand / "rules").is_dir():
            path = str(cand)
            if path not in sys.path:
                sys.path.insert(0, path)
            return cand
        if (cand / "engine" / "__init__.py").is_file() or (cand / "engine" / "atpg").is_dir():
            path = str(cand)
            if path not in sys.path:
                sys.path.insert(0, path)
            return cand
    return None
