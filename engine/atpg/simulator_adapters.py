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
    seed: str = ""
    timeout_s: int = 60
    top_module: str = ""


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
        try:
            run_res = subprocess.run(
                [self.vvp, str(vvp_path), *request.plusargs],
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
        cmd = (
            f"source {to_wsl_path(env_sh)}; "
            f"iverilog -g2012 -DFUNCTIONAL -o {to_wsl_path(vvp_path)} "
            f'"$SKY130_PRIM" "$SKY130_V" {srcs} && '
            f"vvp {to_wsl_path(vvp_path)}"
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
