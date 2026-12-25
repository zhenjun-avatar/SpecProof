"""
Primitive P1: Automatic Netlist Scan Chain Topology & Compactor Extractor
(`engine/atpg/scan_topology_extractor.py`).

Inspects an elaborated RTL or gate-level netlist (`ParsedVerilogModule`) together with
`rules/dft_atpg_rules_catalog.json` and `DesignIR` pin-role tainting to:
  1. Discover scan chains by tracing `TernaryNode(cond=SE, true_expr=SI, false_expr=D)` or
     SDFF cell instances from `scan_in` ports through `FF_0 -> FF_1 -> ... -> scan_out`.
  2. Identify per-cell local Scan Enable (`SE`) and Asynchronous Reset (`RN`) nets using both
     structural pin connections and buffer-tree taint propagation (`DesignIR.tainted_pin_roles`).
  3. Discover XOR spatial compactors / EDT compressor outputs (`ext_so = int_so_0 ^ int_so_1 ...`).
  4. Emit a validated `atpg_scan_spec.json` conforming to `specs/atpg_scan_spec.schema.json`.
"""

from __future__ import annotations

import json
from pathlib import Path
import re
from typing import Dict, List, Optional, Set, Tuple

from frontend_passes.atpg_format_adapters import (
    ATPGFormatAdapters,
    CanonicalScanCell,
    CanonicalScanChain,
    CanonicalScanIR,
)
from frontend_passes.canonical_atpg_ir import DesignIR
from frontend_passes.gate_liberty_compiler import GateLibertyCompiler
from frontend_passes.hierarchy_elaborator import HierarchyElaborator
from frontend_passes.verilog_parser import (
    ASTNode,
    BinOpNode,
    IdentNode,
    ParsedVerilogModule,
    SliceNode,
    TernaryNode,
    UnaryOpNode,
)


