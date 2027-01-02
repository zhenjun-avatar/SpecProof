"""
Unified Zero-Friction Entrypoint for `dftskills debug <path...>` (`engine/atpg/debug_entrypoint.py`).

Supports 3 seamless, zero-copy (read-only) input styles for both Host-Agent and BYOM:
  1. Single directory:      `dftskills debug ./run_0428_fail`
  2. Multiple scattered dirs &/or explicit files (mixed):
                            `dftskills debug /proj/pnr_out /proj/dft/patterns /scratch/sim/fail.vcd /scratch/sim/sim.flog`
  3. Lightweight YAML/JSON manifest:
                            `dftskills debug dftskills.yaml`

Resolution priority (strictly Fail-Closed on missing required inputs):
  explicit YAML role override > explicit file passed in `inputs` > directory content discovery (`F1`).
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import re
from typing import Any, Dict, List, Optional, Sequence, Union

from engine.atpg.atpg_controller import ATPGController
from engine.atpg.scan_topology_extractor import ScanTopologyExtractor
from engine.atpg.tools import inspect_raw_artifacts, verify_spec_and_admission


def _parse_simple_yaml(yaml_path: Path) -> Dict[str, Any]:
    """Zero-dependency parser for lightweight `dftskills.yaml` / `specproof.yaml` (scalar `k: v` and list `inputs:`)."""
    parsed: Dict[str, Any] = {}
    current_list_key: Optional[str] = None
    for raw_ln in yaml_path.read_text(encoding="utf-8", errors="ignore").splitlines():
        ln = re.sub(r"#.*$", "", raw_ln).rstrip()
        stripped = ln.strip()
        if not stripped:
            continue
        if stripped.startswith("- ") and current_list_key:
            item = stripped[2:].strip().strip('"').strip("'")
            if item:
                parsed.setdefault(current_list_key, []).append(item)
            continue
        if ":" in stripped:
            k, v = stripped.split(":", 1)
            k = k.strip()
            v = v.strip().strip('"').strip("'")
            if not k:
                continue
            if v == "":
                current_list_key = k
                parsed.setdefault(k, [])
            else:
                current_list_key = None
                lo = v.lower()
                if lo in ("true", "yes"):
                    parsed[k] = True
                elif lo in ("false", "no"):
                    parsed[k] = False
                else:
                    parsed[k] = v
    return parsed


def _load_config_file(cfg_path: Path) -> Dict[str, Any]:
    if not cfg_path.is_file():
        return {}
    if cfg_path.suffix.lower() == ".json":
        try:
            obj = json.loads(cfg_path.read_text(encoding="utf-8"))
            return obj if isinstance(obj, dict) else {}
        except Exception:
            return {}
    if cfg_path.suffix.lower() in (".yaml", ".yml"):
        return _parse_simple_yaml(cfg_path)
    return {}


def _load_optional_config(search_dir: Path) -> Tuple_Cfg:
    for name in (
        "dftskills.json",
        "dftskills.yaml",
        "dftskills.yml",
        "specproof.json",
        "specproof.yaml",
        "specproof.yml",
    ):
        cand = search_dir / name
        if cand.is_file():
            return _load_config_file(cand), cand.parent
    return {}, search_dir


Tuple_Cfg = tuple[Dict[str, Any], Path]


def _is_testbench_file(path: Path) -> bool:
    name = path.name.lower()
    if name.startswith("tb_") or name.endswith("_tb.sv") or name.endswith("_tb.v"):
        return True
    try:
        head = path.read_text(encoding="utf-8", errors="ignore")[:2048]
        return "$dumpfile" in head or "$finish" in head
    except OSError:
        return False


def _resolve_override_path(base_dir: Path, raw_val: Any) -> Optional[Path]:
    if not raw_val:
        return None
    p = Path(str(raw_val))
    if not p.is_absolute():
        p = base_dir / p
    return p.resolve() if p.exists() else None


def _classify_explicit_file(p: Path) -> Optional[str]:
    """Classify a single concrete file passed directly on the CLI or in `dftskills.yaml` `inputs:`."""
    if not p.is_file():
        return None
    suf = p.suffix.lower()
    if suf in (".f", ".fl", ".filelist"):
        return "filelist"
    if suf == ".fst":
        return "fst"
    if suf == ".vcd":
        return "vcd"
    if suf in (".flog", ".diag"):
        return "flog"
    if suf == ".sdf":
        return "sdf"
    if suf == ".upf":
        return "upf"
    if suf == ".lib":
        return "liberty"
    if suf in (".spf", ".stil"):
        return "stil"
    if suf in (".scandef", ".def"):
        return "scandef"
    if suf == ".tcd":
        return "tcd"

    try:
        head = p.read_text(encoding="utf-8", errors="ignore")[:4096]
    except OSError:
        return None

    if suf == ".json" and '"scan_chains"' in head and '"test_protocol"' in head:
        return "scan_spec"
    if "$timescale" in head or "$enddefinitions" in head:
        return "vcd"
    if "SCANCHAINS" in head and "DESIGN" in head:
        return "scandef"
    if re.search(r"\bSTIL\s+1\.", head) or ("ScanStructures" in head and "Signals" in head):
        return "stil"
    if "(DELAYFILE" in head and "(SDFVERSION" in head:
        return "sdf"
    if re.search(r"\bmodule\s+[A-Za-z_]", head) or suf in (".v", ".vg", ".sv"):
        return "tb" if _is_testbench_file(p) else "rtl"
    if suf == ".log":
        if re.search(r"(miscompare|mismatch|FAIL_PAT|SCNFAIL|SSN_FAIL|expected\s+[01LHXZ]|EXP=[01LHXZ])", head, re.I):
            return "flog"
        return "sim_log"
    return None


def _build_env_byom_adapter() -> Optional[Any]:
    try:
        from bug_arena.byom_live_arena import AnthropicBYOMAdapter, OpenAICompatibleBYOMAdapter
    except ImportError:
        return None

    if os.environ.get("OPENAI_API_KEY"):
        return OpenAICompatibleBYOMAdapter(
            model=os.environ.get("BYOM_MODEL", "gpt-4o-mini"),
            base_url=os.environ.get("OPENAI_BASE_URL", "https://api.openai.com/v1"),
            api_key=os.environ["OPENAI_API_KEY"],
            sanitize_ip=True,
        )
    if os.environ.get("ANTHROPIC_API_KEY"):
        return AnthropicBYOMAdapter(
            model=os.environ.get("ANTHROPIC_MODEL", "claude-3-5-sonnet-latest"),
            api_key=os.environ["ANTHROPIC_API_KEY"],
            sanitize_ip=True,
        )
    return None


def run_debug_inputs(
    inputs: Sequence[Union[str, Path]],
    *,
    out_dir: Optional[Path] = None,
    verify_replay: Optional[bool] = None,
    use_byom: bool = False,
    byom_adapter: Optional[Any] = None,
    open_ui: bool = False,
    tag: Optional[str] = None,
    precompiled_simv: Optional[Path] = None,
    ucli_script: Optional[Path] = None,
    max_cegar_rounds: int = 3,
) -> Dict[str, Any]:
    """
        Zero-copy multi-directory / mixed-file / YAML manifest DFTSkills debug entrypoint.
    Never mutates any input directory; writes all outputs strictly under `out_dir`.
    """
    raw_paths = [Path(x).resolve() for x in inputs if str(x).strip()]
    if not raw_paths:
        return {
            "status": "INPUT_INVALID",
            "admission_status": "INPUT_INVALID",
            "evidence_grade_level": 0,
            "evidence_grade": "INPUT_INVALID",
            "missing_required_inputs": ["no input paths supplied"],
            "root_cause_summary": "No input directory, file, or dftskills.yaml supplied.",
        }

    missing_paths = [str(p) for p in raw_paths if not p.exists()]
    if missing_paths:
        return {
            "status": "INPUT_INVALID",
            "admission_status": "INPUT_INVALID",
            "evidence_grade_level": 0,
            "evidence_grade": "INPUT_INVALID",
            "missing_required_inputs": [f"path not found: {m}" for m in missing_paths],
            "root_cause_summary": f"Input path(s) not found: {', '.join(missing_paths)}",
        }

    # Step 1: Load config if a `dftskills.yaml`/`specproof.yaml` was passed directly or lives in an input dir
    cfg: Dict[str, Any] = {}
    cfg_base = raw_paths[0].parent if raw_paths[0].is_file() else raw_paths[0]
    expanded_paths: List[Path] = []
    for p in raw_paths:
        if p.is_file() and p.name.lower() in (
            "dftskills.yaml",
            "dftskills.yml",
            "dftskills.json",
            "specproof.yaml",
            "specproof.yml",
            "specproof.json",
        ):
            cfg = _load_config_file(p)
            cfg_base = p.parent
            for item in cfg.get("inputs") or []:
                rp = _resolve_override_path(cfg_base, item)
                if rp is not None:
                    expanded_paths.append(rp)
        else:
            expanded_paths.append(p)
            if p.is_dir() and not cfg:
                d_cfg, d_base = _load_optional_config(p)
                if d_cfg:
                    cfg, cfg_base = d_cfg, d_base
                    for item in cfg.get("inputs") or []:
                        rp = _resolve_override_path(cfg_base, item)
                        if rp is not None and rp not in expanded_paths:
                            expanded_paths.append(rp)

    anchor_name = raw_paths[0].stem if raw_paths[0].is_file() else raw_paths[0].name
    eff_tag = tag or str(cfg.get("tag") or anchor_name or "atpg_debug")
    if out_dir is not None:
        eff_out = Path(out_dir).resolve()
    elif cfg.get("out_dir"):
        p_out = Path(str(cfg["out_dir"]))
        eff_out = p_out if p_out.is_absolute() else (cfg_base / p_out).resolve()
    else:
        eff_out = (cfg_base.parent / f"dftskills_out_{eff_tag}").resolve()
    eff_out.mkdir(parents=True, exist_ok=True)

    eff_replay = (
        bool(verify_replay)
        if verify_replay is not None
        else bool(cfg.get("verify_replay", False))
    )
    eff_precomp = precompiled_simv or _resolve_override_path(cfg_base, cfg.get("precompiled_simv"))
    eff_ucli = ucli_script or _resolve_override_path(cfg_base, cfg.get("ucli_script"))

    # Step 2: Aggregate explicit files (high priority) + directory F1 scans (zero-copy)
    explicit_by_role: Dict[str, List[Path]] = {}
    dir_by_role: Dict[str, List[Path]] = {}

    def _push(bucket: Dict[str, List[Path]], role: str, path: Path) -> None:
        arr = bucket.setdefault(role, [])
        if path not in arr:
            arr.append(path)

    for p in expanded_paths:
        if p.is_file():
            role = _classify_explicit_file(p)
            if role:
                _push(explicit_by_role, role, p)
        elif p.is_dir():
            f1 = inspect_raw_artifacts(p)
            roles = f1.payload.get("classified_files") or {}
            for fl in sorted(
                x for x in p.rglob("*") if x.is_file() and x.suffix.lower() in (".f", ".fl", ".filelist")
            ):
                _push(dir_by_role, "filelist", fl.resolve())
            for r_p in [Path(x).resolve() for x in (roles.get("rtl") or [])]:
                _push(dir_by_role, "tb" if _is_testbench_file(r_p) else "rtl", r_p)
            for rk in ("vcd", "fst", "flog", "stil", "scandef", "tcd", "liberty", "sdf", "upf", "scan_spec"):
                for item in roles.get(rk) or []:
                    _push(dir_by_role, rk, Path(item).resolve())
            for raw_fl in sorted(
                x for x in p.rglob("*") if x.is_file() and x.suffix.lower() in (".flog", ".diag")
            ):
                _push(dir_by_role, "flog", raw_fl.resolve())
            for lg in sorted(p.rglob("*.log")):
                lg_r = lg.resolve()
                if lg_r not in (dir_by_role.get("flog") or []):
                    _push(dir_by_role, "sim_log", lg_r)

    def _pick(role: str, cfg_key: Optional[str] = None) -> Optional[Path]:
        if cfg_key and cfg.get(cfg_key):
            ov = _resolve_override_path(cfg_base, cfg.get(cfg_key))
            if ov is not None:
                return ov
        if explicit_by_role.get(role):
            return explicit_by_role[role][0]
        if dir_by_role.get(role):
            return dir_by_role[role][0]
        return None

    rtl_p = _pick("filelist", "filelist") or _pick("rtl", "rtl")
    tb_p = _pick("tb", "tb")
    vcd_p = _pick("vcd", "vcd")
    fst_p = _pick("fst", "fst")
    flog_p = _pick("flog", "flog")
    stil_p = _pick("stil", "stil")
    scandef_p = _pick("scandef", "scandef")
    tcd_p = _pick("tcd", "tcd")
    lib_p = _pick("liberty", "liberty")
    sdf_p = _pick("sdf", "sdf")
    upf_p = _pick("upf", "upf")
    spec_p = _pick("scan_spec", "scan_spec")
    sim_log_p = _pick("sim_log", "sim_log")

    # Surface any unresolved multi-candidate ambiguity for transparent UX
    ambiguous: Dict[str, List[str]] = {}
    for role_k, cfg_k in (("rtl", "rtl"), ("vcd", "vcd")):
        if not cfg.get(cfg_k) and not explicit_by_role.get(role_k) and len(dir_by_role.get(role_k) or []) > 1:
            ambiguous[role_k] = [str(x) for x in dir_by_role[role_k]]

    missing_req: List[str] = []
    if rtl_p is None:
        missing_req.append("netlist (.v / .vg / .f)")
    if vcd_p is None and fst_p is None:
        missing_req.append("waveform (.vcd / .fst)")
    if missing_req:
        return {
            "status": "INPUT_INVALID",
            "admission_status": "INPUT_INVALID",
            "evidence_grade_level": 0,
            "evidence_grade": "INPUT_INVALID",
            "missing_required_inputs": missing_req,
            "discovered_inputs": {
                "rtl": str(rtl_p) if rtl_p else "",
                "vcd": str(vcd_p or fst_p) if (vcd_p or fst_p) else "",
                "flog": str(flog_p) if flog_p else "",
            },
            "root_cause_summary": f"Missing required input(s): {', '.join(missing_req)}.",
        }

    # Step 3: Auto-extract `atpg_scan_spec.json` into writable `eff_out` if not provided
    work_spec_p = eff_out / "_auto_scan_spec.json"
    if spec_p is not None and spec_p.exists():
        work_spec_p.write_text(spec_p.read_text(encoding="utf-8", errors="ignore"), encoding="utf-8")
    else:
        ScanTopologyExtractor.extract_from_netlist(
            verilog_or_filelist=rtl_p,
            stil_path=stil_p,
            scandef_path=scandef_p,
            output_spec_path=work_spec_p,
        )

    # Step 4: F2 admission gate + optional BYOM multi-round CEGAR self-correction
    dialect_p: Optional[Path] = None
    f2 = verify_spec_and_admission(
        netlist_path=rtl_p,
        scan_spec_path=work_spec_p,
        vcd_path=vcd_p,
        flog_path=flog_p,
        scandef_path=scandef_p,
        stil_path=stil_p,
    )
    cegar_rounds_run = 0
    if not f2.ok and (use_byom or byom_adapter is not None):
        adapter = byom_adapter or _build_env_byom_adapter()
        if adapter is not None:
            try:
                from bug_arena.byom_live_arena import CounterexampleSanitizer
            except ImportError:
                CounterexampleSanitizer = None

            spec_obj = json.loads(work_spec_p.read_text(encoding="utf-8"))
            cur_ces = list(f2.payload.get("actionable_counterexamples") or [])
            for r_idx in range(1, max(1, int(max_cegar_rounds)) + 1):
                if not cur_ces:
                    break
                cegar_rounds_run = r_idx
                san = (
                    CounterexampleSanitizer()
                    if (CounterexampleSanitizer is not None and getattr(adapter, "sanitize_ip", True))
                    else None
                )
                ces_in = san.sanitize_counterexamples(cur_ces) if san else list(cur_ces)
                prop = adapter.propose_cegar_repair(counterexamples=ces_in, round_index=r_idx)
                patches = san.restore_spec_patches(prop.spec_patches) if san else list(prop.spec_patches)
                for p_item in patches:
                    occ_id = str(p_item.get("occ_id") or "")
                    fld = str(p_item.get("field") or "")
                    repl = str(p_item.get("replacement") or "")
                    for occ in spec_obj.get("clock_controllers") or []:
                        if isinstance(occ, dict) and (not occ_id or str(occ.get("occ_id") or "") == occ_id):
                            if fld:
                                occ[fld] = repl
                work_spec_p.write_text(json.dumps(spec_obj, indent=2), encoding="utf-8")

                if prop.dialect_regex:
                    dialect_p = eff_out / "_byom_dialect.json"
                    dialect_p.write_text(
                        json.dumps(
                            {
                                "profiles": [
                                    {
                                        "profile_id": f"byom_debug_r{r_idx}",
                                        "vendor_family": "BYOM_Synthesized",
                                        "record_type": "scan_mismatch",
                                        "coordinate_type": "PATTERN_SHIFT",
                                        "cycle_index_base": 0,
                                        "line_regex": prop.dialect_regex,
                                    }
                                ]
                            },
                            indent=2,
                        ),
                        encoding="utf-8",
                    )

                f2 = verify_spec_and_admission(
                    netlist_path=rtl_p,
                    scan_spec_path=work_spec_p,
                    vcd_path=vcd_p,
                    flog_path=flog_p,
                    scandef_path=scandef_p,
                    stil_path=stil_p,
                    dialect_profile_path=dialect_p,
                )
                if f2.ok:
                    break
                cur_ces = list(f2.payload.get("actionable_counterexamples") or [])

    # Step 5: Run deterministic DFTSkills diagnosis (emits JSON + MD + Web UI HTML)
    report = ATPGController.run_atpg_diagnosis(
        verilog_or_filelist=rtl_p,
        vcd_path=vcd_p or fst_p,  # type: ignore[arg-type]
        output_dir=eff_out,
        scan_spec_json=work_spec_p,
        stil_path=stil_p,
        scandef_path=scandef_p,
        tcd_report_path=tcd_p,
        failure_log_path=flog_p,
        liberty_path=lib_p,
        dialect_profile_path=dialect_p,
        sdf_path=sdf_p,
        sim_log_path=sim_log_p,
        upf_path=upf_p,
        design_tb_path=tb_p,
        verify_replay=eff_replay,
        scenario_tag=eff_tag,
        precompiled_artifact_path=eff_precomp,
        ucli_script_path=eff_ucli,
    )
    report["debug_entrypoint"] = {
        "inputs": [str(p) for p in raw_paths],
        "out_dir": str(eff_out),
        "config_used": bool(cfg),
        "cegar_rounds_run": cegar_rounds_run,
        "ambiguous_candidates": ambiguous,
        "discovered_inputs": {
            "rtl": str(rtl_p) if rtl_p else "",
            "tb": str(tb_p) if tb_p else "",
            "vcd": str(vcd_p or fst_p) if (vcd_p or fst_p) else "",
            "flog": str(flog_p) if flog_p else "",
            "stil": str(stil_p) if stil_p else "",
            "scandef": str(scandef_p) if scandef_p else "",
            "sim_log": str(sim_log_p) if sim_log_p else "",
        },
    }

    if open_ui and report.get("html_report_path"):
        import webbrowser

        webbrowser.open(Path(str(report["html_report_path"])).resolve().as_uri())

    return report


def run_debug_directory(
    dump_dir: Path,
    *,
    out_dir: Optional[Path] = None,
    verify_replay: Optional[bool] = None,
    use_byom: bool = False,
    byom_adapter: Optional[Any] = None,
    open_ui: bool = False,
    tag: Optional[str] = None,
    precompiled_simv: Optional[Path] = None,
    ucli_script: Optional[Path] = None,
    max_cegar_rounds: int = 3,
) -> Dict[str, Any]:
    """Backwards-compatible single-directory wrapper around `run_debug_inputs`."""
    return run_debug_inputs(
        [dump_dir],
        out_dir=out_dir,
        verify_replay=verify_replay,
        use_byom=use_byom,
        byom_adapter=byom_adapter,
        open_ui=open_ui,
        tag=tag,
        precompiled_simv=precompiled_simv,
        ucli_script=ucli_script,
        max_cegar_rounds=max_cegar_rounds,
    )
