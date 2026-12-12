"""Deterministic GLFM Report Builder, Sanitizer, Validator, and GitLab Markdown Precheck."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional

from src.tools.gitlab_client import GitLabClient
from src.tools.k6_analyzer import K6SummaryMetrics, SteppedAnalysisResult
from src.tools.vm_runner import mask_sensitive_text


DEFAULT_TAG_FOOTER = "---\n\n> یادداشت ایجنت: همکاران مربوطه تگ شوند"

_DIFF_BLOCK_RE = re.compile(r"(\{\+[\s\S]*?\+\}|\{-[\s\S]*?-\})")
_BACKTICK_MENTION_RE = re.compile(r"`(@[A-Za-z0-9_.-]+)`")
_PERSIAN_ORDERED_RE = re.compile(r"(?m)^([۰-۹]+)\.\s+")
_NUMERIC_NOTE_LINK_RE = re.compile(r"\[([^\]]*(?:#note_\d+|\d{5,})[^\]]*)\]\((https?://[^\s)]+#note_\d+)\)")


def _clean_diff_inner(match: re.Match[str]) -> str:
    block = match.group(1)
    prefix, suffix = block[:2], block[-2:]
    inner = block[2:-2]
    # Plain-text-only rule inside {+...+} and {-...-}
    inner = inner.replace("`", "").replace("**", "")
    return f"{prefix}{inner}{suffix}"


def sanitize_glfm(markdown_text: str) -> str:
    """Apply deterministic GLFM fixes without relying solely on LLM formatting."""
    text = mask_sensitive_text(markdown_text)

    # 1) Strip backticks and bold markers inside {+...+} and {-...-}
    text = _DIFF_BLOCK_RE.sub(_clean_diff_inner, text)

    # 2) Strip backticks around @username mentions
    text = _BACKTICK_MENTION_RE.sub(r"\1", text)

    # 3) Replace numeric note IDs inside link text with [**این کامنت**](URL#note_id)
    text = _NUMERIC_NOTE_LINK_RE.sub(r"[**این کامنت**](\2)", text)

    # 4) Convert Persian ordered list numerals at line start to ASCII digits
    persian_digits = str.maketrans("۰۱۲۳۴۵۶۷۸۹", "0123456789")
    text = _PERSIAN_ORDERED_RE.sub(lambda m: f"{m.group(1).translate(persian_digits)}. ", text)

    # 5) Ensure blank line around --- before/after ## 🎯 نتیجه‌گیری نهایی
    text = re.sub(
        r"---\s*\n(## 🎯 نتیجه‌گیری نهایی[^\n]*)\n",
        r"---\n\n\1\n\n",
        text,
    )
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text.strip() + "\n"


def validate_glfm(markdown_text: str) -> List[str]:
    """Return a list of GLFM rule violations found in the report text (empty = valid)."""
    issues: List[str] = []

    if "## 🎯 نتیجه‌گیری نهایی" not in markdown_text:
        issues.append("Missing required heading '## 🎯 نتیجه‌گیری نهایی'.")

    for m in _DIFF_BLOCK_RE.finditer(markdown_text):
        inner = m.group(1)[2:-2]
        if "`" in inner or "**" in inner:
            issues.append(f"Diff highlight contains forbidden backticks or bold markers: {m.group(1)[:60]}")

    if _BACKTICK_MENTION_RE.search(markdown_text):
        issues.append("Found backticks around @username mention.")

    if _PERSIAN_ORDERED_RE.search(markdown_text):
        issues.append("Found Persian digits in ordered list; must use ASCII '1. ', '2. '.")

    if _NUMERIC_NOTE_LINK_RE.search(markdown_text):
        issues.append("Found raw note ID in link text; use '[**این کامنت**](URL#note_id)'.")

    if "| :--- |" in markdown_text:
        issues.append("Found left-aligned table separator '| :--- |'; use '| ---: |' inside RTL div.")

    for w_match in re.finditer(r"\{width=(\d+)\}", markdown_text):
        if int(w_match.group(1)) > 200:
            issues.append(f"Media width exceeds 200px: {w_match.group(0)}")

    if "###" not in markdown_text and "####" not in markdown_text:
        issues.append("Report is missing detailed sub-sections.")

    return issues


def _fmt_sec(ms: float) -> str:
    return f"{ms / 1000.0:.2f}s" if ms >= 1000.0 else f"{ms:.2f}ms"


@dataclass
class TestRunReportItem:
    """Structured per-test payload rendered individually inside the final GLFM report."""

    phase: str
    test_id: str
    title: str
    started_at: str = ""
    ended_at: str = ""
    metrics: Optional[K6SummaryMetrics] = None
    console_tail: str = ""
    stepped: Optional[SteppedAnalysisResult] = None
    grafana_image_links: List[tuple[str, str]] = field(default_factory=list)
    extra_note: str = ""


def _render_console_fallback(m: K6SummaryMetrics) -> str:
    err_pct = m.error_rate * 100.0
    return (
        f"http_reqs: {m.total_requests} ({m.rps:.2f}/s | {m.rpm:.2f} RPM)\n"
        f"http_req_failed: {err_pct:.2f}% ({m.failed_requests}/{m.total_requests})\n"
        f"http_req_duration: avg={_fmt_sec(m.avg_ms)} min={_fmt_sec(m.min_ms)} "
        f"med={_fmt_sec(m.med_ms)} max={_fmt_sec(m.max_ms)} "
        f"p(90)={_fmt_sec(m.p90_ms)} p(95)={_fmt_sec(m.p95_ms)}\n"
        f"http_req_sending: avg={_fmt_sec(m.sending_avg_ms)} min={_fmt_sec(m.sending_min_ms)} "
        f"med={_fmt_sec(m.sending_med_ms)} max={_fmt_sec(m.sending_max_ms)} "
        f"p(90)={_fmt_sec(m.sending_p90_ms)} p(95)={_fmt_sec(m.sending_p95_ms)}\n"
        f"http_req_waiting: avg={_fmt_sec(m.waiting_avg_ms)} min={_fmt_sec(m.waiting_min_ms)} "
        f"med={_fmt_sec(m.waiting_med_ms)} max={_fmt_sec(m.waiting_max_ms)} "
        f"p(90)={_fmt_sec(m.waiting_p90_ms)} p(95)={_fmt_sec(m.waiting_p95_ms)}\n"
        f"dropped_iterations: {m.dropped_iterations}"
    )


def _render_sla_table(m: K6SummaryMetrics, heading_col: str = "سنجه زمانی") -> str:
    return f"""<div dir="rtl" align="right">

