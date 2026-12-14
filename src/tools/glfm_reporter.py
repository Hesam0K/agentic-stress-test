"""Deterministic GLFM Report Templates (Single / Master / Aborted), GLFMValidator, and GitLab Precheck."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Literal, Optional, Tuple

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

        # 7) Separate stuck </details>--- and remove consecutive duplicate --- lines
        text = re.sub(r"</details>\s*---", "</details>\n\n---", text)
        text = re.sub(r"(?m)(?:^---\s*$\n+){2,}", "---\n\n", text)

        # 8) Ensure blank lines around --- before/after ## 🎯 نتیجه‌گیری نهایی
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
            if int(w_match.group(1)) > 300:
                issues.append(f"Media width exceeds 300px: {w_match.group(0)}")

        # Structural line-by-line pass (outside code fences) for tables, flat <details>, <summary>, and <div align="center">
        lines = markdown_text.splitlines()
        in_fence = False
        div_stack: List[str] = []
        details_depth = 0
        open_details = 0
        close_details = 0
        prev_was_hr = False

        for idx, ln in enumerate(lines):
            stripped = ln.strip()
            low = stripped.lower()
            if stripped.startswith("```"):
                if not in_fence and details_depth > 0 and "ltr" not in div_stack:
                    issues.append(f"Line {idx + 1}: Fenced code block inside <details> must be wrapped in '<div dir=\"ltr\" align=\"left\">'.")
                in_fence = not in_fence
                prev_was_hr = False
                continue
            if in_fence:
                continue

            if stripped == "---":
                if prev_was_hr:
                    issues.append(f"Line {idx + 1}: Duplicate consecutive '---' separator detected.")
                prev_was_hr = True
            elif stripped:
                prev_was_hr = False

            if "<div" in low and "</div>" not in low:
                div_stack.append(_classify_div(low))
            elif "</div>" in low and div_stack:
                div_stack.pop()

            if low.startswith("<details"):
                open_details += 1
                if details_depth >= 1:
                    issues.append(f"Line {idx + 1}: Nested <details> tags are forbidden; keep all collapsible sections flat.")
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
                if details_depth == 0:
                    issues.append(f"Line {idx + 1}: Detailed tables must be placed inside a collapsible <details> section, not bare in main body.")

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


def _render_unified_k6_table(m: K6SummaryMetrics, sla_p95_ms: float = 3000.0, heading_col: str = "سنجه اندازه‌گیری‌شده") -> str:
    """Render one cohesive k6 table (throughput/error, duration, expected_response:true, sending, waiting)."""
    err_pct = m.error_rate * 100.0
    ok_reqs = max(0, m.total_requests - m.failed_requests)
    checks_total = m.checks_passed + m.checks_failed
    checks_cell = (
        f"`checks: {m.checks_passed}/{checks_total}` ({(m.checks_passed / checks_total) * 100.0:.2f}%)"
        if checks_total > 0
        else "`checks: -`"
    )
    status_cell = (
        f"{{+موفق (dropped: {m.dropped_iterations})+}}"
        if m.failed_requests == 0
        else f"{{-توقف با {m.failed_requests} خطا-}}"
    )
    rows: List[str] = [
        f"| **توان و نرخ خطا** | `{m.total_requests}` درخواست (`{ok_reqs}` موفق) | نرخ کل `{m.rpm:.2f} RPM` (`{m.rps:.2f}/s`) | نرخ خطا `{err_pct:.2f}%` | {checks_cell} | — | {status_cell} |",
        f"| **کل زمان درخواست (`duration`)** | `{_fmt_sec(m.min_ms)}` | `{_fmt_sec(m.med_ms)}` | `{_fmt_sec(m.avg_ms)}` | `{_fmt_sec(m.p90_ms)}` | `{_fmt_sec(m.p95_ms)}` | `{_fmt_sec(m.max_ms)}` |",
    ]
    if m.error_rate > 0 and m.expected_p95_ms > 0:
        sla_sec = sla_p95_ms / 1000.0
        exp_badge = (
            f"{{+رعایت آستانه زیر {sla_sec:g} ثانیه (بیشینه {_fmt_sec(m.expected_max_ms)})+}}"
            if m.expected_p95_ms <= sla_p95_ms
            else f"{{-نقض آستانه زیر {sla_sec:g} ثانیه (بیشینه {_fmt_sec(m.expected_max_ms)})-}}"
        )
        rows.append(
            f"| **پاسخ‌های موفق (`expected_response:true`)** | `{_fmt_sec(m.expected_min_ms)}` | `{_fmt_sec(m.expected_med_ms)}` | "
            f"`{_fmt_sec(m.expected_avg_ms)}` | `{_fmt_sec(m.expected_p90_ms)}` | `{_fmt_sec(m.expected_p95_ms)}` | {exp_badge} |"
        )
    send_note = f"`{_fmt_sec(m.sending_max_ms)}` (شبکه سالم)" if m.sending_max_ms < 1000.0 else f"`{_fmt_sec(m.sending_max_ms)}`"
    rows.append(
        f"| **سهم آپلود شبکه (`sending`)** | `{_fmt_sec(m.sending_min_ms)}` | `{_fmt_sec(m.sending_med_ms)}` | "
        f"`{_fmt_sec(m.sending_avg_ms)}` | `{_fmt_sec(m.sending_p90_ms)}` | `{_fmt_sec(m.sending_p95_ms)}` | {send_note} |"
    )
    rows.append(
        f"| **سهم پردازش سرور (`waiting`)** | `{_fmt_sec(m.waiting_min_ms)}` | `{_fmt_sec(m.waiting_med_ms)}` | "
        f"`{_fmt_sec(m.waiting_avg_ms)}` | `{_fmt_sec(m.waiting_p90_ms)}` | `{_fmt_sec(m.waiting_p95_ms)}` | `{_fmt_sec(m.waiting_max_ms)}` |"
    )
    return f"""<div dir="rtl" align="right" style="text-align: right;">

