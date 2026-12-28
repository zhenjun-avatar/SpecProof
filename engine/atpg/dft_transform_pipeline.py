"""
Composable DFT Boundary Transform Pipeline (`engine/atpg/dft_transform_pipeline.py`).

Decouples arbitrary outer production DFT shells (Siemens SSN / IEEE 1687 IJTAG,
IEEE 1500 Core Wrappers, Head/Tail Retiming Pipelines, EDT/DFTMAX/OPMISR Spatial
Compactors, and On-Chip Clock Controllers / OCC) from the core `CanonicalScanChain`
SAT/MaxSAT provers (P2/P3/P4/P6).

Every `DFTBoundaryTransform` implements three uniform contracts:
  1. `project_coordinates(coords, ir)` -> projects outer failure coordinates one
     layer inward toward canonical internal scan chains.
  2. `verify_boundary_health(ir, val_snaps, vcd_clock_trace)` -> checks whether
     this DFT shell's own control/clock signals are healthy. If the shell itself
     failed (e.g. OCC emitted 0 capture pulses instead of 2, or SSN SSH dropped
     `virtual_scan_enable`), isolates the fault to the shell immediately; if
     healthy, passes control inward.
  3. `suggest_boundary_signals(ir, candidate_chains)` -> returns the minimal set
     of boundary nets (e.g. `occ_clk_out`, candidate internal chain `SI/SO/Q`,
     SSH `packet_valid`) needed by Pass-1 -> Pass-2 targeted waveform recapture.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from typing import Callable, Dict, List, Optional, Sequence, Tuple, Type

from frontend_passes.atpg_format_adapters import CanonicalScanIR


@dataclass
class ProjectedCoordinate:
    pattern_id: str
    channel_or_chain: str
    shift_cycle: int
    expected: str = "L"
    observed: str = "L"
    core_instance: str = ""
    ssh_id: str = ""
    pipeline_offset_applied: int = 0
    candidate_internal_chains: List[str] = field(default_factory=list)
    is_compressed: bool = False
    is_temporal_signature: bool = False
    out_of_range: bool = False
    applied_transforms: List[str] = field(default_factory=list)

    def to_dict(self) -> dict:
        return {
            "pattern_id": self.pattern_id,
            "channel_or_chain": self.channel_or_chain,
            "shift_cycle": self.shift_cycle,
            "expected": self.expected,
            "observed": self.observed,
            "core_instance": self.core_instance,
            "ssh_id": self.ssh_id,
            "pipeline_offset_applied": self.pipeline_offset_applied,
            "candidate_internal_chains": list(self.candidate_internal_chains),
            "is_compressed": self.is_compressed,
            "is_temporal_signature": self.is_temporal_signature,
            "out_of_range": self.out_of_range,
            "applied_transforms": list(self.applied_transforms),
        }


@dataclass
class BoundaryHealthCheckResult:
    transform_id: str
    kind: str
    healthy: bool
    status: str  # "BOUNDARY_HEALTHY" | "BOUNDARY_VIOLATION_DETECTED" | "BOUNDARY_UNOBSERVED"
    fault_signature: str = ""
    violated_net: str = ""
    instance_name: str = ""
    clock_domain: str = ""
    expected_value: Optional[int] = None
    observed_value: Optional[int] = None
    detail: str = ""
    missing_boundary_signals: List[str] = field(default_factory=list)
    root_cause_factors: List[str] = field(default_factory=list)

    def to_dict(self) -> dict:
        return {
            "transform_id": self.transform_id,
            "kind": self.kind,
            "healthy": self.healthy,
            "status": self.status,
            "fault_signature": self.fault_signature,
            "violated_net": self.violated_net,
            "instance_name": self.instance_name,
            "clock_domain": self.clock_domain,
            "expected_value": self.expected_value,
            "observed_value": self.observed_value,
            "detail": self.detail,
            "missing_boundary_signals": list(self.missing_boundary_signals),
            "root_cause_factors": list(self.root_cause_factors),
        }


class DFTBoundaryTransform(ABC):
    """Abstract base operator for composable outer-to-inner DFT boundary reduction."""

    def __init__(self, transform_id: str, kind: str, params: Optional[Dict[str, object]] = None) -> None:
        self.transform_id = transform_id
        self.kind = kind
        self.params: Dict[str, object] = dict(params or {})

    @abstractmethod
    def project_coordinates(
        self,
        coords: List[ProjectedCoordinate],
        ir: CanonicalScanIR,
    ) -> List[ProjectedCoordinate]:
        """Projects external/outer failure coordinates inward by one structural layer."""

    @abstractmethod
    def verify_boundary_health(
        self,
        ir: CanonicalScanIR,
        val_snaps: List[Dict[str, int]],
        vcd_clock_trace: Optional[Dict[str, object]] = None,
    ) -> BoundaryHealthCheckResult:
        """Checks whether this DFT boundary layer's own control/clock signals are healthy."""

    @abstractmethod
    def suggest_boundary_signals(
        self,
        ir: CanonicalScanIR,
        candidate_chains: Optional[Sequence[str]] = None,
    ) -> List[str]:
        """Returns boundary signals required to cut inside this DFT shell in Pass 2."""

    def to_descriptor(self) -> Dict[str, object]:
        return {
            "transform_id": self.transform_id,
            "kind": self.kind,
            "params": dict(self.params),
        }


