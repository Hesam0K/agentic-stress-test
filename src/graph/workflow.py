"""Eight-stage adaptive LangGraph workflow (Phase 0 through Phase 7)."""

from __future__ import annotations

import base64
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
from langchain_core.messages import HumanMessage
from langgraph.graph import END, START, StateGraph
from langgraph.types import interrupt
from pydantic import BaseModel

from src.graph.state import StressTestState
from src.graph.vm_subgraph import ConnectivityProbeFn, build_vm_connectivity_subgraph
from src.llm import extract_text, get_llm, load_llm_config, supports_vision
from src.tools.curl_discovery import build_curl_command, infer_success_checks, parse_curl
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


def _maybe_approve_step(state: StressTestState, step_label: str, params: Dict[str, Any]) -> None:
    if state.get("interactive_approval", False):
        resp = interrupt({"action": "approve_step", "step": step_label, "params": params})
        if isinstance(resp, dict) and resp.get("approved") is False:
            raise RuntimeError(f"Execution cancelled by user before '{step_label}'.")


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


class ExtraContextExtraction(BaseModel):
    """Structured overrides and analysis notes extracted from free-text user notes or Q&A."""

    architecture_flavor: Optional[str] = None
    active_workers: Optional[int] = None
    skip_grafana: Optional[bool] = None
    execution_mode: Optional[Literal["vm", "local"]] = None
    request_timeout_sec: Optional[int] = None
    target_rpm: Optional[float] = None
    sla_p95_ms: Optional[float] = None
    breakpoint_p95_ms: Optional[float] = None
    cool_down_sec: Optional[float] = None
    interactive_approval: Optional[bool] = None
    remote_media_dir: Optional[str] = None
    local_media_dir: Optional[str] = None
    issue_iid: Optional[int] = None
    project_id: Optional[str] = None
    previous_rpm: Optional[float] = None
    previous_note_url: Optional[str] = None
    upload_grafana_to_gitlab: Optional[bool] = None
    verify_gitlab_markdown: Optional[bool] = None
    resolve_ip: Optional[str] = None
    analysis_summary: str = ""

    def to_overrides_dict(self) -> Dict[str, Any]:
        """Return non-null config overrides suitable for StartRunRequest / StressTestState."""
        data = self.model_dump(exclude={"analysis_summary"}, exclude_none=True)
        return {k: v for k, v in data.items() if v != ""}

    def describe_persian(self) -> List[str]:
        """Return concise Persian pills describing extracted config overrides."""
        labels: List[str] = []
        if self.architecture_flavor:
            labels.append(f"بستر: {self.architecture_flavor}")
        if self.execution_mode:
            labels.append("محیط: سیستم محلی" if self.execution_mode == "local" else "محیط: ماشین مجازی (VM)")
        if self.target_rpm is not None:
            labels.append(f"نرخ هدف: {self.target_rpm:g} RPM")
        if self.sla_p95_ms is not None:
            labels.append(f"SLA (p95): {self.sla_p95_ms / 1000.0:g}s")
        if self.breakpoint_p95_ms is not None:
            labels.append(f"نقطه شکست: {self.breakpoint_p95_ms / 1000.0:g}s")
        if self.request_timeout_sec is not None:
            labels.append(f"تایم‌اوت: {self.request_timeout_sec}s")
        if self.cool_down_sec is not None:
            labels.append(f"خنک‌سازی: {self.cool_down_sec:g}s")
        if self.active_workers is not None:
            labels.append(f"ورکرهای فعال: {self.active_workers}")
        if self.skip_grafana is not None:
            labels.append("گرافانا: غیرفعال" if self.skip_grafana else "گرافانا: فعال (فاز ۶)")
        if self.interactive_approval is not None:
            labels.append("تایید دستی: فعال" if self.interactive_approval else "تایید دستی: خودکار")
        if self.remote_media_dir:
            labels.append(f"مسیر مدیا VM: {self.remote_media_dir}")
        if self.local_media_dir:
            labels.append(f"مسیر مدیا محلی: {self.local_media_dir}")
        if self.issue_iid:
            labels.append(f"ایشو گیت‌لب: #{self.issue_iid}")
        if self.project_id:
            labels.append(f"پروژه گیت‌لب: {self.project_id}")
        if self.previous_rpm is not None:
            labels.append(f"نرخ سابقه: {self.previous_rpm:g} RPM")
        if self.previous_note_url:
            labels.append("لینک مقایسه: ثبت شد")
        if self.upload_grafana_to_gitlab:
            labels.append("آپلود تصاویر در گیت‌لب: فعال")
        if self.verify_gitlab_markdown:
            labels.append("تایید رندر GLFM گیت‌لب: فعال")
        return labels


