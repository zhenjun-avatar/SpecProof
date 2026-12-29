"""
Self-Contained Interactive Web UI Report & Digital Waveform Viewer (`engine/atpg/report/html_report.py`).

Generates a zero-CDN, offline-capable single HTML5 file (`atpg_diagnosis_<tag>.html`)
that presents SpecProof ATPG diagnosis results cleanly and concisely, including:
  1. Executive Verdict Bar: Module, Mode, L0-L5 Evidence Grade, Explanation Coverage, Summary
  2. Interactive HTML5 Canvas Digital Waveform Viewer parsed directly from real `.vcd`
     (with Zoom, Pan/Scroll, Hover Crosshair Value Readout, Failure Timestamp Marker,
     Signal Filter, `0/1/X/Z` color-coding, and Original vs. Replay-Fix waveform switching)
  3. Focused Root-Cause Proof & Failure Coordinates Card (DFT Boundary / SAT / X-Origin /
     EDT MaxSAT / X-Storm Timing Anchor)
  4. Evidence Dimensions, Replay 3-Pass Loop (`orig -> fix -> restore`), and Copyable Remediations
"""

from __future__ import annotations

import json
from pathlib import Path
import re
from typing import Any, Dict, List, Mapping, Optional, Sequence, Set, Tuple


# ---------------------------------------------------------------------------
# Streaming VCD Waveform Extractor for Web UI
# ---------------------------------------------------------------------------


def _select_priority_signals(report: Mapping[str, Any]) -> Tuple[List[str], Set[str]]:
    """
    Choose the highest-signal-to-noise set of nets from the diagnosis report so the
    waveform viewer opens immediately focused on clocks, controls, root cause, and broken chain.
    Returns `(ordered_priority_names, root_cause_highlight_set)`.
    """
    ordered: List[str] = []
    highlighted: Set[str] = set()

    def _add(name: Any, *, highlight: bool = False) -> None:
        if not isinstance(name, str):
            return
        s = name.strip()
        if not s:
            return
        leaf = s.split(".")[-1].split("/")[-1]
        if leaf and leaf not in ordered:
            ordered.append(leaf)
        if highlight and leaf:
            highlighted.add(leaf)

    # 1. Clocks & global scan controls
    ir_sum = report.get("canonical_ir_summary") or {}
    if isinstance(ir_sum, dict):
        for k in ("shift_clock", "capture_clock", "scan_enable_signal", "async_reset_signal"):
            _add(ir_sum.get(k))

    # 2. Primary violated net / DFT boundary / X-storm / shift root cause (highlighted!)
    b_viol = report.get("dft_boundary_primary_violation")
    if isinstance(b_viol, dict):
        _add(b_viol.get("violated_net"), highlight=True)
        for f in b_viol.get("root_cause_factors") or []:
            _add(f, highlight=True)

    sb = report.get("shift_broken_analysis")
    if isinstance(sb, dict):
        _add(sb.get("violated_net"), highlight=True)

    cx = report.get("capture_x_mismatch_analysis")
    if isinstance(cx, dict):
        for r in cx.get("root_x_sources") or []:
            if isinstance(r, dict):
                _add(r.get("signal"), highlight=True)

    xs = report.get("x_storm_origin_anchor")
    if isinstance(xs, dict) and xs.get("anchored"):
        _add(xs.get("root_rtl_signal"), highlight=True)

    iplan = report.get("intervention_plan")
    if isinstance(iplan, dict):
        for t in iplan.get("target_objects") or []:
            _add(t, highlight=True)

    # 3. Failure coordinates broken cell
    fc = report.get("failure_coordinates")
    if isinstance(fc, dict):
        _add(fc.get("broken_cell_rtl_signal"), highlight=True)

    return ordered, highlighted


def extract_vcd_waveform_for_ui(
    vcd_path: Path,
    *,
    priority_signals: Sequence[str] = (),
    highlighted_signals: Optional[Set[str]] = None,
    max_signals: int = 24,
    max_transitions_per_signal: int = 600,
) -> Dict[str, Any]:
    """
    Stream-parse a `.vcd` file and extract compact `(time, value)` transition arrays
    for the Web UI Canvas waveform renderer.
    """
    path = Path(vcd_path)
    if not path.exists() or not path.is_file():
        return {"available": False, "signals": [], "end_time": 0, "timescale": "1ns"}

    highlighted = set(highlighted_signals or ())
    prio_list = list(priority_signals)
    prio_rank = {name: idx for idx, name in enumerate(prio_list)}

    timescale = "1ns"
    scope_stack: List[str] = []
    # id_code -> list of (leaf_name, full_path, width)
    id_to_meta: Dict[str, Tuple[str, str, int]] = {}
    all_vars: List[Tuple[str, str, str, int]] = []  # (id_code, leaf, full_path, width)

    var_re = re.compile(r"^\$var\s+\S+\s+(\d+)\s+(\S+)\s+(\S+)(?:\s+\[[^\]]+\])?\s+\$end")
    scope_re = re.compile(r"^\$scope\s+\S+\s+(\S+)\s+\$end")

    # Pass 1: Read header (`$enddefinitions`)
    header_done = False
    in_timescale = False
    with path.open("r", encoding="utf-8", errors="ignore") as fh:
        for raw_line in fh:
            line = raw_line.strip()
            if not line:
                continue
            if in_timescale:
                if "$end" in line:
                    ts_tok = line.replace("$end", "").strip()
                    if ts_tok:
                        timescale = ts_tok
                    in_timescale = False
                else:
                    timescale = line
                continue
            if line.startswith("$timescale"):
                rest = line[len("$timescale") :].replace("$end", "").strip()
                if rest:
                    timescale = rest
                else:
                    in_timescale = True
                continue
            sm = scope_re.match(line)
            if sm:
                scope_stack.append(sm.group(1))
                continue
            if line.startswith("$upscope"):
                if scope_stack:
                    scope_stack.pop()
                continue
            vm = var_re.match(line)
            if vm:
                width = int(vm.group(1))
                id_code = vm.group(2)
                leaf = vm.group(3)
                full_p = ".".join(scope_stack + [leaf]) if scope_stack else leaf
                if id_code not in id_to_meta:
                    id_to_meta[id_code] = (leaf, full_p, width)
                    all_vars.append((id_code, leaf, full_p, width))
                continue
            if "$enddefinitions" in line:
                header_done = True
                break

    if not header_done or not all_vars:
        return {"available": False, "signals": [], "end_time": 0, "timescale": timescale}

    # Rank signals: priority/highlighted first, then clocks/controls, then scan ports/cells, then others
    def _signal_role(leaf: str) -> Tuple[int, str]:
        lo = leaf.lower()
        if leaf in highlighted:
            return (0, "root")
        if leaf in prio_rank:
            return (1, "priority")
        if any(k in lo for k in ("clk", "clock", "occ_")):
            return (2, "clock")
        if any(k in lo for k in ("scan_enable", "se_", "rst", "reset", "xmask", "wir_", "sib", "pkt_valid")):
            return (3, "control")
        if any(k in lo for k in ("scan_in", "scan_out", "edt_si", "edt_so", "_cell", "_q")):
            return (4, "scan")
        return (5, "other")

    ranked = sorted(
        all_vars,
        key=lambda item: (
            _signal_role(item[1])[0],
            prio_rank.get(item[1], 10000),
            item[1],
        ),
    )
    selected = ranked[:max_signals]
    selected_ids = {item[0] for item in selected}

    # Pass 2: Stream value changes for selected IDs only
    transitions: Dict[str, List[List[Any]]] = {item[0]: [] for item in selected}
    cur_time = 0
    end_time = 0
    in_body = False

    with path.open("r", encoding="utf-8", errors="ignore") as fh:
        for raw_line in fh:
            line = raw_line.strip()
            if not line:
                continue
            if not in_body:
                if "$enddefinitions" in line:
                    in_body = True
                continue
            if line.startswith("#"):
                try:
                    cur_time = int(line[1:].strip())
                    if cur_time > end_time:
                        end_time = cur_time
                except ValueError:
                    pass
                continue
            if line.startswith("$"):
                continue
            c0 = line[0]
            if c0 in ("0", "1", "x", "X", "z", "Z"):
                id_code = line[1:].strip()
                if id_code in selected_ids:
                    arr = transitions[id_code]
                    val = c0.upper()
                    if len(arr) < max_transitions_per_signal:
                        if not arr or arr[-1][1] != val:
                            arr.append([cur_time, val])
            elif c0 in ("b", "B", "r", "R"):
                parts = line[1:].split()
                if len(parts) == 2:
                    val, id_code = parts[0].upper(), parts[1]
                    if id_code in selected_ids:
                        arr = transitions[id_code]
                        if len(arr) < max_transitions_per_signal:
                            if not arr or arr[-1][1] != val:
                                arr.append([cur_time, val])

    sig_payload: List[Dict[str, Any]] = []
    for id_code, leaf, full_p, width in selected:
        _, role = _signal_role(leaf)
        sig_payload.append(
            {
                "name": leaf,
                "path": full_p,
                "width": width,
                "role": role,
                "highlighted": leaf in highlighted,
                "transitions": transitions[id_code],
            }
        )

    return {
        "available": True,
        "file_name": path.name,
        "timescale": timescale,
        "end_time": max(end_time, 1),
        "total_vcd_signals": len(all_vars),
        "displayed_signals": len(sig_payload),
        "signals": sig_payload,
    }