| {heading_col} | کمینه / تعداد | میانه (`med`) | میانگین (`avg`) | صدک ۹۰ (`p90`) | صدک ۹۵ (`p95`) | بیشینه (`max`) / وضعیت |
| ---: | ---: | ---: | ---: | ---: | ---: | ---: |
{chr(10).join(rows)}

</div>"""


def _render_failure_timeline_table(failure_timeline: List[Dict[str, str]]) -> str:
    if not failure_timeline:
        return ""
    ev_rows = "\n".join(
        f"| خطای {idx} (`{ev.get('time', '-')}`) | فایل `{ev.get('file', '-')}` | مدت `{ev.get('duration_ms', '-')}ms` | {{-کد {ev.get('status_code', '-')}-}} |"
        for idx, ev in enumerate(failure_timeline, start=1)
    )
    return f"""

<div dir="rtl" align="right" style="text-align: right;">

| رویداد خطا | فایل ارسالی | مدت انتظار تا خطا | کد HTTP |
| ---: | ---: | ---: | ---: |
{ev_rows}

</div>"""


def _render_stepped_details(stepped: Optional[SteppedAnalysisResult], wrap_hr: bool = True) -> str:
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
    if len(links) >= 3:
        pairs: List[str] = []
        for i in range(0, len(links), 2):
            row_imgs = "\n".join(f"![{alt}]({url}){{width=300}}" for alt, url in links[i : i + 2])
            pairs.append(row_imgs)
        imgs_body = "\n\n".join(pairs)
    else:
        imgs_body = " ".join(f"![{alt}]({url}){{width=200}}" for alt, url in links)
    hr = "\n---\n\n" if wrap_hr else "\n"
    return f"""{hr}<details dir="rtl" align="right" style="text-align: right;">
<summary dir="rtl" align="right" style="text-align: right;">{summary_label}</summary>

<div dir="rtl" align="right" style="text-align: right;">

<div align="center">

{imgs_body}

</div>

</div>

</details>"""


def _render_curl_details(curl_masked: str) -> str:
    return f"""<details dir="rtl" align="right" style="text-align: right;">
<summary dir="rtl" align="right" style="text-align: right;">کد دستوری فراخوانی سرویس — درخواست نمونه</summary>

<div dir="rtl" align="right" style="text-align: right;">

<div dir="ltr" align="left">

```bash
{curl_masked}
```

</div>

</div>

</details>"""


def _extract_pct_after(text: str, patterns: List[str]) -> str:
    for pat in patterns:
        m = re.search(pat, text, flags=re.IGNORECASE)
        if m:
            return m.group(1)
    return "—"


def _parse_single_container_stats(name: str, chunk: str) -> Tuple[str, str, str, str, str]:
    """Parse one container's metric snippet into a 5-column table tuple."""
    cpu_avg = _extract_pct_after(chunk, [r"CPU[^|\n]{0,40}?میانگین\s*([\d.]+%)", r"میانگین\s*([\d.]+%)"])
    cpu_max = _extract_pct_after(
        chunk,
        [
            r"CPU[^|\n]{0,40}?(?:بیشینه|Max|تا)\s*([\d.]+%)",
            r"([\d.]+%)\s*(?:\(|$|\|)",
        ],
    )
    if cpu_avg == "—" and cpu_max == "—":
        m_pair = re.search(r"CPU\s*(?:بین)?\s*[\d.]+%\s*(?:تا|/)\s*([\d.]+%)", chunk, flags=re.IGNORECASE)
        if m_pair:
            cpu_max = m_pair.group(1)
    cpu_cell = f"`{cpu_avg}` / `{cpu_max}`" if cpu_avg != "—" else (f"فعال / `{cpu_max}`" if cpu_max != "—" else "—")

    cg_max = _extract_pct_after(
        chunk,
        [
            r"Cgroup\s*Memory[^|\n]{0,30}?(?:بیشینه|تا|Max)\s*([\d.]+%)",
            r"Cgroup\s*Memory[^\d|\n]{0,20}([\d.]+%)",
        ],
    )
    pm_max = _extract_pct_after(
        chunk,
        [
            r"Process\s*Mem(?:ory)?[^|\n]{0,40}?(?:به|تا|بیشینه|Max)\s*([\d.]+%)",
            r"Process\s*Mem(?:ory)?[^\d|\n]{0,20}([\d.]+%)",
        ],
    )
    cg_cell = f"`{cg_max}`" if cg_max != "—" else "—"
    pm_cell = f"`{pm_max}`" if pm_max != "—" else "—"

    low_chunk = chunk.lower()
    pm_num = float(pm_max.rstrip("%")) if pm_max != "—" else 0.0
    m_status = re.search(r"وضعیت:\s*(.+)$", chunk)
    if m_status:
        raw_ev = m_status.group(1).strip().replace("`", "").replace("**", "")
        ev_cell = f"{{-{raw_ev}-}}" if (pm_num >= 90.0 or any(k in low_chunk for k in ("اشباع", "افت", "سقوط", "هشدار", "oom", "بیکار"))) else f"{{+{raw_ev}+}}"
    elif pm_num >= 90.0 or any(k in low_chunk for k in ("اشباع", "افت", "سقوط", "هشدار", "oom")):
        ev_note = "اشباع رم و افت ناگهانی" if ("افت" in low_chunk or "سقوط" in low_chunk) else "اشباع یا هشدار حافظه"
        ev_cell = f"{{-{ev_note}-}}"
    elif "بیکار" in low_chunk:
        ev_cell = "{-کانتینر بیکار بدون دریافت ترافیک-}"
    else:
        ev_cell = "{+مصرف متعادل و پایدار+}"

    return (f"**کانتینر `{name}`**", cpu_cell, cg_cell, pm_cell, ev_cell)