| {heading_col} | کمینه (`min`) | میانه (`med`) | میانگین (`avg`) | صدک ۹۰ (`p90`) | صدک ۹۵ (`p95`) | بیشینه (`max`) |
| ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| **کل زمان درخواست (`duration`)** | مقدار `{_fmt_sec(m.min_ms)}` | مقدار `{_fmt_sec(m.med_ms)}` | مقدار `{_fmt_sec(m.avg_ms)}` | مقدار `{_fmt_sec(m.p90_ms)}` | مقدار `{_fmt_sec(m.p95_ms)}` | مقدار `{_fmt_sec(m.max_ms)}` |
| **سهم آپلود شبکه (`sending`)** | مقدار `{_fmt_sec(m.sending_min_ms)}` | مقدار `{_fmt_sec(m.sending_med_ms)}` | مقدار `{_fmt_sec(m.sending_avg_ms)}` | مقدار `{_fmt_sec(m.sending_p90_ms)}` | مقدار `{_fmt_sec(m.sending_p95_ms)}` | مقدار `{_fmt_sec(m.sending_max_ms)}` |
| **سهم پردازش سرور (`waiting`)** | مقدار `{_fmt_sec(m.waiting_min_ms)}` | مقدار `{_fmt_sec(m.waiting_med_ms)}` | مقدار `{_fmt_sec(m.waiting_avg_ms)}` | مقدار `{_fmt_sec(m.waiting_p90_ms)}` | مقدار `{_fmt_sec(m.waiting_p95_ms)}` | مقدار `{_fmt_sec(m.waiting_max_ms)}` |

