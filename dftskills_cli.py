#!/usr/bin/env python3
"""
DFTSkills™ Command-Line Interface (`dftskills_cli.py`).

Primary entrypoint for `dftskills debug`, `dftskills atpg-diagnose`, and
`dftskills agent-run`. Delegates to `specproof_cli:main` while preserving
full backward compatibility.
"""

from specproof_cli import main


if __name__ == "__main__":
    raise SystemExit(main())
