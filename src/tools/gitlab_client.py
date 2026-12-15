"""Lightweight GitLab REST API v4 client for intranet GitLab instances."""

from __future__ import annotations

import mimetypes
import os
import urllib.parse
from pathlib import Path
from typing import Any, Dict, List, Optional, Union

import requests
from dotenv import load_dotenv
from requests.adapters import HTTPAdapter
from tenacity import retry, retry_if_exception_type, stop_after_attempt, wait_exponential_jitter
from urllib3.util.retry import Retry


class GitLabAPIError(RuntimeError):
    """Raised when the GitLab REST API returns an unexpected HTTP error."""

    def __init__(self, status_code: int, message: str, url: str = "") -> None:
        self.status_code = status_code
        self.url = url
        super().__init__(f"GitLab API HTTP {status_code}: {message}")


_TRANSIENT_HTTP_ERRORS = (requests.Timeout, requests.ConnectionError)


def _raise_for_gitlab_status(resp: requests.Response) -> None:
    if resp.status_code == 401:
        raise PermissionError("GitLab authentication failed: invalid or expired GITLAB_TOKEN.")
    if resp.status_code >= 400:
        snippet = (resp.text or "")[:300].strip()
        raise GitLabAPIError(resp.status_code, snippet or resp.reason or "Unknown error", str(resp.url))