</div>"""


def _render_stepped_details(stepped: Optional[SteppedAnalysisResult]) -> str:
    if not stepped or not stepped.steps:
        return ""
    rows = []
    for s in stepped.steps:
        sla_badge = "{+پاس+}" if s.sla_passed else "{-نقض SLA-}"
        rows.append(
            f"| پله {s.step_index} (`{s.target_vus}` کاربر) | `{s.req_count}` | `{s.actual_rpm:.1f}` (`{s.actual_rps:.2f}/s`) | "
            f"`{_fmt_sec(s.avg_ms)}` | `{_fmt_sec(s.p95_ms)}` | `{s.error_rate*100:.2f}%` | {sla_badge} |"
        )
    stepped_rows = "\n".join(rows)
    return f"""
---

<details dir="rtl" align="right">
<summary dir="rtl">مشاهده جدول تحلیل پله‌به‌پله آزمون افزایشی کاربران</summary>

<div dir="rtl" align="right">

| پله | کل درخواست‌ها | توان (`RPM` / `req/s`) | میانگین (`avg`) | صدک ۹۵ (`p95`) | نرخ خطا | وضعیت SLA |
| ---: | ---: | ---: | ---: | ---: | ---: | ---: |
{stepped_rows}

</div>

</details>"""


def _render_grafana_details(links: List[tuple[str, str]], summary_label: str) -> str:
    if not links:
        return ""
    imgs = " ".join(f"![{alt}]({url}){{width=200}}" for alt, url in links)
    return f"""
---

<details dir="rtl" align="right">
<summary dir="rtl">{summary_label}</summary>

<div align="center">

{imgs}

</div>

