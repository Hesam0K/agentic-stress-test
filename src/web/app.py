"""FastAPI MVP web backend managing LangGraph runs, Single-Test Mutex, interrupts, and Grafana uploads."""

from __future__ import annotations

import asyncio
import json
import shutil
import sqlite3
import threading
import traceback
import uuid
from pathlib import Path
from typing import Any, Dict, List, Optional

from fastapi import FastAPI, File, Form, HTTPException, UploadFile
from fastapi.responses import FileResponse, HTMLResponse, StreamingResponse
from langgraph.checkpoint.sqlite import SqliteSaver
from langgraph.types import Command
from pydantic import BaseModel, Field

from src.graph.workflow import (
    PROJECT_ROOT,
    append_run_log,
    build_stress_test_graph,
    extract_extra_context,
    resolve_run_root,
)
from src.llm import load_llm_config
from src.tools.curl_discovery import parse_curl
from src.tools.gitlab_client import GitLabClient
from src.tools.glfm_reporter import build_grafana_panel_summary, sanitize_glfm, validate_glfm
from src.tools.vm_runner import VMConfig, mask_sensitive_text, run_ssh_command
from src.web.locks import ExecutionLock, InMemoryExecutionLock

ALLOWED_GRAFANA_EXTENSIONS = {".png", ".jpg", ".jpeg", ".webp", ".gif"}
MAX_GRAFANA_UPLOAD_BYTES = 15 * 1024 * 1024  # 15 MiB per file


DEFAULT_DB_PATH = PROJECT_ROOT / "runs" / "checkpoints.db"
STATIC_INDEX = Path(__file__).resolve().parent / "static" / "index.html"


class StartRunRequest(BaseModel):
    """Payload to start a new LangGraph stress test run."""

    thread_id: Optional[str] = None
    run_id: Optional[str] = None
    issue_iid: int = 0
    project_id: str = ""
    service_name: str = Field(..., min_length=1)
    architecture_flavor: str = "کانتینری مستقل"
    curl_command: str = Field(..., min_length=5)
    execution_mode: str = Field(default="vm", pattern="^(vm|local)$")
    remote_media_dir: str = ""
    local_media_dir: str = ""
    local_media_files: List[str] = Field(default_factory=list)
    resolve_ip: str = ""
    target_rpm: float = 200.0
    phase5_gate_rpm: float = 200.0
    sla_p95_ms: float = 3000.0
    breakpoint_p95_ms: float = 30000.0
    max_error_rate: float = Field(default=0.01, ge=0.0, le=1.0)
    max_latency_slope_ratio: float = Field(default=0.25, ge=0.0, le=2.0)
    cool_down_sec: float = 45.0
    max_phase4_attempts: int = 3
    interactive_approval: bool = True
    skip_grafana: bool = False
    active_workers: Optional[int] = None
    infra_notes: str = ""
    extra_context: str = ""
    request_timeout_sec: Optional[int] = None
    previous_note_url: str = ""
    previous_rpm: Optional[float] = None
    upload_grafana_to_gitlab: bool = False
    verify_gitlab_markdown: bool = False


class ResumeRunRequest(BaseModel):
    """Payload to resume an interrupted or paused LangGraph thread."""

    payload: Any = None


class PublishGitLabRequest(BaseModel):
    """Explicit confirmation payload before publishing final report to GitLab."""

    confirm_publish: bool = False
    project_id: Optional[str] = None
    issue_iid: Optional[int] = None
    body_override: Optional[str] = None


class InterpretConfigRequest(BaseModel):
    """Payload to convert natural-language notes & interactive Q&A answers into test overrides."""

    service_name: str = ""
    curl_command: str = ""
    execution_mode: str = "vm"
    free_text: str = ""
    qa_answers: List[Dict[str, Any]] = Field(default_factory=list)
    use_llm: bool = True


