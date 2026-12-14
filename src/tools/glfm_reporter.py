"""Deterministic GLFM Report Templates (Single / Master / Aborted), GLFMValidator, and GitLab Precheck."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Literal, Optional

from src.tools.gitlab_client import GitLabClient
from src.tools.k6_analyzer import K6SummaryMetrics, SteppedAnalysisResult
from src.tools.vm_runner import mask_sensitive_text


DEFAULT_TAG_FOOTER = "---\n\n> یادداشت ایجنت: همکاران مربوطه تگ شوند"

ReportKind = Literal["single", "master", "aborted"]

_DIFF_BLOCK_RE = re.compile(r"(\{\+[\s\S]*?\+\}|\{-[\s\S]*?-\})")
_BACKTICK_MENTION_RE = re.compile(r"`(@[A-Za-z0-9_.-]+)`")
_PERSIAN_ORDERED_RE = re.compile(r"(?m)^([ \t]*)([۰-۹]+)\.\s+")
_NUMERIC_NOTE_LINK_RE = re.compile(r"\[([^\]]*(?:#note_\d+|[\d۰-۹]{4,})[^\]]*)\]\((https?://[^\s)]+#note_\d+)\)")
_PERSIAN_CHAR_RE = re.compile(r"[\u0600-\u06FF]")
_PRIVATE_IP_RE = re.compile(
    r"\b(?:192\.168\.\d{1,3}\.\d{1,3}|10\.\d{1,3}\.\d{1,3}\.\d{1,3}|172\.(?:1[6-9]|2\d|3[01])\.\d{1,3}\.\d{1,3})\b"
)
_LOCAL_PATH_RE = re.compile(r"(?<!file://)(?:/home/[A-Za-z0-9_.@-]+/[^\s'\"`)]+|/Users/[A-Za-z0-9_.@-]+/[^\s'\"`)]+)")
_API_KEY_HEADER_RE = re.compile(r"(?i)((?:x-api-key|authorization)\s*[:=]\s*['\"]?(?:Bearer\s+)?)([A-Za-z0-9._-]{12,})(['\"]?)")
_CALLOUT_ONE_BLOCK_RE = re.compile(r"(?m)^(> \[!(?:NOTE|TIP|IMPORTANT|WARNING|CAUTION)\])\s*\n> (?!\s*$)(.+)$")
_TABLE_SEP_RE = re.compile(r"^\s*\|(?:\s*:?-{3,}:?\s*\|)+\s*$")
_TABLE_ROW_RE = re.compile(r"^\s*\|.*\|\s*$")

_PERSIAN_DIGITS_MAP = str.maketrans("۰۱۲۳۴۵۶۷۸۹", "0123456789")


def _clean_diff_inner(match: re.Match[str]) -> str:
    block = match.group(1)
    prefix, suffix = block[:2], block[-2:]
    inner = block[2:-2].replace("`", "").replace("**", "")
    return f"{prefix}{inner}{suffix}"


def _mask_privacy_patterns(text: str) -> str:
    masked = mask_sensitive_text(text)
    masked = _API_KEY_HEADER_RE.sub(r"\1<API_KEY>\3", masked)
    masked = _PRIVATE_IP_RE.sub("<INTERNAL_IP>", masked)
    masked = _LOCAL_PATH_RE.sub("/path/to/file", masked)
    return masked


def _classify_div(low_line: str) -> str:
    if 'dir="ltr"' in low_line:
        return "ltr"
    if 'dir="rtl"' in low_line:
        return "rtl"
    if 'align="center"' in low_line:
        return "center"
    return "other"


def _process_tables_rtl(text: str) -> str:
    """Fix table alignments (:--- -> ---:) and wrap bare Persian tables in RTL div outside code fences."""
    lines = text.splitlines()
    out: List[str] = []
    in_fence = False
    div_stack: List[str] = []
    i = 0

    while i < len(lines):
        ln = lines[i]
        stripped = ln.strip()
        if stripped.startswith("```"):
            in_fence = not in_fence
            out.append(ln)
            i += 1
            continue

        if not in_fence and i + 1 < len(lines) and _TABLE_ROW_RE.match(ln) and _TABLE_SEP_RE.match(lines[i + 1]):
            tbl_lines = [ln, lines[i + 1]]
            j = i + 2
            while j < len(lines) and _TABLE_ROW_RE.match(lines[j]):
                tbl_lines.append(lines[j])
                j += 1

            tbl_text = "\n".join(tbl_lines)
            if _PERSIAN_CHAR_RE.search(tbl_text):
                tbl_lines[1] = re.sub(r":?-{3,}:?", "---:", tbl_lines[1])
                tbl_lines[1] = re.sub(r"\|\s*---:\s*", "| ---: ", tbl_lines[1])
                if "rtl" not in div_stack:
                    out.append('<div dir="rtl" align="right" style="text-align: right;">')
                    out.append("")
                    out.extend(tbl_lines)
                    out.append("")
                    out.append("</div>")
                else:
                    out.extend(tbl_lines)
            else:
                out.extend(tbl_lines)
            i = j
            continue

        if not in_fence:
            low = stripped.lower()
            if "<div" in low and "</div>" not in low:
                div_stack.append(_classify_div(low))
            elif "</div>" in low and div_stack:
                div_stack.pop()
        out.append(ln)
        i += 1

    return "\n".join(out)


def _upgrade_details_and_code_blocks(text: str) -> str:
    """Normalize <details>/<summary> RTL attributes and ensure LTR wrappers around code blocks inside <details>."""
    lines = text.splitlines()
    out: List[str] = []
    details_depth = 0
    in_fence = False
    div_stack: List[str] = []
    auto_wrapped_fence = False

    for ln in lines:
        low = ln.strip().lower()
        if ln.strip().startswith("```"):
            if not in_fence and details_depth > 0 and "ltr" not in div_stack:
                out.append('<div dir="ltr" align="left">')
                out.append("")
                out.append(ln)
                in_fence = True
                auto_wrapped_fence = True
                continue
            elif in_fence and auto_wrapped_fence:
                out.append(ln)
                out.append("")
                out.append("</div>")
                in_fence = False
                auto_wrapped_fence = False
                continue
            in_fence = not in_fence
            out.append(ln)
            continue

        if not in_fence:
            if low.startswith("<details"):
                details_depth += 1
                out.append('<details dir="rtl" align="right" style="text-align: right;">')
                continue
            if low.startswith("<summary"):
                m = re.match(r"^\s*<summary[^>]*>(.*)</summary>\s*$", ln, flags=re.IGNORECASE)
                if m:
                    out.append(f'<summary dir="rtl" align="right" style="text-align: right;">{m.group(1).strip()}</summary>')
                else:
                    out.append(re.sub(r"<summary[^>]*>", '<summary dir="rtl" align="right" style="text-align: right;">', ln, flags=re.IGNORECASE))
                continue
            if low.startswith("</details>"):
                details_depth = max(0, details_depth - 1)
                out.append("</details>")
                continue
            if "<div" in low and "</div>" not in low:
                div_stack.append(_classify_div(low))
            elif "</div>" in low and div_stack:
                div_stack.pop()

        out.append(ln)

    return "\n".join(out)


class GLFMValidator:
    """Deterministic sanitizer, rule validator, and GitLab HTML verifier for GLFM stress-test reports."""

    @classmethod
    def sanitize(cls, markdown_text: str) -> str:
        """Apply deterministic GLFM & privacy fixes without relying solely on LLM output."""
        text = _mask_privacy_patterns(markdown_text)

        # 1) Plain-text-only inside {+...+} and {-...-}
        text = _DIFF_BLOCK_RE.sub(_clean_diff_inner, text)

        # 2) Strip backticks around @username mentions so GitLab notifications fire
        text = _BACKTICK_MENTION_RE.sub(r"\1", text)

        # 3) Normalize numeric comment link display text -> [**این کامنت**](URL#note_id)
        text = _NUMERIC_NOTE_LINK_RE.sub(r"[**این کامنت**](\2)", text)

        # 4) Convert Persian ordered-list numerals to ASCII digits
        text = _PERSIAN_ORDERED_RE.sub(lambda m: f"{m.group(1)}{m.group(2).translate(_PERSIAN_DIGITS_MAP)}. ", text)

        # 5) Enforce two-block RTL Callout syntax (> [!TYPE]\n>\n\n> ...)
        text = _CALLOUT_ONE_BLOCK_RE.sub(r"\1\n>\n\n> \2", text)

        # 6) Enforce RTL alignment/wrappers on Persian tables and <details>/<summary>
        text = _process_tables_rtl(text)
        text = _upgrade_details_and_code_blocks(text)

        # 7) Ensure blank lines around --- before/after ## 🎯 نتیجه‌گیری نهایی
        text = re.sub(
            r"---\s*\n(## 🎯 نتیجه‌گیری نهایی[^\n]*)\n",
            r"---\n\n\1\n\n",
            text,
        )
        text = re.sub(r"\n{3,}", "\n\n", text)
        return text.strip() + "\n"

    @classmethod
    def validate(cls, markdown_text: str) -> List[str]:
        """Return a list of GLFM/privacy/structural rule violations (empty list = compliant)."""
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

        if _CALLOUT_ONE_BLOCK_RE.search(markdown_text):
            issues.append("Found single-block GitLab Callout; must separate badge and Persian body with '>\\n\\n> '.")

        if _PRIVATE_IP_RE.search(markdown_text):
            issues.append("Privacy violation: unmasked private RFC1918 IP address detected.")

        if _LOCAL_PATH_RE.search(markdown_text):
            issues.append("Privacy violation: unmasked local home directory path detected.")

        if _API_KEY_HEADER_RE.search(markdown_text):
            issues.append("Security violation: unmasked API key/Bearer token detected.")

        for w_match in re.finditer(r"\{width=(\d+)\}", markdown_text):
            if int(w_match.group(1)) > 200:
                issues.append(f"Media width exceeds 200px: {w_match.group(0)}")

        # Structural line-by-line pass (outside code fences) for tables, <details>, <summary>, and <div align="center">
        lines = markdown_text.splitlines()
        in_fence = False
        div_stack: List[str] = []
        details_depth = 0
        open_details = 0
        close_details = 0
        center_has_image = False
        center_saw_blank_after_img = False

        for idx, ln in enumerate(lines):
            stripped = ln.strip()
            low = stripped.lower()
            if stripped.startswith("```"):
                if not in_fence and details_depth > 0 and "ltr" not in div_stack:
                    issues.append(f"Line {idx + 1}: Fenced code block inside <details> must be wrapped in '<div dir=\"ltr\" align=\"left\">'.")
                in_fence = not in_fence
                continue
            if in_fence:
                continue

            if "<div" in low and "</div>" not in low:
                kind = _classify_div(low)
                div_stack.append(kind)
                if kind == "center":
                    center_has_image = False
                    center_saw_blank_after_img = False
            elif "</div>" in low and div_stack:
                popped = div_stack.pop()
                if popped == "center":
                    center_has_image = False
                    center_saw_blank_after_img = False

            if "center" in div_stack:
                if "![" in stripped:
                    if center_has_image and center_saw_blank_after_img:
                        issues.append(f"Line {idx + 1}: Media items inside <div align=\"center\"> must not have blank lines between them.")
                    center_has_image = True
                    center_saw_blank_after_img = False
                elif not stripped and center_has_image:
                    center_saw_blank_after_img = True

            if low.startswith("<details"):
                open_details += 1
                if 'dir="rtl"' not in low or 'align="right"' not in low:
                    issues.append(f"Line {idx + 1}: <details> tag must include dir=\"rtl\" and align=\"right\".")
                if details_depth == 0:
                    prev_nonblank = next((lines[k].strip() for k in range(idx - 1, -1, -1) if lines[k].strip()), "")
                    if prev_nonblank != "---":
                        issues.append(f"Line {idx + 1}: Top-level <details> must be preceded by '---'.")
                details_depth += 1
            elif low.startswith("</details>"):
                close_details += 1
                details_depth = max(0, details_depth - 1)
                if details_depth == 0:
                    next_nonblank = next((lines[k].strip() for k in range(idx + 1, len(lines)) if lines[k].strip()), "")
                    if next_nonblank != "---":
                        issues.append(f"Line {idx + 1}: Top-level </details> must be followed by '---'.")
            elif low.startswith("<summary"):
                if 'dir="rtl"' not in low:
                    issues.append(f"Line {idx + 1}: <summary> tag must include dir=\"rtl\".")

            if _TABLE_SEP_RE.match(ln):
                if ":---" in ln:
                    issues.append(f"Line {idx + 1}: Found left-aligned table separator ':---'; use '| ---: |' inside RTL div.")
                header_ln = lines[idx - 1] if idx > 0 else ""
                if _PERSIAN_CHAR_RE.search(header_ln) and "rtl" not in div_stack:
                    issues.append(f"Line {idx + 1}: Persian Markdown table must be wrapped inside '<div dir=\"rtl\" align=\"right\">'.")

        if open_details != close_details:
            issues.append(f"Unbalanced <details> tags: {open_details} opened vs {close_details} closed.")

        if "###" not in markdown_text and "####" not in markdown_text:
            issues.append("Report is missing detailed sub-sections.")

        return issues

    @classmethod
    def verify_rendered_html(cls, html: str) -> List[str]:
        """Validate rendered HTML from GitLab POST /api/v4/markdown for tag balance and unrendered markdown leaks."""
        errs: List[str] = []
        if not html or not html.strip():
            return ["Empty HTML returned from GitLab markdown API."]
        open_d = len(re.findall(r"<details\b", html, flags=re.IGNORECASE))
        close_d = len(re.findall(r"</details>", html, flags=re.IGNORECASE))
        if open_d != close_d:
            errs.append(f"Unbalanced rendered <details> tags in GitLab HTML ({open_d} vs {close_d}).")
        if "<table" not in html and "<details" not in html:
            errs.append("Rendered HTML is missing expected structured <table> or <details> elements.")

        prose_only = re.sub(r"<pre[\s\S]*?</pre>", "", html, flags=re.IGNORECASE)
        prose_only = re.sub(r"<code[\s\S]*?</code>", "", prose_only, flags=re.IGNORECASE)
        if "```" in prose_only:
            errs.append("Raw fenced code delimiter '```' leaked into rendered HTML.")
        if re.search(r"\|\s*:?-{3,}:?\s*\|", prose_only):
            errs.append("Raw Markdown table delimiter leaked into rendered HTML.")
        if "{+" in prose_only or "+}" in prose_only or "{-" in prose_only or "-}" in prose_only:
            errs.append("Unrendered diff highlight marker ({+ / {-) leaked into rendered HTML.")
        return errs


def sanitize_glfm(markdown_text: str) -> str:
    """Backward-compatible wrapper around GLFMValidator.sanitize()."""
    return GLFMValidator.sanitize(markdown_text)


def validate_glfm(markdown_text: str) -> List[str]:
    """Backward-compatible wrapper around GLFMValidator.validate()."""
    return GLFMValidator.validate(markdown_text)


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
    failure_timeline: List[Dict[str, str]] = field(default_factory=list)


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
    expected_row = ""
    if m.error_rate > 0 and m.expected_p95_ms > 0:
        expected_row = (
            f"\n| **پاسخ‌های موفق (`expected_response:true`)** | مقدار `{_fmt_sec(m.expected_min_ms)}` | مقدار `{_fmt_sec(m.expected_med_ms)}` | "
            f"مقدار `{_fmt_sec(m.expected_avg_ms)}` | مقدار `{_fmt_sec(m.expected_p90_ms)}` | مقدار `{_fmt_sec(m.expected_p95_ms)}` | مقدار `{_fmt_sec(m.expected_max_ms)}` |"
        )
    return f"""<div dir="rtl" align="right" style="text-align: right;">