</details>"""


def build_final_stress_report(
    service_name: str,
    architecture_flavor: str,
    target_url: str,
    curl_masked: str,
    target_rpm: float,
    execution_timestamp: str,
    script_name: str,
    summary_run: K6SummaryMetrics,
    stepped: Optional[SteppedAnalysisResult] = None,
    grafana_notes: str = "تصاویر گرافانا در مرحله پایش بررسی و ضمیمه خواهند شد.",
    grafana_image_links: Optional[List[tuple[str, str]]] = None,
    previous_note_url: Optional[str] = None,
    previous_rpm: Optional[float] = None,
    raw_console_tail: str = "",
    test_runs: Optional[List[TestRunReportItem]] = None,
    precheck_runs: Optional[List[TestRunReportItem]] = None,
    grafana_resource_brief: str = "",
    sla_p95_ms: float = 3000.0,
) -> str:
    """Build a GLFM-compliant stress test report with full per-test outputs and executive summary."""
    err_pct = summary_run.error_rate * 100.0
    passed_sla = (summary_run.error_rate < 0.01) and (summary_run.p95_ms <= sla_p95_ms)
    target_met = passed_sla and (summary_run.rpm >= target_rpm)

    rpm_str = f"{summary_run.rpm:.2f}"
    rps_str = f"{summary_run.rps:.2f}"
    p95_str = _fmt_sec(summary_run.p95_ms)
    avg_str = _fmt_sec(summary_run.avg_ms)
    med_str = _fmt_sec(summary_run.med_ms)

    plateau_note = ""
    if stepped and stepped.max_observed_rpm > 0:
        plateau_note = f" (اوج اشباع در آزمون پله‌ای برابر با `{stepped.max_observed_rpm:.1f} RPM` معادل `{stepped.max_observed_rpm/60.0:.2f} req/s` ثبت شد)"

    if summary_run.error_rate < 0.01:
        sustained_bullet = (
            f"* **نرخ پایدار سرویس با منابع کنونی:** {{+{rpm_str} RPM معادل {rps_str} req/s+}} "
            f"(جمعاً `{summary_run.total_requests}` درخواست با {{+نرخ خطای {err_pct:.2f} درصد+}} و `dropped_iterations = {summary_run.dropped_iterations}`){plateau_note}؛ "
            f"{'نرخ هدف محصول محقق گردید.' if target_met else f'نرخ هدف ({target_rpm:.0f} RPM) با حفظ SLA هنوز محقق نشده است.'}"
        )
    else:
        sustained_bullet = (
            f"* **نرخ پایدار سرویس با منابع کنونی:** در سطح `{rpm_str} RPM` (`{rps_str} req/s`) "
            f"{{-نرخ خطای {err_pct:.2f} درصد مشاهده شد-}} و پایداری بدون خطا تایید نگردید."
        )

    p95_badge = f"{{+{p95_str}+}}" if summary_run.p95_ms <= sla_p95_ms else f"{{-{p95_str}-}}"
    latency_bullet = (
        f"* **زمان پاسخگویی تحت این فشار:** میانگین `avg = {avg_str}`، میانه `med = {med_str}` و صدک ۹۵ برابر با {p95_badge} ثبت گردید."
    )

    if stepped and stepped.steps:
        if stepped.candidate_rpm and stepped.candidate_rpm > 0:
            cand_rps = stepped.candidate_rpm / 60.0
            sla_limit_bullet = (
                f"* **حداکثر نرخ خدمات‌رسانی قبل از نقض استاندارد (`p95 < {sla_p95_ms/1000.0:.1f}s`):** "
                f"{{+{stepped.candidate_rpm:.1f} RPM معادل {cand_rps:.2f} req/s+}} (پله `{stepped.candidate_vus}` کاربر)."
            )
        else:
            first_p95 = _fmt_sec(stepped.steps[0].p95_ms)
            sla_limit_bullet = (
                f"* **حداکثر نرخ خدمات‌رسانی قبل از نقض استاندارد (`p95 < {sla_p95_ms/1000.0:.1f}s`):** "
                f"{{-0 req/s (نقض SLA در تمام پله‌ها حتی از پله 1 کاربر با صدک ۹۵ برابر {first_p95})-}}."
            )
    elif passed_sla:
        sla_limit_bullet = (
            f"* **حداکثر نرخ خدمات‌رسانی قبل از نقض استاندارد (`p95 < {sla_p95_ms/1000.0:.1f}s`):** "
            f"{{+{rpm_str} RPM معادل {rps_str} req/s+}} با رعایت کامل SLA تایید شد."
        )
    else:
        sla_limit_bullet = (
            f"* **حداکثر نرخ خدمات‌رسانی قبل از نقض استاندارد (`p95 < {sla_p95_ms/1000.0:.1f}s`):** "
            f"{{-تحت این فشار استاندارد زیر {sla_p95_ms/1000.0:.1f} ثانیه رعایت نشد (صدک ۹۵ برابر {p95_str})-}}."
        )

    if previous_note_url and previous_rpm:
        delta_pct = ((summary_run.rpm - previous_rpm) / previous_rpm) * 100.0
        sla_limit_bullet += (
            f" در مقایسه با سابقه قبلی در [**این کامنت**]({previous_note_url}) (`{previous_rpm:.1f} RPM`)، تغییر `{delta_pct:+.1f}%` ثبت شده است."
        )

    resource_summary_text = (grafana_resource_brief or grafana_notes).strip()
    resource_bullet = f"* **وضعیت منابع و یافته‌های گرافانا:** {resource_summary_text}"
    exec_summary = "\n".join([sustained_bullet, latency_bullet, sla_limit_bullet, resource_bullet])

    comparison_line = ""
    if previous_note_url and previous_rpm:
        delta_pct = ((summary_run.rpm - previous_rpm) / previous_rpm) * 100.0
        comparison_line = (
            f"* **مقایسه با سوابق قبلی:** در [**این کامنت**]({previous_note_url}) نرخ قبلی "
            f"`{previous_rpm:.1f} RPM` ثبت شده بود که در آزمون فعلی تغییر `{delta_pct:+.1f}%` مشاهده می‌شود.\n"
        )

    precheck_line = ""
    if precheck_runs:
        parts = []
        for pr in precheck_runs:
            if not pr.metrics:
                continue
            tm = f" (`{pr.started_at}`)" if pr.started_at else ""
            parts.append(
                f"{pr.title}{tm}: `{pr.metrics.total_requests}` درخواست، خطای `{pr.metrics.error_rate*100:.2f}%`، میانگین `{_fmt_sec(pr.metrics.avg_ms)}`"
            )
        if parts:
            precheck_line = "* **تست‌های پیش‌نیاز سلامت:** " + " | ".join(parts) + "\n"

    if test_runs:
        summary_rows: List[str] = []
        per_test_blocks: List[str] = []

        for idx, item in enumerate(test_runs, start=1):
            m = item.metrics
            if not m:
                continue
            item_err_pct = m.error_rate * 100.0
            item_ok = (m.error_rate < 0.01) and (m.p95_ms <= sla_p95_ms)
            sla_badge = "{+پاس+}" if item_ok else "{-نقض SLA-}"
            time_win = (
                f"`{item.started_at}` تا `{item.ended_at}`"
                if (item.started_at and item.ended_at)
                else (f"`{item.started_at}`" if item.started_at else f"`{execution_timestamp}`")
            )
            rate_col = f"`{m.rpm:.2f} RPM` (`{m.rps:.2f}/s`)"
            if item.stepped and item.stepped.max_observed_rpm > 0:
                rate_col = f"اوج `{item.stepped.max_observed_rpm:.1f} RPM` (`{item.stepped.max_observed_rpm/60.0:.2f}/s`)"

            summary_rows.append(
                f"| **{item.title}** | {time_win} | `{m.total_requests}` | `{item_err_pct:.2f}%` | "
                f"{rate_col} | `{_fmt_sec(m.avg_ms)}` | `{_fmt_sec(m.p95_ms)}` | {sla_badge} |"
            )

            console_body = (item.console_tail or "").strip() or _render_console_fallback(m)
            stepped_block = _render_stepped_details(item.stepped)
            grafana_block = _render_grafana_details(
                item.grafana_image_links,
                f"مشاهده نمودارهای گرافانا — {item.title}",
            )
            extra_bullet = f"\n* **نکته تکمیلی آزمون:** {item.extra_note}" if item.extra_note else ""

            per_test_blocks.append(f"""### آزمون {idx} — {item.title}

