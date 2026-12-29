#!/usr/bin/env python3
"""
SpecProof™ Production Command-Line Interface (`specproof_cli.py`).

Usage Examples:
  1. Diagnose a multi-file SystemVerilog SoC with Synopsys/Cadence STIL (.spf),
     Zero-Template IC3/PDR CEGAR, Multi-Clock CDC, and Phase-3 Trace IP Synthesis:
     $ python specproof_cli.py diagnose \\
         -f benchmarks/case3_multifile_hierarchical_soc/filelist.f \\
         --proto benchmarks/case3_multifile_hierarchical_soc/protocol_map.json \\
         --stil artifacts/case3_multifile_soc_out/synopsys_tetramax_unload.spf \\
         --mode free_cegar \\
         --gen-trace-ip \\
         -o artifacts/cli_out

  2. Diagnose a single-file SystemVerilog design with DEF 5.8 SCANCHAINS + raw JTAG TDO bitstream:
     $ python specproof_cli.py diagnose \\
         --rtl benchmarks/case2_production_sv_noc_router/noc_vc_router.sv \\
         --proto benchmarks/case2_production_sv_noc_router/protocol_map.json \\
         --scandef artifacts/case2_sv_out/noc_vc_router.def \\
         --tdo artifacts/case2_sv_out/noc_vc_router_tdo.bit \\
         --mode symbolic_invariant \\
         -o artifacts/cli_sv_out

  3. Run the complete 8-Scenario Industrial Benchmark & Verification Suite:
     $ python specproof_cli.py benchmark-suite
"""

import argparse
from pathlib import Path
import sys

