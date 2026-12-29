"""
Universal GF(2) Linear State-Space & Matrix Solver (`pattern_forge/gf2_solver.py`).

Unifies all linear spatial/temporal DFT compression structures (Broadcast Scan,
Tessent EDT Ring Generators, Synopsys DFTMAX Phase Shifters, XOR Trees, and
Cadence OPMISR / MISR temporal signature analyzers) under GF(2) linear algebra:
  1. `solve_gf2_linear_system(A, b)` -> Gaussian elimination over GF(2) to find a
     seed vector `s` satisfying `A * s = b (mod 2)` for care bits in a `CoreTestCube`.
  2. `evaluate_xor_compactor_response(...)` -> Three-valued (`'0'`, `'1'`, `'X'`)
     Kleene algebra evaluation through per-chain X-masking gates and XOR trees.
  3. `simulate_opmisr_signature(...)` -> GF(2)[x] temporal accumulation over shift cycles.
"""

from __future__ import annotations

from typing import Dict, List, Optional, Sequence, Tuple


class GF2StateSpaceSolver:
    """Deterministic GF(2) linear system solver and three-valued compactor evaluator."""

    @staticmethod
    def solve_gf2_linear_system(
        matrix_rows: List[List[int]],
        rhs_bits: List[int],
        num_vars: int,
    ) -> Tuple[bool, List[int]]:
        """
        Solves `A * x = b (mod 2)` using Gauss-Jordan elimination over GF(2).
        Returns `(is_solvable, solution_vector_of_length_num_vars)`.
        Free variables are deterministically assigned `0`.
        """
        if not matrix_rows:
            return True, [0] * num_vars

        m = len(matrix_rows)
        aug = [
            [int(matrix_rows[r][c]) & 1 for c in range(num_vars)] + [int(rhs_bits[r]) & 1]
            for r in range(m)
        ]

        pivot_col_for_row: Dict[int, int] = {}
        row = 0
        for col in range(num_vars):
            if row >= m:
                break
            pivot = None
            for r in range(row, m):
                if aug[r][col] == 1:
                    pivot = r
                    break
            if pivot is None:
                continue
            aug[row], aug[pivot] = aug[pivot], aug[row]
            pivot_col_for_row[row] = col
            for r in range(m):
                if r != row and aug[r][col] == 1:
                    for c in range(col, num_vars + 1):
                        aug[r][c] ^= aug[row][c]
            row += 1

        # Check for inconsistency: 0 == 1 row
        for r in range(row, m):
            if aug[r][num_vars] == 1:
                return False, [0] * num_vars

        sol = [0] * num_vars
        for r, col in pivot_col_for_row.items():
            sol[col] = aug[r][num_vars]
        return True, sol

    @staticmethod
    def kleene_xor(bits: Sequence[str]) -> str:
        """
        Three-valued XOR over `'0'`/`'L'`, `'1'`/`'H'`, and `'X'`.
        Returns `'L'` (for 0), `'H'` (for 1), or `'X'`.
        """
        parity = 0
        for b in bits:
            u = b.upper()
            if u in ("X", "Z"):
                return "X"
            if u in ("1", "H"):
                parity ^= 1
        return "H" if parity == 1 else "L"

    @staticmethod
    def kleene_and_mask(mask_enable: int, bit_val: str) -> str:
        """
        Per-chain X-masking AND gate:
        When `mask_enable == 0`, blocks `'X'` and outputs deterministic `'0'` (`'L'`).
        """
        if int(mask_enable) == 0:
            return "0"
        return bit_val

    @classmethod
    def compute_compacted_channel_stream(
        cls,
        internal_unload_bits: Dict[str, List[str]],
        tap_chains: Sequence[str],
        mask_enables: Dict[str, int],
        shift_cycles: int,
        is_opmisr: bool = False,
    ) -> str:
        """
        Computes the exact expected external channel unload stream (`'L'`, `'H'`, `'X'`)
        across `shift_cycles`.
        Note: During shift unload, cell `N-1` (closest to ScanOut) exits at `shift_cycle = 0`,
        and cell `0` (closest to ScanIn) exits at `shift_cycle = N-1`.
        """
        out_chars: List[str] = []
        misr_state = "L"

        for cyc in range(shift_cycles):
            masked_taps: List[str] = []
            for cid in tap_chains:
                chain_vec = internal_unload_bits.get(cid, [])
                n = len(chain_vec)
                cell_idx = n - 1 - cyc
                if 0 <= cell_idx < n:
                    raw_b = chain_vec[cell_idx]
                else:
                    raw_b = "0"
                m_en = mask_enables.get(cid, 1)
                masked_taps.append(cls.kleene_and_mask(m_en, raw_b))

            spatial_xor = cls.kleene_xor(masked_taps)
            if is_opmisr:
                # In Verilog: opmisr_q <= opmisr_q ^ xor_expr on posedge clk;
                # Strobe before posedge sees current opmisr_q, then updates for next cycle
                out_chars.append(misr_state)
                misr_state = cls.kleene_xor([misr_state, spatial_xor])
            else:
                out_chars.append(spatial_xor)

        return "".join(out_chars)

    @staticmethod
    def simulate_lfsr_phase_shifter_shift(
        *,
        initial_lfsr: Sequence[int],
        initial_head_pipes: Sequence[Sequence[int]],
        ext_si_streams: Sequence[str],
        shift_cycles: int,
        lfsr_width: int,
        lfsr_taps: Sequence[int],
        chain_ids: Sequence[str],
        chain_lengths: Dict[str, int],
        decompressor_tap_map: Optional[Dict[str, Sequence[int]]] = None,
    ) -> Tuple[Dict[str, List[str]], List[int], List[List[int]]]:
        """
        Bit-exact GF(2) cycle simulator for the DFTWeaver stateful LFSR / Ring-Generator
        Phase-Shifter Decompressor (`dft_weaver/shells.py`).
        Models exact Verilog NBA (`<=`) semantics:
          - Before each `posedge shift_clock`:
            - `effective_ext_si[i]` is `head_pipes[i][-1]` (if `head_stages > 0`) else `ext_si[i][cyc]`
            - `ch_si[c]` is XOR of `lfsr[t]` for `t` in chain `c`'s phase-shifter taps
            - `fb` is XOR of `lfsr[t]` for `t in lfsr_taps` XORed with all `effective_ext_si`
          - On `posedge shift_clock`:
            - Each chain shifts `cell[0] <= ch_si[c]`, `cell[k] <= cell[k-1]`
            - `lfsr <= [fb, lfsr[0], ..., lfsr[W-2]]` (bit 0 is LSB)
            - Each head pipe shifts `[ext_si[i][cyc], pipe[0], ..., pipe[H-2]]`
        Returns `(landed_bits_by_chain, next_lfsr, next_head_pipes)`.
        """
        w = max(2, int(lfsr_width or 4))
        taps = sorted({int(t) % w for t in (lfsr_taps or [0, w - 1])})
        tap_map = decompressor_tap_map or {}

        lfsr = [int(initial_lfsr[i]) & 1 if i < len(initial_lfsr) else 0 for i in range(w)]
        pipes = [list(int(b) & 1 for b in p) for p in initial_head_pipes]
        num_ext = max(1, len(ext_si_streams))
        while len(pipes) < num_ext:
            pipes.append([])

        chain_ps_taps: Dict[str, List[int]] = {}
        for c_idx, cid in enumerate(chain_ids):
            raw_t = tap_map.get(cid)
            if raw_t:
                chain_ps_taps[cid] = [int(t) % w for t in raw_t]
            else:
                chain_ps_taps[cid] = [c_idx % w, (c_idx + 1) % w]

        chain_regs: Dict[str, List[int]] = {
            cid: [0] * int(chain_lengths.get(cid, 0)) for cid in chain_ids
        }

        for cyc in range(shift_cycles):
            ext_in = [
                1 if (i < len(ext_si_streams) and cyc < len(ext_si_streams[i]) and ext_si_streams[i][cyc] in ("1", "H")) else 0
                for i in range(num_ext)
            ]
            eff_ext = [
                pipes[i][-1] if pipes[i] else ext_in[i]
                for i in range(num_ext)
            ]

            # Sample combinational outputs BEFORE posedge
            ch_si_val: Dict[str, int] = {}
            for cid in chain_ids:
                v = 0
                for t in chain_ps_taps[cid]:
                    v ^= lfsr[t]
                ch_si_val[cid] = v

            fb = 0
            for t in taps:
                fb ^= lfsr[t]
            for ev in eff_ext:
                fb ^= ev

            # Apply NBA updates on posedge
            for cid in chain_ids:
                reg = chain_regs[cid]
                if reg:
                    chain_regs[cid] = [ch_si_val[cid]] + reg[:-1]

            lfsr = [fb] + lfsr[:-1]

            for i in range(num_ext):
                if pipes[i]:
                    pipes[i] = [ext_in[i]] + pipes[i][:-1]

        landed_str = {
            cid: ["1" if b else "0" for b in reg] for cid, reg in chain_regs.items()
        }
        return landed_str, lfsr, pipes

    @staticmethod
    def advance_head_pipes_capture(
        head_pipes: Sequence[Sequence[int]],
        held_ext_si: Sequence[int],
        capture_pulses: int,
    ) -> List[List[int]]:
        """Advance un-gated head pipeline registers across capture clock pulses."""
        pipes = [list(int(b) & 1 for b in p) for p in head_pipes]
        for _ in range(max(0, int(capture_pulses))):
            for i, p in enumerate(pipes):
                if p:
                    val = int(held_ext_si[i]) & 1 if i < len(held_ext_si) else 0
                    pipes[i] = [val] + p[:-1]
        return pipes

    @classmethod
    def solve_lfsr_decompressor_input(
        cls,
        *,
        target_load_bits: Dict[str, Sequence[str]],
        initial_lfsr: Sequence[int],
        initial_head_pipes: Sequence[Sequence[int]],
        num_ext_channels: int,
        shift_cycles: int,
        lfsr_width: int,
        lfsr_taps: Sequence[int],
        chain_ids: Sequence[str],
        chain_lengths: Dict[str, int],
        decompressor_tap_map: Optional[Dict[str, Sequence[int]]] = None,
        fallback_streams: Optional[Sequence[str]] = None,
    ) -> Tuple[bool, List[str]]:
        """
        Solve the GF(2) linear system `A * u = b (mod 2)` for external channel bitstreams `u`
        that load `target_load_bits` into the internal scan chains through the stateful LFSR
        Phase-Shifter decompressor (accounting for nonzero `initial_lfsr` and `initial_head_pipes`).
        If overdetermined, falls back cleanly to `fallback_streams`.
        """
        num_ext = max(1, int(num_ext_channels))
        num_vars = num_ext * shift_cycles
        zero_streams = ["0" * shift_cycles for _ in range(num_ext)]

        # Zero-input affine offset (contribution of initial_lfsr + initial_head_pipes)
        base_landed, _, _ = cls.simulate_lfsr_phase_shifter_shift(
            initial_lfsr=initial_lfsr,
            initial_head_pipes=initial_head_pipes,
            ext_si_streams=zero_streams,
            shift_cycles=shift_cycles,
            lfsr_width=lfsr_width,
            lfsr_taps=lfsr_taps,
            chain_ids=chain_ids,
            chain_lengths=chain_lengths,
            decompressor_tap_map=decompressor_tap_map,
        )

        # Collect care-bit targets
        care_targets: List[Tuple[str, int, int]] = []
        for cid in chain_ids:
            vec = target_load_bits.get(cid, [])
            n_c = int(chain_lengths.get(cid, 0))
            for k in range(min(n_c, len(vec))):
                if vec[k] in ("0", "1", "L", "H"):
                    want = 1 if vec[k] in ("1", "H") else 0
                    base_b = 1 if base_landed[cid][k] == "1" else 0
                    care_targets.append((cid, k, want ^ base_b))

        if not care_targets:
            return True, list(fallback_streams) if fallback_streams else zero_streams

        # Build GF(2) impulse-response columns (linear part with zero initial state)
        zero_lfsr = [0] * max(2, int(lfsr_width or 4))
        zero_pipes = [[0] * len(p) for p in initial_head_pipes]
        cols: List[List[int]] = []
        for v_idx in range(num_vars):
            ext_i = v_idx // shift_cycles
            cyc_i = v_idx % shift_cycles
            imp = [
                ("0" * cyc_i + "1" + "0" * (shift_cycles - 1 - cyc_i)) if i == ext_i else ("0" * shift_cycles)
                for i in range(num_ext)
            ]
            imp_landed, _, _ = cls.simulate_lfsr_phase_shifter_shift(
                initial_lfsr=zero_lfsr,
                initial_head_pipes=zero_pipes,
                ext_si_streams=imp,
                shift_cycles=shift_cycles,
                lfsr_width=lfsr_width,
                lfsr_taps=lfsr_taps,
                chain_ids=chain_ids,
                chain_lengths=chain_lengths,
                decompressor_tap_map=decompressor_tap_map,
            )
            cols.append([1 if imp_landed[cid][k] == "1" else 0 for (cid, k, _) in care_targets])

        matrix_rows = [
            [cols[v][r] for v in range(num_vars)]
            for r in range(len(care_targets))
        ]
        rhs = [t[2] for t in care_targets]

        solvable, sol_vec = cls.solve_gf2_linear_system(matrix_rows, rhs, num_vars)
        if not solvable:
            return False, list(fallback_streams) if fallback_streams else zero_streams

        streams: List[str] = []
        for ext_i in range(num_ext):
            bits = sol_vec[ext_i * shift_cycles : (ext_i + 1) * shift_cycles]
            streams.append("".join("1" if b else "0" for b in bits))
        return True, streams
