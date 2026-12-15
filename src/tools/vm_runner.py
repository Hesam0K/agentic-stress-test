"""Distributed Test Runner VM connectivity subgraph and remote/local k6 execution."""

from __future__ import annotations

import gzip
import os
import re
import shlex
import shutil
import subprocess
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Callable, Dict, List, Literal, Optional

from dotenv import load_dotenv
from tenacity import retry, retry_if_exception_type, retry_if_result, stop_after_attempt, wait_exponential_jitter

from src.tools.k6_analyzer import K6SummaryMetrics, extract_clean_k6_console, extract_failure_timeline, parse_summary_json


VMStatus = Literal["CONNECTED", "VM_NETWORK_ISOLATED", "BLOCKED", "BUSY"]


@dataclass(frozen=True)
class VMConfig:
    """SSH connection details loaded strictly from environment variables."""

    host: str
    port: int
    user: str
    ssh_key: str

    @classmethod
    def from_env(cls) -> "VMConfig":
        load_dotenv()
        host = os.getenv("VM_HOST", "").strip()
        port_raw = os.getenv("VM_PORT", "22").strip()
        user = os.getenv("VM_USER", "").strip()
        ssh_key = os.path.expanduser(os.getenv("VM_SSH_KEY", "~/.ssh/id_ed25519").strip())
        if not host or not user:
            raise ValueError("VM_HOST and VM_USER must be set in .env for remote VM execution.")
        return cls(
            host=host,
            port=int(port_raw) if port_raw.isdigit() else 22,
            user=user,
            ssh_key=ssh_key,
        )


@dataclass
class VMConnectivityResult:
    """Structured result of the VM Connectivity Subgraph."""

    status: VMStatus
    needs_host_resolve: bool = False
    resolve_ip: Optional[str] = None
    k6_version: str = ""
    has_gzip: bool = False
    active_k6_count: int = 0
    free_disk_mb: int = 0
    free_mem_mb: int = 0
    http_status: Optional[int] = None
    reason: str = ""


@dataclass
class K6RunResult:
    """Structured result of a single local or remote k6 execution."""

    test_id: str
    exit_code: int
    aborted_early: bool
    summary_path: Path
    csv_path: Optional[Path]
    metrics: Optional[K6SummaryMetrics]
    console_tail: str = ""
    started_at: str = ""
    ended_at: str = ""
    failed_http_codes: List[int] = field(default_factory=list)
    failure_timeline: List[Dict[str, str]] = field(default_factory=list)
    warnings: List[str] = field(default_factory=list)


def _ssh_base_args(cfg: VMConfig) -> List[str]:
    return [
        "ssh",
        "-i",
        cfg.ssh_key,
        "-p",
        str(cfg.port),
        "-o",
        "BatchMode=yes",
        "-o",
        "ConnectTimeout=10",
        f"{cfg.user}@{cfg.host}",
    ]


def _scp_base_args(cfg: VMConfig) -> List[str]:
    return [
        "scp",
        "-C",
        "-i",
        cfg.ssh_key,
        "-P",
        str(cfg.port),
        "-o",
        "BatchMode=yes",
        "-o",
        "ConnectTimeout=10",
    ]


_UNSAFE_REMOTE_PATH_CHARS = set(";&|`$()<>\n\r'\"*?{}")


def sanitize_identifier(raw: str, default: str = "run") -> str:
    """Restrict run/test identifiers to safe filename/path characters [A-Za-z0-9_-]."""
    cleaned = "".join(ch if (ch.isalnum() or ch in {"_", "-"}) else "_" for ch in str(raw or "").strip())
    return cleaned.strip("_") or default


def format_remote_dir_for_shell(raw_dir: str) -> str:
    """Validate a remote directory path against shell injection while preserving ~/ expansion."""
    cleaned = str(raw_dir or "").strip()
    if not cleaned:
        raise ValueError("Remote directory path cannot be empty.")
    if any(ch in _UNSAFE_REMOTE_PATH_CHARS for ch in cleaned):
        raise ValueError(f"Unsafe characters detected in remote directory path: {cleaned!r}")
    if cleaned == "~":
        return "~"
    if cleaned.startswith("~/"):
        rest = cleaned[2:].lstrip("/")
        return f"~/{shlex.quote(rest)}" if rest else "~"
    return shlex.quote(cleaned)


