"""Real k6 local integration test validating templates/k6_parametric_template.js end-to-end."""

from __future__ import annotations

import json
import shutil
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from src.tools.vm_runner import execute_k6_test


class _PredictHandler(BaseHTTPRequestHandler):
    def do_POST(self):
        length = int(self.headers.get("Content-Length", "0") or 0)
        if length > 0:
            self.rfile.read(length)
        payload = json.dumps({"status": 200, "data": {"message": "success"}}).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def log_message(self, format, *args):
        return


@pytest.mark.skipif(shutil.which("k6") is None, reason="k6 binary is not installed in PATH")
def test_real_k6_parametric_template_local_execution(tmp_path: Path):
    server = ThreadingHTTPServer(("127.0.0.1", 0), _PredictHandler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()

    try:
        template_path = Path(__file__).resolve().parent.parent / "templates" / "k6_parametric_template.js"
        res = execute_k6_test(
            mode="local",
            run_id="real_k6_smoke",
            test_id="p1_real_1x2",
            script_path=template_path,
            env_vars={
                "SERVICE_NAME": "LocalEchoAI",
                "TARGET_URL": f"http://127.0.0.1:{port}/predict",
                "HTTP_METHOD": "POST",
                "SCENARIO_TYPE": "per_vu_iterations",
                "VUS": "1",
                "ITERATIONS": "2",
                "ABORT_ON_FAIL": "false",
                "TIMEOUT": "90s",
                "JSON_BODY": json.dumps({"text": "hello"}),
                "SUCCESS_CHECKS_JSON": json.dumps([{"path": "status", "op": "eq", "value": 200}]),
            },
            local_results_dir=tmp_path / "results",
            collect_csv=True,
            timeout_sec=30,
        )
    finally:
        server.shutdown()
        server.server_close()

    assert res.exit_code == 0
    assert res.aborted_early is False
    assert res.metrics is not None
    assert res.metrics.total_requests == 2
    assert res.metrics.error_rate == 0.0
    assert res.metrics.checks_failed == 0
    assert res.summary_path.exists()
    assert res.csv_path is not None and res.csv_path.exists()
    assert "load test started:" in res.console_tail

