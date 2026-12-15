"""Grafana monitoring adapters and structured Vision LLM root-cause analysis."""

from __future__ import annotations

import base64
import mimetypes
import os
from pathlib import Path
from typing import Any, Dict, List, Optional

from langchain_core.messages import HumanMessage
from pydantic import BaseModel, Field
from tenacity import retry, retry_if_exception_type, stop_after_attempt, wait_exponential_jitter

from src.llm import extract_text, get_llm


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


class GrafanaContainerStat(BaseModel):
    """Structured telemetry snapshot for one container observed in Grafana screenshots."""

    name: str = Field(..., description="Exact container name such as lip-reading-1")
    cpu_avg_pct: Optional[float] = Field(default=None, description="Average CPU utilization percentage")
    cpu_max_pct: Optional[float] = Field(default=None, description="Peak CPU utilization percentage")
    cgroup_mem_max_pct: Optional[float] = Field(default=None, description="Peak Cgroup memory percentage")
    process_mem_max_pct: Optional[float] = Field(default=None, description="Peak Process memory percentage")
    status_persian: str = Field(..., description="Concise Persian status or anomaly (e.g. 'مصرف متعادل و پایدار' or 'اشباع رم و افت ناگهانی')")


class GrafanaVisionAnalysis(BaseModel):
    """Structured root-cause resource analysis returned by Vision LLM."""

    executive_summary: str = Field(..., description="Concise 2-line Persian executive summary without listing per-container rows inside it.")
    load_balancer_symmetry: str = Field(..., description="Explicit Persian statement on Load Balancer balance across containers.")
    containers: List[GrafanaContainerStat] = Field(default_factory=list)
    root_cause_correlation: str = Field(default="", description="Correlation between CPU/RAM spikes or drops and k6 error timestamps.")
    remediations: List[str] = Field(default_factory=list, description="1-2 evidence-backed Persian remediation actions.")

    def to_notes_markdown(self) -> str:
        """Render canonical Persian markdown bullets compatible with GLFM container-table parsing."""
        lines: List[str] = []
        if self.executive_summary.strip():
            lines.append(self.executive_summary.strip())
        if self.load_balancer_symmetry.strip():
            lines.append(self.load_balancer_symmetry.strip())
        for c in self.containers:
            cpu_avg = f"{c.cpu_avg_pct:.1f}%" if c.cpu_avg_pct is not None else "—"
            cpu_max = f"{c.cpu_max_pct:.1f}%" if c.cpu_max_pct is not None else "—"
            cg = f"{c.cgroup_mem_max_pct:.1f}%" if c.cgroup_mem_max_pct is not None else "—"
            pm = f"{c.process_mem_max_pct:.1f}%" if c.process_mem_max_pct is not None else "—"
            lines.append(
                f"* **کانتینر {c.name}:** CPU میانگین {cpu_avg} / بیشینه {cpu_max} | "
                f"Cgroup Memory بیشینه {cg} | Process Memory بیشینه {pm} | وضعیت: {c.status_persian.strip()}"
            )
        if self.root_cause_correlation.strip():
            lines.append(f"* **همبستگی ریشه‌ای:** {self.root_cause_correlation.strip()}")
        for rec in self.remediations:
            if rec.strip():
                lines.append(f"* **اقدام اصلاحی:** {rec.strip()}")
        return "\n".join(lines)


class ServerHealthInvariants:
    """Universal container/server health thresholds invariant across all products."""

    CPU_SUSTAINED_MAX_PCT: float = 80.0
    CPU_PEAK_CRITICAL_PCT: float = 95.0
    RAM_SATURATION_WARN_PCT: float = 90.0
    PROCESS_MEM_DROP_RESTART_PCT: float = 15.0
    SWAP_MAX_PCT: float = 0.0
    LB_IDLE_CPU_MAX_PCT: float = 2.0
    LB_ACTIVE_CPU_MIN_PCT: float = 10.0


def _series_values(raw_series: Any) -> List[float]:
    vals: List[float] = []
    if not isinstance(raw_series, list):
        return vals
    for pt in raw_series:
        if isinstance(pt, (list, tuple)) and len(pt) >= 2:
            try:
                vals.append(float(pt[1]))
            except (TypeError, ValueError):
                continue
        elif isinstance(pt, (int, float)):
            vals.append(float(pt))
    return vals