_DIGITS_TRANS = str.maketrans("۰۱۲۳۴۵۶۷۸۹٠١٢٣٤٥٦٧٨٩", "01234567890123456789")


def _extract_deterministic_context(raw: str) -> ExtraContextExtraction:
    """Fast regex/keyword extraction fallback for Persian & English test configuration notes."""
    norm = raw.translate(_DIGITS_TRANS)
    lower = norm.lower()

    workers: Optional[int] = None
    m_work = re.search(r"(\d+)\s*(?:تا\s*)?(?:ورکر|worker|workers)", lower) or re.search(
        r"(?:ورکر\w*|worker\w*)[^\d\n]{0,16}(\d+)", lower
    )
    if m_work:
        workers = int(m_work.group(1))

    timeout_sec: Optional[int] = None
    m_to = re.search(r"(?:تایم[‌\s\-]?اوت|timeout)[^\d\n]{0,16}(\d+)", lower)
    if m_to:
        timeout_sec = int(m_to.group(1))

    target_rpm: Optional[float] = None
    m_rpm = re.search(r"(?:نرخ\s*هدف|target[\s_]*rpm|rpm\s*هدف)[^\d\n]{0,16}(\d+(?:\.\d+)?)", lower) or re.search(
        r"(\d+(?:\.\d+)?)\s*rpm\b", lower
    )
    if m_rpm and not re.search(r"(?:قبلی|previous|سابقه)\s*[^\d\n]{0,12}" + re.escape(m_rpm.group(1)), lower):
        target_rpm = float(m_rpm.group(1))

    sla_p95_ms: Optional[float] = None
    m_sla = re.search(r"(?:sla|تاخیر\s*مجاز|p95)[^\d\n]{0,18}(\d+(?:\.\d+)?)\s*(ms|s|ثانیه|میلی)?", lower)
    if m_sla:
        val = float(m_sla.group(1))
        unit = (m_sla.group(2) or "").strip()
        if unit in {"s", "ثانیه"} or (not unit and val <= 30):
            sla_p95_ms = val * 1000.0
        else:
            sla_p95_ms = val

    breakpoint_ms: Optional[float] = None
    m_bp = re.search(r"(?:نقطه\s*شکست|breakpoint)[^\d\n]{0,16}(\d+(?:\.\d+)?)\s*(ms|s|ثانیه|میلی)?", lower)
    if m_bp:
        val = float(m_bp.group(1))
        unit = (m_bp.group(2) or "").strip()
        breakpoint_ms = val * 1000.0 if (unit in {"s", "ثانیه"} or (not unit and val <= 300)) else val

    cool_down_sec: Optional[float] = None
    m_cd = re.search(r"(?:خنک[‌\s]?سازی|cool[_\s-]?down)[^\d\n]{0,16}(\d+(?:\.\d+)?)", lower)
    if m_cd:
        cool_down_sec = float(m_cd.group(1))

    arch: Optional[str] = None
    if any(k in lower for k in ("کندویی غیر", "غیر رمز", "unencrypted")):
        arch = "کندویی غیر رمزنگاری‌شده"
    elif any(k in lower for k in ("کندویی رمز", "encrypted")):
        arch = "کندویی رمزنگاری‌شده"
    elif any(k in lower for k in ("cerebro", "بک مشترک")):
        arch = "بک مشترک (Cerebro)"
    elif "کانتینری مستقل" in lower:
        arch = "کانتینری مستقل"

    skip_graf: Optional[bool] = None
    if any(k in lower for k in ("بدون گرافانا", "گرافانا ندارد", "گرافانا نداریم", "گرافانا غیرفعال", "skip grafana", "no grafana")):
        skip_graf = True
    elif any(k in lower for k in ("گرافانا فعال", "با گرافانا", "گرافانا بگیریم")):
        skip_graf = False

    interactive: Optional[bool] = None
    if any(k in lower for k in ("تایید خودکار", "بدون تایید دستی", "بدون مکث", "auto approve")):
        interactive = False
    elif any(k in lower for k in ("تایید دستی", "توقف تایید", "hitl")):
        interactive = True

    exec_mode: Optional[Literal["vm", "local"]] = None
    if any(k in lower for k in ("حالت محلی", "از سیستم خودم", "اجرای محلی", "local mode")):
        exec_mode = "local"
    elif any(k in lower for k in ("روی vm", "ماشین مجازی", "vm mode")):
        exec_mode = "vm"

    issue_iid: Optional[int] = None
    m_iss = re.search(r"(?:ایشو|شماره\s*ایشو|issue|work_items/)[^\d#\n]{0,12}#?(\d+)", lower) or re.search(
        r"(?:^|\s)#(\d{2,6})\b", lower
    )
    if m_iss:
        issue_iid = int(m_iss.group(1))

    project_id: Optional[str] = None
    m_proj = re.search(r"([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)", norm)
    if m_proj and not m_proj.group(1).startswith("http"):
        project_id = m_proj.group(1)

    prev_note_url: Optional[str] = None
    m_url = re.search(r"(https?://\S+#note_\d+)", norm)
    if m_url:
        prev_note_url = m_url.group(1).rstrip(").,;\"'")

    prev_rpm: Optional[float] = None
    m_prpm = re.search(r"(?:قبلی|سابقه|previous)[^\d\n]{0,18}(\d+(?:\.\d+)?)\s*(?:rpm)?", lower)
    if m_prpm:
        prev_rpm = float(m_prpm.group(1))

    remote_media: Optional[str] = None
    m_rm = re.search(r"(~\/[A-Za-z0-9_./-]+)", norm)
    if m_rm:
        remote_media = m_rm.group(1).rstrip(").,;\"'")

    upload_gl: Optional[bool] = True if any(k in lower for k in ("آپلود گرافانا", "آپلود نمودار", "upload grafana")) else None
    verify_gl: Optional[bool] = True if any(k in lower for k in ("بررسی glfm", "اعتبارسنجی گیت‌لب", "verify markdown")) else None

    return ExtraContextExtraction(
        architecture_flavor=arch,
        active_workers=workers,
        skip_grafana=skip_graf,
        execution_mode=exec_mode,
        request_timeout_sec=timeout_sec,
        target_rpm=target_rpm,
        sla_p95_ms=sla_p95_ms,
        breakpoint_p95_ms=breakpoint_ms,
        cool_down_sec=cool_down_sec,
        interactive_approval=interactive,
        remote_media_dir=remote_media,
        issue_iid=issue_iid,
        project_id=project_id,
        previous_rpm=prev_rpm,
        previous_note_url=prev_note_url,
        upload_grafana_to_gitlab=upload_gl,
        verify_gitlab_markdown=verify_gl,
        analysis_summary=raw,
    )


