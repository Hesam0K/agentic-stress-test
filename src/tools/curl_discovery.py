"""Deterministic cURL parser, contract discovery, and k6 inspect utilities."""

from __future__ import annotations

import json
import shlex
import subprocess
import urllib.parse
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional


@dataclass
class ParsedCurl:
    """Structured components extracted from a sample cURL command."""

    url: str
    method: str = "POST"
    host: str = ""
    port: int = 80
    scheme: str = "http"
    headers: Dict[str, str] = field(default_factory=dict)
    form_fields: Dict[str, str] = field(default_factory=dict)
    file_fields: Dict[str, str] = field(default_factory=dict)
    json_body: Optional[str] = None
    insecure: bool = False


def parse_curl(curl_cmd: str) -> ParsedCurl:
    """Parse a bash cURL command into URL, method, headers, form fields, files, and JSON body."""
    cleaned = curl_cmd.replace("\\\r\n", " ").replace("\\\n", " ").strip()
    tokens = shlex.split(cleaned)
    if tokens and tokens[0] == "curl":
        tokens = tokens[1:]

    url = ""
    method: Optional[str] = None
    headers: Dict[str, str] = {}
    form_fields: Dict[str, str] = {}
    file_fields: Dict[str, str] = {}
    data_parts: List[str] = []
    insecure = False

    i = 0
    while i < len(tokens):
        tok = tokens[i]
        if tok in {"-k", "--insecure"}:
            insecure = True
            i += 1
        elif tok in {"-L", "--location"}:
            i += 1
        elif tok in {"-X", "--request"} and i + 1 < len(tokens):
            method = tokens[i + 1].upper()
            i += 2
        elif tok == "--url" and i + 1 < len(tokens):
            url = tokens[i + 1]
            i += 2
        elif tok in {"-H", "--header"} and i + 1 < len(tokens):
            raw_h = tokens[i + 1]
            if ":" in raw_h:
                k, v = raw_h.split(":", 1)
                headers[k.strip()] = v.strip()
            i += 2
        elif tok in {"-F", "--form"} and i + 1 < len(tokens):
            raw_f = tokens[i + 1]
            if "=" in raw_f:
                fk, fv = raw_f.split("=", 1)
                fk = fk.strip()
                fv = fv.strip()
                if fv.startswith("@"):
                    file_path = fv[1:].strip().strip('"').strip("'")
                    file_fields[fk] = file_path
                else:
                    if len(fv) >= 2 and ((fv[0] == '"' and fv[-1] == '"') or (fv[0] == "'" and fv[-1] == "'")):
                        fv = fv[1:-1]
                    form_fields[fk] = fv
            i += 2
        elif tok in {"-d", "--data", "--data-raw", "--data-binary"} and i + 1 < len(tokens):
            data_parts.append(tokens[i + 1])
            i += 2
        elif tok.startswith("http://") or tok.startswith("https://"):
            url = tok
            i += 1
        else:
            i += 1

    if not url:
        raise ValueError("Could not locate target URL in cURL command.")

    parsed_url = urllib.parse.urlparse(url)
    scheme = parsed_url.scheme or "http"
    host = parsed_url.hostname or ""
    port = parsed_url.port or (443 if scheme == "https" else 80)

    # Do not pass manual Content-Type: multipart/form-data when using --form
    if form_fields or file_fields:
        headers = {
            k: v
            for k, v in headers.items()
            if not (k.lower() == "content-type" and "multipart/form-data" in v.lower())
        }

    json_body = "\n".join(data_parts) if data_parts else None
    if method is None:
        method = "POST" if (form_fields or file_fields or json_body) else "GET"

    return ParsedCurl(
        url=url,
        method=method,
        host=host,
        port=port,
        scheme=scheme,
        headers=headers,
        form_fields=form_fields,
        file_fields=file_fields,
        json_body=json_body,
        insecure=insecure,
    )


def build_curl_command(
    parsed: ParsedCurl,
    resolve_ip: Optional[str] = None,
    file_overrides: Optional[Dict[str, str]] = None,
    mask_secrets: bool = False,
) -> str:
    """Reconstruct a safe cURL command for execution or masked display."""
    parts = ["curl", "-sS", "-k"]
    if not mask_secrets:
        # Bypass local proxies and disable Expect: 100-continue which causes 502 on apiGateway
        parts.extend(["--noproxy", shlex.quote("*"), "--max-time", "45"])
        if parsed.method != "GET":
            parts.extend(["--header", shlex.quote("Expect:")])
    if resolve_ip and parsed.host:
        parts.extend(["--resolve", f"{parsed.host}:{parsed.port}:{resolve_ip}"])
    if parsed.method != "GET":
        parts.extend(["-X", parsed.method])
    parts.append(shlex.quote(parsed.url))

    for k, v in parsed.headers.items():
        val = "<REDACTED>" if (mask_secrets and k.lower() in {"x-api-key", "authorization", "private-token"}) else v
        parts.extend(["--header", shlex.quote(f"{k}: {val}")])

    for k, v in parsed.form_fields.items():
        parts.extend(["--form", shlex.quote(f"{k}={v}")])

    overrides = file_overrides or {}
    for k, fpath in parsed.file_fields.items():
        target_path = overrides.get(k, fpath)
        parts.extend(["--form", shlex.quote(f"{k}=@{target_path}")])

    if parsed.json_body:
        parts.extend(["--data", shlex.quote(parsed.json_body)])

    return " ".join(parts)


def infer_success_checks(status_code: int, body: Any) -> List[Dict[str, Any]]:
    """Infer declarative JSON success rules from a live 200/201 response body."""
    if not isinstance(body, dict):
        return []

    checks: List[Dict[str, Any]] = []
    if body.get("status") == 200:
        checks.append({"path": "status", "op": "eq", "value": 200})
    elif body.get("status") == "success":
        checks.append({"path": "status", "op": "eq", "value": "success"})

    data = body.get("data")
    if isinstance(data, dict):
        if data.get("message") == "success":
            checks.append({"path": "data.message", "op": "eq", "value": "success"})
        if "similarity" in data:
            checks.append({"path": "data.similarity", "op": "exists"})
        if isinstance(data.get("result"), dict) and "voiceCommand" in data["result"]:
            checks.append({"path": "data.result.voiceCommand", "op": "exists"})
        if isinstance(data.get("aiResponse"), dict) and "status" in data["aiResponse"]:
            checks.append({"path": "data.aiResponse.status", "op": "in", "value": [1000, "1000", 2000, "2000"]})

    return checks


def run_local_k6_inspect(script_path: Path, env_vars: Dict[str, str]) -> tuple[bool, str]:
    """Run `k6 inspect` locally to validate script syntax and init-phase files before execution."""
    cmd = ["k6", "inspect"]
    for k, v in env_vars.items():
        cmd.extend(["-e", f"{k}={v}"])
    cmd.append(str(script_path))

    proc = subprocess.run(cmd, capture_output=True, text=True, timeout=30)
    if proc.returncode == 0:
        return True, proc.stdout
    return False, (proc.stderr or proc.stdout).strip()