QA_CONFIG_STEPS: List[Dict[str, Any]] = [
    {
        "id": "arch_media",
        "title": "بستر سرویس و محل فایل‌های تست",
        "question": "سرویس روی چه بستری مستقر است و فایل‌های تست (ویدئو/صوت/تصویر) کجا قرار دارند؟",
        "placeholder": "مثلاً: کندویی غیررمز است و فایل‌ها روی VM در ~/k6_data قرار دارند",
        "options": [
            {"label": "کندویی غیر رمزنگاری‌شده (Cando Unencrypted)", "value": "بستر سرویس کندویی غیر رمزنگاری‌شده است"},
            {"label": "کندویی رمزنگاری‌شده (Cando Encrypted)", "value": "بستر سرویس کندویی رمزنگاری‌شده است"},
            {"label": "بک مشترک (Cerebro)", "value": "بستر سرویس بک مشترک (Cerebro) است"},
            {"label": "مسیر speaking روی VM", "value": "مسیر فایل‌های تست روی VM برابر ~/k6_faceVerification_cando/data/random_speaking_videos است"},
            {"label": "مسیر manner روی VM", "value": "مسیر فایل‌های تست روی VM برابر ~/k6_faceVerification_cando/data/random_manner_videos است"},
            {"label": "مسیر gesture روی VM", "value": "مسیر فایل‌های تست روی VM برابر ~/k6_faceVerification_cando/data/random_gesture_videos است"},
        ],
    },
    {
        "id": "sla_rate",
        "title": "نرخ هدف و معیارهای پذیرش محصول",
        "question": "نرخ هدف (RPM)، سقف تاخیر مجاز (p95 SLA) و حداکثر نرخ خطای قابل قبول محصول چقدر است؟",
        "placeholder": "مثلاً: سرویس محصول جدید با p95 زیر 1 ثانیه، خطای مجاز 0.5 درصد و نرخ هدف 300 RPM",
        "options": [
            {"label": "پیش‌فرض فراشناسا (200 RPM | SLA < 3s | خطا < 1%)", "value": "نرخ هدف 200 RPM و حد مجاز SLA برابر 3 ثانیه و نرخ خطای مجاز 1 درصد است"},
            {"label": "سرویس سریع و حساس (300 RPM | p95 < 1s | خطا < 0.5%)", "value": "نرخ هدف 300 RPM، رسپانس تایم p95 زیر 1 ثانیه و نرخ خطای مجاز 0.5 درصد است"},
            {"label": "سرویس فوق‌حساس (300 RPM | p95 < 0.5s | خطا < 0.1%)", "value": "نرخ هدف 300 RPM، رسپانس تایم p95 زیر 500 میلی‌ثانیه و نرخ خطای مجاز 0.1 درصد است"},
            {"label": "سرویس سنگین ویدئویی (Timeout 90s | Breakpoint 30s)", "value": "تایم اوت 90 ثانیه و نقطه شکست 30 ثانیه است"},
        ],
    },
    {
        "id": "monitoring_hitl",
        "title": "پایش گرافانا و تایید مراحل سنگین",
        "question": "آیا پایان آزمون نمودارهای گرافانا بررسی شود و پیش از سناریوهای سنگین تایید دستی بگیریم؟",
        "placeholder": "مثلاً: گرافانا داریم اما تایید دستی بین مراحل خاموش باشد",
        "options": [
            {"label": "گرافانا فعال + توقف تایید دستی (پیشنهادی)", "value": "گرافانا فعال و تایید دستی روشن باشد"},
            {"label": "گرافانا فعال + اجرای پیوسته بدون مکث", "value": "گرافانا فعال و تایید خودکار باشد"},
            {"label": "بدون گرافانا (فقط تحلیل کلاینت k6)", "value": "گرافانا ندارد (بدون گرافانا)"},
        ],
    },
    {
        "id": "gitlab_baseline",
        "title": "اتصال گیت‌لب و مقایسه با سابقه",
        "question": "شماره ایشو یا لینک کامنت تست قبلی برای مقایسه وجود دارد؟",
        "placeholder": "مثلاً: ایشو #504 در farashenasa/Authentication/QualityControl با نرخ قبلی 78.3 RPM",
        "options": [
            {"label": "گزارش محلی (بدون ثبت در گیت‌لب)", "value": "بدون نیاز به ارسال به گیت‌لب"},
            {"label": "پروژه کنترل کیفیت + آپلود نمودار و بررسی GLFM", "value": "پروژه farashenasa/Authentication/QualityControl با آپلود گرافانا و بررسی GLFM"},
        ],
    },
    {
        "id": "infra_notes",
        "title": "نکات زیرساختی و متفرقه",
        "question": "نکته زیرساختی خاصی (تعداد ورکر، تعداد کانتینر یا تغییر اخیر سرور) برای تحلیل بهتر وجود دارد؟",
        "placeholder": "مثلاً: سرویس با 8 کانتینر و 2 ورکر روی هر کانتینر (رم 8 گیگ) بالا آمده است",
        "options": [
            {"label": "4 ورکر فعال در هر کانتینر", "value": "تعداد ورکرهای فعال 4 ورکر است"},
            {"label": "2 ورکر فعال در هر کانتینر", "value": "تعداد ورکرهای فعال 2 ورکر است"},
            {"label": "خنک‌سازی سریع (30 ثانیه)", "value": "وقفه خنک‌سازی 30 ثانیه باشد"},
            {"label": "نکته خاص دیگری ندارم", "value": ""},
        ],
    },
]


