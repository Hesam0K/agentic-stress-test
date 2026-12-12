---
name: gitlab-issue-reporting
description: >-
  Draft, deterministically build, validate (via GLFM rules and GitLab /api/v4/markdown),
  preview, and safely publish stress-test and performance reports on GitLab issues.
  Use when designing or executing the LangGraph reporting node and GitLab comment publishing steps.
---

# مهارت تدوین، اعتبارسنجی و انتشار گزارش در گیت‌لب (`GitLab Issue Reporting`)

این مهارت نقشه دقیق ساخت ماژول قطعی گزارش‌دهی (`Builder + GLFM Validator/Sanitizer`) در گره پایانی `LangGraph` و انتشار ایمن در گیت‌لب است.

---

## ۱. رویکرد مهندسی در `LangGraph` (دترمینستیک + تایید رندر)

به جای تکیه صرف به خروجی خام LLM برای نگارش مارک‌داون، گره گزارش‌دهی باید به شکل زیر عمل کند:
1. **تولید ساختاری با `Builders`:** ساختار ۱۰گانه گزارش (تیترها، جدول‌های `<div dir="rtl" align="right">` با `| ---: |`، بخش‌های تاشوی `<details dir="rtl" align="right">`، بلوک‌های کد `<div dir="ltr" align="left">` و بخش `## 🎯 نتیجه‌گیری نهایی`) توسط توابع پایتونی قطعی ساخته شود.
2. **ماژول اعتبارسنج و پاکساز (`GLFM Validator / Sanitizer`):**
   * حذف یا اصلاح هرگونه بک‌تیک و `**` از درون هایلایت‌های `{+...+}` و `{-...-}`.
   * حذف هرگونه بک‌تیک از اطراف `@username`.
   * اطمینان از وجود خط خالی قبل و بعد از `---` اطراف `## 🎯 نتیجه‌گیری نهایی`.
   * اطمینان از شروع واژه فارسی در بولت‌ها، پاراگراف‌ها و عناوین `<summary>` و استفاده از اعداد انگلیسی (`1. `, `2. `) در لیست‌های ترتیبی.
   * اطمینان از عرض `<= 200` (`{width=200}`) و چیدمان افقی تصاویر بدون خط خالی میانی.
   * جایگزینی ارجاعات عددی کامنت با قالب `[**این کامنت**](URL#note_id)` و حذف هرگونه `API_KEY`، `GITLAB_TOKEN` یا IP داخلی (`VM_HOST`).
3. **اعتبارسنجی رندر سمت سرور گیت‌لب:** پیش از نمایش نهایی یا ارسال، فراخوانی `GitLabClient.render_markdown(text, project=...)` (`POST /api/v4/markdown`) برای اطمینان از سالم ماندن جدول‌ها، `<details>` و هایلایت‌ها در موتور واقعی GLFM.

---

## ۲. گردش‌کار انتشار گام‌به‌گام

1. **استخراج سنجه‌ها:** جمع‌آوری `RPM`، `req/s`، `http_req_failed`، `avg/med/p90/p95/min/max`، `http_req_sending` در برابر `http_req_waiting` از `summary.json`/`metrics.csv` و داده‌های گرافانا (`CPU`، `Load`، `Cgroup/Process Memory`، `Swap`).
2. **ذخیره پیش‌نمایش محلی:** ذخیره متن نهایی در مسیر `runs/issue_<iid>/<report_name>.md` (یا `previews/issue_<iid>/<report_name>.md`).
3. **بررسی چک‌لیست ۱۱گانه GLFM:**
   1. [ ] شروع تمام بولت‌ها و پاراگراف‌ها با واژه فارسی، جدول‌ها درون `<div dir="rtl" align="right">` با `| ---: |`، و Calloutهای دو بلوکی (`> [!TYPE]\n>\n\n> ...`).
   2. [ ] عرض مدیا `<= 200` (`{width=200}`) و چیدمان افقی بدون خط خالی میانی.
   3. [ ] تگ‌های `<details dir="rtl" align="right">` و `<summary dir="rtl">` همراه با `<div dir="ltr" align="left">` برای کدها و خطوط `---` در بالا و پایین.
   4. [ ] تیتر `## 🎯 نتیجه‌گیری نهایی` در ابتدای گزارش با خط خالی قبل و بعد از `---`.
   5. [ ] یادداشت انتهایی `> یادداشت ایجنت: همکاران مربوطه تگ شوند` پس از `---`.
   6. [ ] استفاده از `{+سبز+}` برای دستاوردها و `{-قرمز-}` برای خطاها، افت‌ها و هشدارها.
   7. [ ] نبود هیچ بک‌تیک یا `**` درون `{+...+}` و `{-...-}`.
   8. [ ] نبود تگ خودکار بدون دستور کاربر و نبود بک‌تیک دور `@username`.
   9. [ ] نبود داده محرمانه (IP/توکن/کلید SSH/تسک شخصی).
   10. [ ] اعداد انگلیسی (`1. `, `2. `) در تمامی لیست‌های ترتیبی.
   11. [ ] قید هر دو واحد `RPM` و `req/s` در بخش نتیجه‌گیری نهایی برای آزمون‌های بدون خطا.