* **زمان شروع و پایان اجرا:** {time_win}
* **تروپوت و بررسی‌های منطقی:** `{m.total_requests}` درخواست با نرخ `{m.rpm:.2f} RPM` معادل `{m.rps:.2f} req/s`، نرخ خطای `{item_err_pct:.2f}%` و `dropped_iterations = {m.dropped_iterations}`{extra_bullet}

{_render_sla_table(m, f"سنجه زمانی (آزمون {idx})")}

---

<details dir="rtl" align="right">
<summary dir="rtl">مشاهده خروجی تمیز ترمینال آزمون {idx} ({item.title})</summary>

<div dir="ltr" align="left">

```text
{console_body}
```

</div>

</details>{stepped_block}{grafana_block}""")

        # Any remaining uploaded images not tied to a specific test render cleanly in the shared gallery
        attached_urls = {url for item in test_runs for _, url in item.grafana_image_links}
        unattached_links = [(alt, url) for alt, url in (grafana_image_links or []) if url not in attached_urls]
        shared_media = _render_grafana_details(
            unattached_links,
            "مشاهده سایر نمودارهای مانیتورینگ گرافانا برای کانتینرها",
        )

        summary_table = "\n".join(summary_rows)
        per_test_markdown = "\n\n---\n\n".join(per_test_blocks)
        body_sections = f"""## مشخصات و خلاصه آزمون‌های انجام‌شده

* **هدف آزمون:** سنجش پایداری و تعیین حداکثر نرخ گذردهی با حفظ SLA (`p95 < {sla_p95_ms/1000.0:.1f}s` و خطای زیر ۱٪؛ نرخ هدف `{target_rpm:.0f} RPM`)
* **اندپوینت هدف:** `{target_url}`
* **دوره زمانی گزارش و اسکریپت:** `{execution_timestamp}` | `{script_name}`
{precheck_line}{comparison_line}
<div dir="rtl" align="right">