class RunManager:
    """Thread-safe manager wrapping SqliteSaver, compiled LangGraph, and a Single-Test Mutex."""

    def __init__(
        self,
        db_path: Path = DEFAULT_DB_PATH,
        graph_factory: Any = None,
        execution_lock: Optional[ExecutionLock] = None,
    ) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(str(self.db_path), check_same_thread=False)
        self._conn.execute("PRAGMA journal_mode=WAL;")
        self._conn.execute("PRAGMA synchronous=NORMAL;")
        self._conn.execute("PRAGMA busy_timeout=5000;")
        self._db_lock = threading.Lock()
        self._checkpointer = SqliteSaver(self._conn)
        self._app = graph_factory(self._checkpointer) if graph_factory else build_stress_test_graph(checkpointer=self._checkpointer)
        self._exec_lock: ExecutionLock = execution_lock or InMemoryExecutionLock()
        self._state_lock = threading.Lock()
        self._active_thread_id: Optional[str] = None
        self._active_node: Dict[str, str] = {}
        self._worker_errors: Dict[str, str] = {}
        self._staged_grafana: Dict[str, Dict[str, List[str]]] = {}
        self._pending_initial: Dict[str, Dict[str, Any]] = {}
        self._summary_cache: Dict[str, Dict[str, Any]] = {}

    @property
    def active_thread_id(self) -> Optional[str]:
        with self._state_lock:
            return self._active_thread_id

    def list_thread_ids(self) -> List[str]:
        db_ids: List[str] = []
        try:
            with self._db_lock:
                rows = self._conn.execute(
                    "SELECT thread_id, MAX(rowid) AS mr FROM checkpoints GROUP BY thread_id ORDER BY mr DESC"
                ).fetchall()
            db_ids = [str(r[0]) for r in rows if r and r[0]]
        except sqlite3.OperationalError:
            db_ids = []
        with self._state_lock:
            pending_ids = list(reversed(list(self._pending_initial.keys())))
            active_id = self._active_thread_id
        merged: List[str] = []
        for tid in ([active_id] if active_id else []) + pending_ids + db_ids:
            if tid and tid not in merged:
                merged.append(tid)
        return merged

    def _run_dir(self, values: Dict[str, Any], thread_id: str) -> Path:
        issue_iid = int(values.get("issue_iid") or 0)
        run_id = str(values.get("run_id") or thread_id)
        return resolve_run_root(PROJECT_ROOT, issue_iid, run_id)

    def get_run_logs(self, thread_id: str, tail_lines: int = 250) -> str:
        snap = self.get_run_snapshot(thread_id)
        log_path = self._run_dir(snap, thread_id) / "debug.log"
        if not log_path.exists():
            return "(لاگی برای این اجرا ثبت نشده است.)"
        lines = log_path.read_text(encoding="utf-8", errors="replace").splitlines()
        return mask_sensitive_text("\n".join(lines[-tail_lines:]))

    def _infer_phase_label(
        self,
        values: Dict[str, Any],
        next_nodes: List[str],
        active_node: str = "",
    ) -> str:
        if values.get("status") == "COMPLETED":
            return "تکمیل‌شده (فاز ۷)"
        if values.get("status") == "BLOCKED":
            return "متوقف / مسدودشده"
        if active_node:
            return active_node
        if next_nodes:
            return next_nodes[0]
        hist = values.get("history") or []
        if hist:
            return str(hist[-1].get("phase") or "running")
        return "phase0_init"

    def get_run_snapshot(self, thread_id: str) -> Dict[str, Any]:
        cfg = {"configurable": {"thread_id": thread_id}}
        snap = self._app.get_state(cfg)
        vals = dict(snap.values or {})
        with self._state_lock:
            is_working = self._active_thread_id == thread_id
            active_node = self._active_node.get(thread_id, "") if is_working else ""
            worker_err = self._worker_errors.get(thread_id, "")
            pending = dict(self._pending_initial.get(thread_id) or {})

        if not vals and not snap.next:
            if is_working or pending or worker_err:
                vals = pending
            else:
                raise KeyError(f"Thread '{thread_id}' not found.")

        next_nodes = list(snap.next or [])
        interrupts: List[Any] = []
        for t in snap.tasks or ():
            for intr in getattr(t, "interrupts", ()) or ():
                interrupts.append(getattr(intr, "value", intr))

        error_msg = str(vals.get("error_message") or worker_err or "")
        history_list = vals.get("history") or []
        last_metrics = (history_list[-1].get("metrics") or {}) if history_list else {}
        current_phase = self._infer_phase_label(vals, next_nodes, active_node=active_node)
        has_graf_intr = any(
            isinstance(intr, dict) and intr.get("phase") == "phase6_grafana_validation"
            for intr in interrupts
        )
        graf_panel = build_grafana_panel_summary(
            grafana_notes=vals.get("grafana_notes", ""),
            grafana_resource_brief=vals.get("grafana_resource_brief", ""),
            summary_metrics_dict=(vals.get("sustained_summary") or last_metrics),
            error_message=error_msg,
            sla_p95_ms=float(vals.get("sla_p95_ms", 3000.0)),
            active_workers=vals.get("active_workers"),
            skip_grafana=bool(vals.get("skip_grafana", False)),
            max_error_rate=float(vals.get("max_error_rate", 0.01)),
            status=str(vals.get("status", "RUNNING")),
            current_phase=current_phase,
            has_grafana_interrupt=has_graf_intr,
            has_grafana_images=bool(vals.get("grafana_image_paths") or []),
        )
        raw_final_md = str(vals.get("final_report_md") or "")
        final_md = sanitize_glfm(raw_final_md) if raw_final_md.strip() else ""
        glfm_violations = validate_glfm(final_md) if final_md else (vals.get("glfm_violations") or [])
        return {
            "thread_id": thread_id,
            "run_id": vals.get("run_id", thread_id),
            "issue_iid": vals.get("issue_iid", 0),
            "project_id": vals.get("project_id", ""),
            "service_name": vals.get("service_name", ""),
            "architecture_flavor": vals.get("architecture_flavor", ""),
            "execution_mode": vals.get("execution_mode", "vm"),
            "target_url": vals.get("target_url", ""),
            "target_rpm": vals.get("target_rpm", 200.0),
            "sla_p95_ms": vals.get("sla_p95_ms", 3000.0),
            "max_error_rate": float(vals.get("max_error_rate", 0.01)),
            "max_latency_slope_ratio": float(vals.get("max_latency_slope_ratio", 0.25)),
            "skip_grafana": bool(vals.get("skip_grafana", False)),
            "active_workers": vals.get("active_workers"),
            "infra_notes": vals.get("infra_notes", ""),
            "status": vals.get("status", "RUNNING"),
            "vm_status": vals.get("vm_status", ""),
            "vm_reason": vals.get("vm_reason", ""),
            "current_phase": current_phase,
            "active_node": active_node,
            "next_nodes": next_nodes,
            "interrupts": interrupts,
            "is_working": is_working,
            "error_message": error_msg,
            "history": vals.get("history") or [],
            "stepped_result": vals.get("stepped_result") or {},
            "candidate_rpm": vals.get("candidate_rpm"),
            "max_observed_rpm": vals.get("max_observed_rpm"),
            "sustained_summary": vals.get("sustained_summary") or {},
            "grafana_window": vals.get("grafana_window", ""),
            "grafana_notes": vals.get("grafana_notes", ""),
            "grafana_resource_brief": vals.get("grafana_resource_brief", ""),
            "grafana_panel_summary": graf_panel,
            "grafana_image_paths": vals.get("grafana_image_paths") or [],
            "grafana_images_by_test": vals.get("grafana_images_by_test") or {},
            "grafana_image_links_by_test": vals.get("grafana_image_links_by_test") or {},
            "final_report_md": final_md,
            "preview_path": vals.get("preview_path", ""),
            "glfm_violations": glfm_violations,
        }

    def _build_light_summary_item(self, tid: str) -> Optional[Dict[str, Any]]:
        """Build lightweight run summary without heavy Grafana report parsing, caching finished runs."""
        with self._state_lock:
            is_working = self._active_thread_id == tid
            active_node = self._active_node.get(tid, "") if is_working else ""
            cached = None if is_working else self._summary_cache.get(tid)
            pending = dict(self._pending_initial.get(tid) or {})
        if cached is not None:
            return cached

        cfg = {"configurable": {"thread_id": tid}}
        snap = self._app.get_state(cfg)
        vals = dict(snap.values or {})
        if not vals and not snap.next:
            if is_working or pending:
                vals = pending
            else:
                return None

        next_nodes = list(snap.next or [])
        has_interrupt = any(
            getattr(t, "interrupts", None) for t in (snap.tasks or ())
        )
        status = str(vals.get("status") or "RUNNING")
        item = {
            "thread_id": tid,
            "service_name": vals.get("service_name", ""),
            "execution_mode": vals.get("execution_mode", "vm"),
            "status": status,
            "current_phase": self._infer_phase_label(vals, next_nodes, active_node=active_node),
            "active_node": active_node,
            "has_interrupt": bool(has_interrupt),
            "is_working": is_working,
            "history_count": len(vals.get("history") or []),
        }
        if not is_working and not has_interrupt and status in {"COMPLETED", "BLOCKED", "FAILED"}:
            with self._state_lock:
                self._summary_cache[tid] = item
        return item

    def list_runs_summary(self) -> List[Dict[str, Any]]:
        summaries: List[Dict[str, Any]] = []
        for tid in self.list_thread_ids():
            try:
                item = self._build_light_summary_item(tid)
                if item is not None:
                    summaries.append(item)
            except Exception:
                continue

        def _priority(item: Dict[str, Any]) -> int:
            if item.get("is_working"):
                return 0
            if item.get("has_interrupt"):
                return 1
            if item.get("status") == "RUNNING":
                return 2
            return 3

        return sorted(summaries, key=_priority)

    def _spawn_graph_task(self, thread_id: str, invoke_arg: Any, run_root: Optional[Path] = None) -> None:
        if not self._exec_lock.acquire(thread_id, timeout_sec=0.0):
            active = self._exec_lock.current_owner() or self.active_thread_id
            raise RuntimeError(f"Another stress test run ('{active}') is currently active (Single-Test Mutex).")

        with self._state_lock:
            self._active_thread_id = thread_id
            self._worker_errors.pop(thread_id, None)
            self._summary_cache.pop(thread_id, None)

        def _worker() -> None:
            try:
                cfg = {"configurable": {"thread_id": thread_id}}
                for mode, chunk in self._app.stream(invoke_arg, config=cfg, stream_mode=["tasks", "updates"]):
                    if mode == "tasks" and isinstance(chunk, dict):
                        node_name = str(chunk.get("name") or "")
                        if not node_name:
                            continue
                        if "input" in chunk and "result" not in chunk:
                            with self._state_lock:
                                self._active_node[thread_id] = node_name
                            if run_root is not None:
                                append_run_log(run_root, "graph_node", f"ENTER node={node_name}")
                        elif "result" in chunk:
                            interrupts = chunk.get("interrupts") or ()
                            with self._state_lock:
                                if self._active_node.get(thread_id) == node_name:
                                    self._active_node[thread_id] = ""
                            if run_root is not None:
                                if interrupts:
                                    append_run_log(run_root, "graph_node", f"INTERRUPT node={node_name}")
                                else:
                                    append_run_log(run_root, "graph_node", f"EXIT node={node_name}")
            except Exception as exc:
                masked_err = mask_sensitive_text(str(exc))
                tb = mask_sensitive_text(traceback.format_exc())
                if run_root is not None:
                    append_run_log(run_root, "worker_error", f"{masked_err}\n{tb}")
                with self._state_lock:
                    self._worker_errors[thread_id] = masked_err
                # Persist failure into LangGraph checkpoint so server restarts never leave status=RUNNING
                try:
                    self._app.update_state(
                        {"configurable": {"thread_id": thread_id}},
                        {"status": "FAILED", "error_message": masked_err},
                    )
                except Exception:
                    pass
            finally:
                with self._state_lock:
                    self._active_thread_id = None
                    self._active_node.pop(thread_id, None)
                    self._pending_initial.pop(thread_id, None)
                    self._summary_cache.pop(thread_id, None)
                self._exec_lock.release(thread_id)

        t = threading.Thread(target=_worker, daemon=True, name=f"stress-run-{thread_id}")
        t.start()

    def start_run(self, req: StartRunRequest) -> str:
        tid = (req.thread_id or "").strip() or f"{req.service_name.lower().replace(' ', '_')}_{uuid.uuid4().hex[:6]}"
        run_id = (req.run_id or "").strip() or tid
        initial_state: Dict[str, Any] = req.model_dump(exclude={"thread_id"}, exclude_none=True)
        initial_state["run_id"] = run_id
        run_root = resolve_run_root(PROJECT_ROOT, int(initial_state.get("issue_iid") or 0), run_id)
        append_run_log(
            run_root,
            "web_start",
            f"Starting thread={tid} service={req.service_name} mode={req.execution_mode} skip_grafana={req.skip_grafana} active_workers={req.active_workers}",
        )
        with self._state_lock:
            self._pending_initial[tid] = dict(initial_state)
        self._spawn_graph_task(tid, initial_state, run_root=run_root)
        return tid

    def resume_run(self, thread_id: str, payload: Any) -> None:
        snap = self.get_run_snapshot(thread_id)
        run_root = self._run_dir(snap, thread_id)
        arg = None if payload is None else Command(resume=payload)
        payload_desc = (
            "None (continue checkpoint)"
            if payload is None
            else (f"payload_keys={list(payload.keys())}" if isinstance(payload, dict) else type(payload).__name__)
        )
        append_run_log(run_root, "web_resume", f"Resuming thread={thread_id} {payload_desc}")
        self._spawn_graph_task(thread_id, arg, run_root=run_root)

    def build_failure_report(self, thread_id: str) -> Dict[str, Any]:
        """Generate and persist a GLFM failure report via phase7_report for a BLOCKED run."""
        snap = self.get_run_snapshot(thread_id)
        if not snap.get("history"):
            raise ValueError("No k6 test runs recorded for this thread yet.")
        if not self._exec_lock.acquire(thread_id, timeout_sec=0.0):
            active = self._exec_lock.current_owner() or self.active_thread_id
            raise RuntimeError(f"Another stress test run ('{active}') is currently active.")
        try:
            with self._state_lock:
                self._summary_cache.pop(thread_id, None)
            cfg = {"configurable": {"thread_id": thread_id}}
            err_msg = snap.get("error_message") or "آزمون در مراحل اولیه متوقف شد."
            self._app.update_state(
                cfg,
                {
                    "grafana_complete": True,
                    "grafana_notes": f"آزمون پیش از ورود به مرحله پایش گرافانا (فاز ۶) متوقف شد ({err_msg}).",
                    "grafana_resource_brief": (
                        f"آزمون در مراحل اولیه متوقف شد و به فاز پایش گرافانا (فاز ۶) نرسید؛ دلیل توقف: {err_msg}"
                    ),
                },
                as_node="phase6_grafana",
            )
            self._app.invoke(None, config=cfg)
            return self.get_run_snapshot(thread_id)
        finally:
            self._exec_lock.release(thread_id)

    def get_grafana_dir(self, thread_id: str) -> Path:
        snap = self.get_run_snapshot(thread_id)
        gdir = self._run_dir(snap, thread_id) / "grafana"
        gdir.mkdir(parents=True, exist_ok=True)
        return gdir

    def stage_grafana_files(self, thread_id: str, bucket: str, paths: List[str]) -> Dict[str, List[str]]:
        with self._state_lock:
            staged = self._staged_grafana.setdefault(thread_id, {})
            lst = staged.setdefault(bucket, [])
            for p in paths:
                if p not in lst:
                    lst.append(p)
            return {k: list(v) for k, v in staged.items() if v}

    def pop_staged_grafana(self, thread_id: str) -> Dict[str, List[str]]:
        with self._state_lock:
            return dict(self._staged_grafana.pop(thread_id, {}))