class PacketDemuxTransform(DFTBoundaryTransform):
    """
    Transform 1 (`SSN_PACKET_DEMUX`):
    Projects Streaming Scan Network (SSN) packetized bus cycles or core-prefixed
    channel identifiers onto individual Core / SSH virtual scan channels.
    """

    def __init__(self, transform_id: str = "ssn_packet_demux", params: Optional[Dict[str, object]] = None) -> None:
        super().__init__(transform_id=transform_id, kind="SSN_PACKET_DEMUX", params=params)

    def _ssh_nodes(self, ir: CanonicalScanIR) -> List[Dict[str, object]]:
        nodes = self.params.get("ssh_nodes")
        if isinstance(nodes, list) and nodes:
            return [dict(x) for x in nodes if isinstance(x, dict)]
        fab = getattr(ir, "fabric_network", None) or {}
        fab_nodes = fab.get("ssh_nodes")
        if isinstance(fab_nodes, list):
            return [dict(x) for x in fab_nodes if isinstance(x, dict)]
        return []

    def project_coordinates(
        self,
        coords: List[ProjectedCoordinate],
        ir: CanonicalScanIR,
    ) -> List[ProjectedCoordinate]:
        nodes = self._ssh_nodes(ir)
        if not nodes:
            return coords

        by_ssh: Dict[str, Dict[str, object]] = {}
        by_core: Dict[str, Dict[str, object]] = {}
        for node in nodes:
            sid = str(node.get("ssh_id") or "")
            core = str(node.get("core_instance") or "")
            if sid:
                by_ssh[sid] = node
            if core:
                by_core[core] = node

        projected: List[ProjectedCoordinate] = []
        for c in coords:
            raw_ch = c.channel_or_chain
            core_prefix = ""
            inner_ch = raw_ch
            if ":" in raw_ch:
                core_prefix, inner_ch = raw_ch.split(":", 1)
            elif "/" in raw_ch and raw_ch.split("/", 1)[0] in (set(by_ssh) | set(by_core)):
                core_prefix, inner_ch = raw_ch.split("/", 1)

            matched_node: Optional[Dict[str, object]] = None
            if core_prefix:
                matched_node = by_ssh.get(core_prefix) or by_core.get(core_prefix)
            elif raw_ch in by_ssh or raw_ch in by_core:
                matched_node = by_ssh.get(raw_ch) or by_core.get(raw_ch)
            elif len(nodes) == 1:
                matched_node = nodes[0]

            if matched_node is None:
                # Try matching by time-division slot `(bus_cycle - rot) % stride == offset`
                for node in nodes:
                    rot = int(node.get("packet_rotation_cycles") or 0)
                    stride = max(1, int(node.get("slot_stride") or 1))
                    offset = int(node.get("slot_offset") or 0)
                    if c.shift_cycle >= rot and ((c.shift_cycle - rot) % stride) == offset:
                        matched_node = node
                        break

            if matched_node is None:
                projected.append(c)
                continue

            rot = int(matched_node.get("packet_rotation_cycles") or 0)
            stride = max(1, int(matched_node.get("slot_stride") or 1))
            offset = int(matched_node.get("slot_offset") or 0)
            ch_map = matched_node.get("channel_map")
            mapped_ch = inner_ch
            if isinstance(ch_map, dict) and ch_map:
                if inner_ch in ch_map:
                    mapped_ch = str(ch_map[inner_ch])
                elif "0" in ch_map and (inner_ch == raw_ch or inner_ch in by_ssh or inner_ch in by_core):
                    mapped_ch = str(ch_map["0"])

            # If coordinate already named an internal/EDT channel directly and stride==1, preserve cycle;
            # otherwise demux packetized bus cycle into core shift cycle.
            if stride > 1 or rot > 0 or offset > 0:
                eff_cyc = (c.shift_cycle - rot - offset) // stride
            else:
                eff_cyc = c.shift_cycle

            next_c = ProjectedCoordinate(
                pattern_id=c.pattern_id,
                channel_or_chain=mapped_ch,
                shift_cycle=eff_cyc,
                expected=c.expected,
                observed=c.observed,
                core_instance=str(matched_node.get("core_instance") or c.core_instance),
                ssh_id=str(matched_node.get("ssh_id") or c.ssh_id),
                pipeline_offset_applied=c.pipeline_offset_applied,
                candidate_internal_chains=list(c.candidate_internal_chains),
                is_compressed=c.is_compressed,
                is_temporal_signature=c.is_temporal_signature,
                out_of_range=eff_cyc < 0,
                applied_transforms=list(c.applied_transforms) + [self.transform_id],
            )
            projected.append(next_c)
        return projected

    def verify_boundary_health(
        self,
        ir: CanonicalScanIR,
        val_snaps: List[Dict[str, int]],
        vcd_clock_trace: Optional[Dict[str, object]] = None,
    ) -> BoundaryHealthCheckResult:
        nodes = self._ssh_nodes(ir)
        if not nodes:
            return BoundaryHealthCheckResult(
                transform_id=self.transform_id,
                kind=self.kind,
                healthy=True,
                status="BOUNDARY_HEALTHY",
                detail="No SSN/SSH nodes configured.",
            )

        missing: List[str] = []
        all_observed_keys = {k for snap in val_snaps for k in snap.keys()} if val_snaps else set()
        for node in nodes:
            ssh_inst = str(node.get("ssh_instance") or node.get("ssh_id") or "u_ssh")
            pkt_valid = str(node.get("packet_valid_signal") or "")
            virt_se = str(node.get("virtual_scan_enable") or "")
            for sig in (pkt_valid, virt_se):
                if sig and sig not in all_observed_keys:
                    missing.append(sig)

            if val_snaps and pkt_valid and pkt_valid in all_observed_keys:
                # During active shift cycles, packet_valid must assert at least once.
                active_seen = any(snap.get(pkt_valid) == 1 for snap in val_snaps[1:])
                if not active_seen:
                    return BoundaryHealthCheckResult(
                        transform_id=self.transform_id,
                        kind=self.kind,
                        healthy=False,
                        status="BOUNDARY_VIOLATION_DETECTED",
                        fault_signature="SSN_SSH_BOUNDARY_PROTOCOL_FAULT",
                        violated_net=pkt_valid,
                        instance_name=ssh_inst,
                        expected_value=1,
                        observed_value=0,
                        detail=(
                            f"SSN Streaming Scan Host '{ssh_inst}' never asserted packet_valid "
                            f"signal '{pkt_valid}' during active scan shift."
                        ),
                        root_cause_factors=[pkt_valid, ssh_inst],
                    )

        if missing:
            return BoundaryHealthCheckResult(
                transform_id=self.transform_id,
                kind=self.kind,
                healthy=True,
                status="BOUNDARY_UNOBSERVED",
                detail=f"SSN SSH boundary signals {missing} are not present in waveform.",
                missing_boundary_signals=sorted(set(missing)),
            )

        return BoundaryHealthCheckResult(
            transform_id=self.transform_id,
            kind=self.kind,
            healthy=True,
            status="BOUNDARY_HEALTHY",
            detail="All configured SSN SSH virtual scan boundaries are healthy.",
        )

    def suggest_boundary_signals(
        self,
        ir: CanonicalScanIR,
        candidate_chains: Optional[Sequence[str]] = None,
    ) -> List[str]:
        sigs: List[str] = []
        fab = getattr(ir, "fabric_network", None) or {}
        if fab.get("bus_clock"):
            sigs.append(str(fab["bus_clock"]))
        for node in self._ssh_nodes(ir):
            for k in ("packet_valid_signal", "virtual_scan_enable", "virtual_shift_clock"):
                if node.get(k):
                    sigs.append(str(node[k]))
        return sorted(set(sigs))


