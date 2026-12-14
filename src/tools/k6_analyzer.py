"""Deterministic parser for k6 `--summary-export` JSON and `--out csv` time-series slicing."""

from __future__ import annotations

import csv
import json
import math
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional


_ANSI_RE = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")


@dataclass
class K6SummaryMetrics:
    """Structured metrics extracted strictly from k6 `--summary-export` JSON."""

    total_requests: int
    failed_requests: int
    error_rate: float
    rps: float
    rpm: float
    avg_ms: float
    med_ms: float
    min_ms: float
    max_ms: float
    p90_ms: float
    p95_ms: float
    sending_avg_ms: float = 0.0
    sending_p95_ms: float = 0.0
    sending_min_ms: float = 0.0
    sending_med_ms: float = 0.0
    sending_p90_ms: float = 0.0
    sending_max_ms: float = 0.0
    waiting_avg_ms: float = 0.0
    waiting_p95_ms: float = 0.0
    waiting_min_ms: float = 0.0
    waiting_med_ms: float = 0.0
    waiting_p90_ms: float = 0.0
    waiting_max_ms: float = 0.0
    dropped_iterations: int = 0
    iterations: int = 0
    checks_passed: int = 0
    checks_failed: int = 0
    vus_max: int = 0
    data_sent_bytes: float = 0.0
    data_received_bytes: float = 0.0
    expected_avg_ms: float = 0.0
    expected_med_ms: float = 0.0
    expected_min_ms: float = 0.0
    expected_max_ms: float = 0.0
    expected_p90_ms: float = 0.0
    expected_p95_ms: float = 0.0
    custom_trends: Dict[str, Dict[str, float]] = field(default_factory=dict)


@dataclass
class StepMetric:
    """Metrics for a single stage of a `ramping-vus` test."""

    step_index: int
    target_vus: int
    duration_sec: float
    effective_sec: float
    req_count: int
    failed_count: int
    error_rate: float
    actual_rps: float
    actual_rpm: float
    avg_ms: float
    p95_ms: float
    sla_passed: bool


@dataclass
class SteppedAnalysisResult:
    """Output of time-series slicing on `ramping-vus` CSV data."""

    steps: List[StepMetric]
    candidate_rpm: Optional[float]
    candidate_vus: Optional[int]
    max_observed_rpm: float
    plateau_step_index: Optional[int]
    breakpoint_step_index: Optional[int]
    completed_all_stages: bool


@dataclass
class SlopeCheckResult:
    """Result of comparing early vs late window p95 latency in a sustained test."""

    early_p95_ms: float
    late_p95_ms: float
    delta_ms: float
    growth_ratio: float
    is_stable: bool


def parse_duration_seconds(duration_str: str) -> float:
    """Convert a k6 duration string like '1m', '30s', '1h', '1m30s' to seconds."""
    s = duration_str.strip().lower()
    total = 0.0
    num_buf = ""
    i = 0
    while i < len(s):
        ch = s[i]
        if ch.isdigit() or ch == ".":
            num_buf += ch
            i += 1
        elif ch == "m" and i + 1 < len(s) and s[i + 1] == "s":
            total += float(num_buf) / 1000.0
            num_buf = ""
            i += 2
        elif ch == "s":
            total += float(num_buf)
            num_buf = ""
            i += 1
        elif ch == "m":
            total += float(num_buf) * 60.0
            num_buf = ""
            i += 1
        elif ch == "h":
            total += float(num_buf) * 3600.0
            num_buf = ""
            i += 1
        else:
            i += 1
    if num_buf:
        total += float(num_buf)
    return total


def percentile(values: List[float], pct: float) -> float:
    """Compute linear-interpolated percentile (0..100) matching k6 summary semantics."""
    if not values:
        return 0.0
    sorted_vals = sorted(values)
    if len(sorted_vals) == 1:
        return sorted_vals[0]
    rank = (pct / 100.0) * (len(sorted_vals) - 1)
    lo = int(math.floor(rank))
    hi = int(math.ceil(rank))
    if lo == hi:
        return sorted_vals[lo]
    frac = rank - lo
    return sorted_vals[lo] + frac * (sorted_vals[hi] - sorted_vals[lo])


