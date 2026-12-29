"""
Bug Arena matrix web viewer (`bug_arena/matrix_web.py`).

Renders a self-contained HTML heatmap for the D x F coverage matrix and,
when a suite directory is present, overlays oracle pass/fail and grades.
"""

from __future__ import annotations

import json
import socket
import threading
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Dict, List, Optional, Sequence

from bug_arena.catalog.builtin_scenarios import SEED_ARENA_SCENARIOS
from bug_arena.catalog.matrix import (
    LEGAL_INJECTORS_BY_TOPOLOGY,
    _INJ_SHORT,
    _TOPO_SHORT,
    coverage_pairs,
    scenarios_for_tier,
)
from bug_arena.models import ArenaScenarioSpec, ArenaSuiteReport


def default_suite_dir(tier: str) -> Path:
    return Path("artifacts") / f"arena_matrix_{tier}"


def _verdict_map(suite_dir: Optional[Path]) -> Dict[str, Dict[str, object]]:
    if suite_dir is None:
        return {}
    report_path = Path(suite_dir) / "arena_suite_report.json"
    if not report_path.is_file():
        return {}
    raw = json.loads(report_path.read_text(encoding="utf-8"))
    out: Dict[str, Dict[str, object]] = {}
    for row in raw.get("verdicts") or []:
        if not isinstance(row, dict):
            continue
        sid = str(row.get("scenario_id") or "")
        if not sid:
            continue
        out[sid] = {
            "passed": bool(row.get("passed")),
            "observed_status": str(row.get("observed_status") or ""),
            "observed_grade": str(row.get("observed_grade") or ""),
            "observed_grade_level": int(row.get("observed_grade_level") or 0),
            "observed_mode": str(row.get("observed_mode") or ""),
            "failure_tags": list(row.get("failure_tags") or []),
        }
        p2 = row.get("pass2_verdict")
        if isinstance(p2, dict) and p2.get("scenario_id"):
            out[str(p2["scenario_id"])] = {
                "passed": bool(p2.get("passed")),
                "observed_status": str(p2.get("observed_status") or ""),
                "observed_grade": str(p2.get("observed_grade") or ""),
                "observed_grade_level": int(p2.get("observed_grade_level") or 0),
                "observed_mode": str(p2.get("observed_mode") or ""),
                "failure_tags": list(p2.get("failure_tags") or []),
            }
    return out