def create_app(
    db_path: Path = DEFAULT_DB_PATH,
    graph_factory: Any = None,
    execution_lock: Optional[ExecutionLock] = None,
) -> FastAPI:
    """Create the MVP FastAPI application."""
    manager = RunManager(db_path=db_path, graph_factory=graph_factory, execution_lock=execution_lock)
    app = FastAPI(title="Agentic Stress Test Control Panel (MVP)", version="0.2.0")
    app.state.manager = manager

    @app.get("/", response_class=HTMLResponse)
    def serve_ui() -> HTMLResponse:
        if not STATIC_INDEX.exists():
            return HTMLResponse("<h1>UI not found</h1>", status_code=404)
        return HTMLResponse(STATIC_INDEX.read_text(encoding="utf-8"))

    @app.get("/api/health")
    def health() -> Dict[str, Any]:
        return {
            "status": "ok",
            "local_k6_installed": shutil.which("k6") is not None,
            "active_thread_id": manager.active_thread_id,
            "db_path": str(manager.db_path),
        }

    @app.get("/api/preflight")
    def preflight(step: Optional[str] = None) -> Dict[str, Any]:
        """Run safe read-only readiness checks (all steps or a single step for live UI progress)."""
        target = (step or "").strip().lower()

        def _check_local_k6() -> Dict[str, Any]:
            k6_path = shutil.which("k6")
            return {"ok": k6_path is not None, "detail": k6_path or "k6 not found locally"}

        def _check_vm_ssh() -> Dict[str, Any]:
            try:
                vm = VMConfig.from_env()
                proc = run_ssh_command(vm, "k6 version && pgrep -x k6 | wc -l", timeout=15)
                return {
                    "ok": proc.returncode == 0,
                    "detail": mask_sensitive_text((proc.stdout or proc.stderr).strip()),
                }
            except Exception as exc:
                return {"ok": False, "detail": mask_sensitive_text(str(exc))}

        def _check_gitlab() -> Dict[str, Any]:
            try:
                user = GitLabClient().test_connection()
                return {"ok": True, "detail": f"Active user ID={user.get('id')}"}
            except Exception as exc:
                return {"ok": False, "detail": mask_sensitive_text(str(exc))}

        def _check_llm() -> Dict[str, Any]:
            try:
                cfg = load_llm_config()
                return {"ok": True, "detail": f"{cfg.provider}/{cfg.model} (vision={cfg.supports_vision})"}
            except Exception as exc:
                return {"ok": False, "detail": mask_sensitive_text(str(exc))}

        if target == "local_k6":
            res = _check_local_k6()
            return {"step": "local_k6", **res}
        if target == "vm_ssh":
            return {"step": "vm_ssh", **_check_vm_ssh()}
        if target == "gitlab":
            return {"step": "gitlab", **_check_gitlab()}
        if target == "llm":
            return {"step": "llm", **_check_llm()}

        k6_res = _check_local_k6()
        return {
            "local_k6": k6_res["ok"],
            "vm_ssh": _check_vm_ssh(),
            "gitlab": _check_gitlab(),
            "llm": _check_llm(),
        }

    @app.get("/api/config/qa_schema")
    def get_qa_schema() -> Dict[str, Any]:
        """Return interactive Q&A wizard steps with preset chips and free-text prompts."""
        return {"steps": QA_CONFIG_STEPS}

    @app.post("/api/config/interpret")
    def interpret_config(req: InterpretConfigRequest) -> Dict[str, Any]:
        """Interpret natural-language optional notes and Q&A answers into structured overrides."""
        parts: List[str] = []
        for item in req.qa_answers:
            if not isinstance(item, dict):
                continue
            ans = str(item.get("answer") or "").strip()
            q = str(item.get("question") or item.get("step_id") or "").strip()
            if ans:
                parts.append(f"{q}: {ans}" if q else ans)
        if req.free_text.strip():
            parts.append(req.free_text.strip())
        combined = "\n".join(parts).strip()

        extracted = extract_extra_context(combined, use_llm=req.use_llm) if combined else extract_extra_context("", use_llm=False)
        curl_preview: Dict[str, Any] = {}
        if req.curl_command.strip():
            try:
                parsed = parse_curl(req.curl_command)
                curl_preview = {
                    "valid": True,
                    "method": parsed.method,
                    "url": parsed.url,
                    "host": parsed.host,
                    "file_fields": list(parsed.file_fields.keys()),
                    "form_fields": list(parsed.form_fields.keys()),
                }
            except Exception as exc:
                curl_preview = {"valid": False, "error": str(exc)}

        return {
            "overrides": extracted.to_overrides_dict(),
            "applied_labels": extracted.describe_persian(),
            "analysis_summary": extracted.analysis_summary,
            "extra_context": combined,
            "curl_preview": curl_preview,
        }

    @app.get("/api/runs/{thread_id}/logs")
    def get_run_logs(thread_id: str) -> Dict[str, Any]:
        try:
            return {"thread_id": thread_id, "logs": manager.get_run_logs(thread_id)}
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc))

    @app.get("/api/runs")
    def list_runs() -> Dict[str, Any]:
        return {"runs": manager.list_runs_summary(), "active_thread_id": manager.active_thread_id}

    @app.post("/api/runs", status_code=202)
    def start_run(req: StartRunRequest) -> Dict[str, Any]:
        try:
            tid = manager.start_run(req)
            return {"thread_id": tid, "accepted": True}
        except RuntimeError as exc:
            raise HTTPException(status_code=409, detail=str(exc))

    @app.get("/api/runs/{thread_id}")
    def get_run(thread_id: str) -> Dict[str, Any]:
        try:
            return manager.get_run_snapshot(thread_id)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc))

    @app.get("/api/runs/{thread_id}/events")
    async def stream_run_events(thread_id: str) -> StreamingResponse:
        """Stream Server-Sent Events (SSE) snapshots while a run is active or waiting."""
        try:
            manager.get_run_snapshot(thread_id)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc))

        async def _event_gen():
            last_sig = ""
            while True:
                try:
                    snap = manager.get_run_snapshot(thread_id)
                except KeyError:
                    yield f"event: error\ndata: {json.dumps({'detail': 'Run not found'})}\n\n"
                    break
                payload = {
                    "thread_id": thread_id,
                    "status": snap.get("status"),
                    "current_phase": snap.get("current_phase"),
                    "active_node": snap.get("active_node"),
                    "is_working": snap.get("is_working"),
                    "interrupts": snap.get("interrupts"),
                    "history_count": len(snap.get("history") or []),
                    "error_message": snap.get("error_message"),
                }
                sig = json.dumps(payload, sort_keys=True, ensure_ascii=False)
                if sig != last_sig:
                    last_sig = sig
                    yield f"data: {sig}\n\n"
                if not snap.get("is_working") and (
                    snap.get("interrupts") or snap.get("status") in {"COMPLETED", "BLOCKED", "FAILED"}
                ):
                    break
                await asyncio.sleep(1.0)

        return StreamingResponse(_event_gen(), media_type="text/event-stream")

    @app.post("/api/runs/{thread_id}/resume", status_code=202)
    def resume_run(thread_id: str, req: ResumeRunRequest) -> Dict[str, Any]:
        try:
            manager.resume_run(thread_id, req.payload)
            return {"thread_id": thread_id, "accepted": True}
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc))
        except RuntimeError as exc:
            raise HTTPException(status_code=409, detail=str(exc))

    @app.post("/api/runs/{thread_id}/grafana")
    async def upload_grafana_images(
        thread_id: str,
        bucket: str = Form("general"),
        notes: str = Form(""),
        auto_resume: bool = Form(True),
        files: List[UploadFile] = File(default=[]),
    ) -> Dict[str, Any]:
        try:
            gdir = manager.get_grafana_dir(thread_id)
            snap = manager.get_run_snapshot(thread_id)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc))

        saved_paths: List[str] = []
        bucket_key = bucket.strip() or "general"

        for up in files:
            safe_name = Path(up.filename or "grafana.png").name
            ext = Path(safe_name).suffix.lower()
            if ext not in ALLOWED_GRAFANA_EXTENSIONS:
                raise HTTPException(
                    status_code=400,
                    detail=f"Unsupported Grafana file extension '{ext}'. Allowed: {sorted(ALLOWED_GRAFANA_EXTENSIONS)}",
                )
            content = await up.read()
            if len(content) > MAX_GRAFANA_UPLOAD_BYTES:
                raise HTTPException(
                    status_code=413,
                    detail=f"File '{safe_name}' exceeds maximum upload size ({MAX_GRAFANA_UPLOAD_BYTES // (1024 * 1024)} MiB).",
                )
            dest = gdir / safe_name
            dest.write_bytes(content)
            saved_paths.append(str(dest))

        by_test = manager.stage_grafana_files(thread_id, bucket_key, saved_paths)
        for k, v in (snap.get("grafana_images_by_test") or {}).items():
            if v:
                existing = by_test.setdefault(k, [])
                for p in v:
                    if p not in existing:
                        existing.append(p)

        if auto_resume and (saved_paths or by_test or notes.strip()):
            manager.pop_staged_grafana(thread_id)
            all_paths: List[str] = []
            for plist in by_test.values():
                for p in plist:
                    if p not in all_paths:
                        all_paths.append(p)
            try:
                manager.resume_run(
                    thread_id,
                    {
                        "grafana_image_paths": all_paths,
                        "grafana_images_by_test": by_test,
                        "grafana_notes": notes.strip(),
                        "grafana_complete": True,
                    },
                )
            except RuntimeError as exc:
                raise HTTPException(status_code=409, detail=str(exc))

        return {"thread_id": thread_id, "saved_paths": saved_paths, "grafana_images_by_test": by_test, "resumed": auto_resume}

    @app.get("/api/runs/{thread_id}/grafana/{filename}")
    def get_grafana_image(thread_id: str, filename: str) -> FileResponse:
        """Serve an uploaded local Grafana image thumbnail safely from the run's grafana directory."""
        try:
            gdir = manager.get_grafana_dir(thread_id).resolve()
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc))
        target = (gdir / Path(filename).name).resolve()
        if not target.is_relative_to(gdir) or not target.is_file():
            raise HTTPException(status_code=404, detail="Grafana image not found.")
        return FileResponse(path=target)

    @app.post("/api/runs/{thread_id}/build_failure_report")
    def build_failure_report(thread_id: str) -> Dict[str, Any]:
        try:
            snap = manager.build_failure_report(thread_id)
            return {"thread_id": thread_id, "preview_path": snap.get("preview_path"), "glfm_violations": snap.get("glfm_violations")}
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc))
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))
        except RuntimeError as exc:
            raise HTTPException(status_code=409, detail=str(exc))

    @app.post("/api/runs/{thread_id}/publish_gitlab")
    def publish_to_gitlab(thread_id: str, req: PublishGitLabRequest) -> Dict[str, Any]:
        if not req.confirm_publish:
            raise HTTPException(status_code=400, detail="Explicit confirm_publish=true is required before posting to GitLab.")
        try:
            snap = manager.get_run_snapshot(thread_id)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc))

        project_id = req.project_id or snap.get("project_id")
        issue_iid = req.issue_iid or snap.get("issue_iid")
        body = (req.body_override or snap.get("final_report_md") or "").strip()
        if not project_id or not issue_iid:
            raise HTTPException(status_code=400, detail="project_id and issue_iid are required to publish to GitLab.")
        if not body:
            raise HTTPException(status_code=400, detail="Final report body is empty.")

        client = GitLabClient()
        # Upload any local relative grafana/<filename> image links before posting to GitLab
        gdir = manager.get_grafana_dir(thread_id)
        known_local = {
            Path(str(p)).name: Path(str(p)).resolve()
            for p in (snap.get("grafana_image_paths") or [])
            if str(p).strip()
        }
        local_refs = sorted(set(__import__("re").findall(r"\(grafana/([^)\s]+)\)", body)))
        for fname in local_refs:
            safe_name = Path(fname).name
            candidate = (gdir / safe_name).resolve()
            fpath = candidate if candidate.is_file() else known_local.get(safe_name)
            if fpath and fpath.is_file():
                up = client.upload_file(project_id, fpath)
                uploaded_url = str(up.get("url") or "").strip()
                if not uploaded_url and up.get("markdown"):
                    m_url = __import__("re").search(r"\(([^)]+)\)", str(up["markdown"]))
                    if m_url:
                        uploaded_url = m_url.group(1).strip()
                if uploaded_url:
                    body = body.replace(f"(grafana/{fname})", f"({uploaded_url})")

        body = sanitize_glfm(body)
        violations = validate_glfm(body)
        if violations:
            raise HTTPException(status_code=422, detail=f"GLFM validation failed: {violations}")

        note = client.post_issue_note(project_id, issue_iid, body)
        return {"published": True, "note_id": note.get("id")}

    return app


app = create_app()
