"""Eight-stage adaptive LangGraph workflow (Phase 0 through Phase 7)."""

from __future__ import annotations

import inspect
import json
import mimetypes
import os
import re
import subprocess
import threading
import time
from dataclasses import asdict
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Literal, Optional

from dotenv import load_dotenv
from langgraph.errors import GraphInterrupt
from langgraph.graph import END, START, StateGraph
from langgraph.types import interrupt

from src.graph.context_parser import (
    ExtraContextExtraction,
    _extract_deterministic_context,
    extract_extra_context,
)
from src.graph.grafana_provider import (
    GrafanaDataProvider,
    PrometheusGrafanaProvider,
    _classify_grafana_bucket,
    _get_grafana_provider,
    _match_phase_bucket,
    analyze_grafana_screenshots,
)
from src.graph.state import StressTestState
from src.graph.vm_subgraph import ConnectivityProbeFn, build_vm_connectivity_subgraph
from src.tools.curl_discovery import build_curl_command, infer_success_checks, parse_curl
from src.llm import get_llm, supports_vision
from src.tools.gitlab_client import GitLabClient
from src.tools.glfm_reporter import TestRunReportItem, build_final_stress_report, preview_and_verify_glfm
from src.tools.k6_analyzer import (
    K6SummaryMetrics,
    SteppedAnalysisResult,
    analyze_sustained_slope,
    format_k6_terminal_from_summary,
    parse_summary_json,
    slice_ramping_csv,
)
from src.tools.vm_runner import (
    K6RunResult,
    VMConfig,
    ensure_vm_media_cache,
    execute_k6_test,
    mask_sensitive_text,
    run_ssh_command,
)


PROJECT_ROOT = Path(__file__).resolve().parent.parent.parent
TEMPLATE_PATH = PROJECT_ROOT / "templates" / "k6_parametric_template.js"
_LOG_LOCK = threading.Lock()


def resolve_run_root(project_root: Path, issue_iid: int = 0, run_id: str = "") -> Path:
    """Resolve an isolated per-run directory (runs/issue_<iid>/<run_id> or runs/<run_id>)."""
    clean_run = "".join(ch if (ch.isalnum() or ch in {"_", "-"}) else "_" for ch in str(run_id or "").strip())
    if issue_iid and clean_run:
        return project_root / "runs" / f"issue_{issue_iid}" / clean_run
    if issue_iid:
        return project_root / "runs" / f"issue_{issue_iid}"
    return project_root / "runs" / (clean_run or "manual_run")


def append_run_log(run_root: Path, stage: str, message: str) -> None:
    """Append a masked timestamped event line to `<run_root>/debug.log` for UI diagnostics."""
    try:
        run_root.mkdir(parents=True, exist_ok=True)
        ts = datetime.now().astimezone().strftime("%Y-%m-%d %H:%M:%S")
        safe_msg = mask_sensitive_text(str(message)).replace("\r", " ").strip()
        line = f"[{ts}] [{stage}] {safe_msg}\n"
        log_path = run_root / "debug.log"
        with _LOG_LOCK:
            with log_path.open("a", encoding="utf-8") as f:
                f.write(line)
    except Exception:
        pass

RunnerFn = Callable[[Literal["vm", "local"], str, str, Path, Dict[str, str], Path, bool], K6RunResult]
DiscoveryFn = Callable[[StressTestState], tuple[int, Any, str]]


def _default_stages() -> List[Dict[str, Any]]:
    return [{"duration": "1m", "target": v} for v in range(1, 11)]


def _cool_down(state: StressTestState) -> None:
    sec = float(state.get("cool_down_sec", 45.0))
    if sec > 0:
        time.sleep(sec)


class UserCancelledError(RuntimeError):
    """Raised when an operator explicitly declines an interactive step-approval prompt."""


def _maybe_approve_step(state: StressTestState, step_label: str, params: Dict[str, Any]) -> None:
    if state.get("interactive_approval", False):
        resp = interrupt({"action": "approve_step", "step": step_label, "params": params})
        if isinstance(resp, dict) and resp.get("approved") is False:
            raise UserCancelledError(f"Execution cancelled by user before '{step_label}'.")


def _default_discovery_probe(state: StressTestState) -> tuple[int, Any, str]:
    """Run a single live cURL request to verify HTTP status and JSON contract."""
    parsed = parse_curl(state["curl_command"])
    file_overrides: Dict[str, str] = {}
    file_specs = state.get("file_specs") or []
    data_dir = state.get("data_dir", "")
    if file_specs:
        first_pkg = file_specs[0]
        for field_name, meta in first_pkg.items():
            if field_name == "_weight":
                continue
            p = str(meta.get("path", ""))
            if data_dir and not p.startswith("/"):
                p = f"{data_dir.rstrip('/')}/{p}"
            file_overrides[field_name] = p

    resolve_ip = (
        (state.get("resolve_ip") or os.getenv("TARGET_RESOLVE_IP", "").strip()) or None
        if state.get("needs_host_resolve")
        else None
    )
    cmd = build_curl_command(parsed, resolve_ip=resolve_ip, file_overrides=file_overrides, mask_secrets=False)
    cmd_with_code = f"{cmd} -w '\\n__HTTP_CODE__:%{{http_code}}'"

    try:
        if state.get("execution_mode", "vm") == "vm":
            proc = run_ssh_command(VMConfig.from_env(), cmd_with_code, timeout=60)
        else:
            proc = subprocess.run(["bash", "-c", cmd_with_code], capture_output=True, text=True, timeout=60)
    except subprocess.TimeoutExpired:
        return 0, None, "Discovery curl probe timed out after 60s."

    raw_out = proc.stdout.strip()
    if "__HTTP_CODE__:" not in raw_out:
        return 0, None, mask_sensitive_text(proc.stderr or raw_out)

    body_part, code_part = raw_out.rsplit("__HTTP_CODE__:", 1)
    code = int(code_part.strip()) if code_part.strip().isdigit() else 0
    try:
        body_json = json.loads(body_part.strip())
    except Exception:
        body_json = body_part.strip()
    return code, body_json, ""


def _build_base_env(state: StressTestState) -> Dict[str, str]:
    env: Dict[str, str] = {
        "SERVICE_NAME": state.get("service_name", "AI_Service"),
        "TARGET_URL": state["target_url"],
        "HTTP_METHOD": state.get("http_method", "POST"),
        "SLA_P95_MS": str(state.get("sla_p95_ms", 3000.0)),
        "BREAKPOINT_P95_MS": str(state.get("breakpoint_p95_ms", 30000.0)),
        "ABORT_ERR_RATE": str(state.get("max_error_rate", 0.01)),
        "EXPECTED_STATUS": state.get("expected_status", "200"),
    }
    if state.get("needs_host_resolve") and state.get("target_host") and state.get("resolve_ip"):
        env["TARGET_HOST"] = state["target_host"]
        env["TARGET_IP"] = state["resolve_ip"]
    if state.get("headers"):
        env["HEADERS_JSON"] = json.dumps(state["headers"], ensure_ascii=False)
    if state.get("form_fields"):
        env["FORM_FIELDS_JSON"] = json.dumps(state["form_fields"], ensure_ascii=False)
    if state.get("json_body"):
        env["JSON_BODY"] = state["json_body"]
    if state.get("data_dir"):
        env["DATA_DIR"] = state["data_dir"]
    if state.get("file_specs"):
        env["FILE_SPEC_JSON"] = json.dumps(state["file_specs"], ensure_ascii=False)
    if state.get("success_checks"):
        env["SUCCESS_CHECKS_JSON"] = json.dumps(state["success_checks"], ensure_ascii=False)
    if state.get("request_timeout_sec"):
        env["TIMEOUT"] = f"{int(state['request_timeout_sec'])}s"
    return env


