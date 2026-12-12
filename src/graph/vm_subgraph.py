"""Dedicated LangGraph subgraph for checking Test Runner VM connectivity and health."""

from __future__ import annotations

import os
from typing import Any, Callable, Dict, Optional

from dotenv import load_dotenv
from langgraph.graph import END, START, StateGraph
from langgraph.types import interrupt

from src.graph.state import StressTestState
from src.tools.vm_runner import VMConnectivityResult, check_vm_connectivity


ConnectivityProbeFn = Callable[[str, str, int, str], VMConnectivityResult]


def build_vm_connectivity_subgraph(probe_fn: Optional[ConnectivityProbeFn] = None):
    """Build compiled subgraph that verifies SSH, k6 mutex, DNS/curl reachability on the VM."""
    load_dotenv()
    probe = probe_fn or (
        lambda url, host, port, resolve_ip: check_vm_connectivity(
            target_url=url,
            target_host=host,
            target_port=port,
            resolve_ip=resolve_ip,
        )
    )

    def probe_vm_node(state: StressTestState) -> Dict[str, Any]:
        if state.get("execution_mode", "vm") == "local":
            return {"vm_status": "SKIPPED", "vm_reason": "Local execution mode selected."}

        res = probe(
            state["target_url"],
            state["target_host"],
            int(state.get("target_port", 80)),
            state.get("resolve_ip") or os.getenv("TARGET_RESOLVE_IP", "").strip(),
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
            return {
                "allow_local_fallback": True,
                "execution_mode": "local",
                "vm_status": "SKIPPED",
            }
        return {
            "allow_local_fallback": False,
            "status": "BLOCKED",
            "error_message": "Aborted because VM network is isolated and local fallback was declined.",
        }

    def route_after_probe(state: StressTestState) -> str:
        st = state.get("vm_status", "BLOCKED")
        if st in {"CONNECTED", "SKIPPED"}:
            return "done"
        if st == "VM_NETWORK_ISOLATED":
            return "isolated"
        return "blocked"

    builder = StateGraph(StressTestState)
    builder.add_node("probe_vm", probe_vm_node)
    builder.add_node("handle_isolation", handle_isolation_node)

    builder.add_edge(START, "probe_vm")
    builder.add_conditional_edges(
        "probe_vm",
        route_after_probe,
        {
            "done": END,
            "isolated": "handle_isolation",
            "blocked": END,
        },
    )
    builder.add_edge("handle_isolation", END)

    return builder.compile()

