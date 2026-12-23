"""Shared argparse for `specproof agent-run`."""

from __future__ import annotations

import argparse
from pathlib import Path


def add_agent_run_parser(subparsers: argparse._SubParsersAction) -> argparse.ArgumentParser:
    parser = subparsers.add_parser(
        "agent-run",
        help="Headless dump intake + diagnosis FSM with optional BYOM JSON slots",
    )
    src = parser.add_mutually_exclusive_group(required=True)
    src.add_argument(
        "--dump-dir",
        type=Path,
        help="Customer dump directory to classify and diagnose",
    )
    src.add_argument(
        "--bundle",
        type=Path,
        help="Existing diagnosis input bundle; skip dump discovery",
    )
    parser.add_argument(
        "-o",
        "--out-dir",
        type=Path,
        default=Path("artifacts/agent_run"),
        help="Work directory for contracts, audit log, and diagnosis reports",
    )
    parser.add_argument("--tag", type=str, default="agent_run")
    parser.add_argument(
        "--llm-base-url",
        type=str,
        default=None,
        help="OpenAI-compatible base URL (or SPECPROOF_LLM_BASE_URL)",
    )
    parser.add_argument(
        "--llm-api-key",
        type=str,
        default=None,
        help="API key for the BYOM endpoint (or SPECPROOF_LLM_API_KEY)",
    )
    parser.add_argument(
        "--llm-model",
        type=str,
        default=None,
        help="Model name for the BYOM endpoint (or SPECPROOF_LLM_MODEL)",
    )
    parser.add_argument(
        "--no-llm",
        action="store_true",
        help="Deterministic intake only; fail closed if a JSON slot is required",
    )
    parser.add_argument(
        "--max-llm-retries",
        type=int,
        default=3,
        help="Maximum LLM JSON retries per slot (default: 3)",
    )
    parser.add_argument(
        "--intake-only",
        action="store_true",
        help="Stop after writing bundle.json; do not run atpg-diagnose",
    )
    parser.add_argument(
        "--verify-replay",
        action="store_true",
        help="Pass --verify-replay through to the diagnosis engine",
    )
    parser.add_argument(
        "--reuse-work",
        action="store_true",
        help="Reuse previously verified dialect/spec contracts in --out-dir",
    )
    return parser