def _parse_grafana_resources(grafana_notes: str, grafana_resource_brief: str) -> Tuple[str, List[Tuple[str, str, str, str, str]]]:
    """Separate concise 2-line Grafana prose summary from structured per-container table rows."""
    lines = [ln.strip() for ln in (grafana_notes or "").splitlines() if ln.strip()]
    rows: List[Tuple[str, str, str, str, str]] = []
    prose_lines: List[str] = []

    for ln in lines:
        # Handle single container bullet: * **کانتینر lip-reading-1:** ... or - lip-reading-1: ...
        m_single = re.match(
            r"^(?:[-*]\s*)?(?:\*\*)?(?:مصرف\s+)?(?:کانتینر\s+)?([A-Za-z0-9_.-]+-\d+)\s*(?:\*\*\s*[:：]|[:：]\s*\*\*|[:：])\s*(.+)$",
            ln,
        )
        if m_single:
            rows.append(_parse_single_container_stats(m_single.group(1), m_single.group(2)))
            continue

        # Handle grouped bullet like "* **مصرف کانتینرهای lip-reading-5 تا lip-reading-8:** کانتینر ۵ (...)"
        m_grp = re.match(
            r"^(?:[-*]\s*)?(?:\*\*)?مصرف\s+کانتینرهای\s+([A-Za-z0-9_-]+?)(\d+)\s+تا\s+[A-Za-z0-9_-]+?(\d+)\s*(?:\*\*\s*[:：]|[:：]\s*\*\*|[:：])\s*(.+)$",
            ln,
        )
        if m_grp:
            prefix, start_n, end_n, rest = m_grp.group(1), int(m_grp.group(2)), int(m_grp.group(3)), m_grp.group(4)
            parts = re.split(r"(?=کانتینر\s*[\d۰-۹]+)", rest)
            matched_any = False
            for part in parts:
                m_sub = re.match(r"^کانتینر\s*([\d۰-۹]+)\s*(.+)$", part.strip().rstrip("،."))
                if m_sub:
                    idx_str = m_sub.group(1).translate(_PERSIAN_DIGITS_MAP)
                    rows.append(_parse_single_container_stats(f"{prefix}{idx_str}", m_sub.group(2)))
                    matched_any = True
            if matched_any:
                continue

        # Drop redundant raw remediation / title lines when building body summary
        clean_ln = re.sub(r"^(?:[-*]\s*)?(?:\*\*)?(?:اقدام\w*\s+اصلاحی[^:]*:|همبستگی\s+ریشه‌ای[^:]*:)\s*(?:\*\*)?", "", ln).strip()
        if any(k in ln for k in ("کانتینرهای", "توازن بار", "متوازن", "بیکار", "CPU", "Memory", "اشباع")) and not ln.startswith("اقدام"):
            prose_lines.append(re.sub(r"^[-*]\s*", "", ln))
        elif clean_ln and len(prose_lines) < 2 and not ln.startswith("* **کانتینر"):
            prose_lines.append(re.sub(r"^[-*]\s*", "", ln))

    summary_text = (grafana_resource_brief or "").strip()
    if not summary_text:
        summary_text = " ".join(prose_lines[:2]).strip() or (grafana_notes or "داده‌های گرافانا دریافت و ثبت شد.").strip()
    return summary_text, rows


def _render_container_table_details(rows: List[Tuple[str, str, str, str, str]], grafana_window: str = "") -> str:
    if not rows:
        return ""
    body_rows = "\n".join(f"| {c} | {cpu} | {cg} | {pm} | {st} |" for c, cpu, cg, pm, st in rows)
    win_suffix = f" — بازه {grafana_window}" if grafana_window else " در گرافانا"
    return f"""

---

<details dir="rtl" align="right" style="text-align: right;">
<summary dir="rtl" align="right" style="text-align: right;">جدول وضعیت منابع {len(rows)} کانتینر{win_suffix}</summary>

<div dir="rtl" align="right" style="text-align: right;">

<div dir="rtl" align="right">

| نام کانتینر | مصرف CPU (میانگین / بیشینه) | بیشینه رم Cgroup | بیشینه رم Process | وضعیت و رویداد ثبت‌شده |
| ---: | ---: | ---: | ---: | ---: |
{body_rows}

</div>

</div>

</details>"""


