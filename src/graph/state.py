"""Shared state schema for the 8-stage adaptive LangGraph stress testing machine."""

from __future__ import annotations

import operator
from typing import Annotated, Any, Dict, List, Literal, Optional, TypedDict


class StressTestState(TypedDict, total=False):
    """State passed across Phase 0 through Phase 7 nodes in LangGraph."""

    # Run identity & GitLab context
    run_id: str
    issue_iid: int
    project_id: str
    service_name: str
    architecture_flavor: str

    # Inputs & SLA config (Farashenasa defaults, configurable per product)
    curl_command: str
    target_rpm: float
    phase5_gate_rpm: float
    sla_p95_ms: float
    breakpoint_p95_ms: float
    max_error_rate: float
    max_latency_slope_ratio: float
    execution_mode: Literal["vm", "local"]
    remote_media_dir: str
    local_media_dir: str
    local_media_files: List[str]
    ramping_stages: List[Dict[str, Any]]
    cool_down_sec: float
    max_phase4_attempts: int
    interactive_approval: bool
    verify_gitlab_markdown: bool
    skip_grafana: bool
    active_workers: Optional[int]
    infra_notes: str
    extra_context: str
    request_timeout_sec: int
    parse_extra_context_with_llm: bool

    # Discovered contract (Phase 0)
    target_url: str
    target_host: str
    target_port: int
    http_method: str
    headers: Dict[str, str]
    form_fields: Dict[str, str]
    file_fields: Dict[str, str]
    json_body: str
    expected_status: str
    success_checks: List[Dict[str, Any]]
    needs_host_resolve: bool
    resolve_ip: str
    data_dir: str
    file_specs: List[Dict[str, Any]]

    # VM Connectivity Subgraph
    vm_status: Literal["CONNECTED", "VM_NETWORK_ISOLATED", "BLOCKED", "BUSY", "SKIPPED"]
    vm_reason: str
    allow_local_fallback: bool

    # Accumulated test execution history (Reducer appends each phase result)
    history: Annotated[List[Dict[str, Any]], operator.add]

    # Phase 3 metrics & decisions
    smoke_p95_ms: float
    smoke_error_rate: float
    smoke_path: Literal["A", "B"]
    stepped_result: Dict[str, Any]
    candidate_rpm: float
    max_observed_rpm: float
    ramping_completed_all: bool
    confirm_5_5_passed: bool

    # Phase 4 sustained confirmation
    phase4_attempts: int
    sustained_passed: bool
    sustained_summary: Dict[str, Any]

    # Phase 5 conditional natural traffic simulation
    phase5_executed: bool

    # Reporting config & baseline comparison
    previous_note_url: str
    previous_rpm: float
    upload_grafana_to_gitlab: bool

    # Phase 6 monitoring & Grafana validation
    grafana_window: str
    grafana_notes: str
    grafana_resource_brief: str
    grafana_image_paths: List[str]
    grafana_images_by_test: Dict[str, List[str]]
    grafana_image_links: List[List[str]]
    grafana_image_links_by_test: Dict[str, List[List[str]]]
    grafana_complete: bool

    # Phase 7 output
    final_report_md: str
    preview_path: str
    glfm_violations: List[str]

    # Overall status
    status: Literal["RUNNING", "BLOCKED", "FAILED", "COMPLETED"]
    error_message: str

