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


def test_discovery_502_logs_gateway_body(tmp_path: Path, monkeypatch):
    monkeypatch.setattr("src.graph.workflow.PROJECT_ROOT", tmp_path)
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


def test_discovery_recovers_within_3_retries(tmp_path: Path, monkeypatch):
    monkeypatch.setattr("src.graph.workflow.PROJECT_ROOT", tmp_path)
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
    # 1) All 3 main tests have flat individual collapsible sections, timestamps, clean terminal outputs, and Grafana details
    assert "آزمون 1 —" in md
    assert "آزمون 2 —" in md
    assert "آزمون 3 —" in md
    assert md.count("و خروجی کامل کنسول</summary>") == 3
    assert "/uploads/s1.png" in md and "/uploads/r1.png" in md and "/uploads/p1.png" in md
    # 2) Unified k6 table avoids repetitive 'مقدار' and placeholder dashes
    assert "مقدار `-`" not in md
    # 3) All 4 required items inside Executive Summary
    assert "نرخ پایدار سرویس با منابع کنونی" in md
    assert "زمان پاسخگویی و آستانه SLA" in md
    assert "حداکثر نرخ خدمات‌رسانی قبل از نقض استاندارد" in md
    assert "0 req/s" in md
    assert "وضعیت منابع و علت ریشه‌ای (Grafana)" in md


def test_local_mode_checks_connectivity_prompts_media_and_skips_grafana(tmp_path: Path, monkeypatch):
    monkeypatch.setattr("src.graph.workflow.PROJECT_ROOT", tmp_path)
    media_dir = tmp_path / "local_videos"
    media_dir.mkdir(parents=True, exist_ok=True)
    (media_dir / "clip1.mp4").write_bytes(b"video1")
    (media_dir / "clip2.mp4").write_bytes(b"video2")

    local_probe_calls = {"n": 0}

    def fake_local_probe(url: str, host: str, port: int, resolve_ip: str) -> VMConnectivityResult:
        local_probe_calls["n"] += 1
        return VMConnectivityResult(status="CONNECTED", needs_host_resolve=False, k6_version="k6 v2.3.0")

    def fake_runner(mode, run_id, test_id, script_path, env_vars, results_dir, collect_csv):
        assert mode == "local"
        results_dir.mkdir(parents=True, exist_ok=True)
        summary_p = results_dir / f"{test_id}_summary.json"
        csv_p = (results_dir / f"{test_id}_metrics.csv") if collect_csv else None
        reqs, p95, rps = (1, 1400.0, 0.7) if test_id == "p1_sanity_1x1" else (25 if test_id == "p2_light_5x5" else 200, 1900.0, 2.5)
        if test_id == "p3_ramping_vus":
            rows = [("http_req_duration", 1000.0 + k * 0.5, 1900.0) for k in range(100)]
            rows += [("http_req_failed", 1000.0 + k * 0.5, 0.0) for k in range(100)]
            _write_csv(csv_p, rows)
        elif test_id.startswith("p4_sustained_"):
            _write_csv(csv_p, [("http_req_duration", 2000.0 + k * 2.0, 1950.0) for k in range(120)])
        summary_p.write_text(
            json.dumps(
                {
                    "metrics": {
                        "http_reqs": {"values": {"count": reqs, "rate": rps}},
                        "http_req_failed": {"values": {"rate": 0.0, "passes": 0}},
                        "http_req_duration": {"values": {"avg": 1300.0, "med": 1200.0, "min": 700.0, "max": 2400.0, "p(90)": 1800.0, "p(95)": p95}},
                        "http_req_sending": {"values": {"min": 1.0, "med": 3.0, "avg": 4.0, "p(90)": 7.0, "p(95)": 9.0, "max": 15.0}},
                        "http_req_waiting": {"values": {"min": 690.0, "med": 1190.0, "avg": 1295.0, "p(90)": 1790.0, "p(95)": p95 - 10.0, "max": 2380.0}},
                        "dropped_iterations": {"values": {"count": 0}},
                    }
                }
            ),
            encoding="utf-8",
        )
        return K6RunResult(test_id=test_id, exit_code=0, aborted_early=False, summary_path=summary_p, csv_path=csv_p, metrics=parse_summary_json(summary_p))

    conn = sqlite3.connect(str(tmp_path / "local.db"), check_same_thread=False)
    app = build_stress_test_graph(
        checkpointer=SqliteSaver(conn),
        runner_fn=fake_runner,
        local_probe_fn=fake_local_probe,
        discovery_fn=lambda st: (200, {"status": 200, "data": {"message": "success"}}, ""),
    )
    cfg = {"configurable": {"thread_id": "local-skip-graf"}}
    paused = app.invoke(
        {
            "run_id": "local_run",
            "service_name": "SpeechService",
            "curl_command": "curl --location 'http://service.internal.example.com/predict' --form 'video=@\"missing.mp4\"'",
            "execution_mode": "local",
            "skip_grafana": True,
            "active_workers": 4,
            "infra_notes": "۴ ورکر فعال پشت گیت‌وی",
            "ramping_stages": [{"duration": "1m", "target": 4}],
            "cool_down_sec": 0.0,
        },
        config=cfg,
    )
    assert local_probe_calls["n"] == 1
    assert "__interrupt__" in paused
    assert paused["__interrupt__"][0].value["phase"] == "local_media_required"

    # Provide local_media_dir -> completes cleanly without stopping at Phase 6!
    done = app.invoke(Command(resume={"local_media_dir": str(media_dir)}), config=cfg)
    assert done["status"] == "COMPLETED"
    assert len(done["file_specs"]) == 2
    assert done["glfm_violations"] == []
    assert "4` ورکر فعال" in done["final_report_md"]
    assert "پایش گرافانا در این آزمون غیرفعال" in done["final_report_md"]