def _load_deadlock_runtime():
    from run_mvp import execute_diagnosis, main as run_full_benchmark_suite

    return execute_diagnosis, run_full_benchmark_suite


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="specproof",
        description="SpecProof™ Post-Silicon Formal Deadlock Diagnosis & Hardware Trace IP Synthesizer",
    )
    subparsers = parser.add_subparsers(dest="subcommand", required=True)

    # Subcommand 1: `diagnose`
    diag_p = subparsers.add_parser(
        "diagnose",
        help="Run formal backward deadlock diagnosis on an RTL module or -f filelist.f project",
    )
    rtl_group = diag_p.add_mutually_exclusive_group(required=True)
    rtl_group.add_argument(
        "-f", "--filelist",
        type=Path,
        help="Path to multi-file EDA project filelist (-f filelist.f)",
    )
    rtl_group.add_argument(
        "--rtl",
        type=Path,
        help="Path to single-file Verilog (.v) or SystemVerilog (.sv) module",
    )

    diag_p.add_argument(
        "--proto",
        type=Path,
        required=True,
        help="Path to protocol_map.json specifying handshake channels and clock domains",
    )
    diag_p.add_argument(
        "--stil",
        type=Path,
        default=None,
        help="Path to Synopsys DFTMAX / Cadence Modus IEEE 1450.1 STIL (.spf / .stil) scan unload file",
    )
    diag_p.add_argument(
        "--scandef",
        type=Path,
        default=None,
        help="Path to IEEE 1450 / DEF 5.8 SCANCHAINS (.def / .scandef) file",
    )
    diag_p.add_argument(
        "--tdo",
        type=Path,
        default=None,
        help="Path to raw IEEE 1149.1 JTAG TDO serial bitstream (.bit)",
    )
    diag_p.add_argument(
        "--anchor-json",
        type=Path,
        default=None,
        help="Path to normalized Anchor Spec JSON file",
    )
    diag_p.add_argument(
        "--mode",
        choices=["free_cegar", "symbolic_invariant", "clean_reset"],
        default="free_cegar",
        help="Pre-state (s_0) initialization mode (default: free_cegar)",
    )
    diag_p.add_argument(
        "--no-maxsmt",
        action="store_true",
        help="Disable MaxSMT clock-stop skew / dirty scan-bit auto-healing",
    )
    diag_p.add_argument(
        "--gen-trace-ip",
        action="store_true",
        help="Synthesize Phase-3 Hardware Trace IP (.sv + SV bind) and run closed-loop ambiguity proof",
    )
    diag_p.add_argument(
        "--frontend",
        choices=["native", "yosys-btor2"],
        default="native",
        help="Compiler frontend pipeline: 'native' AST or 'yosys-btor2' (pyslang + Yosys .btor2/.json)",
    )
    diag_p.add_argument(
        "--solver-backend",
        choices=["z3", "cvc5", "cadical", "bitwuzla", "portfolio"],
        default="z3",
        help="Native C++ solver backend engine (default: z3)",
    )
    diag_p.add_argument(
        "--incremental-max-k",
        type=int,
        default=None,
        help="Enable Incremental Multi-Step BMC unrolling from k=1 up to K_max",
    )
    diag_p.add_argument(
        "-o", "--out-dir",
        type=Path,
        default=Path("artifacts/cli_run"),
        help="Output directory for VCD waveform, Verdi .rc, HTML v2.0 dashboard, and reports",
    )
    diag_p.add_argument(
        "--tag",
        type=str,
        default="cli_diagnosis",
        help="Tag suffix for generated artifacts (default: cli_diagnosis)",
    )
    diag_p.add_argument(
        "--lazy-ag",
        action="store_true",
        help="Enable Lazy Assume-Guarantee Cone Controller (starts from minimal whitebox seed and auto-expands blamed boundary instances)",
    )
    diag_p.add_argument(
        "--focus-instance",
        action="append",
        default=None,
        help="Initial whitebox child instance(s) to elaborate when using scoped elaboration or --lazy-ag",
    )
    diag_p.add_argument(
        "--verify-vcd",
        type=Path,
        default=None,
        help="Optional Golden simulation .vcd file to verify backward state reconstruction fidelity against",
    )

    # Subcommand 2: `benchmark-suite`
    subparsers.add_parser(
        "benchmark-suite",
        help="Execute the full 8-scenario SpecProof Phase 1 + Phase 2 + Phase 3 benchmark suite",
    )

    # Subcommand 3: `init-proto` (Zero-Handwriting Automated Protocol & Probe Map Extractor)
    init_p = subparsers.add_parser(
        "init-proto",
        help="Automatically scan RTL / -f filelist.f to generate protocol_map.json",
    )
    init_group = init_p.add_mutually_exclusive_group(required=True)
    init_group.add_argument("-f", "--filelist", type=Path, help="Path to -f filelist.f")
    init_group.add_argument("--rtl", type=Path, help="Path to single .sv/.v file")
    init_p.add_argument(
        "-o", "--output",
        type=Path,
        default=Path("artifacts/auto_protocol_map.json"),
        help="Output path for generated protocol_map.json",
    )
    init_p.add_argument(
        "--family",
        type=str,
        default="TileLink",
        help="Protocol family tag (AXI4, TileLink, Generic_ValidReady, Credit_ReqGrant, Custom_NoC)",
    )

    # Subcommand 4: `capture-crash` (Zero-stall_cnt VCD Steady-State Crash Extractor)
    cap_p = subparsers.add_parser(
        "capture-crash",
        help="Extract IEEE 1450.1 STIL (.spf) crash scan dump from a simulation .vcd waveform (zero stall_cnt required)",
    )
    cap_group = cap_p.add_mutually_exclusive_group(required=True)
    cap_group.add_argument("-f", "--filelist", type=Path, help="Path to -f filelist.f")
    cap_group.add_argument("--rtl", type=Path, help="Path to single .sv/.v file")
    cap_p.add_argument(
        "--proto",
        type=Path,
        required=True,
        help="Path to protocol_map.json",
    )
    cap_p.add_argument(
        "--from-vcd",
        type=Path,
        required=True,
        help="Path to simulation .vcd waveform file",
    )
    cap_p.add_argument(
        "--stall-horizon",
        type=int,
        default=4,
        help="Consecutive stalled clock cycles required to trigger crash horizon (default: 4)",
    )
    cap_p.add_argument(
        "--scan-ratio",
        type=float,
        default=1.0,
        help="Fraction of control state registers included in DFT scan chain (default: 1.0)",
    )
    cap_p.add_argument(
        "-o", "--output",
        type=Path,
        default=Path("artifacts/crash_unload.spf"),
        help="Output path for extracted IEEE 1450.1 STIL (.spf) file",
    )

    # Subcommand 5: `atpg-diagnose` (Multi-Vendor ATPG Scan Simulation SAT/MaxSAT Debugger)
    atpg_p = subparsers.add_parser(
        "atpg-diagnose",
        help="Diagnose ATPG scan simulation failures from a gate-level netlist or filelist (Shift Broken, Capture Dual-Rail X/Mismatch, EDT/DFTMAX Compression)",
    )
    atpg_group = atpg_p.add_mutually_exclusive_group(required=True)
    atpg_group.add_argument(
        "-f",
        "--filelist",
        type=Path,
        help="Multi-file gate-netlist filelist (.f / .flist)",
    )
    atpg_group.add_argument(
        "--rtl",
        type=Path,
        help="Single gate-level netlist (.v / .vg / .sv). Historical flag name; use -f for a filelist",
    )
    atpg_group.add_argument(
        "--manifest",
        type=Path,
        help="Path to Phase 2 versioned ATPG project manifest JSON (specs/atpg_project_manifest.schema.json)",
    )
    atpg_group.add_argument(
        "--bundle",
        type=Path,
        help="M1 diagnosis input bundle JSON (specs/diagnosis_input_bundle.schema.json)",
    )
    atpg_p.add_argument(
        "--vcd",
        type=Path,
        default=None,
        help="Path to ATPG scan simulation .vcd waveform file (required unless --manifest is used)",
    )
    atpg_p.add_argument(
        "--cell-semantics-profile",
        type=str,
        default=None,
        help="Optional Foundry cell semantics profile ID from rules/cell_semantics.json",
    )
    atpg_p.add_argument(
        "--cell-semantics-catalog",
        type=Path,
        default=None,
        help="Optional custom Foundry cell semantics catalog JSON path",
    )
    atpg_p.add_argument(
        "--tb-hierarchy-prefix",
        type=str,
        default="",
        help="Optional testbench DUT instance scope prefix (e.g. top_tb.u_soc.u_dut or /tb/dut)",
    )
    atpg_p.add_argument(
        "--scan-spec",
        type=Path,
        default=None,
        help="Optional Canonical Scan IR JSON spec (atpg_scan_spec.json)",
    )
    atpg_p.add_argument(
        "--stil",
        type=Path,
        default=None,
        help="Optional Synopsys TMAX / Tessent / Modus IEEE 1450 STIL (.spf / .stil) file",
    )
    atpg_p.add_argument(
        "--scandef",
        type=Path,
        default=None,
        help="Optional DEF 5.8 SCANCHAINS (.def / .scandef) file",
    )
    atpg_p.add_argument(
        "--tcd",
        type=Path,
        default=None,
        help="Optional Tessent .tcd or TMAX tabular report_scan_cells file",
    )
    atpg_p.add_argument(
        "--flog",
        type=Path,
        default=None,
        help="Optional gate-sim mismatch failure log (.flog / .diag)",
    )
    atpg_p.add_argument(
        "--liberty",
        type=Path,
        default=None,
        help="Optional Foundry standard-cell Liberty (.lib) file for gate-level netlist compilation",
    )
    atpg_p.add_argument(
        "--dialect-profile",
        type=Path,
        default=None,
        help="Optional project-level Declarative Dialect Profile JSON override",
    )
    atpg_p.add_argument(
        "--no-window-slice",
        action="store_true",
        help="Disable Phase 2B on-demand COI signal & time-window VCD slicing",
    )
    atpg_p.add_argument(
        "--center-cycle",
        type=int,
        default=None,
        help="Optional target failure cycle for O(radius) streaming VCD window skipping & early termination",
    )
    atpg_p.add_argument(
        "--window-radius",
        type=int,
        default=8,
        help="Number of cycles before/after --center-cycle to retain during streaming VCD slice (default: 8)",
    )
    atpg_p.add_argument(
        "--verify-replay",
        action="store_true",
        help="Run real netlist/TB replay (micro-cone is only a unit check) and upgrade evidence to VERIFIED_BY_REPLAY when the 5-step replay passes",
    )
    atpg_p.add_argument(
        "--mode",
        choices=["auto", "shift_broken", "capture_x", "edt_decompression"],
        default="auto",
        help="ATPG diagnosis mode (default: auto-detect from STIL/VCD divergence phase)",
    )
    atpg_p.add_argument(
        "--tag",
        type=str,
        default="atpg_run",
        help="Scenario tag for generated JSON/Markdown reports",
    )
    atpg_p.add_argument(
        "-o", "--out-dir",
        type=Path,
        default=Path("artifacts/atpg_cli_out"),
        help="Output directory for ATPG diagnosis artifacts",
    )
    atpg_p.add_argument(
        "--max-solutions",
        type=int,
        default=12,
        help="Maximum candidate solutions to display in MBD/shift diagnosis (never decides uniqueness)",
    )
    atpg_p.add_argument(
        "--solver-timeout-ms",
        type=int,
        default=None,
        help="Per-solver Z3 timeout in milliseconds (downgrades to INCONCLUSIVE on UNKNOWN/TIMEOUT)",
    )
    atpg_p.add_argument(
        "--max-edt-candidates",
        type=int,
        default=2,
        help="Maximum candidate internal chains to display in EDT MaxSAT (never decides uniqueness)",
    )
    atpg_p.add_argument(
        "--max-capture-x-alternatives",
        type=int,
        default=None,
        help="Maximum alternative X-sources to enumerate in Capture-X Dual-Rail SAT",
    )
    atpg_p.add_argument(
        "--open-ui",
        action="store_true",
        help="Open the generated self-contained Web UI HTML report (with interactive waveform) in the default browser",
    )

    # Subcommand 6: `debug` (Zero-Friction Multi-Dir / Mixed-File / YAML Entrypoint)
    dbg_p = subparsers.add_parser(
        "debug",
        help="Zero-friction ATPG debug from one or more directories, explicit files, or a specproof.yaml manifest (read-only, zero-copy; emits Web UI + RTL diff patch)",
    )
    dbg_p.add_argument(
        "inputs",
        nargs="+",
        type=Path,
        help="One or more input directories, concrete files (.v/.f/.vcd/.flog/.spf/...), or a specproof.yaml manifest",
    )
    dbg_p.add_argument(
        "-o",
        "--out-dir",
        type=Path,
        default=None,
        help="Output directory for JSON/MD/Web UI reports (default: sibling specproof_out_<tag>)",
    )
    dbg_p.add_argument(
        "--verify-replay",
        action="store_true",
        help="Run closed-loop design replay verification to upgrade evidence to L5",
    )
    dbg_p.add_argument(
        "--byom",
        action="store_true",
        help="Enable BYOM LLM CEGAR self-correction when F2 encounters wild log dialects or non-standard specs (reads OPENAI_API_KEY/OPENAI_BASE_URL/BYOM_MODEL or ANTHROPIC_API_KEY)",
    )
    dbg_p.add_argument(
        "--open-ui",
        action="store_true",
        help="Open the generated Web UI HTML report in the default browser",
    )
    dbg_p.add_argument(
        "--tag",
        type=str,
        default=None,
        help="Optional report tag (default: dump_dir name)",
    )
    dbg_p.add_argument(
        "--precompiled-simv",
        type=Path,
        default=None,
        help="Optional precompiled simulator artifact for recompile-free UCLI replay",
    )
    dbg_p.add_argument(
        "--ucli-script",
        type=Path,
        default=None,
        help="Optional UCLI/Tcl replay script (audited fail-closed before execution)",
    )

    from engine.atpg.agent.cli_args import add_agent_run_parser

    add_agent_run_parser(subparsers)
    return parser