class Wrapper1500Transform(DFTBoundaryTransform):
    """
    Transform 1B (`IEEE_1500_WRAPPER`):
    Handles IEEE 1500 core wrapper serial/parallel mode verification (`SelectWIR`,
    `ShiftWR`, `TransferDR`) and wrapper chain offset projection.
    """

    def __init__(self, transform_id: str = "ieee1500_wrapper", params: Optional[Dict[str, object]] = None) -> None:
        super().__init__(transform_id=transform_id, kind="IEEE_1500_WRAPPER", params=params)

    def project_coordinates(
        self,
        coords: List[ProjectedCoordinate],
        ir: CanonicalScanIR,
    ) -> List[ProjectedCoordinate]:
        wrapper_head = int(self.params.get("wrapper_head_cells") or 0)
        wrapper_tail = int(self.params.get("wrapper_tail_cells") or 0)
        if wrapper_head == 0 and wrapper_tail == 0:
            return coords
        out: List[ProjectedCoordinate] = []
        for c in coords:
            eff = c.shift_cycle - wrapper_tail
            out.append(
                ProjectedCoordinate(
                    pattern_id=c.pattern_id,
                    channel_or_chain=c.channel_or_chain,
                    shift_cycle=eff,
                    expected=c.expected,
                    observed=c.observed,
                    core_instance=c.core_instance,
                    ssh_id=c.ssh_id,
                    pipeline_offset_applied=c.pipeline_offset_applied + wrapper_tail,
                    candidate_internal_chains=list(c.candidate_internal_chains),
                    is_compressed=c.is_compressed,
                    is_temporal_signature=c.is_temporal_signature,
                    out_of_range=eff < 0,
                    applied_transforms=list(c.applied_transforms) + [self.transform_id],
                )
            )
        return out

    def verify_boundary_health(
        self,
        ir: CanonicalScanIR,
        val_snaps: List[Dict[str, int]],
        vcd_clock_trace: Optional[Dict[str, object]] = None,
    ) -> BoundaryHealthCheckResult:
        shift_wr = str(self.params.get("shift_wr_signal") or "")
        instr_sig = str(self.params.get("instruction_signal") or "")
        wrapper_inst = str(self.params.get("wrapper_instance") or "u_wrapper_1500")
        all_keys = {k for snap in val_snaps for k in snap.keys()} if val_snaps else set()
        missing: List[str] = []
        for s in (shift_wr, instr_sig):
            if s and s not in all_keys:
                missing.append(s)
        if missing:
            return BoundaryHealthCheckResult(
                transform_id=self.transform_id,
                kind=self.kind,
                healthy=True,
                status="BOUNDARY_UNOBSERVED",
                detail=f"IEEE 1500 wrapper signal(s) {missing} not observed in waveform.",
                missing_boundary_signals=missing,
            )
        if val_snaps and instr_sig and instr_sig in all_keys:
            active_seen = any(snap.get(instr_sig) == 1 for snap in val_snaps[1:])
            if not active_seen:
                return BoundaryHealthCheckResult(
                    transform_id=self.transform_id,
                    kind=self.kind,
                    healthy=False,
                    status="BOUNDARY_VIOLATION_DETECTED",
                    fault_signature="IEEE_1500_WRAPPER_BYPASS_STUCK",
                    violated_net=instr_sig,
                    instance_name=wrapper_inst,
                    expected_value=1,
                    observed_value=0,
                    detail=(
                        f"IEEE 1500 wrapper '{wrapper_inst}' instruction signal '{instr_sig}' "
                        f"remained stuck at 0 (WS_BYPASS) during core scan test."
                    ),
                    root_cause_factors=[instr_sig, wrapper_inst],
                )
        return BoundaryHealthCheckResult(
            transform_id=self.transform_id,
            kind=self.kind,
            healthy=True,
            status="BOUNDARY_HEALTHY",
            detail="IEEE 1500 wrapper boundary controls validated.",
        )

    def suggest_boundary_signals(
        self,
        ir: CanonicalScanIR,
        candidate_chains: Optional[Sequence[str]] = None,
    ) -> List[str]:
        sigs: List[str] = []
        for k in (
            "instruction_signal",
            "shift_wr_signal",
            "capture_wr_signal",
            "transfer_dr_signal",
            "select_wir_signal",
        ):
            if self.params.get(k):
                sigs.append(str(self.params[k]))
        return sorted(set(sigs))