| {heading_col} | کمینه (`min`) | میانه (`med`) | میانگین (`avg`) | صدک ۹۰ (`p90`) | صدک ۹۵ (`p95`) | بیشینه (`max`) |
| ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| **کل زمان درخواست (`duration`)** | مقدار `{_fmt_sec(m.min_ms)}` | مقدار `{_fmt_sec(m.med_ms)}` | مقدار `{_fmt_sec(m.avg_ms)}` | مقدار `{_fmt_sec(m.p90_ms)}` | مقدار `{_fmt_sec(m.p95_ms)}` | مقدار `{_fmt_sec(m.max_ms)}` |{expected_row}
| **سهم آپلود شبکه (`sending`)** | مقدار `{_fmt_sec(m.sending_min_ms)}` | مقدار `{_fmt_sec(m.sending_med_ms)}` | مقدار `{_fmt_sec(m.sending_avg_ms)}` | مقدار `{_fmt_sec(m.sending_p90_ms)}` | مقدار `{_fmt_sec(m.sending_p95_ms)}` | مقدار `{_fmt_sec(m.sending_max_ms)}` |
| **سهم پردازش سرور (`waiting`)** | مقدار `{_fmt_sec(m.waiting_min_ms)}` | مقدار `{_fmt_sec(m.waiting_med_ms)}` | مقدار `{_fmt_sec(m.waiting_avg_ms)}` | مقدار `{_fmt_sec(m.waiting_p90_ms)}` | مقدار `{_fmt_sec(m.waiting_p95_ms)}` | مقدار `{_fmt_sec(m.waiting_max_ms)}` |