DEADLOCK_SUBCOMMANDS = {"benchmark-suite", "init-proto", "capture-crash", "diagnose"}
DEADLOCK_MODULE_PREFIXES = (
    "run_mvp",
    "analyzer",
    "mvp",
    "engine.lazy_ag_controller",
    "engine.vcd_crash_extractor",
    "engine.incremental_bmc",
    "engine.cegar_refiner",
    "engine.solver_",
    "engine.witness_builder",
    "engine.anchor_loader",
    "engine.vcd_exporter",
    "frontend_passes.auto_protocol_extractor",
    "frontend_passes.compiler",
    "frontend_passes.btor2_loader",
    "frontend_passes.pass_manager",
    "frontend_passes.invariant_synthesizer",
    "frontend_passes.cdc_partitioner",
    "frontend_passes.coi_pruner",
)


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return _dispatch(parser, args)
    except ModuleNotFoundError as exc:
        name = exc.name or ""
        if args.subcommand in DEADLOCK_SUBCOMMANDS and name.startswith(DEADLOCK_MODULE_PREFIXES):
            raise SystemExit(
                f"[specproof] '{args.subcommand}' needs the deadlock diagnosis runtime, "
                f"which is not part of this distribution (missing module: {name}). "
                "Use 'atpg-diagnose' or 'agent-run'."
            ) from exc
        raise