class IJTAGSIBTransform(DFTBoundaryTransform):
    """
    Transform 1C (`IEEE_1687_IJTAG`):
    Verifies IEEE 1687 IJTAG Segment Insertion Bit (SIB) network activation during scan test.
    """

    def __init__(self, transform_id: str = "ijtag_sib", params: Optional[Dict[str, object]] = None) -> None:
        super().__init__(transform_id=transform_id, kind="IEEE_1687_IJTAG", params=params)

    def project_coordinates(
        self,
        coords: List[ProjectedCoordinate],
        ir: CanonicalScanIR,
    ) -> List[ProjectedCoordinate]:
        sib_inst = str(self.params.get("sib_instance") or "u_ijtag_sib_0")
        out: List[ProjectedCoordinate] = []
        for c in coords:
            nc = ProjectedCoordinate(
                pattern_id=c.pattern_id,
                channel_or_chain=c.channel_or_chain,
                shift_cycle=c.shift_cycle,
                expected=c.expected,
                observed=c.observed,
                core_instance=c.core_instance or sib_inst,
                ssh_id=c.ssh_id,
                pipeline_offset_applied=c.pipeline_offset_applied,
                candidate_internal_chains=list(c.candidate_internal_chains),
                is_compressed=c.is_compressed,
                is_temporal_signature=c.is_temporal_signature,
                out_of_range=c.out_of_range,
                applied_transforms=list(c.applied_transforms) + [f"{self.kind}:{self.transform_id}"],
            )
            out.append(nc)
        return out

    def verify_boundary_health(
        self,
        ir: CanonicalScanIR,
        val_snaps: List[Dict[str, int]],
        vcd_clock_trace: Optional[Dict[str, object]] = None,
    ) -> BoundaryHealthCheckResult:
        sib_inst = str(self.params.get("sib_instance") or "u_ijtag_sib_0")
        sib_active = str(self.params.get("sib_active_signal") or "ijtag_sib_active")
        sib_sels = [str(s) for s in (self.params.get("sib_select_signals") or []) if s]
        se_sig = getattr(ir, "scan_enable_signal", "scan_enable")
        se_act = int(getattr(ir, "scan_enable_active_val", 1))

        active_vals: List[int] = []
        for snap in val_snaps:
            if not snap:
                continue
            if se_sig in snap and snap.get(se_sig) != se_act:
                continue
            if sib_active in snap:
                active_vals.append(int(snap[sib_active]))

        if not active_vals:
            return BoundaryHealthCheckResult(
                transform_id=self.transform_id,
                kind=self.kind,
                healthy=True,
                status="BOUNDARY_UNOBSERVED",
                instance_name=sib_inst,
                detail=f"IEEE 1687 IJTAG SIB active net '{sib_active}' not observed in Pass-1 waveform.",
                missing_boundary_signals=sorted(set([sib_active] + sib_sels)),
            )

        if all(v == 0 for v in active_vals):
            return BoundaryHealthCheckResult(
                transform_id=self.transform_id,
                kind=self.kind,
                healthy=False,
                status="BOUNDARY_VIOLATION_DETECTED",
                fault_signature="IJTAG_SIB_SEGMENT_BYPASSED",
                violated_net=sib_active,
                instance_name=sib_inst,
                expected_value=1,
                observed_value=0,
                detail=(
                    f"IEEE 1687 IJTAG SIB '{sib_inst}' active signal '{sib_active}' remained stuck at 0 "
                    f"(segment closed/bypassed) during active scan shift."
                ),
                root_cause_factors=[sib_active, sib_inst] + sib_sels,
            )

        return BoundaryHealthCheckResult(
            transform_id=self.transform_id,
            kind=self.kind,
            healthy=True,
            status="BOUNDARY_HEALTHY",
            instance_name=sib_inst,
            detail="IEEE 1687 IJTAG SIB boundary controls validated.",
        )

    def suggest_boundary_signals(
        self,
        ir: CanonicalScanIR,
        candidate_chains: Optional[Sequence[str]] = None,
    ) -> List[str]:
        sigs: List[str] = []
        if self.params.get("sib_active_signal"):
            sigs.append(str(self.params["sib_active_signal"]))
        for s in self.params.get("sib_select_signals") or []:
            if s:
                sigs.append(str(s))
        return sorted(set(sigs))


class PipelineShiftTransform(DFTBoundaryTransform):
    """
    Transform 2 (`PIPELINE_SHIFT`):
    Compensates for head/tail retiming pipeline registers inserted on scan channels
    or between SSN/EDT and top-level pads. Can be stacked arbitrarily many times.
    """

    def __init__(self, transform_id: str = "pipeline_shift", params: Optional[Dict[str, object]] = None) -> None:
        super().__init__(transform_id=transform_id, kind="PIPELINE_SHIFT", params=params)

    def _stages(self, ir: CanonicalScanIR) -> Tuple[int, int]:
        head = self.params.get("head_pipeline_stages")
        tail = self.params.get("tail_pipeline_stages")
        comp = getattr(ir, "compression_network", None) or {}
        h_val = int(head if head is not None else (comp.get("head_pipeline_stages") or 0))
        t_val = int(tail if tail is not None else (comp.get("tail_pipeline_stages") or 0))
        return max(0, h_val), max(0, t_val)

    def project_coordinates(
        self,
        coords: List[ProjectedCoordinate],
        ir: CanonicalScanIR,
    ) -> List[ProjectedCoordinate]:
        _head, tail = self._stages(ir)
        if tail <= 0:
            return coords
        projected: List[ProjectedCoordinate] = []
        for c in coords:
            eff_cycle = c.shift_cycle - tail
            projected.append(
                ProjectedCoordinate(
                    pattern_id=c.pattern_id,
                    channel_or_chain=c.channel_or_chain,
                    shift_cycle=eff_cycle,
                    expected=c.expected,
                    observed=c.observed,
                    core_instance=c.core_instance,
                    ssh_id=c.ssh_id,
                    pipeline_offset_applied=c.pipeline_offset_applied + tail,
                    candidate_internal_chains=list(c.candidate_internal_chains),
                    is_compressed=c.is_compressed,
                    is_temporal_signature=c.is_temporal_signature,
                    out_of_range=eff_cycle < 0,
                    applied_transforms=list(c.applied_transforms) + [self.transform_id],
                )
            )
        return projected

    def verify_boundary_health(
        self,
        ir: CanonicalScanIR,
        val_snaps: List[Dict[str, int]],
        vcd_clock_trace: Optional[Dict[str, object]] = None,
    ) -> BoundaryHealthCheckResult:
        head, tail = self._stages(ir)
        return BoundaryHealthCheckResult(
            transform_id=self.transform_id,
            kind=self.kind,
            healthy=True,
            status="BOUNDARY_HEALTHY",
            detail=f"Pipeline stage transform (head={head}, tail={tail}) active.",
        )

    def suggest_boundary_signals(
        self,
        ir: CanonicalScanIR,
        candidate_chains: Optional[Sequence[str]] = None,
    ) -> List[str]:
        sigs = self.params.get("pipeline_register_signals")
        if isinstance(sigs, list):
            return [str(s) for s in sigs if s]
        return []