</div>"""


def _render_stepped_details(stepped: Optional[SteppedAnalysisResult], wrap_hr: bool = True) -> str:
    if not stepped or not stepped.steps:
        return ""
    rows = []
    for s in stepped.steps:
        sla_badge = "{+پاس+}" if s.sla_passed else "{-نقض SLA-}"
        rows.append(
            f"| پله {s.step_index} (`{s.target_vus}` کاربر) | تعداد `{s.req_count}` | نرخ `{s.actual_rpm:.1f}` (`{s.actual_rps:.2f}/s`) | "
            f"زمان `{_fmt_sec(s.avg_ms)}` | زمان `{_fmt_sec(s.p95_ms)}` | نرخ `{s.error_rate*100:.2f}%` | {sla_badge} |"
        )
    stepped_rows = "\n".join(rows)
    hr = "\n---\n\n" if wrap_hr else "\n"
    return f"""{hr}<details dir="rtl" align="right" style="text-align: right;">
<summary dir="rtl" align="right" style="text-align: right;">مشاهده جدول تحلیل پله‌به‌پله آزمون افزایشی کاربران</summary>

<div dir="rtl" align="right" style="text-align: right;">

| پله | کل درخواست‌ها | توان (`RPM` / `req/s`) | میانگین (`avg`) | صدک ۹۵ (`p95`) | نرخ خطا | وضعیت SLA |
| ---: | ---: | ---: | ---: | ---: | ---: | ---: |
{stepped_rows}

</div>