def test_web_panel_mvp_api_and_grafana_staging(tmp_path: Path, monkeypatch):
    import time
    from fastapi.testclient import TestClient
    from src.web.app import create_app

    monkeypatch.setattr("src.graph.workflow.PROJECT_ROOT", tmp_path)
    monkeypatch.setattr("src.web.app.PROJECT_ROOT", tmp_path)

    def _factory(checkpointer):
        def fake_probe(url, host, port, resolve_ip):
            return VMConnectivityResult(status="CONNECTED", needs_host_resolve=True, resolve_ip=resolve_ip or "198.51.100.10")

        def fake_runner(mode, run_id, test_id, script_path, env_vars, results_dir, collect_csv):
            results_dir.mkdir(parents=True, exist_ok=True)
            sp = results_dir / f"{test_id}_summary.json"
            cp = (results_dir / f"{test_id}_metrics.csv") if collect_csv else None
            if cp is not None:
                _write_csv(cp, [("http_req_duration", 1000.0 + k, 1800.0) for k in range(80)])
            reqs = 1 if test_id == "p1_sanity_1x1" else (25 if test_id == "p2_light_5x5" else 200)
            sp.write_text(
                json.dumps(
                    {
                        "metrics": {
                            "http_reqs": {"values": {"count": reqs, "rate": 3.5}},
                            "http_req_failed": {"values": {"rate": 0.0, "passes": 0}},
                            "http_req_duration": {"values": {"avg": 1200.0, "med": 1100.0, "min": 700.0, "max": 2200.0, "p(90)": 1700.0, "p(95)": 1900.0}},
                            "http_req_sending": {"values": {"min": 2.0, "med": 4.0, "avg": 5.0, "p(90)": 8.0, "p(95)": 10.0, "max": 20.0}},
                            "http_req_waiting": {"values": {"min": 690.0, "med": 1090.0, "avg": 1190.0, "p(90)": 1690.0, "p(95)": 1890.0, "max": 2180.0}},
                            "dropped_iterations": {"values": {"count": 0}},
                        }
                    }
                ),
                encoding="utf-8",
            )
            return K6RunResult(test_id=test_id, exit_code=0, aborted_early=False, summary_path=sp, csv_path=cp, metrics=parse_summary_json(sp))

        return build_stress_test_graph(
            checkpointer=checkpointer,
            runner_fn=fake_runner,
            probe_fn=fake_probe,
            discovery_fn=lambda st: (200, {"status": 200, "data": {"message": "success"}}, ""),
        )

    web_app = create_app(db_path=tmp_path / "web_test.db", graph_factory=_factory)
    client = TestClient(web_app)

    assert client.get("/").status_code == 200
    assert client.get("/api/health").json()["status"] == "ok"

    resp = client.post(
        "/api/runs",
        json={
            "thread_id": "web_demo_1",
            "service_name": "SpeechService",
            "curl_command": "curl --location 'http://service.internal.example.com/predict' --form 'gt_text=\"hi\"'",
            "execution_mode": "vm",
            "active_workers": 4,
            "interactive_approval": False,
            "cool_down_sec": 0.0,
        },
    )
    assert resp.status_code == 202

    # Wait briefly for background thread to hit Phase 6 Grafana interrupt
    snap = {}
    for _ in range(40):
        snap = client.get("/api/runs/web_demo_1").json()
        if not snap["is_working"] and snap["interrupts"]:
            break
        time.sleep(0.05)
    assert snap["interrupts"][0]["phase"] == "phase6_grafana_validation"

    # Stage smoke bucket first (auto_resume=false), then sustained bucket (auto_resume=true)
    up1 = client.post(
        "/api/runs/web_demo_1/grafana",
        data={"bucket": "smoke", "auto_resume": "false"},
        files={"files": ("smoke-1.png", b"png1", "image/png")},
    )
    assert up1.status_code == 200
    up2 = client.post(
        "/api/runs/web_demo_1/grafana",
        data={"bucket": "sustained", "notes": "CPU 55%, RAM 30%, Swap 0%", "auto_resume": "true"},
        files={"files": ("stable-1.png", b"png2", "image/png")},
    )
    assert up2.status_code == 200
    merged = up2.json()["grafana_images_by_test"]
    assert "smoke" in merged and "sustained" in merged

    for _ in range(40):
        snap = client.get("/api/runs/web_demo_1").json()
        if snap["status"] == "COMPLETED" and not snap["is_working"]:
            break
        time.sleep(0.05)
    assert snap["status"] == "COMPLETED"
    assert snap["glfm_violations"] == []
    assert "4` ورکر فعال" in snap["final_report_md"]

    # Check step-wise preflight endpoints & debug log endpoint
    p_k6 = client.get("/api/preflight?step=local_k6").json()
    assert p_k6["step"] == "local_k6"
    assert isinstance(p_k6["ok"], bool)
    p_llm = client.get("/api/preflight?step=llm").json()
    assert p_llm["step"] == "llm"
    logs_resp = client.get("/api/runs/web_demo_1/logs")
    assert logs_resp.status_code == 200
    assert "[web_start]" in logs_resp.json()["logs"]


def test_extra_context_parser_persian_and_english():
    from src.graph.workflow import extract_extra_context

    note = "این سرویس با ۴ ورکر فعال اجرا می‌شود، گرافانا ندارد، تایم اوت 90 ثانیه و نرخ هدف 300 RPM است."
    parsed = extract_extra_context(note, use_llm=False)
    assert parsed.active_workers == 4
    assert parsed.skip_grafana is True
    assert parsed.request_timeout_sec == 90
    assert parsed.target_rpm == 300.0
    assert "ورکر" in parsed.analysis_summary