def parse_summary_json(summary_path: Path) -> K6SummaryMetrics:
    """Parse k6 `--summary-export` JSON into a structured K6SummaryMetrics object."""
    data = json.loads(summary_path.read_text(encoding="utf-8"))
    metrics: Dict[str, Any] = data.get("metrics", {})

    def _vals(name: str) -> Dict[str, Any]:
        entry = metrics.get(name, {}) or {}
        if isinstance(entry, dict) and isinstance(entry.get("values"), dict):
            return entry["values"]
        return entry if isinstance(entry, dict) else {}

    http_reqs = _vals("http_reqs")
    http_failed = _vals("http_req_failed")
    duration = _vals("http_req_duration")
    sending = _vals("http_req_sending")
    waiting = _vals("http_req_waiting")
    dropped = _vals("dropped_iterations")
    iterations = _vals("iterations")
    checks = _vals("checks")
    vus_max = _vals("vus_max")
    data_sent = _vals("data_sent")
    data_recv = _vals("data_received")
    expected_duration: Dict[str, Any] = {}
    for m_name in metrics:
        if m_name.startswith("http_req_duration{") and "expected_response:true" in m_name:
            expected_duration = _vals(m_name)
            break

    total_reqs = int(http_reqs.get("count", 0))
    failed_reqs = int(http_failed.get("passes", 0))
    err_rate = float(http_failed.get("rate", http_failed.get("value", 0.0)))
    if total_reqs > 0 and failed_reqs == 0 and err_rate > 0:
        failed_reqs = round(err_rate * total_reqs)

    rps = float(http_reqs.get("rate", 0.0))
    rpm = rps * 60.0

    standard_keys = {
        "http_reqs",
        "http_req_failed",
        "http_req_duration",
        "http_req_sending",
        "http_req_waiting",
        "http_req_receiving",
        "http_req_connecting",
        "http_req_tls_handshaking",
        "http_req_blocked",
        "iteration_duration",
        "iterations",
        "dropped_iterations",
        "vus",
        "vus_max",
        "checks",
        "data_sent",
        "data_received",
        "group_duration",
    }
    custom_trends: Dict[str, Dict[str, float]] = {}
    for m_name, m_obj in metrics.items():
        if m_name not in standard_keys and not m_name.startswith("http_req_duration{") and isinstance(m_obj, dict):
            if m_obj.get("type") == "trend" or "p(95)" in m_obj:
                v = m_obj.get("values") if isinstance(m_obj.get("values"), dict) else m_obj
                custom_trends[m_name] = {
                    "avg": float(v.get("avg", 0.0)),
                    "med": float(v.get("med", 0.0)),
                    "min": float(v.get("min", 0.0)),
                    "max": float(v.get("max", 0.0)),
                    "p90": float(v.get("p(90)", 0.0)),
                    "p95": float(v.get("p(95)", 0.0)),
                }

    return K6SummaryMetrics(
        total_requests=total_reqs,
        failed_requests=failed_reqs,
        error_rate=err_rate,
        rps=rps,
        rpm=rpm,
        avg_ms=float(duration.get("avg", 0.0)),
        med_ms=float(duration.get("med", 0.0)),
        min_ms=float(duration.get("min", 0.0)),
        max_ms=float(duration.get("max", 0.0)),
        p90_ms=float(duration.get("p(90)", 0.0)),
        p95_ms=float(duration.get("p(95)", 0.0)),
        sending_avg_ms=float(sending.get("avg", 0.0)),
        sending_p95_ms=float(sending.get("p(95)", 0.0)),
        sending_min_ms=float(sending.get("min", 0.0)),
        sending_med_ms=float(sending.get("med", 0.0)),
        sending_p90_ms=float(sending.get("p(90)", 0.0)),
        sending_max_ms=float(sending.get("max", 0.0)),
        waiting_avg_ms=float(waiting.get("avg", 0.0)),
        waiting_p95_ms=float(waiting.get("p(95)", 0.0)),
        waiting_min_ms=float(waiting.get("min", 0.0)),
        waiting_med_ms=float(waiting.get("med", 0.0)),
        waiting_p90_ms=float(waiting.get("p(90)", 0.0)),
        waiting_max_ms=float(waiting.get("max", 0.0)),
        dropped_iterations=int(dropped.get("count", 0)),
        iterations=int(iterations.get("count", 0)),
        checks_passed=int(checks.get("passes", 0)),
        checks_failed=int(checks.get("fails", 0)),
        vus_max=int(vus_max.get("max", 0)),
        data_sent_bytes=float(data_sent.get("count", 0.0)),
        data_received_bytes=float(data_recv.get("count", 0.0)),
        expected_avg_ms=float(expected_duration.get("avg", 0.0)),
        expected_med_ms=float(expected_duration.get("med", 0.0)),
        expected_min_ms=float(expected_duration.get("min", 0.0)),
        expected_max_ms=float(expected_duration.get("max", 0.0)),
        expected_p90_ms=float(expected_duration.get("p(90)", 0.0)),
        expected_p95_ms=float(expected_duration.get("p(95)", 0.0)),
        custom_trends=custom_trends,
    )


