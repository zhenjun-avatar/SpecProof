"""
Unit and integration tests for the Composable DFT Boundary Transform Pipeline
(`engine/atpg/dft_transform_pipeline.py`), covering:
  1. 5-tier declarative `occ_profiles` and `fabric_profiles` loading & runtime override.
  2. Multi-stage stacked transforms (`SSN_PACKET_DEMUX -> PIPELINE_SHIFT -> IEEE_1500_WRAPPER -> SPATIAL_COMPACTOR -> OCC_CLOCK_BURST`).
  3. Bit-exact coordinate projection in `CompareCoordinateMapper` and `EDTCompactorMaxSATSolver` with pipeline stages.
  4. OCC capture burst verification (`OCC_CAPTURE_PULSE_MISMATCH` vs healthy OCC burst) in `ClockTimingDiagnoser`.
  5. TCD directive parsing (`occ_controller`, `ssn_ssh`, `edt_pipeline`) and Pass-1 -> Pass-2 targeted boundary recapture advice.
"""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from engine.atpg.alternative_evidence_advisor import AlternativeEvidenceAdvisor
from engine.atpg.clock_timing_diag import ClockTimingDiagnoser
from engine.atpg.compare_coordinate_mapper import CompareCoordinateMapper
from engine.atpg.dft_transform_pipeline import (
    DFTBoundaryTransform,
    DFTTransformPipeline,
    ProjectedCoordinate,
    register_dft_transform,
)
from engine.atpg.edt_compactor_maxsat import EDTCompactorMaxSATSolver
from engine.atpg.scan_topology_extractor import ScanTopologyExtractor
from frontend_passes.atpg_format_adapters import (
    ATPGFormatAdapters,
    CanonicalScanCell,
    CanonicalScanChain,
    CanonicalScanIR,
)
from frontend_passes.rule_catalog_loader import RuleCatalogLoader