def extract_extra_context(text: str, use_llm: bool = True) -> ExtraContextExtraction:
    """Parse free-text supplementary notes or Q&A answers into execution overrides and infra context."""
    raw = (text or "").strip()
    if not raw:
        return ExtraContextExtraction()

    base = _extract_deterministic_context(raw)

    if use_llm:
        try:
            cfg = load_llm_config()
            if cfg.api_key:
                llm = get_llm(role="analyst").with_structured_output(ExtraContextExtraction)
                prompt = (
                    "Extract any explicit stress-test execution overrides and clean Persian infrastructure notes "
                    "from this user text / interactive Q&A answers. Valid architecture_flavor values: "
                    "'کندویی غیر رمزنگاری‌شده', 'کندویی رمزنگاری‌شده', 'بک مشترک (Cerebro)', 'کانتینری مستقل'. "
                    "Only set override fields when stated or clearly implied by a selected preset; preserve remaining notes concisely in Persian.\n\n"
                    f"USER INPUT:\n{raw}"
                )
                ai_res = llm.invoke(prompt)
                if isinstance(ai_res, ExtraContextExtraction):
                    merged: Dict[str, Any] = {}
                    for fname in ExtraContextExtraction.model_fields:
                        if fname == "analysis_summary":
                            continue
                        ai_val = getattr(ai_res, fname)
                        base_val = getattr(base, fname)
                        merged[fname] = ai_val if ai_val is not None else base_val
                    merged["analysis_summary"] = (ai_res.analysis_summary or "").strip() or raw
                    return ExtraContextExtraction(**merged)
        except Exception:
            pass

    return base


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


class GrafanaDataProvider:
    """Pluggable monitoring provider interface (manual screenshots today; Prometheus/Grafana API hook later)."""

    mode: str = "manual_images"

    def fetch_metrics(self, service_name: str, grafana_window: str) -> Optional[Dict[str, Any]]:
        return None


