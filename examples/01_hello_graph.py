"""
گام ۱: اولین گراف ساده در LangGraph (Hello Graph)
هدف: آشنایی عملی با سه مفهوم پایه‌ای State، Node و Edge بدون نیاز به کلید API یا اتصال خارجی.
"""

from pathlib import Path
from typing import TypedDict
from langgraph.graph import StateGraph, START, END


# ۱. تعریف وضعیت مشترک گراف (State)
# این دیکشنری داده‌هایی را نگه می‌دارد که بین گره‌ها (Nodes) رد و بدل می‌شوند.
class StressTestState(TypedDict):
    service_name: str
    vus: int
    p95_ms: float
    sla_passed: bool
    report: str


# ۲. تعریف گره‌ها (Nodes)
# هر گره یک تابع پایتون ساده است که State فعلی را می‌گیرد
# و فقط فیلدهایی را که تغییر داده یا تولید کرده برمی‌گرداند.
def run_mock_k6_node(state: StressTestState) -> dict:
    """شبیه‌سازی اجرای یک تست سبک k6 و تولید عدد نمونه p95."""
    print(f"▶ در حال اجرای تست روی سرویس '{state['service_name']}' با {state['vus']} کاربر...")

    # مقدار نمونه برای آشنایی با جریان داده در گراف
    simulated_p95 = 1800.0
    return {"p95_ms": simulated_p95}


def evaluate_sla_node(state: StressTestState) -> dict:
    """بررسی انطباق خروجی با خط قرمز SLA سازمانی (p95 < 3000ms)."""
    passed = state["p95_ms"] < 3000.0
    status_text = "تایید شده (Pass)" if passed else "رد شده (Fail)"
    report = (
        f"سرویس: {state['service_name']} | "
        f"کاربران همزمان: {state['vus']} | "
        f"p95: {state['p95_ms']}ms | "
        f"وضعیت SLA: {status_text}"
    )
    return {
        "sla_passed": passed,
        "report": report,
    }


def build_hello_graph():
    """ساخت و کامپایل گراف خطی ساده."""
    # ۳. ساخت گراف بر پایه اسکیمای State
    builder = StateGraph(StressTestState)

    # ثبت گره‌ها در گراف
    builder.add_node("run_mock_k6", run_mock_k6_node)
    builder.add_node("evaluate_sla", evaluate_sla_node)

    # ۴. اتصال گره‌ها با یال‌ها (Edges)
    builder.add_edge(START, "run_mock_k6")
    builder.add_edge("run_mock_k6", "evaluate_sla")
    builder.add_edge("evaluate_sla", END)

    # کامپایل گراف برای آماده شدن جهت اجرا
    return builder.compile()


if __name__ == "__main__":
    app = build_hello_graph()

    # ورودی اولیه گراف
    initial_state: StressTestState = {
        "service_name": "speechRecognition",
        "vus": 5,
        "p95_ms": 0.0,
        "sla_passed": False,
        "report": "",
    }

    # اجرای گراف
    final_state = app.invoke(initial_state)

    mermaid_code = app.get_graph().draw_mermaid()
    md_path = Path(__file__).with_suffix(".md")
    md_content = (
        "# نمودار گراف `Hello Graph`\n\n"
        f"**نتیجه آخرین اجرا:** `{final_state['report']}`\n\n"
        "```mermaid\n"
        f"{mermaid_code}"
        "```\n"
    )
    md_path.write_text(md_content, encoding="utf-8")

    print("\n--- خروجی نهایی State ---")
    print(final_state["report"])
    print(f"\nنمودار Mermaid در فایل زیر ذخیره شد:\n{md_path}")