def run_ssh_command(cfg: VMConfig, remote_cmd: str, timeout: int = 60) -> subprocess.CompletedProcess:
    """Execute a non-interactive SSH command on the Test Runner VM."""
    cmd = _ssh_base_args(cfg) + [remote_cmd]
    return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)


def _is_transient_ssh_result(proc: subprocess.CompletedProcess) -> bool:
    """Return True for SSH transport exit code 255 (connection reset/handshake drop)."""
    return proc.returncode == 255


@retry(
    retry=(retry_if_exception_type(subprocess.TimeoutExpired) | retry_if_result(_is_transient_ssh_result)),
    stop=stop_after_attempt(3),
    wait=wait_exponential_jitter(initial=0.5, max=4.0),
    reraise=True,
)
def run_ssh_command_resilient(cfg: VMConfig, remote_cmd: str, timeout: int = 20) -> subprocess.CompletedProcess:
    """Execute an idempotent/read-only SSH command with bounded retry on transport drops."""
    return run_ssh_command(cfg, remote_cmd, timeout=timeout)


@retry(
    retry=retry_if_exception_type((subprocess.TimeoutExpired, OSError)),
    stop=stop_after_attempt(2),
    wait=wait_exponential_jitter(initial=0.5, max=2.0),
    reraise=True,
)
def _run_scp_resilient(args: List[str], timeout: int = 60) -> subprocess.CompletedProcess:
    return subprocess.run(args, capture_output=True, text=True, timeout=timeout)


def mask_sensitive_text(text: str, secrets: Optional[List[str]] = None) -> str:
    """Redact sensitive values (tokens, VM IP/user, internal IPs) from logs or reports."""
    load_dotenv()
    candidates = list(secrets or [])
    for env_key in (
        "API_KEY",
        "GITLAB_TOKEN",
        "GEMINI_API_KEY",
        "LLM_API_KEY",
        "VM_HOST",
        "VM_USER",
        "TARGET_RESOLVE_IP",
    ):
        val = os.getenv(env_key, "").strip()
        if val and len(val) >= 4:
            candidates.append(val)

    masked = text
    for item in candidates:
        if item in masked:
            masked = masked.replace(item, "<REDACTED>")
    return masked


def _parse_kv_stdout(raw_stdout: str) -> Dict[str, str]:
    kv: Dict[str, str] = {}
    for line in raw_stdout.splitlines():
        if "=" in line:
            k, v = line.split("=", 1)
            kv[k.strip()] = v.strip()
    return kv