def test_stream_command_output_live_callback(monkeypatch):
    import sys
    from src.tools.vm_runner import _stream_command_output

    monkeypatch.setenv("API_KEY", "super-secret-xyz")
    received: list[str] = []
    rc, raw = _stream_command_output(
        [
            sys.executable,
            "-u",
            "-c",
            "import sys; sys.stdout.write('line1 super-secret-xyz\\nprogress 1\\rline2\\n'); sys.stdout.flush()",
        ],
        timeout_sec=10,
        log_callback=received.append,
        progress_interval_sec=0.0,
    )
    assert rc == 0
    assert "line1 <REDACTED>" in received
    assert "progress 1" in received
    assert "line2" in received
    assert "super-secret-xyz" in raw


def test_web_runs_priority_sorting_and_active_node(tmp_path: Path, monkeypatch):
    import threading
    import time
    from fastapi.testclient import TestClient
    from src.web.app import create_app

    monkeypatch.setattr("src.graph.workflow.PROJECT_ROOT", tmp_path)
    monkeypatch.setattr("src.web.app.PROJECT_ROOT", tmp_path)

    hold_phase1 = threading.Event()
    entered_phase1 = threading.Event()

    def _factory(checkpointer):
        def fake_probe(url, host, port, resolve_ip):
            return VMConnectivityResult(status="CONNECTED", needs_host_resolve=True, resolve_ip="198.51.100.10")

        def fake_runner(mode, run_id, test_id, script_path, env_vars, results_dir, collect_csv, log_callback=None):
            if log_callback:
                log_callback("k6 live line 1")
            if run_id == "active_run" and test_id == "p1_sanity_1x1":
                entered_phase1.set()
                hold_phase1.wait(timeout=5.0)
            results_dir.mkdir(parents=True, exist_ok=True)
            sp = results_dir / f"{test_id}_summary.json"
            sp.write_text(
                json.dumps(
                    {
                        "metrics": {
                            "http_reqs": {"values": {"count": 1, "rate": 1.0}},
                            "http_req_failed": {"values": {"rate": 1.0, "passes": 1}},
                            "http_req_duration": {"values": {"avg": 500.0, "med": 500.0, "min": 500.0, "max": 500.0, "p(90)": 500.0, "p(95)": 500.0}},
                            "checks": {"values": {"passes": 0, "fails": 1}},
                        }
                    }
                ),
                encoding="utf-8",
            )
            return K6RunResult(test_id=test_id, exit_code=0, aborted_early=False, summary_path=sp, csv_path=None, metrics=parse_summary_json(sp))

        return build_stress_test_graph(
            checkpointer=checkpointer,
            runner_fn=fake_runner,
            probe_fn=fake_probe,
            discovery_fn=lambda st: (200, {"status": 200, "data": {"message": "success"}}, ""),
        )

    web_app = create_app(db_path=tmp_path / "sort_test.db", graph_factory=_factory)
    client = TestClient(web_app)

    # First complete a BLOCKED run
    r1 = client.post(
        "/api/runs",
        json={
            "thread_id": "older_blocked",
            "service_name": "SvcA",
            "curl_command": "curl --location 'http://service.internal.example.com/predict' --form 'gt_text=\"hi\"'",
            "execution_mode": "vm",
            "cool_down_sec": 0.0,
        },
    )
    assert r1.status_code == 202
    for _ in range(40):
        s1 = client.get("/api/runs/older_blocked").json()
        if not s1["is_working"] and s1["status"] == "BLOCKED":
            break
        time.sleep(0.05)

    # Start active run and wait until it enters phase1_sanity
    r2 = client.post(
        "/api/runs",
        json={
            "thread_id": "active_run",
            "service_name": "SvcActive",
            "curl_command": "curl --location 'http://service.internal.example.com/predict' --form 'gt_text=\"hi\"'",
            "execution_mode": "vm",
            "cool_down_sec": 0.0,
        },
    )
    assert r2.status_code == 202
    assert entered_phase1.wait(timeout=5.0)

    listing = client.get("/api/runs").json()["runs"]
    assert listing[0]["thread_id"] == "active_run"
    assert listing[0]["is_working"] is True
    assert listing[0]["active_node"] == "phase1_sanity"

    logs = client.get("/api/runs/active_run/logs").json()["logs"]
    assert "ENTER node=phase1_sanity" in logs
    assert "k6 live line 1" in logs

    hold_phase1.set()
    for _ in range(40):
        s2 = client.get("/api/runs/active_run").json()
        if not s2["is_working"]:
            break
        time.sleep(0.05)
    assert s2["is_working"] is False
    assert s2["active_node"] == ""

    # Building a failure report on a BLOCKED run must NOT falsely flip skip_grafana to True
    blk_rep = client.post("/api/runs/older_blocked/build_failure_report")
    assert blk_rep.status_code == 200
    blk_json = client.get("/api/runs/older_blocked").json()
    assert blk_json["skip_grafana"] is False
    assert "پایش گرافانا در این آزمون غیرفعال بوده" not in blk_json["final_report_md"]
    assert "به فاز پایش گرافانا (فاز ۶) نرسید" in blk_json["final_report_md"]