def analyze_telemetry_series(telemetry: Dict[str, Any]) -> GrafanaVisionAnalysis:
    """Deterministically evaluate 15s-step server/container telemetry (Issue #1663 schema) using ServerHealthInvariants."""
    metadata = telemetry.get("metadata") or {}
    summary_map = telemetry.get("summary_metrics") or telemetry.get("summary") or {}
    ts_map = telemetry.get("timeseries_data") or telemetry.get("containers") or {}
    cpu_cores = float(metadata.get("cpu_cores_per_container") or metadata.get("cpu_cores") or 0.0)

    all_names = sorted(set(summary_map.keys()) | set(ts_map.keys()))
    containers: List[GrafanaContainerStat] = []
    cpu_avgs: List[float] = []
    mem_saturated_names: List[str] = []
    restart_names: List[str] = []
    cpu_hot_names: List[str] = []
    swap_nonzero = False
    load_saturated_names: List[str] = []

    for name in all_names:
        s_entry = summary_map.get(name) or {}
        t_entry = ts_map.get(name) or {}

        cpu_vals = _series_values(t_entry.get("cpu_percentage"))
        cg_vals = _series_values(t_entry.get("cgroup_memory_percentage") or t_entry.get("ram_percentage"))
        pm_vals = _series_values(t_entry.get("process_memory_percentage"))
        swap_vals = _series_values(t_entry.get("swap_percentage"))
        load1_vals = _series_values(t_entry.get("load_1") or t_entry.get("load_1m"))

        cpu_avg = (sum(cpu_vals) / len(cpu_vals)) if cpu_vals else (s_entry.get("cpu_percentage", {}) or {}).get("avg")
        cpu_max = max(cpu_vals) if cpu_vals else (s_entry.get("cpu_percentage", {}) or {}).get("max")
        cg_max = max(cg_vals) if cg_vals else (s_entry.get("cgroup_memory_percentage", {}) or {}).get("max")
        pm_max = max(pm_vals) if pm_vals else (s_entry.get("process_memory_percentage", {}) or {}).get("max")
        swap_max = max(swap_vals) if swap_vals else (s_entry.get("swap_percentage", {}) or {}).get("max")
        load1_max = max(load1_vals) if load1_vals else (s_entry.get("load_1", {}) or {}).get("max")

        if cpu_avg is not None:
            cpu_avgs.append(float(cpu_avg))
            if float(cpu_avg) > ServerHealthInvariants.CPU_SUSTAINED_MAX_PCT:
                cpu_hot_names.append(name)

        has_mem_sat = (
            (cg_max is not None and float(cg_max) >= ServerHealthInvariants.RAM_SATURATION_WARN_PCT)
            or (pm_max is not None and float(pm_max) >= ServerHealthInvariants.RAM_SATURATION_WARN_PCT)
        )
        if has_mem_sat:
            mem_saturated_names.append(name)

        has_restart_drop = False
        if len(pm_vals) >= 2:
            peak_so_far = pm_vals[0]
            for val in pm_vals[1:]:
                if peak_so_far >= 85.0 and (peak_so_far - val) >= ServerHealthInvariants.PROCESS_MEM_DROP_RESTART_PCT:
                    has_restart_drop = True
                    break
                if val > peak_so_far:
                    peak_so_far = val
        if has_restart_drop:
            restart_names.append(name)

        if swap_max is not None and float(swap_max) > ServerHealthInvariants.SWAP_MAX_PCT:
            swap_nonzero = True

        if cpu_cores > 0 and load1_max is not None and float(load1_max) > cpu_cores:
            load_saturated_names.append(name)

        status_parts: List[str] = []
        if has_restart_drop:
            status_parts.append("اشباع رم و افت ناگهانی (احتمال ریستارت ورکر)")
        elif has_mem_sat:
            status_parts.append("اشباع حافظه بالای ۹۰٪")
        if cpu_avg is not None and float(cpu_avg) > ServerHealthInvariants.CPU_SUSTAINED_MAX_PCT:
            status_parts.append("عبور CPU پایدار از سقف ۸۰٪")
        if not status_parts:
            if cpu_max is not None and float(cpu_max) <= ServerHealthInvariants.LB_IDLE_CPU_MAX_PCT:
                status_parts.append("کانتینر عملاً بیکار")
            else:
                status_parts.append("مصرف متعادل و پایدار")

        containers.append(
            GrafanaContainerStat(
                name=name,
                cpu_avg_pct=round(float(cpu_avg), 1) if cpu_avg is not None else None,
                cpu_max_pct=round(float(cpu_max), 1) if cpu_max is not None else None,
                cgroup_mem_max_pct=round(float(cg_max), 1) if cg_max is not None else None,
                process_mem_max_pct=round(float(pm_max), 1) if pm_max is not None else None,
                status_persian=" | ".join(status_parts),
            )
        )

    idle_peers = [c.name for c in containers if c.cpu_max_pct is not None and c.cpu_max_pct <= ServerHealthInvariants.LB_IDLE_CPU_MAX_PCT]
    active_peers = [c.name for c in containers if c.cpu_max_pct is not None and c.cpu_max_pct >= ServerHealthInvariants.LB_ACTIVE_CPU_MIN_PCT]
    if len(containers) > 1 and idle_peers and active_peers:
        lb_msg = f"عدم تقارن لودبالانسر: کانتینرهای {', '.join(idle_peers)} عملاً بیکار ماندند."
    elif len(containers) >= 1:
        lb_msg = f"توازن بار بین هر {len(containers)} کانتینر برقرار است."
    else:
        lb_msg = "اطلاعات تفکیکی کانتینرها در خروجی یافت نشد."

    corr_notes: List[str] = []
    if mem_saturated_names:
        corr_notes.append(f"عبور حافظه از مرز ۹۰٪ در {', '.join(mem_saturated_names)}")
    if restart_names:
        corr_notes.append(f"افت ناگهانی Process Memory در {', '.join(restart_names)}")
    if cpu_hot_names:
        corr_notes.append(f"عبور میانگین CPU از سقف ثابت ۸۰٪ در {', '.join(cpu_hot_names)}")
    if load_saturated_names:
        corr_notes.append(f"تشکیل صف CPU (Load 1m > {cpu_cores:g} cores) در {', '.join(load_saturated_names)}")
    if swap_nonzero:
        corr_notes.append("مصرف غیرصفر Swap شناسایی شد")

    rems: List[str] = []
    if idle_peers and active_peers:
        rems.append("تنظیمات توزیع بار Load Balancer بین تمام رپلیکاها بازبینی و متعادل گردد.")
    if restart_names or mem_saturated_names:
        rems.append("تعداد ورکرهای فعال کاهش یابد یا سقف حافظه کانتینرها افزایش پیدا کند.")
    if cpu_hot_names and not (restart_names or mem_saturated_names):
        rems.append("بهینه‌سازی مصرف CPU یا افزایش تعداد هسته/کانتینرها در فشار هدف انجام شود.")

    exec_summary = (
        f"پایش منابع برای {len(containers)} کانتینر ارزیابی شد: {lb_msg} "
        + (" | ".join(corr_notes) + "." if corr_notes else "مصرف منابع در چارچوب اصول پایدار سرور قرار داشت.")
    )
    return GrafanaVisionAnalysis(
        executive_summary=exec_summary,
        load_balancer_symmetry=lb_msg,
        containers=containers,
        root_cause_correlation="؛ ".join(corr_notes),
        remediations=rems,
    )


