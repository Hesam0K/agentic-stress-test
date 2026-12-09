# نمودار گراف `Hello Graph`

**نتیجه آخرین اجرا:** `سرویس: speechRecognition | کاربران همزمان: 5 | p95: 1800.0ms | وضعیت SLA: تایید شده (Pass)`

```mermaid
---
config:
  flowchart:
    curve: linear
---
graph TD;
	__start__([<p>__start__</p>]):::first
	run_mock_k6(run_mock_k6)
	evaluate_sla(evaluate_sla)
	__end__([<p>__end__</p>]):::last
	__start__ --> run_mock_k6;
	run_mock_k6 --> evaluate_sla;
	evaluate_sla --> __end__;
	classDef default fill:#f2f0ff,line-height:1.2
	classDef first fill-opacity:0
	classDef last fill:#bfb6fc
```