def test_extract_clean_k6_console_strips_progress_ticks():
    raw = "\n".join(
        [
            "### This is a private server! ###",
            "  /\\      Grafana   /‾‾/",
            "execution: local",
            "        script: k6_parametric_template.js",
            "     scenarios: (100.00%) 1 scenario, 5 max VUs",
            "              * per_vu_test: 5 iterations for each of 5 VUs",
            'time="2026-12-13T16:01:03+03:30" level=info msg="  [lipReading | per_vu_iterations] load test started: 12/13/2026, 16:01:03" source=console',
            "running (0m05.9s), 5/5 VUs, 1 complete and 0 interrupted iterations",
            "per_vu_test   [   4% ] 5 VUs  0m05.9s/5m0s  01/25 iters, 5 per VU",
            'time="2026-12-13T16:02:03+03:30" level=info msg="[STATUS CODE] 502" source=console',
            "  █ THRESHOLDS",
            "    http_req_failed",
            "    ✗ 'rate < 0.01' rate=4.00%",
            "  █ TOTAL RESULTS",
            "    http_reqs......................: 25    0.396031/s",
            "per_vu_test ✓ [ 100% ] 5 VUs  1m03.1s/5m0s  25/25 iters, 5 per VU",
        ]
    )
    cleaned = extract_clean_k6_console(raw)
    assert "load test started: 12/13/2026, 16:01:03" in cleaned
    assert "scenarios:" in cleaned
    assert "█ TOTAL RESULTS" in cleaned
    assert "http_reqs" in cleaned
    assert "per_vu_test   [   4% ]" not in cleaned
    assert "per VU" not in cleaned
    assert "running (" not in cleaned
    assert "[STATUS CODE]" not in cleaned
    assert "private server" not in cleaned


def test_glfm_three_templates_and_strict_validator():
    from src.tools.glfm_reporter import (
        GLFMValidator,
        TestRunReportItem,
        build_aborted_blocked_report,
        build_master_suite_report,
        build_single_test_report,
    )

    m_ok = K6SummaryMetrics(
        total_requests=1000,
        failed_requests=0,
        error_rate=0.0,
        rps=3.33,
        rpm=200.0,
        avg_ms=1100.0,
        med_ms=1050.0,
        min_ms=600.0,
        max_ms=2100.0,
        p90_ms=1600.0,
        p95_ms=1850.0,
        sending_avg_ms=30.0,
        waiting_avg_ms=1070.0,
    )
    m_err = K6SummaryMetrics(
        total_requests=25,
        failed_requests=1,
        error_rate=0.04,
        rps=0.40,
        rpm=23.76,
        avg_ms=9100.0,
        med_ms=8010.0,
        min_ms=2910.0,
        max_ms=39910.0,
        p90_ms=13640.0,
        p95_ms=19496.0,
    )

    # 1) Single test template
    single_md = build_single_test_report(
        service_name="speech",
        architecture_flavor="کندویی بدون رمزنگاری",
        target_url="http://service.internal.example.com/SpeechRecognition",
        curl_masked="curl -sS http://service.internal.example.com/SpeechRecognition",
        target_rpm=200.0,
        execution_timestamp="2026-12-13 12:00 UTC",
        script_name="k6_parametric_template.js",
        summary_run=m_ok,
        grafana_image_links=[("pod1", "/uploads/a/p1.png"), ("pod2", "/uploads/b/p2.png")],
        grafana_notes="مصرف CPU زیر ۶۵٪ و Swap صفر بود.",
    )
    assert GLFMValidator.validate(single_md) == []
    assert "{width=200} ![pod2](/uploads/b/p2.png){width=200}" in single_md

    # 2) Master suite template (Nested <details> + ASCII numbered narrative + RTL matrix table)
    master_md = build_master_suite_report(
        service_name="faceVerification",
        architecture_flavor="کندویی غیر رمزنگاری‌شده",
        target_url="http://service.internal.example.com/faceVerification",
        curl_masked="curl -sS http://service.internal.example.com/faceVerification",
        target_rpm=200.0,
        execution_timestamp="2026-12-13 12:30 UTC",
        script_name="k6_parametric_template.js",
        summary_run=m_ok,
        test_runs=[
            TestRunReportItem(phase="phase3_smoke_3_5", test_id="t1", title="اسموک ۳ کاربر", metrics=m_ok, started_at="10:00", ended_at="10:05"),
            TestRunReportItem(phase="phase4_sustained", test_id="t2", title="پایداری ۱۰ دقیقه", metrics=m_ok, started_at="10:06", ended_at="10:16", grafana_image_links=[("c1", "/uploads/x/c1.png")]),
        ],
        grafana_notes="بار بین کانتینرها متقارن بود.",
    )
    assert GLFMValidator.validate(master_md) == []
    assert master_md.count("<details ") == master_md.count("</details>")
    assert "\n1. **اسموک ۳ کاربر:**" in master_md
    assert "\n2. **پایداری ۱۰ دقیقه:**" in master_md

    # 3) Aborted / Blocked template (two-block WARNING callout + RTL table)
    aborted_md = build_aborted_blocked_report(
        service_name="lipReading",
        architecture_flavor="کندویی غیر رمزنگاری‌شده",
        target_url="http://service.internal.example.com/lipReading",
        curl_masked="curl -sS http://service.internal.example.com/lipReading",
        target_rpm=300.0,
        execution_timestamp="2026-12-13 13:00 UTC",
        script_name="k6_parametric_template.js",
        summary_run=m_err,
        error_message="Phase 2 (5 VUs × 5 iterations) failed (4.00% error | HTTP 502).",
        test_runs=[TestRunReportItem(phase="phase2_light_5x5", test_id="p2", title="۵ کاربر × ۵ تکرار", metrics=m_err)],
    )
    assert GLFMValidator.validate(aborted_md) == []
    assert "> [!WARNING]\n>\n\n> **علت توقف خودکار و هشدار پایداری:**" in aborted_md

    # 4) Privacy/GLFM sanitizer & validator catches leaks + fixes dirty markdown (including table inside <details>)
    dirty = (
        "# گزارش\n\n---\n## 🎯 نتیجه‌گیری نهایی\nخلاصه\n---\n\n"
        "### بخش جزئیات\n\n"
        "> [!WARNING]\n> هشدار تست روی 192.168.10.22 با فایل /home/user/vid.mp4 و x-api-key: abcdef12345678\n\n"
        "* ارجاع در [کامنت ۶۹۹۴۸۱۶](https://gitlab.example.com/p/-/work_items/504#note_6994816)\n\n"
        "---\n\n<details>\n<summary>عنوان فارسی</summary>\n\n"
        "| ستون فارسی | زمان |\n| :--- | :--- |\n| مورد | ۱۰۰ |\n\n"
        "```bash\necho ok\n```\n\n</details>\n\n---\n"
    )
    raw_violations = GLFMValidator.validate(dirty)
    assert any("192.168" in v or "private" in v.lower() for v in raw_violations)
    assert any("local home" in v.lower() for v in raw_violations)
    assert any("api key" in v.lower() for v in raw_violations)
    assert any(":---" in v for v in raw_violations)

    fixed = GLFMValidator.sanitize(dirty)
    assert "192.168.10.22" not in fixed
    assert "/home/user/vid.mp4" not in fixed
    assert "abcdef12345678" not in fixed
    assert "[**این کامنت**](https://gitlab.example.com/p/-/work_items/504#note_6994816)" in fixed
    assert GLFMValidator.validate(fixed) == []

    # 5) Validator enforces v2 rules: no nested <details>, no bare tables outside <details>
    nested_bad = (
        "# گزارش\n\n## 🎯 نتیجه‌گیری نهایی\nخلاصه\n\n### بخش\n\n---\n\n"
        '<details dir="rtl" align="right"><summary dir="rtl">بیرونی</summary>\n\n'
        '<details dir="rtl" align="right"><summary dir="rtl">داخلی</summary>\n\nمتن\n\n</details>\n\n</details>\n\n---\n'
    )
    assert any("Nested <details>" in v for v in GLFMValidator.validate(nested_bad))

    bare_tbl = (
        "# گزارش\n\n## 🎯 نتیجه‌گیری نهایی\nخلاصه\n\n### بخش\n\n"
        '<div dir="rtl" align="right">\n\n| ستون | مقدار |\n| ---: | ---: |\n| الف | ۱۰ |\n\n</div>\n'
    )
    assert any("inside a collapsible <details>" in v for v in GLFMValidator.validate(bare_tbl))

    # 6) Rendered HTML verifier catches unbalanced tags and leaked raw markdown
    assert GLFMValidator.verify_rendered_html("<details><summary>ok</summary><table><tr></tr></table></details>") == []
    bad_html_errs = GLFMValidator.verify_rendered_html("<details><summary>ok</summary><p>``` | :--- | {+bad+}</p>")
    assert len(bad_html_errs) >= 3