def _evaluate_http_probe(
    run_shell_fn,
    target_url: str,
    target_host: str,
    target_port: int,
    effective_resolve_ip: str,
    k6_ver: str,
    has_gzip: bool,
    free_disk: int,
    free_mem: int,
    env_label: str,
) -> VMConnectivityResult:
    """Shared HTTP/DNS/502 reachability check used for both VM and local execution modes."""

    def _probe_curl(use_resolve: bool) -> tuple[int, Optional[int], str]:
        resolve_flag = (
            f"--resolve {shlex.quote(f'{target_host}:{target_port}:{effective_resolve_ip}')}"
            if use_resolve
            else ""
        )
        cmd = (
            f"curl -sS -k --noproxy '*' -o /dev/null -w '%{{http_code}}' --connect-timeout 5 -m 15 "
            f"{resolve_flag} {shlex.quote(target_url)}"
        )
        res = run_shell_fn(cmd, 25)
        raw_out = res.stdout.strip()
        code = int(raw_out) if raw_out.isdigit() else None
        return res.returncode, code, res.stderr.strip()

    rc, http_code, err = _probe_curl(use_resolve=False)
    if rc == 0 and http_code is not None:
        if http_code == 502:
            return VMConnectivityResult(
                status="BLOCKED",
                needs_host_resolve=False,
                k6_version=k6_ver,
                has_gzip=has_gzip,
                free_disk_mb=free_disk,
                free_mem_mb=free_mem,
                http_status=502,
                reason=f"Gateway returned HTTP 502 Bad Gateway from {env_label}.",
            )
        return VMConnectivityResult(
            status="CONNECTED",
            needs_host_resolve=False,
            k6_version=k6_ver,
            has_gzip=has_gzip,
            free_disk_mb=free_disk,
            free_mem_mb=free_mem,
            http_status=http_code,
            reason=f"Direct DNS and HTTP reachability verified from {env_label}.",
        )

    if effective_resolve_ip and target_host:
        rc2, http_code2, err2 = _probe_curl(use_resolve=True)
        if rc2 == 0 and http_code2 is not None:
            if http_code2 == 502:
                return VMConnectivityResult(
                    status="BLOCKED",
                    needs_host_resolve=True,
                    resolve_ip=effective_resolve_ip,
                    k6_version=k6_ver,
                    has_gzip=has_gzip,
                    free_disk_mb=free_disk,
                    free_mem_mb=free_mem,
                    http_status=502,
                    reason=f"Gateway returned HTTP 502 Bad Gateway via --resolve on {env_label}.",
                )
            return VMConnectivityResult(
                status="CONNECTED",
                needs_host_resolve=True,
                resolve_ip=effective_resolve_ip,
                k6_version=k6_ver,
                has_gzip=has_gzip,
                free_disk_mb=free_disk,
                free_mem_mb=free_mem,
                http_status=http_code2,
                reason=f"Reachable from {env_label} via internal hosts mapping.",
            )
        err = f"{err} | resolve retry: {err2}"

    return VMConnectivityResult(
        status="VM_NETWORK_ISOLATED",
        k6_version=k6_ver,
        has_gzip=has_gzip,
        free_disk_mb=free_disk,
        free_mem_mb=free_mem,
        reason=f"{env_label} could not reach target host ({mask_sensitive_text(err)}).",
    )


