"""
Unified HDL simulator adapters for Phase 3 / Phase 10 design Replay.

Supported tools (Phase 10.3 — all differences stay in this module):
  - Icarus Verilog (`iverilog` / `vvp`), including SKY130 models via WSL
  - Synopsys VCS
  - Cadence Xcelium (`xrun`)
  - Siemens Questa (`vlog` / `vsim`)

The core diagnoser and `DesignReplayEngine` must call `get_simulator_adapter(tool)`
only — never hard-code project names or vendor CLIs.

Adapters compile and execute a design + testbench. They never grant
`VERIFIED_BY_REPLAY`; Layer-6 grades Replay results separately. Missing tools
return `skipped=True` rather than a fake pass.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
import hashlib
import os
import shutil
import subprocess
from typing import Dict, List, Optional, Sequence, Tuple


def sha256_file(path: Optional[Path]) -> str:
    if path is None or not path.exists() or not path.is_file():
        return ""
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 16), b""):
            digest.update(chunk)
    return digest.hexdigest()


def to_wsl_path(path: Path) -> str:
    resolved = str(path.resolve())
    if len(resolved) >= 2 and resolved[1] == ":":
        return "/mnt/" + resolved[0].lower() + resolved[2:].replace("\\", "/")
    return resolved.replace("\\", "/")


def find_executable(names: Sequence[str], extra_paths: Sequence[str] = ()) -> Optional[str]:
    for name in names:
        found = shutil.which(name)
        if found:
            return found
    for extra in extra_paths:
        if extra and Path(extra).exists():
            return extra
    return None


@dataclass
class SimCompileRequest:
    netlist_path: Path
    tb_path: Path
    work_dir: Path
    output_stem: str
    extra_sources: List[Path] = field(default_factory=list)
    liberty_path: Optional[Path] = None
    timescale: str = "1ns/1ps"
    plusargs: List[str] = field(default_factory=list)
    vvp_flags: List[str] = field(default_factory=list)
    seed: str = ""
    timeout_s: int = 60
    top_module: str = ""
    enable_compile_cache: bool = False
    cache_dir: Optional[Path] = None


@dataclass
class SimRunResult:
    compiled: bool
    ran: bool
    returncode: int
    stdout: str
    stderr: str
    compile_options: List[str]
    simulator: str
    binary_path: str = ""
    skipped: bool = False
    skip_reason: str = ""

    @property
    def combined_output(self) -> str:
        return ((self.stdout or "") + "\n" + (self.stderr or "")).strip()

    @property
    def ok(self) -> bool:
        return (not self.skipped) and self.compiled and self.ran and self.returncode == 0


class SimulatorAdapter:
    """Common compile/run interface for design Replay."""

    tool_id: str = "generic"
    display_name: str = "generic"

    def available(self) -> bool:
        raise NotImplementedError

    def compile_and_run(self, request: SimCompileRequest) -> SimRunResult:
        raise NotImplementedError

    def describe_compile_options(self, request: SimCompileRequest) -> List[str]:
        raise NotImplementedError

    def _sources(self, request: SimCompileRequest) -> List[Path]:
        sources = [request.netlist_path, *request.extra_sources, request.tb_path]
        return [p for p in sources if p is not None]


class IcarusVerilogAdapter(SimulatorAdapter):
    tool_id = "iverilog"
    display_name = "Icarus Verilog"

    def __init__(self) -> None:
        self.iverilog = find_executable(
            ("iverilog", "iverilog.exe"),
            (r"C:\iverilog\bin\iverilog.exe",),
        )
        self.vvp = find_executable(
            ("vvp", "vvp.exe"),
            (r"C:\iverilog\bin\vvp.exe",),
        )

    def available(self) -> bool:
        return bool(self.iverilog and self.vvp) or shutil.which("wsl") is not None

    def needs_sky130(self, netlist_path: Path) -> bool:
        try:
            text = netlist_path.read_text(encoding="utf-8", errors="ignore")
        except OSError:
            return False
        return "sky130_fd_sc_hd" in text

    def describe_compile_options(self, request: SimCompileRequest) -> List[str]:
        opts = ["iverilog", "-g2012", "-o", f"{request.output_stem}.vvp"]
        if self.needs_sky130(request.netlist_path):
            opts.extend(["-DFUNCTIONAL", "$SKY130_PRIM", "$SKY130_V"])
        opts.extend(str(p) for p in self._sources(request))
        return opts

    def compile_and_run(self, request: SimCompileRequest) -> SimRunResult:
        request.work_dir.mkdir(parents=True, exist_ok=True)
        vvp_path = request.work_dir / f"{request.output_stem}.vvp"
        options = self.describe_compile_options(request)
        if self.needs_sky130(request.netlist_path):
            return self._compile_and_run_wsl(request, vvp_path, options)
        if not self.iverilog or not self.vvp:
            return SimRunResult(
                compiled=False,
                ran=False,
                returncode=127,
                stdout="",
                stderr="iverilog/vvp unavailable",
                compile_options=options,
                simulator=self.tool_id,
                skipped=True,
                skip_reason="iverilog/vvp unavailable",
            )
        srcs = [str(p) for p in self._sources(request)]
        timeout_s = request.timeout_s
        cached_vvp: Optional[Path] = None
        if request.enable_compile_cache:
            cdir = Path(request.cache_dir) if request.cache_dir else (request.work_dir / ".vvp_cache")
            cdir.mkdir(parents=True, exist_ok=True)
            h = hashlib.sha256()
            for sp in self._sources(request):
                h.update(sha256_file(sp).encode("ascii"))
            h.update(" ".join(options).encode("utf-8"))
            cached_vvp = cdir / f"{h.hexdigest()[:20]}.vvp"
            if cached_vvp.exists() and cached_vvp.stat().st_size > 0:
                shutil.copyfile(cached_vvp, vvp_path)

        if not (cached_vvp is not None and vvp_path.exists() and vvp_path.stat().st_size > 0):
            try:
                compile_res = subprocess.run(
                    [self.iverilog, "-g2012", "-o", str(vvp_path), *srcs],
                    capture_output=True,
                    text=True,
                    check=False,
                    timeout=timeout_s,
                    cwd=str(request.work_dir),
                )
            except subprocess.TimeoutExpired:
                return SimRunResult(
                    False, False, 124, "", "iverilog compile timed out", options, self.tool_id
                )
            if compile_res.returncode != 0:
                return SimRunResult(
                    compiled=False,
                    ran=False,
                    returncode=compile_res.returncode,
                    stdout=compile_res.stdout or "",
                    stderr=compile_res.stderr or "",
                    compile_options=options,
                    simulator=self.tool_id,
                    binary_path=str(vvp_path),
                )
            if cached_vvp is not None and vvp_path.exists():
                shutil.copyfile(vvp_path, cached_vvp)
        try:
            run_res = subprocess.run(
                [self.vvp, *request.vvp_flags, str(vvp_path), *request.plusargs],
                capture_output=True,
                text=True,
                check=False,
                timeout=timeout_s,
                cwd=str(request.work_dir),
            )
        except subprocess.TimeoutExpired:
            return SimRunResult(
                True, False, 124, "", "vvp run timed out", options, self.tool_id, str(vvp_path)
            )
        return SimRunResult(
            compiled=True,
            ran=True,
            returncode=run_res.returncode,
            stdout=run_res.stdout or "",
            stderr=run_res.stderr or "",
            compile_options=options,
            simulator=self.tool_id,
            binary_path=str(vvp_path),
        )

    def _compile_and_run_wsl(
        self,
        request: SimCompileRequest,
        vvp_path: Path,
        options: List[str],
    ) -> SimRunResult:
        env_sh = (
            Path(__file__).resolve().parents[2]
            / "benchmarks"
            / "case16_opentitan_uart_atpg"
            / "scripts"
            / "wsl_env.sh"
        )
        srcs = " ".join(f'"{to_wsl_path(p)}"' for p in self._sources(request))
        vvp_flag_str = (" " + " ".join(request.vvp_flags)) if request.vvp_flags else ""
        cmd = (
            f"source {to_wsl_path(env_sh)}; "
            f"iverilog -g2012 -DFUNCTIONAL -o {to_wsl_path(vvp_path)} "
            f'"$SKY130_PRIM" "$SKY130_V" {srcs} && '
            f"vvp{vvp_flag_str} {to_wsl_path(vvp_path)}"
        )
        timeout_s = max(request.timeout_s, 300)
        try:
            run = subprocess.run(
                ["wsl", "-e", "bash", "-lc", cmd],
                capture_output=True,
                text=True,
                check=False,
                timeout=timeout_s,
                cwd=str(request.work_dir),
            )
        except (subprocess.TimeoutExpired, FileNotFoundError) as exc:
            return SimRunResult(
                compiled=False,
                ran=False,
                returncode=124,
                stdout="",
                stderr=str(exc),
                compile_options=options,
                simulator=self.tool_id,
                skipped=True,
                skip_reason="WSL SKY130 simulation unavailable",
            )
        compiled = run.returncode == 0 or vvp_path.exists()
        ran = run.returncode == 0 or bool(run.stdout)
        return SimRunResult(
            compiled=compiled,
            ran=ran and compiled,
            returncode=run.returncode,
            stdout=run.stdout or "",
            stderr=run.stderr or "",
            compile_options=options,
            simulator=self.tool_id,
            binary_path=str(vvp_path),
        )


class VcsAdapter(SimulatorAdapter):
    tool_id = "vcs"
    display_name = "Synopsys VCS"

    def __init__(self) -> None:
        self.vcs = find_executable(("vcs",))

    def available(self) -> bool:
        return self.vcs is not None

    def describe_compile_options(self, request: SimCompileRequest) -> List[str]:
        opts = [
            "vcs",
            "-full64",
            "-sverilog",
            f"-timescale={request.timescale}",
            "-o",
            f"{request.output_stem}.simv",
        ]
        if request.seed:
            opts.append(f"+ntb_random_seed={request.seed}")
        opts.extend(str(p) for p in self._sources(request))
        return opts

    def compile_and_run(self, request: SimCompileRequest) -> SimRunResult:
        options = self.describe_compile_options(request)
        if not self.available():
            return SimRunResult(
                False, False, 127, "", "VCS unavailable", options, self.tool_id,
                skipped=True, skip_reason="Synopsys VCS is not installed",
            )
        request.work_dir.mkdir(parents=True, exist_ok=True)
        simv = request.work_dir / f"{request.output_stem}.simv"
        srcs = [str(p) for p in self._sources(request)]
        compile_cmd = [
            self.vcs, "-full64", "-sverilog", f"-timescale={request.timescale}",
            "-o", str(simv), *srcs,
        ]
        try:
            compile_res = subprocess.run(
                compile_cmd, capture_output=True, text=True, check=False,
                timeout=request.timeout_s, cwd=str(request.work_dir),
            )
        except subprocess.TimeoutExpired:
            return SimRunResult(False, False, 124, "", "VCS compile timed out", options, self.tool_id)
        if compile_res.returncode != 0:
            return SimRunResult(
                False, False, compile_res.returncode, compile_res.stdout or "",
                compile_res.stderr or "", options, self.tool_id, str(simv),
            )
        run_cmd = [str(simv), *request.plusargs]
        if request.seed:
            run_cmd.append(f"+ntb_random_seed={request.seed}")
        try:
            run_res = subprocess.run(
                run_cmd, capture_output=True, text=True, check=False,
                timeout=request.timeout_s, cwd=str(request.work_dir),
            )
        except subprocess.TimeoutExpired:
            return SimRunResult(True, False, 124, "", "VCS run timed out", options, self.tool_id, str(simv))
        return SimRunResult(
            True, True, run_res.returncode, run_res.stdout or "", run_res.stderr or "",
            options, self.tool_id, str(simv),
        )


class XceliumAdapter(SimulatorAdapter):
    tool_id = "xcelium"
    display_name = "Cadence Xcelium"

    def __init__(self) -> None:
        self.xrun = find_executable(("xrun", "xmsim"))

    def available(self) -> bool:
        return self.xrun is not None

    def describe_compile_options(self, request: SimCompileRequest) -> List[str]:
        opts = ["xrun", "-sv", "-64bit", "-timescale", request.timescale, "-xmlibdirname", request.output_stem]
        if request.seed:
            opts.extend(["-svseed", request.seed])
        opts.extend(str(p) for p in self._sources(request))
        return opts

    def compile_and_run(self, request: SimCompileRequest) -> SimRunResult:
        options = self.describe_compile_options(request)
        if not self.available() or self.xrun is None:
            return SimRunResult(
                False, False, 127, "", "Xcelium unavailable", options, self.tool_id,
                skipped=True, skip_reason="Cadence Xcelium is not installed",
            )
        request.work_dir.mkdir(parents=True, exist_ok=True)
        cmd = [
            self.xrun, "-sv", "-64bit", "-timescale", request.timescale,
            "-xmlibdirname", str(request.work_dir / request.output_stem),
        ]
        if request.seed:
            cmd.extend(["-svseed", request.seed])
        cmd.extend(str(p) for p in self._sources(request))
        cmd.extend(request.plusargs)
        try:
            run_res = subprocess.run(
                cmd, capture_output=True, text=True, check=False,
                timeout=request.timeout_s, cwd=str(request.work_dir),
            )
        except subprocess.TimeoutExpired:
            return SimRunResult(False, False, 124, "", "Xcelium run timed out", options, self.tool_id)
        ok = run_res.returncode == 0
        return SimRunResult(
            ok, ok, run_res.returncode, run_res.stdout or "", run_res.stderr or "",
            options, self.tool_id,
        )


class QuestaAdapter(SimulatorAdapter):
    tool_id = "questa"
    display_name = "Siemens Questa"

    def __init__(self) -> None:
        self.vlog = find_executable(("vlog",))
        self.vsim = find_executable(("vsim", "qrun"))

    def available(self) -> bool:
        return bool(self.vlog and self.vsim)

    def describe_compile_options(self, request: SimCompileRequest) -> List[str]:
        opts = ["vlog", "-sv", f"+timescale+{request.timescale}"]
        opts.extend(str(p) for p in self._sources(request))
        opts.extend(["vsim", "-c", "-do", "run -all; quit -f"])
        if request.top_module:
            opts.append(request.top_module)
        return opts

    def compile_and_run(self, request: SimCompileRequest) -> SimRunResult:
        options = self.describe_compile_options(request)
        if not self.available() or self.vlog is None or self.vsim is None:
            return SimRunResult(
                False, False, 127, "", "Questa unavailable", options, self.tool_id,
                skipped=True, skip_reason="Siemens Questa is not installed",
            )
        request.work_dir.mkdir(parents=True, exist_ok=True)
        srcs = [str(p) for p in self._sources(request)]
        try:
            compile_res = subprocess.run(
                [self.vlog, "-sv", f"+timescale+{request.timescale}", *srcs],
                capture_output=True, text=True, check=False,
                timeout=request.timeout_s, cwd=str(request.work_dir),
            )
        except subprocess.TimeoutExpired:
            return SimRunResult(False, False, 124, "", "Questa compile timed out", options, self.tool_id)
        if compile_res.returncode != 0:
            return SimRunResult(
                False, False, compile_res.returncode, compile_res.stdout or "",
                compile_res.stderr or "", options, self.tool_id,
            )
        top = request.top_module or "work." + request.tb_path.stem
        run_cmd = [self.vsim, "-c", "-do", "run -all; quit -f", top, *request.plusargs]
        if request.seed:
            run_cmd.extend(["-sv_seed", request.seed])
        try:
            run_res = subprocess.run(
                run_cmd, capture_output=True, text=True, check=False,
                timeout=request.timeout_s, cwd=str(request.work_dir),
            )
        except subprocess.TimeoutExpired:
            return SimRunResult(True, False, 124, "", "Questa run timed out", options, self.tool_id)
        return SimRunResult(
            True, True, run_res.returncode, run_res.stdout or "", run_res.stderr or "",
            options, self.tool_id,
        )


_ADAPTERS: Dict[str, type] = {
    "iverilog": IcarusVerilogAdapter,
    "icarus": IcarusVerilogAdapter,
    "vvp": IcarusVerilogAdapter,
    "vcs": VcsAdapter,
    "synopsys_vcs": VcsAdapter,
    "xcelium": XceliumAdapter,
    "xrun": XceliumAdapter,
    "cadence_xcelium": XceliumAdapter,
    "questa": QuestaAdapter,
    "vsim": QuestaAdapter,
    "siemens_questa": QuestaAdapter,
    "modelsim": QuestaAdapter,
}


def normalize_tool_id(tool: Optional[str]) -> str:
    key = (tool or "iverilog").strip().lower()
    adapter_cls = _ADAPTERS.get(key)
    if adapter_cls is None:
        return "iverilog"
    return adapter_cls.tool_id


def get_simulator_adapter(tool: Optional[str] = None) -> SimulatorAdapter:
    key = (tool or os.environ.get("SPECPROOF_SIMULATOR") or "iverilog").strip().lower()
    adapter_cls = _ADAPTERS.get(key, IcarusVerilogAdapter)
    return adapter_cls()


def list_simulator_status() -> List[Dict[str, object]]:
    seen = []
    rows = []
    for tool_id, cls in (
        ("iverilog", IcarusVerilogAdapter),
        ("vcs", VcsAdapter),
        ("xcelium", XceliumAdapter),
        ("questa", QuestaAdapter),
    ):
        adapter = cls()
        rows.append(
            {
                "tool": tool_id,
                "display_name": adapter.display_name,
                "available": adapter.available(),
            }
        )
        seen.append(tool_id)
    return rows


# ----------------------------------------------------------------------
# P2: Recompile-Free UCLI / Tcl Replay Safety Auditor & Precompiled Runner
# (Deterministic Kernel Gate for Agent-Synthesized Customer Replay Scripts)
# ----------------------------------------------------------------------

import re as _re


_FORBIDDEN_TARGET_PATTERNS = (
    _re.compile(r"(?:^|[./])(?:exp|expected|golden|ref|mask|xmask|compare|strobe|mismatch|total_mismatches|flog|error_cnt)", _re.I),
)

_FORBIDDEN_SCRIPT_PATTERNS = (
    ("SHELL_EXEC_FORBIDDEN", _re.compile(r"\b(?:exec|system)\s+", _re.I)),
    ("PIPE_OPEN_FORBIDDEN", _re.compile(r"\bopen\s+\|", _re.I)),
    ("TCHECK_DISABLE_FORBIDDEN", _re.compile(r"\b(?:tcheck_off|no_tcheck|\$disable_tcheck|assertion\s+-off)\b", _re.I)),
    ("DEPOSIT_EXPECTED_FORBIDDEN", _re.compile(r"\b(?:deposit|force)\s+[^\n;]*(?:expected|golden|total_mismatches|mask)", _re.I)),
)


@dataclass
class UCLIScriptAuditResult:
    """Fail-closed static audit of a UCLI / Tcl intervention script before execution."""

    safe: bool
    violations: List[str] = field(default_factory=list)
    forced_targets: List[str] = field(default_factory=list)
    released_targets: List[str] = field(default_factory=list)

    def to_dict(self) -> Dict[str, object]:
        return {
            "safe": self.safe,
            "violations": list(self.violations),
            "forced_targets": list(self.forced_targets),
            "released_targets": list(self.released_targets),
        }


def audit_ucli_replay_script(
    script_text: str,
    *,
    allowed_targets: Optional[Sequence[str]] = None,
) -> UCLIScriptAuditResult:
    """
    Deterministic safety audit for Agent- or engine-generated UCLI/Tcl replay scripts.
    Enforces Phase 10 invariants:
      - Never allow editing expected vectors, widening compare masks, or disabling timing checks.
      - Never allow arbitrary shell execution inside Tcl.
      - When `allowed_targets` (from `InterventionPlan.target_objects`) is supplied, every
        forced signal leaf must match an approved diagnosed target.
    """
    violations: List[str] = []
    forced_targets: List[str] = []
    released_targets: List[str] = []
    allowed_leafs = {
        str(t).strip().split(".")[-1].split("/")[-1]
        for t in (allowed_targets or [])
        if str(t).strip()
    }

    for raw_line in (script_text or "").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or line.startswith("//"):
            continue
        for tag, rx in _FORBIDDEN_SCRIPT_PATTERNS:
            if rx.search(line):
                violations.append(f"{tag}:{line[:120]}")

        m_force = _re.match(
            r"^(?:force|deposit)\s+(?:-\w+\s+)*([^\s={}]+)\s+",
            line,
            _re.I,
        )
        if m_force:
            tgt = m_force.group(1).strip().strip("{}")
            forced_targets.append(tgt)
            for frx in _FORBIDDEN_TARGET_PATTERNS:
                if frx.search(tgt):
                    violations.append(f"FORBIDDEN_FORCE_TARGET:{tgt}")
            if allowed_leafs:
                leaf = tgt.split(".")[-1].split("/")[-1]
                if leaf not in allowed_leafs and tgt not in allowed_leafs:
                    violations.append(f"UNAPPROVED_FORCE_TARGET:{tgt} not in {sorted(allowed_leafs)}")

        m_rel = _re.match(r"^release\s+(?:-\w+\s+)*([^\s;]+)", line, _re.I)
        if m_rel:
            released_targets.append(m_rel.group(1).strip().strip("{}"))

    return UCLIScriptAuditResult(
        safe=(len(violations) == 0),
        violations=violations,
        forced_targets=forced_targets,
        released_targets=released_targets,
    )


def build_precompiled_ucli_command(
    *,
    tool: str,
    script_path: Path,
    precompiled_artifact: Path,
    checkpoint_path: Optional[Path] = None,
    extra_plusargs: Optional[Sequence[str]] = None,
    allowed_targets: Optional[Sequence[str]] = None,
) -> Tuple[List[str], UCLIScriptAuditResult]:
    """
    Build a recompile-free commercial simulator UCLI/Tcl replay command reusing an
    existing customer `simv` / `xcelium.d` / Questa library and optional checkpoint.
    Fail-closed: returns an empty command list if `audit_ucli_replay_script` fails.
    """
    script_p = Path(script_path)
    script_txt = script_p.read_text(encoding="utf-8", errors="ignore") if script_p.exists() else ""
    audit = audit_ucli_replay_script(script_txt, allowed_targets=allowed_targets)
    if not audit.safe:
        return [], audit

    norm = normalize_tool_id(tool)
    cmd: List[str] = []
    if norm == "vcs":
        cmd = [str(precompiled_artifact), "-ucli", "-i", str(script_p)]
        if checkpoint_path is not None:
            cmd.append(f"+restore={checkpoint_path}")
    elif norm == "xcelium":
        cmd = ["xrun", "-R", "-xmlibdirname", str(precompiled_artifact), "-input", str(script_p)]
        if checkpoint_path is not None:
            cmd.extend(["-restart", str(checkpoint_path)])
    elif norm == "questa":
        cmd = ["vsim", "-c", str(precompiled_artifact), "-do", str(script_p)]
        if checkpoint_path is not None:
            cmd.extend(["-restore", str(checkpoint_path)])
    else:
        cmd = [str(precompiled_artifact), "-i", str(script_p)]

    for arg in extra_plusargs or []:
        if arg:
            cmd.append(str(arg))
    return cmd, audit


# ---------------------------------------------------------------------------
# V3 Commercial EDA Cluster Resilience & Pluggable Native Waveform Backends
# ---------------------------------------------------------------------------

_LICENSE_RETRY_RE = _re.compile(
    r"(?:FLEXlm|License\s+checkout\s+failed|Waiting\s+for\s+license|"
    r"Unable\s+to\s+checkout\s+a\s+license|\*F,LICFAIL|lmgrd|queue\s+timeout)",
    _re.I,
)


def is_retryable_license_error(sim_output: str) -> bool:
    """Detect transient commercial EDA license/queue failures suitable for bounded backoff retry."""
    return bool(_LICENSE_RETRY_RE.search(sim_output or ""))


def resolve_accessible_ucli_fallback_targets(
    blocked_net: str,
    *,
    dependency_cone: Dict[str, Sequence[str]],
    controllable_boundary_nets: Sequence[str],
    max_depth: int = 4,
) -> List[str]:
    """
    When a precompiled commercial `simv`/`xcelium.d` lacks `-debug_access`/`+acc` force
    permission on an internal net `blocked_net`, traverse the deterministic COI upstream
    (BFS up to `max_depth`) to return legal controllable boundary pins for UCLI fallback.
    """
    boundary = {str(x).strip() for x in controllable_boundary_nets if str(x).strip()}
    start = str(blocked_net or "").strip()
    if not start:
        return []
    visited = {start}
    frontier: List[Tuple[str, int]] = [(start, 0)]
    found: List[str] = []
    while frontier:
        cur, depth = frontier.pop(0)
        if depth > 0 and cur in boundary and cur not in found:
            found.append(cur)
            continue
        if depth >= max_depth:
            continue
        for src in sorted(dependency_cone.get(cur) or []):
            s = str(src).strip()
            if s and s not in visited:
                visited.add(s)
                frontier.append((s, depth + 1))
    return found


class WaveformBackendRegistry:
    """
    Pluggable native binary waveform backend registry (e.g., Verdi NPI `.fsdb`, C++ `fstapi`).
    Allows customer Linux clusters to register native zero-copy windowed readers without
    modifying SpecProof's core engine, while preserving deterministic fallback.
    """

    _readers: Dict[str, object] = {}

    @classmethod
    def register(cls, ext: str, reader_fn: object) -> None:
        norm = ext.lower() if ext.startswith(".") else f".{ext.lower()}"
        cls._readers[norm] = reader_fn

    @classmethod
    def unregister(cls, ext: str) -> None:
        norm = ext.lower() if ext.startswith(".") else f".{ext.lower()}"
        cls._readers.pop(norm, None)

    @classmethod
    def get(cls, wave_path: Path) -> Optional[object]:
        return cls._readers.get(Path(wave_path).suffix.lower())

    @classmethod
    def list_registered_extensions(cls) -> List[str]:
        return sorted(cls._readers.keys())
