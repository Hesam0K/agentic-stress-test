"""Unit and end-to-end dry-run tests for the Agentic Stress Test Platform."""

from __future__ import annotations

import csv
import json
import sqlite3
from pathlib import Path
from typing import Dict

from langgraph.checkpoint.sqlite import SqliteSaver
from langgraph.types import Command

from src.graph.workflow import build_stress_test_graph
from src.llm.factory import extract_text, load_llm_config
from src.tools.curl_discovery import build_curl_command, infer_success_checks, parse_curl
from src.tools.glfm_reporter import build_final_stress_report, sanitize_glfm, validate_glfm
from src.tools.k6_analyzer import (
    K6SummaryMetrics,
    analyze_sustained_slope,
    extract_clean_k6_console,
    parse_summary_json,
    slice_ramping_csv,
)
from src.tools.vm_runner import K6RunResult, VMConnectivityResult


def test_llm_factory_provider_switching(monkeypatch):
    monkeypatch.setenv("LLM_PROVIDER", "openai_compatible")
    monkeypatch.setenv("LLM_MODEL", "deepseek-chat")
    monkeypatch.setenv("LLM_API_KEY", "sk-test")
    monkeypatch.setenv("LLM_BASE_URL", "https://api.deepseek.com/v1")
    monkeypatch.delenv("LLM_SUPPORTS_VISION", raising=False)

    cfg = load_llm_config()
    assert cfg.provider == "openai_compatible"
    assert cfg.model == "deepseek-chat"
    assert cfg.base_url == "https://api.deepseek.com/v1"
    assert cfg.supports_vision is False

    msg = type("Msg", (), {"content": [{"type": "text", "text": "hello"}, {"type": "text", "text": "world"}]})()
    assert extract_text(msg) == "hello\nworld"


def test_curl_parser_and_contract_inference():
    sample = """curl --location 'http://service.internal.example.com/predict' \\
      --header 'Content-Type: multipart/form-data' \\
      --form 'gt_text="تست متن"' \\
      --form 'video=@"sample_speaking_video.mp4"'"""

    parsed = parse_curl(sample)
    assert parsed.method == "POST"
    assert parsed.host == "service.internal.example.com"
    assert parsed.port == 80
    assert "Content-Type" not in parsed.headers
    assert parsed.form_fields["gt_text"] == "تست متن"
    assert parsed.file_fields["video"] == "sample_speaking_video.mp4"

    rebuilt = build_curl_command(parsed, resolve_ip="198.51.100.10")
    assert "--resolve service.internal.example.com:80:198.51.100.10" in rebuilt
    assert "Expect:" in rebuilt
    assert "--noproxy" in rebuilt

    checks = infer_success_checks(
        200,
        {"status": 200, "data": {"message": "success", "similarity": 0.91}},
    )
    assert {"path": "status", "op": "eq", "value": 200} in checks
    assert {"path": "data.message", "op": "eq", "value": "success"} in checks
    assert {"path": "data.similarity", "op": "exists"} in checks


def _write_csv(path: Path, rows: list[tuple[str, float, float]]) -> None:
    with path.open("w", encoding="utf-8", newline="") as f:
        w = csv.writer(f)
        w.writerow(["metric_name", "timestamp", "metric_value"])
        for m, ts, val in rows:
            w.writerow([m, f"{ts:.3f}", f"{val:.3f}"])