_CHECK_FAILED_RE = re.compile(
    r"\[CHECK FAILED\]\s*(?:Time:\s*(?P<time>[^|\s]+)\s*\|\s*)?(?:File:\s*(?P<file>[^|\s]+)\s*\|\s*)?Duration:\s*(?P<dur>[\d.]+)ms"
)


def extract_failure_timeline(raw_log: str, limit: int = 12) -> List[Dict[str, str]]:
    """Extract structured failure events ([CHECK FAILED] + [STATUS CODE]) from raw k6 logs."""
    events: List[Dict[str, str]] = []
    cleaned = _ANSI_RE.sub("", raw_log or "")
    lines = cleaned.splitlines()
    for idx, ln in enumerate(lines):
        m = _CHECK_FAILED_RE.search(ln)
        if not m:
            continue
        ts = (m.group("time") or "").strip()
        if not ts:
            ts_m = re.search(r'time="([^"]+)"', ln)
            if ts_m:
                ts = ts_m.group(1)
        status_code = ""
        for look_ahead in range(idx + 1, min(idx + 5, len(lines))):
            sc_m = re.search(r"\[STATUS CODE\]\s*(\d+)", lines[look_ahead])
            if sc_m:
                status_code = sc_m.group(1)
                break
        events.append(
            {
                "time": ts or "-",
                "file": (m.group("file") or "-").strip(),
                "duration_ms": (m.group("dur") or "0").strip(),
                "status_code": status_code or "-",
            }
        )
        if len(events) >= limit:
            break
    return events


def _fmt_k6_ms(ms: float) -> str:
    return f"{ms / 1000.0:.2f}s" if ms >= 1000.0 else f"{ms:.2f}ms"