class PrometheusGrafanaProvider(GrafanaDataProvider):
    """Future Prometheus/Grafana HTTP API adapter activated once PROMETHEUS_URL / GRAFANA_API_URL are set."""

    mode: str = "prometheus_grafana_api"

    def __init__(self, api_url: str, token: str = "") -> None:
        self.api_url = api_url.rstrip("/")
        self.token = token

    def fetch_metrics(self, service_name: str, grafana_window: str) -> Optional[Dict[str, Any]]:
        # Hook reserved for instant/range PromQL queries (container CPU, Cgroup/Process RAM, Swap, Load 1m)
        return None


def _get_grafana_provider() -> GrafanaDataProvider:
    api_url = (os.getenv("PROMETHEUS_URL") or os.getenv("GRAFANA_API_URL") or "").strip()
    token = (os.getenv("GRAFANA_API_TOKEN") or os.getenv("PROMETHEUS_TOKEN") or "").strip()
    if api_url:
        return PrometheusGrafanaProvider(api_url=api_url, token=token)
    return GrafanaDataProvider()


def _classify_grafana_bucket(path_str: str) -> str:
    name = Path(path_str).name.lower()
    if any(tok in name for tok in ("smoke", "3-5", "3vus", "p3_smoke")):
        return "smoke"
    if any(tok in name for tok in ("step", "ramp", "p3_ramp")):
        return "ramping"
    if any(tok in name for tok in ("stable", "sustained", "p4", "arrival")):
        return "sustained"
    if any(tok in name for tok in ("natural", "p5")):
        return "natural"
    return "general"