</details>"""


def _render_grafana_details(links: List[tuple[str, str]], summary_label: str, wrap_hr: bool = True) -> str:
    if not links:
        return ""
    imgs = " ".join(f"![{alt}]({url}){{width=200}}" for alt, url in links)
    hr = "\n---\n\n" if wrap_hr else "\n"
    return f"""{hr}<details dir="rtl" align="right" style="text-align: right;">
<summary dir="rtl" align="right" style="text-align: right;">{summary_label}</summary>

<div dir="rtl" align="right" style="text-align: right;">

<div align="center">

{imgs}

</div>

</div>

</details>"""


def _render_curl_details(curl_masked: str) -> str:
    return f"""<details dir="rtl" align="right" style="text-align: right;">
<summary dir="rtl" align="right" style="text-align: right;">مشاهده کد دستوری نمونه درخواست ارسالی برای سرویس</summary>

<div dir="rtl" align="right" style="text-align: right;">

<div dir="ltr" align="left">

```bash
{curl_masked}
```

</div>

</div>

</details>"""


def _build_common_summary_context(
    summary_run: K6SummaryMetrics,
    stepped: Optional[SteppedAnalysisResult],
    target_rpm: float,
    sla_p95_ms: float,
    previous_note_url: Optional[str],
    previous_rpm: Optional[float],
    grafana_notes: str,
    grafana_resource_brief: str,
    skip_grafana: bool,
    active_workers: Optional[int],
    infra_notes: str,
    status: str = "COMPLETED",
    error_message: str = "",
) -> Dict[str, Any]:
    err_pct = summary_run.error_rate * 100.0
    eff_p95_ms = summary_run.expected_p95_ms if (summary_run.error_rate > 0 and summary_run.expected_p95_ms > 0) else summary_run.p95_ms
    eff_avg_ms = summary_run.expected_avg_ms if (summary_run.error_rate > 0 and summary_run.expected_avg_ms > 0) else summary_run.avg_ms
    eff_med_ms = summary_run.expected_med_ms if (summary_run.error_rate > 0 and summary_run.expected_med_ms > 0) else summary_run.med_ms
    p95_str = _fmt_sec(eff_p95_ms)
    avg_str = _fmt_sec(eff_avg_ms)
    med_str = _fmt_sec(eff_med_ms)
    passed_sla = (summary_run.error_rate < 0.01) and (eff_p95_ms <= sla_p95_ms)
    target_met = passed_sla and (summary_run.rpm >= target_rpm)

    rpm_str = f"{summary_run.rpm:.2f}"
    rps_str = f"{summary_run.rps:.2f}"
    plateau_note = ""
    if stepped and stepped.max_observed_rpm > 0:
        plateau_note = f" (اوج اشباع در آزمون پله‌ای برابر با `{stepped.max_observed_rpm:.1f} RPM` معادل `{stepped.max_observed_rpm/60.0:.2f} req/s` ثبت شد)"

    if summary_run.error_rate < 0.01 and status != "BLOCKED":
        sustained_bullet = (
            f"* **نرخ پایدار سرویس با منابع کنونی:** {{+{rpm_str} RPM معادل {rps_str} req/s+}} "
            f"(جمعاً `{summary_run.total_requests}` درخواست با {{+نرخ خطای {err_pct:.2f} درصد+}} و `dropped_iterations = {summary_run.dropped_iterations}`){plateau_note}؛ "
            f"{'نرخ هدف محصول محقق گردید.' if target_met else f'نرخ هدف ({target_rpm:.0f} RPM) با حفظ SLA هنوز محقق نشده است.'}"
        )
    else:
        reason_clean = (error_message or "خطا یا ناپایداری در مراحل آزمون").replace("`", "").replace("**", "")
        sustained_bullet = (
            f"* **نرخ پایدار سرویس با منابع کنونی:** در سطح `{rpm_str} RPM` (`{rps_str} req/s`) "
            f"{{-نرخ خطای {err_pct:.2f} درصد و توقف به دلیل {reason_clean}-}}؛ پایداری بدون خطا تایید نگردید."
        )

    p95_badge = f"{{+{p95_str}+}}" if eff_p95_ms <= sla_p95_ms else f"{{-{p95_str}-}}"
    ok_scope = " (درخواست‌های موفق `expected_response:true`)" if (summary_run.error_rate > 0 and summary_run.expected_p95_ms > 0) else ""
    latency_bullet = (
        f"* **زمان پاسخگویی تحت این فشار{ok_scope}:** میانگین `avg = {avg_str}`، میانه `med = {med_str}` و صدک ۹۵ برابر با {p95_badge} ثبت گردید."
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

    comparison_clause = ""
    comparison_line = ""
    if previous_note_url and previous_rpm:
        delta_pct = ((summary_run.rpm - previous_rpm) / previous_rpm) * 100.0
        comparison_clause = (
            f" در مقایسه با سابقه قبلی در [**این کامنت**]({previous_note_url}) (`{previous_rpm:.1f} RPM`)، تغییر `{delta_pct:+.1f}%` ثبت شده است."
        )
        sla_limit_bullet += comparison_clause
        comparison_line = (
            f"* **مقایسه با سوابق قبلی:** در [**این کامنت**]({previous_note_url}) نرخ قبلی "
            f"`{previous_rpm:.1f} RPM` ثبت شده بود که در آزمون فعلی تغییر `{delta_pct:+.1f}%` مشاهده می‌شود.\n"
        )

    infra_summary_bits: List[str] = []
    if active_workers is not None:
        infra_summary_bits.append(f"`{active_workers}` ورکر فعال")
    if infra_notes.strip():
        infra_summary_bits.append(infra_notes.strip())
    infra_line = (
        "* **پیکربندی و نکات زیرساختی سرویس:** " + " | ".join(infra_summary_bits) + "\n"
        if infra_summary_bits
        else ""
    )

    if skip_grafana:
        resource_summary_text = "پایش گرافانا در این آزمون غیرفعال بوده و تحلیل صرفاً بر پایه سنجه‌های کلاینت k6 انجام شده است."
        if infra_summary_bits:
            resource_summary_text += f" (مشخصات ثبت‌شده: {', '.join(infra_summary_bits)})"
    else:
        resource_summary_text = (grafana_resource_brief or grafana_notes).strip()

    resource_bullet = f"* **وضعیت منابع و یافته‌های گرافانا:** {resource_summary_text}"
    exec_summary = "\n".join([sustained_bullet, latency_bullet, sla_limit_bullet, resource_bullet])

    return {
        "err_pct": err_pct,
        "passed_sla": passed_sla,
        "target_met": target_met,
        "rpm_str": rpm_str,
        "rps_str": rps_str,
        "p95_str": p95_str,
        "avg_str": avg_str,
        "med_str": med_str,
        "exec_summary": exec_summary,
        "infra_line": infra_line,
        "comparison_line": comparison_line,
        "resource_summary_text": resource_summary_text,
    }


def _render_precheck_line(precheck_runs: Optional[List[TestRunReportItem]]) -> str:
    if not precheck_runs:
        return ""
    parts = []
    for pr in precheck_runs:
        if not pr.metrics:
            continue
        tm = f" (`{pr.started_at}`)" if pr.started_at else ""
        parts.append(
            f"{pr.title}{tm}: `{pr.metrics.total_requests}` درخواست، خطای `{pr.metrics.error_rate*100:.2f}%`، میانگین `{_fmt_sec(pr.metrics.avg_ms)}`"
        )
    return ("* **تست‌های پیش‌نیاز سلامت:** " + " | ".join(parts) + "\n") if parts else ""


def build_single_test_report(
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
    skip_grafana: bool = False,
    active_workers: Optional[int] = None,
    infra_notes: str = "",
) -> str:
    """Template (A): Focused single-scenario stress/load report (Smoke / Constant / Arrival-Rate / Stepped)."""
    ctx = _build_common_summary_context(
        summary_run=summary_run,
        stepped=stepped,
        target_rpm=target_rpm,
        sla_p95_ms=sla_p95_ms,
        previous_note_url=previous_note_url,
        previous_rpm=previous_rpm,
        grafana_notes=grafana_notes,
        grafana_resource_brief=grafana_resource_brief,
        skip_grafana=skip_grafana,
        active_workers=active_workers,
        infra_notes=infra_notes,
    )
    main_item = test_runs[0] if test_runs else None
    item_metrics = main_item.metrics if (main_item and main_item.metrics) else summary_run
    item_stepped = (main_item.stepped if main_item else None) or stepped
    item_links = (main_item.grafana_image_links if main_item and main_item.grafana_image_links else None) or (grafana_image_links or [])
    time_win = (
        f"`{main_item.started_at}` تا `{main_item.ended_at}`"
        if (main_item and main_item.started_at and main_item.ended_at)
        else (f"`{main_item.started_at}`" if (main_item and main_item.started_at) else f"`{execution_timestamp}`")
    )
    console_text = (
        (main_item.console_tail.strip() if main_item else "")
        or raw_console_tail.strip()
        or _render_console_fallback(item_metrics)
    )
    precheck_line = _render_precheck_line(precheck_runs)
    stepped_section = _render_stepped_details(item_stepped)
    media_block = "" if skip_grafana else _render_grafana_details(
        item_links,
        "مشاهده نمودارهای مانیتورینگ گرافانا برای کانتینرها",
    )
    title_suffix = f" — {main_item.title}" if (main_item and main_item.title) else ""

    draft = f"""# ⚡ گزارش تست فشار سرویس هوش {service_name} ({architecture_flavor}{title_suffix})