def _extract_failure_detail(res: K6RunResult) -> str:
    """Format concise error rate, HTTP codes, and abortOnFail marker for logs/reports."""
    m = res.metrics
    err_rate = m.error_rate if m else 1.0
    raw_codes = res.failed_http_codes or [int(c) for c in re.findall(r"\[STATUS CODE\]\s+(\d+)", res.console_tail or "")]
    codes = [str(c) for c in sorted(set(raw_codes))]
    parts = [f"{err_rate * 100:.2f}% error"]
    if codes:
        parts.append(f"HTTP {', '.join(codes)}")
    if res.aborted_early:
        parts.append("abortOnFail")
    return " (" + " | ".join(parts) + ")"


def _history_entry(
    phase: str,
    result: K6RunResult,
    title: str = "",
    started_at: str = "",
    ended_at: str = "",
    extra: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    m = result.metrics
    entry: Dict[str, Any] = {
        "phase": phase,
        "test_id": result.test_id,
        "title": title or phase,
        "started_at": result.started_at or started_at,
        "ended_at": result.ended_at or ended_at,
        "exit_code": result.exit_code,
        "aborted_early": result.aborted_early,
        "summary_path": str(result.summary_path),
        "csv_path": str(result.csv_path) if result.csv_path else None,
        "console_tail": result.console_tail,
        "failed_http_codes": list(result.failed_http_codes),
        "failure_timeline": list(result.failure_timeline),
        "metrics": asdict(m) if m else None,
    }
    if extra:
        entry.update(extra)
    return entry


def _compute_grafana_window(history: List[Dict[str, Any]], pad_minutes: int = 1) -> str:
    """Compute recommended Grafana inspection window (earliest start - 1m to latest end + 1m)."""
    starts: List[datetime] = []
    ends: List[datetime] = []
    for h in history:
        for raw, bucket in ((h.get("started_at"), starts), (h.get("ended_at"), ends)):
            if not raw:
                continue
            for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M"):
                try:
                    bucket.append(datetime.strptime(str(raw).strip(), fmt))
                    break
                except ValueError:
                    continue
    if starts and ends:
        t0 = min(starts) - timedelta(minutes=pad_minutes)
        t1 = max(ends) + timedelta(minutes=pad_minutes)
        return f"{t0.strftime('%Y-%m-%d %H:%M:%S')} تا {t1.strftime('%Y-%m-%d %H:%M:%S')}"
    raw_s = next((str(h.get("started_at")) for h in history if h.get("started_at")), "")
    raw_e = next((str(h.get("ended_at")) for h in reversed(history) if h.get("ended_at")), "")
    return f"{raw_s} تا {raw_e}".strip(" تا") if (raw_s or raw_e) else ""


def _summarize_failures(history: List[Dict[str, Any]], limit: int = 8) -> str:
    """Summarize failed HTTP events across history for Phase 6 Grafana correlation."""
    lines: List[str] = []
    for h in history:
        for ev in h.get("failure_timeline") or []:
            lines.append(
                f"{ev.get('time', '-')} | file={ev.get('file', '-')} | HTTP {ev.get('status_code', '-')} | dur={ev.get('duration_ms', '-')}ms"
            )
            if len(lines) >= limit:
                return "\n".join(lines)
    return "\n".join(lines)


def build_stress_test_graph(
    checkpointer: Any = None,
    runner_fn: Optional[RunnerFn] = None,
    probe_fn: Optional[ConnectivityProbeFn] = None,
    local_probe_fn: Optional[ConnectivityProbeFn] = None,
    discovery_fn: Optional[DiscoveryFn] = None,
):
    """Build and compile the 8-stage adaptive LangGraph stress testing workflow."""
    load_dotenv()
    exec_fn: RunnerFn = runner_fn or (
        lambda mode, run_id, test_id, script_path, env_vars, results_dir, collect_csv: execute_k6_test(
            mode=mode,
            run_id=run_id,
            test_id=test_id,
            script_path=script_path,
            env_vars=env_vars,
            local_results_dir=results_dir,
            collect_csv=collect_csv,
        )
    )
    discover_probe = discovery_fn or _default_discovery_probe
    vm_subgraph = build_vm_connectivity_subgraph(probe_fn=probe_fn, local_probe_fn=local_probe_fn)

    def _run_root(state: StressTestState) -> Path:
        return resolve_run_root(
            PROJECT_ROOT,
            int(state.get("issue_iid") or 0),
            str(state.get("run_id") or "manual_run"),
        )

    def _results_dir(state: StressTestState) -> Path:
        return _run_root(state) / "results"

    def _log(state: StressTestState, stage: str, msg: str) -> None:
        append_run_log(_run_root(state), stage, msg)

    def _run_stage(
        state: StressTestState,
        test_id: str,
        env: Dict[str, str],
        collect_csv: bool = False,
    ) -> tuple[K6RunResult, str, str]:
        _log(state, test_id, f"Starting k6 ({state.get('execution_mode', 'vm')} | scenario={env.get('SCENARIO_TYPE')})")
        t_start = datetime.now().astimezone().strftime("%Y-%m-%d %H:%M:%S")
        stream_cb = lambda line: _log(state, test_id, line)
        if runner_fn is None:
            res = execute_k6_test(
                mode=state.get("execution_mode", "vm"),
                run_id=state.get("run_id", "run"),
                test_id=test_id,
                script_path=TEMPLATE_PATH,
                env_vars=env,
                local_results_dir=_results_dir(state),
                collect_csv=collect_csv,
                log_callback=stream_cb,
            )
        else:
            params = inspect.signature(runner_fn).parameters
            if "log_callback" in params or len(params) >= 8:
                res = exec_fn(  # type: ignore[call-arg]
                    state.get("execution_mode", "vm"),
                    state.get("run_id", "run"),
                    test_id,
                    TEMPLATE_PATH,
                    env,
                    _results_dir(state),
                    collect_csv,
                    log_callback=stream_cb,
                )
            else:
                res = exec_fn(
                    state.get("execution_mode", "vm"),
                    state.get("run_id", "run"),
                    test_id,
                    TEMPLATE_PATH,
                    env,
                    _results_dir(state),
                    collect_csv,
                )
        t_end = datetime.now().astimezone().strftime("%Y-%m-%d %H:%M:%S")
        m = res.metrics
        if m:
            _log(
                state,
                test_id,
                f"Finished exit={res.exit_code} aborted={res.aborted_early} reqs={m.total_requests} err={m.error_rate*100:.2f}% rpm={m.rpm:.2f} p95={m.p95_ms:.1f}ms",
            )
        else:
            _log(state, test_id, f"Finished exit={res.exit_code} with NO metrics JSON.")
        return res, t_start, t_end

    def phase0_parse_curl_node(state: StressTestState) -> Dict[str, Any]:
        parsed = parse_curl(state["curl_command"])
        has_free_text = bool(str(state.get("extra_context") or "").strip())
        raw_notes = str(state.get("extra_context") or state.get("infra_notes") or "").strip()
        use_llm = bool(state.get("parse_extra_context_with_llm", has_free_text and state.get("cool_down_sec", 45.0) > 0))
        extracted = extract_extra_context(raw_notes, use_llm=use_llm) if raw_notes else ExtraContextExtraction()

        updates: Dict[str, Any] = {
            "status": "RUNNING",
            "target_url": parsed.url,
            "target_host": parsed.host,
            "target_port": parsed.port,
            "http_method": parsed.method,
            "headers": parsed.headers,
            "form_fields": parsed.form_fields,
            "file_fields": parsed.file_fields,
            "json_body": parsed.json_body or "",
            "resolve_ip": state.get("resolve_ip") or os.getenv("TARGET_RESOLVE_IP", "").strip(),
            "phase4_attempts": 0,
            "phase5_executed": False,
        }
        if raw_notes:
            updates["infra_notes"] = extracted.analysis_summary or raw_notes
            for k, val in extracted.to_overrides_dict().items():
                if k in {"issue_iid", "project_id", "remote_media_dir", "local_media_dir", "previous_note_url", "resolve_ip"} and state.get(k):
                    continue
                if k in {"previous_rpm", "active_workers", "request_timeout_sec"} and state.get(k) is not None:
                    continue
                updates[k] = val
            _log(
                {**state, **updates},
                "phase0_extra_context",
                f"Extracted from free-text notes: workers={updates.get('active_workers', state.get('active_workers'))}, "
                f"skip_grafana={updates.get('skip_grafana', state.get('skip_grafana'))}, "
                f"timeout={updates.get('request_timeout_sec', state.get('request_timeout_sec'))}, "
                f"rpm={updates.get('target_rpm', state.get('target_rpm'))}",
            )

        _log(
            {**state, **updates},
            "phase0_parse_curl",
            f"Parsed {parsed.method} {parsed.host}:{parsed.port} file_fields={list(parsed.file_fields.keys())}",
        )
        return updates

    def phase0_contract_probe_node(state: StressTestState) -> Dict[str, Any]:
        if state.get("status") == "BLOCKED":
            return {}

        file_fields = state.get("file_fields") or {}
        data_dir = state.get("data_dir", "")
        file_specs = list(state.get("file_specs") or [])

        if file_fields and not file_specs:
            primary_field = next(iter(file_fields.keys()))
            if state.get("execution_mode", "vm") == "vm":
                _log(state, "phase0_contract_probe", "Checking/syncing media cache on Test Runner VM...")
                remote_src = state.get("remote_media_dir", "")
                local_paths = [Path(p) for p in (state.get("local_media_files") or [])]
                abs_dir, cached_names = ensure_vm_media_cache(
                    state.get("service_name", "service"),
                    remote_source_dir=remote_src or None,
                    local_files=local_paths or None,
                )
                data_dir = abs_dir
                for fname in cached_names:
                    mime, _ = mimetypes.guess_type(fname)
                    file_specs.append({primary_field: {"path": fname, "name": fname, "mime": mime or "video/mp4"}})
            else:
                local_dir = str(state.get("local_media_dir") or "").strip()
                if local_dir and Path(local_dir).is_dir():
                    abs_local_dir = str(Path(local_dir).resolve())
                    local_entries = sorted(
                        p.name for p in Path(local_dir).iterdir() if p.is_file() and not p.name.startswith(".")
                    )
                    if local_entries:
                        data_dir = abs_local_dir
                        for fname in local_entries:
                            mime, _ = mimetypes.guess_type(fname)
                            file_specs.append(
                                {primary_field: {"path": fname, "name": fname, "mime": mime or "video/mp4"}}
                            )
                if not file_specs:
                    for raw_path in state.get("local_media_files") or [file_fields[primary_field]]:
                        p = Path(raw_path)
                        mime, _ = mimetypes.guess_type(p.name)
                        file_specs.append({primary_field: {"path": str(p), "name": p.name, "mime": mime or "video/mp4"}})

        probe_state = dict(state)
        probe_state["data_dir"] = data_dir
        probe_state["file_specs"] = file_specs

        max_retries = max(1, int(state.get("discovery_max_retries", 3)))
        retry_delay = float(state.get("discovery_retry_delay_sec", 2.0))
        if state.get("cool_down_sec", 45.0) == 0:
            retry_delay = 0.0

        http_code, body, err = 0, None, ""
        for attempt in range(1, max_retries + 1):
            _log(state, "phase0_contract_probe", f"Probe attempt {attempt}/{max_retries} -> {probe_state.get('target_url')}")
            http_code, body, err = discover_probe(probe_state)  # type: ignore[arg-type]
            _log(
                state,
                "phase0_contract_probe",
                f"Attempt {attempt}/{max_retries} result: HTTP {http_code} ({err or 'ok'})",
            )
            if http_code != 0 and http_code < 500:
                break
            if attempt < max_retries and retry_delay > 0:
                time.sleep(retry_delay)

        if http_code == 0 or http_code >= 500:
            body_detail = json.dumps(body, ensure_ascii=False) if isinstance(body, (dict, list)) else str(body or "")
            detail = " | ".join(part for part in (err, mask_sensitive_text(body_detail)[:600]) if part)
            _log(state, "phase0_contract_probe", f"BLOCKED after {max_retries} attempts: HTTP {http_code} | {detail}")
            return {
                "data_dir": data_dir,
                "file_specs": file_specs,
                "status": "BLOCKED",
                "error_message": f"Discovery probe failed after {max_retries} attempts (HTTP {http_code}): {detail}".strip(),
            }

        checks = state.get("success_checks") or infer_success_checks(http_code, body)
        expected = state.get("expected_status") or (str(http_code) if http_code in {200, 201} else "200")
        _log(state, "phase0_contract_probe", f"Discovery succeeded HTTP {http_code} checks={len(checks)} data_dir={bool(data_dir)} files={len(file_specs)}")
        return {
            "data_dir": data_dir,
            "file_specs": file_specs,
            "expected_status": expected,
            "success_checks": checks,
        }

    def phase1_sanity_node(state: StressTestState) -> Dict[str, Any]:
        env = _build_base_env(state)
        env.update({"SCENARIO_TYPE": "per_vu_iterations", "VUS": "1", "ITERATIONS": "1", "ABORT_ON_FAIL": "false"})
        res, t_start, t_end = _run_stage(state, "p1_sanity_1x1", env, collect_csv=False)
        m = res.metrics
        passed = bool(m and m.total_requests >= 1 and m.error_rate == 0.0 and m.checks_failed == 0)
        updates: Dict[str, Any] = {
            "history": [_history_entry("phase1_sanity_1x1", res, "تست سلامت (1×1)", t_start, t_end)]
        }
        if not passed:
            detail = _extract_failure_detail(res)
            _log(state, "phase1_sanity_1x1", f"BLOCKED{detail}")
            updates["status"] = "BLOCKED"
            updates["error_message"] = f"Phase 1 (1x1) sanity test failed{detail}."
        return updates

    def phase2_light_concurrency_node(state: StressTestState) -> Dict[str, Any]:
        env = _build_base_env(state)
        env.update({"SCENARIO_TYPE": "per_vu_iterations", "VUS": "5", "ITERATIONS": "5", "ABORT_ON_FAIL": "false"})
        res, t_start, t_end = _run_stage(state, "p2_light_5x5", env, collect_csv=False)
        m = res.metrics
        passed = bool(m and m.total_requests >= 25 and m.error_rate == 0.0 and m.checks_failed == 0)
        updates: Dict[str, Any] = {
            "history": [_history_entry("phase2_light_5x5", res, "تست همزمانی سبک (۵ کاربر، هرکدام ۵ تکرار)", t_start, t_end)]
        }
        if not passed:
            detail = _extract_failure_detail(res)
            _log(state, "phase2_light_5x5", f"BLOCKED{detail}")
            updates["status"] = "BLOCKED"
            updates["error_message"] = f"Phase 2 (5 VUs × 5 iterations) light concurrency failed{detail}."
        return updates

    def phase3_smoke_node(state: StressTestState) -> Dict[str, Any]:
        _maybe_approve_step(state, "phase3_smoke_3_5", {"vus": 3, "duration": "5m"})
        env = _build_base_env(state)
        env.update({"SCENARIO_TYPE": "constant_vus", "VUS": "3", "DURATION": "5m"})
        res, t_start, t_end = _run_stage(state, "p3_smoke_3vus_5m", env, collect_csv=False)
        _cool_down(state)
        m = res.metrics
        sla = float(state.get("sla_p95_ms", 3000.0))
        max_err = float(state.get("max_error_rate", 0.01))
        p95 = m.p95_ms if m else 999999.0
        err = m.error_rate if m else 1.0
        path: Literal["A", "B"] = "B" if (p95 <= sla and err < max_err) else "A"
        _log(state, "phase3_smoke_3_5", f"Decision smoke_path={path} (p95={p95:.1f}ms, sla={sla:.1f}ms, err={err*100:.2f}%, max_err={max_err*100:.2f}%)")
        updates: Dict[str, Any] = {
            "smoke_p95_ms": p95,
            "smoke_error_rate": err,
            "smoke_path": path,
            "history": [
                _history_entry(
                    "phase3_smoke_3_5",
                    res,
                    "اسموک پایه — 3 VUs × 5m (constant-vus)",
                    t_start,
                    t_end,
                    {"smoke_path": path},
                )
            ],
        }
        if not m or m.total_requests == 0 or err >= max_err or res.aborted_early:
            detail = _extract_failure_detail(res)
            _log(state, "phase3_smoke_3_5", f"BLOCKED{detail} -> routing to Grafana root-cause analysis")
            updates["status"] = "BLOCKED"
            updates["error_message"] = f"Phase 3 (3 VUs × 5m) smoke test stopped/failed{detail}."
        return updates

    def phase3_ramping_node(state: StressTestState) -> Dict[str, Any]:
        stages = state.get("ramping_stages") or _default_stages()
        _maybe_approve_step(state, "phase3_ramping_vus", {"stages": stages})
        env = _build_base_env(state)
        env.update({"SCENARIO_TYPE": "ramping", "STAGES_JSON": json.dumps(stages)})
        res, t_start, t_end = _run_stage(state, "p3_ramping_vus", env, collect_csv=True)
        _cool_down(state)

        sla = float(state.get("sla_p95_ms", 3000.0))
        max_err = float(state.get("max_error_rate", 0.01))
        stepped: Optional[SteppedAnalysisResult] = None
        if res.csv_path and res.csv_path.exists():
            stepped = slice_ramping_csv(res.csv_path, stages=stages, sla_p95_ms=sla, max_error_rate=max_err)

        max_rpm = stepped.max_observed_rpm if stepped else (res.metrics.rpm if res.metrics else 0.0)
        cand_rpm = stepped.candidate_rpm if (stepped and stepped.candidate_rpm) else round(max_rpm * 0.85, 2)
        if cand_rpm <= 0 and res.metrics:
            cand_rpm = round(res.metrics.rpm * 0.85, 2)
        completed_all = stepped.completed_all_stages if stepped else (not res.aborted_early)
        _log(
            state,
            "phase3_ramping_vus",
            f"Stepped slice max_rpm={max_rpm:.2f} candidate_rpm={cand_rpm:.2f} completed_all={completed_all} steps={len(stepped.steps) if stepped else 0}",
        )

        updates: Dict[str, Any] = {
            "stepped_result": asdict(stepped) if stepped else {},
            "candidate_rpm": float(cand_rpm),
            "max_observed_rpm": float(max_rpm),
            "ramping_completed_all": completed_all,
            "history": [
                _history_entry(
                    "phase3_ramping_vus",
                    res,
                    "تست پله‌ای افزایشی کاربران (ramping-vus)",
                    t_start,
                    t_end,
                    {"candidate_rpm": cand_rpm},
                )
            ],
        }
        m = res.metrics
        err_r = m.error_rate if m else 1.0
        if not m or m.total_requests == 0 or err_r >= max_err or res.aborted_early:
            detail = _extract_failure_detail(res)
            _log(state, "phase3_ramping_vus", f"BLOCKED{detail} -> routing to Grafana root-cause analysis")
            updates["status"] = "BLOCKED"
            updates["error_message"] = f"Phase 3 ramping test aborted/failed{detail}."
        return updates

    def phase3_confirm_5_5_node(state: StressTestState) -> Dict[str, Any]:
        _maybe_approve_step(state, "phase3_confirm_5_5", {"vus": 5, "duration": "5m"})
        env = _build_base_env(state)
        env.update({"SCENARIO_TYPE": "constant_vus", "VUS": "5", "DURATION": "5m"})
        res, t_start, t_end = _run_stage(state, "p3_confirm_5vus_5m", env, collect_csv=False)
        _cool_down(state)
        m = res.metrics
        sla = float(state.get("sla_p95_ms", 3000.0))
        max_err = float(state.get("max_error_rate", 0.01))
        err_r = m.error_rate if m else 1.0
        passed = bool(m and m.total_requests > 0 and err_r < max_err and m.p95_ms <= sla and not res.aborted_early)
        updates: Dict[str, Any] = {
            "confirm_5_5_passed": passed,
            "history": [_history_entry("phase3_confirm_5_5", res, "تایید همزمانی متوسط (5 VUs × 5m)", t_start, t_end)],
        }
        if not m or m.total_requests == 0 or err_r >= max_err or res.aborted_early:
            detail = _extract_failure_detail(res)
            _log(state, "phase3_confirm_5_5", f"BLOCKED{detail} -> routing to Grafana root-cause analysis")
            updates["status"] = "BLOCKED"
            updates["error_message"] = f"Phase 3 (5 VUs × 5m) confirmation test aborted/failed{detail}."
        return updates

    def phase3_confirm_10_10_node(state: StressTestState) -> Dict[str, Any]:
        _maybe_approve_step(state, "phase3_confirm_10_10", {"vus": 10, "duration": "10m"})
        env = _build_base_env(state)
        env.update({"SCENARIO_TYPE": "constant_vus", "VUS": "10", "DURATION": "10m"})
        res, t_start, t_end = _run_stage(state, "p3_confirm_10vus_10m", env, collect_csv=False)
        _cool_down(state)
        m = res.metrics
        max_err = float(state.get("max_error_rate", 0.01))
        err_r = m.error_rate if m else 1.0
        updates: Dict[str, Any] = {
            "history": [_history_entry("phase3_confirm_10_10", res, "تایید همزمانی بالا (10 VUs × 10m)", t_start, t_end)]
        }
        if not m or m.total_requests == 0 or err_r >= max_err or res.aborted_early:
            detail = _extract_failure_detail(res)
            _log(state, "phase3_confirm_10_10", f"BLOCKED{detail} -> routing to Grafana root-cause analysis")
            updates["status"] = "BLOCKED"
            updates["error_message"] = f"Phase 3 (10 VUs × 10m) confirmation test aborted/failed{detail}."
        return updates

    def phase4_sustained_node(state: StressTestState) -> Dict[str, Any]:
        attempt = int(state.get("phase4_attempts", 0)) + 1
        rate_rpm = max(1, round(float(state.get("candidate_rpm", 30.0))))
        max_vus = max(20, min(250, rate_rpm))
        pre_vus = max(5, min(50, max_vus // 3))

        _maybe_approve_step(state, f"phase4_sustained_attempt_{attempt}", {"rate_rpm": rate_rpm, "duration": "10m"})
        env = _build_base_env(state)
        env.update(
            {
                "SCENARIO_TYPE": "arrival_rate",
                "RATE": str(rate_rpm),
                "TIME_UNIT": "1m",
                "DURATION": "10m",
                "PRE_ALLOCATED_VUS": str(pre_vus),
                "MAX_VUS": str(max_vus),
            }
        )
        res, t_start, t_end = _run_stage(state, f"p4_sustained_{rate_rpm}rpm_a{attempt}", env, collect_csv=True)
        _cool_down(state)

        m = res.metrics
        sla = float(state.get("sla_p95_ms", 3000.0))
        max_err = float(state.get("max_error_rate", 0.01))
        max_slope = float(state.get("max_latency_slope_ratio", 0.25))
        slope_ok = True
        slope_info: Dict[str, Any] = {}
        if res.csv_path and res.csv_path.exists():
            slope = analyze_sustained_slope(res.csv_path, max_growth_ratio=max_slope)
            slope_ok = slope.is_stable
            slope_info = asdict(slope)

        passed = bool(
            m
            and m.error_rate < max_err
            and m.p95_ms <= sla
            and m.dropped_iterations == 0
            and slope_ok
        )

        next_cand = rate_rpm if passed else round(rate_rpm * 0.90, 2)
        _log(
            state,
            f"phase4_sustained_a{attempt}",
            f"Evaluated passed={passed} slope={slope_info} next_candidate_rpm={next_cand}",
        )
        return {
            "phase4_attempts": attempt,
            "sustained_passed": passed,
            "candidate_rpm": float(next_cand),
            "sustained_summary": asdict(m) if m else {},
            "history": [
                _history_entry(
                    f"phase4_sustained_a{attempt}",
                    res,
                    f"تست پایداری نرخ ثابت ({rate_rpm} RPM × 10m)",
                    t_start,
                    t_end,
                    {"slope": slope_info, "passed": passed},
                )
            ],
        }

    def phase5_natural_traffic_node(state: StressTestState) -> Dict[str, Any]:
        sustained_rpm = float((state.get("sustained_summary") or {}).get("rpm") or state.get("candidate_rpm", 200.0))
        half_rpm = max(10, round(sustained_rpm * 0.5))
        peak_rpm = max(20, round(sustained_rpm))
        stages = [
            {"duration": "2m", "target": peak_rpm},
            {"duration": "5m", "target": peak_rpm},
            {"duration": "2m", "target": half_rpm},
        ]
        _maybe_approve_step(state, "phase5_ramping_arrival_rate", {"stages": stages})

        env = _build_base_env(state)
        env.update(
            {
                "SCENARIO_TYPE": "ramping_arrival_rate",
                "START_RATE": str(half_rpm),
                "STAGES_JSON": json.dumps(stages),
                "TIME_UNIT": "1m",
                "PRE_ALLOCATED_VUS": str(max(10, min(50, peak_rpm // 4))),
                "MAX_VUS": str(max(30, min(250, peak_rpm))),
            }
        )
        res, t_start, t_end = _run_stage(state, "p5_natural_traffic", env, collect_csv=False)
        m = res.metrics
        max_err = float(state.get("max_error_rate", 0.01))
        err_r = m.error_rate if m else 1.0
        updates: Dict[str, Any] = {
            "phase5_executed": True,
            "history": [
                _history_entry("phase5_ramping_arrival_rate", res, "شبیه‌سازی ترافیک طبیعی (ramping-arrival-rate)", t_start, t_end)
            ],
        }
        if not m or m.total_requests == 0 or err_r >= max_err or res.aborted_early:
            detail = _extract_failure_detail(res)
            _log(state, "phase5_ramping_arrival_rate", f"BLOCKED{detail} -> routing to Grafana root-cause analysis")
            updates["status"] = "BLOCKED"
            updates["error_message"] = f"Phase 5 natural traffic simulation aborted/failed{detail}."
        return updates

    def phase6_grafana_node(state: StressTestState) -> Dict[str, Any]:
        history = state.get("history") or []
        grafana_window = state.get("grafana_window") or _compute_grafana_window(history)
        failure_summary = _summarize_failures(history)
        provider = _get_grafana_provider()

        if state.get("skip_grafana"):
            return {
                "grafana_window": grafana_window,
                "grafana_notes": "تحلیل گرافانا طبق تنظیم آزمون غیرفعال شده است؛ ارزیابی صرفاً بر اساس داده‌های k6 انجام گردید.",
                "grafana_resource_brief": "پایش گرافانا در این آزمون غیرفعال بود و تحلیل صرفاً مبتنی بر سنجه‌های کلاینت k6 است.",
                "grafana_complete": True,
            }
        if state.get("grafana_complete"):
            return {"grafana_window": grafana_window}

        notes = state.get("grafana_notes", "").strip()
        resource_brief = state.get("grafana_resource_brief", "").strip()
        img_paths = list(state.get("grafana_image_paths") or [])
        by_test_paths: Dict[str, List[str]] = {
            k: list(v) for k, v in (state.get("grafana_images_by_test") or {}).items() if v
        }
        links = list(state.get("grafana_image_links") or [])
        links_by_test: Dict[str, List[List[str]]] = {
            k: list(v) for k, v in (state.get("grafana_image_links_by_test") or {}).items() if v
        }

        if not notes and not img_paths and not by_test_paths:
            api_metrics = provider.fetch_metrics(state.get("service_name", ""), grafana_window)
            if api_metrics:
                notes = str(api_metrics.get("notes") or "")
                resource_brief = str(api_metrics.get("resource_brief") or resource_brief)
                complete = True
            else:
                provided = interrupt(
                    {
                        "phase": "phase6_grafana_validation",
                        "question": "Provide Grafana screenshot paths (or grafana_images_by_test) and/or resource observations, or skip_grafana=True.",
                        "history_count": len(history),
                        "test_status": state.get("status", "RUNNING"),
                        "error_message": state.get("error_message", ""),
                        "grafana_window": grafana_window,
                        "failure_summary": failure_summary,
                        "provider_mode": provider.mode,
                    }
                )
                if isinstance(provided, dict):
                    if provided.get("skip_grafana"):
                        return {
                            "grafana_window": grafana_window,
                            "skip_grafana": True,
                            "grafana_notes": "تحلیل گرافانا طبق درخواست کاربر رد شد؛ گزارش صرفاً بر اساس داده‌های k6 تدوین گردید.",
                            "grafana_resource_brief": "پایش گرافانا بنا به درخواست کاربر غیرفعال شد (تحلیل صرفاً بر پایه داده‌های k6).",
                            "grafana_complete": True,
                        }
                    notes = str(provided.get("grafana_notes", "")).strip()
                    resource_brief = str(provided.get("grafana_resource_brief", "")).strip() or resource_brief
                    img_paths = list(provided.get("grafana_image_paths") or [])
                    by_test_paths = {
                        k: list(v) for k, v in (provided.get("grafana_images_by_test") or {}).items() if v
                    }
                    links = list(provided.get("grafana_image_links") or [])
                    links_by_test = {
                        k: list(v) for k, v in (provided.get("grafana_image_links_by_test") or {}).items() if v
                    }
                    complete = bool(provided.get("grafana_complete", bool(notes or img_paths or by_test_paths)))
                else:
                    notes = str(provided or "").strip()
                    complete = bool(notes)
        else:
            complete = True

        # Ensure flat + grouped lists stay synchronized
        if by_test_paths and not img_paths:
            for p_list in by_test_paths.values():
                for p in p_list:
                    if p not in img_paths:
                        img_paths.append(p)
        elif img_paths and not by_test_paths:
            for p in img_paths:
                bucket = _classify_grafana_bucket(p)
                by_test_paths.setdefault(bucket, []).append(p)

        # Optional upload of per-test screenshots to GitLab project uploads
        upload_warning = ""
        if state.get("upload_grafana_to_gitlab") and state.get("project_id") and (by_test_paths or img_paths):
            _log(state, "phase6_grafana", f"Uploading {len(img_paths)} Grafana screenshot(s) to GitLab...")
            try:
                client = GitLabClient()
                uploaded_cache: Dict[str, List[str]] = {}
                target_map = by_test_paths or {"general": img_paths}
                for bucket, paths in target_map.items():
                    bucket_links: List[List[str]] = []
                    for idx_img, p_str in enumerate(paths, start=1):
                        p = Path(p_str)
                        if not p.exists():
                            continue
                        if p_str not in uploaded_cache:
                            up = client.upload_file(state["project_id"], p)
                            alt = f"نمودار گرافانا {bucket} ({idx_img})"
                            uploaded_cache[p_str] = [alt, str(up.get("url", ""))]
                        pair = uploaded_cache[p_str]
                        if pair[1]:
                            bucket_links.append(pair)
                            if pair not in links:
                                links.append(pair)
                    if bucket_links:
                        links_by_test[bucket] = bucket_links
                _log(state, "phase6_grafana", f"GitLab upload finished ({len(links)} link(s) attached).")
            except Exception as exc:
                upload_warning = f"(خطا در آپلود تصاویر گرافانا به گیت‌لب: {exc})"
                _log(state, "phase6_grafana", f"GitLab upload failed (Vision will still proceed): {exc}")

        # Optional Vision analysis if screenshots provided and configured model supports vision
        if img_paths and supports_vision(role="analyst") and not notes:
            _log(state, "phase6_grafana", f"Running Vision root-cause analysis on {len(img_paths)} image(s)...")
            try:
                notes, structured_brief = analyze_grafana_screenshots(
                    img_paths=img_paths,
                    grafana_window=grafana_window,
                    failure_summary=failure_summary,
                    active_workers=state.get("active_workers"),
                    infra_notes=str(state.get("infra_notes") or ""),
                    llm_client=get_llm(role="analyst"),
                )
                if structured_brief and not resource_brief:
                    resource_brief = structured_brief
                _log(state, "phase6_grafana", f"Vision analysis succeeded ({len(img_paths)} images)")
            except Exception as exc:
                notes = f"تحلیل خودکار تصویر ناموفق بود ({exc})؛ نیازمند بررسی دستی."
                _log(state, "phase6_grafana", f"Vision analysis FAILED: {exc}")

        clean_notes = notes or ("تصاویر گرافانا دریافت و ثبت شدند." if img_paths else "پایش گرافانا در انتظار دریافت داده است.")
        if upload_warning:
            _log(state, "phase6_grafana", upload_warning)
        brief_default = next((ln.strip() for ln in clean_notes.splitlines() if ln.strip()), clean_notes)
        if len(brief_default) > 360:
            brief_default = brief_default[:357].rsplit(" ", 1)[0] + "..."
        return {
            "grafana_window": grafana_window,
            "grafana_notes": clean_notes,
            "grafana_resource_brief": resource_brief or brief_default,
            "grafana_image_paths": img_paths,
            "grafana_images_by_test": by_test_paths,
            "grafana_image_links": links,
            "grafana_image_links_by_test": links_by_test,
            "grafana_complete": complete,
        }

    def phase7_report_node(state: StressTestState) -> Dict[str, Any]:
        history = list(state.get("history") or [])

        def _hydrate_metrics(entry: Dict[str, Any]) -> Optional[K6SummaryMetrics]:
            sum_path_str = entry.get("summary_path")
            m_dict = entry.get("metrics") or {}
            # Re-parse raw summary.json if present on disk and full sending/waiting percentiles weren't stored
            if sum_path_str and Path(sum_path_str).exists():
                if not m_dict or (
                    float(m_dict.get("sending_max_ms", 0.0)) == 0.0
                    and float(m_dict.get("waiting_max_ms", 0.0)) == 0.0
                ):
                    try:
                        return parse_summary_json(Path(sum_path_str))
                    except Exception:
                        pass
            if m_dict:
                return K6SummaryMetrics(**m_dict)
            return None

        def _hydrate_console(entry: Dict[str, Any]) -> str:
            raw_tail = str(entry.get("console_tail") or "").strip()
            if raw_tail:
                return raw_tail
            sum_path_str = entry.get("summary_path")
            if sum_path_str and Path(sum_path_str).exists():
                try:
                    return format_k6_terminal_from_summary(Path(sum_path_str), scenario_label=entry.get("phase", ""))
                except Exception:
                    return ""
            return ""

        stepped_dict = state.get("stepped_result") or {}
        stepped_obj: Optional[SteppedAnalysisResult] = None
        if stepped_dict.get("steps"):
            from src.tools.k6_analyzer import StepMetric
            stepped_obj = SteppedAnalysisResult(
                steps=[StepMetric(**s) for s in stepped_dict["steps"]],
                candidate_rpm=stepped_dict.get("candidate_rpm"),
                candidate_vus=stepped_dict.get("candidate_vus"),
                max_observed_rpm=stepped_dict.get("max_observed_rpm", 0.0),
                plateau_step_index=stepped_dict.get("plateau_step_index"),
                breakpoint_step_index=stepped_dict.get("breakpoint_step_index"),
                completed_all_stages=stepped_dict.get("completed_all_stages", False),
            )

        links_by_test = state.get("grafana_image_links_by_test") or {}
        flat_links = [tuple(pair) for pair in (state.get("grafana_image_links") or []) if len(pair) == 2]
        if not flat_links and (state.get("grafana_image_paths") or []):
            flat_links = [
                (f"نمودار گرافانا ({idx_img})", f"grafana/{Path(p_str).name}")
                for idx_img, p_str in enumerate(state.get("grafana_image_paths") or [], start=1)
                if Path(p_str).exists()
            ]

        precheck_phases = {"phase1_sanity_1x1", "phase2_light_5x5"}
        precheck_runs: List[TestRunReportItem] = []
        test_runs: List[TestRunReportItem] = []

        for entry in history:
            phase = str(entry.get("phase") or "")
            test_id = str(entry.get("test_id") or phase)
            m_obj = _hydrate_metrics(entry)
            if not m_obj:
                continue

            if phase in precheck_phases:
                precheck_runs.append(
                    TestRunReportItem(
                        phase=phase,
                        test_id=test_id,
                        title=str(entry.get("title") or phase),
                        started_at=str(entry.get("started_at") or ""),
                        ended_at=str(entry.get("ended_at") or ""),
                        metrics=m_obj,
                        console_tail=_hydrate_console(entry),
                        grafana_image_links=[tuple(pair) for pair in (links_by_test.get(test_id) or links_by_test.get(phase) or []) if len(pair) == 2],
                        failure_timeline=list(entry.get("failure_timeline") or []),
                    )
                )
                continue

            bucket = _match_phase_bucket(phase)
            matched_links_raw = (
                links_by_test.get(test_id)
                or links_by_test.get(phase)
                or links_by_test.get(bucket)
                or []
            )
            matched_links = [tuple(pair) for pair in matched_links_raw if len(pair) == 2]
            extra_note = ""
            slope_info = entry.get("slope") or {}
            if slope_info:
                extra_note = (
                    f"تغییر شیب ۱۰ دقیقه‌ای `p95`: `{slope_info.get('early_p95_ms', 0)/1000.0:.2f}s` -> "
                    f"`{slope_info.get('late_p95_ms', 0)/1000.0:.2f}s` (`{slope_info.get('growth_ratio', 0)*100:+.2f}%`)"
                )

            test_runs.append(
                TestRunReportItem(
                    phase=phase,
                    test_id=test_id,
                    title=str(entry.get("title") or phase),
                    started_at=str(entry.get("started_at") or ""),
                    ended_at=str(entry.get("ended_at") or ""),
                    metrics=m_obj,
                    console_tail=_hydrate_console(entry),
                    stepped=stepped_obj if phase == "phase3_ramping_vus" else None,
                    grafana_image_links=matched_links,
                    extra_note=extra_note,
                    failure_timeline=list(entry.get("failure_timeline") or []),
                )
            )

        # If blocked during precheck before any main test ran, include precheck details cleanly
        if not test_runs and precheck_runs:
            test_runs = precheck_runs
            precheck_runs = []

        sustained_entry = next((t for t in reversed(test_runs) if "phase4" in t.phase), None)
        if sustained_entry and sustained_entry.metrics:
            summary_metrics = sustained_entry.metrics
        else:
            sustained_dict = state.get("sustained_summary") or {}
            if not sustained_dict and test_runs and test_runs[-1].metrics:
                summary_metrics = test_runs[-1].metrics
            elif sustained_dict:
                summary_metrics = K6SummaryMetrics(**sustained_dict)
            else:
                summary_metrics = K6SummaryMetrics(
                    total_requests=0, failed_requests=0, error_rate=1.0, rps=0.0, rpm=0.0,
                    avg_ms=0.0, med_ms=0.0, min_ms=0.0, max_ms=0.0, p90_ms=0.0, p95_ms=0.0,
                )

        parsed = parse_curl(state["curl_command"])
        curl_masked = build_curl_command(parsed, mask_secrets=True)

        report_md = build_final_stress_report(
            service_name=state.get("service_name", "AI_Service"),
            architecture_flavor=state.get("architecture_flavor", "Cando Unencrypted"),
            target_url=state.get("target_url", parsed.url),
            curl_masked=curl_masked,
            target_rpm=float(state.get("target_rpm", 200.0)),
            execution_timestamp=datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC"),
            script_name="templates/k6_parametric_template.js",
            summary_run=summary_metrics,
            stepped=stepped_obj,
            grafana_notes=state.get("grafana_notes", "تصاویر گرافانا ثبت شد."),
            grafana_resource_brief=state.get("grafana_resource_brief", ""),
            grafana_image_links=flat_links or None,
            previous_note_url=state.get("previous_note_url") or None,
            previous_rpm=state.get("previous_rpm") or None,
            test_runs=test_runs or None,
            precheck_runs=precheck_runs or None,
            sla_p95_ms=float(state.get("sla_p95_ms", 3000.0)),
            max_error_rate=float(state.get("max_error_rate", 0.01)),
            skip_grafana=bool(state.get("skip_grafana", False)),
            active_workers=state.get("active_workers"),
            infra_notes=str(state.get("infra_notes") or ""),
            status=str(state.get("status") or "COMPLETED"),
            error_message=str(state.get("error_message") or ""),
        )

        preview_path = _run_root(state) / "final_report.md"
        res = preview_and_verify_glfm(
            report_md,
            preview_path=preview_path,
            project_id=state.get("project_id"),
            verify_remote=bool(state.get("verify_gitlab_markdown", False)),
        )
        _log(
            state,
            "phase7_report",
            f"Report saved={res['preview_path']} violations={len(res['violations'])} remote_ok={res.get('remote_render_ok')}",
        )

        return {
            "final_report_md": res["sanitized_markdown"],
            "preview_path": res["preview_path"],
            "glfm_violations": res["violations"],
            "status": state.get("status") if state.get("status") in {"BLOCKED", "FAILED"} else "COMPLETED",
        }

    def _guarded_node(node_name: str, fn: Callable[[StressTestState], Dict[str, Any]]) -> Callable[[StressTestState], Dict[str, Any]]:
        """Protect graph nodes against unhandled runtime crashes while preserving GraphInterrupt."""
        def _wrapped(state: StressTestState) -> Dict[str, Any]:
            try:
                return fn(state)
            except GraphInterrupt:
                raise
            except UserCancelledError as exc:
                msg = mask_sensitive_text(str(exc))
                _log(state, node_name, f"CANCELLED: {msg}")
                return {"status": "BLOCKED", "error_message": msg}
            except Exception as exc:
                msg = mask_sensitive_text(f"{node_name} failed: {exc}")
                _log(state, node_name, f"ERROR: {msg}")
                terminal = "BLOCKED" if _has_load_history(state) else "FAILED"
                return {"status": terminal, "error_message": msg}

        return _wrapped

    # --- Routing helpers ---
    def _is_halted(state: StressTestState) -> bool:
        return state.get("status") in {"BLOCKED", "FAILED"}

    def _route_if_blocked(next_node: str):
        def _fn(state: StressTestState) -> str:
            return "blocked" if _is_halted(state) else next_node
        return _fn

    def _has_load_history(state: StressTestState) -> bool:
        for h in state.get("history") or []:
            if int((h.get("metrics") or {}).get("total_requests", 0)) > 0:
                return True
        return False

    def _route_post_load_or_blocked(next_node: str):
        def _fn(state: StressTestState) -> str:
            if _is_halted(state):
                return "phase6_grafana" if _has_load_history(state) else "blocked"
            return next_node
        return _fn

    def _route_after_smoke(state: StressTestState) -> str:
        if _is_halted(state):
            return "phase6_grafana" if _has_load_history(state) else "blocked"
        return "ramping"

    def _route_after_ramping(state: StressTestState) -> str:
        if _is_halted(state):
            return "phase6_grafana" if _has_load_history(state) else "blocked"
        if state.get("smoke_path") == "B":
            return "confirm_5_5"
        return "phase4_sustained"

    def _route_after_5_5(state: StressTestState) -> str:
        if _is_halted(state):
            return "phase6_grafana" if _has_load_history(state) else "blocked"
        if state.get("confirm_5_5_passed") and state.get("ramping_completed_all"):
            return "confirm_10_10"
        return "phase4_sustained"

    def _route_after_10_10(state: StressTestState) -> str:
        if _is_halted(state):
            return "phase6_grafana" if _has_load_history(state) else "blocked"
        return "phase4_sustained"

    def _is_chronic_sla_latency_breach(state: StressTestState) -> bool:
        """Return True when the service consistently breaches SLA p95 without errors, making Phase 4 retries futile."""
        sla = float(state.get("sla_p95_ms", 3000.0))
        max_err = float(state.get("max_error_rate", 0.01))
        summary = state.get("sustained_summary") or {}
        sustained_p95 = float(summary.get("p95_ms", 0.0))
        err_rate = float(summary.get("error_rate", 1.0))
        dropped = int(summary.get("dropped_iterations", 0))

        # Keep retrying if there were errors or dropped iterations (reducing load can still fix reliability).
        if sustained_p95 <= sla or err_rate >= max_err or dropped > 0:
            return False

        stepped = state.get("stepped_result") or {}
        steps = stepped.get("steps") or []
        if steps:
            return not any(float(s.get("p95_ms", 0.0)) <= sla for s in steps)

        breach_count = sum(
            1
            for entry in (state.get("history") or [])
            if float((entry.get("metrics") or {}).get("p95_ms", 0.0)) > sla
        )
        return breach_count >= 3

    def _route_after_phase4(state: StressTestState) -> str:
        if _is_halted(state):
            return "phase6_grafana"
        if state.get("sustained_passed"):
            gate = float(state.get("phase5_gate_rpm", 200.0))
            sustained_rpm = float((state.get("sustained_summary") or {}).get("rpm") or state.get("candidate_rpm", 0.0))
            return "phase5_natural" if sustained_rpm >= gate else "phase6_grafana"
        if _is_chronic_sla_latency_breach(state):
            return "phase6_grafana"
        max_attempts = int(state.get("max_phase4_attempts", 3))
        if int(state.get("phase4_attempts", 0)) < max_attempts:
            return "retry_phase4"
        return "phase6_grafana"

    def _route_after_grafana(state: StressTestState) -> str:
        return "phase7_report" if state.get("grafana_complete") else "phase6_grafana"

    builder = StateGraph(StressTestState)
    builder.add_node("phase0_parse_curl", _guarded_node("phase0_parse_curl", phase0_parse_curl_node))
    builder.add_node("vm_connectivity", vm_subgraph)
    builder.add_node("phase0_contract_probe", _guarded_node("phase0_contract_probe", phase0_contract_probe_node))
    builder.add_node("phase1_sanity", _guarded_node("phase1_sanity", phase1_sanity_node))
    builder.add_node("phase2_light", _guarded_node("phase2_light", phase2_light_concurrency_node))
    builder.add_node("phase3_smoke", _guarded_node("phase3_smoke", phase3_smoke_node))
    builder.add_node("phase3_ramping", _guarded_node("phase3_ramping", phase3_ramping_node))
    builder.add_node("phase3_confirm_5_5", _guarded_node("phase3_confirm_5_5", phase3_confirm_5_5_node))
    builder.add_node("phase3_confirm_10_10", _guarded_node("phase3_confirm_10_10", phase3_confirm_10_10_node))
    builder.add_node("phase4_sustained", _guarded_node("phase4_sustained", phase4_sustained_node))
    builder.add_node("phase5_natural", _guarded_node("phase5_natural", phase5_natural_traffic_node))
    builder.add_node("phase6_grafana", _guarded_node("phase6_grafana", phase6_grafana_node))
    builder.add_node("phase7_report", _guarded_node("phase7_report", phase7_report_node))

    builder.add_edge(START, "phase0_parse_curl")
    builder.add_conditional_edges(
        "phase0_parse_curl",
        _route_if_blocked("vm_connectivity"),
        {"vm_connectivity": "vm_connectivity", "blocked": END},
    )
    builder.add_conditional_edges(
        "vm_connectivity",
        _route_if_blocked("phase0_contract_probe"),
        {"phase0_contract_probe": "phase0_contract_probe", "blocked": END},
    )
    builder.add_conditional_edges(
        "phase0_contract_probe",
        _route_if_blocked("phase1_sanity"),
        {"phase1_sanity": "phase1_sanity", "blocked": END},
    )
    builder.add_conditional_edges(
        "phase1_sanity",
        _route_post_load_or_blocked("phase2_light"),
        {"phase2_light": "phase2_light", "phase6_grafana": "phase6_grafana", "blocked": END},
    )
    builder.add_conditional_edges(
        "phase2_light",
        _route_post_load_or_blocked("phase3_smoke"),
        {"phase3_smoke": "phase3_smoke", "phase6_grafana": "phase6_grafana", "blocked": END},
    )
    builder.add_conditional_edges(
        "phase3_smoke",
        _route_after_smoke,
        {"ramping": "phase3_ramping", "phase6_grafana": "phase6_grafana", "blocked": END},
    )
    builder.add_conditional_edges(
        "phase3_ramping",
        _route_after_ramping,
        {"confirm_5_5": "phase3_confirm_5_5", "phase4_sustained": "phase4_sustained", "phase6_grafana": "phase6_grafana", "blocked": END},
    )
    builder.add_conditional_edges(
        "phase3_confirm_5_5",
        _route_after_5_5,
        {"confirm_10_10": "phase3_confirm_10_10", "phase4_sustained": "phase4_sustained", "phase6_grafana": "phase6_grafana", "blocked": END},
    )
    builder.add_conditional_edges(
        "phase3_confirm_10_10",
        _route_after_10_10,
        {"phase4_sustained": "phase4_sustained", "phase6_grafana": "phase6_grafana", "blocked": END},
    )
    builder.add_conditional_edges(
        "phase4_sustained",
        _route_after_phase4,
        {
            "retry_phase4": "phase4_sustained",
            "phase5_natural": "phase5_natural",
            "phase6_grafana": "phase6_grafana",
        },
    )
    builder.add_edge("phase5_natural", "phase6_grafana")
    builder.add_conditional_edges(
        "phase6_grafana",
        _route_after_grafana,
        {"phase6_grafana": "phase6_grafana", "phase7_report": "phase7_report"},
    )
    builder.add_edge("phase7_report", END)

    return builder.compile(checkpointer=checkpointer)