def test_v2_aborted_report_collapsible_containers_width300_and_non_contradictory_remediation():
    from src.tools.glfm_reporter import GLFMValidator, TestRunReportItem, build_aborted_blocked_report

    m = K6SummaryMetrics(
        total_requests=33,
        failed_requests=2,
        error_rate=2.0 / 33.0,
        rps=0.53,
        rpm=31.95,
        avg_ms=5380.0,
        med_ms=5030.0,
        min_ms=31.74,
        max_ms=10250.0,
        p90_ms=8520.0,
        p95_ms=9670.0,
        sending_avg_ms=15.96,
        sending_med_ms=12.50,
        sending_min_ms=2.89,
        sending_max_ms=60.52,
        sending_p90_ms=30.42,
        sending_p95_ms=33.20,
        waiting_avg_ms=5370.0,
        waiting_med_ms=5020.0,
        waiting_min_ms=22.58,
        waiting_max_ms=10220.0,
        waiting_p90_ms=8510.0,
        waiting_p95_ms=9620.0,
        checks_passed=95,
        checks_failed=4,
        expected_avg_ms=5400.0,
        expected_med_ms=5030.0,
        expected_min_ms=2680.0,
        expected_max_ms=9820.0,
        expected_p90_ms=7920.0,
        expected_p95_ms=9120.0,
    )
    graf_notes = (
        "توازن بار بین هر ۸ کانتینر برقرار شده است (CPU میانگین 8.4% تا 20.1%، Swap برابر 0.0%)؛ اما حافظه فرآیند اشباع شد.\n"
        "* **کانتینر lip-reading-1:** CPU میانگین 13.4% / بیشینه 85.0% | Cgroup Memory بیشینه 88.7% | Process Memory بیشینه 108.0% | وضعیت: اشباع رم و هشدار Memory\n"
        "* **کانتینر lip-reading-2:** CPU میانگین 19.4% / بیشینه 88.7% | Cgroup Memory بیشینه 81.9% | Process Memory بیشینه 96.5% | وضعیت: افت ناگهانی رم حوالی 12:31:20\n"
        "* **کانتینر lip-reading-3:** CPU میانگین 8.4% / بیشینه 69.3% | Cgroup Memory بیشینه 89.6% | Process Memory بیشینه 98.4% | وضعیت: هشدار Memory\n"
        "* **کانتینر lip-reading-4:** CPU میانگین 20.1% / بیشینه 94.1% | Cgroup Memory بیشینه 98.4% | Process Memory بیشینه 99.8% | وضعیت: سقوط حافظه حوالی 12:31:45\n"
    )
    links = [(f"نمودار {i}", f"/uploads/x/lip{i}.png") for i in range(1, 9)]
    md = build_aborted_blocked_report(
        service_name="lipReading",
        architecture_flavor="کندویی غیر رمزنگاری‌شده",
        target_url="http://service.internal.example.com/lipReading",
        curl_masked="curl -sS http://service.internal.example.com/lipReading",
        target_rpm=300.0,
        execution_timestamp="2026-12-14 09:13 UTC",
        script_name="templates/k6_parametric_template.js",
        summary_run=m,
        grafana_notes=graf_notes,
        grafana_resource_brief="توازن بار لودبالانسر بین هر ۸ کانتینر برقرار شده است؛ اما با ۴ ورکر روی ۸ GiB رم، حافظه فرآیند تا ۱۰۸٪ اشباع شد.",
        grafana_image_links=links,
        error_message="Phase 3 (3 VUs × 5m) smoke test stopped/failed (6.06% error | HTTP 502 | abortOnFail).",
        previous_note_url="https://gitlab.example.com/g/p/-/work_items/504#note_7012199",
        previous_rpm=78.3,
        active_workers=4,
        test_runs=[
            TestRunReportItem(
                phase="phase3_smoke_3_5",
                test_id="p3",
                title="اسموک ۳ کاربر × ۵ دقیقه",
                started_at="2026-12-14 12:30:59",
                ended_at="2026-12-14 12:32:04",
                metrics=m,
                failure_timeline=[
                    {"time": "12:31:18", "file": "video5.mp4", "duration_ms": "10251", "status_code": "502"},
                    {"time": "12:31:38", "file": "video2.mp4", "duration_ms": "31.74", "status_code": "502"},
                ],
            )
        ],
    )
    assert GLFMValidator.validate(md) == []
    # Raw English error_message must not be duplicated verbatim in WARNING
    assert "Phase 3 (3 VUs × 5m) smoke test stopped/failed" not in md
    # Container table must be collapsed inside <details>
    assert "| نام کانتینر | مصرف CPU (میانگین / بیشینه) |" in md
    assert "| **کانتینر `lip-reading-1`** | `13.4%` / `85.0%` | `88.7%` | `108.0%` |" in md
    # Grafana 8 images laid out 2 per row at width=300
    assert "{width=300}" in md
    # Non-contradictory remediations: LB is balanced so must NOT suggest fixing Load Balancing; should suggest worker reduction (4 -> 2)
    assert "اصلاح توزیع بار در Load Balancer" not in md
    assert "تعداد ورکرها به `2`" in md


