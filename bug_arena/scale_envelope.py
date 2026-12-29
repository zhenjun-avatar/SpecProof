"""
Hybrid Large-Scale Streaming Stress Envelope Generator (`bug_arena/scale_envelope.py`).

Generates realistic 10k–100k+ scan-cell production envelopes (`atpg_scan_spec.json`,
`.scandef`, and streaming `.sdf`) around a compact active COI fault core without
requiring hours of synthesis/simulation — specifically designed to prove `SpecProof`'s
O(|COI|) streaming memory & latency invariants.
"""

from __future__ import annotations

from dataclasses import dataclass
import json
from pathlib import Path
from typing import Dict, List


@dataclass
class ScaleEnvelopeArtifacts:
    out_dir: Path
    scan_spec_path: Path
    scandef_path: Path
    sdf_path: Path
    total_scan_cells: int
    background_sdf_cells: int
    coi_instances: List[str]


class HybridScaleEnvelopeGenerator:
    """Streams 10k–100k background scan cells & SDF records around an active COI core."""

    @classmethod
    def generate(
        cls,
        out_dir: Path,
        *,
        num_background_chains: int = 20,
        cells_per_background_chain: int = 500,
        sdf_background_cells: int = 5000,
    ) -> ScaleEnvelopeArtifacts:
        out_dir = Path(out_dir)
        out_dir.mkdir(parents=True, exist_ok=True)

        coi_insts = [f"u_active_coi/ff_{k}" for k in range(4)]
        chains: List[Dict[str, object]] = [
            {
                "chain_id": "chain_0",
                "scan_in_port": "scan_in_0",
                "scan_out_port": "scan_out_0",
                "is_internal_compressed_chain": False,
                "cells": [
                    {
                        "cell_index": k,
                        "cell_path": coi_insts[k],
                        "rtl_signal": f"c0_cell{k}_q",
                        "reg_bit": 0,
                        "polarity": "+",
                        "clock_domain": "clk_i",
                        "se_signal": "scan_enable_1",
                        "async_reset_signal": "rst_ni",
                        "async_reset_active_val": 0,
                    }
                    for k in range(4)
                ],
            }
        ]

        total_cells = 4
        for b_ch in range(1, num_background_chains + 1):
            b_cells = [
                {
                    "cell_index": k,
                    "cell_path": f"u_bg_blk_{b_ch}/ff_{k}",
                    "rtl_signal": f"bg_c{b_ch}_cell{k}_q",
                    "reg_bit": 0,
                    "polarity": "+",
                    "clock_domain": "clk_i",
                    "se_signal": "scan_enable_1",
                    "async_reset_signal": "rst_ni",
                    "async_reset_active_val": 0,
                }
                for k in range(cells_per_background_chain)
            ]
            chains.append(
                {
                    "chain_id": f"chain_{b_ch}",
                    "scan_in_port": f"scan_in_{b_ch}",
                    "scan_out_port": f"scan_out_{b_ch}",
                    "is_internal_compressed_chain": False,
                    "cells": b_cells,
                }
            )
            total_cells += cells_per_background_chain

        spec_path = out_dir / "atpg_scan_spec.json"
        spec_payload = {
            "schema_version": "1.0.0",
            "module": "hybrid_scale_soc_top",
            "vendor_tool": "Siemens_Tessent_EDT",
            "test_protocol": {
                "shift_clock": "clk_i",
                "capture_clock": "clk_i",
                "scan_enable_signal": "scan_enable_1",
                "scan_enable_active_val": 1,
                "edt_configuration_cycles": 0,
                "capture_pulse_count": 1,
                "test_mode_constraints": {"rst_ni": 1},
            },
            "scan_chains": chains,
        }
        spec_path.write_text(json.dumps(spec_payload), encoding="utf-8")

        # Stream ScanDEF directly to disk
        scandef_path = out_dir / "hybrid_scale_soc_top.scandef"
        with scandef_path.open("w", encoding="utf-8") as fh:
            fh.write("VERSION 5.8 ;\nDESIGN hybrid_scale_soc_top ;\n")
            fh.write(f"SCANCHAINS {len(chains)} ;\n")
            for ch in chains:
                fh.write(f"- {ch['chain_id']}\n  + START PIN {ch['scan_in_port']}\n  + ORDERED\n")
                for c in ch["cells"]:  # type: ignore[index]
                    fh.write(f"    {c['rtl_signal']} ( IN SI ) ( OUT Q )\n")
                fh.write(f"  + STOP PIN {ch['scan_out_port']} ;\n")
            fh.write("END SCANCHAINS\nEND DESIGN\n")

        # Stream large SDF with COI cells + `sdf_background_cells` noise cells
        sdf_path = out_dir / "hybrid_scale_soc_top.sdf"
        with sdf_path.open("w", encoding="utf-8") as fh:
            fh.write('(DELAYFILE\n  (SDFVERSION "3.0")\n  (TIMESCALE 1ns)\n')
            fh.write('  (CELL (CELLTYPE "hybrid_scale_soc_top") (INSTANCE)\n    (DELAY (ABSOLUTE\n')
            fh.write(f"      (INTERCONNECT clk_i {coi_insts[1]}/CLK (0.250:0.250:0.250))\n")
            fh.write(f"      (INTERCONNECT si_0 {coi_insts[1]}/SCD (0.050:0.050:0.050))\n")
            fh.write("    ))\n  )\n")
            fh.write(
                f'  (CELL (CELLTYPE "sky130_fd_sc_hd__sdfrtp_1") (INSTANCE {coi_insts[1]})\n'
                f"    (TIMINGCHECK (SETUPHOLD SCD (posedge CLK) (0.5:0.6:0.7) (0.4:0.5:0.6)))\n  )\n"
            )
            for idx in range(sdf_background_cells):
                fh.write(
                    f'  (CELL (CELLTYPE "sky130_fd_sc_hd__inv_1") (INSTANCE u_bg_noise_{idx}) '
                    f"(DELAY (ABSOLUTE (IOPATH A Y (0.1:0.1:0.1)))))\n"
                )
            fh.write(")\n")

        return ScaleEnvelopeArtifacts(
            out_dir=out_dir,
            scan_spec_path=spec_path,
            scandef_path=scandef_path,
            sdf_path=sdf_path,
            total_scan_cells=total_cells,
            background_sdf_cells=sdf_background_cells,
            coi_instances=coi_insts,
        )