def build_matrix_payload(
    *,
    tier: str = "full",
    suite_dir: Optional[Path] = None,
    scenarios: Optional[Sequence[ArenaScenarioSpec]] = None,
    suite_rep: Optional[ArenaSuiteReport] = None,
) -> Dict[str, object]:
    pool = list(scenarios) if scenarios is not None else scenarios_for_tier(SEED_ARENA_SCENARIOS, tier)
    topologies = list(LEGAL_INJECTORS_BY_TOPOLOGY.keys())
    injectors = sorted({inj for group in LEGAL_INJECTORS_BY_TOPOLOGY.values() for inj in group})
    covered = coverage_pairs(pool)
    verdicts = _verdict_map(suite_dir)
    if suite_rep is not None:
        for v in suite_rep.verdicts:
            verdicts[v.scenario_id] = {
                "passed": bool(v.passed),
                "observed_status": v.observed_status,
                "observed_grade": v.observed_grade,
                "observed_grade_level": int(v.observed_grade_level),
                "observed_mode": v.observed_mode,
                "failure_tags": list(v.failure_tags),
            }
            if v.pass2_verdict is not None:
                p2 = v.pass2_verdict
                verdicts[p2.scenario_id] = {
                    "passed": bool(p2.passed),
                    "observed_status": p2.observed_status,
                    "observed_grade": p2.observed_grade,
                    "observed_grade_level": int(p2.observed_grade_level),
                    "observed_mode": p2.observed_mode,
                    "failure_tags": list(p2.failure_tags),
                }

    scenario_rows: List[Dict[str, object]] = []
    for spec in pool:
        verd = verdicts.get(spec.scenario_id) or {}
        scenario_rows.append(
            {
                "scenario_id": spec.scenario_id,
                "description": spec.description,
                "topology_preset": spec.topology_preset,
                "fault_injector_id": spec.fault_injector_id,
                "perturbation_id": spec.perturbation_id,
                "time_frames": spec.time_frames,
                "tags": list(spec.tags),
                "passed": verd.get("passed"),
                "observed_grade": verd.get("observed_grade", ""),
                "observed_grade_level": verd.get("observed_grade_level"),
                "observed_mode": verd.get("observed_mode", ""),
                "observed_status": verd.get("observed_status", ""),
                "failure_tags": verd.get("failure_tags", []),
            }
        )

    cells: List[Dict[str, object]] = []
    for topo in topologies:
        legal = LEGAL_INJECTORS_BY_TOPOLOGY.get(topo, set())
        for inj in injectors:
            hits = [
                row
                for row in scenario_rows
                if row["topology_preset"] == topo and row["fault_injector_id"] == inj
            ]
            ran = [h for h in hits if h.get("passed") is not None]
            failed = [h for h in ran if h.get("passed") is False]
            cells.append(
                {
                    "topology_preset": topo,
                    "fault_injector_id": inj,
                    "legal": inj in legal,
                    "covered": (topo, inj) in covered,
                    "scenario_ids": [str(h["scenario_id"]) for h in hits],
                    "ran_count": len(ran),
                    "failed_count": len(failed),
                    "passed_count": len(ran) - len(failed),
                }
            )

    judged = [r for r in scenario_rows if r.get("passed") is not None]
    return {
        "tier": tier,
        "suite_dir": str(suite_dir) if suite_dir else "",
        "topology_count": len(topologies),
        "legal_pair_count": sum(len(v) for v in LEGAL_INJECTORS_BY_TOPOLOGY.values()),
        "covered_pair_count": len(covered),
        "scenario_count": len(scenario_rows),
        "judged_count": len(judged),
        "passed_count": sum(1 for r in judged if r.get("passed") is True),
        "failed_count": sum(1 for r in judged if r.get("passed") is False),
        "topologies": topologies,
        "injectors": injectors,
        "topo_short": dict(_TOPO_SHORT),
        "inj_short": dict(_INJ_SHORT),
        "legal": {k: sorted(v) for k, v in LEGAL_INJECTORS_BY_TOPOLOGY.items()},
        "cells": cells,
        "scenarios": scenario_rows,
    }


def render_matrix_html(payload: Dict[str, object]) -> str:
    blob = json.dumps(payload, ensure_ascii=False).replace("</", "<\\/")
    return _HTML_TEMPLATE.replace("__PAYLOAD__", blob)


def write_matrix_html(
    out_dir: Path,
    *,
    tier: str = "full",
    suite_dir: Optional[Path] = None,
    scenarios: Optional[Sequence[ArenaScenarioSpec]] = None,
    suite_rep: Optional[ArenaSuiteReport] = None,
    filename: str = "matrix_view.html",
) -> Path:
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    payload = build_matrix_payload(
        tier=tier,
        suite_dir=suite_dir or out_dir,
        scenarios=scenarios,
        suite_rep=suite_rep,
    )
    path = out_dir / filename
    path.write_text(render_matrix_html(payload), encoding="utf-8")
    return path


def _port_is_free(port: int) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        try:
            sock.bind(("127.0.0.1", port))
        except OSError:
            return False
    return True


def _free_port(preferred: int) -> int:
    if preferred > 0 and _port_is_free(preferred):
        return preferred
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def serve_matrix_dir(directory: Path, *, port: int = 8765) -> ThreadingHTTPServer:
    directory = Path(directory).resolve()

    class _Handler(SimpleHTTPRequestHandler):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, directory=str(directory), **kwargs)

        def log_message(self, format: str, *args) -> None:  # noqa: A003
            return

    chosen = _free_port(port)
    httpd = ThreadingHTTPServer(("127.0.0.1", chosen), _Handler)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    return httpd


