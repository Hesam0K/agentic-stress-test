"""Free-text and interactive Q&A configuration extractor (deterministic regex + LLM structured output)."""

from __future__ import annotations

import re
from typing import Any, Dict, List, Literal, Optional

from pydantic import BaseModel

from src.llm import get_llm, load_llm_config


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
    max_error_rate: Optional[float] = None
    max_latency_slope_ratio: Optional[float] = None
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
        if self.max_error_rate is not None:
            labels.append(f"خطای مجاز: {self.max_error_rate * 100.0:g}%")
        if self.max_latency_slope_ratio is not None:
            labels.append(f"سقف رشد شیب تاخیر: {self.max_latency_slope_ratio * 100.0:g}%")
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
    m_sla = re.search(
        r"(?:sla|تاخیر\s*مجاز|(?:رسپانس\s*تایم|response\s*time)(?:\s*(?:p\(?95\)?|sla))?|p\(?95\)?)"
        r"(?:\s*(?:مورد\s*نیاز|حد\s*مجاز|زیر|کمتر\s*از|حداکثر|برابر|تا|معادل|is|under|below|<=|<|=|:|-))*\s*"
        r"(\d+(?:\.\d+)?)\s*(ms|s|ثانیه|میلی[‌\s]?ثانیه)?",
        lower,
    )
    if m_sla:
        val = float(m_sla.group(1))
        unit = (m_sla.group(2) or "").strip()
        if unit in {"s", "ثانیه"} or (not unit and val <= 30):
            sla_p95_ms = val * 1000.0
        else:
            sla_p95_ms = val

    max_err_rate: Optional[float] = None
    m_err = re.search(
        r"(?:نرخ\s*خطا\w*|خطای\s*مجاز|error[\s_]*rate)[^\d\n]{0,22}(\d+(?:\.\d+)?)\s*(%|درصد)?",
        lower,
    )
    if m_err:
        err_val = float(m_err.group(1))
        max_err_rate = round(err_val / 100.0, 6) if (m_err.group(2) or err_val > 0.2) else err_val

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
        max_error_rate=max_err_rate,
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