def test_expected_response_metrics_and_failure_timeline(tmp_path: Path):
    from src.tools.k6_analyzer import extract_failure_timeline

    sp = tmp_path / "err_summary.json"
    sp.write_text(
        json.dumps(
            {
                "metrics": {
                    "http_reqs": {"values": {"count": 31, "rate": 0.5002}},
                    "http_req_failed": {"values": {"rate": 0.2580, "passes": 8}},
                    "http_req_duration": {
                        "values": {"avg": 4710.0, "min": 50.9, "med": 4720.0, "max": 9770.0, "p(90)": 8070.0, "p(95)": 8660.0}
                    },
                    "http_req_duration{expected_response:true}": {
                        "values": {"avg": 5730.0, "min": 3130.0, "med": 5340.0, "max": 9770.0, "p(90)": 8540.0, "p(95)": 8670.0}
                    },
                }
            }
        ),
        encoding="utf-8",
    )
    m = parse_summary_json(sp)
    assert m.min_ms == 50.9
    assert m.expected_min_ms == 3130.0
    assert m.expected_avg_ms == 5730.0
    assert m.expected_p95_ms == 8670.0

    raw = "\n".join(
        [
            'time="2026-12-13T16:50:25+03:30" level=info msg="[CHECK FAILED] Time: 2026-12-13T13:20:25Z | File: video6.mp4 | Duration: 3470.5ms" source=console',
            'time="2026-12-13T16:50:25+03:30" level=info msg="[STATUS CODE] 502" source=console',
            'time="2026-12-13T16:50:38+03:30" level=info msg="[CHECK FAILED] Time: 2026-12-13T13:20:38Z | File: video2.mp4 | Duration: 52.1ms" source=console',
            'time="2026-12-13T16:50:38+03:30" level=info msg="[STATUS CODE] 502" source=console',
        ]
    )
    events = extract_failure_timeline(raw)
    assert len(events) == 2
    assert events[0]["file"] == "video6.mp4"
    assert events[0]["status_code"] == "502"
    assert events[0]["duration_ms"] == "3470.5"
    assert events[1]["file"] == "video2.mp4"


