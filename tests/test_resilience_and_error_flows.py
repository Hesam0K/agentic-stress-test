"""Unit and integration tests for error flows, security guards, resilience, and pluggable locks."""

from __future__ import annotations

import csv
import json
import sqlite3
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from langgraph.checkpoint.sqlite import SqliteSaver
from langgraph.types import Command

from src.graph.grafana_provider import (
    GrafanaContainerStat,
    GrafanaVisionAnalysis,
    analyze_grafana_screenshots,
    analyze_telemetry_series,
)
from src.graph.vm_subgraph import _has_valid_local_media
from src.graph.workflow import build_stress_test_graph
from src.tools.gitlab_client import GitLabAPIError, GitLabClient
from src.tools.glfm_reporter import (
    TestRunReportItem as RunReportItem,
    build_grafana_panel_summary,
    build_master_suite_report,
)
from src.tools.glfm_validator import GLFMValidator, validate_glfm
from src.tools.k6_analyzer import K6SummaryMetrics, parse_summary_json
from src.tools.vm_runner import K6RunResult, VMConnectivityResult, format_remote_dir_for_shell, sanitize_identifier
from src.web.app import MAX_GRAFANA_UPLOAD_BYTES, create_app
from src.web.locks import InMemoryExecutionLock


def _write_csv(path: Path, rows: list[tuple[str, float, float]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8", newline="") as f:
        w = csv.writer(f)
        w.writerow(["metric_name", "timestamp", "metric_value"])
        for m, ts, val in rows:
            w.writerow([m, ts, val])


def _make_summary(
    path: Path,
    reqs: int,
    rps: float,
    error_rate: float = 0.0,
    failed_count: int = 0,
    p95_ms: float = 1800.0,
) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(
            {
                "metrics": {
                    "http_reqs": {"values": {"count": reqs, "rate": rps}},
                    "http_req_failed": {"values": {"rate": error_rate, "passes": failed_count}},
                    "http_req_duration": {
                        "values": {
                            "avg": p95_ms * 0.65,
                            "med": p95_ms * 0.6,
                            "min": 400.0,
                            "max": p95_ms * 1.3,
                            "p(90)": p95_ms * 0.9,
                            "p(95)": p95_ms,
                        }
                    },
                    "http_req_sending": {"values": {"min": 1.0, "med": 2.0, "avg": 3.0, "p(90)": 5.0, "p(95)": 7.0, "max": 12.0}},
                    "http_req_waiting": {"values": {"min": 395.0, "med": p95_ms * 0.59, "avg": p95_ms * 0.64, "p(90)": p95_ms * 0.89, "p(95)": p95_ms - 5.0, "max": p95_ms * 1.28}},
                    "dropped_iterations": {"values": {"count": 0}},
                }
            }
        ),
        encoding="utf-8",
    )


def _base_initial_state() -> dict:
    return {
        "run_id": "err_flow_run",
        "service_name": "LipReading",
        "curl_command": "curl --location 'http://service.internal.example.com/predict' --form 'gt_text=\"hi\"'",
        "execution_mode": "vm",
        "ramping_stages": [{"duration": "1m", "target": 5}],
        "cool_down_sec": 0.0,
        "interactive_approval": False,
        "skip_grafana": True,
    }


def _ok_probe(url, host, port, resolve_ip):
    return VMConnectivityResult(status="CONNECTED", needs_host_resolve=True, resolve_ip="198.51.100.10")


@pytest.mark.parametrize("failing_test_id", ["p3_confirm_5vus_5m", "p3_confirm_10vus_10m"])
def test_confirm_5x5_and_10x10_abort_routes_to_grafana_skipping_phase4(tmp_path: Path, monkeypatch, failing_test_id: str):
    monkeypatch.setattr("src.graph.workflow.PROJECT_ROOT", tmp_path)
    executed: list[str] = []

    def fake_runner(mode, run_id, test_id, script_path, env_vars, results_dir, collect_csv):
        executed.append(test_id)
        sp = results_dir / f"{test_id}_summary.json"
        cp = (results_dir / f"{test_id}_metrics.csv") if collect_csv else None
        if cp is not None:
            _write_csv(cp, [("http_req_duration", 1000.0 + k, 1700.0) for k in range(60)])
        if test_id == failing_test_id:
            _make_summary(sp, reqs=40, rps=1.0, error_rate=0.25, failed_count=10, p95_ms=5200.0)
            return K6RunResult(
                test_id=test_id,
                exit_code=99,
                aborted_early=True,
                summary_path=sp,
                csv_path=cp,
                metrics=parse_summary_json(sp),
                failed_http_codes=[502],
            )
        reqs = 1 if test_id == "p1_sanity_1x1" else (25 if test_id == "p2_light_5x5" else 120)
        _make_summary(sp, reqs=reqs, rps=2.0, error_rate=0.0, p95_ms=1700.0)
        return K6RunResult(test_id=test_id, exit_code=0, aborted_early=False, summary_path=sp, csv_path=cp, metrics=parse_summary_json(sp))

    conn = sqlite3.connect(str(tmp_path / "confirm_abort.db"), check_same_thread=False)
    app = build_stress_test_graph(
        checkpointer=SqliteSaver(conn),
        runner_fn=fake_runner,
        probe_fn=_ok_probe,
        discovery_fn=lambda st: (200, {"status": 200, "data": {"message": "success"}}, ""),
    )
    done = app.invoke(_base_initial_state(), config={"configurable": {"thread_id": f"thr-{failing_test_id}"}})

    assert done["status"] == "BLOCKED"
    assert not any(tid.startswith("p4_sustained_") for tid in executed)
    assert done["glfm_violations"] == []
    assert "هشدار پایداری" in done["final_report_md"]


def test_phase5_natural_abort_sets_blocked_status_and_aborted_report(tmp_path: Path, monkeypatch):
    monkeypatch.setattr("src.graph.workflow.PROJECT_ROOT", tmp_path)

    def fake_runner(mode, run_id, test_id, script_path, env_vars, results_dir, collect_csv):
        sp = results_dir / f"{test_id}_summary.json"
        cp = (results_dir / f"{test_id}_metrics.csv") if collect_csv else None
        if test_id == "p3_ramping_vus":
            rows = [("http_req_duration", 1000.0 + k * 0.5, 1700.0) for k in range(250)]
            _write_csv(cp, rows)
        elif test_id.startswith("p4_sustained_"):
            _write_csv(cp, [("http_req_duration", 2000.0 + k * 2.0, 1800.0) for k in range(120)])

        if test_id == "p5_natural_traffic":
            _make_summary(sp, reqs=150, rps=3.0, error_rate=0.12, failed_count=18, p95_ms=6100.0)
            return K6RunResult(
                test_id=test_id,
                exit_code=99,
                aborted_early=True,
                summary_path=sp,
                csv_path=cp,
                metrics=parse_summary_json(sp),
                failed_http_codes=[502],
            )
        reqs = 1 if test_id == "p1_sanity_1x1" else (25 if test_id == "p2_light_5x5" else 250)
        _make_summary(sp, reqs=reqs, rps=4.5, error_rate=0.0, p95_ms=1750.0)
        return K6RunResult(test_id=test_id, exit_code=0, aborted_early=False, summary_path=sp, csv_path=cp, metrics=parse_summary_json(sp))

    conn = sqlite3.connect(str(tmp_path / "p5_abort.db"), check_same_thread=False)
    app = build_stress_test_graph(
        checkpointer=SqliteSaver(conn),
        runner_fn=fake_runner,
        probe_fn=_ok_probe,
        discovery_fn=lambda st: (200, {"status": 200, "data": {"message": "success"}}, ""),
    )
    state = _base_initial_state()
    state["phase5_gate_rpm"] = 100.0
    done = app.invoke(state, config={"configurable": {"thread_id": "thr-p5-abort"}})

    assert done["phase5_executed"] is True
    assert done["status"] == "BLOCKED"
    assert "Phase 5" in done["error_message"]
    assert "علت توقف خودکار و هشدار پایداری" in done["final_report_md"]


def test_unhandled_runner_exception_routes_to_grafana_when_load_exists_or_sets_failed(tmp_path: Path, monkeypatch):
    monkeypatch.setattr("src.graph.workflow.PROJECT_ROOT", tmp_path)

    def fail_at_smoke(mode, run_id, test_id, script_path, env_vars, results_dir, collect_csv):
        if test_id == "p3_smoke_3vus_5m":
            raise RuntimeError("SSH session reset from 10.20.30.40")
        sp = results_dir / f"{test_id}_summary.json"
        reqs = 1 if test_id == "p1_sanity_1x1" else 25
        _make_summary(sp, reqs=reqs, rps=1.5, error_rate=0.0, p95_ms=1200.0)
        return K6RunResult(test_id=test_id, exit_code=0, aborted_early=False, summary_path=sp, csv_path=None, metrics=parse_summary_json(sp))

    conn = sqlite3.connect(str(tmp_path / "exc.db"), check_same_thread=False)
    app = build_stress_test_graph(
        checkpointer=SqliteSaver(conn),
        runner_fn=fail_at_smoke,
        probe_fn=_ok_probe,
        discovery_fn=lambda st: (200, {"status": 200, "data": {"message": "success"}}, ""),
    )
    done_with_history = app.invoke(_base_initial_state(), config={"configurable": {"thread_id": "thr-exc-hist"}})
    assert done_with_history["status"] == "BLOCKED"
    assert "phase3_smoke failed" in done_with_history["error_message"]
    assert done_with_history["glfm_violations"] == []

    def fail_at_phase1(mode, run_id, test_id, script_path, env_vars, results_dir, collect_csv):
        raise RuntimeError("k6 inspect failed locally: missing input.mp4")

    app2 = build_stress_test_graph(
        checkpointer=SqliteSaver(conn),
        runner_fn=fail_at_phase1,
        probe_fn=_ok_probe,
        discovery_fn=lambda st: (200, {"status": 200, "data": {"message": "success"}}, ""),
    )
    done_no_history = app2.invoke(_base_initial_state(), config={"configurable": {"thread_id": "thr-exc-nohist"}})
    assert done_no_history["status"] == "FAILED"
    assert "phase1_sanity failed" in done_no_history["error_message"]


def test_user_cancellation_on_interactive_approval_sets_blocked_cleanly(tmp_path: Path, monkeypatch):
    monkeypatch.setattr("src.graph.workflow.PROJECT_ROOT", tmp_path)

    def ok_precheck(mode, run_id, test_id, script_path, env_vars, results_dir, collect_csv):
        sp = results_dir / f"{test_id}_summary.json"
        reqs = 1 if test_id == "p1_sanity_1x1" else 25
        _make_summary(sp, reqs=reqs, rps=1.5, error_rate=0.0, p95_ms=1200.0)
        return K6RunResult(test_id=test_id, exit_code=0, aborted_early=False, summary_path=sp, csv_path=None, metrics=parse_summary_json(sp))

    conn = sqlite3.connect(str(tmp_path / "cancel.db"), check_same_thread=False)
    app = build_stress_test_graph(
        checkpointer=SqliteSaver(conn),
        runner_fn=ok_precheck,
        probe_fn=_ok_probe,
        discovery_fn=lambda st: (200, {"status": 200, "data": {"message": "success"}}, ""),
    )
    state = _base_initial_state()
    state["interactive_approval"] = True
    cfg = {"configurable": {"thread_id": "thr-cancel"}}
    paused = app.invoke(state, config=cfg)
    assert paused["__interrupt__"][0].value["action"] == "approve_step"

    cancelled = app.invoke(Command(resume={"approved": False}), config=cfg)
    assert cancelled["status"] == "BLOCKED"
    assert "cancelled by user" in cancelled["error_message"].lower()
    assert cancelled["glfm_violations"] == []


def test_local_media_rejects_stale_nonexistent_file_specs(tmp_path: Path):
    assert not _has_valid_local_media(
        {
            "execution_mode": "local",
            "data_dir": str(tmp_path),
            "file_specs": [{"video": {"path": "does_not_exist.mp4", "name": "does_not_exist.mp4"}}],
        }
    )
    valid_file = tmp_path / "ok.mp4"
    valid_file.write_bytes(b"123")
    assert _has_valid_local_media(
        {
            "execution_mode": "local",
            "data_dir": str(tmp_path),
            "file_specs": [{"video": {"path": "ok.mp4", "name": "ok.mp4"}}],
        }
    )


def test_vm_runner_shell_sanitization_and_injection_defense():
    assert sanitize_identifier("run/01; rm -rf /", default="run") == "run_01__rm_-rf"
    assert format_remote_dir_for_shell("~/k6_data/my folder") == "~/'k6_data/my folder'"
    with pytest.raises(ValueError):
        format_remote_dir_for_shell("~/k6_data; touch /tmp/pwned")
    with pytest.raises(ValueError):
        format_remote_dir_for_shell("/tmp/$(whoami)")


def test_web_worker_crash_persists_in_sqlite_upload_validation_and_sse(tmp_path: Path, monkeypatch):
    monkeypatch.setattr("src.graph.workflow.PROJECT_ROOT", tmp_path)
    monkeypatch.setattr("src.web.app.PROJECT_ROOT", tmp_path)

    def _crash_factory(checkpointer):
        def boom_probe(url, host, port, resolve_ip):
            raise RuntimeError("Unexpected probe failure")

        return build_stress_test_graph(checkpointer=checkpointer, probe_fn=boom_probe)

    db_path = tmp_path / "persist_crash.db"
    web_app = create_app(db_path=db_path, graph_factory=_crash_factory, execution_lock=InMemoryExecutionLock())
    client = TestClient(web_app)

    r = client.post(
        "/api/runs",
        json={
            "thread_id": "crash_1",
            "service_name": "SpeechService",
            "curl_command": "curl --location 'http://service.internal.example.com/predict'",
            "execution_mode": "vm",
            "cool_down_sec": 0.0,
        },
    )
    assert r.status_code == 202

    snap = {}
    for _ in range(40):
        snap = client.get("/api/runs/crash_1").json()
        if not snap["is_working"] and snap["status"] == "FAILED":
            break
        time.sleep(0.05)
    assert snap["status"] == "FAILED"
    assert "Unexpected probe failure" in snap["error_message"]

    # Simulate fresh process restart on same SQLite DB -> status=FAILED & error_message must survive!
    restarted_client = TestClient(create_app(db_path=db_path, graph_factory=_crash_factory))
    persisted = restarted_client.get("/api/runs/crash_1").json()
    assert persisted["status"] == "FAILED"
    assert "Unexpected probe failure" in persisted["error_message"]

    # SSE endpoint emits final snapshot and closes cleanly for finished runs
    sse_resp = restarted_client.get("/api/runs/crash_1/events")
    assert sse_resp.status_code == 200
    assert "data:" in sse_resp.text
    assert '"status": "FAILED"' in sse_resp.text

    # Upload validation: reject bad extension and oversized payload
    bad_ext = restarted_client.post(
        "/api/runs/crash_1/grafana",
        data={"bucket": "general", "auto_resume": "false"},
        files={"files": ("payload.sh", b"echo hi", "text/plain")},
    )
    assert bad_ext.status_code == 400

    too_big = restarted_client.post(
        "/api/runs/crash_1/grafana",
        data={"bucket": "general", "auto_resume": "false"},
        files={"files": ("huge.png", b"x" * (MAX_GRAFANA_UPLOAD_BYTES + 1), "image/png")},
    )
    assert too_big.status_code == 413


def test_web_execution_lock_rejects_concurrent_runs_with_409(tmp_path: Path, monkeypatch):
    monkeypatch.setattr("src.graph.workflow.PROJECT_ROOT", tmp_path)
    monkeypatch.setattr("src.web.app.PROJECT_ROOT", tmp_path)

    lock = InMemoryExecutionLock()
    assert lock.acquire("external_job") is True

    web_app = create_app(db_path=tmp_path / "mutex.db", execution_lock=lock)
    client = TestClient(web_app)
    resp = client.post(
        "/api/runs",
        json={
            "thread_id": "blocked_by_mutex",
            "service_name": "SpeechService",
            "curl_command": "curl --location 'http://service.internal.example.com/predict'",
            "execution_mode": "vm",
        },
    )
    assert resp.status_code == 409
    assert "Single-Test Mutex" in resp.json()["detail"]
    lock.release("external_job")


def test_structured_grafana_vision_output_formats_table_rows(tmp_path: Path):
    img = tmp_path / "panel.png"
    img.write_bytes(b"\x89PNG\r\n\x1a\n")

    class FakeStructuredLLM:
        def with_structured_output(self, schema):
            class _Runnable:
                def invoke(self, msgs):
                    return GrafanaVisionAnalysis(
                        executive_summary="توازن بار بین ۲ کانتینر برقرار بود اما کانتینر ۱ به اشباع حافظه رسید.",
                        load_balancer_symmetry="توازن بار بین هر ۲ کانتینر برقرار است.",
                        containers=[
                            GrafanaContainerStat(
                                name="lip-reading-1",
                                cpu_avg_pct=15.4,
                                cpu_max_pct=88.0,
                                cgroup_mem_max_pct=91.2,
                                process_mem_max_pct=97.5,
                                status_persian="اشباع حافظه و افت ناگهانی",
                            ),
                            GrafanaContainerStat(
                                name="lip-reading-2",
                                cpu_avg_pct=14.9,
                                cpu_max_pct=82.1,
                                cgroup_mem_max_pct=70.0,
                                process_mem_max_pct=74.3,
                                status_persian="مصرف متعادل و پایدار",
                            ),
                        ],
                        root_cause_correlation="در لحظه خطای ۵۰۲ حافظه فرآیند از ۹۷ درصد عبور کرد.",
                        remediations=["تعداد ورکرهای هر کانتینر از ۴ به ۲ کاهش یابد."],
                    )

            return _Runnable()

    notes, brief = analyze_grafana_screenshots([str(img)], grafana_window="12:00 تا 12:05", llm_client=FakeStructuredLLM())
    assert "توازن بار" in brief
    assert "* **کانتینر lip-reading-1:**" in notes
    assert "* **کانتینر lip-reading-2:**" in notes
    assert "97.5%" in notes


def test_gitlab_client_raises_structured_api_error_on_http_failure(monkeypatch):
    client = GitLabClient(base_url="https://gitlab.example.local", private_token="tok-123456")

    class FakeResp:
        status_code = 422
        text = '{"message":"Body cannot be blank"}'
        reason = "Unprocessable Entity"
        url = "https://gitlab.example.local/api/v4/projects/1/issues/2/notes"

    monkeypatch.setattr(client.session, "post", lambda *a, **kw: FakeResp())
    with pytest.raises(GitLabAPIError) as exc_info:
        client.post_issue_note(1, 2, "")
    assert exc_info.value.status_code == 422


def test_configurable_product_sla_and_error_rate_overrides_farashenasa_defaults(tmp_path: Path, monkeypatch):
    monkeypatch.setattr("src.graph.workflow.PROJECT_ROOT", tmp_path)
    seen_envs: list[dict[str, str]] = []

    def strict_runner(mode, run_id, test_id, script_path, env_vars, results_dir, collect_csv):
        seen_envs.append(dict(env_vars))
        sp = results_dir / f"{test_id}_summary.json"
        if test_id == "p3_smoke_3vus_5m":
            # 0.6% error: passes Farashenasa default 1%, but MUST FAIL strict 0.5% policy!
            _make_summary(sp, reqs=500, rps=5.0, error_rate=0.006, failed_count=3, p95_ms=850.0)
        else:
            reqs = 1 if test_id == "p1_sanity_1x1" else 25
            _make_summary(sp, reqs=reqs, rps=4.0, error_rate=0.0, p95_ms=650.0)
        return K6RunResult(test_id=test_id, exit_code=0, aborted_early=False, summary_path=sp, csv_path=None, metrics=parse_summary_json(sp))

    conn = sqlite3.connect(str(tmp_path / "strict_policy.db"), check_same_thread=False)
    app = build_stress_test_graph(
        checkpointer=SqliteSaver(conn),
        runner_fn=strict_runner,
        probe_fn=_ok_probe,
        discovery_fn=lambda st: (200, {"status": 200, "data": {"message": "success"}}, ""),
    )
    st = _base_initial_state()
    st.update({"sla_p95_ms": 1000.0, "max_error_rate": 0.005, "target_rpm": 300.0})
    done = app.invoke(st, config={"configurable": {"thread_id": "strict-policy-thr"}})

    assert done["status"] == "BLOCKED"
    assert any(e.get("ABORT_ERR_RATE") == "0.005" and e.get("SLA_P95_MS") == "1000.0" for e in seen_envs)
    assert "0.60%" in done["final_report_md"]


def test_analyze_telemetry_series_enforces_fixed_server_health_invariants():
    telemetry = {
        "metadata": {"cpu_cores_per_container": 4},
        "timeseries_data": {
            "svc-1": {
                "cpu_percentage": [[1000, 84.0], [1015, 86.0], [1030, 82.0]],
                "cgroup_memory_percentage": [[1000, 60.0], [1015, 62.0], [1030, 61.0]],
                "process_memory_percentage": [[1000, 58.0], [1015, 60.0], [1030, 59.0]],
                "swap_percentage": [[1000, 0.0], [1015, 0.0], [1030, 0.0]],
                "load_1": [[1000, 3.2], [1015, 5.1], [1030, 4.4]],
            },
            "svc-2": {
                "cpu_percentage": [[1000, 35.0], [1015, 45.0], [1030, 20.0]],
                "cgroup_memory_percentage": [[1000, 92.0], [1015, 95.0], [1030, 88.0]],
                "process_memory_percentage": [[1000, 96.5], [1015, 98.2], [1030, 74.0]],
                "swap_percentage": [[1000, 0.0], [1015, 1.5], [1030, 0.5]],
                "load_1": [[1000, 2.0], [1015, 3.0], [1030, 1.5]],
            },
        },
    }
    analysis = analyze_telemetry_series(telemetry)
    assert len(analysis.containers) == 2
    assert "توازن بار بین هر 2 کانتینر" in analysis.load_balancer_symmetry
    assert "80%" in analysis.root_cause_correlation or "۸۰٪" in analysis.root_cause_correlation
    assert "svc-2" in analysis.root_cause_correlation
    assert "Swap" in analysis.root_cause_correlation
    md = analysis.to_notes_markdown()
    assert "* **کانتینر svc-1:**" in md
    assert "* **کانتینر svc-2:**" in md


def test_web_config_interpret_and_farashenasa_defaults_for_new_product(tmp_path: Path, monkeypatch):
    monkeypatch.setattr("src.graph.workflow.PROJECT_ROOT", tmp_path)
    monkeypatch.setattr("src.web.app.PROJECT_ROOT", tmp_path)

    def _blocked_factory(checkpointer):
        return build_stress_test_graph(
            checkpointer=checkpointer,
            probe_fn=lambda u, h, p, r: VMConnectivityResult(status="BLOCKED", reason="mock"),
        )

    client = TestClient(create_app(db_path=tmp_path / "policy_web.db", graph_factory=_blocked_factory))
    interp = client.post(
        "/api/config/interpret",
        json={
            "free_text": "سرویس محصول جدید است؛ رسپانس تایم p95 زیر 1 ثانیه و نرخ خطای مجاز 0.5 درصد باشد",
            "use_llm": False,
        },
    )
    assert interp.status_code == 200
    ov = interp.json()["overrides"]
    assert ov["sla_p95_ms"] == 1000.0
    assert ov["max_error_rate"] == 0.005

    # Default run without overrides keeps Farashenasa defaults (3000ms, 1%, 200 RPM, 0.25 slope)
    r = client.post(
        "/api/runs",
        json={
            "thread_id": "default_policy_check",
            "service_name": "DefaultSvc",
            "curl_command": "curl --location 'http://service.internal.example.com/predict'",
            "execution_mode": "vm",
        },
    )
    assert r.status_code == 202
    snap = {}
    for _ in range(30):
        snap = client.get("/api/runs/default_policy_check").json()
        if not snap["is_working"]:
            break
        time.sleep(0.03)
    assert snap["sla_p95_ms"] == 3000.0
    assert snap["max_error_rate"] == 0.01
    assert snap["target_rpm"] == 200.0
    assert snap["max_latency_slope_ratio"] == 0.25


def test_glfm_validator_inserts_hr_after_top_details_before_callout():
    md = "\n".join([
        "# گزارش تست",
        "",
        "مقدمه فارسی.",
        "",
        "---",
        "",
        "## 🎯 نتیجه‌گیری نهایی",
        "",
        "* **جمع‌بندی:** وضعیت تست.",
        "",
        "---",
        "",
        '<details dir="rtl" align="right" style="text-align: right;">',
        '<summary dir="rtl" align="right" style="text-align: right;">دستور نمونه</summary>',
        '<div dir="rtl" align="right" style="text-align: right;">',
        "",
        "نمونه",
        "",
        "</div>",
        "</details>",
        "",
        "---",
        "",
        "### مشخصات آزمون",
        "",
        "---",
        "",
        '<details dir="rtl" align="right" style="text-align: right;">',
        '<summary dir="rtl" align="right" style="text-align: right;">جدول کانتینرها</summary>',
        '<div dir="rtl" align="right" style="text-align: right;">',
        "",
        "متن تست",
        "",
        "</div>",
        "</details>",
        "",
        "> [!WARNING]",
        ">",
        "",
        "> **هشدار:** {-متن هشدار-}",
        "",
        "---",
        "",
        "> یادداشت ایجنت: همکاران مربوطه تگ شوند",
    ])
    sanitized = GLFMValidator.sanitize(md)
    violations = validate_glfm(sanitized)
    assert not violations, f"Unexpected GLFM violations: {violations}"
    assert "</details>\n\n---\n\n> [!WARNING]" in sanitized


def test_grafana_summary_pre_phase6_and_cpu_saturation_vs_negated_ram():
    pre = build_grafana_panel_summary(
        "",
        status="RUNNING",
        current_phase="phase3_smoke_3_5",
        has_grafana_interrupt=False,
        has_grafana_images=False,
    )
    assert "دریافت و ثبت شد" not in pre["summary"]
    assert "فاز ۶" in pre["summary"]

    notes = (
        "تحلیل منابع سرور:\n"
        "* **مصرف کانتینر svc-7:** CPU از 2.0% تا 99.4% (میانگین 42.0%، صف پردازش تا 18.2)، Cgroup Mem تا 61.0%، Process Mem تا 65.0% بدون افت ناگهانی و بدون نشتی رم.\n"
        "* **مصرف کانتینر svc-8:** CPU تا 96.2% (میانگین 84.5%)، Cgroup Mem تا 55.0% و Process Mem پایدار 60.0%.\n"
    )
    parsed = build_grafana_panel_summary(notes, status="COMPLETED", has_grafana_images=True)
    assert "دریافت و ثبت شد" not in parsed["summary"]
    assert len(parsed["containers"]) == 2
    assert all("{-" in c["status"] and "CPU" in c["status"] for c in parsed["containers"])
    assert all("{+" not in c["status"] for c in parsed["containers"])
    rems_joined = "\n".join(parsed["remediations"])
    assert "CPU" in rems_joined
    assert "حافظه (RAM)" not in rems_joined


def test_master_report_sanitizes_title_pipes_and_embeds_local_grafana_links():
    m = K6SummaryMetrics(
        total_requests=30,
        failed_requests=0,
        error_rate=0.0,
        rps=0.5,
        rpm=30.0,
        avg_ms=1500.0,
        med_ms=1450.0,
        min_ms=1200.0,
        max_ms=2100.0,
        p90_ms=1800.0,
        p95_ms=1900.0,
    )
    notes = (
        "* **توازن بار:** توازن برقرار است.\n"
        "* **مصرف کانتینر svc-1:** CPU تا 95.0% (میانگین 82.0%)، Cgroup Mem 50.0%، Process Mem 55.0% بدون افت ناگهانی.\n"
    )
    md = build_master_suite_report(
        service_name="LipReading",
        architecture_flavor="Cando Unencrypted",
        target_url="http://lip.example.com/lipReading",
        curl_masked="curl http://lip.example.com/lipReading",
        target_rpm=200.0,
        execution_timestamp="2026-12-16 10:00:00",
        script_name="k6_parametric_template.js",
        summary_run=m,
        test_runs=[
            RunReportItem(
                phase="phase3_smoke_3_5",
                test_id="p3_smoke_3vus_5m",
                title="اسموک پایه (`3 VUs × 5m` | `constant-vus`)",
                started_at="2026-12-16 10:00:00",
                ended_at="2026-12-16 10:05:00",
                metrics=m,
                console_tail="k6 summary output",
            )
        ],
        grafana_notes=notes,
        grafana_image_links=[("g1", "grafana/cpu.png")],
    )
    assert "grafana/cpu.png" in md
    assert "`3 VUs" not in md
    assert validate_glfm(md) == []


def test_publish_gitlab_auto_uploads_local_grafana_images(tmp_path: Path, monkeypatch):
    monkeypatch.setattr("src.graph.workflow.PROJECT_ROOT", tmp_path)
    monkeypatch.setattr("src.web.app.PROJECT_ROOT", tmp_path)
    monkeypatch.setenv("GITLAB_TOKEN", "dummy-token")
    monkeypatch.setenv("GITLAB_BASE_URL", "https://gitlab.example.com")

    img_dir = tmp_path / "runs" / "issue_504" / "upload_run_1" / "grafana"
    img_dir.mkdir(parents=True, exist_ok=True)
    img_file = img_dir / "panel_cpu.png"
    img_file.write_bytes(b"\x89PNG\r\n\x1a\n" + b"0" * 32)

    uploaded_notes: list[str] = []

    class FakeGitLab:
        def __init__(self, *a, **kw):
            pass

        def upload_file(self, project_path, file_path):
            assert Path(file_path).name == "panel_cpu.png"
            return {"markdown": f"![panel_cpu](/uploads/hash123/{Path(file_path).name})"}

        def render_markdown(self, project_path, text):
            return {"html": "<div>rendered</div>"}

        def post_issue_note(self, project_path, issue_iid, body):
            uploaded_notes.append(body)
            return {"id": 998877}

    monkeypatch.setattr("src.web.app.GitLabClient", FakeGitLab)

    def _blocked_factory(checkpointer):
        return build_stress_test_graph(
            checkpointer=checkpointer,
            probe_fn=lambda u, h, p, r: VMConnectivityResult(status="BLOCKED", reason="mock"),
        )

    app = create_app(db_path=tmp_path / "gl_up.db", graph_factory=_blocked_factory)
    client = TestClient(app)

    r = client.post(
        "/api/runs",
        json={
            "thread_id": "upload_run_1",
            "service_name": "LipReading",
            "curl_command": "curl --location 'http://lip.example.com/lipReading'",
            "execution_mode": "local",
            "project_id": "ai/perf",
            "issue_iid": 504,
            "data_dir": str(img_dir),
        },
    )
    assert r.status_code == 202
    for _ in range(30):
        snap = client.get("/api/runs/upload_run_1").json()
        if not snap["is_working"]:
            break
        time.sleep(0.03)

    # Seed state with final_report_md containing local grafana/panel_cpu.png reference
    cfg = {"configurable": {"thread_id": "upload_run_1"}}
    m = K6SummaryMetrics(
        total_requests=1,
        failed_requests=0,
        error_rate=0.0,
        rps=0.2,
        rpm=12.0,
        avg_ms=500.0,
        med_ms=500.0,
        min_ms=500.0,
        max_ms=500.0,
        p90_ms=500.0,
        p95_ms=500.0,
    )
    report_with_local_img = build_master_suite_report(
        service_name="LipReading",
        architecture_flavor="Cando Unencrypted",
        target_url="http://lip.example.com/lipReading",
        curl_masked="curl http://lip.example.com/lipReading",
        target_rpm=200.0,
        execution_timestamp="2026-12-16 10:00:00",
        script_name="k6_parametric_template.js",
        summary_run=m,
        test_runs=[
            RunReportItem(
                phase="phase1_sanity_1x1",
                test_id="p1_sanity_1x1",
                title="تست سلامت",
                started_at="2026-12-16 10:00:00",
                ended_at="2026-12-16 10:00:05",
                metrics=m,
                console_tail="ok",
            )
        ],
        grafana_image_links=[("panel_cpu", "grafana/panel_cpu.png")],
    )
    app.state.manager._app.update_state(
        cfg,
        {
            "grafana_image_paths": [str(img_file)],
            "final_report_md": report_with_local_img,
            "glfm_violations": [],
        },
    )

    pub = client.post(
        "/api/runs/upload_run_1/publish_gitlab",
        json={"confirm_publish": True, "project_id": "ai/perf", "issue_iid": 504},
    )
    assert pub.status_code == 200, pub.text
    assert pub.json()["note_id"] == 998877
    assert uploaded_notes and "/uploads/hash123/panel_cpu.png" in uploaded_notes[0]
    assert "grafana/panel_cpu.png" not in uploaded_notes[0]