def _derive_evidence_based_remediations(
    summary_run: K6SummaryMetrics,
    grafana_notes: str,
    error_message: str,
    sla_p95_ms: float,
    active_workers: Optional[int],
    skip_grafana: bool,
) -> List[str]:
    """Generate concrete, non-contradictory recommendations grounded strictly in observed metrics & Grafana notes."""
    recs: List[str] = []
    notes_low = (grafana_notes or "").lower()

    lb_balanced = any(k in notes_low for k in ("متوازن شده", "توازن بار", "رفع مشکل لودبالانسر", "به‌طور فعال ترافیک", "هر ۸ کانتینر"))
    lb_broken = (not lb_balanced) and any(k in notes_low for k in ("عدم تقارن", "عدم توازن", "عملاً بیکار", "کاملاً بیکار", "فقط روی", "فقط به ۲ کانتینر"))
    mem_saturated = any(k in notes_low for k in ("اشباع", "96.", "98.", "99.", "100.", "102.", "108.", "oom", "ریستارت", "سقوط ناگهانی"))

    if lb_broken:
        recs.append(
            "**اصلاح توزیع بار در Load Balancer:** بر اساس نمودارهای گرافانا ترافیک فقط به بخشی از کانتینرها هدایت شده و سایر کانتینرها بیکار بوده‌اند؛ الگوریتم توزیع بار (`least_conn` / `round-robin` و رفع اتصال چسبنده `keep-alive`) بین تمام نمونه‌ها اصلاح شود."
        )

    if mem_saturated:
        if active_workers and active_workers > 2:
            target_w = max(1, active_workers // 2)
            recs.append(
                f"**کاهش تعداد ورکرها یا افزایش رم کانتینرها:** به‌دلیل اشباع `Process Memory` با `{active_workers}` ورکر فعال در هر کانتینر، تعداد ورکرها به `{target_w}` کاهش یابد یا رم کانتینرها به `12` تا `16 GiB` افزایش پیدا کند تا از کرش ورکر و خطای `502` جلوگیری شود."
            )
        else:
            recs.append(
                "**افزایش حافظه یا بهینه‌سازی مصرف رم ورکرها:** نمودارها اشباع حافظه فرآیند هم‌زمان با افت ناگهانی رم را نشان می‌دهند؛ سقف حافظه کانتینر افزایش داده شود یا همزمانی پردازش داخل هر ورکر محدودتر گردد."
            )

    eff_p95 = summary_run.expected_p95_ms if (summary_run.error_rate > 0 and summary_run.expected_p95_ms > 0) else summary_run.p95_ms
    eff_avg = summary_run.expected_avg_ms if (summary_run.error_rate > 0 and summary_run.expected_avg_ms > 0) else summary_run.avg_ms
    if eff_p95 > sla_p95_ms:
        recs.append(
            f"**بررسی زمان پاسخ تک‌درخواست (`SLA < {sla_p95_ms/1000.0:g}s`):** در درخواست‌های موفق میانگین `{_fmt_sec(eff_avg)}` و `p(95) = {_fmt_sec(eff_p95)}` ثبت شده است که پس از پایدارسازی حافظه و خطاهای `5xx` باید در آزمون بدون خطا بررسی گردد."
        )

    if not recs:
        if summary_run.error_rate >= 0.01 or error_message:
            if skip_grafana:
                recs.append("**بررسی لاگ سرویس و گیت‌وی:** پایش گرافانا در این آزمون غیرفعال بوده است؛ لازم است لاگ کانتینرها و گیت‌وی در زمان خطاها بررسی و آزمون با گرافانای فعال تکرار شود.")
            else:
                recs.append("**رفع خطاهای `5xx` و بازبینی لاگ سرویس:** لاگ خطاهای سرویس هدف و گیت‌وی در بازه ثبت‌شده بررسی و پیش از تکرار آزمون فشار برطرف گردد.")
        else:
            recs.append("**آماده آزمون‌های نرخ بالاتر:** سرویس در محدوده بررسی‌شده پایدار بوده است؛ در گام بعد می‌توان ظرفیت حداکثری تا نرخ هدف محصول را پایش کرد.")

    return recs


def build_grafana_panel_summary(
    grafana_notes: str,
    grafana_resource_brief: str = "",
    summary_metrics_dict: Optional[Dict[str, Any]] = None,
    error_message: str = "",
    sla_p95_ms: float = 3000.0,
    active_workers: Optional[int] = None,
    skip_grafana: bool = False,
) -> Dict[str, Any]:
    """Return structured summary, container rows, and grounded remediations for the Web Panel UI."""
    if skip_grafana:
        summary_text = "پایش گرافانا در این آزمون غیرفعال بوده و تحلیل صرفاً بر پایه سنجه‌های کلاینت k6 انجام شده است."
        rows: List[Tuple[str, str, str, str, str]] = []
    else:
        summary_text, rows = _parse_grafana_resources(grafana_notes, grafana_resource_brief)

    m_dict = summary_metrics_dict or {}
    m_obj = K6SummaryMetrics(
        total_requests=int(m_dict.get("total_requests", 0)),
        failed_requests=int(m_dict.get("failed_requests", 0)),
        error_rate=float(m_dict.get("error_rate", 0.0)),
        rps=float(m_dict.get("rps", 0.0)),
        rpm=float(m_dict.get("rpm", 0.0)),
        avg_ms=float(m_dict.get("avg_ms", 0.0)),
        med_ms=float(m_dict.get("med_ms", 0.0)),
        min_ms=float(m_dict.get("min_ms", 0.0)),
        max_ms=float(m_dict.get("max_ms", 0.0)),
        p90_ms=float(m_dict.get("p90_ms", 0.0)),
        p95_ms=float(m_dict.get("p95_ms", 0.0)),
        expected_avg_ms=float(m_dict.get("expected_avg_ms", 0.0)),
        expected_p95_ms=float(m_dict.get("expected_p95_ms", 0.0)),
    )
    recs = _derive_evidence_based_remediations(
        summary_run=m_obj,
        grafana_notes=grafana_notes,
        error_message=error_message,
        sla_p95_ms=sla_p95_ms,
        active_workers=active_workers,
        skip_grafana=skip_grafana,
    )
    return {
        "summary": summary_text,
        "containers": [
            {"container": c, "cpu": cpu, "cgroup_mem": cg, "process_mem": pm, "status": st}
            for c, cpu, cg, pm, st in rows
        ],
        "remediations": recs,
    }


def _build_persian_warning_text(
    summary_run: K6SummaryMetrics,
    grafana_notes: str,
    error_message: str,
) -> str:
    """Create a concise Persian operational root-cause sentence for > [!WARNING] without echoing raw English."""
    notes_low = (grafana_notes or "").lower()
    err_pct = summary_run.error_rate * 100.0
    lb_balanced = any(k in notes_low for k in ("متوازن شده", "توازن بار", "رفع مشکل لودبالانسر", "به‌طور فعال ترافیک", "هر ۸ کانتینر"))
    mem_saturated = any(k in notes_low for k in ("اشباع", "96.", "98.", "99.", "100.", "102.", "108.", "oom", "ریستارت", "سقوط ناگهانی"))

    if lb_balanced and mem_saturated:
        return (
            f"مشکل توزیع بار بین کانتینرها برطرف شده است، اما اشباع حافظه فرآیند منجر به ریستارت ورکرها و بروز "
            f"نرخ خطای {err_pct:.2f} درصد (HTTP 502) گردید."
        )
    if mem_saturated:
        return f"اشباع حافظه فرآیند در کانتینرها هم‌زمان با {summary_run.failed_requests} خطا ({err_pct:.2f} درصد) باعث توقف خودکار آزمون شد."
    if error_message and not re.search(r"[A-Za-z]{4,}", error_message):
        return error_message.replace("`", "").replace("**", "")
    return f"آزمون به‌دلیل عبور از حد مجاز خطا ({err_pct:.2f} درصد | {summary_run.failed_requests} خطا از {summary_run.total_requests} درخواست) پیش از تکمیل چرخه متوقف شد."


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

    comparison_inline = ""
    comparison_line = ""
    if previous_note_url and previous_rpm:
        delta_pct = ((summary_run.rpm - previous_rpm) / previous_rpm) * 100.0
        comparison_inline = f"؛ در مقایسه با سابقه قبلی در [**این کامنت**]({previous_note_url}) (`{previous_rpm:.1f} RPM`) تغییر `{-abs(delta_pct):.1f}%` ثبت شد" if delta_pct < 0 else f"؛ در مقایسه با سابقه قبلی در [**این کامنت**]({previous_note_url}) (`{previous_rpm:.1f} RPM`) تغییر `{+delta_pct:+.1f}%` ثبت شد"
        comparison_line = (
            f"* **مقایسه با سوابق قبلی:** در [**این کامنت**]({previous_note_url}) نرخ قبلی "
            f"`{previous_rpm:.1f} RPM` ثبت شده بود که در آزمون فعلی تغییر `{delta_pct:+.1f}%` مشاهده می‌شود.\n"
        )

    if summary_run.error_rate < 0.01 and status != "BLOCKED":
        sustained_bullet = (
            f"* **نرخ پایدار سرویس با منابع کنونی:** {{+{rpm_str} RPM معادل {rps_str} req/s+}} "
            f"(جمعاً `{summary_run.total_requests}` درخواست با {{+نرخ خطای {err_pct:.2f} درصد+}} و `dropped_iterations = {summary_run.dropped_iterations}`){plateau_note}؛ "
            f"{'نرخ هدف محصول محقق گردید.' if target_met else f'نرخ هدف ({target_rpm:.0f} RPM) با حفظ SLA هنوز محقق نشده است.'}"
        )
    else:
        ok_reqs = max(0, summary_run.total_requests - summary_run.failed_requests)
        sustained_bullet = (
            f"* **توان گذردهی و خطا:** آزمون با {{-نرخ خطای {err_pct:.2f} درصد ({summary_run.failed_requests} خطا از {summary_run.total_requests} درخواست) و قطع خودکار-}} متوقف شد و توان ثبت‌شده `{rpm_str} RPM` (`{rps_str} req/s`، `{ok_reqs}` درخواست موفق) بود{comparison_inline}."
        )

    sla_sec = sla_p95_ms / 1000.0
    p95_badge = (
        f"{{+{p95_str} (رعایت آستانه زیر {sla_sec:g} ثانیه)+}}"
        if eff_p95_ms <= sla_p95_ms
        else f"{{-نقض آستانه زیر {sla_sec:g} ثانیه ({p95_str})-}}"
    )
    ok_scope = " (درخواست‌های موفق `expected_response:true`)" if (summary_run.error_rate > 0 and summary_run.expected_p95_ms > 0) else ""
    latency_bullet = (
        f"* **زمان پاسخگویی و آستانه SLA{ok_scope}:** میانگین `avg = {avg_str}`، میانه `med = {med_str}` و صدک ۹۵ برابر با {p95_badge} ثبت گردید."
    )

    if stepped and stepped.steps:
        if stepped.candidate_rpm and stepped.candidate_rpm > 0:
            cand_rps = stepped.candidate_rpm / 60.0
            sla_limit_bullet = (
                f"* **حداکثر نرخ خدمات‌رسانی قبل از نقض استاندارد (`p95 < {sla_sec:.1f}s`):** "
                f"{{+{stepped.candidate_rpm:.1f} RPM معادل {cand_rps:.2f} req/s+}} (پله `{stepped.candidate_vus}` کاربر)."
            )
        else:
            first_p95 = _fmt_sec(stepped.steps[0].p95_ms)
            sla_limit_bullet = (
                f"* **حداکثر نرخ خدمات‌رسانی قبل از نقض استاندارد (`p95 < {sla_sec:.1f}s`):** "
                f"{{-0 req/s (نقض SLA در تمام پله‌ها حتی از پله 1 کاربر با صدک ۹۵ برابر {first_p95})-}}."
            )
    else:
        sla_limit_bullet = ""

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
        container_rows: List[Tuple[str, str, str, str, str]] = []
    else:
        resource_summary_text, container_rows = _parse_grafana_resources(grafana_notes, grafana_resource_brief)

    resource_bullet = f"* **وضعیت منابع و علت ریشه‌ای (Grafana):** {resource_summary_text}"
    exec_bullets = [b for b in [sustained_bullet, latency_bullet, sla_limit_bullet, resource_bullet] if b]
    exec_summary = "\n".join(exec_bullets)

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
        "container_rows": container_rows,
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
    """Template (A): Focused single-scenario stress/load report with flat collapsible tables."""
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
    container_details = "" if skip_grafana else _render_container_table_details(ctx["container_rows"])
    media_block = "" if skip_grafana else _render_grafana_details(
        item_links,
        "نمودارهای مانیتورینگ گرافانا برای کانتینرها",
    )
    recs = _derive_evidence_based_remediations(item_metrics, grafana_notes, "", sla_p95_ms, active_workers, skip_grafana)
    recs_block = "\n".join(f"{i}. {r}" for i, r in enumerate(recs, start=1))
    title_suffix = f" — {main_item.title}" if (main_item and main_item.title) else ""

    draft = f"""# 📊 گزارش تست فشار سرویس هوش {service_name} ({architecture_flavor}{title_suffix})

پیرو آزمون‌های کنترل کیفیت، نتایج ارزیابی کارایی و فشار سرویس در ادامه گزارش می‌گردد:

---

## 🎯 نتیجه‌گیری نهایی

{ctx['exec_summary']}

---

{_render_curl_details(curl_masked)}

---

## 📋 مشخصات آزمون و خلاصه سنجه‌های `k6`

* **هدف و بازه اجرا:** سنجش پایداری با حفظ SLA (`p95 < {sla_p95_ms/1000.0:g}s` و خطای زیر ۱٪؛ نرخ هدف `{target_rpm:.0f} RPM`) | اجرا در {time_win}
* **پیکربندی و اسکریپت:** `{target_url}` | اسکریپت `{script_name}`
{ctx['infra_line']}{precheck_line}{ctx['comparison_line']}
---

<details dir="rtl" align="right" style="text-align: right;">
<summary dir="rtl" align="right" style="text-align: right;">جدول آمار سنجه‌های k6 و خروجی کامل کنسول آزمون</summary>

<div dir="rtl" align="right" style="text-align: right;">

{_render_unified_k6_table(item_metrics, sla_p95_ms=sla_p95_ms)}

<div dir="ltr" align="left">

```text
{console_text}
```

</div>

</div>

</details>{stepped_section}

---

#### 🖥️ تحلیل منابع و وضعیت کانتینرها (`Grafana`)

{ctx['resource_summary_text']}{container_details}{media_block}

---

#### 🛠️ اقدامات اصلاحی پیشنهادی

{recs_block}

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
    """Template (B): Multi-phase Master Report using flat <details> sections (no nested details, no bare tables)."""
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
    flat_detail_blocks: List[str] = []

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
        rate_col = f"`{m.rpm:.2f} RPM` (`{m.rps:.2f}/s`)"
        if item.stepped and item.stepped.max_observed_rpm > 0:
            rate_col = f"اوج `{item.stepped.max_observed_rpm:.1f} RPM` (`{item.stepped.max_observed_rpm/60.0:.2f}/s`)"

        narrative_lines.append(
            f"{idx}. **{item.title}:** مجموعاً `{m.total_requests}` درخواست با نرخ خطای `{item_err_pct:.2f}%`، "
            f"توان `{m.rpm:.2f} RPM` (`{m.rps:.2f} req/s`) و صدک ۹۵ برابر `{_fmt_sec(m.p95_ms)}` ثبت شد."
        )
        summary_rows.append(
            f"| **{item.title}** | {time_win} | `{m.total_requests}` | `{item_err_pct:.2f}%` | "
            f"{rate_col} | `{_fmt_sec(m.avg_ms)}` | `{_fmt_sec(m.p95_ms)}` | `{_fmt_sec(m.max_ms)}` | {sla_badge} |"
        )

        console_body = (item.console_tail or "").strip() or _render_console_fallback(m)
        extra_bullet = f"\n* **نکته تکمیلی آزمون:** {item.extra_note}" if item.extra_note else ""
        flat_detail_blocks.append(f"""<details dir="rtl" align="right" style="text-align: right;">
<summary dir="rtl" align="right" style="text-align: right;">آزمون {idx} — {item.title} و خروجی کامل کنسول</summary>

<div dir="rtl" align="right" style="text-align: right;">

* **زمان شروع و پایان اجرا:** {time_win}{extra_bullet}

{_render_unified_k6_table(m, sla_p95_ms=sla_p95_ms, heading_col=f"سنجه آزمون {idx}")}

<div dir="ltr" align="left">

```text
{console_body}
```

</div>

</div>

</details>""")
        if item.stepped and item.stepped.steps:
            flat_detail_blocks.append(_render_stepped_details(item.stepped, wrap_hr=False))
        if not skip_grafana and item.grafana_image_links:
            flat_detail_blocks.append(
                _render_grafana_details(item.grafana_image_links, f"نمودارهای گرافانا برای آزمون {idx}", wrap_hr=False)
            )

    matrix_details = ""
    if summary_rows:
        matrix_details = f"""---

<details dir="rtl" align="right" style="text-align: right;">
<summary dir="rtl" align="right" style="text-align: right;">جدول ماتریس مقایسه مراحل آزمون فشار</summary>

<div dir="rtl" align="right" style="text-align: right;">

| آزمون | زمان شروع و پایان | کل درخواست | نرخ خطا | توان (`RPM` / `req/s`) | میانگین (`avg`) | صدک ۹۵ (`p95`) | بیشینه (`max`) | وضعیت SLA |
| ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
{chr(10).join(summary_rows)}

</div>

</details>"""

    attached_urls = {url for item in items for _, url in item.grafana_image_links}
    unattached_links = [(alt, url) for alt, url in (grafana_image_links or []) if url not in attached_urls]
    shared_media = "" if skip_grafana else _render_grafana_details(
        unattached_links,
        "نمودارهای مانیتورینگ گرافانا برای کانتینرها",
    )
    container_details = "" if skip_grafana else _render_container_table_details(ctx["container_rows"])

    sla_callout = ""
    if not ctx["passed_sla"]:
        sla_callout = (
            f"\n\n> [!WARNING]\n>\n\n> **هشدار عبور از مرز تاخیر استاندارد:** "
            f"{{-در فشار اعمال‌شده صدک ۹۵ زمان پاسخگویی به {ctx['p95_str']} رسید و بالاتر از سقف مجاز {sla_p95_ms/1000.0:g} ثانیه ثبت شد-}}\n"
        )

    recs = _derive_evidence_based_remediations(summary_run, grafana_notes, "", sla_p95_ms, active_workers, skip_grafana)
    recs_block = "\n".join(f"{i}. {r}" for i, r in enumerate(recs, start=1))
    details_chain = ("\n\n---\n\n".join(flat_detail_blocks)) if flat_detail_blocks else ""

    draft = f"""# 📊 گزارش جامع تست‌های فشار سرویس هوش {service_name} ({architecture_flavor})

پیرو آزمون‌های تطبیقی کنترل کیفیت در مراحل متوالی، نتایج ارزیابی کارایی، سقف توان و پایداری سرویس در ادامه گزارش می‌گردد:

---

## 🎯 نتیجه‌گیری نهایی

{ctx['exec_summary']}

---

{_render_curl_details(curl_masked)}

---

## 📋 مشخصات و خلاصه روند آزمون‌های انجام‌شده

* **هدف و نرخ هدف:** سنجش پایداری و تعیین حداکثر نرخ گذردهی با حفظ SLA (`p95 < {sla_p95_ms/1000.0:g}s` و خطای زیر ۱٪؛ نرخ هدف `{target_rpm:.0f} RPM`)
* **اندپوینت و اسکریپت:** `{target_url}` | `{execution_timestamp}` | `{script_name}`
{ctx['infra_line']}{precheck_line}{ctx['comparison_line']}
{chr(10).join(narrative_lines)}

{matrix_details}

---

{details_chain}{shared_media}

---

#### 🖥️ تحلیل منابع و وضعیت کانتینرها (`Grafana`)

{ctx['resource_summary_text']}{container_details}{sla_callout}

---

#### 🛠️ اقدامات اصلاحی پیشنهادی

{recs_block}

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
    """Template (C): Focused Aborted/Blocked report with flat collapsible tables and grounded remediations."""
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

    main_item = items[-1] if items else None
    main_metrics = main_item.metrics if (main_item and main_item.metrics) else summary_run
    time_win = (
        f"`{main_item.started_at}` تا `{main_item.ended_at}`"
        if (main_item and main_item.started_at and main_item.ended_at)
        else (f"`{main_item.started_at}`" if (main_item and main_item.started_at) else f"`{execution_timestamp}`")
    )
    scenario_title = main_item.title if main_item else "آزمون متوقف‌شده"

    precheck_bullet = _render_precheck_line(precheck_runs) if (test_runs and precheck_runs) else ""

    flat_k6_sections: List[str] = []
    if len(items) > 1:
        for idx, item in enumerate(items, start=1):
            m = item.metrics
            assert m is not None
            console_body = (item.console_tail or "").strip() or raw_console_tail.strip() or _render_console_fallback(m)
            tl_block = _render_failure_timeline_table(item.failure_timeline)
            flat_k6_sections.append(f"""<details dir="rtl" align="right" style="text-align: right;">
<summary dir="rtl" align="right" style="text-align: right;">آزمون {idx} — {item.title}، سنجه‌های k6 و کنسول</summary>

<div dir="rtl" align="right" style="text-align: right;">

{_render_unified_k6_table(m, sla_p95_ms=sla_p95_ms)}{tl_block}

<div dir="ltr" align="left">

```text
{console_body}
```

</div>

</div>

</details>""")
    else:
        console_body = (main_item.console_tail.strip() if main_item and main_item.console_tail else "") or raw_console_tail.strip() or _render_console_fallback(main_metrics)
        tl_block = _render_failure_timeline_table(main_item.failure_timeline if main_item else [])
        err_cnt = main_metrics.failed_requests
        tl_hint = f"، زمان‌بندی {err_cnt} خطا" if tl_block else ""
        flat_k6_sections.append(f"""<details dir="rtl" align="right" style="text-align: right;">
<summary dir="rtl" align="right" style="text-align: right;">جدول آمار سنجه‌های k6{tl_hint} و خروجی کامل کنسول</summary>

<div dir="rtl" align="right" style="text-align: right;">

{_render_unified_k6_table(main_metrics, sla_p95_ms=sla_p95_ms)}{tl_block}

<div dir="ltr" align="left">

```text
{console_body}
```

</div>

</div>

</details>""")

    all_links: List[tuple[str, str]] = []
    for item in items:
        for pair in item.grafana_image_links:
            if pair not in all_links:
                all_links.append(pair)
    for pair in (grafana_image_links or []):
        if pair not in all_links:
            all_links.append(pair)

    container_details = "" if skip_grafana else _render_container_table_details(ctx["container_rows"])
    shared_media = "" if skip_grafana else _render_grafana_details(
        all_links,
        "نمودارهای گرافانای کانتینرها در پنجره خطا",
    )

    warning_text = _build_persian_warning_text(main_metrics, grafana_notes, error_message)
    recs = _derive_evidence_based_remediations(main_metrics, grafana_notes, error_message, sla_p95_ms, active_workers, skip_grafana)
    recs_block = "\n".join(f"{i}. {r}" for i, r in enumerate(recs, start=1))

    draft = f"""# 📊 گزارش توقف آزمون فشار سرویس هوش {service_name} ({architecture_flavor})

این آزمون تطبیقی پس از بروز خطا و عبور از آستانه حفاظتی (`abortOnFail`) به‌صورت خودکار متوقف گردید تا تحلیل ریشه‌ای و وضعیت منابع مستند شود:

---

## 🎯 نتیجه‌گیری نهایی

{ctx['exec_summary']}

---

{_render_curl_details(curl_masked)}

---

## 📋 مشخصات آزمون و خلاصه سنجه‌های `k6`

* **سناریو و بازه اجرا:** {scenario_title}، اجراشده در {time_win} (`SLA < {sla_p95_ms/1000.0:g}s`)
* **پیکربندی و اسکریپت:** `{target_url}` | اسکریپت `{script_name}`
{ctx['infra_line']}{precheck_bullet}{ctx['comparison_line']}
---

{chr(10).join(["\n\n---\n\n".join(flat_k6_sections)])}

---

#### 🖥️ تحلیل منابع و وضعیت کانتینرها (`Grafana`)

{ctx['resource_summary_text']}{container_details}{shared_media}

---

> [!WARNING]
>

> **علت توقف خودکار و هشدار پایداری:** {{-{warning_text}-}}

#### 🛠️ اقدامات اصلاحی پیشنهادی پیش از تست بعدی

{recs_block}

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
