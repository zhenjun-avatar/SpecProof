#!/usr/bin/env python3
"""
DFTSkill™ Command-Line Interface (`dftskill_cli.py`).

Primary entrypoint for `dftskill debug`, `dftskill atpg-diagnose`, and
`dftskill agent-run`. Delegates to `specproof_cli:main` while preserving
full backward compatibility.
"""

from specproof_cli import main


if __name__ == "__main__":
    raise SystemExit(main())