@retry(
    retry=retry_if_exception_type((TimeoutError, ConnectionError, OSError)),
    stop=stop_after_attempt(2),
    wait=wait_exponential_jitter(initial=1.0, max=4.0),
    reraise=True,
)
def _invoke_vision_llm(llm: Any, msg: HumanMessage, structured: bool) -> Any:
    if structured:
        return llm.with_structured_output(GrafanaVisionAnalysis).invoke([msg])
    return llm.invoke([msg])


def analyze_grafana_screenshots(
    img_paths: List[str],
    grafana_window: str = "",
    failure_summary: str = "",
    active_workers: Optional[int] = None,
    infra_notes: str = "",
    llm_client: Any = None,
) -> tuple[str, str]:
    """Run Vision LLM root-cause analysis (structured Pydantic first, prose fallback) and return (notes, brief)."""
    infra_parts: List[str] = []
    if active_workers:
        infra_parts.append(f"Active service workers: {active_workers} per container.")
    if infra_notes:
        infra_parts.append(f"Additional infrastructure context: {infra_notes}.")
    infra_hint = (" " + " ".join(infra_parts)) if infra_parts else ""
    win_hint = f" Inspection window: {grafana_window}." if grafana_window else ""
    fail_hint = f" Observed k6 error events:\n{failure_summary}\n" if failure_summary else ""

    prompt_text = (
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
    )

    content_parts: List[Any] = [{"type": "text", "text": prompt_text}]
    for p_str in img_paths:
        p = Path(p_str)
        if p.exists():
            b64 = base64.b64encode(p.read_bytes()).decode("ascii")
            mime, _ = mimetypes.guess_type(p.name)
            content_parts.append(
                {"type": "image_url", "image_url": {"url": f"data:{mime or 'image/png'};base64,{b64}"}}
            )

    msg = HumanMessage(content=content_parts)
    llm = llm_client or get_llm(role="analyst")

    # Prefer structured output so container telemetry rows never break on prompt variance
    try:
        structured_res = _invoke_vision_llm(llm, msg, structured=True)
        if isinstance(structured_res, GrafanaVisionAnalysis):
            notes = structured_res.to_notes_markdown()
            brief = structured_res.executive_summary.strip()
            return notes, brief
    except Exception:
        pass

    raw_res = _invoke_vision_llm(llm, msg, structured=False)
    notes = extract_text(raw_res).strip()
    return notes, ""