4. **تایید انسانی (`Human-in-the-Loop`):** نمایش لینک فایل پیش‌نمایش و خلاصه نتایج به کاربر و انتظار برای تایید صریح.
5. **انتشار از طریق `GitLabClient`:** استفاده از `post_issue_note` یا `update_issue_note` پس از تایید کاربر.

---

## ۳. شبه‌قالب آماده گزارش عملکرد (`Standard GLFM Template`)

````markdown
# سرویس هوش [SERVICE_NAME] ([ARCHITECTURE_FLAVOR])

پیرو آزمون‌های برنامه‌ریزی‌شده کنترل کیفیت، نتایج ارزیابی کارایی و فشار سرویس در ادامه گزارش می‌گردد:

---

## 🎯 نتیجه‌گیری نهایی

[جمع‌بندی ۲ تا ۳ خطی شامل وضعیت پایداری، نرخ گذردهی با هر دو واحد RPM و req/s، مقدار p95 و وضعیت منابع CPU/RAM]

---

<details dir="rtl" align="right">
<summary dir="rtl">مشاهده کد دستوری درخواست ارسالی برای سرویس [SERVICE_NAME]</summary>

<div dir="ltr" align="left">

```bash
[CURL_COMMAND_MASKED]
```

</div>

</details>

---

## مشخصات آزمون ([SCENARIO_SUMMARY_FA])

* **هدف آزمون:** [TEST_GOAL]
* **زمان اجرا:** [EXECUTION_TIMESTAMP]
* **اسکریپت و محیط اجرا:** `[SCRIPT_NAME]`

---

<details dir="rtl" align="right">
<summary dir="rtl">مشاهده خروجی کامل کنسول آزمون بار و سنجه‌های خام</summary>

<div dir="ltr" align="left">

```text
[K6_SUMMARY_OR_CONSOLE]
```

</div>

</details>

---

#### تحلیل تروپوت (`Throughput`)

* **حجم درخواست‌های پردازش‌شده:** [TOTAL_REQUESTS] درخواست با نرخ خطای [ERROR_RATE] انجام شد.
* **توان گذردهی سرور:** نرخ میانگین برابر با [RPM_TEXT] معادل [RPS_TEXT] ثبت گردید.
* **مقایسه با سوابق قبلی:** در [**این کامنت**]([PREV_NOTE_URL]) نرخ قبلی [PREV_RPM] ثبت شده بود که در آزمون جدید [COMPARISON_DELTA] مشاهده می‌شود.

#### بررسی زمان پاسخگویی و آستانه‌ها (`SLA`)

<div dir="rtl" align="right">

| سنجه زمانی | کمینه (`min`) | میانه (`med`) | میانگین (`avg`) | صدک ۹۰ (`p90`) | صدک ۹۵ (`p95`) | بیشینه (`max`) |
| ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| **کل زمان درخواست (`duration`)** | مقدار `[MIN]` | مقدار `[MED]` | مقدار `[AVG]` | مقدار `[P90]` | مقدار `[P95]` | مقدار `[MAX]` |
| **سهم آپلود شبکه (`sending`)** | مقدار `[S_MIN]` | مقدار `[S_MED]` | مقدار `[S_AVG]` | مقدار `[S_P90]` | مقدار `[S_P95]` | مقدار `[S_MAX]` |
| **سهم پردازش سرور (`waiting`)** | مقدار `[W_MIN]` | مقدار `[W_MED]` | مقدار `[W_AVG]` | مقدار `[W_P90]` | مقدار `[W_P95]` | مقدار `[W_MAX]` |

</div>

---

<details dir="rtl" align="right">
<summary dir="rtl">مشاهده نمودارهای مانیتورینگ گرافانا برای کانتینرها</summary>

<div align="center">

![نمودار گرافانا رپلیکا اول]([GRAFANA_URL_1]){width=200} ![نمودار گرافانا رپلیکا دوم]([GRAFANA_URL_2]){width=200}

</div>

</details>

---

#### تحلیل وضعیت منابع سرور (`CPU` و حافظه)

* **وضعیت پردازنده (`CPU` و `Load`):** [CPU_ANALYSIS]
* **وضعیت حافظه (`Memory` و `Swap`):** [MEMORY_ANALYSIS]
* **توازن بار بین رپلیکاها:** [LOAD_BALANCING_ANALYSIS]

---

> یادداشت ایجنت: همکاران مربوطه تگ شوند
````