# ---------------------------------------------------------------------------
# HTML5 Self-Contained Dashboard Generator
# ---------------------------------------------------------------------------


def _resolve_replay_fix_vcd(output_dir: Path, report: Mapping[str, Any]) -> Optional[Path]:
    rv = report.get("replay_verification")
    if not isinstance(rv, dict):
        return None
    cands = sorted(output_dir.glob("replay_fix_*.vcd"))
    return cands[0] if cands else None


def _find_net_driver_line(netlist_path: Optional[Path], target_net: str) -> Tuple[str, Optional[int], str]:
    """Locate the exact file, 1-based line number, and statement driving `target_net` in the netlist."""
    if not netlist_path or not target_net:
        return "", None, ""
    p = Path(netlist_path)
    if not p.exists() or not p.is_file():
        return "", None, ""
    try:
        lines = p.read_text(encoding="utf-8", errors="ignore").splitlines()
    except OSError:
        return "", None, ""

    esc_net = re.escape(target_net)
    assign_re = re.compile(rf"^\s*assign\s+{esc_net}\s*=\s*.+;")
    nba_re = re.compile(rf"^\s*{esc_net}\s*<=\s*.+;")
    for idx, ln in enumerate(lines, start=1):
        if assign_re.search(ln):
            return p.name, idx, ln.rstrip()
    for idx, ln in enumerate(lines, start=1):
        if nba_re.search(ln):
            return p.name, idx, ln.rstrip()
    return p.name, None, ""


def _synthesize_rtl_patch(
    report: Mapping[str, Any],
    netlist_path: Optional[Path],
) -> Dict[str, Any]:
    """
    Deterministically locate the offending line in `netlist_path` and synthesize a
    clear Before -> After unified diff patch for the Web UI.
    """
    b_viol = report.get("dft_boundary_primary_violation")
    sb = report.get("shift_broken_analysis")
    fc = report.get("failure_coordinates") or {}
    ir_sum = report.get("canonical_ir_summary") or {}
    se_sig = str(ir_sum.get("scan_enable_signal") or "scan_enable_1")

    target_net = ""
    kind = ""
    if isinstance(b_viol, dict) and b_viol.get("violated_net"):
        target_net = str(b_viol.get("violated_net") or "")
        kind = str(b_viol.get("kind") or "").upper()
    elif isinstance(sb, dict) and sb.get("violated_net"):
        target_net = str(sb.get("violated_net") or "")
        kind = str(sb.get("violated_pin_type") or "").upper()

    fname, lineno, before_line = _find_net_driver_line(netlist_path, target_net)
    after_line = ""

    if before_line and target_net:
        indent = before_line[: len(before_line) - len(before_line.lstrip())]
        if kind == "OCC_CLOCK_BURST":
            # Detect stateful OCC latch signal in the same file if present
            fast_lat = ""
            fast_clk = "pll_fast_clk"
            if netlist_path and Path(netlist_path).exists():
                ntxt = Path(netlist_path).read_text(encoding="utf-8", errors="ignore")
                m_lat = re.search(r"\breg\s+(\w+fast_en_lat_q)\b", ntxt)
                if m_lat:
                    fast_lat = m_lat.group(1)
                m_fc = re.search(r"\binput\s+(?:wire\s+)?(\w*fast_clk\w*)\b", ntxt)
                if m_fc:
                    fast_clk = m_fc.group(1)
            if fast_lat:
                # Preserve existing slow-clock term and restore fast-clock latch branch
                slow_branch = before_line.strip().rstrip(";").split("=", 1)[-1].strip()
                after_line = f"{indent}assign {target_net} = {slow_branch} | ({fast_lat} & {fast_clk});"
            elif ": 1'b0;" in before_line:
                after_line = before_line.replace(": 1'b0;", f": {fast_clk};")
        elif kind in ("CLOCK_GATING", "CLOCK"):
            m_icg = re.match(rf"^(\s*assign\s+{re.escape(target_net)}\s*=\s*)(\w+)\s*&\s*(\w+)\s*;", before_line)
            if m_icg:
                after_line = f"{m_icg.group(1)}{m_icg.group(2)} & ({m_icg.group(3)} | {se_sig});"
        elif kind == "SPATIAL_COMPACTOR":
            # e.g. `assign masked_int_c1_so = xmask_c1 & 1'b0;` -> `xmask_c1 & int_c1_so;`
            m_tap = re.match(rf"^(\s*assign\s+{re.escape(target_net)}\s*=\s*)(\w+)\s*&\s*1'b[01]\s*;", before_line)
            if m_tap:
                chain_so = target_net[len("masked_") :] if target_net.startswith("masked_") else "chain_so"
                after_line = f"{m_tap.group(1)}{m_tap.group(2)} & {chain_so};"
        elif kind in ("IEEE_1500_WRAPPER", "IEEE_1687_IJTAG"):
            exp_v = int(b_viol.get("expected_value") if isinstance(b_viol, dict) and b_viol.get("expected_value") is not None else 1)
            after_line = re.sub(r"1'b[01]", f"1'b{exp_v}", before_line, count=1)
        elif kind == "SSN_PACKET_DEMUX":
            after_line = re.sub(r"=\s*1'b0\s*;", f"= {se_sig};", before_line, count=1)

    diff_text = ""
    if fname and before_line and after_line and after_line != before_line:
        ln_tag = f"@@ -{lineno},1 +{lineno},1 @@" if lineno else "@@ -1,1 +1,1 @@"
        diff_text = (
            f"--- a/{fname}\n"
            f"+++ b/{fname}\n"
            f"{ln_tag}\n"
            f"-{before_line}\n"
            f"+{after_line}\n"
        )

    return {
        "available": bool(diff_text),
        "file": fname,
        "line": lineno,
        "target_net": target_net,
        "before_line": before_line,
        "after_line": after_line,
        "unified_diff": diff_text,
    }