پیرو آزمون‌های کنترل کیفیت، نتایج ارزیابی کارایی و فشار سرویس در ادامه گزارش می‌گردد:

---

## 🎯 نتیجه‌گیری نهایی

{ctx['exec_summary']}

---

{_render_curl_details(curl_masked)}

---

## 📋 مشخصات آزمون

* **هدف آزمون:** سنجش پایداری و تعیین حداکثر نرخ گذردهی با حفظ SLA (`p95 < {sla_p95_ms/1000.0:.1f}s` و خطای زیر ۱٪؛ نرخ هدف `{target_rpm:.0f} RPM`)
* **اندپوینت هدف:** `{target_url}`
* **زمان اجرا:** {time_win}
* **اسکریپت اجراشده:** `{script_name}`
{ctx['infra_line']}{precheck_line}
---

<details dir="rtl" align="right" style="text-align: right;">
<summary dir="rtl" align="right" style="text-align: right;">مشاهده خروجی تمیز ترمینال و سنجه‌های نهایی آزمون</summary>

<div dir="rtl" align="right" style="text-align: right;">

<div dir="ltr" align="left">

```text
{console_text}
```

</div>

</div>

</details>{stepped_section}

---

#### 📈 تحلیل تروپوت (`Throughput`)

* **کل درخواست‌ها و نرخ خطا:** مجموعاً `{item_metrics.total_requests}` درخواست با نرخ خطای `{item_metrics.error_rate*100:.2f}%` (`{item_metrics.failed_requests}` خطا) پردازش شد.
* **توان گذردهی پایدار:** نرخ میانگین برابر با `{item_metrics.rpm:.2f} RPM` معادل `{item_metrics.rps:.2f} req/s` ثبت گردید (`dropped_iterations = {item_metrics.dropped_iterations}`).
{ctx['comparison_line']}
#### ⏱️ بررسی زمان پاسخگویی و آستانه‌های کیفی (`SLA`)

{_render_sla_table(item_metrics)}{media_block}

---

#### 🖥️ تحلیل وضعیت منابع سرور (`CPU` و حافظه)

* **گزارش مانیتورینگ گرافانا:** {ctx['resource_summary_text'] if skip_grafana else grafana_notes}