class ScanTopologyExtractor:
    """Deterministic Primitive P1 (`extract-scan-topo`)."""

    @classmethod
    def load_rules(
        cls,
        rules_path: Optional[Path] = None,
        project_override_paths: Optional[List[Path]] = None,
    ) -> dict:
        from frontend_passes.rule_catalog_loader import RuleCatalogLoader

        if rules_path and rules_path.is_file():
            rules_root = rules_path.parent
        elif rules_path:
            rules_root = rules_path
        else:
            try:
                from rules import rules_dir

                rules_root = rules_dir()
            except Exception:
                rules_root = Path(__file__).resolve().parents[2] / "rules"
        merged, _ = RuleCatalogLoader.load_merged_rules(
            rules_root=rules_root,
            project_override_paths=project_override_paths,
        )
        return merged

    @classmethod
    def extract_from_netlist(
        cls,
        verilog_or_filelist: Path,
        stil_path: Optional[Path] = None,
        scandef_path: Optional[Path] = None,
        tcd_report_path: Optional[Path] = None,
        output_spec_path: Optional[Path] = None,
        liberty_path: Optional[Path] = None,
        dialect_profile_path: Optional[Path] = None,
        cell_semantics_profile: Optional[str] = None,
        cell_semantics_catalog_path: Optional[Path] = None,
    ) -> Tuple[CanonicalScanIR, ParsedVerilogModule]:
        scan_inst_meta: Dict[str, Dict[str, str]] = {}
        design_ir: Optional[DesignIR] = None

        if verilog_or_filelist.suffix.lower() == ".f":
            parsed, _ = HierarchyElaborator.elaborate_filelist(verilog_or_filelist)
            design_ir = DesignIR(
                module_name=parsed.module_name,
                active_foundry_profile=cell_semantics_profile or "generic_foundry_v1",
            )
            GateLibertyCompiler.propagate_pin_roles_across_buffers(parsed, design_ir)
        else:
            parsed, scan_inst_meta = GateLibertyCompiler.compile_gate_netlist(
                verilog_or_filelist,
                liberty_path=liberty_path,
                cell_semantics_profile=cell_semantics_profile,
                cell_semantics_catalog_path=cell_semantics_catalog_path,
            )
            raw_dir = scan_inst_meta.pop("__design_ir__", None)
            design_ir = raw_dir if isinstance(raw_dir, DesignIR) else DesignIR(module_name=parsed.module_name)
            setattr(parsed, "scan_inst_meta", scan_inst_meta)

        rules = cls.load_rules()
        mux_rules = rules.get("rtl_scan_mux_inference", {})
        se_re = re.compile(
            mux_rules.get(
                "scan_enable_regex",
                r"(?:^|__|_)(?:scan_enable|scan_en|se|test_se|dft_se|shift_en|sen)(?:_\d+)?(?:_i|_o)?$",
            ),
            re.I,
        )
        si_re = re.compile(mux_rules.get("scan_in_regex", r"(?:scan_in|si|tdi)"), re.I)
        so_re = re.compile(mux_rules.get("scan_out_regex", r"(?:scan_out|so|tdo)"), re.I)
        tm_re = re.compile(mux_rules.get("test_mode_regex", r"(?:test_mode|tm|dft_mode)"), re.I)
        clk_re = re.compile(r"(?:^|__|_)(?:clk|clk_i|scan_clk|clock|tck)(?:_[a-zA-Z0-9]+)?$", re.I)

        ir = ATPGFormatAdapters.load_canonical_ir(
            stil_path=stil_path,
            scandef_path=scandef_path,
            tcd_report_path=tcd_report_path,
            dialect_profile_path=dialect_profile_path,
            default_module=parsed.module_name,
        )
        ir.design_ir = design_ir

        valid_sigs = cls.collect_all_module_signals(parsed, design_ir)
        cls._resolve_top_level_protocol_signals(ir, parsed, design_ir, stil_path)

        tainted_se_nets = {
            net
            for net, role_obj in design_ir.tainted_pin_roles.items()
            if role_obj.role == "SCAN_ENABLE"
        }

        # Analyze sequential updates for scan muxes: `reg <= se ? si_source : func_d`
        scan_links: Dict[Tuple[str, int], Tuple[str, int, str, str]] = {}
        for reg_name, seq_ast in parsed.seq_updates.items():
            inferred = cls._infer_scan_mux_from_expr(
                seq_ast.expr, ir.scan_enable_signal, se_re, tainted_se_nets
            )
            if inferred is not None:
                se_sig, src_sig, src_bit, pol = inferred
                scan_links[(reg_name, 0)] = (src_sig, src_bit, se_sig, pol)

        # Enrich existing STIL/ScanDEF chains with netlist-inferred SE / Reset / Clock signals
        if ir.scan_chains:
            for chain in ir.scan_chains.values():
                for cell in chain.cells:
                    leaf_inst = cell.cell_path.split("/")[-1]
                    if cell.rtl_signal not in parsed.signals and leaf_inst in scan_inst_meta:
                        cell.rtl_signal = scan_inst_meta[leaf_inst]["q_net"]
                    elif cell.rtl_signal in scan_inst_meta:
                        inst_info = scan_inst_meta[cell.rtl_signal]
                        cell.cell_path = cls._resolve_hierarchical_cell_path(
                            existing_path=cell.cell_path,
                            inst_name=cell.rtl_signal,
                            rtl_signal=inst_info["q_net"],
                            module_name=parsed.module_name,
                        )
                        cell.rtl_signal = inst_info["q_net"]
                    else:
                        leaf_meta = scan_inst_meta.get(leaf_inst)
                        inst_name = leaf_inst if leaf_meta else ""
                        cell.cell_path = cls._resolve_hierarchical_cell_path(
                            existing_path=cell.cell_path,
                            inst_name=inst_name,
                            rtl_signal=cell.rtl_signal,
                            module_name=parsed.module_name,
                        )

                    meta_match = scan_inst_meta.get(leaf_inst) or next(
                        (
                            m
                            for m in scan_inst_meta.values()
                            if isinstance(m, dict) and m.get("q_net") == cell.rtl_signal
                        ),
                        None,
                    )
                    if meta_match:
                        if meta_match.get("se_net"):
                            cell.se_signal = meta_match["se_net"]
                        elif ir.scan_enable_signal not in ("", "UNKNOWN"):
                            cell.se_signal = ir.scan_enable_signal
                        else:
                            cell.se_signal = "UNKNOWN"
                        if meta_match.get("se_active_val") is not None:
                            cell.se_active_val = int(meta_match["se_active_val"])
                        # Phase 6.1: Never leave a guessed 'rst_n' when the cell instance has no RN pin
                        # or when RN/SN is tied off to a constant literal like 1'b1 / 1'b0.
                        rn_raw = (meta_match.get("rn_net") or "").strip()
                        cell.async_reset_signal = (
                            ""
                            if re.match(r"^(?:\d+'[bBdDhH][0-9a-fA-F_]+|[01])$", rn_raw)
                            else rn_raw
                        )
                        if meta_match.get("rn_active_val") is not None:
                            cell.async_reset_active_val = int(meta_match["rn_active_val"])
                        sn_raw = (meta_match.get("sn_net") or "").strip()
                        cell.async_set_signal = (
                            ""
                            if re.match(r"^(?:\d+'[bBdDhH][0-9a-fA-F_]+|[01])$", sn_raw)
                            else sn_raw
                        )
                        if meta_match.get("sn_active_val") is not None:
                            cell.async_set_active_val = int(meta_match["sn_active_val"])
                        if meta_match.get("en_net"):
                            cell.data_enable_signal = meta_match["en_net"]
                        if meta_match.get("de_active_val") is not None:
                            cell.data_enable_active_val = int(meta_match["de_active_val"])
                        if meta_match.get("ret_net"):
                            cell.retention_signal = meta_match["ret_net"]
                        if meta_match.get("ret_active_val") is not None:
                            cell.retention_active_val = int(meta_match["ret_active_val"])
                        if meta_match.get("iso_net"):
                            cell.isolation_signal = meta_match["iso_net"]
                        if meta_match.get("iso_active_val") is not None:
                            cell.isolation_active_val = int(meta_match["iso_active_val"])
                        if meta_match.get("iso_clamp_val") is not None:
                            cell.isolation_clamp_val = int(meta_match["iso_clamp_val"])
                        if meta_match.get("ck_net") and meta_match["ck_net"] != "UNKNOWN":
                            cell.clock_domain = meta_match["ck_net"]
                        elif ir.shift_clock not in ("", "UNKNOWN"):
                            cell.clock_domain = ir.shift_clock
                        else:
                            cell.clock_domain = "UNKNOWN"
                        if meta_match.get("clock_active_edge"):
                            cell.clock_active_edge = meta_match["clock_active_edge"]
                        if meta_match.get("q_polarity") in ("+", "!"):
                            cell.polarity = meta_match["q_polarity"]
                        if meta_match.get("profile_id"):
                            cell.cell_semantics_profile = meta_match["profile_id"]
                        if meta_match.get("next_state_priority"):
                            cell.next_state_priority = tuple(
                                p for p in meta_match["next_state_priority"].split(",") if p
                            )
                    else:
                        key = (cell.rtl_signal, cell.reg_bit)
                        if key in scan_links:
                            _, _, se_sig, _ = scan_links[key]
                            cell.se_signal = se_sig
                        elif cell.se_signal in ("", "UNKNOWN") and ir.scan_enable_signal not in ("", "UNKNOWN"):
                            cell.se_signal = ir.scan_enable_signal
                        if cell.clock_domain in ("", "UNKNOWN") and ir.shift_clock not in ("", "UNKNOWN"):
                            cell.clock_domain = ir.shift_clock
                        rst_cand = cls._find_cell_reset_net(parsed, cell.rtl_signal, design_ir)
                        if rst_cand:
                            cell.async_reset_signal = rst_cand
                        elif cell.async_reset_signal not in parsed.signals:
                            cell.async_reset_signal = ""
        else:
            cls._trace_chains_from_netlist_links(
                ir, parsed, scan_links, si_re, so_re, scan_inst_meta, design_ir
            )

        # Resolve top-level shift_clock / capture_clock / scan_enable_signal from extracted scan cells
        cell_clks = [
            c.clock_domain
            for ch in ir.scan_chains.values()
            for c in ch.cells
            if c.clock_domain and c.clock_domain != "UNKNOWN" and c.clock_domain in valid_sigs
        ]
        if (ir.shift_clock in ("", "UNKNOWN") or ir.shift_clock not in valid_sigs) and cell_clks:
            ir.shift_clock = cell_clks[0]
        if ir.capture_clock in ("", "UNKNOWN") or ir.capture_clock not in valid_sigs:
            ir.capture_clock = ir.shift_clock if ir.shift_clock not in ("", "UNKNOWN") else "UNKNOWN"

        cell_ses = [
            c.se_signal
            for ch in ir.scan_chains.values()
            for c in ch.cells
            if c.se_signal and c.se_signal != "UNKNOWN" and c.se_signal in valid_sigs
        ]
        if (ir.scan_enable_signal in ("", "UNKNOWN") or ir.scan_enable_signal not in valid_sigs) and cell_ses:
            se_cand = cell_ses[0]
            if se_cand in design_ir.tainted_pin_roles:
                root_se = design_ir.tainted_pin_roles[se_cand].root_port
                if root_se in valid_sigs:
                    se_cand = root_se
            ir.scan_enable_signal = se_cand

        # Resolve top-level scan_out_port when the last cell Q drives an output port via assign
        for ch in ir.scan_chains.values():
            if ch.cells and (ch.scan_out_port in ("", "UNKNOWN") or ch.scan_out_port == ch.cells[-1].rtl_signal):
                tail_q = ch.cells[-1].rtl_signal
                for lhs, a_ast in parsed.assigns.items():
                    if (
                        lhs in parsed.signals
                        and parsed.signals[lhs].kind == "output"
                        and isinstance(a_ast.expr, IdentNode)
                        and a_ast.expr.name == tail_q
                    ):
                        ch.scan_out_port = lhs
                        break

        cls._detect_xor_compactor_network(ir, parsed, so_re)
        cls._extract_clock_gating_metadata(ir, parsed)
        cls._detect_occ_and_fabric_structures(ir, parsed, design_ir, rules)
        cls._detect_known_x_sources(ir, parsed, scan_inst_meta)

        ir.sync_sub_models()
        ir.topology_summary = cls.summarize_topology(ir)
        # Synchronize `ir.scan_enable_active_val` with cell declarative `se_active_val` when uniform
        cell_se_vals = {
            getattr(c, "se_active_val", 1)
            for ch in ir.scan_chains.values()
            for c in ch.cells
        }
        if len(cell_se_vals) == 1:
            ir.scan_enable_active_val = next(iter(cell_se_vals))
            ir.sync_sub_models()
        if output_spec_path is not None:
            output_spec_path.parent.mkdir(parents=True, exist_ok=True)
            output_spec_path.write_text(
                json.dumps(ir.to_spec_dict(), indent=2), encoding="utf-8"
            )

        return ir, parsed

    @classmethod
    def collect_all_module_signals(
        cls,
        parsed: ParsedVerilogModule,
        design_ir: Optional[DesignIR] = None,
        scan_inst_meta: Optional[Dict[str, Dict[str, str]]] = None,
    ) -> Set[str]:
        """
        Collects all valid signal/port/clock identifiers declared in the netlist module.
        Note: `VerilogASTCompiler` intentionally omits primary clock names (`clk`, `clk_i`, `clock`)
        from `parsed.signals` so they are not treated as state variables; this helper restores
        the exact clock/pin identifiers declared in the module or structural cell pins.
        """
        sigs: Set[str] = set(parsed.signals.keys())
        if design_ir is not None:
            for net, role_obj in design_ir.tainted_pin_roles.items():
                if net and net != "UNKNOWN":
                    sigs.add(net)
                if role_obj.root_port and role_obj.root_port != "UNKNOWN":
                    sigs.add(role_obj.root_port)
        if scan_inst_meta:
            for m in scan_inst_meta.values():
                if isinstance(m, dict):
                    for k in ("ck_net", "se_net", "rn_net", "sn_net", "si_net", "d_net", "q_net"):
                        v = m.get(k, "")
                        if v and v != "UNKNOWN":
                            sigs.add(v)
        if getattr(parsed, "file_path", ""):
            fp = Path(parsed.file_path)
            if fp.exists():
                src = fp.read_text(encoding="utf-8", errors="ignore")
                for m_clk in re.finditer(
                    r"always(?:_ff)?\s*@\s*\(\s*(?:posedge|negedge)\s+([a-zA-Z_][a-zA-Z0-9_]*)",
                    src,
                ):
                    sigs.add(m_clk.group(1))
                for m_in in re.finditer(
                    r"\b(?:input|output|inout|wire|reg|logic)\b[^;()]*?\b(clk|clk_i|clock|scan_clk)\b",
                    src,
                ):
                    sigs.add(m_in.group(1))
        return sigs

    @classmethod
    def _resolve_top_level_protocol_signals(
        cls,
        ir: CanonicalScanIR,
        parsed: ParsedVerilogModule,
        design_ir: DesignIR,
        stil_path: Optional[Path] = None,
    ) -> None:
        rules = cls.load_rules()
        heur = rules.get("netlist_extraction_heuristics", {})
        se_re = re.compile(heur.get("scan_enable_port_regex", r"^(scan_en|se|test_se|sen|scan_enable_\d+)$"), re.I)
        clk_re = re.compile(heur.get("clock_port_regex", r"^(clk|clock|scan_clk|clk_i|sys_clk)$"), re.I)
        tm_re = re.compile(heur.get("test_mode_port_regex", r"^(test_mode|tm|atpg_mode|dft_mode)$"), re.I)
        valid_sigs = cls.collect_all_module_signals(parsed, design_ir)

        for net, role_obj in design_ir.tainted_pin_roles.items():
            root_p = role_obj.root_port or net
            if role_obj.role == "SCAN_ENABLE" and ir.scan_enable_signal in ("", "UNKNOWN"):
                if root_p in parsed.signals and parsed.signals[root_p].kind == "input":
                    ir.scan_enable_signal = root_p
                elif net in valid_sigs:
                    ir.scan_enable_signal = net
            elif role_obj.role == "SHIFT_CLOCK" and ir.shift_clock in ("", "UNKNOWN"):
                if root_p in valid_sigs:
                    ir.shift_clock = root_p
                elif net in valid_sigs:
                    ir.shift_clock = net
            elif role_obj.role in ("ASYNC_RESET", "ASYNC_SET"):
                if root_p in parsed.signals and parsed.signals[root_p].kind == "input":
                    ir.test_mode_constraints.setdefault(root_p, 1 - int(role_obj.active_val))

        for sig_name, desc in parsed.signals.items():
            if desc.kind == "input":
                if ir.scan_enable_signal in ("", "UNKNOWN") and se_re.search(sig_name):
                    ir.scan_enable_signal = sig_name
                elif ir.shift_clock in ("", "UNKNOWN") and clk_re.search(sig_name):
                    ir.shift_clock = sig_name
                elif tm_re.search(sig_name):
                    ir.test_mode_constraints[sig_name] = 1
        if ir.shift_clock in ("", "UNKNOWN"):
            for cand_clk in ("clk_i", "clk", "scan_clk", "clock"):
                if cand_clk in valid_sigs:
                    ir.shift_clock = cand_clk
                    break
        if ir.capture_clock in ("", "UNKNOWN") and ir.shift_clock not in ("", "UNKNOWN"):
            ir.capture_clock = ir.shift_clock

    @classmethod
    def _resolve_hierarchical_cell_path(
        cls,
        existing_path: str,
        inst_name: str,
        rtl_signal: str,
        module_name: str,
    ) -> str:
        """Preserve multi-level STIL/ScanDEF/elaborated instance paths instead of flattening to u_top/."""
        existing = (existing_path or "").replace(".", "/").strip("/")
        inst = (inst_name or "").replace(".", "/").strip("/")
        if existing.count("/") >= 1:
            return existing
        if inst.count("/") >= 1:
            return inst
        leaf = inst or existing or (f"{rtl_signal}_reg" if rtl_signal else "")
        top = (module_name or "u_top").replace(".", "/")
        if leaf:
            return f"{top}/{leaf}" if top else leaf
        return rtl_signal or existing

    @classmethod
    def summarize_topology(cls, ir: CanonicalScanIR) -> Dict[str, object]:
        chains = []
        clock_domains: Set[str] = set()
        max_depth = 0
        for cid, chain in ir.scan_chains.items():
            cell_domains = []
            for cell in chain.cells:
                clock_domains.add(cell.clock_domain or ir.shift_clock)
                depth = (cell.cell_path or "").count("/") + (1 if cell.cell_path else 0)
                max_depth = max(max_depth, depth)
                cell_domains.append(cell.clock_domain or ir.shift_clock)
            chains.append(
                {
                    "chain_id": cid,
                    "scan_in_port": chain.scan_in_port,
                    "scan_out_port": chain.scan_out_port,
                    "length": len(chain.cells),
                    "is_internal_compressed_chain": chain.is_internal_compressed_chain,
                    "clock_domains": sorted(set(cell_domains)),
                    "hierarchical_paths": [c.cell_path for c in chain.cells],
                }
            )
        return {
            "chain_count": len(ir.scan_chains),
            "multi_chain": len(ir.scan_chains) > 1,
            "clock_domains": sorted(clock_domains),
            "multi_clock": len(clock_domains) > 1,
            "max_hierarchy_depth": max_depth,
            "chains": chains,
        }

    @classmethod
    def _infer_scan_mux_from_expr(
        cls,
        expr: ASTNode,
        default_se: str,
        se_re: re.Pattern,
        tainted_se_nets: Optional[Set[str]] = None,
    ) -> Optional[Tuple[str, str, int, str]]:
        """Checks if `expr` (or nested reset/if ternary) contains `se_cond ? si_expr : func_expr`."""
        tainted = tainted_se_nets or set()
        if isinstance(expr, TernaryNode):
            cond_names = cls._collect_idents(expr.cond)
            if any(c == default_se or c in tainted or se_re.search(c) for c in cond_names):
                se_sig = next(iter(cond_names))
                src_info = cls._extract_source_ident_bit(expr.true_expr)
                if src_info:
                    src_sig, src_bit, pol = src_info
                    return se_sig, src_sig, src_bit, pol
            sub_f = cls._infer_scan_mux_from_expr(expr.false_expr, default_se, se_re, tainted)
            if sub_f:
                return sub_f
            sub_t = cls._infer_scan_mux_from_expr(expr.true_expr, default_se, se_re, tainted)
            if sub_t:
                return sub_t
        return None

    @classmethod
    def _extract_source_ident_bit(cls, node: ASTNode) -> Optional[Tuple[str, int, str]]:
        if isinstance(node, IdentNode):
            return node.name, 0, "+"
        if isinstance(node, SliceNode) and node.msb == node.lsb:
            return node.name, node.lsb, "+"
        if isinstance(node, UnaryOpNode) and node.op in ("!", "~"):
            sub = cls._extract_source_ident_bit(node.operand)
            if sub:
                return sub[0], sub[1], "!"
        return None

    @classmethod
    def _find_cell_reset_net(
        cls,
        parsed: ParsedVerilogModule,
        rtl_sig: str,
        design_ir: Optional[DesignIR] = None,
    ) -> Optional[str]:
        """Finds async/sync reset net gating `rtl_sig` using structural fanin & tainted pin roles."""
        seq = parsed.seq_updates.get(rtl_sig)
        if seq:
            for f in seq.fanin:
                if design_ir and f in design_ir.tainted_pin_roles:
                    if design_ir.tainted_pin_roles[f].role == "ASYNC_RESET":
                        return f
                if any(k in f.lower() for k in ("rst", "reset", "clr", "cdn", "rn")):
                    return f
        for s in parsed.signals:
            if any(k in s.lower() for k in ("cell_rst", "scan_rst", "async_rst")):
                return s
        return None

    @classmethod
    def _trace_chains_from_netlist_links(
        cls,
        ir: CanonicalScanIR,
        parsed: ParsedVerilogModule,
        scan_links: Dict[Tuple[str, int], Tuple[str, int, str, str]],
        si_re: re.Pattern,
        so_re: re.Pattern,
        scan_inst_meta: Optional[Dict[str, Dict[str, str]]] = None,
        design_ir: Optional[DesignIR] = None,
    ) -> None:
        meta_map = scan_inst_meta or {}
        q_to_inst: Dict[str, Tuple[str, Dict[str, str]]] = {
            m["q_net"]: (inst_n, m)
            for inst_n, m in meta_map.items()
            if isinstance(m, dict) and m.get("is_lockup") != "true" and "q_net" in m
        }
        lockup_out_to_info: Dict[str, Tuple[str, str]] = {
            m["q_net"]: (m["si_net"], inst_n)
            for inst_n, m in meta_map.items()
            if isinstance(m, dict) and m.get("is_lockup") == "true" and "q_net" in m and "si_net" in m
        }

        fwd: Dict[Tuple[str, int], Tuple[str, int, str, str, bool, str]] = {}
        for (dst_reg, dst_bit), (src_sig, src_bit, se_sig, pol) in scan_links.items():
            via_lockup = False
            lockup_inst = ""
            eff_src = src_sig
            if src_sig in lockup_out_to_info:
                eff_src, lockup_inst = lockup_out_to_info[src_sig]
                via_lockup = True
            fwd[(eff_src, src_bit)] = (dst_reg, dst_bit, se_sig, pol, via_lockup, lockup_inst)

        si_ports = [s for s, d in parsed.signals.items() if d.kind == "input" and si_re.search(s)]
        for si_port in sorted(si_ports):
            first_hops = [
                (dst_reg, dst_bit, se_sig, pol)
                for (dst_reg, dst_bit), (src_sig, src_bit, se_sig, pol) in sorted(scan_links.items())
                if (src_sig, src_bit) == (si_port, 0)
            ]
            for sub_idx, first_hop in enumerate(first_hops):
                cells: List[CanonicalScanCell] = []
                cid = f"sc_{si_port}" if len(first_hops) == 1 else f"sc_{si_port}_{sub_idx}"
                dst_reg, dst_bit, se_sig, pol = first_hop
                via_lockup = False
                lockup_inst = ""
                visited: Set[Tuple[str, int]] = set()
                idx = 0
                while True:
                    visited.add((dst_reg, dst_bit))
                    inst_info = q_to_inst.get(dst_reg)
                    m_dict = inst_info[1] if inst_info else {}
                    c_path = cls._resolve_hierarchical_cell_path(
                        existing_path="",
                        inst_name=inst_info[0] if inst_info else "",
                        rtl_signal=dst_reg,
                        module_name=parsed.module_name,
                    )
                    clk_dom = (
                        m_dict.get("ck_net")
                        if (m_dict and m_dict.get("ck_net") and m_dict.get("ck_net") != "UNKNOWN")
                        else (ir.shift_clock if ir.shift_clock not in ("", "UNKNOWN") else "UNKNOWN")
                    )
                    clk_edge = m_dict.get("clock_active_edge", "posedge")
                    rst_sig = (
                        m_dict.get("rn_net")
                        if m_dict.get("rn_net")
                        else (cls._find_cell_reset_net(parsed, dst_reg, design_ir) or "")
                    )
                    rst_act = int(m_dict.get("rn_active_val", 0))
                    se_act = int(m_dict.get("se_active_val", ir.scan_enable_active_val))
                    sn_sig = m_dict.get("sn_net", "")
                    sn_act = int(m_dict.get("sn_active_val", 0))
                    de_sig = m_dict.get("en_net", "")
                    de_act = int(m_dict.get("de_active_val", 1))
                    ret_sig = m_dict.get("ret_net", "")
                    ret_act = int(m_dict.get("ret_active_val", 1))
                    iso_sig = m_dict.get("iso_net", "")
                    iso_act = int(m_dict.get("iso_active_val", 1))
                    iso_clamp = int(m_dict.get("iso_clamp_val", 0))
                    eff_pol = m_dict.get("q_polarity", pol) if m_dict.get("q_polarity") in ("+", "!") else pol
                    prof_id = m_dict.get("profile_id", design_ir.active_foundry_profile if design_ir else "generic_foundry_v1")
                    prio_tuple = (
                        tuple(p for p in m_dict["next_state_priority"].split(",") if p)
                        if m_dict.get("next_state_priority")
                        else ("RN", "SN", "RET", "ISO", "SE", "DE", "D")
                    )
                    cells.append(
                        CanonicalScanCell(
                            chain_id=cid,
                            cell_index=idx,
                            cell_path=c_path,
                            rtl_signal=dst_reg,
                            reg_bit=dst_bit,
                            polarity=eff_pol,
                            clock_domain=clk_dom,
                            clock_active_edge=clk_edge,
                            se_signal=se_sig,
                            se_active_val=se_act,
                            async_reset_signal=rst_sig,
                            async_reset_active_val=rst_act,
                            async_set_signal=sn_sig,
                            async_set_active_val=sn_act,
                            data_enable_signal=de_sig,
                            data_enable_active_val=de_act,
                            retention_signal=ret_sig,
                            retention_active_val=ret_act,
                            isolation_signal=iso_sig,
                            isolation_active_val=iso_act,
                            isolation_clamp_val=iso_clamp,
                            has_preceding_lockup_latch=via_lockup,
                            preceding_lockup_inst=lockup_inst,
                            cell_semantics_profile=prof_id,
                            next_state_priority=prio_tuple,
                        )
                    )
                    idx += 1
                    cur = (dst_reg, dst_bit)
                    if cur in fwd and fwd[cur][:2] not in visited:
                        dst_reg, dst_bit, se_sig, pol, via_lockup, lockup_inst = fwd[cur]
                    else:
                        break
                if cells:
                    ir.scan_chains[cid] = CanonicalScanChain(
                        chain_id=cid,
                        scan_in_port=si_port,
                        scan_out_port=cells[-1].rtl_signal,
                        cells=cells,
                    )

    @classmethod
    def _detect_xor_compactor_network(
        cls,
        ir: CanonicalScanIR,
        parsed: ParsedVerilogModule,
        so_re: re.Pattern,
    ) -> None:
        if ir.compression_network.get("enabled"):
            return
        ext_channels = []
        for lhs, a_ast in parsed.assigns.items():
            if so_re.search(lhs) and isinstance(a_ast.expr, BinOpNode) and a_ast.expr.op == "^":
                xor_leaves = cls._collect_xor_leaves(a_ast.expr)
                if len(xor_leaves) >= 2:
                    ext_channels.append(
                        {
                            "ext_channel_id": lhs,
                            "scan_out_signal": lhs,
                            "internal_chain_taps": sorted(xor_leaves),
                        }
                    )
        if ext_channels:
            ir.compression_network = {
                "enabled": True,
                "compactor_type": "XOR_SPACE_COMPACTOR",
                "external_channels": ext_channels,
            }

    @classmethod
    def _collect_xor_leaves(cls, node: ASTNode) -> List[str]:
        if isinstance(node, BinOpNode) and node.op == "^":
            return cls._collect_xor_leaves(node.left) + cls._collect_xor_leaves(node.right)
        return list(cls._collect_idents(node))

    @classmethod
    def _collect_idents(cls, node: ASTNode) -> Set[str]:
        if isinstance(node, IdentNode):
            return {node.name}
        if isinstance(node, SliceNode):
            return {node.name}
        if isinstance(node, UnaryOpNode):
            return cls._collect_idents(node.operand)
        if isinstance(node, BinOpNode):
            return cls._collect_idents(node.left) | cls._collect_idents(node.right)
        if isinstance(node, TernaryNode):
            return (
                cls._collect_idents(node.cond)
                | cls._collect_idents(node.true_expr)
                | cls._collect_idents(node.false_expr)
            )
        return set()

    @classmethod
    def _extract_clock_gating_metadata(
        cls,
        ir: CanonicalScanIR,
        parsed: ParsedVerilogModule,
    ) -> None:
        """Extracts structural clock-gating (ICG / gated clock) relationships from netlist assigns."""
        if ir.clock_gating:
            return
        shift_clk = ir.shift_clock
        if shift_clk in ("", "UNKNOWN"):
            return
        for lhs, a_ast in parsed.assigns.items():
            if isinstance(a_ast.expr, BinOpNode) and a_ast.expr.op in ("&", "&&"):
                leaves = cls._collect_idents(a_ast.expr)
                if shift_clk in leaves and len(leaves) >= 2:
                    en_cands = sorted(s for s in leaves if s != shift_clk)
                    ir.clock_gating = {
                        "gated_clock": lhs,
                        "ungated_clock": shift_clk,
                        "enable": en_cands[0],
                    }
                    break

    @classmethod
    def _detect_occ_and_fabric_structures(
        cls,
        ir: CanonicalScanIR,
        parsed: ParsedVerilogModule,
        design_ir: Optional[DesignIR],
        rules: dict,
    ) -> None:
        """
        Automatically discovers On-Chip Clock Controllers (OCC) and SSN / 1500 / 1687 fabric
        instances from declarative `occ_profiles` / `fabric_profiles` rules or structural
        clock-mux ternary assigns (`occ_clk = scan_en ? slow_clk : fast_clk_gated`).
        """
        occ_profiles = rules.get("occ_profiles", {}) if isinstance(rules, dict) else {}
        fabric_profiles = rules.get("fabric_profiles", {}) if isinstance(rules, dict) else {}
        existing_occ_outs = {
            str(o.get("clock_out_net")) for o in ir.clock_controllers if isinstance(o, dict)
        }

        if design_ir and design_ir.unresolved_cells:
            for u_cell in design_ir.unresolved_cells:
                c_type = u_cell.cell_type
                pins = u_cell.connected_pins or {}
                for prof_id, prof in occ_profiles.items():
                    if not isinstance(prof, dict) or not prof.get("module_regex"):
                        continue
                    if re.search(str(prof["module_regex"]), c_type, re.I) or re.search(
                        str(prof["module_regex"]), u_cell.inst_name, re.I
                    ):
                        clk_out = ""
                        for p_name in prof.get("clock_out_pins", []):
                            if p_name in pins:
                                clk_out = pins[p_name]
                                break
                        if not clk_out and u_cell.output_nets:
                            clk_out = u_cell.output_nets[0]
                        if clk_out and clk_out not in existing_occ_outs:
                            fast_clk = next(
                                (pins[p] for p in prof.get("fast_clock_pins", []) if p in pins),
                                "",
                            )
                            slow_clk = next(
                                (pins[p] for p in prof.get("slow_clock_pins", []) if p in pins),
                                ir.shift_clock,
                            )
                            se_net = next(
                                (pins[p] for p in prof.get("scan_enable_pins", []) if p in pins),
                                ir.scan_enable_signal,
                            )
                            ir.clock_controllers.append(
                                {
                                    "occ_id": u_cell.inst_name,
                                    "clock_domain": clk_out,
                                    "occ_instance": u_cell.inst_name,
                                    "profile_id": prof_id,
                                    "fast_clock_net": fast_clk,
                                    "slow_clock_net": slow_clk,
                                    "scan_enable_net": se_net,
                                    "clock_out_net": clk_out,
                                    "expected_capture_pulses": int(ir.protocol_ir.capture_pulse_count or 1),
                                }
                            )
                            existing_occ_outs.add(clk_out)
                        break

                for prof_id, f_prof in fabric_profiles.items():
                    if not isinstance(f_prof, dict) or not f_prof.get("module_regex"):
                        continue
                    if re.search(str(f_prof["module_regex"]), c_type, re.I) or re.search(
                        str(f_prof["module_regex"]), u_cell.inst_name, re.I
                    ):
                        ir.fabric_network.setdefault("enabled", True)
                        ir.fabric_network.setdefault(
                            "fabric_type", str(f_prof.get("fabric_type") or "SSN_PACKET_FABRIC")
                        )
                        nodes = ir.fabric_network.setdefault("ssh_nodes", [])
                        if isinstance(nodes, list):
                            nodes.append(
                                {
                                    "ssh_id": u_cell.inst_name,
                                    "ssh_instance": u_cell.inst_name,
                                    "slot_offset": 0,
                                    "slot_stride": 1,
                                }
                            )
                        break

        # Structural RTL OCC detection: `assign occ_clk_out = scan_en ? slow_clk : fast_gated_clk`
        se_sig = ir.scan_enable_signal
        for lhs, a_ast in parsed.assigns.items():
            if lhs in existing_occ_outs:
                continue
            if "occ" in lhs.lower() and isinstance(a_ast.expr, TernaryNode):
                cond_ids = cls._collect_idents(a_ast.expr.cond)
                if se_sig in cond_ids or any("se" in s.lower() or "scan" in s.lower() for s in cond_ids):
                    true_ids = sorted(cls._collect_idents(a_ast.expr.true_expr))
                    false_ids = sorted(cls._collect_idents(a_ast.expr.false_expr))
                    ir.clock_controllers.append(
                        {
                            "occ_id": f"rtl_occ_{lhs}",
                            "clock_domain": lhs,
                            "occ_instance": f"rtl_occ_{lhs}",
                            "profile_id": "GENERIC_ON_CHIP_CLOCK_CTRL",
                            "fast_clock_net": false_ids[0] if false_ids else "",
                            "slow_clock_net": true_ids[0] if true_ids else ir.shift_clock,
                            "scan_enable_net": next(iter(cond_ids)) if cond_ids else se_sig,
                            "clock_out_net": lhs,
                            "expected_capture_pulses": int(ir.protocol_ir.capture_pulse_count or 1),
                        }
                    )
                    existing_occ_outs.add(lhs)

    @classmethod
    def _detect_known_x_sources(
        cls,
        ir: CanonicalScanIR,
        parsed: ParsedVerilogModule,
        scan_inst_meta: Optional[Dict[str, Dict[str, str]]] = None,
    ) -> None:
        """
        Deterministically extracts known X-generator sources from both signal naming conventions
        and structural 2-FF CDC synchronizer chains (`top_input -> sync_ff1.D -> sync_ff1.Q -> sync_ff2.D`).
        """
        existing = {item.get("signal") for item in ir.known_x_sources if isinstance(item, dict)}
        control_ports: Set[str] = {
            ir.shift_clock,
            ir.capture_clock,
            ir.scan_enable_signal,
            *ir.test_mode_constraints.keys(),
        }
        for ch in ir.scan_chains.values():
            control_ports.add(ch.scan_in_port)
            control_ports.add(ch.scan_out_port)
            for c in ch.cells:
                if c.clock_domain:
                    control_ports.add(c.clock_domain)
                if c.se_signal:
                    control_ports.add(c.se_signal)
                if c.async_reset_signal:
                    control_ports.add(c.async_reset_signal)
                if c.async_set_signal:
                    control_ports.add(c.async_set_signal)

        # 1. Structural 2-FF CDC synchronizer chain detection on gate-level / RTL sequential cells
        meta_map = scan_inst_meta or {}
        d_to_q: Dict[str, List[str]] = {}
        for m in meta_map.values():
            if not isinstance(m, dict) or m.get("is_lockup") == "true":
                continue
            d_n = m.get("d_net", "").strip()
            q_n = m.get("q_net", "").strip()
            if d_n and q_n:
                d_to_q.setdefault(d_n, []).append(q_n)

        for d_in, first_qs in sorted(d_to_q.items()):
            if (
                d_in in existing
                or d_in in control_ports
                or d_in not in parsed.signals
                or parsed.signals[d_in].kind != "input"
            ):
                continue
            for q1 in first_qs:
                second_qs = d_to_q.get(q1, [])
                is_sync_named = any(
                    "sync" in s.lower() or "cdc" in s.lower()
                    for s in (q1, *second_qs)
                )
                if is_sync_named and second_qs:
                    ir.known_x_sources.append(
                        {
                            "signal": d_in,
                            "category": "CDC_METASTABLE",
                            "description": f"Asynchronous input '{d_in}' feeds 2-FF synchronizer chain ({q1} -> {second_qs[0]}).",
                        }
                    )
                    existing.add(d_in)
                    break

        # 2. Signal-level naming rules for memory, analog, and explicit CDC inputs
        for sig_name, desc in parsed.signals.items():
            if sig_name in existing or sig_name in parsed.assigns or sig_name in parsed.seq_updates:
                continue
            low = sig_name.lower()
            if low.endswith("_en") or low.endswith("_iso") or low.endswith("_sel"):
                continue
            if any(k in low for k in ("sram", "mem_rdata", "rf_rdata", "rom_dout")):
                ir.known_x_sources.append({"signal": sig_name, "category": "UNINIT_MEMORY"})
                existing.add(sig_name)
            elif any(k in low for k in ("adc_", "pll_", "analog_", "temp_sensor")):
                ir.known_x_sources.append({"signal": sig_name, "category": "ANALOG_MACRO"})
                existing.add(sig_name)
            elif any(k in low for k in ("cdc_", "async_")):
                ir.known_x_sources.append({"signal": sig_name, "category": "CDC_METASTABLE"})
                existing.add(sig_name)