def test_k6_analyzer_summary_stepped_and_slope(tmp_path: Path):
    summary_path = tmp_path / "summary.json"
    summary_path.write_text(
        json.dumps(
            {
                "metrics": {
                    "http_reqs": {"values": {"count": 1200, "rate": 4.0}},
                    "http_req_failed": {"values": {"rate": 0.0, "passes": 0}},
                    "http_req_duration": {
                        "values": {"avg": 1100.0, "med": 1000.0, "min": 600.0, "max": 2900.0, "p(90)": 2100.0, "p(95)": 2400.0}
                    },
                    "http_req_sending": {
                        "values": {"min": 10.0, "med": 95.0, "avg": 120.0, "p(90)": 200.0, "p(95)": 240.0, "max": 350.0}
                    },
                    "http_req_waiting": {
                        "values": {"min": 500.0, "med": 890.0, "avg": 970.0, "p(90)": 1850.0, "p(95)": 2150.0, "max": 2700.0}
                    },
                    "dropped_iterations": {"values": {"count": 0}},
                }
            }
        ),
        encoding="utf-8",
    )
    m = parse_summary_json(summary_path)
    assert m.rpm == 240.0
    assert m.p95_ms == 2400.0
    assert m.sending_min_ms == 10.0
    assert m.sending_avg_ms == 120.0
    assert m.sending_max_ms == 350.0
    assert m.waiting_min_ms == 500.0
    assert m.waiting_avg_ms == 970.0
    assert m.waiting_max_ms == 2700.0

    clean_console = extract_clean_k6_console(
        "### private server ###\n\x1b[32mrunning (1m)\x1b[0m\n  scenarios: (100.00%) 1 scenario\n     http_reqs: 1200\n",
        summary_path=summary_path,
    )
    assert "private server" not in clean_console
    assert "\x1b" not in clean_console
    assert "scenarios:" in clean_console

    # Also verify flat k6 --summary-export schema (without nested 'values')
    flat_summary = tmp_path / "flat_summary.json"
    flat_summary.write_text(
        json.dumps(
            {
                "metrics": {
                    "http_reqs": {"count": 1, "rate": 0.35},
                    "http_req_failed": {"passes": 0, "fails": 1, "value": 0},
                    "http_req_duration": {"avg": 2811.4, "med": 2811.4, "min": 2811.4, "max": 2811.4, "p(90)": 2811.4, "p(95)": 2811.4},
                    "checks": {"passes": 3, "fails": 0, "value": 1},
                    "vus_max": {"value": 1, "min": 1, "max": 1},
                }
            }
        ),
        encoding="utf-8",
    )
    fm = parse_summary_json(flat_summary)
    assert fm.total_requests == 1
    assert fm.error_rate == 0.0
    assert fm.checks_passed == 3
    assert fm.checks_failed == 0
    assert fm.p95_ms == 2811.4

    # Stepped CSV: 3 stages of 60s each starting at t=1000
    csv_rows: list[tuple[str, float, float]] = []
    # Stage 1: 60 reqs @ 1200ms (passes SLA)
    for k in range(60):
        t = 1000.0 + k * 0.95
        csv_rows.append(("http_req_duration", t, 1200.0))
        csv_rows.append(("http_req_failed", t, 0.0))
    # Stage 2: 180 reqs @ 2100ms (passes SLA, 180 RPM)
    for k in range(180):
        t = 1060.0 + k * 0.33
        csv_rows.append(("http_req_duration", t, 2100.0))
        csv_rows.append(("http_req_failed", t, 0.0))
    # Stage 3: 182 reqs @ 4500ms (plateau < 5% and p95 > 3000ms)
    for k in range(182):
        t = 1120.0 + k * 0.32
        csv_rows.append(("http_req_duration", t, 4500.0))
        csv_rows.append(("http_req_failed", t, 0.0))

    ramping_csv = tmp_path / "ramping.csv"
    _write_csv(ramping_csv, csv_rows)
    stepped = slice_ramping_csv(
        ramping_csv,
        stages=[{"duration": "1m", "target": 2}, {"duration": "1m", "target": 6}, {"duration": "1m", "target": 10}],
    )
    assert len(stepped.steps) == 3
    assert stepped.candidate_vus == 6
    assert stepped.plateau_step_index == 2
    assert stepped.completed_all_stages is True

    # Slope instability test (early 1500ms -> late 2800ms)
    slope_csv = tmp_path / "slope.csv"
    slope_rows = []
    for k in range(100):
        slope_rows.append(("http_req_duration", 2000.0 + k, 1500.0))
    for k in range(100):
        slope_rows.append(("http_req_duration", 2400.0 + k, 2800.0))
    _write_csv(slope_csv, slope_rows)
    slope = analyze_sustained_slope(slope_csv, window_sec=120.0)
    assert slope.is_stable is False


