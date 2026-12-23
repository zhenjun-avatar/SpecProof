"""Local redaction: keep hardware facts on disk, send only bounded summaries."""

from __future__ import annotations

import hashlib
import json
from typing import Any, Dict, List, Sequence

MAX_LINE_CHARS = 200
MAX_HEADER_LINES = 8
MAX_PAYLOAD_CHARS = 8000
SENSITIVE_SUFFIXES = {".v", ".sv", ".vg", ".lib", ".vcd", ".fsdb", ".sdf", ".vg"}


def clip_text(value: Any, limit: int = MAX_LINE_CHARS) -> str:
    text = str(value).replace("\r", " ").replace("\n", " ").strip()
    if len(text) <= limit:
        return text
    return text[: limit - 3] + "..."


def clip_lines(lines: Sequence[Any], *, limit: int = MAX_HEADER_LINES) -> List[str]:
    out: List[str] = []
    for item in list(lines)[:limit]:
        if isinstance(item, dict):
            text = item.get("text", item)
        else:
            text = item
        out.append(clip_text(text))
    return out


def file_fingerprint(path_name: str, size_bytes: int) -> str:
    digest = hashlib.sha256(f"{path_name}:{size_bytes}".encode("utf-8")).hexdigest()
    return digest[:16]


def redact_discovery_files(files: Sequence[Dict[str, Any]]) -> List[Dict[str, Any]]:
    redacted: List[Dict[str, Any]] = []
    for item in files:
        suffix = str(item.get("suffix") or "").lower()
        preview = list(item.get("header_preview") or [])
        if suffix in SENSITIVE_SUFFIXES:
            preview = preview[:1]
        redacted.append(
            {
                "name": item.get("name"),
                "suffix": suffix,
                "size_bytes": item.get("size_bytes"),
                "fingerprint": file_fingerprint(
                    str(item.get("name") or ""),
                    int(item.get("size_bytes") or 0),
                ),
                "role_guess": item.get("role"),
                "header_preview": clip_lines(preview, limit=2 if suffix in SENSITIVE_SUFFIXES else 6),
            }
        )
    return redacted


def bound_payload(payload: Dict[str, Any]) -> Dict[str, Any]:
    encoded = json.dumps(payload, ensure_ascii=False)
    if len(encoded) <= MAX_PAYLOAD_CHARS:
        return payload
    compact = dict(payload)
    compact["truncated"] = True
    compact["note"] = "payload truncated to local redaction budget"
    while len(json.dumps(compact, ensure_ascii=False)) > MAX_PAYLOAD_CHARS and compact:
        key = next(reversed(list(compact.keys())))
        if key in {"slot", "task"}:
            break
        compact.pop(key, None)
    return compact


def redact_text_blob(text: str, *, limit: int = 1200) -> str:
    return clip_text(text, limit=limit)