def test_post_load_abort_routes_to_grafana_and_builds_root_cause_report(tmp_path: Path, monkeypatch):
    monkeypatch.setattr("src.graph.workflow.PROJECT_ROOT", tmp_path)
    conn = sqlite3.connect(str(tmp_path / "ckpt_abort.db"), check_same_thread=False)
    saver = SqliteSaver(conn)

    ran_tests: list[str] = []

    def fake_runner(mode, run_id, test_id, script_path, env_vars, results_dir, collect_csv):
        ran_tests.append(test_id)
        results_dir.mkdir(parents=True, exist_ok=True)
        sp = results_dir / f"{test_id}_summary.json"
        if test_id == "p3_smoke_3vus_5m":
            sp.write_text(
                json.dumps(
                    {
                        "metrics": {
                            "http_reqs": {"values": {"count": 31, "rate": 0.5002}},
                            "http_req_failed": {"values": {"rate": 0.2580, "passes": 8}},
                            "http_req_duration": {"values": {"avg": 4710.0, "min": 50.9, "med": 4720.0, "max": 9770.0, "p(90)": 8070.0, "p(95)": 8660.0}},
                            "http_req_duration{expected_response:true}": {"values": {"avg": 5730.0, "min": 3130.0, "med": 5340.0, "max": 9770.0, "p(90)": 8540.0, "p(95)": 8670.0}},
                        }
                    }
                ),
                encoding="utf-8",
            )
            return K6RunResult(
                test_id=test_id,
                exit_code=99,
                aborted_early=True,
                summary_path=sp,
                csv_path=None,
                metrics=parse_summary_json(sp),
                started_at="2026-12-13 16:50:01",
                ended_at="2026-12-13 16:51:03",
                failed_http_codes=[502],
                failure_timeline=[
                    {"time": "2026-12-13T16:50:25", "file": "video6.mp4", "duration_ms": "3470.0", "status_code": "502"},
                ],
            )
        reqs = 1 if test_id == "p1_sanity_1x1" else 25
        sp.write_text(
            json.dumps(
                {
                    "metrics": {
                        "http_reqs": {"values": {"count": reqs, "rate": 1.0}},
                        "http_req_failed": {"values": {"rate": 0.0, "passes": 0}},
                        "http_req_duration": {"values": {"avg": 2000.0, "min": 1500.0, "med": 1900.0, "max": 2800.0, "p(90)": 2500.0, "p(95)": 2700.0}},
                        "checks": {"values": {"passes": 3 * reqs, "fails": 0}},
                    }
                }
            ),
            encoding="utf-8",
        )
        return K6RunResult(
            test_id=test_id,
            exit_code=0,
            aborted_early=False,
            summary_path=sp,
            csv_path=None,
            metrics=parse_summary_json(sp),
            started_at="2026-12-13 16:49:00",
            ended_at="2026-12-13 16:50:00",
        )

    app = build_stress_test_graph(
        checkpointer=saver,
        runner_fn=fake_runner,
        probe_fn=lambda url, host, port, resolve_ip: VMConnectivityResult(status="CONNECTED", needs_host_resolve=True, resolve_ip="198.51.100.10"),
        discovery_fn=lambda st: (200, {"status": 200, "data": {"message": "success"}}, ""),
    )
    cfg = {"configurable": {"thread_id": "smoke-abort-graf"}}
    mid = app.invoke(
        {
            "run_id": "smoke_abort_1",
            "issue_iid": 504,
            "service_name": "lipReading",
            "curl_command": "curl --location 'http://service.internal.example.com/lipReading' --form 'gt_text=\"hi\"'",
            "execution_mode": "vm",
            "cool_down_sec": 0.0,
        },
        config=cfg,
    )
    assert "p3_ramping_vus" not in ran_tests
    assert "__interrupt__" in mid
    intr_val = mid["__interrupt__"][0].value
    assert intr_val["phase"] == "phase6_grafana_validation"
    assert intr_val["test_status"] == "BLOCKED"
    assert "2026-12-13 16:48:00 تا 2026-12-13 16:52:03" in intr_val["grafana_window"]
    assert "video6.mp4" in intr_val["failure_summary"]

    done = app.invoke(
        Command(
            resume={
                "grafana_notes": "تمام ترافیک فقط روی کانتینر ۱ و ۲ رفت و کانتینر ۲ با رسیدن Process Memory به 102.5% دچار OOMKill شد.",
                "grafana_image_links_by_test": {"smoke": [["lip-1", "/uploads/a/lip1.png"], ["lip-2", "/uploads/b/lip2.png"]]},
                "grafana_complete": True,
            }
        ),
        config=cfg,
    )
    md = done["final_report_md"]
    assert done["status"] == "BLOCKED"
    assert done["glfm_violations"] == []
    assert "expected_response:true" in md
    assert "8.67s" in md
    assert "video6.mp4" in md
    assert "OOMKill" in md
    assert "/uploads/a/lip1.png" in md


def test_gitlab_upload_failure_does_not_suppress_vision_analysis(tmp_path: Path, monkeypatch):
    monkeypatch.setattr("src.graph.workflow.PROJECT_ROOT", tmp_path)
    img_path = tmp_path / "c1.png"
    img_path.write_bytes(b"\x89PNG\r\n\x1a\n")

    class FailingGitLabClient:
        def upload_file(self, project_id, file_path):
            raise RuntimeError("401 Client Error: Unauthorized")

    class FakeVisionLLM:
        def invoke(self, messages):
            class Resp:
                content = "خلاصه کوتاه منابع سرور: عدم تقارن بین کانتینرها رخ داده است.\n* **کانتینر 1:** مصرف رم بالای ۹۸ درصد داشت."
            return Resp()

    monkeypatch.setattr("src.graph.workflow.GitLabClient", FailingGitLabClient)
    monkeypatch.setattr("src.graph.workflow.supports_vision", lambda role="analyst": True)
    monkeypatch.setattr("src.graph.workflow.get_llm", lambda role="analyst": FakeVisionLLM())

    conn = sqlite3.connect(str(tmp_path / "ckpt_vis.db"), check_same_thread=False)
    app = build_stress_test_graph(
        checkpointer=SqliteSaver(conn),
        probe_fn=lambda url, host, port, resolve_ip: VMConnectivityResult(status="CONNECTED", needs_host_resolve=True, resolve_ip="198.51.100.10"),
        discovery_fn=lambda st: (200, {"status": 200, "data": {"message": "success"}}, ""),
        runner_fn=lambda mode, run_id, test_id, script_path, env_vars, results_dir, collect_csv: (
            (results_dir.mkdir(parents=True, exist_ok=True) or True)
            and (results_dir / f"{test_id}_summary.json").write_text(
                json.dumps(
                    {
                        "metrics": {
                            "http_reqs": {"values": {"count": 1 if test_id == "p1_sanity_1x1" else 25, "rate": 1.0}},
                            "http_req_failed": {"values": {"rate": 0.5 if test_id == "p1_sanity_1x1" else 0.0, "passes": 1}},
                            "http_req_duration": {"values": {"avg": 1000.0, "min": 800.0, "med": 950.0, "max": 1400.0, "p(90)": 1200.0, "p(95)": 1300.0}},
                        }
                    }
                ),
                encoding="utf-8",
            )
            and K6RunResult(
                test_id=test_id,
                exit_code=99,
                aborted_early=False,
                summary_path=results_dir / f"{test_id}_summary.json",
                csv_path=None,
                metrics=parse_summary_json(results_dir / f"{test_id}_summary.json"),
            )
        ),
    )
    cfg = {"configurable": {"thread_id": "vis-401-test"}}
    app.invoke(
        {
            "run_id": "vis_401",
            "project_id": "group/proj",
            "service_name": "lipReading",
            "curl_command": "curl --location 'http://service.internal.example.com/lipReading'",
            "execution_mode": "vm",
            "upload_grafana_to_gitlab": True,
            "cool_down_sec": 0.0,
        },
        config=cfg,
    )
    done = app.invoke(
        Command(resume={"grafana_image_paths": [str(img_path)], "grafana_complete": True}),
        config=cfg,
    )
    assert "عدم تقارن بین کانتینرها" in done["grafana_notes"]
    assert "401 Client Error" not in done["final_report_md"]
    assert done["glfm_violations"] == []