_HTML_TEMPLATE = r"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1" />
  <title>SpecProof Bug Arena Matrix</title>
  <style>
    :root {
      --bg: #10141c;
      --panel: #171d28;
      --line: #2a3446;
      --text: #e7edf7;
      --muted: #93a0b5;
      --pass: #1f8a4c;
      --fail: #c2413b;
      --cover: #2b6cb0;
      --empty: #243044;
      --illegal: #12161e;
    }
    * { box-sizing: border-box; }
    body {
      margin: 0;
      font-family: "Segoe UI", "PingFang SC", sans-serif;
      background: var(--bg);
      color: var(--text);
    }
    header, main { padding: 20px 24px; }
    header { border-bottom: 1px solid var(--line); background: #0d1118; }
    h1 { margin: 0 0 8px; font-size: 22px; }
    .sub { color: var(--muted); font-size: 13px; }
    .stats { display: flex; flex-wrap: wrap; gap: 10px; margin-top: 14px; }
    .stat {
      background: var(--panel);
      border: 1px solid var(--line);
      border-radius: 8px;
      padding: 10px 12px;
      min-width: 120px;
    }
    .stat b { display: block; font-size: 20px; }
    .stat span { color: var(--muted); font-size: 12px; }
    .toolbar { display: flex; gap: 10px; flex-wrap: wrap; margin: 16px 0; align-items: center; }
    input, select {
      background: var(--panel);
      color: var(--text);
      border: 1px solid var(--line);
      border-radius: 6px;
      padding: 6px 8px;
    }
    .legend { display: flex; gap: 12px; flex-wrap: wrap; color: var(--muted); font-size: 12px; }
    .swatch { display: inline-block; width: 12px; height: 12px; border-radius: 2px; margin-right: 6px; vertical-align: -1px; }
    .wrap { overflow: auto; border: 1px solid var(--line); border-radius: 10px; background: var(--panel); }
    table.matrix { border-collapse: collapse; min-width: 100%; }
    table.matrix th, table.matrix td { border: 1px solid var(--line); padding: 0; }
    table.matrix th {
      position: sticky; top: 0; background: #121826; z-index: 2;
      font-size: 11px; color: var(--muted); font-weight: 600;
    }
    table.matrix th.topo, table.matrix td.topo {
      position: sticky; left: 0; background: #121826; z-index: 1;
      text-align: left; padding: 8px 10px; white-space: nowrap; font-size: 12px;
    }
    table.matrix th.inj { height: 92px; min-width: 54px; }
    table.matrix th.inj span {
      writing-mode: vertical-rl; transform: rotate(180deg);
      display: inline-block; padding: 8px 0;
    }
    .cell {
      width: 54px; height: 42px; border: 0; width: 100%;
      color: white; cursor: pointer; font-size: 12px; font-weight: 700;
    }
    .cell.illegal { background: var(--illegal); cursor: default; color: #3a4558; }
    .cell.empty { background: var(--empty); color: #6d7b90; }
    .cell.cover { background: var(--cover); }
    .cell.pass { background: var(--pass); }
    .cell.fail { background: var(--fail); }
    .cell.active { outline: 2px solid #f4d27a; outline-offset: -2px; }
    .layout { display: grid; grid-template-columns: minmax(0, 1fr) 340px; gap: 16px; }
    .detail, .list {
      background: var(--panel); border: 1px solid var(--line); border-radius: 10px; padding: 14px;
    }
    .detail h2, .list h2 { margin: 0 0 10px; font-size: 15px; }
    .muted { color: var(--muted); font-size: 12px; }
    .sid { font-family: Consolas, monospace; font-size: 12px; }
    .row { padding: 8px 0; border-bottom: 1px solid var(--line); }
    .pill {
      display: inline-block; border-radius: 999px; padding: 1px 8px; font-size: 11px; margin-right: 6px;
    }
    .pill.pass { background: #163d28; color: #8ee0ad; }
    .pill.fail { background: #4a1d1d; color: #f0a8a4; }
    .pill.idle { background: #243044; color: #b7c3d6; }
    table.scenarios { width: 100%; border-collapse: collapse; font-size: 12px; }
    table.scenarios th, table.scenarios td { border-bottom: 1px solid var(--line); padding: 7px 6px; text-align: left; }
    @media (max-width: 1100px) { .layout { grid-template-columns: 1fr; } }
  </style>
</head>
<body>
  <header>
    <h1>Bug Arena D × F 覆盖矩阵</h1>
    <div class="sub" id="subtitle"></div>
    <div class="stats" id="stats"></div>
  </header>
  <main>
    <div class="toolbar">
      <label>筛选 <input id="q" placeholder="场景 / 拓扑 / 注入器" /></label>
      <label>状态
        <select id="status">
          <option value="all">全部</option>
          <option value="pass">仅通过</option>
          <option value="fail">仅失败</option>
          <option value="uncovered">合法但未覆盖</option>
        </select>
      </label>
      <div class="legend">
        <span><i class="swatch" style="background:#1f8a4c"></i>已跑且通过</span>
        <span><i class="swatch" style="background:#c2413b"></i>有失败</span>
        <span><i class="swatch" style="background:#2b6cb0"></i>目录已覆盖、尚无本次判定</span>
        <span><i class="swatch" style="background:#243044"></i>合法未覆盖</span>
        <span><i class="swatch" style="background:#12161e"></i>非法组合</span>
      </div>
    </div>
    <div class="layout">
      <div class="wrap"><table class="matrix" id="matrix"></table></div>
      <aside class="detail">
        <h2>格子详情</h2>
        <div id="detail" class="muted">点击矩阵中的格子查看场景。</div>
      </aside>
    </div>
    <div class="list" style="margin-top:16px">
      <h2>场景列表</h2>
      <table class="scenarios" id="scenarios"></table>
    </div>
  </main>
  <script>
    const DATA = __PAYLOAD__;
    const cellKey = (topo, inj) => topo + "||" + inj;
    const cellMap = {};
    DATA.cells.forEach(c => { cellMap[cellKey(c.topology_preset, c.fault_injector_id)] = c; });
    const scenMap = {};
    DATA.scenarios.forEach(s => { scenMap[s.scenario_id] = s; });

    function statusOf(cell) {
      if (!cell.legal) return "illegal";
      if (!cell.covered) return "empty";
      if (cell.failed_count > 0) return "fail";
      if (cell.ran_count > 0) return "pass";
      return "cover";
    }

    function renderStats() {
      document.getElementById("subtitle").textContent =
        "tier=" + DATA.tier + (DATA.suite_dir ? "  ·  suite=" + DATA.suite_dir : "  ·  仅目录覆盖，尚未叠加本次判定");
      const items = [
        ["场景数", DATA.scenario_count],
        ["合法格子", DATA.legal_pair_count],
        ["已覆盖格子", DATA.covered_pair_count],
        ["已判定", DATA.judged_count],
        ["通过", DATA.passed_count],
        ["失败", DATA.failed_count],
      ];
      document.getElementById("stats").innerHTML = items.map(([k,v]) =>
        `<div class="stat"><b>${v}</b><span>${k}</span></div>`).join("");
    }

    function matchesQuery(text) {
      const q = document.getElementById("q").value.trim().toLowerCase();
      return !q || String(text).toLowerCase().includes(q);
    }

    function cellVisible(cell) {
      const st = document.getElementById("status").value;
      const kind = statusOf(cell);
      if (st === "pass" && kind !== "pass") return false;
      if (st === "fail" && kind !== "fail") return false;
      if (st === "uncovered" && kind !== "empty") return false;
      const hay = [cell.topology_preset, cell.fault_injector_id].concat(cell.scenario_ids).join(" ");
      return matchesQuery(hay);
    }

    function renderMatrix() {
      const table = document.getElementById("matrix");
      let html = "<tr><th class='topo'>拓扑 \\ 注入器</th>";
      DATA.injectors.forEach(inj => {
        html += `<th class="inj" title="${inj}"><span>${DATA.inj_short[inj] || inj}</span></th>`;
      });
      html += "</tr>";
      DATA.topologies.forEach(topo => {
        html += `<tr><td class="topo" title="${topo}">${DATA.topo_short[topo] || topo}</td>`;
        DATA.injectors.forEach(inj => {
          const cell = cellMap[cellKey(topo, inj)];
          const kind = statusOf(cell);
          const label = !cell.legal ? "·" : (cell.scenario_ids.length ? String(cell.scenario_ids.length) : "0");
          const dim = cellVisible(cell) ? "" : " style='opacity:0.18'";
          html += `<td${dim}><button class="cell ${kind}" data-topo="${topo}" data-inj="${inj}" ${cell.legal ? "" : "disabled"}>${label}</button></td>`;
        });
        html += "</tr>";
      });
      table.innerHTML = html;
      table.querySelectorAll("button.cell").forEach(btn => {
        btn.addEventListener("click", () => showCell(btn.dataset.topo, btn.dataset.inj, btn));
      });
    }

    function pill(passed) {
      if (passed === true) return "<span class='pill pass'>PASS</span>";
      if (passed === false) return "<span class='pill fail'>FAIL</span>";
      return "<span class='pill idle'>未跑</span>";
    }

    function showCell(topo, inj, btn) {
      document.querySelectorAll("button.cell").forEach(b => b.classList.remove("active"));
      if (btn) btn.classList.add("active");
      const cell = cellMap[cellKey(topo, inj)];
      const box = document.getElementById("detail");
      if (!cell.scenario_ids.length) {
        box.innerHTML = `<div class="sid">${topo}</div><div class="sid">${inj}</div><p class="muted">该合法格子在当前 tier 还没有场景。</p>`;
        return;
      }
      box.innerHTML = `<div class="sid">${topo}</div><div class="sid">${inj}</div>` +
        cell.scenario_ids.map(id => {
          const s = scenMap[id];
          return `<div class="row">${pill(s.passed)}<span class="sid">${id}</span>
            <div class="muted">${s.description}</div>
            <div class="muted">P=${s.perturbation_id} · K=${s.time_frames} · ${s.observed_grade || "-"} · ${s.observed_mode || "-"}</div>
            ${(s.failure_tags && s.failure_tags.length) ? `<div class="muted">${s.failure_tags.join(", ")}</div>` : ""}
          </div>`;
        }).join("");
    }

    function renderScenarios() {
      const rows = DATA.scenarios.filter(s => matchesQuery(
        [s.scenario_id, s.topology_preset, s.fault_injector_id, s.perturbation_id, s.description].join(" ")
      ));
      const table = document.getElementById("scenarios");
      table.innerHTML = "<tr><th>结果</th><th>场景</th><th>拓扑</th><th>注入器</th><th>P</th><th>K</th><th>Grade</th><th>Mode</th></tr>" +
        rows.map(s => `<tr>
          <td>${pill(s.passed)}</td>
          <td class="sid">${s.scenario_id}</td>
          <td>${s.topology_preset}</td>
          <td>${s.fault_injector_id}</td>
          <td>${s.perturbation_id}</td>
          <td>${s.time_frames}</td>
          <td>${s.observed_grade_level == null ? "-" : ("L" + s.observed_grade_level)}</td>
          <td>${s.observed_mode || "-"}</td>
        </tr>`).join("");
    }

    function refresh() { renderMatrix(); renderScenarios(); }
    document.getElementById("q").addEventListener("input", refresh);
    document.getElementById("status").addEventListener("change", refresh);
    renderStats();
    refresh();
  </script>
</body>
</html>
"""