class SpatialCompactorTransform(DFTBoundaryTransform):
    """
    Transform 3 (`SPATIAL_COMPACTOR`):
    Projects external EDT / DFTMAX / OPMISR channels onto candidate internal
    scan sub-chains (`internal_chain_taps`) and identifies the virtual internal
    `SI_k / SO_k` cut points so Load-side LFSR decompressors never need to be
    unrolled when internal chain waveforms are available.
    """

    def __init__(self, transform_id: str = "spatial_compactor", params: Optional[Dict[str, object]] = None) -> None:
        super().__init__(transform_id=transform_id, kind="SPATIAL_COMPACTOR", params=params)

    def project_coordinates(
        self,
        coords: List[ProjectedCoordinate],
        ir: CanonicalScanIR,
    ) -> List[ProjectedCoordinate]:
        comp = ir.compression_network or {}
        if not comp.get("enabled"):
            return coords

        comp_type = str(comp.get("compactor_type") or "XOR_SPACE_COMPACTOR").upper()
        is_temporal = comp_type == "OPMISR" or str(comp.get("compression_mode") or "").upper() == "STATEFUL_TEMPORAL"

        ext_map: Dict[str, List[str]] = {}
        for ext_ch in comp.get("external_channels", []):
            if not isinstance(ext_ch, dict):
                continue
            taps = [str(t) for t in (ext_ch.get("internal_chain_taps") or [])]
            if ext_ch.get("ext_channel_id"):
                ext_map[str(ext_ch["ext_channel_id"])] = taps
            if ext_ch.get("scan_out_signal"):
                ext_map[str(ext_ch["scan_out_signal"])] = taps

        projected: List[ProjectedCoordinate] = []
        for c in coords:
            taps = ext_map.get(c.channel_or_chain)
            if not taps:
                projected.append(c)
                continue
            projected.append(
                ProjectedCoordinate(
                    pattern_id=c.pattern_id,
                    channel_or_chain=c.channel_or_chain,
                    shift_cycle=c.shift_cycle,
                    expected=c.expected,
                    observed=c.observed,
                    core_instance=c.core_instance,
                    ssh_id=c.ssh_id,
                    pipeline_offset_applied=c.pipeline_offset_applied,
                    candidate_internal_chains=list(taps),
                    is_compressed=True,
                    is_temporal_signature=is_temporal,
                    out_of_range=c.out_of_range,
                    applied_transforms=list(c.applied_transforms) + [self.transform_id],
                )
            )
        return projected

    def verify_boundary_health(
        self,
        ir: CanonicalScanIR,
        val_snaps: List[Dict[str, int]],
        vcd_clock_trace: Optional[Dict[str, object]] = None,
    ) -> BoundaryHealthCheckResult:
        comp = ir.compression_network or {}
        if not comp.get("enabled"):
            return BoundaryHealthCheckResult(
                transform_id=self.transform_id,
                kind=self.kind,
                healthy=True,
                status="BOUNDARY_HEALTHY",
                detail="Compression disabled.",
            )

        all_keys = {k for snap in val_snaps for k in snap.keys()} if val_snaps else set()
        missing_internal: List[str] = []
        for ch in ir.scan_chains.values():
            if not ch.is_internal_compressed_chain:
                continue
            if ch.scan_in_port and ch.scan_in_port != "UNKNOWN" and ch.scan_in_port not in all_keys:
                missing_internal.append(ch.scan_in_port)
            if ch.cells:
                tail_q = ch.cells[-1].rtl_signal
                if tail_q and tail_q not in all_keys:
                    missing_internal.append(tail_q)

        if missing_internal:
            return BoundaryHealthCheckResult(
                transform_id=self.transform_id,
                kind=self.kind,
                healthy=True,
                status="BOUNDARY_UNOBSERVED",
                detail=(
                    "Internal compressed sub-chain boundary signals are not all observed in VCD; "
                    "Pass-1 MaxSAT de-aliasing will isolate candidate sub-chains for targeted Pass-2 recapture."
                ),
                missing_boundary_signals=sorted(set(missing_internal)),
            )

        tap_hits: List[Tuple[str, str, int, int]] = []
        missing_taps: List[str] = []
        mask_by_chain: Dict[str, str] = {}
        for ext_ch in comp.get("external_channels", []) or []:
            if not isinstance(ext_ch, dict):
                continue
            mask_map = ext_ch.get("mask_enable_signals") or {}
            if isinstance(mask_map, dict):
                for cid, msig in mask_map.items():
                    mask_by_chain[str(cid)] = str(msig)
        for cid, ch in ir.scan_chains.items():
            if not ch.is_internal_compressed_chain:
                continue
            so_sig = ch.scan_out_port
            masked_sig = f"masked_{cid}_so"
            mask_sig = mask_by_chain.get(cid, "")
            if so_sig and so_sig not in all_keys:
                missing_taps.append(so_sig)
            if masked_sig not in all_keys:
                missing_taps.append(masked_sig)
                continue
            if not so_sig or so_sig not in all_keys:
                continue
            for snap in val_snaps:
                if so_sig not in snap or masked_sig not in snap:
                    continue
                if mask_sig:
                    if mask_sig not in snap:
                        missing_taps.append(mask_sig)
                        continue
                    if int(snap.get(mask_sig, 0)) != 1:
                        continue
                so_v = int(snap.get(so_sig, 0)) & 1
                masked_v = int(snap.get(masked_sig, 0)) & 1
                if masked_v != so_v:
                    tap_hits.append((cid, masked_sig, so_v, masked_v))
                    break
        if tap_hits:
            cid, masked_sig, so_v, masked_v = tap_hits[0]
            return BoundaryHealthCheckResult(
                transform_id=self.transform_id,
                kind=self.kind,
                healthy=False,
                status="BOUNDARY_VIOLATION_DETECTED",
                fault_signature="EDT_XOR_TAP_STUCK",
                violated_net=masked_sig,
                instance_name=cid,
                expected_value=so_v,
                observed_value=masked_v,
                detail=(
                    f"EDT tap '{masked_sig}' on internal chain '{cid}' held {masked_v} while "
                    f"unmasked scan-out held {so_v} with the chain mask enabled."
                ),
                root_cause_factors=[masked_sig, cid, ir.scan_chains[cid].scan_out_port],
            )
        if missing_taps:
            return BoundaryHealthCheckResult(
                transform_id=self.transform_id,
                kind=self.kind,
                healthy=True,
                status="BOUNDARY_UNOBSERVED",
                detail="EDT mask/tap nets are not all observed in VCD.",
                missing_boundary_signals=sorted(set(missing_taps)),
            )

        return BoundaryHealthCheckResult(
            transform_id=self.transform_id,
            kind=self.kind,
            healthy=True,
            status="BOUNDARY_HEALTHY",
            detail="Internal compressed sub-chain SI/SO boundaries are observable in waveform.",
        )

    def suggest_boundary_signals(
        self,
        ir: CanonicalScanIR,
        candidate_chains: Optional[Sequence[str]] = None,
    ) -> List[str]:
        sigs: List[str] = []
        comp = ir.compression_network or {}
        target_set = set(candidate_chains or [])

        for ext_ch in comp.get("external_channels", []):
            if not isinstance(ext_ch, dict):
                continue
            mask_map = ext_ch.get("mask_enable_signals")
            if isinstance(mask_map, dict):
                for ch_id, m_sig in mask_map.items():
                    if not target_set or ch_id in target_set:
                        sigs.append(str(m_sig))

        for cid, ch in ir.scan_chains.items():
            if target_set and cid not in target_set:
                continue
            if not target_set and not ch.is_internal_compressed_chain:
                continue
            if ch.scan_in_port and ch.scan_in_port != "UNKNOWN":
                sigs.append(ch.scan_in_port)
            if ch.scan_out_port and ch.scan_out_port != "UNKNOWN":
                sigs.append(ch.scan_out_port)
            if ch.is_internal_compressed_chain:
                sigs.append(f"masked_{cid}_so")
            for cell in ch.cells:
                if cell.rtl_signal:
                    sigs.append(cell.rtl_signal)
        return sorted(set(sigs))