class TestDFTTransformPipelineUniversal(unittest.TestCase):
    def test_01_rule_catalog_loads_occ_and_fabric_profiles_with_runtime_override(self) -> None:
        merged, prov = RuleCatalogLoader.load_merged_rules(
            runtime_override_dict={
                "catalog_id": "customer_runtime_occ_v1",
                "precedence_tier": "runtime",
                "occ_profiles": {
                    "CUSTOMER_CUSTOM_OCC": {
                        "vendor": "Custom_SoC",
                        "module_regex": "^soc_custom_occ_.*$",
                        "fast_clock_pins": ["pll_fast_ck"],
                        "slow_clock_pins": ["ate_slow_ck"],
                        "scan_enable_pins": ["dft_se"],
                        "clock_out_pins": ["occ_gclk_o"],
                        "supports_burst_count": True,
                    }
                },
            }
        )
        occ_profs = merged.get("occ_profiles", {})
        fab_profs = merged.get("fabric_profiles", {})
        self.assertIn("SIEMENS_TESSENT_OCC", occ_profs)
        self.assertIn("SYNOPSYS_DFTMAX_OCC", occ_profs)
        self.assertIn("CUSTOMER_CUSTOM_OCC", occ_profs)
        self.assertIn("SIEMENS_SSN_STREAMING_SCAN_HOST", fab_profs)
        self.assertIn("IEEE_1500_CORE_WRAPPER", fab_profs)
        self.assertIn("IEEE_1687_IJTAG_SIB_NETWORK", fab_profs)
        self.assertEqual(
            prov.rule_provenance["occ_profiles.CUSTOMER_CUSTOM_OCC"].active_tier,
            "runtime",
        )

    def test_02_stacked_ssn_wrapper_pipeline_edt_coordinate_projection(self) -> None:
        ir = CanonicalScanIR(
            module="soc_top",
            shift_clock="ssn_clk",
            capture_clock="ssn_clk",
            scan_enable_signal="scan_en",
            edt_configuration_cycles=1,
        )
        # 2 internal chains of length 4 each: cell 0..3 (SI=0 -> SO=3)
        for cid, sig_prefix in (("int_c0", "c0_ff"), ("int_c1", "c1_ff")):
            ir.scan_chains[cid] = CanonicalScanChain(
                chain_id=cid,
                scan_in_port=f"{cid}_si",
                scan_out_port=f"{cid}_so",
                is_internal_compressed_chain=True,
                cells=[
                    CanonicalScanCell(
                        chain_id=cid,
                        cell_index=i,
                        cell_path=f"u_core0/{sig_prefix}_{i}_reg",
                        rtl_signal=f"{sig_prefix}_{i}",
                    )
                    for i in range(4)
                ],
            )
        ir.compression_network = {
            "enabled": True,
            "compactor_type": "TESSENT_EDT_MASKED_XOR",
            "head_pipeline_stages": 1,
            "tail_pipeline_stages": 2,
            "external_channels": [
                {
                    "ext_channel_id": "edt_ch0",
                    "scan_out_signal": "edt_so_0",
                    "internal_chain_taps": ["int_c0", "int_c1"],
                }
            ],
        }
        # Explicit composable stack: SSN (slot_offset=1, slot_stride=2) -> Wrapper(tail=1) -> Pipeline(tail=2) -> EDT -> OCC
        ir.dft_transform_stack = [
            {
                "transform_id": "t1_ssn_demux",
                "kind": "SSN_PACKET_DEMUX",
                "params": {
                    "ssh_nodes": [
                        {
                            "ssh_id": "u_ssh_core0",
                            "core_instance": "u_core0",
                            "slot_offset": 1,
                            "slot_stride": 2,
                            "packet_rotation_cycles": 0,
                            "channel_map": {"0": "edt_ch0"},
                        }
                    ]
                },
            },
            {
                "transform_id": "t2_wrapper1500",
                "kind": "IEEE_1500_WRAPPER",
                "params": {"wrapper_tail_cells": 1},
            },
            {
                "transform_id": "t3_edt_pipe",
                "kind": "PIPELINE_SHIFT",
                "params": {"head_pipeline_stages": 1, "tail_pipeline_stages": 2},
            },
            {
                "transform_id": "t4_edt_spatial",
                "kind": "SPATIAL_COMPACTOR",
                "params": {},
            },
        ]
        ir.sync_sub_models()

        # Bus cycle 11 on SSN -> core_cycle = (11 - 1) // 2 = 5.
        # After edt_configuration_cycles=1, wrapper_tail=1, edt_tail_pipe=2:
        # effective_unload_shift_index = 5 - 1 - (1 + 2) = 1 -> maps to cell_index = (4 - 1) - 1 = 2!
        mapped = CompareCoordinateMapper.map_compare_point_to_cell(
            ir=ir,
            pattern_id="pat_0",
            chain_or_channel="u_ssh_core0:0",
            shift_cycle=11,
            expected="1",
            observed="0",
        )
        self.assertEqual(len(mapped), 2)
        self.assertEqual(mapped[0].mapping_status, "MAPPED_OK")
        self.assertEqual(mapped[0].scan_cell_index, 2)
        self.assertEqual(mapped[0].core_instance, "u_core0")
        self.assertEqual(mapped[0].ssh_id, "u_ssh_core0")
        self.assertIn("t1_ssn_demux", mapped[0].applied_transforms)
        self.assertIn("t2_wrapper1500", mapped[0].applied_transforms)
        self.assertIn("t3_edt_pipe", mapped[0].applied_transforms)
        self.assertIn("t4_edt_spatial", mapped[0].applied_transforms)

        # Verify EDTCompactorMaxSATSolver also accounts for the stacked pipeline offset (1 + 2 = 3, plus c_edt=1 -> 4)
        edt_res = EDTCompactorMaxSATSolver.solve_edt_decompression(
            ir=ir,
            syndromes=[
                {"pattern_id": "pat_0", "ext_channel_id": "edt_ch0", "shift_cycle": 5}
            ],
        )
        self.assertTrue(edt_res.solved)
        self.assertTrue(any("cell=2" in fc for c in edt_res.candidates for fc in c.faulty_cells))

    def test_03_occ_capture_pulse_mismatch_vs_healthy_burst(self) -> None:
        ir = CanonicalScanIR(
            module="core_occ_top",
            shift_clock="ate_clk",
            capture_clock="ate_clk",
            scan_enable_signal="scan_en",
            scan_enable_active_val=1,
        )
        ir.protocol_ir.capture_pulse_count = 2
        ir.clock_controllers = [
            {
                "occ_id": "u_occ_core",
                "clock_domain": "occ_clk_out",
                "occ_instance": "u_occ_core",
                "fast_clock_net": "pll_fast_clk",
                "slow_clock_net": "ate_clk",
                "scan_enable_net": "scan_en",
                "clock_out_net": "occ_clk_out",
                "expected_capture_pulses": 2,
                "condition_signals": ["occ_cond_b0"],
            }
        ]
        ir.timeline_ir.expected_phase_by_cycle = {
            1: "SHIFT_LOAD_UNLOAD",
            2: "CAPTURE_STROBE",
            3: "CAPTURE_STROBE",
            4: "SHIFT_LOAD_UNLOAD",
        }

        # Case A: OCC failed to emit capture pulses because pll_fast_clk was 0
        bad_snaps = [
            {"ate_clk": 0, "scan_en": 1, "pll_fast_clk": 0, "occ_cond_b0": 1, "occ_clk_out": 0},
            {"ate_clk": 1, "scan_en": 1, "pll_fast_clk": 0, "occ_cond_b0": 1, "occ_clk_out": 1},
            {"ate_clk": 0, "scan_en": 0, "pll_fast_clk": 0, "occ_cond_b0": 1, "occ_clk_out": 0},
            {"ate_clk": 0, "scan_en": 0, "pll_fast_clk": 0, "occ_cond_b0": 1, "occ_clk_out": 0},
            {"ate_clk": 1, "scan_en": 1, "pll_fast_clk": 0, "occ_cond_b0": 1, "occ_clk_out": 1},
        ]
        diag_bad = ClockTimingDiagnoser.diagnose(
            ir=ir,
            val_snaps=bad_snaps,
            fail_cycle=2,
            clock_net="occ_clk_out",
        )
        self.assertTrue(diag_bad.detected)
        self.assertEqual(diag_bad.fault_kind, "OCC_CAPTURE_PULSE_MISMATCH")
        self.assertIn("emitted 0 capture pulse(s) vs expected 2", diag_bad.detail)
        self.assertIn("pll_fast_clk", diag_bad.detail)

        # Case B: OCC emitted all 2 expected capture pulses -> OCC boundary is healthy
        good_snaps = [
            {"ate_clk": 0, "scan_en": 1, "pll_fast_clk": 1, "occ_cond_b0": 1, "occ_clk_out": 0},
            {"ate_clk": 1, "scan_en": 1, "pll_fast_clk": 1, "occ_cond_b0": 1, "occ_clk_out": 1},
            {"ate_clk": 0, "scan_en": 0, "pll_fast_clk": 1, "occ_cond_b0": 1, "occ_clk_out": 1},
            {"ate_clk": 0, "scan_en": 0, "pll_fast_clk": 1, "occ_cond_b0": 1, "occ_clk_out": 1},
            {"ate_clk": 1, "scan_en": 1, "pll_fast_clk": 1, "occ_cond_b0": 1, "occ_clk_out": 1},
        ]
        pipe = DFTTransformPipeline.from_ir(ir)
        checks = pipe.verify_all_boundaries(ir, good_snaps)
        self.assertEqual(len(checks), 1)
        self.assertTrue(checks[0].healthy)
        self.assertEqual(checks[0].status, "BOUNDARY_HEALTHY")

    def test_04_tcd_directives_and_pass1_recapture_suggestions(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tdir = Path(tmp)
            tcd_file = tdir / "design.tcd"
            tcd_file.write_text(
                "\n".join(
                    [
                        'occ_controller("u_occ_0", "clk_core", "occ_clk_core", 2, "pll_clk_i");',
                        'ssn_ssh("u_ssh_0", "u_core_0", 0, 2, "edt_so_0");',
                        "edt_pipeline(1, 2);",
                        'scan_cell(0, "int_c0", "u_core_0/ff0_reg", "ff0_q", "+", "occ_clk_core");',
                        'scan_cell(1, "int_c0", "u_core_0/ff1_reg", "ff1_q", "+", "occ_clk_core");',
                    ]
                )
                + "\n",
                encoding="utf-8",
            )
            ir = ATPGFormatAdapters.load_canonical_ir(tcd_report_path=tcd_file, default_module="soc")
            self.assertEqual(len(ir.clock_controllers), 1)
            self.assertEqual(ir.clock_controllers[0]["clock_out_net"], "occ_clk_core")
            self.assertEqual(ir.clock_controllers[0]["expected_capture_pulses"], 2)
            self.assertTrue(ir.fabric_network.get("enabled"))
            self.assertEqual(ir.compression_network.get("head_pipeline_stages"), 1)
            self.assertEqual(ir.compression_network.get("tail_pipeline_stages"), 2)

            # Pass-1 thin waveform lacks `occ_clk_core` and internal chain signals
            pipe = DFTTransformPipeline.from_ir(ir)
            summary = pipe.to_summary_dict(
                ir,
                val_snaps=[{"ate_clk": 0}, {"ate_clk": 1}],
                candidate_chains=["int_c0"],
            )
            recap = summary["recommended_boundary_recapture_signals"]
            self.assertIn("occ_clk_core", recap)
            self.assertIn("ff0_q", recap)
            self.assertIn("ff1_q", recap)

            p8 = AlternativeEvidenceAdvisor.advise(boundary_recapture_signals=recap)
            kinds = [s.kind for s in p8.suggestions]
            self.assertIn("DFT_BOUNDARY_COI_RECAPTURE", kinds)

    def test_05_netlist_rtl_occ_auto_discovery_and_custom_transform_plugin(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tdir = Path(tmp)
            v_file = tdir / "rtl_occ_scan.v"
            v_file.write_text(
                """module rtl_occ_scan (
  input wire scan_clk,
  input wire pll_clk,
  input wire rst_n,
  input wire scan_en,
  input wire scan_in,
  output wire scan_out
);
  wire occ_clk_out;
  reg q0, q1;
  assign occ_clk_out = scan_en ? scan_clk : pll_clk;
  always @(posedge occ_clk_out or negedge rst_n) begin
    if (!rst_n) begin
      q0 <= 1'b0;
      q1 <= 1'b0;
    end else begin
      q0 <= scan_en ? scan_in : q1;
      q1 <= scan_en ? q0 : q0;
    end
  end
  assign scan_out = q1;
endmodule
""",
                encoding="utf-8",
            )
            ir, _parsed = ScanTopologyExtractor.extract_from_netlist(v_file)
            self.assertEqual(len(ir.clock_controllers), 1)
            self.assertEqual(ir.clock_controllers[0]["clock_out_net"], "occ_clk_out")

        # Verify custom pluggable transform registration (`O(1)` extensibility)
        class CustomChipletUCIeTransform(DFTBoundaryTransform):
            def __init__(self, transform_id: str = "ucie_die2die", params=None) -> None:
                super().__init__(transform_id=transform_id, kind="UCIE_DIE2DIE_SCAN", params=params)

            def project_coordinates(self, coords, ir):
                return [
                    ProjectedCoordinate(
                        pattern_id=c.pattern_id,
                        channel_or_chain=c.channel_or_chain,
                        shift_cycle=c.shift_cycle - int(self.params.get("die_hop_latency", 0)),
                        applied_transforms=list(c.applied_transforms) + [self.transform_id],
                    )
                    for c in coords
                ]

            def verify_boundary_health(self, ir, val_snaps, vcd_clock_trace=None):
                from engine.atpg.dft_transform_pipeline import BoundaryHealthCheckResult

                return BoundaryHealthCheckResult(
                    transform_id=self.transform_id,
                    kind=self.kind,
                    healthy=True,
                    status="BOUNDARY_HEALTHY",
                )

            def suggest_boundary_signals(self, ir, candidate_chains=None):
                return ["ucie_rx_valid"]

        register_dft_transform("UCIE_DIE2DIE_SCAN", CustomChipletUCIeTransform)
        ir.dft_transform_stack = [
            {"transform_id": "die_hop_0", "kind": "UCIE_DIE2DIE_SCAN", "params": {"die_hop_latency": 3}}
        ]
        custom_pipe = DFTTransformPipeline.from_ir(ir)
        proj = custom_pipe.project_coordinates(
            [ProjectedCoordinate(pattern_id="p0", channel_or_chain="scan_out", shift_cycle=7)],
            ir,
        )
        self.assertEqual(proj[0].shift_cycle, 4)
        self.assertEqual(proj[0].applied_transforms, ["die_hop_0"])

    def test_06_atpg_controller_end_to_end_with_dft_boundary_transform_report(self) -> None:
        from engine.atpg.atpg_controller import ATPGController

        with tempfile.TemporaryDirectory() as tmp:
            tdir = Path(tmp)
            v_file = tdir / "occ_edt_top.v"
            v_file.write_text(
                """module occ_edt_top (
  input wire ate_clk,
  input wire pll_clk,
  input wire rst_n,
  input wire scan_en,
  input wire edt_si_0,
  output wire edt_so_0
);
  wire occ_clk_out;
  reg c0_q0, c0_q1, c1_q0, c1_q1;
  assign occ_clk_out = scan_en ? ate_clk : pll_clk;
  always @(posedge occ_clk_out or negedge rst_n) begin
    if (!rst_n) begin
      c0_q0 <= 1'b0;
      c0_q1 <= 1'b0;
      c1_q0 <= 1'b0;
      c1_q1 <= 1'b0;
    end else begin
      c0_q0 <= scan_en ? edt_si_0 : 1'b0;
      c0_q1 <= scan_en ? c0_q0 : 1'b0;
      c1_q0 <= scan_en ? edt_si_0 : 1'b0;
      c1_q1 <= scan_en ? c1_q0 : 1'b0;
    end
  end
  assign edt_so_0 = c0_q1 ^ c1_q1;
endmodule
""",
                encoding="utf-8",
            )
            spec_file = tdir / "spec.json"
            spec_file.write_text(
                json.dumps(
                    {
                        "schema_version": "1.0.0",
                        "module": "occ_edt_top",
                        "vendor_tool": "Siemens_Tessent_EDT",
                        "test_protocol": {
                            "shift_clock": "ate_clk",
                            "capture_clock": "ate_clk",
                            "scan_enable_signal": "scan_en",
                            "scan_enable_active_val": 1,
                            "capture_pulse_count": 2,
                        },
                        "scan_chains": [
                            {
                                "chain_id": "int_c0",
                                "scan_in_port": "edt_si_0",
                                "scan_out_port": "c0_q1",
                                "is_internal_compressed_chain": True,
                                "cells": [
                                    {"cell_index": 0, "rtl_signal": "c0_q0"},
                                    {"cell_index": 1, "rtl_signal": "c0_q1"},
                                ],
                            },
                            {
                                "chain_id": "int_c1",
                                "scan_in_port": "edt_si_0",
                                "scan_out_port": "c1_q1",
                                "is_internal_compressed_chain": True,
                                "cells": [
                                    {"cell_index": 0, "rtl_signal": "c1_q0"},
                                    {"cell_index": 1, "rtl_signal": "c1_q1"},
                                ],
                            },
                        ],
                        "compression_network": {
                            "enabled": True,
                            "compactor_type": "TESSENT_EDT_MASKED_XOR",
                            "head_pipeline_stages": 1,
                            "tail_pipeline_stages": 1,
                            "external_channels": [
                                {
                                    "ext_channel_id": "edt_so_0",
                                    "scan_out_signal": "edt_so_0",
                                    "internal_chain_taps": ["int_c0", "int_c1"],
                                }
                            ],
                        },
                        "clock_controllers": [
                            {
                                "occ_id": "u_occ_0",
                                "clock_domain": "occ_clk_out",
                                "occ_instance": "u_occ_0",
                                "fast_clock_net": "pll_clk",
                                "slow_clock_net": "ate_clk",
                                "scan_enable_net": "scan_en",
                                "clock_out_net": "occ_clk_out",
                                "expected_capture_pulses": 2,
                            }
                        ],
                    },
                    indent=2,
                ),
                encoding="utf-8",
            )
            flog_file = tdir / "fail.flog"
            flog_file.write_text(
                "FAIL_PAT=pat_0 | CH=edt_so_0 | SHIFT_CYCLE=1 | EXP=1 | OBS=0\n",
                encoding="utf-8",
            )
            # Thin Pass-1 VCD (only top-level ate_clk, scan_en, edt_so_0 — no internal chains or occ_clk_out)
            vcd_file = tdir / "thin.vcd"
            vcd_file.write_text(
                "$timescale 1ns $end\n"
                "$scope module tb $end\n"
                "$scope module dut $end\n"
                "$var wire 1 ! ate_clk $end\n"
                "$var wire 1 # scan_en $end\n"
                "$var wire 1 $ edt_so_0 $end\n"
                "$upscope $end\n"
                "$upscope $end\n"
                "$enddefinitions $end\n"
                "#0\n0!\n1#\n0$\n"
                "#10\n1!\n1#\n0$\n"
                "#20\n0!\n1#\n0$\n"
                "#30\n1!\n1#\n1$\n",
                encoding="utf-8",
            )
            rep = ATPGController.run_atpg_diagnosis(
                verilog_or_filelist=v_file,
                vcd_path=vcd_file,
                output_dir=tdir / "out",
                scan_spec_json=spec_file,
                failure_log_path=flog_file,
                mode="edt_decompression",
            )
            self.assertIn("dft_boundary_transform_report", rep)
            b_rep = rep["dft_boundary_transform_report"]
            self.assertGreaterEqual(len(b_rep["active_transforms"]), 3)
            self.assertIn("occ_clk_out", b_rep["recommended_boundary_recapture_signals"])
            self.assertIn("occ_clk_out", rep.get("suggested_recapture_signals", []))


if __name__ == "__main__":
    unittest.main()