def test_glfm_sanitizer_and_report_builder():
    dirty = (
        "---\n## 🎯 نتیجه‌گیری نهایی\nخلاصه\n---\n"
        "* مورد: {+با `code` و **بولد**+}\n"
        "* هماهنگی: `@qa.tester`\n"
        "* ارجاع: در [کامنت 6976585](https://gitlab.example.com/p/-/work_items/504#note_6976585)\n"
        "۱. مورد اول\n"
    )
    cleaned = sanitize_glfm(dirty)
    assert "{+با code و بولد+}" in cleaned
    assert "`@qa.tester`" not in cleaned
    assert "@qa.tester" in cleaned
    assert "[**این کامنت**](https://gitlab.example.com/p/-/work_items/504#note_6976585)" in cleaned
    assert "1. مورد اول" in cleaned

    report = build_final_stress_report(
        service_name="lipReading",
        architecture_flavor="کندویی غیر رمزنگاری‌شده",
        target_url="http://example.local/lipReading",
        curl_masked="curl -k http://example.local/lipReading",
        target_rpm=300.0,
        execution_timestamp="2026-12-12 11:00 UTC",
        script_name="k6_parametric_template.js",
        summary_run=K6SummaryMetrics(
            total_requests=3100,
            failed_requests=0,
            error_rate=0.0,
            rps=5.17,
            rpm=310.0,
            avg_ms=1750.0,
            med_ms=1700.0,
            min_ms=900.0,
            max_ms=2950.0,
            p90_ms=2450.0,
            p95_ms=2720.0,
            sending_avg_ms=90.0,
            sending_p95_ms=180.0,
            waiting_avg_ms=1660.0,
            waiting_p95_ms=2540.0,
        ),
        grafana_notes="مصرف CPU در بازه ۶۲٪ تا ۷۴٪ و بدون نشت رم بود.",
    )
    assert validate_glfm(report) == []


def test_langgraph_full_8stage_dry_run_with_sqlite_and_interrupt(tmp_path: Path, monkeypatch):
    monkeypatch.setattr("src.graph.workflow.PROJECT_ROOT", tmp_path)
    (tmp_path / "templates").mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(tmp_path / "ckpt.db"), check_same_thread=False)
    saver = SqliteSaver(conn)

    attempt_counter = {"phase4": 0}

    def fake_probe(url: str, host: str, port: int, resolve_ip: str) -> VMConnectivityResult:
        return VMConnectivityResult(
            status="CONNECTED",
            needs_host_resolve=True,
            resolve_ip=resolve_ip,
            k6_version="k6 v2.0.0-rc1",
            has_gzip=True,
            http_status=200,
        )

    def fake_discovery(state):
        return 200, {"status": 200, "data": {"message": "success", "similarity": 0.9}}, ""

    def fake_runner(
        mode, run_id: str, test_id: str, script_path: Path, env_vars: Dict[str, str], results_dir: Path, collect_csv: bool
    ) -> K6RunResult:
        results_dir.mkdir(parents=True, exist_ok=True)
        summary_p = results_dir / f"{test_id}_summary.json"
        csv_p = (results_dir / f"{test_id}_metrics.csv") if collect_csv else None

        if test_id == "p1_sanity_1x1":
            reqs, p95, rps = 1, 1500.0, 0.6
        elif test_id == "p2_light_5x5":
            reqs, p95, rps = 25, 1800.0, 2.0
        elif test_id == "p3_smoke_3vus_5m":
            reqs, p95, rps = 600, 1900.0, 2.0
        elif test_id == "p3_ramping_vus":
            reqs, p95, rps = 1500, 2500.0, 4.2
            rows = []
            for k in range(120):
                rows.append(("http_req_duration", 1000.0 + k * 0.45, 1600.0))
                rows.append(("http_req_failed", 1000.0 + k * 0.45, 0.0))
            for k in range(250):
                rows.append(("http_req_duration", 1060.0 + k * 0.23, 2400.0))
                rows.append(("http_req_failed", 1060.0 + k * 0.23, 0.0))
            assert csv_p is not None
            _write_csv(csv_p, rows)
        elif test_id == "p3_confirm_5vus_5m":
            reqs, p95, rps = 900, 2200.0, 3.0
        elif test_id == "p3_confirm_10vus_10m":
            reqs, p95, rps = 2600, 2600.0, 4.33
        elif test_id.startswith("p4_sustained_"):
            attempt_counter["phase4"] += 1
            if attempt_counter["phase4"] == 1:
                # First attempt fails SLA p95 -> triggers 0.90x retry loop!
                reqs, p95, rps = 2500, 3300.0, 4.17
            else:
                # Second attempt passes SLA cleanly at >= 200 RPM -> unlocks Phase 5!
                reqs, p95, rps = 2250, 2450.0, 3.75
            assert csv_p is not None
            _write_csv(csv_p, [("http_req_duration", 3000.0 + k * 2.0, p95 - 100.0) for k in range(300)])
        else:
            reqs, p95, rps = 1200, 2300.0, 3.5

        summary_p.write_text(
            json.dumps(
                {
                    "metrics": {
                        "http_reqs": {"values": {"count": reqs, "rate": rps}},
                        "http_req_failed": {"values": {"rate": 0.0, "passes": 0}},
                        "http_req_duration": {
                            "values": {"avg": p95 * 0.7, "med": p95 * 0.68, "min": 800.0, "max": p95 + 300.0, "p(90)": p95 * 0.92, "p(95)": p95}
                        },
                        "http_req_sending": {
                            "values": {"min": 12.0, "med": 65.0, "avg": 80.0, "p(90)": 130.0, "p(95)": 150.0, "max": 220.0}
                        },
                        "http_req_waiting": {
                            "values": {
                                "min": 750.0,
                                "med": p95 * 0.62,
                                "avg": p95 * 0.65,
                                "p(90)": p95 * 0.88,
                                "p(95)": p95 - 150.0,
                                "max": p95 + 120.0,
                            }
                        },
                        "dropped_iterations": {"values": {"count": 0}},
                    }
                }
            ),
            encoding="utf-8",
        )
        return K6RunResult(
            test_id=test_id,
            exit_code=0,
            aborted_early=False,
            summary_path=summary_p,
            csv_path=csv_p,
            metrics=parse_summary_json(summary_p),
        )

    app = build_stress_test_graph(
        checkpointer=saver,
        runner_fn=fake_runner,
        probe_fn=fake_probe,
        discovery_fn=fake_discovery,
    )
    cfg = {"configurable": {"thread_id": "dry-run-504"}}

    initial = {
        "run_id": "dry_504",
        "issue_iid": 504,
        "service_name": "lipReading",
        "architecture_flavor": "کندویی غیر رمزنگاری‌شده",
        "curl_command": "curl --location 'http://service.internal.example.com/predict' --form 'gt_text=\"سلام\"' --form 'video=@\"v1.mp4\"'",
        "target_rpm": 300.0,
        "phase5_gate_rpm": 200.0,
        "execution_mode": "vm",
        "file_specs": [{"video": {"path": "video1.mp4", "name": "video1.mp4", "mime": "video/mp4"}}],
        "data_dir": "/tmp/fake_data",
        "ramping_stages": [{"duration": "1m", "target": 5}, {"duration": "1m", "target": 10}],
        "cool_down_sec": 0.0,
    }

    mid = app.invoke(initial, config=cfg)
    assert "__interrupt__" in mid
    assert mid["phase4_attempts"] == 2
    assert mid["sustained_passed"] is True
    assert mid["phase5_executed"] is True

    final = app.invoke(
        Command(resume={"grafana_notes": "CPU بین ۶۰٪ تا ۷۵٪ پایدار بود و Swap صفر ماند.", "grafana_complete": True}),
        config=cfg,
    )
    assert final["status"] == "COMPLETED"
    assert final["glfm_violations"] == []
    assert Path(final["preview_path"]).exists()
    assert "## 🎯 نتیجه‌گیری نهایی" in final["final_report_md"]