{DEFAULT_TAG_FOOTER}
"""
    return GLFMValidator.sanitize(draft)


def build_master_suite_report(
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
    test_runs: Optional[List[TestRunReportItem]] = None,
    precheck_runs: Optional[List[TestRunReportItem]] = None,
    grafana_resource_brief: str = "",
    sla_p95_ms: float = 3000.0,
    skip_grafana: bool = False,
    active_workers: Optional[int] = None,
    infra_notes: str = "",
) -> str:
    """Template (B): Multi-phase Master Report with ASCII narrative steps, RTL matrix table, and Nested <details>."""
    items = [t for t in (test_runs or []) if t.metrics]
    ctx = _build_common_summary_context(
        summary_run=summary_run,
        stepped=stepped,
        target_rpm=target_rpm,
        sla_p95_ms=sla_p95_ms,
        previous_note_url=previous_note_url,
        previous_rpm=previous_rpm,
        grafana_notes=grafana_notes,
        grafana_resource_brief=grafana_resource_brief,
        skip_grafana=skip_grafana,
        active_workers=active_workers,
        infra_notes=infra_notes,
    )
    precheck_line = _render_precheck_line(precheck_runs)

    narrative_lines: List[str] = []
    summary_rows: List[str] = []
    nested_blocks: List[str] = []

    for idx, item in enumerate(items, start=1):
        m = item.metrics
        assert m is not None
        item_err_pct = m.error_rate * 100.0
        item_ok = (m.error_rate < 0.01) and (m.p95_ms <= sla_p95_ms)
        sla_badge = "{+پاس+}" if item_ok else "{-نقض SLA-}"
        time_win = (
            f"`{item.started_at}` تا `{item.ended_at}`"
            if (item.started_at and item.ended_at)
            else (f"`{item.started_at}`" if item.started_at else f"`{execution_timestamp}`")
        )
        rate_col = f"نرخ `{m.rpm:.2f} RPM` (`{m.rps:.2f}/s`)"
        if item.stepped and item.stepped.max_observed_rpm > 0:
            rate_col = f"اوج `{item.stepped.max_observed_rpm:.1f} RPM` (`{item.stepped.max_observed_rpm/60.0:.2f}/s`)"

        narrative_lines.append(
            f"{idx}. **{item.title}:** مجموعاً `{m.total_requests}` درخواست با نرخ خطای `{item_err_pct:.2f}%`، "
            f"توان `{m.rpm:.2f} RPM` (`{m.rps:.2f} req/s`) و صدک ۹۵ برابر `{_fmt_sec(m.p95_ms)}` ثبت شد."
        )
        summary_rows.append(
            f"| **{item.title}** | {time_win} | تعداد `{m.total_requests}` | نرخ `{item_err_pct:.2f}%` | "
            f"{rate_col} | زمان `{_fmt_sec(m.avg_ms)}` | زمان `{_fmt_sec(m.p95_ms)}` | زمان `{_fmt_sec(m.max_ms)}` | {sla_badge} |"
        )

        console_body = (item.console_tail or "").strip() or _render_console_fallback(m)
        stepped_block = _render_stepped_details(item.stepped, wrap_hr=False)
        grafana_block = "" if skip_grafana else _render_grafana_details(
            item.grafana_image_links,
            "مشاهده نمودارهای مانیتورینگ گرافانا برای این آزمون",
            wrap_hr=False,
        )
        extra_bullet = f"\n* **نکته تکمیلی آزمون:** {item.extra_note}" if item.extra_note else ""

        nested_blocks.append(f"""<details dir="rtl" align="right" style="text-align: right;">
<summary dir="rtl" align="right" style="text-align: right;">آزمون {idx} — {item.title} با وضعیت گزارش‌شده</summary>

<div dir="rtl" align="right" style="text-align: right;">

### آزمون {idx} — {item.title}

* **زمان شروع و پایان اجرا:** {time_win}
* **تروپوت و بررسی‌های منطقی:** `{m.total_requests}` درخواست با نرخ `{m.rpm:.2f} RPM` معادل `{m.rps:.2f} req/s`، نرخ خطای `{item_err_pct:.2f}%` و `dropped_iterations = {m.dropped_iterations}`{extra_bullet}

{_render_sla_table(m, f"سنجه زمانی (آزمون {idx})")}

<details dir="rtl" align="right" style="text-align: right;">
<summary dir="rtl" align="right" style="text-align: right;">مشاهده خروجی تمیز ترمینال آزمون {idx} در گزارش</summary>

<div dir="rtl" align="right" style="text-align: right;">

<div dir="ltr" align="left">

```text
{console_body}
```

</div>

</div>

</details>
{stepped_block}{grafana_block}

</div>

</details>""")

    attached_urls = {url for item in items for _, url in item.grafana_image_links}
    unattached_links = [(alt, url) for alt, url in (grafana_image_links or []) if url not in attached_urls]
    shared_media = "" if skip_grafana else _render_grafana_details(
        unattached_links,
        "مشاهده سایر نمودارهای مانیتورینگ گرافانا برای کانتینرها",
    )

    sla_callout = ""
    if not ctx["passed_sla"]:
        sla_callout = (
            f"\n> [!WARNING]\n>\n\n> **هشدار عبور از مرز تاخیر استاندارد:** "
            f"{{-در فشار اعمال‌شده صدک ۹۵ زمان پاسخگویی به {ctx['p95_str']} رسید و بالاتر از سقف مجاز {sla_p95_ms/1000.0:.1f} ثانیه ثبت شد-}}\n"
        )

    draft = f"""# ⚡ گزارش جامع تست‌های فشار سرویس هوش {service_name} ({architecture_flavor})

پیرو آزمون‌های تطبیقی کنترل کیفیت در مراحل متوالی، نتایج ارزیابی کارایی، سقف توان و پایداری سرویس در ادامه گزارش می‌گردد:

---

## 🎯 نتیجه‌گیری نهایی

{ctx['exec_summary']}

---

{_render_curl_details(curl_masked)}

---

## 📊 مشخصات و خلاصه روند آزمون‌های انجام‌شده

* **هدف آزمون:** سنجش پایداری و تعیین حداکثر نرخ گذردهی با حفظ SLA (`p95 < {sla_p95_ms/1000.0:.1f}s` و خطای زیر ۱٪؛ نرخ هدف `{target_rpm:.0f} RPM`)
* **اندپوینت هدف:** `{target_url}`
* **دوره زمانی گزارش و اسکریپت:** `{execution_timestamp}` | `{script_name}`
{ctx['infra_line']}{precheck_line}{ctx['comparison_line']}
{chr(10).join(narrative_lines)}

<div dir="rtl" align="right" style="text-align: right;">

| آزمون | زمان شروع و پایان | کل درخواست | نرخ خطا | توان (`RPM` / `req/s`) | میانگین (`avg`) | صدک ۹۵ (`p95`) | بیشینه (`max`) | وضعیت SLA |
| ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
{chr(10).join(summary_rows)}

</div>

---

## 📂 جزئیات کامل آزمون‌ها، جداول زمانی، خروجی ترمینال و گرافانا

---

<details dir="rtl" align="right" style="text-align: right;">
<summary dir="rtl" align="right" style="text-align: right;">مشاهده جزئیات تودرتو برای تمام آزمون‌های انجام‌شده و خروجی‌های ترمینال</summary>

<div dir="rtl" align="right" style="text-align: right;">

{chr(10).join(nested_blocks)}

