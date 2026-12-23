"""Rewrite listed shell scripts with Unix LF endings (Windows Write uses CRLF)."""
from pathlib import Path

HERE = Path(__file__).resolve().parent
targets = list(HERE.glob("*.sh")) + list((HERE.parent / "openroad").glob("*.tcl"))
for path in targets:
    data = path.read_bytes().replace(b"\r\n", b"\n").replace(b"\r", b"\n")
    path.write_bytes(data)
    print(f"LF {path.name} ({len(data)} bytes)")