def test_discovery_502_logs_gateway_body():
    attempts = {"n": 0}

    def always_502(state):
        attempts["n"] += 1
        return 502, {"data": {"message": {"en": "Error while piping a stream"}}, "meta": {"code": "badGateway"}}, ""

    app = build_stress_test_graph(
        probe_fn=lambda url, host, port, resolve_ip: VMConnectivityResult(status="CONNECTED", needs_host_resolve=True),
        discovery_fn=always_502,
    )
    out = app.invoke(
        {
            "run_id": "test_502",
            "service_name": "lipReading",
            "curl_command": "curl --location 'http://service.internal.example.com/predict' --form 'gt_text=\"hi\"'",
            "execution_mode": "vm",
            "cool_down_sec": 0.0,
        }
    )
    assert attempts["n"] == 3
    assert out["status"] == "BLOCKED"
    assert "after 3 attempts" in out["error_message"]
    assert "HTTP 502" in out["error_message"]
    assert "badGateway" in out["error_message"]


def test_discovery_recovers_within_3_retries(tmp_path: Path):
    attempts = {"n": 0}

    def flaky_then_ok(state):
        attempts["n"] += 1
        if attempts["n"] < 3:
            return 502, {"meta": {"code": "badGateway"}}, ""
        return 200, {"status": 200, "data": {"message": "success", "similarity": 50}}, ""

    def fake_runner(mode, run_id, test_id, script_path, env_vars, results_dir, collect_csv):
        # Return passing 1x1 then stop before smoke via interrupt or mock failure on phase 2
        p = tmp_path / f"{test_id}_summary.json"
        p.write_text(
            json.dumps(
                {
                    "metrics": {
                        "http_reqs": {"values": {"count": 1 if test_id == "p1_sanity_1x1" else 0, "rate": 1.0}},
                        "http_req_failed": {"values": {"rate": 0.0 if test_id == "p1_sanity_1x1" else 1.0, "passes": 0}},
                        "http_req_duration": {"values": {"avg": 1000, "med": 1000, "min": 1000, "max": 1000, "p(90)": 1000, "p(95)": 1000}},
                        "checks": {"values": {"passes": 3, "fails": 0}},
                    }
                }
            ),
            encoding="utf-8",
        )
        from src.tools.k6_analyzer import parse_summary_json

        return K6RunResult(test_id=test_id, exit_code=0, aborted_early=False, summary_path=p, csv_path=None, metrics=parse_summary_json(p))

    app = build_stress_test_graph(
        probe_fn=lambda url, host, port, resolve_ip: VMConnectivityResult(status="CONNECTED", needs_host_resolve=True),
        discovery_fn=flaky_then_ok,
        runner_fn=fake_runner,
    )
    out = app.invoke(
        {
            "run_id": "test_retry_ok",
            "service_name": "lipReading",
            "curl_command": "curl --location 'http://service.internal.example.com/predict' --form 'gt_text=\"hi\"'",
            "execution_mode": "vm",
            "cool_down_sec": 0.0,
        }
    )
    assert attempts["n"] == 3
    assert out["expected_status"] == "200"
    assert len(out["history"]) == 2