</div>

</details>{shared_media}

---

#### 🖥️ تحلیل وضعیت منابع سرور (`CPU` و حافظه)

* **گزارش مانیتورینگ گرافانا:** {ctx['resource_summary_text'] if skip_grafana else grafana_notes}
{sla_callout}
{DEFAULT_TAG_FOOTER}
"""
    return GLFMValidator.sanitize(draft)


def build_aborted_blocked_report(
    service_name: str,
    architecture_flavor: str,
    target_url: str,
    curl_masked: str,
    target_rpm: float,
    execution_timestamp: str,
    script_name: str,
    summary_run: K6SummaryMetrics,
    grafana_notes: str = "آزمون پیش از ورود به مرحله پایش گرافانا متوقف گردید.",
    grafana_resource_brief: str = "",
    grafana_image_links: Optional[List[tuple[str, str]]] = None,
    error_message: str = "",
    previous_note_url: Optional[str] = None,
    previous_rpm: Optional[float] = None,
    raw_console_tail: str = "",
    test_runs: Optional[List[TestRunReportItem]] = None,
    precheck_runs: Optional[List[TestRunReportItem]] = None,
    sla_p95_ms: float = 3000.0,
    skip_grafana: bool = False,
    active_workers: Optional[int] = None,
    infra_notes: str = "",
) -> str:
    """Template (C): Report for BLOCKED or early-aborted runs (abortOnFail / HTTP 5xx / probe failure)."""
    items = [t for t in (test_runs or []) if t.metrics] or [t for t in (precheck_runs or []) if t.metrics]
    ctx = _build_common_summary_context(
        summary_run=summary_run,
        stepped=None,
        target_rpm=target_rpm,
        sla_p95_ms=sla_p95_ms,
        previous_note_url=previous_note_url,
        previous_rpm=previous_rpm,
        grafana_notes=grafana_notes,
        grafana_resource_brief=grafana_resource_brief,
        skip_grafana=skip_grafana,
        active_workers=active_workers,
        infra_notes=infra_notes,
        status="BLOCKED",
        error_message=error_message,
    )
    clean_reason = (error_message or "توقف اضطراری در اجرای آزمون به دلیل نقض خطای مجاز یا کندی شدید").replace("`", "").replace("**", "")

    rows: List[str] = []
    detail_blocks: List[str] = []
    for idx, item in enumerate(items, start=1):
        m = item.metrics
        assert m is not None
        err_pct = m.error_rate * 100.0
        time_win = (
            f"`{item.started_at}` تا `{item.ended_at}`"
            if (item.started_at and item.ended_at)
            else (f"`{item.started_at}`" if item.started_at else f"`{execution_timestamp}`")
        )
        badge = "{+موفق+}" if (m.error_rate < 0.01 and m.p95_ms <= sla_p95_ms) else "{-خطا یا نقض SLA-}"
        rows.append(
            f"| **{item.title}** | {time_win} | تعداد `{m.total_requests}` | نرخ `{err_pct:.2f}%` | "
            f"نرخ `{m.rpm:.2f} RPM` (`{m.rps:.2f}/s`) | زمان `{_fmt_sec(m.avg_ms)}` | زمان `{_fmt_sec(m.p95_ms)}` | {badge} |"
        )
        console_body = (item.console_tail or "").strip() or raw_console_tail.strip() or _render_console_fallback(m)
        timeline_block = ""
        if item.failure_timeline:
            ev_rows = "\n".join(
                f"| زمان `{ev.get('time', '-')}` | فایل `{ev.get('file', '-')}` | مدت `{ev.get('duration_ms', '-')}ms` | کد `{ev.get('status_code', '-')}` |"
                for ev in item.failure_timeline
            )
            timeline_block = f"""

<div dir="rtl" align="right" style="text-align: right;">

| زمان رخداد | فایل ارسالی | مدت انتظار | کد HTTP |
| ---: | ---: | ---: | ---: |
{ev_rows}

</div>"""
        item_graf_block = "" if skip_grafana else _render_grafana_details(
            item.grafana_image_links,
            "مشاهده نمودارهای گرافانا همبسته با این مرحله",
            wrap_hr=False,
        )
        detail_blocks.append(f"""<details dir="rtl" align="right" style="text-align: right;">
<summary dir="rtl" align="right" style="text-align: right;">آزمون {idx} — {item.title} و خروجی ترمینال ثبت‌شده</summary>

<div dir="rtl" align="right" style="text-align: right;">

* **زمان اجرا:** {time_win}
* **نرخ و خطا:** `{m.total_requests}` درخواست، نرخ خطای `{err_pct:.2f}%`، توان `{m.rpm:.2f} RPM` (`{m.rps:.2f} req/s`)

{_render_sla_table(m, f"سنجه زمانی (مرحله {idx})")}{timeline_block}

<div dir="ltr" align="left">

```text
{console_body}
```

</div>
{item_graf_block}

</div>

</details>""")

    if not rows:
        fallback_console = raw_console_tail.strip() or _render_console_fallback(summary_run)
        detail_blocks.append(f"""<details dir="rtl" align="right" style="text-align: right;">
<summary dir="rtl" align="right" style="text-align: right;">مشاهده خروجی خام کنسول تا لحظه توقف</summary>

<div dir="rtl" align="right" style="text-align: right;">

<div dir="ltr" align="left">

```text
{fallback_console}
```

</div>

</div>

</details>""")

    table_block = ""
    if rows:
        table_block = f"""
<div dir="rtl" align="right" style="text-align: right;">

| مرحله | زمان اجرا | کل درخواست | نرخ خطا | توان (`RPM` / `req/s`) | میانگین (`avg`) | صدک ۹۵ (`p95`) | وضعیت |
| ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
{chr(10).join(rows)}

</div>
"""

    attached_urls = {url for item in items for _, url in item.grafana_image_links}
    unattached_links = [(alt, url) for alt, url in (grafana_image_links or []) if url not in attached_urls]
    shared_media = "" if skip_grafana else _render_grafana_details(
        unattached_links,
        "مشاهده نمودارهای مانیتورینگ گرافانا در پنجره خطا",
    )

    draft = f"""# ⚠️ گزارش توقف و انسداد آزمون فشار سرویس هوش {service_name} ({architecture_flavor})

این آزمون تطبیقی به دلیل عبور از آستانه‌های حفاظتی خطا یا دریافت پاسخ نامعتبر از سرویس هدف متوقف شد و گزارش وضعیت تا لحظه توقف ارائه می‌گردد:

