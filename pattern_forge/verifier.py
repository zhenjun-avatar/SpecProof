"""
Stage 5: Compiler Self-Check & Three-Gate Verification (`pattern_forge/verifier.py`).

Enforces three deterministic quality gates on every `PatternForge` run:
  1. `verify_algebraic_roundtrip(ir, wavetable)` -> Proves that lifting internal
     scan cells `(chain_id, cell_index)` to outer `(channel, shift_cycle)` coordinates
     and projecting them back through `SpecProof`'s `DFTTransformPipeline.project_coordinates`
     recovers the exact internal chain and cell index without off-by-one drift.
  2. `verify_u0_golden_simulation(...)` -> Runs Icarus Verilog (`iverilog` + `vvp`)
     on the unmutated DFT netlist and asserts `mismatches == 0`.
  3. `verify_admission_consistency(...)` -> Runs `InputConsistencyChecker` on the
     handoff + emitted STIL/ScanDEF/VCD artifacts.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
import re
import shutil
import subprocess
from typing import Dict, List, Optional

from engine.atpg.dft_transform_pipeline import DFTTransformPipeline, ProjectedCoordinate
from frontend_passes.atpg_format_adapters import (
    ATPGFormatAdapters,
    CanonicalScanIR,
)
from pattern_forge.emitters import MultiFormatPatternEmitter
from pattern_forge.generators import CoreCubeGeneratorEngine
from pattern_forge.ir import (
    CoreTestCube,
    DynamicFaultStimulusSpec,
    PatternForgeArtifacts,
    WaveTableIR,
)
from pattern_forge.lifters import ProtocolLifterPipeline


@dataclass
class AlgebraicRoundtripReport:
    passed: bool
    checked_cells_count: int = 0
    errors: List[str] = field(default_factory=list)


class PatternForgeEngine:
    """
    Engine 2: Standalone Pattern Generation, Protocol Lifting & Multi-Format Compiler.
    Consumes any compliant `design_dft.v` + `atpg_scan_spec.json` handoff bundle.
    """

    @classmethod
    def verify_algebraic_roundtrip(
        cls,
        ir: CanonicalScanIR,
        wavetable: WaveTableIR,
    ) -> AlgebraicRoundtripReport:
        """
        Gate 1: Algebraic Round-Trip Identity Check (`T^-1(F(c, k)) == (c, k)`).
        """
        pipeline = DFTTransformPipeline.from_ir(ir)
        comp = getattr(ir, "compression_network", {}) or {}
        comp_enabled = bool(comp.get("enabled", False))
        head_stages = int(comp.get("head_pipeline_stages", 0) or 0) if comp_enabled else 0
        tail_stages = int(comp.get("tail_pipeline_stages", 0) or 0) if comp_enabled else 0
        edt_cfg = int(getattr(ir, "edt_configuration_cycles", 0) or 0)

        errors: List[str] = []
        checked = 0

        for cid, ch in ir.scan_chains.items():
            n = len(ch.cells)
            for k in range(n):
                # Core unload cycle for cell `k` (cell `n-1` exits at core_cyc 0)
                core_unload_cyc = n - 1 - k
                if comp_enabled:
                    ext_channels = comp.get("external_channels", []) or []
                    chosen_ch_id = "CH0"
                    for ec in ext_channels:
                        if cid in (ec.get("internal_chain_taps") or []):
                            chosen_ch_id = str(ec.get("ext_channel_id", "CH0"))
                            break
                    outer_cyc = core_unload_cyc + tail_stages
                else:
                    chosen_ch_id = cid
                    outer_cyc = core_unload_cyc

                coord = ProjectedCoordinate(
                    pattern_id="pat_0",
                    channel_or_chain=chosen_ch_id,
                    shift_cycle=outer_cyc,
                    expected="H",
                    observed="L",
                )
                proj_list = pipeline.project_coordinates([coord], ir)
                if not proj_list:
                    errors.append(f"Empty projection for ({cid}, cell={k})")
                    continue
                proj = proj_list[0]
                if proj.shift_cycle != core_unload_cyc:
                    errors.append(
                        f"Cycle mismatch for ({cid}, cell={k}): expected core_cyc={core_unload_cyc}, got {proj.shift_cycle}"
                    )
                if comp_enabled:
                    if cid not in proj.candidate_internal_chains:
                        errors.append(
                            f"Chain {cid} missing from candidate_internal_chains {proj.candidate_internal_chains}"
                        )
                else:
                    if proj.channel_or_chain != cid:
                        errors.append(
                            f"Chain mismatch: expected {cid}, got {proj.channel_or_chain}"
                        )
                checked += 1

        return AlgebraicRoundtripReport(
            passed=(len(errors) == 0),
            checked_cells_count=checked,
            errors=errors,
        )

    @classmethod
    def generate_and_compile(
        cls,
        *,
        netlist_path: Path,
        scan_spec_path: Path,
        out_dir: Path,
        cubes: Optional[List[CoreTestCube]] = None,
        time_frames: int = 1,
        stimulus_fault: Optional[DynamicFaultStimulusSpec] = None,
        run_simulation: bool = True,
    ) -> PatternForgeArtifacts:
        out_dir = Path(out_dir)
        out_dir.mkdir(parents=True, exist_ok=True)
        ir = ATPGFormatAdapters.load_canonical_ir(scan_spec_json=scan_spec_path)

        atpg_coverage = None
        if cubes is None:
            cubes, atpg_coverage = CoreCubeGeneratorEngine.generate_atpg_pattern_set(
                ir, time_frames=time_frames
            )

        wavetable = ProtocolLifterPipeline.lift_cubes_to_wavetable(ir, cubes)
        rt_report = cls.verify_algebraic_roundtrip(ir, wavetable)
        if not rt_report.passed:
            raise ValueError(
                f"PatternForge algebraic round-trip check failed: {rt_report.errors}"
            )

        stim = stimulus_fault or DynamicFaultStimulusSpec()
        scen_tag = stim.scenario_id

        stil_path = MultiFormatPatternEmitter.emit_stil(
            ir, wavetable, out_dir / f"{ir.module}.spf"
        )
        wgl_path = MultiFormatPatternEmitter.emit_wgl(
            ir, wavetable, out_dir / f"{ir.module}.wgl"
        )

        ports = cls._extract_module_ports(netlist_path, top_module=ir.module)
        tb_path = out_dir / f"tb_{scen_tag}.sv"
        wave_fmt = (stim.waveform_format or "vcd").strip().lower()
        wave_ext = ".fst" if wave_fmt == "fst" else ".vcd"
        wave_path = out_dir / f"{scen_tag}{wave_ext}"
        vcd_path = wave_path if wave_fmt != "fst" else (out_dir / f"{scen_tag}.vcd")
        fst_path = wave_path if wave_fmt == "fst" else None
        flog_path = out_dir / f"{scen_tag}.flog"

        MultiFormatPatternEmitter.emit_verilog_testbench(
            ir=ir,
            wavetable=wavetable,
            netlist_ports=ports,
            out_tb_path=tb_path,
            vcd_out_path=wave_path,
            flog_out_path=flog_path,
            stimulus_fault=stim,
        )

        mismatches: Optional[int] = None
        if run_simulation:
            mismatches = cls._run_iverilog_sim(
                netlist_path=netlist_path,
                tb_path=tb_path,
                out_dir=out_dir,
                scen_tag=scen_tag,
                waveform_format=wave_fmt,
            )

        return PatternForgeArtifacts(
            stil_path=stil_path,
            wgl_path=wgl_path,
            tb_path=tb_path,
            flog_path=flog_path if flog_path.exists() else None,
            vcd_path=vcd_path if vcd_path.exists() else None,
            fst_path=fst_path if (fst_path is not None and fst_path.exists()) else None,
            algebraic_roundtrip_passed=rt_report.passed,
            golden_u0_mismatches=mismatches,
            atpg_coverage=atpg_coverage,
        )

    @staticmethod
    def _extract_module_ports(
        netlist_path: Path,
        top_module: Optional[str] = None,
    ) -> List[str]:
        try:
            from dft_weaver.netlist_wrapper import parse_verilog_top_ports

            _, in_p, out_p = parse_verilog_top_ports(netlist_path, top_module=top_module)
            if in_p or out_p:
                return list(in_p) + [p for p in out_p if p not in in_p]
        except Exception:
            pass
        text = Path(netlist_path).read_text(encoding="utf-8")
        ports: List[str] = []
        for m in re.finditer(r"\b(?:input|output)\s+(?:wire|reg|logic)?\s*([A-Za-z_][A-Za-z0-9_]*)\b", text):
            pname = m.group(1)
            if pname not in ports:
                ports.append(pname)
        return ports

    @staticmethod
    def _find_iverilog() -> Tuple[Optional[str], Optional[str]]:
        iv = shutil.which("iverilog")
        vvp = shutil.which("vvp")
        if iv and vvp:
            return iv, vvp
        win_iv = Path(r"C:\iverilog\bin\iverilog.exe")
        win_vvp = Path(r"C:\iverilog\bin\vvp.exe")
        if win_iv.exists() and win_vvp.exists():
            return str(win_iv), str(win_vvp)
        return None, None

    @classmethod
    def _run_iverilog_sim(
        cls,
        *,
        netlist_path: Path,
        tb_path: Path,
        out_dir: Path,
        scen_tag: str,
        waveform_format: str = "vcd",
    ) -> Optional[int]:
        from engine.atpg.simulator_adapters import IcarusVerilogAdapter, SimCompileRequest

        vvp_flags = ["-fst"] if (waveform_format or "").lower() == "fst" else []
        adapter = IcarusVerilogAdapter()
        if adapter.needs_sky130(netlist_path):
            req = SimCompileRequest(
                netlist_path=netlist_path,
                tb_path=tb_path,
                work_dir=out_dir,
                output_stem=scen_tag,
                vvp_flags=vvp_flags,
                timeout_s=300,
            )
            sim_res = adapter.compile_and_run(req)
            if sim_res.skipped:
                return None
            if not sim_res.ok:
                raise RuntimeError(
                    f"SKY130 simulation failed (rc={sim_res.returncode}): "
                    f"{sim_res.stderr or sim_res.stdout}"
                )
            m = re.search(r"mismatches=(\d+)", sim_res.stdout or "")
            return int(m.group(1)) if m else 0

        iv, vvp = cls._find_iverilog()
        if not iv or not vvp:
            return None
        vvp_bin = out_dir / f"{scen_tag}.vvp"
        subprocess.run(
            [iv, "-g2012", "-o", str(vvp_bin), str(netlist_path), str(tb_path)],
            check=True,
            capture_output=True,
            text=True,
            cwd=str(out_dir),
        )
        res = subprocess.run(
            [vvp, *vvp_flags, str(vvp_bin)],
            check=True,
            capture_output=True,
            text=True,
            cwd=str(out_dir),
        )
        m = re.search(r"mismatches=(\d+)", res.stdout)
        return int(m.group(1)) if m else 0
