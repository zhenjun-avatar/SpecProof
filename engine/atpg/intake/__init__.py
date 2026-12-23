"""Customer dump intake: dialect sample, spec validation, dump discovery."""

from engine.atpg.intake.dialect_sample import sample_failure_log
from engine.atpg.intake.dump_discover import classify_dump_dir
from engine.atpg.intake.spec_validate import validate_spec

__all__ = [
    "sample_failure_log",
    "classify_dump_dir",
    "validate_spec",
]