class GitLabClient:
    """Client for reading GitLab issues/notes and drafting/publishing GLFM comments."""

    def __init__(
        self,
        base_url: Optional[str] = None,
        private_token: Optional[str] = None,
        verify_ssl: Optional[bool] = None,
        timeout: int = 30,
    ) -> None:
        load_dotenv()
        self.base_url = (base_url or os.getenv("GITLAB_URL", "")).strip().rstrip("/")
        self.private_token = (private_token or os.getenv("GITLAB_TOKEN", "")).strip()
        if verify_ssl is None:
            raw_verify = os.getenv("GITLAB_VERIFY_SSL", "true").strip().lower()
            self.verify_ssl = raw_verify not in {"0", "false", "no", "off"}
        else:
            self.verify_ssl = verify_ssl
        self.timeout = timeout

        if not self.base_url:
            raise ValueError("GITLAB_URL is required (set it in .env or pass base_url).")
        if not self.private_token:
            raise ValueError("GITLAB_TOKEN is required (set it in .env or pass private_token).")

        self.session = requests.Session()
        # Bypass local proxies/VPN for intranet GitLab servers
        self.session.trust_env = False
        self.session.verify = self.verify_ssl
        retry_cfg = Retry(
            total=3,
            backoff_factor=0.5,
            status_forcelist=(429, 500, 502, 503, 504),
            allowed_methods=frozenset({"GET", "HEAD", "OPTIONS", "PUT"}),
            raise_on_status=False,
        )
        adapter = HTTPAdapter(max_retries=retry_cfg)
        self.session.mount("http://", adapter)
        self.session.mount("https://", adapter)
        self.session.headers.update(
            {
                "PRIVATE-TOKEN": self.private_token,
                "Accept": "application/json",
            }
        )

    @staticmethod
    def encode_project_id(project_id: Union[str, int]) -> str:
        """URL-encode a numeric project ID or full namespace path (e.g., group/proj)."""
        return urllib.parse.quote(str(project_id).strip(), safe="")

    def _url(self, path: str) -> str:
        return f"{self.base_url}/api/v4{path}"

    def test_connection(self) -> Dict[str, Any]:
        """Verify GitLab authentication via GET /api/v4/user."""
        resp = self.session.get(self._url("/user"), timeout=self.timeout)
        _raise_for_gitlab_status(resp)
        return resp.json()

    def get_issue(self, project_id: Union[str, int], issue_iid: Union[str, int]) -> Dict[str, Any]:
        """Fetch details of a specific issue."""
        encoded = self.encode_project_id(project_id)
        resp = self.session.get(
            self._url(f"/projects/{encoded}/issues/{issue_iid}"),
            timeout=self.timeout,
        )
        _raise_for_gitlab_status(resp)
        return resp.json()

    def get_issue_notes(
        self,
        project_id: Union[str, int],
        issue_iid: Union[str, int],
        include_system: bool = False,
    ) -> List[Dict[str, Any]]:
        """Fetch all notes/comments on an issue using pagination (100 per page, ascending)."""
        encoded = self.encode_project_id(project_id)
        url = self._url(f"/projects/{encoded}/issues/{issue_iid}/notes")

        notes: List[Dict[str, Any]] = []
        page = 1
        while True:
            resp = self.session.get(
                url,
                params={"per_page": 100, "sort": "asc", "page": page},
                timeout=self.timeout,
            )
            _raise_for_gitlab_status(resp)
            batch = resp.json()
            if not batch:
                break
            notes.extend(batch)
            next_page = resp.headers.get("X-Next-Page", "").strip()
            if next_page.isdigit():
                page = int(next_page)
            elif len(batch) < 100:
                break
            else:
                page += 1

        if not include_system:
            notes = [n for n in notes if not n.get("system", False)]
        return notes

    def post_issue_note(
        self,
        project_id: Union[str, int],
        issue_iid: Union[str, int],
        body: str,
    ) -> Dict[str, Any]:
        """Create a new comment/note on an issue (no blind POST retry to avoid duplicate notes)."""
        encoded = self.encode_project_id(project_id)
        resp = self.session.post(
            self._url(f"/projects/{encoded}/issues/{issue_iid}/notes"),
            json={"body": body},
            timeout=self.timeout,
        )
        _raise_for_gitlab_status(resp)
        return resp.json()

    def update_issue_note(
        self,
        project_id: Union[str, int],
        issue_iid: Union[str, int],
        note_id: Union[str, int],
        body: str,
    ) -> Dict[str, Any]:
        """Edit an existing comment/note on an issue."""
        encoded = self.encode_project_id(project_id)
        resp = self.session.put(
            self._url(f"/projects/{encoded}/issues/{issue_iid}/notes/{note_id}"),
            json={"body": body},
            timeout=self.timeout,
        )
        _raise_for_gitlab_status(resp)
        return resp.json()

    @retry(
        retry=retry_if_exception_type(_TRANSIENT_HTTP_ERRORS),
        stop=stop_after_attempt(3),
        wait=wait_exponential_jitter(initial=0.5, max=3.0),
        reraise=True,
    )
    def upload_file(
        self,
        project_id: Union[str, int],
        file_path: Path,
    ) -> Dict[str, Any]:
        """Upload an image/attachment to a GitLab project for embedding in issue comments."""
        encoded = self.encode_project_id(project_id)
        mime, _ = mimetypes.guess_type(file_path.name)
        with file_path.open("rb") as f:
            resp = self.session.post(
                self._url(f"/projects/{encoded}/uploads"),
                files={"file": (file_path.name, f, mime or "application/octet-stream")},
                timeout=max(self.timeout, 60),
            )
        _raise_for_gitlab_status(resp)
        return resp.json()

    @retry(
        retry=retry_if_exception_type(_TRANSIENT_HTTP_ERRORS),
        stop=stop_after_attempt(3),
        wait=wait_exponential_jitter(initial=0.5, max=3.0),
        reraise=True,
    )
    def render_markdown(
        self,
        text: str,
        project: Optional[str] = None,
        gfm: bool = True,
    ) -> Dict[str, Any]:
        """Preview rendered GitLab Flavored Markdown (GLFM) via POST /api/v4/markdown."""
        payload: Dict[str, Any] = {"text": text, "gfm": gfm}
        if project:
            payload["project"] = project
        resp = self.session.post(
            self._url("/markdown"),
            json=payload,
            timeout=self.timeout,
        )
        _raise_for_gitlab_status(resp)
        return resp.json()