def _match_phase_bucket(phase: str) -> str:
    if "smoke" in phase:
        return "smoke"
    if "ramping" in phase and "arrival" not in phase:
        return "ramping"
    if "phase4" in phase or "sustained" in phase:
        return "sustained"
    if "phase5" in phase or "natural" in phase:
        return "natural"
    return "general"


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
            raw_codes = res.failed_http_codes or [int(c) for c in re.findall(r"\[STATUS CODE\]\s+(\d+)", res.console_tail or "")]
            codes = [str(c) for c in sorted(set(raw_codes))]
            err_pct = (m.error_rate * 100.0) if m else 100.0
            detail = f" ({err_pct:.2f}% error" + (f" | HTTP {', '.join(codes)}" if codes else "") + ")"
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
            raw_codes = res.failed_http_codes or [int(c) for c in re.findall(r"\[STATUS CODE\]\s+(\d+)", res.console_tail or "")]
            codes = [str(c) for c in sorted(set(raw_codes))]
            err_pct = (m.error_rate * 100.0) if m else 100.0
            detail = f" ({err_pct:.2f}% error" + (f" | HTTP {', '.join(codes)}" if codes else "") + ")"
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
        p95 = m.p95_ms if m else 999999.0
        err = m.error_rate if m else 1.0
        path: Literal["A", "B"] = "B" if (p95 <= sla and err < 0.01) else "A"
        _log(state, "phase3_smoke_3_5", f"Decision smoke_path={path} (p95={p95:.1f}ms, sla={sla:.1f}ms, err={err*100:.2f}%)")
        updates: Dict[str, Any] = {
            "smoke_p95_ms": p95,
            "smoke_error_rate": err,
            "smoke_path": path,
            "history": [
                _history_entry(
                    "phase3_smoke_3_5",
                    res,
                    "اسموک پایه (`3 VUs × 5m` | `constant-vus`)",
                    t_start,
                    t_end,
                    {"smoke_path": path},
                )
            ],
        }
        if not m or m.total_requests == 0 or err >= 0.01 or res.aborted_early:
            raw_codes = res.failed_http_codes or [int(c) for c in re.findall(r"\[STATUS CODE\]\s+(\d+)", res.console_tail or "")]
            codes = [str(c) for c in sorted(set(raw_codes))]
            detail = f" ({err*100:.2f}% error" + (f" | HTTP {', '.join(codes)}" if codes else "") + (" | abortOnFail" if res.aborted_early else "") + ")"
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
        stepped: Optional[SteppedAnalysisResult] = None
        if res.csv_path and res.csv_path.exists():
            stepped = slice_ramping_csv(res.csv_path, stages=stages, sla_p95_ms=sla)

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
                    "تست پله‌ای افزایشی کاربران (`ramping-vus`)",
                    t_start,
                    t_end,
                    {"candidate_rpm": cand_rpm},
                )
            ],
        }
        err_r = res.metrics.error_rate if res.metrics else 1.0
        if err_r >= 0.01 or res.aborted_early:
            raw_codes = res.failed_http_codes or [int(c) for c in re.findall(r"\[STATUS CODE\]\s+(\d+)", res.console_tail or "")]
            codes = [str(c) for c in sorted(set(raw_codes))]
            detail = f" ({err_r*100:.2f}% error" + (f" | HTTP {', '.join(codes)}" if codes else "") + (" | abortOnFail" if res.aborted_early else "") + ")"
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
        passed = bool(m and m.error_rate < 0.01 and m.p95_ms <= sla)
        return {
            "confirm_5_5_passed": passed,
            "history": [_history_entry("phase3_confirm_5_5", res, "تایید همزمانی متوسط (`5 VUs × 5m`)", t_start, t_end)],
        }

    def phase3_confirm_10_10_node(state: StressTestState) -> Dict[str, Any]:
        _maybe_approve_step(state, "phase3_confirm_10_10", {"vus": 10, "duration": "10m"})
        env = _build_base_env(state)
        env.update({"SCENARIO_TYPE": "constant_vus", "VUS": "10", "DURATION": "10m"})
        res, t_start, t_end = _run_stage(state, "p3_confirm_10vus_10m", env, collect_csv=False)
        _cool_down(state)
        return {
            "history": [_history_entry("phase3_confirm_10_10", res, "تایید همزمانی بالا (`10 VUs × 10m`)", t_start, t_end)]
        }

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
        slope_ok = True
        slope_info: Dict[str, Any] = {}
        if res.csv_path and res.csv_path.exists():
            slope = analyze_sustained_slope(res.csv_path)
            slope_ok = slope.is_stable
            slope_info = asdict(slope)

        passed = bool(
            m
            and m.error_rate < 0.01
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
                    f"تست پایداری نرخ ثابت (`{rate_rpm} RPM × 10m`)",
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
        return {
            "phase5_executed": True,
            "history": [
                _history_entry("phase5_ramping_arrival_rate", res, "شبیه‌سازی ترافیک طبیعی (`ramping-arrival-rate`)", t_start, t_end)
            ],
        }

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
            infra_parts: List[str] = []
            if state.get("active_workers"):
                infra_parts.append(f"Active service workers: {state['active_workers']} per container.")
            if state.get("infra_notes"):
                infra_parts.append(f"Additional infrastructure context: {state['infra_notes']}.")
            infra_hint = (" " + " ".join(infra_parts)) if infra_parts else ""
            win_hint = f" Inspection window: {grafana_window}." if grafana_window else ""
            fail_hint = f" Observed k6 error events:\n{failure_summary}\n" if failure_summary else ""

            content_parts: List[Any] = [
                {
                    "type": "text",
                    "text": (
                        "Analyze these Grafana container screenshots concisely in Persian for root-cause performance correlation:\n"
                        "1) Start with a single 2-line Persian executive summary (without listing per-container stats inside this first paragraph).\n"
                        "2) State Load Balancer symmetry explicitly (e.g. 'توازن بار بین هر N کانتینر برقرار است' OR 'عدم تقارن لودبالانسر: فقط روی کانتینر ...').\n"
                        "3) List EVERY visible container as one structured bullet per line using this EXACT format so the report builder converts it into a clean RTL table:\n"
                        "   * **کانتینر <name>:** CPU میانگین <avg>% / بیشینه <max>% | Cgroup Memory بیشینه <cg>% | Process Memory بیشینه <pm>% | وضعیت: <concise Persian status/event>\n"
                        "4) Correlate any sudden Cgroup/Process Memory drops or >=90% saturation with k6 error timestamps.\n"
                        "5) Provide 1-2 non-boilerplate remediation actions strictly grounded in the evidence (never ask to fix LB if LB is already balanced).\n"
                        + infra_hint
                        + win_hint
                        + fail_hint
                        + " IMPORTANT GLFM RULES: Every bullet MUST start with a Persian word, use ASCII '1. ', '2. ' for numbered items, and do NOT use backticks or ** inside {+...+} or {-...-}."
                    ),
                }
            ]
            for p_str in img_paths:
                p = Path(p_str)
                if p.exists():
                    b64 = base64.b64encode(p.read_bytes()).decode("ascii")
                    mime, _ = mimetypes.guess_type(p.name)
                    content_parts.append(
                        {"type": "image_url", "image_url": {"url": f"data:{mime or 'image/png'};base64,{b64}"}}
                    )
            try:
                llm = get_llm(role="analyst")
                notes = extract_text(llm.invoke([HumanMessage(content=content_parts)])).strip()
                _log(state, "phase6_grafana", f"Vision analysis succeeded ({len(img_paths)} images)")
            except Exception as exc:
                notes = f"تحلیل خودکار تصویر ناموفق بود ({exc})؛ نیازمند بررسی دستی."
                _log(state, "phase6_grafana", f"Vision analysis FAILED: {exc}")

        clean_notes = notes or "داده‌های گرافانا دریافت و ثبت شد."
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
            "status": "BLOCKED" if state.get("status") == "BLOCKED" else "COMPLETED",
        }

    # --- Routing helpers ---
    def _route_if_blocked(next_node: str):
        def _fn(state: StressTestState) -> str:
            return "blocked" if state.get("status") == "BLOCKED" else next_node
        return _fn

    def _has_load_history(state: StressTestState) -> bool:
        for h in state.get("history") or []:
            if int((h.get("metrics") or {}).get("total_requests", 0)) > 0:
                return True
        return False

    def _route_post_load_or_blocked(next_node: str):
        def _fn(state: StressTestState) -> str:
            if state.get("status") == "BLOCKED":
                return "phase6_grafana" if _has_load_history(state) else "blocked"
            return next_node
        return _fn

    def _route_after_smoke(state: StressTestState) -> str:
        if state.get("status") == "BLOCKED":
            return "phase6_grafana" if _has_load_history(state) else "blocked"
        return "ramping"

    def _route_after_ramping(state: StressTestState) -> str:
        if state.get("status") == "BLOCKED":
            return "phase6_grafana"
        if state.get("smoke_path") == "B":
            return "confirm_5_5"
        return "phase4_sustained"

    def _route_after_5_5(state: StressTestState) -> str:
        if state.get("confirm_5_5_passed") and state.get("ramping_completed_all"):
            return "confirm_10_10"
        return "phase4_sustained"

    def _is_chronic_sla_latency_breach(state: StressTestState) -> bool:
        """Return True when the service consistently breaches SLA p95 without errors, making Phase 4 retries futile."""
        sla = float(state.get("sla_p95_ms", 3000.0))
        summary = state.get("sustained_summary") or {}
        sustained_p95 = float(summary.get("p95_ms", 0.0))
        err_rate = float(summary.get("error_rate", 1.0))
        dropped = int(summary.get("dropped_iterations", 0))

        # Keep retrying if there were errors or dropped iterations (reducing load can still fix reliability).
        if sustained_p95 <= sla or err_rate >= 0.01 or dropped > 0:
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
    builder.add_node("phase0_parse_curl", phase0_parse_curl_node)
    builder.add_node("vm_connectivity", vm_subgraph)
    builder.add_node("phase0_contract_probe", phase0_contract_probe_node)
    builder.add_node("phase1_sanity", phase1_sanity_node)
    builder.add_node("phase2_light", phase2_light_concurrency_node)
    builder.add_node("phase3_smoke", phase3_smoke_node)
    builder.add_node("phase3_ramping", phase3_ramping_node)
    builder.add_node("phase3_confirm_5_5", phase3_confirm_5_5_node)
    builder.add_node("phase3_confirm_10_10", phase3_confirm_10_10_node)
    builder.add_node("phase4_sustained", phase4_sustained_node)
    builder.add_node("phase5_natural", phase5_natural_traffic_node)
    builder.add_node("phase6_grafana", phase6_grafana_node)
    builder.add_node("phase7_report", phase7_report_node)

    builder.add_edge(START, "phase0_parse_curl")
    builder.add_edge("phase0_parse_curl", "vm_connectivity")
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
        {"confirm_5_5": "phase3_confirm_5_5", "phase4_sustained": "phase4_sustained", "phase6_grafana": "phase6_grafana"},
    )
    builder.add_conditional_edges(
        "phase3_confirm_5_5",
        _route_after_5_5,
        {"confirm_10_10": "phase3_confirm_10_10", "phase4_sustained": "phase4_sustained"},
    )
    builder.add_edge("phase3_confirm_10_10", "phase4_sustained")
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

