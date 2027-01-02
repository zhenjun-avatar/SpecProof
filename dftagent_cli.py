#!/usr/bin/env python3
"""
DFTAgent™ Command-Line Interface (`dftagent_cli.py`).

Primary entrypoint for `dftagent debug`, `dftagent atpg-diagnose`, and
`dftagent agent-run`. Delegates to `specproof_cli:main` while preserving
full backward compatibility.
"""

from specproof_cli import main


if __name__ == "__main__":
    raise SystemExit(main())
