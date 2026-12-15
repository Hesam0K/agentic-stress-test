"""Dedicated LangGraph subgraph for checking VM or local runner connectivity and prerequisites."""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

from dotenv import load_dotenv
from langgraph.graph import END, START, StateGraph
from langgraph.types import interrupt

from src.graph.state import StressTestState
from src.tools.vm_runner import VMConnectivityResult, check_local_connectivity, check_vm_connectivity


ConnectivityProbeFn = Callable[[str, str, int, str], VMConnectivityResult]


def _has_valid_local_media(state: StressTestState) -> bool:
    """Return True if local execution has at least one existing, readable media file on disk."""
    data_dir = str(state.get("data_dir") or "").strip()
    specs = state.get("file_specs") or []
    if specs:
        all_specs_exist = True
        saw_any = False
        for pkg in specs:
            if not isinstance(pkg, dict):
                continue
            for field_name, meta in pkg.items():
                if field_name == "_weight" or not isinstance(meta, dict):
                    continue
                raw_path = str(meta.get("path") or "").strip()
                if not raw_path:
                    all_specs_exist = False
                    continue
                p = Path(raw_path)
                if not p.is_absolute() and data_dir:
                    p = Path(data_dir) / raw_path
                saw_any = True
                if not p.is_file():
                    all_specs_exist = False
        if saw_any and all_specs_exist:
            return True

    local_dir = str(state.get("local_media_dir") or "").strip()
    if local_dir and Path(local_dir).is_dir():
        if any(p.is_file() and not p.name.startswith(".") for p in Path(local_dir).iterdir()):
            return True
    local_files = state.get("local_media_files") or []
    if local_files and any(Path(str(p_str)).is_file() for p_str in local_files):
        return True
    for raw_val in (state.get("file_fields") or {}).values():
        if raw_val and Path(str(raw_val)).is_file():
            return True
    return False


