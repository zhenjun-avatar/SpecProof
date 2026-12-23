"""
Phase 10.1: Pattern-scoped healthy-value recovery for Replay interventions
(`engine/atpg/replay_healthy_value_resolver.py`).

Priority for restoring an X source / violated PI (plan §10.1):
  1. Golden Pattern PI
  2. STIL-declared input value
  3. Golden waveform sample at the relevant time
  4. Deterministic protocol / test-mode constraints

If none yield a definite value, trial 0 then 1 may be offered for
*intervention effectiveness* only — never as a proven correct repair.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
import json
import re
from typing import Dict, List, Optional, Sequence, Tuple

from frontend_passes.atpg_format_adapters import CanonicalScanIR


@dataclass
class HealthyValueResolution:
    signal: str
    value: Optional[int]
    source: str = "UNKNOWN"
    # GOLDEN_PATTERN_PI | STIL | GOLDEN_WAVEFORM | PROTOCOL | REQUEST_DEFAULT | TRIAL_01 | PIN_SEMANTICS
    proven_repair: bool = False
    detail: str = ""
    trial_candidates: List[int] = field(default_factory=list)

    def to_dict(self) -> dict:
        return {
            "signal": self.signal,
            "value": self.value,
            "source": self.source,
            "proven_repair": self.proven_repair,
            "detail": self.detail,
            "trial_candidates": list(self.trial_candidates),
        }


class ReplayHealthyValueResolver:
    """Resolve healthy clamp values without project-name coupling."""

    @classmethod
    def resolve(
        cls,
        signal: str,
        *,
        scan_ir: Optional[CanonicalScanIR] = None,
        stil_path: Optional[Path] = None,
        golden_vcd_path: Optional[Path] = None,
        patterns_json_path: Optional[Path] = None,
        pattern_id: str = "pattern_0",
        pattern_index: int = 0,
        capture_time_hint: Optional[str] = None,
        request_healthy_val: Optional[int] = None,
        violated_pin_type: str = "",
        allow_trial_01: bool = True,
    ) -> HealthyValueResolution:
        sig = (signal or "").strip()
        if not sig:
            return HealthyValueResolution(
                signal="",
                value=None,
                source="UNKNOWN",
                proven_repair=False,
                detail="empty signal",
            )

        # Pin semantics (SE / SET) are deterministic protocol rules — high priority
        # when the diagnosis already classified the pin role.
        pin = (violated_pin_type or "").upper()
        if pin == "SCAN_ENABLE" and scan_ir is not None:
            return HealthyValueResolution(
                signal=sig,
                value=int(scan_ir.scan_enable_active_val),
                source="PROTOCOL",
                proven_repair=True,
                detail="scan_enable_active_val from ScanIR",
            )
        if pin == "ASYNC_SET":
            return HealthyValueResolution(
                signal=sig,
                value=0,
                source="PROTOCOL",
                proven_repair=True,
                detail="async set inactive = 0",
            )

        # 1. Golden Pattern PI
        pi_val = cls._from_golden_pattern_pi(
            sig, patterns_json_path=patterns_json_path, scan_ir=scan_ir, pattern_index=pattern_index
        )
        if pi_val is not None:
            return HealthyValueResolution(
                signal=sig,
                value=pi_val,
                source="GOLDEN_PATTERN_PI",
                proven_repair=True,
                detail=f"patterns.json PI bit for pattern_index={pattern_index}",
            )

        # Also try ScanIR pattern vectors if present.
        pi_val = cls._from_scan_ir_pattern(sig, scan_ir=scan_ir, pattern_id=pattern_id)
        if pi_val is not None:
            return HealthyValueResolution(
                signal=sig,
                value=pi_val,
                source="GOLDEN_PATTERN_PI",
                proven_repair=True,
                detail=f"ScanIR pattern '{pattern_id}' PI",
            )

        # 2. STIL-declared value
        stil_val = cls._from_stil(sig, stil_path=stil_path)
        if stil_val is not None:
            return HealthyValueResolution(
                signal=sig,
                value=stil_val,
                source="STIL",
                proven_repair=True,
                detail=f"STIL Force/Waveform value from {stil_path}",
            )

        # 3. Golden waveform at capture-ish time.
        # Phase 3 §5.5: without an explicit capture_time_hint, "last non-X" may be
        # used for intervention_effective only — never as a proven repair value.
        # Soft (unhinted) wave must not block later proven sources.
        soft_wave: Optional[HealthyValueResolution] = None
        wave_val = cls._from_golden_waveform(
            sig, golden_vcd_path=golden_vcd_path, time_hint=capture_time_hint
        )
        if wave_val is not None:
            hinted = bool(str(capture_time_hint or "").strip())
            wave_res = HealthyValueResolution(
                signal=sig,
                value=wave_val,
                source="GOLDEN_WAVEFORM",
                proven_repair=hinted,
                detail=(
                    f"golden VCD sample at capture_time_hint={capture_time_hint}"
                    if hinted
                    else "golden VCD last non-X (no capture_time_hint) — intervention_effective only"
                ),
            )
            if hinted:
                return wave_res
            soft_wave = wave_res

        # 4. Deterministic protocol / test-mode constraints
        if scan_ir is not None and sig in scan_ir.test_mode_constraints:
            return HealthyValueResolution(
                signal=sig,
                value=int(scan_ir.test_mode_constraints[sig]),
                source="PROTOCOL",
                proven_repair=True,
                detail="ScanIR.test_mode_constraints",
            )

        # Soft wave (no capture_time_hint) is kept for intervention_effective only —
        # do not elevate it via REQUEST_DEFAULT into a proven repair.
        if soft_wave is not None:
            return soft_wave

        # Request default (controller-supplied) is better than blind trial when given.
        if request_healthy_val is not None:
            return HealthyValueResolution(
                signal=sig,
                value=int(request_healthy_val),
                source="REQUEST_DEFAULT",
                proven_repair=True,
                detail="ReplayRequest.healthy_val",
            )

        # Trial 0/1 — intervention effectiveness only.
        if allow_trial_01:
            return HealthyValueResolution(
                signal=sig,
                value=0,
                source="TRIAL_01",
                proven_repair=False,
                detail="No authoritative healthy value; trial 0 then 1 for intervention_effective only",
                trial_candidates=[0, 1],
            )

        return HealthyValueResolution(
            signal=sig,
            value=None,
            source="UNKNOWN",
            proven_repair=False,
            detail="Unable to resolve healthy value",
        )

    @classmethod
    def resolve_many(
        cls,
        signals: Sequence[str],
        **kwargs,
    ) -> Dict[str, HealthyValueResolution]:
        return {s: cls.resolve(s, **kwargs) for s in signals if s}

    # ------------------------------------------------------------------
    # Sources
    # ------------------------------------------------------------------

    @classmethod
    def _load_pi_names(cls, patterns_json_path: Path, data: dict) -> List[str]:
        """Resolve PI name map from patterns.json or sibling ATPG map files."""
        pi_names = list(data.get("pi_names") or [])
        if not pi_names and isinstance(data.get("map"), dict):
            pi_names = list(data["map"].get("pi_names") or [])
        if pi_names:
            return [str(x) for x in pi_names]
        # Separated map layout (e.g. patterns.json + quaigh_map.json).
        parent = patterns_json_path.parent
        for cand_name in (
            "quaigh_map.json",
            "pi_map.json",
            "atpg_map.json",
            "pattern_map.json",
        ):
            cand = parent / cand_name
            if not cand.exists():
                continue
            try:
                mdata = json.loads(cand.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                continue
            names = mdata.get("pi_names") or []
            if not names and isinstance(mdata.get("map"), dict):
                names = mdata["map"].get("pi_names") or []
            if names:
                return [str(x) for x in names]
        return []

    @classmethod
    def _from_golden_pattern_pi(
        cls,
        signal: str,
        *,
        patterns_json_path: Optional[Path],
        scan_ir: Optional[CanonicalScanIR],
        pattern_index: int,
    ) -> Optional[int]:
        if patterns_json_path is None or not patterns_json_path.exists():
            # Common Case-16 sibling layout next to scan_spec / atpg dir.
            return None
        try:
            data = json.loads(patterns_json_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return None
        patterns = data.get("patterns") or data.get("pattern_bits") or []
        pi_names = cls._load_pi_names(patterns_json_path, data)
        if not patterns or not pi_names:
            return None
        if signal not in pi_names:
            return None
        idx = pi_names.index(signal)
        if pattern_index < 0 or pattern_index >= len(patterns):
            pattern_index = 0
        bits = patterns[pattern_index]
        if isinstance(bits, dict):
            bits = bits.get("pi") or bits.get("bits") or ""
        bits = str(bits)
        if idx >= len(bits):
            return None
        ch = bits[idx]
        if ch in ("0", "1"):
            return int(ch)
        return None

    @classmethod
    def _from_scan_ir_pattern(
        cls,
        signal: str,
        *,
        scan_ir: Optional[CanonicalScanIR],
        pattern_id: str,
    ) -> Optional[int]:
        if scan_ir is None:
            return None
        for pat in getattr(scan_ir, "patterns", []) or []:
            pid = getattr(pat, "pattern_id", "") or ""
            if pattern_id and pid and pid != pattern_id and pattern_id not in pid:
                continue
            # Common fields: pi_vector dict or load/pi strings
            pi_map = getattr(pat, "pi_values", None) or getattr(pat, "primary_inputs", None)
            if isinstance(pi_map, dict) and signal in pi_map:
                try:
                    return int(pi_map[signal])
                except (TypeError, ValueError):
                    pass
            break
        return None

    @classmethod
    def _from_stil(cls, signal: str, *, stil_path: Optional[Path]) -> Optional[int]:
        if stil_path is None or not stil_path.exists():
            return None
        try:
            text = stil_path.read_text(encoding="utf-8", errors="ignore")
        except OSError:
            return None
        # Lightweight STIL Force / WaveformChar lookup for a named signal.
        # Prefer explicit `ForceUp` / `ForceDown` or `"sig" = 0/1` assignments.
        pat_force = re.compile(
            rf'["\']?{re.escape(signal)}["\']?\s*(?:=|:)\s*([01]|ForceUp|ForceDown|ForceOff)',
            re.I,
        )
        m = pat_force.search(text)
        if not m:
            # CellConstraints / SignalGroups style: "cio_rx_i" 1;
            m = re.search(
                rf'["\']{re.escape(signal)}["\']\s+([01XxZz])\s*;',
                text,
            )
        if not m:
            return None
        tok = m.group(1).lower()
        if tok in ("1", "forceup"):
            return 1
        if tok in ("0", "forcedown", "forceoff"):
            return 0
        return None

    @classmethod
    def _from_golden_waveform(
        cls,
        signal: str,
        *,
        golden_vcd_path: Optional[Path],
        time_hint: Optional[str],
    ) -> Optional[int]:
        if golden_vcd_path is None or not golden_vcd_path.exists():
            return None
        # Streaming scan of VCD for the leaf signal; take last 0/1 before dump end,
        # or the value at time_hint if provided as integer timestamp.
        try:
            target_time: Optional[int] = None
            if time_hint is not None:
                digits = re.sub(r"[^0-9]", "", str(time_hint))
                if digits:
                    target_time = int(digits)
            code: Optional[str] = None
            leaf = signal.split(".")[-1]
            last_val: Optional[int] = None
            best_val: Optional[int] = None
            cur_t = 0
            with golden_vcd_path.open("r", encoding="utf-8", errors="ignore") as fh:
                for line in fh:
                    line = line.strip()
                    if not line:
                        continue
                    if line.startswith("$var"):
                        # $var wire 1 ! cio_rx_i $end
                        parts = line.split()
                        if len(parts) >= 5 and parts[4] in (signal, leaf):
                            code = parts[3]
                        continue
                    if line.startswith("#"):
                        try:
                            cur_t = int(line[1:].split()[0])
                        except ValueError:
                            pass
                        continue
                    if code is None:
                        continue
                    if line[0] in ("0", "1") and line[1:] == code:
                        last_val = int(line[0])
                        if target_time is None or cur_t <= target_time:
                            best_val = last_val
                    elif line.startswith("b") and code in line:
                        # b0 !  / b1 !
                        m = re.match(rf"b([01xXzZ]+)\s+{re.escape(code)}$", line)
                        if m and m.group(1) in ("0", "1"):
                            last_val = int(m.group(1))
                            if target_time is None or cur_t <= target_time:
                                best_val = last_val
            return best_val if best_val is not None else last_val
        except OSError:
            return None