def format_k6_terminal_from_summary(summary_path: Path, scenario_label: str = "") -> str:
    """Format a clean k6-style summary block deterministically from --summary-export JSON."""
    data = json.loads(summary_path.read_text(encoding="utf-8"))
    metrics: Dict[str, Any] = data.get("metrics", {})

    def _vals(name: str) -> Dict[str, Any]:
        entry = metrics.get(name, {}) or {}
        if isinstance(entry, dict) and isinstance(entry.get("values"), dict):
            return entry["values"]
        return entry if isinstance(entry, dict) else {}

    def _trend_line(name: str) -> Optional[str]:
        d = _vals(name)
        if not d:
            return None
        return (
            f"     {name:<26}: avg={_fmt_k6_ms(float(d.get('avg', 0.0))):<8} "
            f"min={_fmt_k6_ms(float(d.get('min', 0.0))):<8} "
            f"med={_fmt_k6_ms(float(d.get('med', 0.0))):<8} "
            f"max={_fmt_k6_ms(float(d.get('max', 0.0))):<8} "
            f"p(90)={_fmt_k6_ms(float(d.get('p(90)', 0.0))):<8} "
            f"p(95)={_fmt_k6_ms(float(d.get('p(95)', 0.0)))}"
        )

    reqs = _vals("http_reqs")
    failed = _vals("http_req_failed")
    checks = _vals("checks")
    iters = _vals("iterations")
    vus = _vals("vus")
    vus_max = _vals("vus_max")
    sent = _vals("data_sent")
    recv = _vals("data_received")
    dropped = _vals("dropped_iterations")

    req_count = int(reqs.get("count", 0))
    rps = float(reqs.get("rate", 0.0))
    err_rate = float(failed.get("rate", failed.get("value", 0.0)))
    err_passes = int(failed.get("passes", round(err_rate * req_count)))
    chk_pass = int(checks.get("passes", 0))
    chk_fail = int(checks.get("fails", 0))
    chk_tot = chk_pass + chk_fail

    lines: List[str] = []
    if scenario_label or vus_max:
        lines.append(f"  scenarios: {scenario_label or 'default'} (max VUs={int(vus_max.get('max', 0))})")
    if chk_tot > 0:
        pct_ok = (chk_pass / chk_tot) * 100.0
        pct_fail = (chk_fail / chk_tot) * 100.0
        lines.extend(
            [
                f"     checks_total.......: {chk_tot}",
                f"     checks_succeeded...: {pct_ok:.2f}% {chk_pass} out of {chk_tot}",
                f"     checks_failed......: {pct_fail:.2f}% {chk_fail} out of {chk_tot}",
            ]
        )
    if recv:
        lines.append(f"     data_received......: {float(recv.get('count', 0))/1024:.1f} kB ({float(recv.get('rate', 0)):.1f} B/s)")
    if sent:
        lines.append(f"     data_sent..........: {float(sent.get('count', 0))/(1024*1024):.1f} MB ({float(sent.get('rate', 0))/(1024*1024):.2f} MB/s)")
    for metric_name in (
        "http_req_blocked",
        "http_req_connecting",
        "http_req_duration",
        "http_req_receiving",
        "http_req_sending",
        "http_req_waiting",
        "iteration_duration",
    ):
        row = _trend_line(metric_name)
        if row:
            lines.append(row)
    lines.append(f"     http_req_failed....: {err_rate*100:.2f}% ({err_passes} out of {req_count})")
    lines.append(f"     http_reqs..........: {req_count} ({rps:.2f}/s | {rps*60:.2f} RPM)")
    lines.append(f"     iterations.........: {int(iters.get('count', req_count))} ({float(iters.get('rate', rps)):.2f}/s)")
    if vus:
        lines.append(f"     vus................: {int(vus.get('value', 0))} min={int(vus.get('min', 0))} max={int(vus.get('max', 0))}")
    if vus_max:
        lines.append(f"     vus_max............: {int(vus_max.get('value', 0))} min={int(vus_max.get('min', 0))} max={int(vus_max.get('max', 0))}")
    if dropped:
        lines.append(f"     dropped_iterations.: {int(dropped.get('count', 0))}")
    return "\n".join(lines)


_PROGRESS_BAR_RE = re.compile(r"\[\s*\d+%\s*\]\s*\d+\s*VUs")
_ITERS_PROGRESS_RE = re.compile(r"\b\d+/\d+\s+iters,\s+\d+\s+per\s+VU\b")
_CONSOLE_MSG_RE = re.compile(r'msg="([^"]+)"')
_ASCII_LOGO_PREFIXES = ("/\\", "/  \\", "/‾", "/ _", "| |/", "|   (")