class ClockBurstTransform(DFTBoundaryTransform):
    """
    Transform 4 (`OCC_CLOCK_BURST`):
    Models On-Chip Clock Controllers (Tessent OCC / Synopsys DFTMAX OCC / Custom).
    Separates top-level slow shift clock from internal OCC capture clock output
    (`clock_out_net`), verifies capture pulse count on `clock_out_net`, and
    bisects faults between:
      (a) OCC internal failure (`fast_clock_net` dead, `scan_enable_net` stuck high,
          or `condition_signals` corrupted), vs.
      (b) Healthy OCC burst -> downstream functional capture-X / mismatch.
    """

    def __init__(self, transform_id: str = "occ_clock_burst", params: Optional[Dict[str, object]] = None) -> None:
        super().__init__(transform_id=transform_id, kind="OCC_CLOCK_BURST", params=params)

    def _controllers(self, ir: CanonicalScanIR) -> List[Dict[str, object]]:
        param_occs = self.params.get("clock_controllers")
        if isinstance(param_occs, list) and param_occs:
            return [dict(x) for x in param_occs if isinstance(x, dict)]
        ir_occs = getattr(ir, "clock_controllers", None)
        if ir_occs:
            return [dict(x) for x in ir_occs if isinstance(x, dict)]
        return []

    def project_coordinates(
        self,
        coords: List[ProjectedCoordinate],
        ir: CanonicalScanIR,
    ) -> List[ProjectedCoordinate]:
        # OCC operates on the clock/capture axis rather than shifting cell indices,
        # so it tags coordinates with the active transform for provenance.
        if not self._controllers(ir):
            return coords
        out: List[ProjectedCoordinate] = []
        for c in coords:
            out.append(
                ProjectedCoordinate(
                    pattern_id=c.pattern_id,
                    channel_or_chain=c.channel_or_chain,
                    shift_cycle=c.shift_cycle,
                    expected=c.expected,
                    observed=c.observed,
                    core_instance=c.core_instance,
                    ssh_id=c.ssh_id,
                    pipeline_offset_applied=c.pipeline_offset_applied,
                    candidate_internal_chains=list(c.candidate_internal_chains),
                    is_compressed=c.is_compressed,
                    is_temporal_signature=c.is_temporal_signature,
                    out_of_range=c.out_of_range,
                    applied_transforms=list(c.applied_transforms) + [self.transform_id],
                )
            )
        return out

    def verify_boundary_health(
        self,
        ir: CanonicalScanIR,
        val_snaps: List[Dict[str, int]],
        vcd_clock_trace: Optional[Dict[str, object]] = None,
    ) -> BoundaryHealthCheckResult:
        occs = self._controllers(ir)
        if not occs:
            return BoundaryHealthCheckResult(
                transform_id=self.transform_id,
                kind=self.kind,
                healthy=True,
                status="BOUNDARY_HEALTHY",
                detail="No OCC controllers configured.",
            )

        all_keys = {k for snap in val_snaps for k in snap.keys()} if val_snaps else set()
        edges_map: Dict[str, List[Dict[str, object]]] = {}
        if isinstance(vcd_clock_trace, dict) and isinstance(vcd_clock_trace.get("edges"), dict):
            edges_map = vcd_clock_trace["edges"]  # type: ignore[assignment]

        # Identify capture cycle indices from the observed SE-inactive window.
        # Expected CAPTURE_STROBE labels can lag the dump by one cycle; counting
        # OCC pulses on those SE-active cycles hides a truncated capture clock.
        se_sig = ir.scan_enable_signal
        se_act = int(ir.scan_enable_active_val)
        capture_indices: List[int] = []
        se_observed = bool(val_snaps) and any(se_sig in snap for snap in val_snaps)
        for idx, snap in enumerate(val_snaps):
            if idx == 0:
                continue
            if se_observed:
                if snap.get(se_sig) == (1 - se_act):
                    capture_indices.append(idx)
                continue
            exp_ph = ir.timeline_ir.expected_phase_at(idx) if ir.timeline_ir.expected_phase_by_cycle else ""
            if exp_ph == "CAPTURE_STROBE":
                capture_indices.append(idx)

        missing_sigs: List[str] = []
        for occ in occs:
            occ_id = str(occ.get("occ_id") or occ.get("occ_instance") or "u_occ")
            clk_out = str(occ.get("clock_out_net") or "")
            domain = str(occ.get("clock_domain") or clk_out)
            exp_pulses = int(
                occ.get("expected_capture_pulses")
                if occ.get("expected_capture_pulses") is not None
                else (ir.protocol_ir.capture_pulse_count or 1)
            )
            fast_clk = str(occ.get("fast_clock_net") or "")
            se_net = str(occ.get("scan_enable_net") or se_sig)
            cond_sigs = [str(s) for s in (occ.get("condition_signals") or []) if s]

            if not clk_out:
                continue
            if clk_out not in all_keys and clk_out not in edges_map:
                missing_sigs.append(clk_out)
                for extra in ([fast_clk, se_net] + cond_sigs):
                    if extra and extra not in all_keys:
                        missing_sigs.append(extra)
                continue

            # Count observed active pulses on `clk_out` during each capture window.
            # Multi-pattern dumps have one window per pattern; a truncated OCC clock
            # is a window whose pulse count disagrees with the programmed burst.
            obs_pulses = 0
            window_mismatch = False
            if capture_indices:
                windows: List[List[int]] = []
                for c_idx in capture_indices:
                    if not windows or c_idx != windows[-1][-1] + 1:
                        windows.append([c_idx])
                    else:
                        windows[-1].append(c_idx)
                window_counts: List[int] = []
                for win in windows:
                    cnt = 0
                    for c_idx in win:
                        if 0 <= c_idx < len(val_snaps) and val_snaps[c_idx].get(clk_out) == 1:
                            cnt += 1
                    window_counts.append(cnt)
                    obs_pulses += cnt
                window_mismatch = any(cnt != exp_pulses for cnt in window_counts)
            elif clk_out in edges_map:
                obs_pulses = sum(1 for e in edges_map[clk_out] if e.get("edge") == "posedge")
                window_mismatch = obs_pulses != exp_pulses

            if capture_indices and window_mismatch:
                factors: List[str] = [clk_out]
                cause_notes: List[str] = []
                if fast_clk and fast_clk in all_keys:
                    fast_toggled = any(val_snaps[c_idx].get(fast_clk) == 1 for c_idx in capture_indices)
                    if not fast_toggled:
                        factors.append(fast_clk)
                        cause_notes.append(f"fast_clock '{fast_clk}' remained 0 during capture")
                if se_net and se_net in all_keys:
                    se_stuck = any(val_snaps[c_idx].get(se_net) == se_act for c_idx in capture_indices)
                    if se_stuck:
                        factors.append(se_net)
                        cause_notes.append(f"scan_enable '{se_net}' remained active ({se_act}) during capture")
                for cs in cond_sigs:
                    if cs in all_keys:
                        c_val = val_snaps[capture_indices[0]].get(cs)
                        if c_val in (0, -1):
                            factors.append(cs)
                            cause_notes.append(f"OCC condition bit '{cs}'={c_val}")

                sub_reason = ("; ".join(cause_notes)) if cause_notes else "inspect OCC fast_clk gate and condition shift bits"
                return BoundaryHealthCheckResult(
                    transform_id=self.transform_id,
                    kind=self.kind,
                    healthy=False,
                    status="BOUNDARY_VIOLATION_DETECTED",
                    fault_signature="OCC_CAPTURE_PULSE_MISMATCH",
                    violated_net=clk_out,
                    instance_name=occ_id,
                    clock_domain=domain,
                    expected_value=exp_pulses,
                    observed_value=obs_pulses,
                    detail=(
                        f"OCC controller '{occ_id}' output '{clk_out}' (domain '{domain}') "
                        f"emitted {obs_pulses} capture pulse(s) vs expected {exp_pulses} ({sub_reason})."
                    ),
                    root_cause_factors=factors,
                )

        if missing_sigs:
            return BoundaryHealthCheckResult(
                transform_id=self.transform_id,
                kind=self.kind,
                healthy=True,
                status="BOUNDARY_UNOBSERVED",
                detail=f"OCC boundary clock/control signals {sorted(set(missing_sigs))} are not present in waveform.",
                missing_boundary_signals=sorted(set(missing_sigs)),
            )

        return BoundaryHealthCheckResult(
            transform_id=self.transform_id,
            kind=self.kind,
            healthy=True,
            status="BOUNDARY_HEALTHY",
            detail="All configured OCC capture clock bursts match protocol expectations.",
        )

    def suggest_boundary_signals(
        self,
        ir: CanonicalScanIR,
        candidate_chains: Optional[Sequence[str]] = None,
    ) -> List[str]:
        sigs: List[str] = []
        for occ in self._controllers(ir):
            for k in ("clock_out_net", "fast_clock_net", "slow_clock_net", "scan_enable_net"):
                if occ.get(k):
                    sigs.append(str(occ[k]))
            for cs in occ.get("condition_signals") or []:
                if cs:
                    sigs.append(str(cs))
        return sorted(set(sigs))


