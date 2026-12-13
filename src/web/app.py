"""FastAPI MVP web backend managing LangGraph runs, Single-Test Mutex, interrupts, and Grafana uploads."""

from __future__ import annotations

import shutil
import sqlite3
import threading
import traceback
import uuid
from pathlib import Path
from typing import Any, Dict, List, Optional

from fastapi import FastAPI, File, Form, HTTPException, UploadFile
from fastapi.responses import HTMLResponse
from langgraph.checkpoint.sqlite import SqliteSaver
from langgraph.types import Command
from pydantic import BaseModel, Field

from src.graph.workflow import PROJECT_ROOT, append_run_log, build_stress_test_graph, resolve_run_root
from src.llm import load_llm_config
from src.tools.gitlab_client import GitLabClient
from src.tools.glfm_reporter import validate_glfm
from src.tools.vm_runner import VMConfig, mask_sensitive_text, run_ssh_command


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


class RunManager:
    """Thread-safe manager wrapping SqliteSaver, compiled LangGraph, and a Single-Test Mutex."""

    def __init__(
        self,
        db_path: Path = DEFAULT_DB_PATH,
        graph_factory: Any = None,
    ) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(str(self.db_path), check_same_thread=False)
        self._checkpointer = SqliteSaver(self._conn)
        self._app = graph_factory(self._checkpointer) if graph_factory else build_stress_test_graph(checkpointer=self._checkpointer)
        self._exec_lock = threading.Lock()
        self._state_lock = threading.Lock()
        self._active_thread_id: Optional[str] = None
        self._active_node: Dict[str, str] = {}
        self._worker_errors: Dict[str, str] = {}
        self._staged_grafana: Dict[str, Dict[str, List[str]]] = {}
        self._pending_initial: Dict[str, Dict[str, Any]] = {}

    @property
    def active_thread_id(self) -> Optional[str]:
        with self._state_lock:
            return self._active_thread_id

    def list_thread_ids(self) -> List[str]:
        cur = self._conn.cursor()
        db_ids: List[str] = []
        try:
            rows = cur.execute(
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
        return {
            "thread_id": thread_id,
            "run_id": vals.get("run_id", thread_id),
            "issue_iid": vals.get("issue_iid", 0),
            "project_id": vals.get("project_id", ""),
            "service_name": vals.get("service_name", ""),
            "architecture_flavor": vals.get("architecture_flavor", ""),
            "execution_mode": vals.get("execution_mode", "vm"),
            "skip_grafana": bool(vals.get("skip_grafana", False)),
            "active_workers": vals.get("active_workers"),
            "infra_notes": vals.get("infra_notes", ""),
            "status": vals.get("status", "RUNNING"),
            "vm_status": vals.get("vm_status", ""),
            "vm_reason": vals.get("vm_reason", ""),
            "current_phase": self._infer_phase_label(vals, next_nodes, active_node=active_node),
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
            "grafana_notes": vals.get("grafana_notes", ""),
            "grafana_resource_brief": vals.get("grafana_resource_brief", ""),
            "grafana_image_paths": vals.get("grafana_image_paths") or [],
            "grafana_images_by_test": vals.get("grafana_images_by_test") or {},
            "grafana_image_links_by_test": vals.get("grafana_image_links_by_test") or {},
            "final_report_md": vals.get("final_report_md", ""),
            "preview_path": vals.get("preview_path", ""),
            "glfm_violations": vals.get("glfm_violations") or [],
        }

    def list_runs_summary(self) -> List[Dict[str, Any]]:
        summaries: List[Dict[str, Any]] = []
        for tid in self.list_thread_ids():
            try:
                s = self.get_run_snapshot(tid)
                summaries.append(
                    {
                        "thread_id": tid,
                        "service_name": s["service_name"],
                        "execution_mode": s["execution_mode"],
                        "status": s["status"],
                        "current_phase": s["current_phase"],
                        "active_node": s["active_node"],
                        "has_interrupt": bool(s["interrupts"]),
                        "is_working": s["is_working"],
                        "history_count": len(s["history"]),
                    }
                )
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
        if not self._exec_lock.acquire(blocking=False):
            active = self.active_thread_id
            raise RuntimeError(f"Another stress test run ('{active}') is currently active (Single-Test Mutex).")

        with self._state_lock:
            self._active_thread_id = thread_id
            self._worker_errors.pop(thread_id, None)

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
                tb = mask_sensitive_text(traceback.format_exc())
                if run_root is not None:
                    append_run_log(run_root, "worker_error", f"{exc}\n{tb}")
                with self._state_lock:
                    self._worker_errors[thread_id] = mask_sensitive_text(str(exc))
            finally:
                with self._state_lock:
                    self._active_thread_id = None
                    self._active_node.pop(thread_id, None)
                    self._pending_initial.pop(thread_id, None)
                self._exec_lock.release()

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
        if not self._exec_lock.acquire(blocking=False):
            raise RuntimeError(f"Another stress test run ('{self.active_thread_id}') is currently active.")
        try:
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
            self._exec_lock.release()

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


def create_app(db_path: Path = DEFAULT_DB_PATH, graph_factory: Any = None) -> FastAPI:
    """Create the MVP FastAPI application."""
    manager = RunManager(db_path=db_path, graph_factory=graph_factory)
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
            dest = gdir / safe_name
            content = await up.read()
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

        violations = validate_glfm(body)
        if violations:
            raise HTTPException(status_code=422, detail=f"GLFM validation failed: {violations}")

        client = GitLabClient()
        note = client.post_issue_note(project_id, issue_iid, body)
        return {"published": True, "note_id": note.get("id")}

    return app


app = create_app()