| آزمون | زمان شروع و پایان | کل درخواست | نرخ خطا | توان (`RPM` / `req/s`) | میانگین (`avg`) | صدک ۹۵ (`p95`) | وضعیت SLA |
| ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
{summary_table}

</div>

---

{per_test_markdown}{shared_media}"""
    else:
        stepped_section = _render_stepped_details(stepped)
        media_block = _render_grafana_details(
            grafana_image_links or [],
            "مشاهده نمودارهای مانیتورینگ گرافانا برای کانتینرها",
        )
        console_text = raw_console_tail.strip() or _render_console_fallback(summary_run)
        body_sections = f"""## مشخصات آزمون

* **هدف آزمون:** سنجش پایداری و تعیین حداکثر نرخ گذردهی با حفظ SLA (`p95 < {sla_p95_ms/1000.0:.1f}s` و خطای زیر ۱٪؛ نرخ هدف `{target_rpm:.0f} RPM`)
* **اندپوینت هدف:** `{target_url}`
* **زمان اجرا:** `{execution_timestamp}`
* **اسکریپت اجراشده:** `{script_name}`

---

<details dir="rtl" align="right">
<summary dir="rtl">مشاهده خروجی کنسول و سنجه‌های خام آزمون</summary>

<div dir="ltr" align="left">

```text
{console_text}
```

</div>

</details>{stepped_section}

---

#### تحلیل تروپوت (`Throughput`)

* **کل درخواست‌ها و نرخ خطا:** مجموعاً `{summary_run.total_requests}` درخواست با نرخ خطای `{err_pct:.2f}%` (`{summary_run.failed_requests}` خطا) پردازش شد.
* **توان گذردهی پایدار:** نرخ میانگین برابر با `{rpm_str} RPM` معادل `{rps_str} req/s` ثبت گردید (`dropped_iterations = {summary_run.dropped_iterations}`).
{comparison_line}
#### بررسی زمان پاسخگویی و آستانه‌ها (`SLA`)

{_render_sla_table(summary_run)}{media_block}"""

    draft = f"""# سرویس هوش {service_name} ({architecture_flavor})

پیرو آزمون‌های تطبیقی کنترل کیفیت، نتایج ارزیابی کارایی و فشار سرویس در ادامه گزارش می‌گردد:

---

## 🎯 نتیجه‌گیری نهایی

{exec_summary}

---

<details dir="rtl" align="right">
<summary dir="rtl">مشاهده کد دستوری درخواست ارسالی برای سرویس</summary>

<div dir="ltr" align="left">

```bash
{curl_masked}
```

</div>

</details>

---

{body_sections}

---

#### تحلیل وضعیت منابع سرور (`CPU` و حافظه)

* **گزارش مانیتورینگ گرافانا:** {grafana_notes}

{DEFAULT_TAG_FOOTER}
"""
    return sanitize_glfm(draft)


def preview_and_verify_glfm(
    report_md: str,
    preview_path: Path,
    project_id: Optional[str] = None,
    verify_remote: bool = False,
) -> Dict[str, Any]:
    """Sanitize, validate locally, save preview file, and optionally verify via GitLab /api/v4/markdown."""
    cleaned = sanitize_glfm(report_md)
    violations = validate_glfm(cleaned)

    preview_path.parent.mkdir(parents=True, exist_ok=True)
    preview_path.write_text(cleaned, encoding="utf-8")

    remote_html_ok = None
    remote_error = None
    if verify_remote:
        try:
            client = GitLabClient()
            res = client.render_markdown(cleaned, project=project_id, gfm=True)
            html = res.get("html", "")
            remote_html_ok = bool(html) and ("<table" in html or "<details" in html)
        except Exception as exc:
            remote_html_ok = False
            remote_error = str(exc)

    return {
        "preview_path": str(preview_path),
        "sanitized_markdown": cleaned,
        "violations": violations,
        "remote_render_ok": remote_html_ok,
        "remote_error": remote_error,
    }

