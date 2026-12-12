"""CLI script to verify intranet GitLab API connectivity via GET /api/v4/user."""

import sys
from pathlib import Path

# Allow running directly as `./.venv/bin/python scripts/test_gitlab_connection.py`
PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from src.tools.gitlab_client import GitLabClient


def main() -> int:
    try:
        client = GitLabClient()
        user = client.test_connection()
    except ValueError as exc:
        print(f"CONFIG_ERROR: {exc}")
        print("لطفاً متغیرهای GITLAB_URL و GITLAB_TOKEN را در فایل .env تنظیم کنید.")
        return 1
    except Exception as exc:
        print(f"CONNECTION_ERROR: {exc}")
        return 1

    print("GitLab connection OK!")
    print(f"  URL      : {client.base_url}")
    print(f"  User ID  : {user.get('id')}")
    print(f"  Username : {user.get('username')}")
    print(f"  Name     : {user.get('name')}")
    print(f"  State    : {user.get('state')}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