def check_local_connectivity(
    target_url: str,
    target_host: str,
    target_port: int = 80,
    resolve_ip: Optional[str] = None,
) -> VMConnectivityResult:
    """Verify local k6 binary, single-test mutex, disk/RAM, and HTTP reachability from this machine."""
    load_dotenv()
    effective_resolve_ip = (
        resolve_ip.strip() if isinstance(resolve_ip, str) and resolve_ip.strip() else os.getenv("TARGET_RESOLVE_IP", "").strip()
    )
    k6_path = shutil.which("k6")
    if not k6_path:
        return VMConnectivityResult(status="BLOCKED", reason="k6 binary is not installed on local machine.")

    k6_ver_proc = subprocess.run(["k6", "version"], capture_output=True, text=True, timeout=10)
    k6_ver = (k6_ver_proc.stdout or k6_ver_proc.stderr).strip() or "k6"

    active_proc = subprocess.run(["pgrep", "-x", "k6"], capture_output=True, text=True, timeout=10)
    active_k6 = len([ln for ln in active_proc.stdout.splitlines() if ln.strip()])
    has_gzip = shutil.which("gzip") is not None
    disk_usage = shutil.disk_usage(".")
    free_disk = int(disk_usage.free // (1024 * 1024))
    mem_proc = subprocess.run(["free", "-m"], capture_output=True, text=True, timeout=10)
    free_mem = 0
    for ln in mem_proc.stdout.splitlines():
        if ln.startswith("Mem:"):
            parts = ln.split()
            if parts and parts[-1].isdigit():
                free_mem = int(parts[-1])

    if active_k6 > 0:
        return VMConnectivityResult(
            status="BUSY",
            k6_version=k6_ver,
            has_gzip=has_gzip,
            active_k6_count=active_k6,
            free_disk_mb=free_disk,
            free_mem_mb=free_mem,
            reason=f"Another local k6 process ({active_k6}) is currently running.",
        )

    return _evaluate_http_probe(
        run_shell_fn=lambda cmd, t: subprocess.run(["bash", "-c", cmd], capture_output=True, text=True, timeout=t),
        target_url=target_url,
        target_host=target_host,
        target_port=target_port,
        effective_resolve_ip=effective_resolve_ip,
        k6_ver=k6_ver,
        has_gzip=has_gzip,
        free_disk=free_disk,
        free_mem=free_mem,
        env_label="local machine",
    )


def check_vm_connectivity(
    target_url: str,
    target_host: str,
    target_port: int = 80,
    resolve_ip: Optional[str] = None,
    cfg: Optional[VMConfig] = None,
) -> VMConnectivityResult:
    """Execute the VM Connectivity & Health Subgraph checks on the remote VM."""
    load_dotenv()
    effective_resolve_ip = (
        resolve_ip.strip() if isinstance(resolve_ip, str) and resolve_ip.strip() else os.getenv("TARGET_RESOLVE_IP", "").strip()
    )
    vm_cfg = cfg or VMConfig.from_env()

    health_cmd = (
        'echo "K6=$(k6 version 2>/dev/null || echo MISSING)"; '
        'echo "GZIP=$(which gzip 2>/dev/null || echo MISSING)"; '
        'echo "ACTIVE_K6=$(pgrep -x k6 | wc -l)"; '
        'echo "DISK_MB=$(df -Pm ~ | awk \'NR==2{print $4}\')"; '
        'echo "MEM_MB=$(free -m | awk \'/^Mem:/{print $7}\')"'
    )
    try:
        proc = run_ssh_command_resilient(vm_cfg, health_cmd, timeout=20)
    except subprocess.TimeoutExpired:
        return VMConnectivityResult(
            status="BLOCKED",
            reason="SSH connection to VM timed out after bounded retries.",
        )
    if proc.returncode != 0:
        return VMConnectivityResult(
            status="BLOCKED",
            reason=f"SSH connection to VM failed: {mask_sensitive_text(proc.stderr.strip())}",
        )

    kv = _parse_kv_stdout(proc.stdout)
    k6_ver = kv.get("K6", "MISSING")
    if k6_ver == "MISSING":
        return VMConnectivityResult(status="BLOCKED", reason="k6 binary is not installed on the Test Runner VM.")

    active_k6 = int(kv.get("ACTIVE_K6", "0") or 0)
    has_gzip = kv.get("GZIP", "MISSING") != "MISSING"
    free_disk = int(kv.get("DISK_MB", "0") or 0)
    free_mem = int(kv.get("MEM_MB", "0") or 0)

    if active_k6 > 0:
        return VMConnectivityResult(
            status="BUSY",
            k6_version=k6_ver,
            has_gzip=has_gzip,
            active_k6_count=active_k6,
            free_disk_mb=free_disk,
            free_mem_mb=free_mem,
            reason=f"Another k6 process ({active_k6}) is currently running on the VM.",
        )

    return _evaluate_http_probe(
        run_shell_fn=lambda cmd, t: run_ssh_command(vm_cfg, cmd, timeout=t),
        target_url=target_url,
        target_host=target_host,
        target_port=target_port,
        effective_resolve_ip=effective_resolve_ip,
        k6_ver=k6_ver,
        has_gzip=has_gzip,
        free_disk=free_disk,
        free_mem=free_mem,
        env_label="VM",
    )


def ensure_vm_media_cache(
    service_name: str,
    remote_source_dir: Optional[str] = None,
    local_files: Optional[List[Path]] = None,
    cfg: Optional[VMConfig] = None,
) -> tuple[str, List[str]]:
    """Ensure ~/agentic_data/<service> exists on VM and return (abs_dir, file_names)."""
    vm_cfg = cfg or VMConfig.from_env()
    safe_service = sanitize_identifier(service_name, default="service")
    cache_rel = f"~/agentic_data/{safe_service}"

    setup_cmds = [f"mkdir -p {cache_rel}"]
    if remote_source_dir:
        safe_src = format_remote_dir_for_shell(remote_source_dir)
        # Symlink existing media files from remote cache directory without copying
        setup_cmds.append(
            f"for f in {safe_src}/*; do [ -f \"$f\" ] && ln -sf \"$f\" {cache_rel}/; done"
        )
    setup_cmds.append(f"cd {cache_rel} && pwd && ls -1")

    proc = run_ssh_command_resilient(vm_cfg, " && ".join(setup_cmds), timeout=30)
    if proc.returncode != 0:
        raise RuntimeError(f"Failed to prepare VM media cache: {mask_sensitive_text(proc.stderr)}")

    lines = [ln.strip() for ln in proc.stdout.splitlines() if ln.strip() and not ln.startswith("#")]
    abs_dir = next((ln for ln in lines if ln.startswith("/")), "")
    files = [ln for ln in lines if ln != abs_dir and not ln.startswith(" ")]

    if local_files:
        for lf in local_files:
            if lf.name not in files and lf.exists():
                scp_cmd = _scp_base_args(vm_cfg) + [str(lf), f"{vm_cfg.user}@{vm_cfg.host}:{cache_rel}/"]
                up = subprocess.run(scp_cmd, capture_output=True, text=True, timeout=120)
                if up.returncode == 0:
                    files.append(lf.name)

    return abs_dir, sorted(files)


_ANSI_RE = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")


def _stream_command_output(
    cmd: List[str],
    timeout_sec: int,
    log_callback: Optional[Callable[[str], None]] = None,
    progress_interval_sec: float = 5.0,
) -> tuple[int, str]:
    """Run a command with real-time stdout/stderr line streaming and secret masking."""
    proc = subprocess.Popen(
        cmd,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=False,
        bufsize=0,
    )
    chunks: List[str] = []
    last_progress_ts = 0.0

    def _emit(line: str, is_cr: bool) -> None:
        nonlocal last_progress_ts
        if not log_callback:
            return
        cleaned = _ANSI_RE.sub("", line).strip()
        if not cleaned or set(cleaned) <= {"#", "*", "-", "="}:
            return
        if is_cr:
            now = time.monotonic()
            if now - last_progress_ts < progress_interval_sec:
                return
            last_progress_ts = now
        try:
            log_callback(mask_sensitive_text(cleaned))
        except Exception:
            pass

    def _reader() -> None:
        buf = bytearray()
        assert proc.stdout is not None
        fd: Optional[int] = None
        try:
            fd = proc.stdout.fileno()
        except Exception:
            fd = None

        while True:
            data = os.read(fd, 4096) if fd is not None else proc.stdout.read(4096)
            if not data:
                break
            if isinstance(data, str):
                data = data.encode("utf-8", errors="replace")
            start = 0
            for idx, b_val in enumerate(data):
                if b_val in (10, 13):  # \n or \r
                    buf.extend(data[start:idx])
                    text = buf.decode("utf-8", errors="replace")
                    buf.clear()
                    delim = "\n" if b_val == 10 else "\r"
                    chunks.append(text + delim)
                    _emit(text, is_cr=(b_val == 13))
                    start = idx + 1
            if start < len(data):
                buf.extend(data[start:])
        if buf:
            tail = buf.decode("utf-8", errors="replace")
            chunks.append(tail)
            _emit(tail, is_cr=False)

    reader_thread = threading.Thread(target=_reader, daemon=True)
    reader_thread.start()
    try:
        rc = proc.wait(timeout=timeout_sec)
    except subprocess.TimeoutExpired:
        proc.kill()
        reader_thread.join(timeout=5)
        raise
    reader_thread.join(timeout=5)
    return rc, "".join(chunks)


def execute_k6_test(
    mode: Literal["vm", "local"],
    run_id: str,
    test_id: str,
    script_path: Path,
    env_vars: Dict[str, str],
    local_results_dir: Path,
    collect_csv: bool = False,
    timeout_sec: int = 1200,
    cfg: Optional[VMConfig] = None,
    log_callback: Optional[Callable[[str], None]] = None,
) -> K6RunResult:
    """Execute k6 locally or on the Test Runner VM, returning parsed metrics and paths."""
    safe_test_id = sanitize_identifier(test_id, default="k6_test")
    safe_run_id = sanitize_identifier(run_id, default="run")
    local_results_dir.mkdir(parents=True, exist_ok=True)
    local_summary = local_results_dir / f"{safe_test_id}_summary.json"
    local_csv = (local_results_dir / f"{safe_test_id}_metrics.csv") if collect_csv else None

    if mode == "local":
        inspect_cmd = ["k6", "inspect"]
        for k, v in env_vars.items():
            inspect_cmd.extend(["-e", f"{k}={v}"])
        inspect_cmd.append(str(script_path))
        insp = subprocess.run(inspect_cmd, capture_output=True, text=True, timeout=30)
        if insp.returncode != 0:
            raise RuntimeError(f"k6 inspect failed locally: {mask_sensitive_text(insp.stderr)}")

        run_cmd = ["k6", "run", "--summary-export", str(local_summary)]
        if local_csv is not None:
            run_cmd.extend(["--out", f"csv={local_csv}"])
        for k, v in env_vars.items():
            run_cmd.extend(["-e", f"{k}={v}"])
        run_cmd.append(str(script_path))

        started_at = datetime.now().astimezone().strftime("%Y-%m-%d %H:%M:%S")
        rc, combined_local = _stream_command_output(run_cmd, timeout_sec=timeout_sec, log_callback=log_callback)
        ended_at = datetime.now().astimezone().strftime("%Y-%m-%d %H:%M:%S")
        metrics = parse_summary_json(local_summary) if local_summary.exists() else None
        aborted = rc not in {0, 99} or "abortOnFail" in combined_local
        clean_console = extract_clean_k6_console(
            combined_local,
            summary_path=local_summary if local_summary.exists() else None,
            scenario_label=env_vars.get("SCENARIO_TYPE", test_id),
        )
        return K6RunResult(
            test_id=test_id,
            exit_code=rc,
            aborted_early=aborted,
            summary_path=local_summary,
            csv_path=local_csv if (local_csv and local_csv.exists()) else None,
            metrics=metrics,
            console_tail=mask_sensitive_text(clean_console[-6000:]),
            started_at=started_at,
            ended_at=ended_at,
            failed_http_codes=sorted({int(c) for c in re.findall(r"\[STATUS CODE\]\s+(\d+)", combined_local)}),
            failure_timeline=extract_failure_timeline(combined_local),
        )

    # Remote VM mode
    vm_cfg = cfg or VMConfig.from_env()
    remote_run_dir = f"~/agentic_runs/{safe_run_id}"
    remote_script_name = sanitize_identifier(script_path.stem, default="k6_script") + (script_path.suffix or ".js")
    remote_summary = f"{safe_test_id}_summary.json"
    remote_csv = f"{safe_test_id}_metrics.csv"

    run_ssh_command_resilient(vm_cfg, f"mkdir -p {remote_run_dir}", timeout=20)
    scp_up = _run_scp_resilient(
        _scp_base_args(vm_cfg) + [str(script_path), f"{vm_cfg.user}@{vm_cfg.host}:{remote_run_dir}/{remote_script_name}"],
        timeout=60,
    )
    if scp_up.returncode != 0:
        raise RuntimeError(f"Failed to copy k6 script to VM: {mask_sensitive_text(scp_up.stderr)}")

    env_flags = " ".join(f"-e {shlex.quote(f'{k}={v}')}" for k, v in env_vars.items())

    # 1) Validate script in remote Linux context with k6 inspect
    inspect_proc = run_ssh_command(
        vm_cfg,
        f"cd {remote_run_dir} && k6 inspect {env_flags} {shlex.quote(remote_script_name)}",
        timeout=45,
    )
    if inspect_proc.returncode != 0:
        raise RuntimeError(f"Remote k6 inspect failed: {mask_sensitive_text(inspect_proc.stderr)}")

    # 2) Execute k6 test with --summary-export (and optional --out csv)
    csv_flag = f"--out csv={shlex.quote(remote_csv)}" if collect_csv else ""
    exec_cmd = (
        f"cd {remote_run_dir} && k6 run --summary-export {shlex.quote(remote_summary)} "
        f"{csv_flag} {env_flags} {shlex.quote(remote_script_name)}"
    )
    started_at = datetime.now().astimezone().strftime("%Y-%m-%d %H:%M:%S")
    rc, combined_log = _stream_command_output(
        _ssh_base_args(vm_cfg) + [exec_cmd],
        timeout_sec=timeout_sec,
        log_callback=log_callback,
    )
    ended_at = datetime.now().astimezone().strftime("%Y-%m-%d %H:%M:%S")

    # 3) Download summary.json (bounded retry for transient SCP drops)
    scp_sum = _run_scp_resilient(
        _scp_base_args(vm_cfg) + [f"{vm_cfg.user}@{vm_cfg.host}:{remote_run_dir}/{remote_summary}", str(local_summary)],
        timeout=60,
    )
    if scp_sum.returncode != 0 and not local_summary.exists():
        raise RuntimeError(f"Failed to retrieve summary.json from VM: {mask_sensitive_text(scp_sum.stderr)}")

    # 4) Compress, download, decompress CSV, and clean up large remote CSV files
    downloaded_csv: Optional[Path] = None
    warnings: List[str] = []
    if collect_csv and local_csv is not None:
        try:
            gz_cmd = f"cd {remote_run_dir} && [ -f {shlex.quote(remote_csv)} ] && gzip -f {shlex.quote(remote_csv)}"
            gz_proc = run_ssh_command_resilient(vm_cfg, gz_cmd, timeout=120)
            if gz_proc.returncode == 0:
                local_gz = local_results_dir / f"{safe_test_id}_metrics.csv.gz"
                scp_csv = _run_scp_resilient(
                    _scp_base_args(vm_cfg)
                    + [f"{vm_cfg.user}@{vm_cfg.host}:{remote_run_dir}/{remote_csv}.gz", str(local_gz)],
                    timeout=180,
                )
                if scp_csv.returncode == 0 and local_gz.exists():
                    with gzip.open(local_gz, "rb") as f_in, local_csv.open("wb") as f_out:
                        shutil.copyfileobj(f_in, f_out)
                    local_gz.unlink(missing_ok=True)
                    downloaded_csv = local_csv
                else:
                    warnings.append(f"CSV download failed: {mask_sensitive_text(scp_csv.stderr)}")
            else:
                warnings.append("Remote CSV compression skipped or failed.")
        except Exception as exc:
            warnings.append(f"CSV retrieval error: {mask_sensitive_text(str(exc))}")
        finally:
            try:
                run_ssh_command(vm_cfg, f"rm -f {remote_run_dir}/{shlex.quote(remote_csv)}.gz", timeout=20)
            except Exception:
                pass

    metrics = parse_summary_json(local_summary) if local_summary.exists() else None
    aborted = rc not in {0, 99} or "abortOnFail" in combined_log
    clean_console = extract_clean_k6_console(
        combined_log,
        summary_path=local_summary if local_summary.exists() else None,
        scenario_label=env_vars.get("SCENARIO_TYPE", test_id),
    )

    return K6RunResult(
        test_id=test_id,
        exit_code=rc,
        aborted_early=aborted,
        summary_path=local_summary,
        csv_path=downloaded_csv,
        metrics=metrics,
        console_tail=mask_sensitive_text(clean_console[-6000:]),
        started_at=started_at,
        ended_at=ended_at,
        failed_http_codes=sorted({int(c) for c in re.findall(r"\[STATUS CODE\]\s+(\d+)", combined_log)}),
        failure_timeline=extract_failure_timeline(combined_log),
        warnings=warnings,
    )