---

## 🎯 نتیجه‌گیری نهایی

{ctx['exec_summary']}

---

> [!WARNING]
>

> **علت توقف خودکار و هشدار پایداری:** {{-{clean_reason}-}}

---

{_render_curl_details(curl_masked)}

---

## 📋 مشخصات مراحل اجراشده تا لحظه توقف

* **هدف آزمون:** سنجش پایداری اولیه پیش از ورود به فشار سنگین (`p95 < {sla_p95_ms/1000.0:.1f}s` و خطای زیر ۱٪)
* **اندپوینت هدف:** `{target_url}`
* **زمان ثبت گزارش و اسکریپت:** `{execution_timestamp}` | `{script_name}`
{ctx['infra_line']}{ctx['comparison_line']}{table_block}
---

## 📂 خروجی ترمینال و جزئیات مراحل اجراشده

---

<details dir="rtl" align="right" style="text-align: right;">
<summary dir="rtl" align="right" style="text-align: right;">مشاهده جزئیات مراحل اجراشده و خروجی تمیز ترمینال تا لحظه توقف</summary>

<div dir="rtl" align="right" style="text-align: right;">

{chr(10).join(detail_blocks)}

</div>

</details>{shared_media}

---

#### 🖥️ تحلیل ریشه‌ای منابع گرافانا و گام پیشنهادی بعدی

1. **تحلیل منابع و همبستگی گرافانا:** {ctx['resource_summary_text'] if skip_grafana else grafana_notes}
2. **اقدام اصلاحی پیشنهادی:** بر اساس یافته‌های فوق، توزیع بار بین کانتینرها (`Load Balancing`)، سقف مصرف حافظه (`OOMKill`/ری‌استارت ورکرها) و خطای `5xx`/گیت‌وی بررسی و پیش از تکرار تست رفع گردد.

{DEFAULT_TAG_FOOTER}
"""
    return GLFMValidator.sanitize(draft)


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
    skip_grafana: bool = False,
    active_workers: Optional[int] = None,
    infra_notes: str = "",
    status: str = "COMPLETED",
    error_message: str = "",
    report_kind: Optional[ReportKind] = None,
) -> str:
    """Route to the appropriate deterministic GLFM template (Single / Master / Aborted)."""
    chosen: ReportKind = report_kind or (
        "aborted"
        if (status == "BLOCKED" or bool(error_message))
        else ("master" if len([t for t in (test_runs or []) if t.metrics]) >= 2 else "single")
    )

    if chosen == "aborted":
        return build_aborted_blocked_report(
            service_name=service_name,
            architecture_flavor=architecture_flavor,
            target_url=target_url,
            curl_masked=curl_masked,
            target_rpm=target_rpm,
            execution_timestamp=execution_timestamp,
            script_name=script_name,
            summary_run=summary_run,
            grafana_notes=grafana_notes,
            grafana_resource_brief=grafana_resource_brief,
            grafana_image_links=grafana_image_links,
            error_message=error_message,
            previous_note_url=previous_note_url,
            previous_rpm=previous_rpm,
            raw_console_tail=raw_console_tail,
            test_runs=test_runs,
            precheck_runs=precheck_runs,
            sla_p95_ms=sla_p95_ms,
            skip_grafana=skip_grafana,
            active_workers=active_workers,
            infra_notes=infra_notes,
        )

    if chosen == "master":
        return build_master_suite_report(
            service_name=service_name,
            architecture_flavor=architecture_flavor,
            target_url=target_url,
            curl_masked=curl_masked,
            target_rpm=target_rpm,
            execution_timestamp=execution_timestamp,
            script_name=script_name,
            summary_run=summary_run,
            stepped=stepped,
            grafana_notes=grafana_notes,
            grafana_image_links=grafana_image_links,
            previous_note_url=previous_note_url,
            previous_rpm=previous_rpm,
            test_runs=test_runs,
            precheck_runs=precheck_runs,
            grafana_resource_brief=grafana_resource_brief,
            sla_p95_ms=sla_p95_ms,
            skip_grafana=skip_grafana,
            active_workers=active_workers,
            infra_notes=infra_notes,
        )

    return build_single_test_report(
        service_name=service_name,
        architecture_flavor=architecture_flavor,
        target_url=target_url,
        curl_masked=curl_masked,
        target_rpm=target_rpm,
        execution_timestamp=execution_timestamp,
        script_name=script_name,
        summary_run=summary_run,
        stepped=stepped,
        grafana_notes=grafana_notes,
        grafana_image_links=grafana_image_links,
        previous_note_url=previous_note_url,
        previous_rpm=previous_rpm,
        raw_console_tail=raw_console_tail,
        test_runs=test_runs,
        precheck_runs=precheck_runs,
        grafana_resource_brief=grafana_resource_brief,
        sla_p95_ms=sla_p95_ms,
        skip_grafana=skip_grafana,
        active_workers=active_workers,
        infra_notes=infra_notes,
    )


def preview_and_verify_glfm(
    report_md: str,
    preview_path: Path,
    project_id: Optional[str] = None,
    verify_remote: bool = False,
) -> Dict[str, Any]:
    """Sanitize, validate locally via GLFMValidator, save preview file, and verify via GitLab /api/v4/markdown."""
    cleaned = GLFMValidator.sanitize(report_md)
    violations = GLFMValidator.validate(cleaned)

    preview_path.parent.mkdir(parents=True, exist_ok=True)
    preview_path.write_text(cleaned, encoding="utf-8")

    remote_html_ok: Optional[bool] = None
    remote_error: Optional[str] = None
    remote_html_issues: List[str] = []
    if verify_remote:
        try:
            client = GitLabClient()
            res = client.render_markdown(cleaned, project=project_id, gfm=True)
            html = res.get("html", "")
            remote_html_issues = GLFMValidator.verify_rendered_html(html)
            remote_html_ok = len(remote_html_issues) == 0
            if remote_html_issues:
                remote_error = "; ".join(remote_html_issues)
        except Exception as exc:
            remote_html_ok = False
            remote_error = str(exc)

    return {
        "preview_path": str(preview_path),
        "sanitized_markdown": cleaned,
        "violations": violations,
        "remote_render_ok": remote_html_ok,
        "remote_html_issues": remote_html_issues,
        "remote_error": remote_error,
    }