TRANSFORM_REGISTRY: Dict[str, Type[DFTBoundaryTransform]] = {
    "SSN_PACKET_DEMUX": PacketDemuxTransform,
    "IEEE_1500_WRAPPER": Wrapper1500Transform,
    "IEEE_1687_IJTAG": IJTAGSIBTransform,
    "PIPELINE_SHIFT": PipelineShiftTransform,
    "SPATIAL_COMPACTOR": SpatialCompactorTransform,
    "OCC_CLOCK_BURST": ClockBurstTransform,
}


def register_dft_transform(kind: str, cls: Type[DFTBoundaryTransform]) -> None:
    """Registers a new pluggable DFT boundary transform operator class."""
    TRANSFORM_REGISTRY[kind.upper()] = cls


class DFTTransformPipeline:
    """
    Composable outer-to-inner pipeline of `DFTBoundaryTransform` operators.
    Supports arbitrary nesting (e.g., SSN -> Pipe -> 1500 Wrapper -> Pipe -> EDT -> OCC).
    """

    def __init__(self, transforms: Optional[Sequence[DFTBoundaryTransform]] = None) -> None:
        self.transforms: List[DFTBoundaryTransform] = list(transforms or [])

    @classmethod
    def from_ir(cls, ir: CanonicalScanIR) -> "DFTTransformPipeline":
        """
        Builds the transform pipeline from explicit `ir.dft_transform_stack` if provided;
        otherwise auto-assembles the canonical stack from `fabric_network`,
        `compression_network` (including head/tail pipelines), and `clock_controllers`.
        """
        ops: List[DFTBoundaryTransform] = []
        t_stack = getattr(ir, "dft_transform_stack", None)
        if t_stack:
            for idx, item in enumerate(t_stack):
                if not isinstance(item, dict):
                    continue
                kind = str(item.get("kind") or "").upper()
                t_id = str(item.get("transform_id") or f"{kind.lower()}_{idx}")
                params = item.get("params") if isinstance(item.get("params"), dict) else {}
                op_cls = TRANSFORM_REGISTRY.get(kind)
                if op_cls is not None:
                    ops.append(op_cls(transform_id=t_id, params=params))
            return cls(ops)

        # Auto-assemble from declarative IR sections when `dft_transform_stack` is not explicitly listed
        fab = getattr(ir, "fabric_network", None) or {}
        if fab.get("enabled"):
            f_type = str(fab.get("fabric_type") or "SSN_PACKET_FABRIC").upper()
            if f_type == "IEEE_1500_WRAPPER":
                ops.append(Wrapper1500Transform(transform_id="auto_ieee1500_wrapper", params=fab))
            elif f_type == "IEEE_1687_IJTAG":
                ops.append(IJTAGSIBTransform(transform_id="auto_ijtag_sib", params=fab))
            else:
                ops.append(PacketDemuxTransform(transform_id="auto_ssn_packet_demux", params=fab))

        comp = getattr(ir, "compression_network", None) or {}
        head_p = int(comp.get("head_pipeline_stages") or 0)
        tail_p = int(comp.get("tail_pipeline_stages") or 0)
        if head_p > 0 or tail_p > 0:
            ops.append(
                PipelineShiftTransform(
                    transform_id="auto_edt_pipeline_shift",
                    params={
                        "head_pipeline_stages": head_p,
                        "tail_pipeline_stages": tail_p,
                    },
                )
            )

        if comp.get("enabled"):
            ops.append(SpatialCompactorTransform(transform_id="auto_spatial_compactor", params=comp))

        ir_occs = getattr(ir, "clock_controllers", None)
        if ir_occs:
            ops.append(
                ClockBurstTransform(
                    transform_id="auto_occ_clock_burst",
                    params={"clock_controllers": list(ir_occs)},
                )
            )

        return cls(ops)

    def is_empty(self) -> bool:
        return len(self.transforms) == 0

    def project_coordinates(
        self,
        coords: List[ProjectedCoordinate],
        ir: CanonicalScanIR,
    ) -> List[ProjectedCoordinate]:
        cur = list(coords)
        for op in self.transforms:
            cur = op.project_coordinates(cur, ir)
        return cur

    def verify_all_boundaries(
        self,
        ir: CanonicalScanIR,
        val_snaps: List[Dict[str, int]],
        vcd_clock_trace: Optional[Dict[str, object]] = None,
    ) -> List[BoundaryHealthCheckResult]:
        return [
            op.verify_boundary_health(ir, val_snaps, vcd_clock_trace=vcd_clock_trace)
            for op in self.transforms
        ]

    def suggest_all_boundary_signals(
        self,
        ir: CanonicalScanIR,
        candidate_chains: Optional[Sequence[str]] = None,
    ) -> List[str]:
        sigs: List[str] = []
        for op in self.transforms:
            sigs.extend(op.suggest_boundary_signals(ir, candidate_chains=candidate_chains))
        return sorted(set(sigs))

    def to_summary_dict(
        self,
        ir: CanonicalScanIR,
        val_snaps: Optional[List[Dict[str, int]]] = None,
        vcd_clock_trace: Optional[Dict[str, object]] = None,
        candidate_chains: Optional[Sequence[str]] = None,
    ) -> Dict[str, object]:
        checks = (
            self.verify_all_boundaries(ir, val_snaps or [], vcd_clock_trace=vcd_clock_trace)
            if val_snaps is not None
            else []
        )
        violations = [c.to_dict() for c in checks if not c.healthy]
        unobserved = [c.to_dict() for c in checks if c.status == "BOUNDARY_UNOBSERVED"]
        return {
            "active_transforms": [op.to_descriptor() for op in self.transforms],
            "boundary_health_checks": [c.to_dict() for c in checks],
            "boundary_violations": violations,
            "unobserved_boundaries": unobserved,
            "recommended_boundary_recapture_signals": self.suggest_all_boundary_signals(
                ir, candidate_chains=candidate_chains
            ),
        }