def extract_clean_k6_console(
    raw_log: str,
    summary_path: Optional[Path] = None,
    scenario_label: str = "",
) -> str:
    """Strip ANSI codes, SSH banners, and live progress ticks; keep start timestamp, scenarios, and final summary."""
    cleaned = _ANSI_RE.sub("", raw_log or "")
    raw_lines: List[str] = []
    for raw_line in cleaned.splitlines():
        seg = raw_line.rsplit("\r", 1)[-1].rstrip()
        if not seg.strip():
            raw_lines.append("")
            continue
        stripped = seg.strip()
        if "This is a private server" in stripped or "All connections are monitored" in stripped or "Disconnect IMMEDIATELY" in stripped:
            continue
        if set(stripped) <= {"#"} and len(stripped) >= 10:
            continue
        if stripped.startswith(_ASCII_LOGO_PREFIXES) or "Grafana" in stripped and "/‾‾/" in stripped:
            continue
        if stripped.startswith("running ("):
            continue
        if _PROGRESS_BAR_RE.search(stripped) or _ITERS_PROGRESS_RE.search(stripped):
            continue
        raw_lines.append(seg)

    started_line = ""
    scenario_lines: List[str] = []
    in_scenarios = False
    for ln in raw_lines:
        stripped = ln.strip()
        if "load test started:" in stripped and not started_line:
            m_msg = _CONSOLE_MSG_RE.search(stripped)
            started_line = (m_msg.group(1) if m_msg else stripped).strip()
        if stripped.startswith("scenarios:"):
            in_scenarios = True
            scenario_lines.append(ln)
            continue
        if in_scenarios:
            if not stripped or stripped.startswith(("time=", "█")):
                in_scenarios = False
            else:
                scenario_lines.append(ln)

    # Prefer final summary section ("█ THRESHOLDS" or "█ TOTAL RESULTS") without intermediate console logs
    body_start: Optional[int] = None
    for idx, ln in enumerate(raw_lines):
        s = ln.strip()
        if "█ THRESHOLDS" in s:
            body_start = idx
            break
        if "█ TOTAL RESULTS" in s and body_start is None:
            body_start = idx

    if body_start is not None:
        summary_body = [
            ln
            for ln in raw_lines[body_start:]
            if not (ln.strip().startswith("time=") and "level=info" in ln)
        ]
        candidate_parts: List[str] = []
        if started_line:
            candidate_parts.append(started_line)
        if scenario_lines:
            candidate_parts.extend(scenario_lines)
        if candidate_parts:
            candidate_parts.append("")
        candidate_parts.extend(summary_body)
        candidate = "\n".join(candidate_parts).strip()
        if "http_reqs" in candidate or "checks_total" in candidate:
            return candidate

    # Fallback when raw text already starts cleanly at scenarios: with http_reqs (e.g. unit fixtures)
    for idx, ln in enumerate(raw_lines):
        if "scenarios:" in ln:
            filtered = [
                x
                for x in raw_lines[idx:]
                if not (x.strip().startswith("time=") and "level=info" in x)
                and not x.strip().startswith(("execution:", "script:", "output:"))
            ]
            candidate = "\n".join(([started_line] if started_line else []) + filtered).strip()
            if "http_reqs" in candidate or "checks_total" in candidate:
                return candidate

    if summary_path and summary_path.exists():
        hdr = f"{started_line}\n" if started_line else ""
        return hdr + format_k6_terminal_from_summary(summary_path, scenario_label=scenario_label)

    return "\n".join(raw_lines).strip()


def _read_csv_points(csv_path: Path) -> tuple[Optional[float], Optional[float], List[tuple[float, float]], List[tuple[float, float]]]:
    """Read http_req_duration and http_req_failed points (timestamp_sec, value) from k6 CSV."""
    durations: List[tuple[float, float]] = []
    failed_pts: List[tuple[float, float]] = []
    min_ts: Optional[float] = None
    max_ts: Optional[float] = None

    with csv_path.open("r", encoding="utf-8", newline="") as f:
        reader = csv.DictReader(f)
        for row in reader:
            m_name = row.get("metric_name")
            if m_name not in {"http_req_duration", "http_req_failed", "http_reqs"}:
                continue
            try:
                ts = float(row["timestamp"])
                # Normalize if millisecond timestamp
                if ts > 1e12:
                    ts = ts / 1000.0
                val = float(row["metric_value"])
            except (KeyError, ValueError, TypeError):
                continue

            if min_ts is None or ts < min_ts:
                min_ts = ts
            if max_ts is None or ts > max_ts:
                max_ts = ts

            if m_name == "http_req_duration":
                durations.append((ts, val))
            elif m_name == "http_req_failed":
                failed_pts.append((ts, val))

    return min_ts, max_ts, durations, failed_pts