def _build_fix_guidance(
    report: Mapping[str, Any],
    *,
    netlist_path: Optional[Path] = None,
) -> Dict[str, Any]:
    """
    Synthesize concise, concrete 'How to Fix' engineering guidance directly from
    the proven root-cause artifacts (zero IP hardcoding).
    """
    b_viol = report.get("dft_boundary_primary_violation")
    sb = report.get("shift_broken_analysis")
    cx = report.get("capture_x_mismatch_analysis")
    ed = report.get("edt_compression_analysis")
    xa = report.get("x_storm_origin_anchor")
    fc = report.get("failure_coordinates") or {}
    rv = report.get("replay_verification") or {}

    title = "Inspect diagnosed root cause and re-verify"
    steps: List[str] = []

    if isinstance(b_viol, dict) and b_viol.get("violated_net"):
        kind = str(b_viol.get("kind") or "").upper()
        vnet = str(b_viol.get("violated_net") or "")
        inst = str(b_viol.get("instance_name") or "")
        exp_v = b_viol.get("expected_value")
        obs_v = b_viol.get("observed_value")
        if kind == "OCC_CLOCK_BURST":
            title = f"Fix OCC fast capture pulse gating on '{vnet}'"
            steps = [
                f"In OCC '{inst or vnet}', verify the fast-clock mux/enable path drives '{vnet}' during capture (SE=0) rather than gating to 0.",
                f"Confirm OCC condition bits / SE synchronizer warmup cycles allow {exp_v} capture pulse(s) (currently observed {obs_v}).",
                "Re-run ATPG pattern simulation or DRC after restoring the OCC fast-clock gate.",
            ]
        elif kind == "IEEE_1500_WRAPPER":
            title = f"Restore IEEE 1500 INTEST mode on '{vnet}'"
            steps = [
                f"Drive wrapper control '{vnet}' to {exp_v} (INTEST active) instead of {obs_v} (bypass/stuck) during scan shift & capture.",
                "Verify WIR shift/update sequence in the test procedure / STIL initialization block.",
            ]
        elif kind == "IEEE_1687_IJTAG":
            title = f"Open IJTAG SIB segment controlling '{vnet}'"
            steps = [
                f"Program the IJTAG SIB register so '{vnet}' asserts to {exp_v} (currently {obs_v}) before scan chain access.",
                "Verify ICL/PDL setup vectors open the SIB path prior to ATPG shift cycles.",
            ]
        elif kind == "SSN_PACKET_DEMUX":
            title = f"Restore SSN packet-valid / virtual-SE gating on '{vnet}'"
            steps = [
                f"Ensure SSH node '{inst or vnet}' keeps '{vnet}' asserted during active scan shift slots.",
                "Check SSN packet slot_offset / slot_stride and bus synchronization configuration.",
            ]
        elif kind == "SPATIAL_COMPACTOR":
            title = f"Fix EDT compactor tap / X-mask gating on '{vnet}'"
            steps = [
                f"Repair the stuck gate or wrong polarity on compactor tap '{vnet}' so internal scan-out propagates when X-mask is enabled.",
                "Verify per-chain X-mask enable polarity in the EDT compactor RTL and TCD.",
            ]
    elif isinstance(sb, dict) and sb.get("violated_net"):
        ptype = str(sb.get("violated_pin_type") or "").upper()
        vnet = str(sb.get("violated_net") or "")
        cell_sig = str(fc.get("broken_cell_rtl_signal") or "")
        if ptype in ("CLOCK_GATING", "CLOCK"):
            title = f"Add scan_enable bypass to ICG '{vnet}'"
            steps = [
                f"Connect test/scan enable (TE/SE) to the ICG driving '{vnet}' (e.g. `assign {vnet} = clk & (func_en | scan_enable);`).",
                "Verify the ICG stays ungated throughout all shift cycles even when functional enable is 0.",
            ]
        elif ptype == "HOLD_SLIPPAGE":
            title = f"Insert negative-level lockup latch before '{cell_sig or vnet}'"
            steps = [
                f"Insert a negedge/low-level lockup latch between the upstream clock domain and '{cell_sig or vnet}' to prevent 1-bit shoot-through.",
                "Re-run scan-chain stitching / STA hold check across the clock-domain crossing.",
            ]
        elif ptype in ("RESET", "ASYNC_RESET", "SET"):
            title = f"Constrain async control '{vnet}' inactive during scan shift"
            steps = [
                f"Hold '{vnet}' at its inactive level throughout scan shift in test_mode / STIL procedure.",
                f"Check for glitches or missing test-mode override logic in the fan-in cone of '{vnet}'.",
            ]
        elif ptype in ("SCAN_ENABLE", "ENV_SE"):
            title = f"Keep scan enable '{vnet}' asserted during all shift cycles"
            steps = [
                f"Fix the testbench / control cone drop on '{vnet}' so it stays active across every shift clock edge.",
            ]
        else:
            title = f"Fix scan shift defect on '{vnet}'"
            steps = [
                f"Inspect '{vnet}' (cell '{cell_sig}') for stuck-at, wrong scan-mux select, or chain order/polarity mismatch.",
            ]
    elif isinstance(xa, dict) and xa.get("anchored"):
        r_sig = str(xa.get("root_rtl_signal") or xa.get("root_instance") or "")
        w_kind = str(xa.get("warning_kind") or "TIMING")
        title = f"Fix {w_kind} timing violation on '{r_sig}' to stop X-storm"
        steps = [
            f"Eliminate the {w_kind} violation on '{r_sig}' (earliest X-storm origin at T={xa.get('earliest_warning_time_ns')}ns).",
            "Adjust shift/capture clock skew, add hold buffers/lockup latch, or tighten STA timing constraint on this path.",
        ]
    elif isinstance(cx, dict) and cx.get("root_x_sources"):
        xsigs = [str(r.get("signal") or "") for r in cx.get("root_x_sources") or [] if isinstance(r, dict) and r.get("signal")]
        title = f"Bound or mask root X-source(s): {', '.join(xsigs[:3])}"
        steps = [
            f"Add X-bounding logic (test_mode clamp) or ATPG X-masking on {', '.join(xsigs[:3])}.",
            "Verify SRAM/blackbox outputs or uninitialized PIs are constrained during capture.",
        ]
    elif isinstance(ed, dict) and ed.get("maxsat_candidate_internal_chains"):
        top = ed["maxsat_candidate_internal_chains"][0]
        chs = top.get("internal_chains") or []
        title = f"Repair faulty internal scan chain(s): {', '.join(str(c) for c in chs)}"
        steps = [
            f"Inspect isolated internal chain(s) {chs} ({top.get('faulty_cells') or []}) for stuck-at or compactor tap defects.",
            "Alternatively mask the faulty chain temporarily via EDT X-mask to confirm remaining chains pass.",
        ]

    verified_snippet = ""
    if isinstance(rv, dict) and rv.get("replay_passed"):
        mod_p = Path(str(rv.get("intervention_module_path") or ""))
        if mod_p.exists() and mod_p.is_file():
            raw_sv = mod_p.read_text(encoding="utf-8", errors="ignore").strip()
            if raw_sv:
                verified_snippet = raw_sv

    return {
        "title": title,
        "steps": steps,
        "rtl_patch": _synthesize_rtl_patch(report, netlist_path),
        "verified_fix_snippet": verified_snippet,
    }


def build_atpg_html_report(
    report: Mapping[str, Any],
    *,
    tag: str,
    vcd_path: Optional[Path] = None,
    replay_fix_vcd_path: Optional[Path] = None,
    netlist_path: Optional[Path] = None,
) -> str:
    """Build a concise, clean, interactive offline HTML5 Web UI report with embedded waveform data."""
    prio_sigs, hl_sigs = _select_priority_signals(report)

    orig_wave = (
        extract_vcd_waveform_for_ui(
            vcd_path, priority_signals=prio_sigs, highlighted_signals=hl_sigs
        )
        if (vcd_path is not None and Path(vcd_path).exists())
        else {"available": False, "signals": [], "end_time": 0, "timescale": "1ns"}
    )
    fix_wave = (
        extract_vcd_waveform_for_ui(
            replay_fix_vcd_path, priority_signals=prio_sigs, highlighted_signals=hl_sigs
        )
        if (replay_fix_vcd_path is not None and Path(replay_fix_vcd_path).exists())
        else {"available": False, "signals": [], "end_time": 0, "timescale": "1ns"}
    )

    fc = report.get("failure_coordinates") or {}
    ucc = fc.get("unified_compare_coordinate") or {} if isinstance(fc, dict) else {}
    fail_ts = ucc.get("physical_timestamp") if isinstance(ucc, dict) else None
    if fail_ts is None:
        # Fallback: first X timestamp in highlighted signals
        for s in orig_wave.get("signals") or []:
            if s.get("highlighted"):
                for t_val, v_str in s.get("transitions") or []:
                    if "X" in str(v_str):
                        fail_ts = t_val
                        break
            if fail_ts is not None:
                break

    ui_payload = {
        "tag": tag,
        "module": report.get("module") or "unknown",
        "vendor_tool": report.get("vendor_tool") or "Generic",
        "diagnosed_mode": report.get("diagnosed_mode") or "unknown",
        "status": report.get("status") or "UNKNOWN",
        "admission_status": report.get("admission_status") or "UNKNOWN",
        "evidence_status": report.get("evidence_status") or "",
        "evidence_grade": report.get("evidence_grade") or "N/A",
        "evidence_grade_level": report.get("evidence_grade_level"),
        "explanation_coverage": report.get("explanation_coverage"),
        "explained_mismatches": report.get("explained_mismatches"),
        "total_mismatches": report.get("total_mismatches"),
        "production_summary": report.get("production_summary") or report.get("root_cause_summary") or "",
        "root_cause_summary": report.get("root_cause_summary") or "",
        "failure_coordinates": fc,
        "failure_timestamp": fail_ts,
        "evidence_dimensions": report.get("evidence_dimensions") or {},
        "dft_boundary_primary_violation": report.get("dft_boundary_primary_violation"),
        "shift_broken_analysis": report.get("shift_broken_analysis"),
        "capture_x_mismatch_analysis": report.get("capture_x_mismatch_analysis"),
        "edt_compression_analysis": report.get("edt_compression_analysis"),
        "x_storm_origin_anchor": report.get("x_storm_origin_anchor"),
        "replay_verification": report.get("replay_verification"),
        "fix_guidance": _build_fix_guidance(report, netlist_path=netlist_path),
        "remediation_actions": report.get("remediation_actions") or [],
        "verification_checklist": (report.get("evidence_verification") or {}).get("verification_checklist") or [],
        "provenance": report.get("specproof_provenance") or {},
        "waveforms": {
            "orig": orig_wave,
            "fix": fix_wave,
        },
    }

    safe_json = json.dumps(ui_payload, default=str).replace("</", "<\\/")

    return f"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="UTF-8" />
