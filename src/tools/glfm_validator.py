"""Deterministic GLFM sanitizer, structural/privacy rule validator, and GitLab HTML verifier."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any, Dict, List, Optional

from src.tools.gitlab_client import GitLabClient
from src.tools.vm_runner import mask_sensitive_text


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


def _ensure_hr_after_top_details(text: str) -> str:
    """Guarantee every top-level </details> outside fences is followed by '---'."""
    lines = text.splitlines()
    out: List[str] = []
    in_fence = False
    depth = 0
    for idx, ln in enumerate(lines):
        stripped = ln.strip()
        low = stripped.lower()
        out.append(ln)
        if stripped.startswith("```"):
            in_fence = not in_fence
            continue
        if in_fence:
            continue
        if low.startswith("<details"):
            depth += 1
        elif low.startswith("</details>"):
            depth = max(0, depth - 1)
            if depth == 0:
                next_nonblank = next((lines[k].strip() for k in range(idx + 1, len(lines)) if lines[k].strip()), "")
                if next_nonblank != "---":
                    out.append("")
                    out.append("---")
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

        # 7) Separate stuck </details>---, enforce trailing --- after top-level </details>, and collapse duplicate ---
        text = re.sub(r"</details>\s*---", "</details>\n\n---", text)
        text = _ensure_hr_after_top_details(text)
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
    def validate(cls, markdown_text: str, allow_nested_details: bool = False) -> List[str]:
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

        # Structural line-by-line pass (outside code fences) for tables, <details>, <summary>, and <div align="center">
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
                if not allow_nested_details and details_depth >= 1:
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

