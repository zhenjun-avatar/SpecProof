"""OpenAI-compatible BYOM client with local JSON audit."""

from __future__ import annotations

import json
import os
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any, Dict, List, Optional


class LLMNotConfigured(RuntimeError):
    pass


class LLMCallError(RuntimeError):
    pass


def resolve_llm_settings(
    *,
    base_url: Optional[str] = None,
    api_key: Optional[str] = None,
    model: Optional[str] = None,
    timeout_s: Optional[float] = None,
) -> Dict[str, Any]:
    resolved_base = (
        (base_url or "").strip()
        or os.environ.get("SPECPROOF_LLM_BASE_URL", "").strip()
        or os.environ.get("OPENAI_BASE_URL", "").strip()
    )
    resolved_key = (
        (api_key or "").strip()
        or os.environ.get("SPECPROOF_LLM_API_KEY", "").strip()
        or os.environ.get("OPENAI_API_KEY", "").strip()
    )
    resolved_model = (
        (model or "").strip()
        or os.environ.get("SPECPROOF_LLM_MODEL", "").strip()
        or os.environ.get("OPENAI_MODEL", "").strip()
        or "gpt-4o-mini"
    )
    timeout = timeout_s
    if timeout is None:
        raw = os.environ.get("SPECPROOF_LLM_TIMEOUT_S", "60").strip() or "60"
        try:
            timeout = float(raw)
        except ValueError:
            timeout = 60.0
    return {
        "base_url": resolved_base.rstrip("/"),
        "api_key": resolved_key,
        "model": resolved_model,
        "timeout_s": float(timeout),
        "configured": bool(resolved_base),
    }


def _chat_url(base_url: str) -> str:
    if base_url.endswith("/chat/completions"):
        return base_url
    if base_url.endswith("/v1"):
        return base_url + "/chat/completions"
    return base_url + "/v1/chat/completions"


def _extract_json_object(text: str) -> Dict[str, Any]:
    raw = (text or "").strip()
    if raw.startswith("```"):
        lines = raw.splitlines()
        if lines and lines[0].startswith("```"):
            lines = lines[1:]
        if lines and lines[-1].strip() == "```":
            lines = lines[:-1]
        raw = "\n".join(lines).strip()
    try:
        data = json.loads(raw)
        if isinstance(data, dict):
            return data
    except json.JSONDecodeError:
        pass
    start = raw.find("{")
    end = raw.rfind("}")
    if start >= 0 and end > start:
        data = json.loads(raw[start : end + 1])
        if isinstance(data, dict):
            return data
    raise LLMCallError("LLM response was not a JSON object")


def _append_audit(audit_path: Optional[Path], record: Dict[str, Any]) -> None:
    if audit_path is None:
        return
    audit_path.parent.mkdir(parents=True, exist_ok=True)
    with audit_path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(record, ensure_ascii=False) + "\n")


class BYOMClient:
    def __init__(
        self,
        *,
        base_url: str,
        api_key: str = "",
        model: str = "gpt-4o-mini",
        timeout_s: float = 60.0,
        audit_path: Optional[Path] = None,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.api_key = api_key
        self.model = model
        self.timeout_s = timeout_s
        self.audit_path = audit_path

    def complete_json(
        self,
        *,
        slot: str,
        system_prompt: str,
        user_payload: Dict[str, Any],
    ) -> Dict[str, Any]:
        if not self.base_url:
            raise LLMNotConfigured("SPECPROOF_LLM_BASE_URL is not set")
        messages: List[Dict[str, str]] = [
            {"role": "system", "content": system_prompt},
            {
                "role": "user",
                "content": json.dumps(user_payload, ensure_ascii=False),
            },
        ]
        body = {
            "model": self.model,
            "temperature": 0,
            "messages": messages,
            "response_format": {"type": "json_object"},
        }
        started = time.time()
        response_text = ""
        status = "error"
        error = ""
        try:
            response_text = self._post(body)
            parsed = _extract_json_object(response_text)
            status = "ok"
            return parsed
        except Exception as exc:
            error = str(exc)
            if "response_format" in error.lower() or "400" in error:
                body.pop("response_format", None)
                try:
                    response_text = self._post(body)
                    parsed = _extract_json_object(response_text)
                    status = "ok"
                    error = ""
                    return parsed
                except Exception as retry_exc:
                    error = str(retry_exc)
                    raise LLMCallError(error) from retry_exc
            raise
        finally:
            _append_audit(
                self.audit_path,
                {
                    "ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                    "slot": slot,
                    "model": self.model,
                    "base_url": self.base_url,
                    "status": status,
                    "elapsed_ms": int((time.time() - started) * 1000),
                    "request": user_payload,
                    "response_text": response_text[:4000],
                    "error": error,
                },
            )

    def _post(self, body: Dict[str, Any]) -> str:
        data = json.dumps(body).encode("utf-8")
        req = urllib.request.Request(
            _chat_url(self.base_url),
            data=data,
            method="POST",
            headers={
                "Content-Type": "application/json",
                "Accept": "application/json",
            },
        )
        if self.api_key:
            req.add_header("Authorization", "Bearer " + self.api_key)
        try:
            with urllib.request.urlopen(req, timeout=self.timeout_s) as resp:
                raw = resp.read().decode("utf-8", errors="replace")
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode("utf-8", errors="replace")[:500]
            raise LLMCallError(f"HTTP {exc.code}: {detail}") from exc
        except urllib.error.URLError as exc:
            raise LLMCallError(f"LLM endpoint unreachable: {exc}") from exc
        payload = json.loads(raw)
        choices = payload.get("choices") or []
        if not choices:
            raise LLMCallError("LLM response missing choices")
        message = choices[0].get("message") or {}
        content = message.get("content")
        if isinstance(content, list):
            content = "".join(
                str(part.get("text", "")) if isinstance(part, dict) else str(part)
                for part in content
            )
        if not content:
            raise LLMCallError("LLM response missing message content")
        return str(content)