<meta name="viewport" content="width=device-width, initial-scale=1.0" />
<title>SpecProof&trade; ATPG Simulation Debug — {tag}</title>
<style>
  :root {{
    --bg: #0b1020;
    --surface: #12192d;
    --surface-2: #18223a;
    --border: #263352;
    --text: #e6edf7;
    --muted: #8fa1c2;
    --accent: #38bdf8;
    --ok: #22c55e;
    --warn: #f59e0b;
    --err: #f43f5e;
    --mono: ui-monospace, SFMono-Regular, Menlo, Consolas, "Liberation Mono", monospace;
    --sans: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, "Helvetica Neue", Arial, sans-serif;
  }}
  * {{ box-sizing: border-box; }}
  body {{
    margin: 0;
    background: var(--bg);
    color: var(--text);
    font-family: var(--sans);
    font-size: 14px;
    line-height: 1.5;
  }}
  .wrap {{ max-width: 1420px; margin: 0 auto; padding: 20px 24px 40px; }}
  header {{
    display: flex; flex-wrap: wrap; align-items: center; justify-content: space-between;
    gap: 12px; padding-bottom: 16px; border-bottom: 1px solid var(--border);
  }}
  .brand {{ display: flex; align-items: center; gap: 10px; }}
  .brand h1 {{ margin: 0; font-size: 18px; font-weight: 600; letter-spacing: 0.2px; }}
  .brand .sub {{ color: var(--muted); font-family: var(--mono); font-size: 12px; }}
  .pills {{ display: flex; flex-wrap: wrap; gap: 8px; align-items: center; }}
  .pill {{
    display: inline-flex; align-items: center; gap: 6px;
    padding: 4px 10px; border-radius: 999px; font-size: 12px; font-weight: 600;
    border: 1px solid var(--border); background: var(--surface-2); font-family: var(--mono);
  }}
  .pill.ok {{ border-color: rgba(34,197,94,.45); color: #86efac; background: rgba(34,197,94,.12); }}
  .pill.warn {{ border-color: rgba(245,158,11,.45); color: #fcd34d; background: rgba(245,158,11,.12); }}
  .pill.err {{ border-color: rgba(244,63,94,.45); color: #fda4af; background: rgba(244,63,94,.12); }}
  .pill.info {{ border-color: rgba(56,189,248,.45); color: #7dd3fc; background: rgba(56,189,248,.12); }}

  .summary-banner {{
    margin-top: 16px; padding: 14px 18px; border-radius: 10px;
    background: linear-gradient(135deg, rgba(56,189,248,.08), rgba(18,25,45,.95));
    border: 1px solid var(--border);
  }}
  .summary-banner .label {{ font-size: 11px; text-transform: uppercase; letter-spacing: 0.8px; color: var(--accent); font-weight: 700; }}
  .summary-banner .text {{ margin-top: 4px; font-size: 14px; color: var(--text); }}

  .kpi-row {{
    display: grid; grid-template-columns: repeat(auto-fit, minmax(180px, 1fr));
    gap: 12px; margin-top: 14px;
  }}
  .kpi {{
    background: var(--surface); border: 1px solid var(--border); border-radius: 10px; padding: 12px 14px;
  }}
  .kpi .k {{ font-size: 11px; color: var(--muted); text-transform: uppercase; letter-spacing: 0.5px; }}
  .kpi .v {{ margin-top: 4px; font-size: 16px; font-weight: 600; font-family: var(--mono); }}

  .card {{
    background: var(--surface); border: 1px solid var(--border); border-radius: 12px;
    margin-top: 16px; overflow: hidden;
  }}
  .card-hd {{
    display: flex; flex-wrap: wrap; align-items: center; justify-content: space-between; gap: 10px;
    padding: 12px 16px; background: var(--surface-2); border-bottom: 1px solid var(--border);
  }}
  .card-hd h2 {{ margin: 0; font-size: 14px; font-weight: 600; }}
  .card-bd {{ padding: 14px 16px; }}

  /* Waveform Viewer */
  .wave-toolbar {{ display: flex; flex-wrap: wrap; gap: 8px; align-items: center; }}
  .btn {{
    background: var(--surface); color: var(--text); border: 1px solid var(--border);
    border-radius: 6px; padding: 5px 10px; font-size: 12px; cursor: pointer; font-family: var(--mono);
  }}
  .btn:hover {{ border-color: var(--accent); color: #fff; }}
  .btn.active {{ background: rgba(56,189,248,.18); border-color: var(--accent); color: #7dd3fc; }}
  .search-input {{
    background: var(--bg); color: var(--text); border: 1px solid var(--border);
    border-radius: 6px; padding: 5px 10px; font-size: 12px; font-family: var(--mono); width: 170px;
  }}
  .wave-meta {{
    display: flex; justify-content: space-between; align-items: center; flex-wrap: wrap; gap: 8px;
    padding: 8px 16px; font-size: 12px; color: var(--muted); font-family: var(--mono);
    border-bottom: 1px solid var(--border); background: rgba(11,16,32,.55);
  }}
  .wave-container {{ position: relative; width: 100%; overflow-x: auto; background: #080d1a; }}
  canvas#waveCanvas {{ display: block; cursor: crosshair; }}
  .wave-empty {{ padding: 28px; text-align: center; color: var(--muted); font-family: var(--mono); }}

  /* 2-col layout */
  .grid-2 {{ display: grid; grid-template-columns: 1.15fr 0.85fr; gap: 16px; }}
  @media (max-width: 960px) {{ .grid-2 {{ grid-template-columns: 1fr; }} }}

  table.kv {{ width: 100%; border-collapse: collapse; font-size: 13px; }}
  table.kv th, table.kv td {{
    text-align: left; padding: 7px 10px; border-bottom: 1px solid rgba(38,51,82,.65);
  }}
  table.kv th {{ color: var(--muted); font-weight: 500; width: 36%; }}
  table.kv td {{ font-family: var(--mono); word-break: break-word; }}

  table.check-table {{ width: 100%; border-collapse: collapse; font-size: 12px; table-layout: fixed; margin-top: 8px; }}
  table.check-table th, table.check-table td {{
    text-align: left; vertical-align: top; padding: 8px 10px; border-bottom: 1px solid rgba(38,51,82,.65);
  }}
  table.check-table th {{ color: var(--muted); font-weight: 600; background: var(--surface-2); }}
  table.check-table col.col-id {{ width: 22%; }}
  table.check-table col.col-desc {{ width: 28%; }}
  table.check-table col.col-status {{ width: 76px; }}
  table.check-table col.col-detail {{ width: auto; }}
  table.check-table td.col-id {{ font-family: var(--mono); overflow-wrap: anywhere; }}
  table.check-table td.col-detail {{ font-family: var(--mono); color: var(--muted); overflow-wrap: anywhere; white-space: normal; }}

  .dim-grid {{ display: grid; grid-template-columns: repeat(2, 1fr); gap: 8px; }}
  .dim {{
    padding: 8px 10px; border-radius: 8px; background: var(--bg); border: 1px solid var(--border);
    display: flex; justify-content: space-between; align-items: center; font-size: 12px;
  }}
  .dim .dv {{ font-family: var(--mono); font-weight: 600; }}

  .replay-flow {{
    display: flex; align-items: center; gap: 10px; flex-wrap: wrap;
    padding: 10px 12px; border-radius: 8px; background: var(--bg); border: 1px solid var(--border);
    font-family: var(--mono); font-size: 12px; margin-bottom: 12px;
  }}
  .code-box {{
    position: relative; background: #080d1a; border: 1px solid var(--border); border-radius: 8px;
    padding: 10px 12px; font-family: var(--mono); font-size: 12px; overflow-x: auto; white-space: pre-wrap;
    margin-top: 6px;
  }}
  .copy-btn {{
    position: absolute; top: 6px; right: 6px; font-size: 11px; padding: 3px 8px;
  }}
  .fix-tabs {{ display: flex; gap: 6px; margin: 10px 0 8px; border-bottom: 1px solid var(--border); padding-bottom: 8px; }}
  .fix-pane {{ display: none; }}
  .fix-pane.active {{ display: block; }}
  .diff-box {{
    background: #080d1a; border: 1px solid var(--border); border-radius: 8px;
    font-family: var(--mono); font-size: 12px; overflow-x: auto; padding: 8px 0; margin-top: 6px;
  }}
  .diff-hd {{
    display: flex; justify-content: space-between; align-items: center; gap: 8px;
    padding: 0 12px 6px; border-bottom: 1px solid rgba(38,51,82,.65); color: var(--muted); font-size: 11px;
  }}
  .diff-line {{ padding: 2px 12px; white-space: pre; }}
  .diff-del {{ background: rgba(244,63,94,.16); color: #fda4af; }}
  .diff-add {{ background: rgba(34,197,94,.16); color: #86efac; }}
  .diff-hunk {{ color: #7dd3fc; }}
  details {{ margin-top: 12px; }}
  summary {{ cursor: pointer; color: var(--muted); font-size: 13px; font-weight: 600; padding: 6px 0; }}
  .badge-pass {{ color: #86efac; font-weight: 700; }}
  .badge-fail {{ color: #fda4af; font-weight: 700; }}
</style>
</head>
<body>
<div class="wrap" id="app"></div>

<script>
const DATA = {safe_json};

function esc(s) {{
  return String(s == null ? "" : s)
    .replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;").replace(/"/g, "&quot;");
}}

function gradeClass(lvl) {{
  if (lvl >= 5) return "ok";
  if (lvl >= 3) return "info";
  if (lvl >= 1) return "warn";
  return "err";
}}

function copyText(txt, btn) {{
  if (navigator.clipboard) {{
    navigator.clipboard.writeText(txt).then(() => {{
      const prev = btn.textContent; btn.textContent = "Copied";
      setTimeout(() => btn.textContent = prev, 1200);
    }});
  }}
}}

function renderApp() {{
  const lvl = DATA.evidence_grade_level;
  const gCls = gradeClass(lvl == null ? 0 : lvl);
  const fc = DATA.failure_coordinates || {{}};
  const cov = DATA.explanation_coverage != null ? (Number(DATA.explanation_coverage) * 100).toFixed(0) + "%" : "n/a";
  const expStr = DATA.total_mismatches != null ? `${{DATA.explained_mismatches}}/${{DATA.total_mismatches}}` : "n/a";
  const rv = DATA.replay_verification || null;
  const hasFixWave = !!(DATA.waveforms && DATA.waveforms.fix && DATA.waveforms.fix.available);

  let proofHtml = "";
  if (DATA.dft_boundary_primary_violation) {{
    const bv = DATA.dft_boundary_primary_violation;
    proofHtml += `<table class="kv">
      <tr><th>Boundary Kind</th><td>${{esc(bv.kind)}} (${{esc(bv.fault_signature)}})</td></tr>
      <tr><th>Violated Net</th><td style="color:#fda4af;font-weight:700">${{esc(bv.violated_net)}}</td></tr>
      <tr><th>Instance</th><td>${{esc(bv.instance_name || "-")}}</td></tr>
      <tr><th>Expected vs Observed</th><td>${{esc(bv.expected_value)}} vs ${{esc(bv.observed_value)}}</td></tr>
      <tr><th>Detail</th><td>${{esc(bv.detail)}}</td></tr>
    </table>`;
  }} else if (DATA.shift_broken_analysis) {{
    const sb = DATA.shift_broken_analysis;
    proofHtml += `<table class="kv">
      <tr><th>Violated Pin</th><td style="color:#fda4af;font-weight:700">${{esc(sb.violated_pin_type)}} (${{esc(sb.violated_net)}})</td></tr>
      <tr><th>Counterfactual SAT</th><td>${{esc(sb.counterfactual_verified)}}</td></tr>
      <tr><th>SAT Prime Implicant</th><td>${{esc(JSON.stringify(sb.sat_prime_implicant || {{}}))}}</td></tr>
    </table>`;
  }} else if (DATA.edt_compression_analysis) {{
    const ed = DATA.edt_compression_analysis;
    const cands = (ed.maxsat_candidate_internal_chains || []).slice(0, 3)
      .map(c => `#${{c.rank}} (k=${{c.cardinality}}): ${{JSON.stringify(c.internal_chains)}} -> ${{JSON.stringify(c.faulty_cells)}}`).join("\\n");
    proofHtml += `<table class="kv">
      <tr><th>Failed Ext Channels</th><td>${{esc(JSON.stringify(ed.failed_external_channels || []))}}</td></tr>
      <tr><th>MaxSAT Candidates</th><td><pre style="margin:0;white-space:pre-wrap">${{esc(cands || "-")}}</pre></td></tr>
    </table>`;
  }}
  if (DATA.x_storm_origin_anchor && DATA.x_storm_origin_anchor.anchored) {{
    const xa = DATA.x_storm_origin_anchor;
    proofHtml += `<div style="margin-top:10px;padding:10px;border-radius:8px;background:rgba(244,63,94,.08);border:1px solid rgba(244,63,94,.35)">
      <div style="font-size:11px;font-weight:700;color:#fda4af;text-transform:uppercase">X-Storm Timing-Warning Anchor</div>
      <div style="font-family:var(--mono);font-size:12px;margin-top:4px">${{esc(xa.evidence_summary)}}</div>
    </div>`;
  }}

  const dims = DATA.evidence_dimensions || {{}};
  const dimItems = [
    ["Unique Root Cause", dims.root_cause_unique ? "YES" : "NO", dims.root_cause_unique ? "ok" : "warn"],
    ["Mechanism", dims.mechanism_confidence || "n/a", dims.mechanism_confidence === "PROVEN" ? "ok" : "warn"],
    ["Coverage", cov + " (" + expStr + ")", dims.failure_set_explained ? "ok" : "warn"],
    ["Model Complete", dims.model_completeness || "n/a", dims.model_completeness === "COMPLETE" ? "ok" : "warn"],
  ];
  if (!rv || !rv.enabled) {{
    dimItems.push(
      ["Replay", dims.replay_status || "NOT_RUN", dims.replay_effective ? "ok" : "warn"],
      ["All Compares", dims.all_comparisons_passed ? "PASS" : "NO", dims.all_comparisons_passed ? "ok" : "warn"],
    );
  }}

  // Deduplicate root_cause_summary against production_summary & boundary detail
  let cleanNarrative = String(DATA.root_cause_summary || "").trim();
  const prodSum = String(DATA.production_summary || "").trim();
  if (prodSum && cleanNarrative.startsWith(prodSum)) {{
    cleanNarrative = cleanNarrative.slice(prodSum.length).replace(/^\\s*\\|\\s*/, "").trim();
  }}
  if (DATA.dft_boundary_primary_violation && DATA.dft_boundary_primary_violation.detail && cleanNarrative.includes(DATA.dft_boundary_primary_violation.detail)) {{
    cleanNarrative = "";
  }}

  let replayHtml = "";
  if (rv && rv.enabled) {{
    const oN = (rv.unmasked_orig || []).length;
    const fN = (rv.unmasked_repaired || []).length;
    const rN = (rv.unmasked_restore || []).length;
    const rCls = rv.replay_passed ? "ok" : "warn";
    replayHtml = `<div class="replay-flow">
      <span class="pill ${{rCls}}">REPLAY ${{rv.replay_passed ? "PASSED" : "INCOMPLETE"}}</span>
      <span>orig: <b>${{oN}}</b> diffs</span> &rarr;
      <span>fix: <b style="color:${{fN===0?'#86efac':'#fda4af'}}">${{fN}}</b> diffs</span> &rarr;
      <span>restore: <b>${{rN}}</b> diffs</span>
      <span style="color:var(--muted)">(${{esc(rv.simulator || "")}})</span>
    </div>`;
  }}

  const fg = DATA.fix_guidance || {{ title: "", steps: [], rtl_patch: {{}}, verified_fix_snippet: "" }};
  const patch = fg.rtl_patch || {{}};
  const fgStepsHtml = (fg.steps || []).length
    ? `<ol style="margin:6px 0 0 18px;padding:0;font-size:12.5px;color:var(--text)">${{fg.steps.map(s => `<li style="margin-bottom:3px">${{esc(s)}}</li>`).join("")}}</ol>`
    : "";

  let patchHtml = `<div style="color:var(--muted);font-size:12px;padding:6px 0">No single-line netlist assignment matched automatically; follow the steps above to edit the target logic.</div>`;
  if (patch.available && patch.unified_diff) {{
    const locStr = patch.line ? `${{patch.file}} : L${{patch.line}}` : patch.file;
    const diffLinesHtml = patch.unified_diff.trim().split("\\n").map(ln => {{
      if (ln.startsWith("---") || ln.startsWith("+++") || ln.startsWith("@@"))
        return `<div class="diff-line diff-hunk">${{esc(ln)}}</div>`;
      if (ln.startsWith("-"))
        return `<div class="diff-line diff-del">${{esc(ln)}}</div>`;
      if (ln.startsWith("+"))
        return `<div class="diff-line diff-add">${{esc(ln)}}</div>`;
      return `<div class="diff-line">${{esc(ln)}}</div>`;
    }}).join("");
    patchHtml = `<div class="diff-box">
      <div class="diff-hd">
        <span><b>${{esc(locStr)}}</b> &middot; target: <code>${{esc(patch.target_net)}}</code></span>
        <span style="display:flex;gap:6px">
          <button class="btn" style="padding:2px 8px;font-size:11px" id="btnCopyPatch">Copy Diff</button>
          <button class="btn" style="padding:2px 8px;font-size:11px" id="btnDlPatch">Download .patch</button>
        </span>
      </div>
      ${{diffLinesHtml}}
    </div>`;
  }}

  const rems = DATA.remediation_actions || [];
  const remHtml = rems.length
    ? rems.map((r, i) => `<div style="margin-top:8px">
        <div style="font-size:12px;color:var(--muted)"><b>[${{esc(r.target_tool)}}]</b></div>
        <div class="code-box"><button class="btn copy-btn" data-copy-idx="${{i}}">Copy</button>${{esc(r.command_or_patch)}}</div>
      </div>`).join("")
    : `<div style="color:var(--muted);font-size:12px;padding:6px 0">No tool-specific commands emitted.</div>`;

  const replayFixHtml = fg.verified_fix_snippet
    ? `<div style="font-size:11.5px;color:var(--muted);margin-bottom:4px">Simulation force module proven by L5 closed-loop replay (reference only, do not paste verbatim into RTL):</div>
       <div class="code-box"><button class="btn copy-btn" id="btnCopyVerifiedFix">Copy</button>${{esc(fg.verified_fix_snippet)}}</div>`
    : `<div style="color:var(--muted);font-size:12px;padding:6px 0">Replay verification was not run or did not emit a force module.</div>`;

  const checks = DATA.verification_checklist || [];
  const checkRows = checks.map(c => `<tr>
    <td class="col-id">${{esc(c.step_id)}}</td>
    <td>${{esc(c.description)}}</td>
    <td class="${{c.passed ? 'badge-pass' : 'badge-fail'}}">${{c.passed ? 'PASS' : 'FAIL'}}</td>
    <td class="col-detail">${{esc(c.detail)}}</td>
  </tr>`).join("");

  const reproCmd = (DATA.provenance && DATA.provenance.reproduce_command) || "";

  document.getElementById("app").innerHTML = `
    <header>
      <div class="brand">
        <h1>SpecProof&trade; ATPG Simulation Debug</h1>
        <span class="sub">${{esc(DATA.module)}} &middot; ${{esc(DATA.vendor_tool)}} &middot; tag=${{esc(DATA.tag)}}</span>
      </div>
      <div class="pills">
        <span class="pill ${{gCls}}">L${{lvl == null ? "?" : lvl}} ${{esc(DATA.evidence_grade)}}</span>
        <span class="pill info">${{esc(DATA.diagnosed_mode)}}</span>
        <span class="pill ${{DATA.admission_status==='INPUT_VALIDATED'?'ok':'err'}}">${{esc(DATA.admission_status)}}</span>
      </div>
    </header>

    <div class="summary-banner">
      <div class="label">Production Verdict &middot; ${{esc(DATA.status)}}</div>
      <div class="text">${{esc(DATA.production_summary)}}</div>
    </div>

    <div class="kpi-row">
      <div class="kpi"><div class="k">Broken Cell</div><div class="v">${{esc(fc.broken_cell_rtl_signal || "-")}}</div></div>
      <div class="kpi"><div class="k">Chain / Channel</div><div class="v">${{esc(fc.chain_id || "-")}}</div></div>
      <div class="kpi"><div class="k">Pattern / Cycle</div><div class="v">${{esc(fc.pattern_id || "-")}} @ ${{esc(fc.first_fail_cycle != null ? fc.first_fail_cycle : "-")}}</div></div>
      <div class="kpi"><div class="k">Phase</div><div class="v">${{esc(fc.phase || "-")}}</div></div>
      <div class="kpi"><div class="k">Exp vs Sim</div><div class="v">${{esc(fc.expected_symbol || "-")}} vs <span style="color:#fda4af">${{esc(fc.simulated_symbol || "-")}}</span></div></div>
    </div>

    <div class="card">
      <div class="card-hd">
        <h2>Interactive Signal Waveform</h2>
        <div class="wave-toolbar">
          <button class="btn active" id="btnWaveOrig">Original Fail VCD</button>
          ${{hasFixWave ? '<button class="btn" id="btnWaveFix">Replay Fix VCD</button>' : ''}}
          <input class="search-input" id="waveFilter" placeholder="Filter signal..." />
          <button class="btn" id="btnZoomIn">Zoom +</button>
          <button class="btn" id="btnZoomOut">Zoom -</button>
          <button class="btn" id="btnZoomFit">Fit</button>
          ${{DATA.failure_timestamp != null ? '<button class="btn" id="btnJumpFail">Jump to Fail</button>' : ''}}
        </div>
      </div>
      <div class="wave-meta">
        <span id="waveInfo">Loading waveform...</span>
        <span id="waveCursor">Hover over waveform to inspect signal values</span>
      </div>
      <div class="wave-container" id="waveContainer">
        <canvas id="waveCanvas"></canvas>
      </div>
    </div>

    <div class="grid-2">
      <div class="card">
        <div class="card-hd"><h2>Root-Cause Proof &amp; Failure Coordinates</h2></div>
        <div class="card-bd">
          <table class="kv" style="margin-bottom:12px">
            <tr><th>Cell Hierarchy</th><td>${{esc(fc.broken_cell_hier_path || "-")}} (idx=${{esc(fc.broken_cell_index != null ? fc.broken_cell_index : "-")}})</td></tr>
            ${{cleanNarrative ? `<tr><th>Diagnosis Detail</th><td style="font-family:var(--sans)">${{esc(cleanNarrative)}}</td></tr>` : ''}}
          </table>
          ${{proofHtml}}
        </div>
      </div>

      <div class="card">
        <div class="card-hd"><h2>How to Fix &amp; Evidence</h2></div>
        <div class="card-bd">
          ${{replayHtml}}
          <div class="dim-grid" style="margin-bottom:14px">
            ${{dimItems.map(([k, v, c]) => `<div class="dim"><span style="color:var(--muted)">${{esc(k)}}</span><span class="dv" style="color:${{c==='ok'?'#86efac':'#fcd34d'}}">${{esc(v)}}</span></div>`).join("")}}
          </div>
          <div style="padding:10px 12px;border-radius:8px;background:rgba(34,197,94,.07);border:1px solid rgba(34,197,94,.3)">
            <div style="font-size:11px;font-weight:700;color:#86efac;text-transform:uppercase">Recommended Fix</div>
            <div style="font-weight:600;margin-top:3px;font-size:13px">${{esc(fg.title)}}</div>
            ${{fgStepsHtml}}
          </div>
          <div class="fix-tabs">
            <button class="btn active" data-fix-tab="patch">RTL / Netlist Patch</button>
            <button class="btn" data-fix-tab="eda">EDA Commands (${{rems.length}})</button>
            ${{fg.verified_fix_snippet ? '<button class="btn" data-fix-tab="replay">Replay Proof Force</button>' : ''}}
          </div>
          <div class="fix-pane active" id="fixPane-patch">${{patchHtml}}</div>
          <div class="fix-pane" id="fixPane-eda">${{remHtml}}</div>
          <div class="fix-pane" id="fixPane-replay">${{replayFixHtml}}</div>
        </div>
      </div>
    </div>

    <div class="card">
      <div class="card-bd">
        <details>
          <summary>Verification Checklist (${{checks.length}} checks) &amp; Provenance</summary>
          ${{checks.length ? `<table class="check-table">
            <colgroup><col class="col-id" /><col class="col-desc" /><col class="col-status" /><col class="col-detail" /></colgroup>
            <tr><th>Check ID</th><th>Description</th><th>Status</th><th>Detail</th></tr>
            ${{checkRows}}
          </table>` : ''}}
          ${{reproCmd ? `<div style="margin-top:12px;font-size:12px;color:var(--muted)">Reproduce Command</div>
            <div class="code-box"><button class="btn copy-btn" id="btnCopyRepro">Copy</button>${{esc(reproCmd)}}</div>` : ''}}
        </details>
      </div>
    </div>
  `;

  document.querySelectorAll("[data-fix-tab]").forEach(btn => {{
    btn.addEventListener("click", () => {{
      const k = btn.dataset.fixTab;
      document.querySelectorAll("[data-fix-tab]").forEach(b => b.classList.toggle("active", b === btn));
      document.querySelectorAll(".fix-pane").forEach(p => p.classList.toggle("active", p.id === "fixPane-" + k));
    }});
  }});
  const btnCopyPatch = document.getElementById("btnCopyPatch");
  if (btnCopyPatch) btnCopyPatch.addEventListener("click", () => copyText(patch.unified_diff || "", btnCopyPatch));
  const btnDlPatch = document.getElementById("btnDlPatch");
  if (btnDlPatch) btnDlPatch.addEventListener("click", () => {{
    const blob = new Blob([patch.unified_diff || ""], {{ type: "text/plain;charset=utf-8" }});
    const a = document.createElement("a");
    a.href = URL.createObjectURL(blob);
    a.download = `specproof_fix_${{DATA.tag}}.patch`;
    a.click();
    URL.revokeObjectURL(a.href);
  }});
  document.querySelectorAll("[data-copy-idx]").forEach(btn => {{
    btn.addEventListener("click", () => copyText(rems[Number(btn.dataset.copyIdx)].command_or_patch || "", btn));
  }});
  const btnVerified = document.getElementById("btnCopyVerifiedFix");
  if (btnVerified) btnVerified.addEventListener("click", () => copyText(fg.verified_fix_snippet || "", btnVerified));
  const btnRepro = document.getElementById("btnCopyRepro");
  if (btnRepro) btnRepro.addEventListener("click", () => copyText(reproCmd, btnRepro));

  initWaveform();
}}

// ---------------------------------------------------------------------------
// Interactive HTML5 Canvas Digital Waveform Renderer
// ---------------------------------------------------------------------------
let activeWaveKey = "orig";
let zoomScale = 1.0;
let filterText = "";
let hoverTime = null;

function valueAtTime(transitions, t) {{
  if (!transitions || !transitions.length) return "X";
  let lo = 0, hi = transitions.length - 1, ans = -1;
  while (lo <= hi) {{
    const mid = (lo + hi) >> 1;
    if (transitions[mid][0] <= t) {{ ans = mid; lo = mid + 1; }}
    else hi = mid - 1;
  }}
  return ans >= 0 ? transitions[ans][1] : transitions[0][1];
}}

function drawWaveform() {{
  const wf = (DATA.waveforms && DATA.waveforms[activeWaveKey]) || {{ available: false, signals: [] }};
  const container = document.getElementById("waveContainer");
  const infoEl = document.getElementById("waveInfo");
  if (!wf.available || !wf.signals || !wf.signals.length) {{
    infoEl.textContent = "No VCD waveform attached";
    container.innerHTML = '<div class="wave-empty">No VCD waveform available for this view.</div>';
    return;
  }}
  if (!document.getElementById("waveCanvas")) {{
    container.innerHTML = '<canvas id="waveCanvas"></canvas>';
    bindCanvasEvents();
  }}
  const canvas = document.getElementById("waveCanvas");
  const ctx = canvas.getContext("2d");

  const sigs = wf.signals.filter(s => !filterText || s.name.toLowerCase().includes(filterText));
  const labelW = 210;
  const valW = 54;
  const leftPad = labelW + valW;
  const rowH = 30;
  const topH = 26;
  const basePlotW = Math.max(container.clientWidth - leftPad - 20, 680);
  const plotW = Math.round(basePlotW * zoomScale);
  const totalW = leftPad + plotW + 20;
  const totalH = topH + Math.max(sigs.length, 1) * rowH + 10;

  const dpr = window.devicePixelRatio || 1;
  canvas.width = totalW * dpr;
  canvas.height = totalH * dpr;
  canvas.style.width = totalW + "px";
  canvas.style.height = totalH + "px";
  ctx.setTransform(dpr, 0, 0, dpr, 0, 0);

  infoEl.textContent = `${{wf.file_name || "waveform.vcd"}} | timescale=${{wf.timescale}} | end=${{wf.end_time}} | showing ${{sigs.length}}/${{wf.total_vcd_signals}} signals | zoom=${{zoomScale.toFixed(1)}}x`;

  const endT = Math.max(wf.end_time || 1, 1);
  const tToX = t => leftPad + (t / endT) * plotW;

  // Background
  ctx.fillStyle = "#080d1a";
  ctx.fillRect(0, 0, totalW, totalH);

  // Header time ruler
  ctx.fillStyle = "#10182b";
  ctx.fillRect(0, 0, totalW, topH);
  ctx.strokeStyle = "#243250";
  ctx.beginPath(); ctx.moveTo(0, topH); ctx.lineTo(totalW, topH); ctx.stroke();

  const ticks = Math.max(6, Math.min(20, Math.floor(plotW / 95)));
  ctx.font = "11px ui-monospace, Menlo, Consolas, monospace";
  ctx.fillStyle = "#8fa1c2";
  for (let i = 0; i <= ticks; i++) {{
    const t = Math.round((endT * i) / ticks);
    const x = tToX(t);
    ctx.strokeStyle = "rgba(38,51,82,0.45)";
    ctx.beginPath(); ctx.moveTo(x, topH); ctx.lineTo(x, totalH); ctx.stroke();
    ctx.fillText(String(t), x + 3, 17);
  }}

  // Signal rows
  sigs.forEach((sig, idx) => {{
    const y0 = topH + idx * rowH;
    const yTop = y0 + 6;
    const yBot = y0 + rowH - 6;
    const yMid = (yTop + yBot) / 2;

    // Row zebra + highlight tint
    if (sig.highlighted) {{
      ctx.fillStyle = "rgba(244,63,94,0.10)";
      ctx.fillRect(0, y0, totalW, rowH);
    }} else if (idx % 2 === 1) {{
      ctx.fillStyle = "rgba(255,255,255,0.018)";
      ctx.fillRect(0, y0, totalW, rowH);
    }}

    // Row divider
    ctx.strokeStyle = "rgba(38,51,82,0.45)";
    ctx.beginPath(); ctx.moveTo(0, y0 + rowH); ctx.lineTo(totalW, y0 + rowH); ctx.stroke();

    // Signal label
    ctx.fillStyle = sig.highlighted ? "#fda4af" : (sig.role === "clock" ? "#7dd3fc" : "#dce6f5");
    ctx.font = (sig.highlighted ? "700 " : "500 ") + "12px ui-monospace, Menlo, Consolas, monospace";
    const lbl = sig.name.length > 26 ? sig.name.slice(0, 25) + "…" : sig.name;
    ctx.fillText(lbl, 10, yMid + 4);

    // Value readout at hoverTime
    const curVal = hoverTime != null ? valueAtTime(sig.transitions, hoverTime) : (sig.transitions.length ? sig.transitions[sig.transitions.length - 1][1] : "-");
    ctx.fillStyle = String(curVal).includes("X") ? "#fb7185" : (curVal === "1" ? "#4ade80" : "#94a3b8");
    ctx.fillText(String(curVal).slice(0, 6), labelW + 6, yMid + 4);

    // Draw transitions
    const tr = sig.transitions || [];
    if (!tr.length) return;
    for (let k = 0; k < tr.length; k++) {{
      const tStart = tr[k][0];
      const val = String(tr[k][1]);
      const tEnd = (k + 1 < tr.length) ? tr[k + 1][0] : endT;
      const x1 = tToX(tStart);
      const x2 = tToX(tEnd);

      const isX = val.includes("X");
      const isZ = val.includes("Z");
      const isBus = sig.width > 1 || val.length > 1;

      if (isX) {{
        ctx.fillStyle = "rgba(244,63,94,0.28)";
        ctx.fillRect(x1, yTop, Math.max(x2 - x1, 1), yBot - yTop);
        ctx.strokeStyle = "#f43f5e";
        ctx.lineWidth = 1.5;
        ctx.strokeRect(x1, yTop, Math.max(x2 - x1, 1), yBot - yTop);
      }} else if (isBus) {{
        ctx.strokeStyle = "#a78bfa";
        ctx.lineWidth = 1.4;
        ctx.beginPath();
        ctx.moveTo(x1, yMid); ctx.lineTo(Math.min(x1 + 4, x2), yTop);
        ctx.lineTo(Math.max(x2 - 4, x1), yTop); ctx.lineTo(x2, yMid);
        ctx.lineTo(Math.max(x2 - 4, x1), yBot); ctx.lineTo(Math.min(x1 + 4, x2), yBot);
        ctx.closePath(); ctx.stroke();
        if (x2 - x1 > 28) {{
          ctx.fillStyle = "#ddd6fe"; ctx.font = "10px ui-monospace, monospace";
          ctx.fillText(val.slice(0, 8), x1 + 6, yMid + 3);
        }}
      }} else {{
        const y = isZ ? yMid : (val === "1" ? yTop : yBot);
        ctx.strokeStyle = sig.highlighted ? "#fb7185" : (sig.role === "clock" ? "#38bdf8" : "#22c55e");
        ctx.lineWidth = 1.6;
        if (k > 0) {{
          const prevV = String(tr[k - 1][1]);
          const prevY = prevV.includes("X") || prevV.includes("Z") ? yMid : (prevV === "1" ? yTop : yBot);
          ctx.beginPath(); ctx.moveTo(x1, prevY); ctx.lineTo(x1, y); ctx.stroke();
        }}
        ctx.beginPath(); ctx.moveTo(x1, y); ctx.lineTo(x2, y); ctx.stroke();
      }}
    }}
  }});

  // Left panel separator
  ctx.strokeStyle = "#263352"; ctx.lineWidth = 1;
  ctx.beginPath(); ctx.moveTo(leftPad, 0); ctx.lineTo(leftPad, totalH); ctx.stroke();

  // Failure marker vertical line
  if (DATA.failure_timestamp != null && DATA.failure_timestamp <= endT) {{
    const fx = tToX(DATA.failure_timestamp);
    ctx.save();
    ctx.strokeStyle = "#f43f5e"; ctx.lineWidth = 1.5; ctx.setLineDash([5, 4]);
    ctx.beginPath(); ctx.moveTo(fx, topH); ctx.lineTo(fx, totalH); ctx.stroke();
    ctx.fillStyle = "#f43f5e"; ctx.font = "700 10px ui-monospace, monospace";
    ctx.fillText("FAIL @" + DATA.failure_timestamp, fx + 4, topH + 12);
    ctx.restore();
  }}

  // Hover crosshair
  if (hoverTime != null) {{
    const hx = tToX(hoverTime);
    ctx.save();
    ctx.strokeStyle = "rgba(255,255,255,0.55)"; ctx.lineWidth = 1;
    ctx.beginPath(); ctx.moveTo(hx, topH); ctx.lineTo(hx, totalH); ctx.stroke();
    ctx.restore();
  }}
}}

function bindCanvasEvents() {{
  const canvas = document.getElementById("waveCanvas");
  if (!canvas) return;
  canvas.addEventListener("mousemove", e => {{
    const wf = (DATA.waveforms && DATA.waveforms[activeWaveKey]) || {{}};
    if (!wf.available) return;
    const rect = canvas.getBoundingClientRect();
    const leftPad = 264;
    const plotW = Math.max(rect.width - leftPad - 20, 1);
    const x = e.clientX - rect.left - leftPad;
    if (x < 0 || x > plotW) {{ hoverTime = null; return; }}
    hoverTime = Math.round((x / plotW) * Math.max(wf.end_time || 1, 1));
    document.getElementById("waveCursor").textContent = `Cursor T = ${{hoverTime}} (${{wf.timescale || "ticks"}})`;
    drawWaveform();
  }});
  canvas.addEventListener("mouseleave", () => {{
    hoverTime = null;
    document.getElementById("waveCursor").textContent = "Hover over waveform to inspect signal values";
    drawWaveform();
  }});
}}

function initWaveform() {{
  bindCanvasEvents();
  const btnOrig = document.getElementById("btnWaveOrig");
  const btnFix = document.getElementById("btnWaveFix");
  if (btnOrig) btnOrig.addEventListener("click", () => {{
    activeWaveKey = "orig"; btnOrig.classList.add("active");
    if (btnFix) btnFix.classList.remove("active");
    drawWaveform();
  }});
  if (btnFix) btnFix.addEventListener("click", () => {{
    activeWaveKey = "fix"; btnFix.classList.add("active");
    if (btnOrig) btnOrig.classList.remove("active");
    drawWaveform();
  }});
  document.getElementById("waveFilter").addEventListener("input", e => {{
    filterText = (e.target.value || "").trim().toLowerCase();
    drawWaveform();
  }});
  document.getElementById("btnZoomIn").addEventListener("click", () => {{ zoomScale = Math.min(12, zoomScale * 1.5); drawWaveform(); }});
  document.getElementById("btnZoomOut").addEventListener("click", () => {{ zoomScale = Math.max(1.0, zoomScale / 1.5); drawWaveform(); }});
  document.getElementById("btnZoomFit").addEventListener("click", () => {{ zoomScale = 1.0; drawWaveform(); }});
  const btnJump = document.getElementById("btnJumpFail");
  if (btnJump) btnJump.addEventListener("click", () => {{
    const wf = (DATA.waveforms && DATA.waveforms[activeWaveKey]) || {{}};
    if (!wf.available || DATA.failure_timestamp == null) return;
    zoomScale = Math.max(zoomScale, 3.0);
    drawWaveform();
    const cont = document.getElementById("waveContainer");
    const canvas = document.getElementById("waveCanvas");
    const ratio = DATA.failure_timestamp / Math.max(wf.end_time || 1, 1);
    cont.scrollLeft = Math.max(0, ratio * (canvas.clientWidth - 284) - cont.clientWidth / 3);
  }});
  window.addEventListener("resize", drawWaveform);
  drawWaveform();
}}

renderApp();
</script>
</body>
</html>
"""


def write_html_diagnosis_report(
    output_dir: Path,
    tag: str,
    report: Mapping[str, Any],
    *,
    vcd_path: Optional[Path] = None,
    netlist_path: Optional[Path] = None,
) -> Path:
    """Write `atpg_diagnosis_<tag>.html` next to JSON/Markdown artifacts."""
    out_dir = Path(output_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    replay_fix_vcd = _resolve_replay_fix_vcd(out_dir, report)
    html_text = build_atpg_html_report(
        report,
        tag=tag,
        vcd_path=vcd_path,
        replay_fix_vcd_path=replay_fix_vcd,
        netlist_path=netlist_path,
    )
    html_path = out_dir / f"atpg_diagnosis_{tag}.html"
    html_path.write_text(html_text, encoding="utf-8")
    return html_path
