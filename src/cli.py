"""CLI runner for executing or resuming the 8-stage LangGraph stress test workflow."""

from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from pathlib import Path

from langgraph.checkpoint.sqlite import SqliteSaver
from langgraph.types import Command

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from src.graph.workflow import build_stress_test_graph


def main() -> int:
    parser = argparse.ArgumentParser(description="Run or resume Agentic Stress Test LangGraph")
    parser.add_argument("--thread-id", required=True, help="Persistent thread ID for SqliteSaver")
    parser.add_argument("--config-json", help="Path to initial state JSON file")
    parser.add_argument("--resume-json", help="JSON string to resume an interrupted graph")
    parser.add_argument("--db-path", default=str(PROJECT_ROOT / "runs" / "checkpoints.db"))
    args = parser.parse_args()

    db_path = Path(args.db_path)
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db_path), check_same_thread=False)
    checkpointer = SqliteSaver(conn)
    app = build_stress_test_graph(checkpointer=checkpointer)

    config = {"configurable": {"thread_id": args.thread_id}}

    if args.resume_json:
        payload = json.loads(args.resume_json)
        result = app.invoke(Command(resume=payload), config=config)
    elif args.config_json:
        initial_state = json.loads(Path(args.config_json).read_text(encoding="utf-8"))
        result = app.invoke(initial_state, config=config)
    else:
        print("Provide either --config-json or --resume-json.", file=sys.stderr)
        return 1

    if "__interrupt__" in result:
        print("GRAPH INTERRUPTED (awaiting input):")
        print(json.dumps([i.value for i in result["__interrupt__"]], ensure_ascii=False, indent=2))
        return 2

    print("GRAPH FINISHED:")
    print(f"  Status       : {result.get('status')}")
    print(f"  VM Status    : {result.get('vm_status')} ({result.get('vm_reason', '')})")
    if result.get("error_message"):
        print(f"  Error        : {result.get('error_message')}")
    print(f"  Steps Done   : {len(result.get('history') or [])}")
    print(f"  Preview Path : {result.get('preview_path')}")
    print(f"  Violations   : {result.get('glfm_violations')}")
    return 0 if result.get("status") == "COMPLETED" else 3


if __name__ == "__main__":
    raise SystemExit(main())