def test_chronic_sla_p95_breach_skips_phase4_retry(tmp_path: Path, monkeypatch):
    monkeypatch.setattr("src.graph.workflow.PROJECT_ROOT", tmp_path)
    conn = sqlite3.connect(str(tmp_path / "ckpt_chronic.db"), check_same_thread=False)
    saver = SqliteSaver(conn)

    phase4_calls = {"n": 0}

    def fake_probe(url: str, host: str, port: int, resolve_ip: str) -> VMConnectivityResult:
        return VMConnectivityResult(status="CONNECTED", needs_host_resolve=True, resolve_ip=resolve_ip)

    def fake_discovery(state):
        return 200, {"status": 200, "data": {"message": "success"}}, ""

    def fake_runner(
        mode, run_id: str, test_id: str, script_path: Path, env_vars: Dict[str, str], results_dir: Path, collect_csv: bool
    ) -> K6RunResult:
        results_dir.mkdir(parents=True, exist_ok=True)
        summary_p = results_dir / f"{test_id}_summary.json"
        csv_p = (results_dir / f"{test_id}_metrics.csv") if collect_csv else None

        if test_id == "p1_sanity_1x1":
            reqs, p95, rps = 1, 1800.0, 0.55
        elif test_id == "p2_light_5x5":
            reqs, p95, rps = 25, 9700.0, 0.88
        elif test_id == "p3_smoke_3vus_5m":
            reqs, p95, rps = 274, 6110.0, 0.90
        elif test_id == "p3_ramping_vus":
            reqs, p95, rps = 639, 8730.0, 1.05
            rows = []
            for k in range(30):
                rows.append(("http_req_duration", 1000.0 + k * 1.9, 4410.0))
                rows.append(("http_req_failed", 1000.0 + k * 1.9, 0.0))
            for k in range(45):
                rows.append(("http_req_duration", 1060.0 + k * 1.2, 8860.0))
                rows.append(("http_req_failed", 1060.0 + k * 1.2, 0.0))
            assert csv_p is not None
            _write_csv(csv_p, rows)
        elif test_id.startswith("p4_sustained_"):
            phase4_calls["n"] += 1
            reqs, p95, rps = 791, 9444.0, 1.31
            assert csv_p is not None
            _write_csv(csv_p, [("http_req_duration", 3000.0 + k * 2.0, 9000.0) for k in range(300)])
        else:
            reqs, p95, rps = 100, 5000.0, 1.0

        summary_p.write_text(
            json.dumps(
                {
                    "metrics": {
                        "http_reqs": {"values": {"count": reqs, "rate": rps}},
                        "http_req_failed": {"values": {"rate": 0.0, "passes": 0}},
                        "http_req_duration": {
                            "values": {"avg": p95 * 0.6, "med": p95 * 0.55, "min": 1500.0, "max": p95 + 2000.0, "p(90)": p95 * 0.85, "p(95)": p95}
                        },
                        "http_req_sending": {
                            "values": {"min": 2.5, "med": 8.0, "avg": 10.0, "p(90)": 20.0, "p(95)": 25.0, "max": 60.0}
                        },
                        "http_req_waiting": {
                            "values": {
                                "min": 1450.0,
                                "med": p95 * 0.54,
                                "avg": p95 * 0.58,
                                "p(90)": p95 * 0.84,
                                "p(95)": p95 - 25.0,
                                "max": p95 + 1950.0,
                            }
                        },
                        "dropped_iterations": {"values": {"count": 0}},
                    }
                }
            ),
            encoding="utf-8",
        )
        return K6RunResult(
            test_id=test_id,
            exit_code=99,
            aborted_early=False,
            summary_path=summary_p,
            csv_path=csv_p,
            metrics=parse_summary_json(summary_p),
        )

    app = build_stress_test_graph(
        checkpointer=saver,
        runner_fn=fake_runner,
        probe_fn=fake_probe,
        discovery_fn=fake_discovery,
    )
    cfg = {"configurable": {"thread_id": "dry-run-chronic"}}
    mid = app.invoke(
        {
            "run_id": "dry_chronic",
            "issue_iid": 504,
            "service_name": "lipReading",
            "architecture_flavor": "کندویی غیر رمزنگاری‌شده",
            "curl_command": "curl --location 'http://service.internal.example.com/predict' --form 'gt_text=\"سلام\"' --form 'video=@\"v1.mp4\"'",
            "target_rpm": 300.0,
            "phase5_gate_rpm": 200.0,
            "execution_mode": "vm",
            "file_specs": [{"video": {"path": "video1.mp4", "name": "video1.mp4", "mime": "video/mp4"}}],
            "data_dir": "/tmp/fake_data",
            "ramping_stages": [{"duration": "1m", "target": 1}, {"duration": "1m", "target": 8}],
            "cool_down_sec": 0.0,
            "max_phase4_attempts": 3,
        },
        config=cfg,
    )
    assert "__interrupt__" in mid
    assert mid["__interrupt__"][0].value["phase"] == "phase6_grafana_validation"
    assert phase4_calls["n"] == 1
    assert mid["phase4_attempts"] == 1
    assert mid["sustained_passed"] is False

    final = app.invoke(
        Command(
            resume={
                "grafana_notes": "سقف مصرف CPU روی هر دو کانتینر به ۹۵٪ و رم به ۳۶٪ رسید؛ Load بالاتر از ۱۶ هسته بود.",
                "grafana_resource_brief": "حداکثر CPU برابر 95.8%، رم حداکثر 36.4% بدون Swap، اما Load 1 تا 42.5 اوج گرفت.",
                "grafana_image_links_by_test": {
                    "smoke": [["نمودار اسموک ۱", "/uploads/s1.png"], ["نمودار اسموک ۲", "/uploads/s2.png"]],
                    "ramping": [["نمودار پله‌ای ۱", "/uploads/r1.png"], ["نمودار پله‌ای ۲", "/uploads/r2.png"]],
                    "sustained": [["نمودار پایداری ۱", "/uploads/p1.png"], ["نمودار پایداری ۲", "/uploads/p2.png"]],
                },
                "grafana_complete": True,
            }
        ),
        config=cfg,
    )
    md = final["final_report_md"]
    assert final["status"] == "COMPLETED"
    assert final["glfm_violations"] == []
    # 1) All 3 main tests have individual sections, timestamps, clean terminal outputs, and Grafana details
    assert "### آزمون 1 —" in md
    assert "### آزمون 2 —" in md
    assert "### آزمون 3 —" in md
    assert md.count("مشاهده خروجی تمیز ترمینال آزمون") == 3
    assert "/uploads/s1.png" in md and "/uploads/r1.png" in md and "/uploads/p1.png" in md
    # 2) Zero '-' dashes in SLA timing table for sending & waiting rows
    assert "مقدار `-`" not in md
    # 3) All 4 required items inside Executive Summary
    assert "نرخ پایدار سرویس با منابع کنونی" in md
    assert "زمان پاسخگویی تحت این فشار" in md
    assert "حداکثر نرخ خدمات‌رسانی قبل از نقض استاندارد" in md
    assert "0 req/s" in md
    assert "وضعیت منابع و یافته‌های گرافانا" in md