def build_vm_connectivity_subgraph(
    probe_fn: Optional[ConnectivityProbeFn] = None,
    local_probe_fn: Optional[ConnectivityProbeFn] = None,
):
    """Build compiled subgraph verifying k6, mutex, reachability, and local media prerequisites."""
    load_dotenv()
    vm_probe = probe_fn or (
        lambda url, host, port, resolve_ip: check_vm_connectivity(
            target_url=url,
            target_host=host,
            target_port=port,
            resolve_ip=resolve_ip,
        )
    )
    local_probe = local_probe_fn or (
        lambda url, host, port, resolve_ip: check_local_connectivity(
            target_url=url,
            target_host=host,
            target_port=port,
            resolve_ip=resolve_ip,
        )
    )

    def probe_runner_node(state: StressTestState) -> Dict[str, Any]:
        mode = state.get("execution_mode", "vm")
        resolve_ip = state.get("resolve_ip") or os.getenv("TARGET_RESOLVE_IP", "").strip()
        active_probe = local_probe if mode == "local" else vm_probe

        res = active_probe(
            state["target_url"],
            state["target_host"],
            int(state.get("target_port", 80)),
            resolve_ip,
        )
        updates: Dict[str, Any] = {
            "vm_status": res.status,
            "vm_reason": res.reason,
            "needs_host_resolve": res.needs_host_resolve,
        }
        if res.resolve_ip and not state.get("resolve_ip"):
            updates["resolve_ip"] = res.resolve_ip
        if res.status == "BLOCKED":
            updates["status"] = "BLOCKED"
            updates["error_message"] = res.reason
        return updates

    def handle_isolation_node(state: StressTestState) -> Dict[str, Any]:
        mode = state.get("execution_mode", "vm")
        if mode == "local":
            decision = interrupt(
                {
                    "action": "provide_local_context",
                    "phase": "local_connectivity",
                    "vm_status": state.get("vm_status"),
                    "reason": state.get("vm_reason"),
                    "question": "Local machine cannot reach target host. Verify VPN/proxy or provide resolve_ip and retry.",
                }
            )
            if isinstance(decision, dict):
                if decision.get("approved") is False:
                    return {
                        "status": "BLOCKED",
                        "error_message": "Aborted by user due to local network isolation.",
                    }
                updates: Dict[str, Any] = {"execution_mode": "local"}
                if decision.get("resolve_ip"):
                    updates["resolve_ip"] = str(decision["resolve_ip"]).strip()
                if decision.get("local_media_dir"):
                    updates["local_media_dir"] = str(decision["local_media_dir"]).strip()
                if decision.get("local_media_files"):
                    updates["local_media_files"] = list(decision["local_media_files"])
                return updates
            return {
                "status": "BLOCKED",
                "error_message": "Aborted because local machine network is isolated.",
            }

        decision = interrupt(
            {
                "phase": "vm_connectivity",
                "vm_status": state.get("vm_status"),
                "reason": state.get("vm_reason"),
                "question": "VM cannot reach target host directly. Approve local fallback execution?",
            }
        )
        approved = bool(decision.get("allow_local_fallback")) if isinstance(decision, dict) else bool(decision)
        if approved:
            updates = {
                "allow_local_fallback": True,
                "execution_mode": "local",
            }
            if isinstance(decision, dict):
                if decision.get("resolve_ip"):
                    updates["resolve_ip"] = str(decision["resolve_ip"]).strip()
                if decision.get("local_media_dir"):
                    updates["local_media_dir"] = str(decision["local_media_dir"]).strip()
                if decision.get("local_media_files"):
                    updates["local_media_files"] = list(decision["local_media_files"])
            return updates
        return {
            "allow_local_fallback": False,
            "status": "BLOCKED",
            "error_message": "Aborted because VM network is isolated and local fallback was declined.",
        }

    def check_local_media_node(state: StressTestState) -> Dict[str, Any]:
        if state.get("execution_mode", "vm") != "local":
            return {}
        if not state.get("file_fields") or _has_valid_local_media(state):
            return {}

        provided = interrupt(
            {
                "action": "provide_local_context",
                "phase": "local_media_required",
                "file_fields": list((state.get("file_fields") or {}).keys()),
                "question": "Local execution requires accessible test media files. Provide local_media_dir or local_media_files.",
            }
        )
        if isinstance(provided, dict):
            if provided.get("approved") is False:
                return {"status": "BLOCKED", "error_message": "Cancelled because local media files were not provided."}
            updates: Dict[str, Any] = {}
            if provided.get("local_media_dir"):
                updates["local_media_dir"] = str(provided["local_media_dir"]).strip()
            if provided.get("local_media_files"):
                updates["local_media_files"] = list(provided["local_media_files"])
            if provided.get("resolve_ip"):
                updates["resolve_ip"] = str(provided["resolve_ip"]).strip()
            if updates and _has_valid_local_media({**state, **updates}):
                return updates
        return {
            "status": "BLOCKED",
            "error_message": "No accessible local media files or directory found for local k6 execution.",
        }

    def route_after_probe(state: StressTestState) -> str:
        st = state.get("vm_status", "BLOCKED")
        if st in {"CONNECTED", "SKIPPED"}:
            return "local_media" if state.get("execution_mode", "vm") == "local" else "done"
        if st == "VM_NETWORK_ISOLATED":
            return "isolated"
        return "blocked"

    def route_after_isolation(state: StressTestState) -> str:
        if state.get("status") == "BLOCKED":
            return "blocked"
        # Re-probe when switching to local fallback or retrying local isolation with updated settings
        return "retry_probe"

    builder = StateGraph(StressTestState)
    builder.add_node("probe_vm", probe_runner_node)
    builder.add_node("handle_isolation", handle_isolation_node)
    builder.add_node("check_local_media", check_local_media_node)

    builder.add_edge(START, "probe_vm")
    builder.add_conditional_edges(
        "probe_vm",
        route_after_probe,
        {
            "done": END,
            "local_media": "check_local_media",
            "isolated": "handle_isolation",
            "blocked": END,
        },
    )
    builder.add_conditional_edges(
        "handle_isolation",
        route_after_isolation,
        {
            "retry_probe": "probe_vm",
            "blocked": END,
        },
    )
    builder.add_edge("check_local_media", END)

    return builder.compile()