def _dispatch(parser: argparse.ArgumentParser, args: argparse.Namespace) -> int:
    if args.subcommand == "benchmark-suite":
        _, run_full_benchmark_suite = _load_deadlock_runtime()
        run_full_benchmark_suite()
        return 0

    if args.subcommand == "init-proto":
        from frontend_passes.auto_protocol_extractor import AutoProtocolExtractor
        target = args.filelist if args.filelist is not None else args.rtl
        pmap = AutoProtocolExtractor.extract_protocol_map(
            verilog_or_filelist=target,
            output_json_path=args.output,
            protocol_family=args.family,
        )
        print(
            f"[SpecProof init-proto] Generated {args.output} for module '{pmap['module']}' "
            f"({len(pmap['channels'])} channels, {len(pmap['candidate_probe_points'])} probes)"
        )
        return 0

    if args.subcommand == "capture-crash":
        from engine.vcd_crash_extractor import VCDCrashExtractor
        target = args.filelist if args.filelist is not None else args.rtl
        res = VCDCrashExtractor.extract_crash_stil_from_vcd(
            verilog_or_filelist=target,
            vcd_path=args.from_vcd,
            protocol_map_path=args.proto,
            stil_out_path=args.output,
            stall_horizon_cycles=args.stall_horizon,
            scan_coverage_ratio=args.scan_ratio,
        )
        print(
            f"[SpecProof capture-crash] Extracted {res.stil_spf_path} at cycle T={res.detected_crash_cycle} "
            f"({res.detection_method}, blocked={res.blocked_channels_at_crash}, "
            f"scan_cells={res.captured_scan_cells}/{res.total_rtl_state_regs})"
        )
        return 0

    if args.subcommand == "agent-run":
        from engine.atpg.agent.headless_runner import run_headless_agent

        return run_headless_agent(args)

    if args.subcommand == "debug":
        from engine.atpg.debug_entrypoint import run_debug_inputs

        rep = run_debug_inputs(
            args.inputs,
            out_dir=args.out_dir,
            verify_replay=True if args.verify_replay else None,
            use_byom=bool(args.byom),
            open_ui=bool(args.open_ui),
            tag=args.tag,
            precompiled_simv=args.precompiled_simv,
            ucli_script=args.ucli_script,
        )
        print("=" * 96)
        print(
            f"[SpecProof debug] Module={rep.get('module', '-')} | "
            f"Grade=L{rep.get('evidence_grade_level', '?')} ({rep.get('evidence_grade', '-')}) | "
            f"Status={rep.get('status')}"
        )
        print(f"  [Verdict]        : {rep.get('production_summary') or rep.get('root_cause_summary')}")
        if rep.get("missing_required_inputs"):
            print(f"  [Missing Inputs] : {rep.get('missing_required_inputs')}")
        amb = (rep.get("debug_entrypoint") or {}).get("ambiguous_candidates") or {}
        if amb:
            print(f"  [Note Ambiguous] : {amb} (pass explicit file path to pin)")
        if rep.get("html_report_path"):
            print(f"  [Web UI Report]  : {rep.get('html_report_path')}")
        print("=" * 96)
        return 0 if rep.get("status") != "INPUT_INVALID" else 1

    if args.subcommand == "atpg-diagnose":
        from engine.atpg.atpg_controller import ATPGController

        if getattr(args, "bundle", None) is not None:
            from engine.atpg.io.diagnosis_bundle import load_diagnosis_bundle

            bundle = load_diagnosis_bundle(args.bundle)
            rep = ATPGController.run_atpg_diagnosis(
                verilog_or_filelist=bundle.rtl_or_filelist,
                vcd_path=bundle.vcd_path,
                output_dir=args.out_dir,
                scan_spec_json=bundle.scan_spec,
                stil_path=bundle.stil,
                scandef_path=bundle.scandef,
                tcd_report_path=bundle.tcd or args.tcd,
                failure_log_path=bundle.flog,
                liberty_path=bundle.liberty,
                dialect_profile_path=bundle.dialect_profile or args.dialect_profile,
                wgl_path=bundle.wgl,
                sdf_path=bundle.sdf,
                fsdb_path=bundle.fsdb_path,
                golden_vcd_path=bundle.golden_vcd,
                design_tb_path=bundle.tb,
                enable_on_demand_slicing=(not args.no_window_slice),
                center_cycle=args.center_cycle,
                window_radius=args.window_radius,
                verify_replay=bool(args.verify_replay or bundle.verify_replay),
                mode=bundle.mode or args.mode,
                scenario_tag=args.tag if args.tag != "atpg_run" else bundle.bundle_id,
                max_solutions=args.max_solutions,
                solver_timeout_ms=args.solver_timeout_ms,
                max_edt_candidates=args.max_edt_candidates,
                max_capture_x_alternatives=args.max_capture_x_alternatives,
                cell_semantics_profile=bundle.cell_semantics_profile
                or args.cell_semantics_profile,
                cell_semantics_catalog_path=bundle.cell_semantics_catalog_path
                or args.cell_semantics_catalog,
                tb_hierarchy_prefix=bundle.tb_hierarchy_prefix or args.tb_hierarchy_prefix,
            )
            rep["diagnosis_bundle_id"] = bundle.bundle_id
            rep["diagnosis_bundle_source_hashes"] = dict(bundle.source_hashes)
        elif getattr(args, "manifest", None) is not None:
            rep = ATPGController.run_from_manifest(
                manifest_path=args.manifest,
                output_dir=args.out_dir,
                scenario_tag=args.tag if args.tag != "atpg_run" else None,
                verify_replay=args.verify_replay,
                mode=args.mode,
            )
        else:
            if args.vcd is None:
                parser.error("--vcd is required unless --bundle or --manifest is used")
            target = args.filelist if args.filelist is not None else args.rtl
            rep = ATPGController.run_atpg_diagnosis(
                verilog_or_filelist=target,
                vcd_path=args.vcd,
                output_dir=args.out_dir,
                scan_spec_json=args.scan_spec,
                stil_path=args.stil,
                scandef_path=args.scandef,
                tcd_report_path=args.tcd,
                failure_log_path=args.flog,
                liberty_path=args.liberty,
                dialect_profile_path=args.dialect_profile,
                enable_on_demand_slicing=(not args.no_window_slice),
                center_cycle=args.center_cycle,
                window_radius=args.window_radius,
                verify_replay=args.verify_replay,
                mode=args.mode,
                scenario_tag=args.tag,
                max_solutions=args.max_solutions,
                solver_timeout_ms=args.solver_timeout_ms,
                max_edt_candidates=args.max_edt_candidates,
                max_capture_x_alternatives=args.max_capture_x_alternatives,
                cell_semantics_profile=args.cell_semantics_profile,
                cell_semantics_catalog_path=args.cell_semantics_catalog,
                tb_hierarchy_prefix=args.tb_hierarchy_prefix,
            )
        fc = rep.get("failure_coordinates", {})
        prov = rep.get("specproof_provenance") or {}
        print("=" * 96)
        print(
            f"[SpecProof atpg-diagnose] Module={rep.get('module')} | "
            f"Mode={rep.get('diagnosed_mode')} | Status={rep.get('status')} | "
            f"Evidence={rep.get('evidence_status')}"
        )
        if prov:
            print(
                f"  [Provenance]     : engine={prov.get('engine_semver')} "
                f"ruleset={prov.get('ruleset_version')}/{prov.get('ruleset_hash')} "
                f"policy={prov.get('runtime_policy_id')}"
            )
            if prov.get("reproduce_command"):
                print(f"  [Reproduce]      : {prov.get('reproduce_command')}")
        print(
            f"  [Failure Coords] : phase={fc.get('phase')} chain={fc.get('chain_id')} "
            f"cell=#{fc.get('broken_cell_index')} ({fc.get('broken_cell_rtl_signal')}) "
            f"@ cycle={fc.get('first_fail_cycle')} (exp={fc.get('expected_symbol')}, sim={fc.get('simulated_symbol')})"
        )
        print(f"  [Root Cause]     : {rep.get('root_cause_summary')}")
        if rep.get("html_report_path"):
            print(f"  [Web UI Report]  : {rep.get('html_report_path')}")
            if getattr(args, "open_ui", False):
                import webbrowser

                webbrowser.open(Path(str(rep["html_report_path"])).resolve().as_uri())
        print("=" * 96)
        return 0 if rep.get("status") == "DIAGNOSED_ROOT_CAUSE" else 1

    if args.subcommand == "diagnose":
        verilog_target = args.filelist if args.filelist is not None else args.rtl
        if (
            args.stil is None
            and (args.scandef is None or args.tdo is None)
            and args.anchor_json is None
        ):
            parser.error(
                "Must provide one scan input source: --stil <file.spf>, OR (--scandef <file.def> --tdo <file.bit>), OR --anchor-json <file.json>"
            )

        print("=" * 96)
        print(f"SpecProof™ Production CLI — Target: {verilog_target} | Mode: {args.mode}")
        print("=" * 96)
        if args.lazy_ag:
            from engine.lazy_ag_controller import LazyAGController
            rep = LazyAGController.run_lazy_ag_diagnosis(
                filelist_path=verilog_target,
                protocol_map_path=args.proto,
                output_dir=args.out_dir,
                scenario_tag=args.tag,
                initial_focus_instances=args.focus_instance,
                start_mode=args.mode,
                enable_maxsmt_self_healing=(not args.no_maxsmt),
                scandef_path=args.scandef,
                raw_tdo_path=args.tdo,
                stil_spf_path=args.stil,
                anchor_json_path=args.anchor_json,
                enable_phase3_trace_ip_gen=args.gen_trace_ip,
                use_industrial_btor2_frontend=(args.frontend == "yosys-btor2"),
                solver_backend=args.solver_backend,
                incremental_bmc_max_k=args.incremental_max_k,
                verify_vcd_path=args.verify_vcd,
            )
        else:
            wb_insts = set(args.focus_instance) if args.focus_instance else None
            execute_diagnosis, _ = _load_deadlock_runtime()
            rep = execute_diagnosis(
                verilog_path=verilog_target,
                protocol_map_path=args.proto,
                output_dir=args.out_dir,
                scenario_tag=args.tag,
                start_mode=args.mode,
                enable_maxsmt_self_healing=(not args.no_maxsmt),
                scandef_path=args.scandef,
                raw_tdo_path=args.tdo,
                stil_spf_path=args.stil,
                anchor_json_path=args.anchor_json,
                enable_phase3_trace_ip_gen=args.gen_trace_ip,
                use_industrial_btor2_frontend=(args.frontend == "yosys-btor2"),
                solver_backend=args.solver_backend,
                incremental_bmc_max_k=args.incremental_max_k,
                whitebox_instances=wb_insts,
                verify_vcd_path=args.verify_vcd,
            )

        stats = rep["solver_stats"]
        coi = rep["coi_metrics"]
        print(f"  [Status]          : {rep['status']} ({stats['solve_time_ms']} ms, {stats['backend']})")
        print(f"  [COI Compression] : {coi['raw_state_bits']} bits -> {coi['pruned_state_bits']} bits "
              f"({coi['bit_reduction_ratio']*100:.1f}% reduction)")

        cdc = rep.get("cdc_partition_report", {})
        if cdc and len(cdc.get("clock_domains", {})) > 1:
            print(f"  [CDC Partition]   : {len(cdc['clock_domains'])} Async Clock Domains, "
                  f"{len(cdc['cdc_crossings'])} Crossings, "
                  f"Skew-Relaxed Boundary FFs: {cdc['skew_relaxed_boundary_regs']}")

        cegar = rep.get("cegar_refinement", {})
        if cegar and cegar.get("total_iterations", 0) > 0:
            print(f"  [IC3/PDR CEGAR]   : {cegar['total_iterations']} iterations "
                  f"({cegar['spurious_states_eliminated']} Spurious Pre-States Blocked)")

        loops = rep.get("deadlock_loops", [])
        if loops:
            lp = loops[0]
            if lp.get("anchor_nodes"):
                print(f"  [PAG Main Cycle]  : {' ==> '.join(lp['anchor_nodes'])}")
            print(f"  [Deadlock SCC]    : {' -> '.join(lp['nodes'])} (Entry at t={lp['cycle_detected']})")
            for rtl in lp.get("root_cause_rtl", []):
                print(f"    * {rtl['file']}:{rtl['line']} -> `{rtl['snippet']}`")

        lazy_tel = rep.get("lazy_ag_telemetry", {})
        if lazy_tel and lazy_tel.get("step_logs"):
            print(
                f"  [Lazy-AG Cone]    : Whitebox={lazy_tel.get('final_whitebox_instances')} | "
                f"Spared Blackbox={lazy_tel.get('final_blackbox_instances')} ({lazy_tel.get('iterations')} hops)"
            )

        vcd_fid = rep.get("vcd_fidelity", {})
        if vcd_fid and vcd_fid.get("verified"):
            print(
                f"  [VCD Fidelity]    : Terminal={vcd_fid['terminal_state_match_ratio']*100:.1f}% | "
                f"Channel={vcd_fid['protocol_channel_match_ratio']*100:.1f}% (T={vcd_fid['vcd_crash_cycle']})"
            )

        ip_gen = rep.get("trace_ip_generation", {})
        if ip_gen:
            print(f"  [Phase-3 Trace IP]: {ip_gen['ip_rtl_path']} ({ip_gen['total_storage_dff_bits']} DFFs / "
                  f"~{ip_gen['estimated_nand2_gates']} GE, -{ip_gen['area_saving_pct']}% Area)")
            print(f"  [Zero-Touch Bind] : {ip_gen['sv_bind_path']}")
            print(f"  [Ambiguity Proof] : Pre-IP={ip_gen['pre_ip_total_ambiguous_signal_cycles']} -> "
                  f"Post-IP={ip_gen['post_ip_total_ambiguous_signal_cycles']} "
                  f"({ip_gen['ambiguity_reduction_pct']}% Eliminated!)")

        print(f"  [Waveform VCD]    : {stats.get('vcd_path')}")
        print(f"  [Synopsys Verdi]  : {stats.get('verdi_rc_path')}")
        print(f"  [HTML v2.0 UI]    : {stats.get('html_dashboard_path')}")
        print(f"  [Markdown Report] : {args.out_dir / ('diagnosis_' + args.tag + '.md')}")
        print("=" * 96)
        return 0

    return 1


if __name__ == "__main__":
    sys.exit(main())