def slice_ramping_csv(
    csv_path: Path,
    stages: List[Dict[str, Any]],
    warmup_trim_sec: float = 15.0,
    sla_p95_ms: float = 3000.0,
    max_error_rate: float = 0.01,
) -> SteppedAnalysisResult:
    """Slice a ramping-vus k6 CSV into per-stage RPM, p95, plateau, and Candidate_RPM."""
    min_ts, max_ts, durations, failed_pts = _read_csv_points(csv_path)
    if min_ts is None or max_ts is None:
        return SteppedAnalysisResult(
            steps=[],
            candidate_rpm=None,
            candidate_vus=None,
            max_observed_rpm=0.0,
            plateau_step_index=None,
            breakpoint_step_index=None,
            completed_all_stages=False,
        )

    steps: List[StepMetric] = []
    cursor = min_ts
    total_planned_sec = sum(parse_duration_seconds(str(st["duration"])) for st in stages)
    observed_span_sec = max_ts - min_ts
    completed_all_stages = observed_span_sec >= (total_planned_sec - 5.0)

    for idx, st in enumerate(stages, start=1):
        dur_sec = parse_duration_seconds(str(st["duration"]))
        target_vus = int(st["target"])
        t_start = cursor
        t_end = cursor + dur_sec
        cursor = t_end

        if t_start > max_ts + 1.0:
            break

        effective_end = min(t_end, max_ts)
        # Skip warm-up trim only if enough duration remains
        trim = warmup_trim_sec if (effective_end - t_start) > (warmup_trim_sec + 15.0) else 0.0
        win_start = t_start + trim
        effective_sec = max(1.0, effective_end - win_start)

        step_durations = [v for ts, v in durations if win_start <= ts <= effective_end]
        step_failed = [v for ts, v in failed_pts if win_start <= ts <= effective_end]

        req_count = len(step_durations)
        if req_count == 0:
            continue

        failed_count = sum(1 for v in step_failed if v >= 1.0)
        err_rate = failed_count / len(step_failed) if step_failed else 0.0
        actual_rps = req_count / effective_sec
        actual_rpm = actual_rps * 60.0
        avg_ms = sum(step_durations) / req_count
        p95_ms = percentile(step_durations, 95.0)
        sla_ok = (err_rate < max_error_rate) and (p95_ms < sla_p95_ms)

        steps.append(
            StepMetric(
                step_index=idx,
                target_vus=target_vus,
                duration_sec=dur_sec,
                effective_sec=effective_sec,
                req_count=req_count,
                failed_count=failed_count,
                error_rate=err_rate,
                actual_rps=actual_rps,
                actual_rpm=actual_rpm,
                avg_ms=avg_ms,
                p95_ms=p95_ms,
                sla_passed=sla_ok,
            )
        )

    # Identify throughput plateau (< 5% growth with rising p95)
    plateau_idx: Optional[int] = None
    for i in range(1, len(steps)):
        prev = steps[i - 1]
        curr = steps[i]
        if prev.actual_rpm > 0:
            growth = (curr.actual_rpm - prev.actual_rpm) / prev.actual_rpm
            if growth < 0.05 and curr.p95_ms > prev.p95_ms:
                plateau_idx = prev.step_index
                break

    passing = [s for s in steps if s.sla_passed]
    best_passing = max(passing, key=lambda s: s.actual_rpm) if passing else None
    max_rpm = max((s.actual_rpm for s in steps), default=0.0)
    breakpoint_idx = steps[-1].step_index if (steps and not completed_all_stages) else None

    return SteppedAnalysisResult(
        steps=steps,
        candidate_rpm=round(best_passing.actual_rpm, 2) if best_passing else None,
        candidate_vus=best_passing.target_vus if best_passing else None,
        max_observed_rpm=round(max_rpm, 2),
        plateau_step_index=plateau_idx,
        breakpoint_step_index=breakpoint_idx,
        completed_all_stages=completed_all_stages,
    )


def analyze_sustained_slope(
    csv_path: Path,
    window_sec: float = 120.0,
    max_growth_ratio: float = 0.25,
) -> SlopeCheckResult:
    """Compare early vs late p95 latency in a sustained constant-arrival-rate run."""
    min_ts, max_ts, durations, _ = _read_csv_points(csv_path)
    if min_ts is None or max_ts is None or not durations:
        return SlopeCheckResult(
            early_p95_ms=0.0,
            late_p95_ms=0.0,
            delta_ms=0.0,
            growth_ratio=0.0,
            is_stable=True,
        )

    span = max_ts - min_ts
    effective_window = min(window_sec, max(30.0, span / 3.0))
    early_vals = [v for ts, v in durations if ts <= min_ts + effective_window]
    late_vals = [v for ts, v in durations if ts >= max_ts - effective_window]

    early_p95 = percentile(early_vals, 95.0)
    late_p95 = percentile(late_vals, 95.0)
    delta = late_p95 - early_p95
    ratio = (delta / early_p95) if early_p95 > 0 else 0.0

    # Stable if late p95 did not grow disproportionately (and under 300ms noise floor)
    is_stable = (ratio <= max_growth_ratio) or (delta <= 300.0)

    return SlopeCheckResult(
        early_p95_ms=round(early_p95, 2),
        late_p95_ms=round(late_p95, 2),
        delta_ms=round(delta, 2),
        growth_ratio=round(ratio, 4),
        is_stable=is_stable,
    )