def test_web_config_qa_schema_interpret_and_grafana_thumbnail(tmp_path: Path, monkeypatch):
    import time
    from fastapi.testclient import TestClient
    from src.graph.workflow import extract_extra_context
    from src.web.app import create_app

    rich_note = (
        "بستر سرویس کندویی غیر رمزنگاری‌شده است، با ۲ ورکر فعال، نرخ هدف 300 RPM، SLA 2 ثانیه، "
        "تایید خودکار و بدون مکث، ایشو #504 در group/sub/qc با نرخ قبلی 78.3 RPM، "
        "لینک https://gitlab.example.com/group/sub/qc/-/work_items/504#note_9911، "
        "مسیر ~/k6_data/speaking و آپلود گرافانا فعال باشد."
    )
    parsed = extract_extra_context(rich_note, use_llm=False)
    ov = parsed.to_overrides_dict()
    assert ov["architecture_flavor"] == "کندویی غیر رمزنگاری‌شده"
    assert ov["active_workers"] == 2
    assert ov["target_rpm"] == 300.0
    assert ov["sla_p95_ms"] == 2000.0
    assert ov["interactive_approval"] is False
    assert ov["issue_iid"] == 504
    assert ov["project_id"] == "group/sub/qc"
    assert ov["previous_rpm"] == 78.3
    assert ov["remote_media_dir"] == "~/k6_data/speaking"
    assert ov["upload_grafana_to_gitlab"] is True
    assert parsed.describe_persian()

    monkeypatch.setattr("src.graph.workflow.PROJECT_ROOT", tmp_path)
    monkeypatch.setattr("src.web.app.PROJECT_ROOT", tmp_path)

    def _factory(saver):
        return build_stress_test_graph(
            checkpointer=saver,
            probe_fn=lambda url, host, port, resolve_ip: VMConnectivityResult(status="CONNECTED"),
            discovery_fn=lambda st: (200, {"status": 200}, ""),
        )

    web_app = create_app(db_path=tmp_path / "qa_panel.db", graph_factory=_factory)
    client = TestClient(web_app)

    qa = client.get("/api/config/qa_schema")
    assert qa.status_code == 200
    steps = qa.json()["steps"]
    assert len(steps) == 5
    assert all("options" in s and s["options"] for s in steps)

    interp = client.post(
        "/api/config/interpret",
        json={
            "service_name": "lipReading",
            "curl_command": "curl --location 'http://service.internal.example.com/lipReading' --form 'video=@\"v.mp4\"'",
            "free_text": "تعداد ورکرهای فعال 2 ورکر است",
            "qa_answers": [
                {"step_id": "sla_rate", "question": "نرخ هدف", "answer": "نرخ هدف 300 RPM و حد مجاز SLA برابر 2 ثانیه است"},
                {"step_id": "monitoring_hitl", "question": "گرافانا", "answer": "گرافانا ندارد (بدون گرافانا)"},
            ],
            "use_llm": False,
        },
    )
    assert interp.status_code == 200
    idata = interp.json()
    assert idata["overrides"]["active_workers"] == 2
    assert idata["overrides"]["target_rpm"] == 300.0
    assert idata["overrides"]["sla_p95_ms"] == 2000.0
    assert idata["overrides"]["skip_grafana"] is True
    assert idata["curl_preview"]["valid"] is True
    assert "video" in idata["curl_preview"]["file_fields"]

    # Create a run and stage a grafana thumbnail to verify safe serving
    start = client.post(
        "/api/runs",
        json={
            "thread_id": "thumb-test",
            "service_name": "lipReading",
            "curl_command": "curl 'http://service.internal.example.com/lipReading'",
            "execution_mode": "vm",
            "cool_down_sec": 0.0,
        },
    )
    assert start.status_code == 202
    time.sleep(0.3)

    up = client.post(
        "/api/runs/thumb-test/grafana",
        data={"bucket": "general", "notes": "", "auto_resume": "false"},
        files=[("files", ("chart1.png", b"\x89PNG\r\n\x1a\n", "image/png"))],
    )
    assert up.status_code == 200
    img_res = client.get("/api/runs/thumb-test/grafana/chart1.png")
    assert img_res.status_code == 200
    assert img_res.content.startswith(b"\x89PNG")
    assert client.get("/api/runs/thumb-test/grafana/..%2F..%2F.env").status_code == 404

    snap_res = client.get("/api/runs/thumb-test")
    assert snap_res.status_code == 200
    assert "grafana_panel_summary" in snap_res.json()
    assert isinstance(snap_res.json()["grafana_panel_summary"]["remediations"], list)







