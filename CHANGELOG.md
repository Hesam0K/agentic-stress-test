# تاریخچه تغییرات (`Changelog`)

تمامی تغییرات مهم پلتفرم اتوماسیون تست فشار مبتنی بر `k6` و `LangGraph` در این فایل مستند شده‌اند.

---

## [0.7.0] - 2026-12-16

### افزوده‌شده (`Added`)
* **ارتقای رابط و تجربه کاربری پنل وب (`src/web/static/index.html`):**
  * افزودن باکس تاشوی **«راهنمای فاز کنونی، اقدامات و هدف این مرحله»** (`#phaseGuideDetails` و `renderPhaseGuide`) در بالای جزئیات اجرا برای نمایش شفاف وضعیت گره، اقدامات و معیار عبور هر فاز.
  * افزودن مودال‌های **تمام‌صفحه (`Fullscreen`)** برای «کنسول لاگ اجرا (`debug.log`)» (با بروزرسانی زنده) و «پیش‌نویس گزارش نهایی (`GLFM`)» (همراه با تغییر تب پیش‌نمایش/کد خام و بستن با کلید `Esc`).
  * افزودن آیکون SVG درون‌خطی (`favicon`) برای حذف خطای `404` کنسول مرورگر.
* **قابلیت راستی‌آزمایی بصری و تست‌های رگرسیون جدید (`Playwright` + `tests/test_resilience_and_error_flows.py`):**
  * نصب `playwright` و `pytest-playwright` در محیط مجازی به‌همراه مهارت‌های `playwright-best-practices` و `playwright-cli` برای پایش تصویری پنل بدون خطای کنسول.
  * افزودن ۴ تست واحد/یکپارچه جدید برای پوشش اصلاح `</details>` در `GLFMValidator`، پیام وضعیت گرافانا پیش از فاز ۶، تشخیص اشباع CPU بدون توصیه کاذب RAM، پاکسازی کاراکترهای جدول در گزارش جامع، و آپلود خودکار تصاویر محلی `grafana/` هنگام انتشار در گیت‌لب (جمعاً **۳۹ تست** موفق).
* **مستندسازی راه‌اندازی دستی و نقشه بهینه‌سازی آینده (`docs/WEB_PANEL_GUIDE.md` و `docs/07_IMPLEMENTATION_PLAN.md`):**
  * افزودن دستورالعمل کامل روشن و خاموش کردن دستی سرور وب در حالت‌های پیش‌زمینه (`Ctrl + C`) و پس‌زمینه (`nohup` / `pgrep` / `pkill`) در `docs/WEB_PANEL_GUIDE.md`.
  * ثبت بند بررسی «کاهش مصرف توکن با انتقال قواعد قطعی از LLM به کد پایتون» در بک‌لاگ مراحل بعد (`docs/07_IMPLEMENTATION_PLAN.md`).

### بهبودیافته (`Changed`)
* **رفع باگ‌های استپر، متادیتا، گرافانا و جدول تاریخچه در پنل (`src/web/static/index.html` و `src/web/app.py`):**
  * سبز شدن خودکار گام **«فاز ۰: کشف»** در `renderStepper` پس از عبور از فاز صفر و شفاف‌سازی عنوان فاز ۲ به «فاز ۲: ۵ کاربر×۵ تکرار».
  * بازطراحی نوار متادیتا و توضیحات بالای صفحه (`#d_meta` و `#d_vm_info`) به چیپ‌های ساختاریافته و باکس مجزای یادداشت زیرساخت، به‌همراه تغییر نام دکمه «کپی لاگ برای ایجنت» به «کپی لاگ».
  * حذف پیام نادرست «داده‌های گرافانا دریافت و ثبت شد.» پیش از ورود به فاز ۶ با اتصال وضعیت و فاز جاری به `build_grafana_panel_summary`.
  * حذف بک‌تیک و `|` از عناوین تاریخچه و اعمال `dir="ltr"` روی مقادیر عددی و بازه‌های زمانی جهت جلوگیری از برهم‌ریختگی BiDi.
* **رفع خطاهای انتشار و اعتبارسنجی گزارش نهایی (`src/tools/glfm_validator.py`، `src/tools/glfm_reporter.py`، `src/graph/workflow.py` و `src/web/app.py`):**
  * افزودن `_ensure_hr_after_top_details` در `GLFMValidator.sanitize` و اجرای `sanitize_glfm` روی خروجی `get_run_snapshot` و `publish_to_gitlab` برای رفع قطعی خطای `Top-level </details> must be followed by '---'`.
  * درج لینک نسبی `grafana/<filename>` در `phase7_report_node` هنگام نبود لینک گیت‌لب، رندر آن در پیش‌نمایش پنل (`resolveLocalImgUrl`) و آپلود خودکار فایل‌ها به `/uploads/...` در `publish_to_gitlab`.
  * اصلاح تشخیص اشباع CPU در جدول کانتینرها و حذف توصیه اصلاحی کاذب حافظه هنگام وجود عبارات منفی («بدون افت ناگهانی» / «بدون نشتی رم»).

---

## [0.6.0] - 2026-12-15

### افزوده‌شده (`Added`)
* **مهارت داخلی و موتور تحلیل چندمحصولی تله‌متری سرور (`.agents/skills/server-telemetry-rca/SKILL.md` و `src/graph/grafana_provider.py`):**
  * تدوین مهارت تخصصی `server-telemetry-rca` با تفکیک شفاف **اصول ثابت سلامت زیرساخت** (`CPU < 80%`، `Swap = 0%`، تشخیص افت ناگهانی `Process Memory >= 15%` و ریستارت ورکر، `Load 1m > CPU Cores` و تقارن توازن بار) از **آستانه‌های قابل تنظیم هر محصول** (`sla_p95_ms`، `max_error_rate`، `breakpoint_p95_ms`، `target_rpm`، `max_latency_slope_ratio`).
  * پیاده‌سازی کلاس ثابت `ServerHealthInvariants` و تابع قطعی `analyze_telemetry_series(...)` منطبق با قرارداد سری‌زمانی گام `15s` تیم مانیتورینگ (`monitoring/monitoring_develop#1663`).
  * پیاده‌سازی تحلیل ساختاریافته تصاویر گرافانا (`GrafanaVisionAnalysis` و `GrafanaContainerStat`) با `with_structured_output` و بازگشت خودکار به پاسخ متنی همراه با Retry (`tenacity`).
* **پروفایل‌ها و تنظیمات چندمحصولی در پنل وب و استخراج هوشمند (`src/web/static/index.html` و `src/web/app.py`):**
  * افزودن `max_error_rate` (پیش‌فرض فراشناسا `0.01`) و `max_latency_slope_ratio` (پیش‌فرض `0.25`) در `StressTestState`، `StartRunRequest`، گزارش‌ساز `GLFM` و متغیر `ABORT_ERR_RATE` در `templates/k6_parametric_template.js`.
  * افزودن ۳ پروفایل آماده معیار پذیرش محصول در کشوی اختیاری پنل (پیش‌فرض فراشناسا `3s / 1% / 200 RPM`، سرویس سریع `Core 1s / 0.5% / 300 RPM` و سرویس فوق‌حساس `0.5s / 0.1% / 300 RPM`) به‌همراه استخراج خودکار از زبان طبیعی در `context_parser.py`.
* **معماری ماژولار، قفل پلاگ‌پذیر و استریم رویداد (`SSE`):**
  * تفکیک ماژول‌های جدید `src/graph/context_parser.py`، `src/graph/grafana_provider.py`، `src/tools/glfm_validator.py` و `src/web/locks.py` (رابط `ExecutionLock` و `InMemoryExecutionLock` آماده برای جایگزینی با `Redis` در فاز بعدی) با حفظ کامل Re-exportهای قبلی.
  * افزودن اندپوینت استریم لحظه‌ای وضعیت اجرا (`GET /api/runs/{thread_id}/events` با `StreamingResponse`).
* **گسترش شبکه تست‌های پایداری و یکپارچه (`tests/test_resilience_and_error_flows.py` و `tests/test_k6_real_integration.py`):**
  * افزودن ۱۴ تست جدید برای پوشش خطاها و `abortOnFail` در فازهای `5×5`/`10×10`/فاز ۵، استثنای غیرمنتظره گره‌ها، لغو دستی، تزریق شل، اعتبارسنجی آپلود و پایداری SQLite، تحلیل سری‌زمانی `#1663`، و ۱ تست یکپارچه واقعی `k6` (جمعاً **۳۵ تست** موفق).

### بهبودیافته (`Changed`)
* **مقاوم‌سازی جریان خطا در ماشین حالت `LangGraph` (`src/graph/workflow.py` و `src/graph/vm_subgraph.py`):**
  * پوشش تمامی گره‌ها با محافظ `_guarded_node` (با حفظ عبور `GraphInterrupt` و کلاس `UserCancelledError`)، بررسی خطا و `abortOnFail` در گره‌های `phase3_confirm_5_5`، `phase3_confirm_10_10` و `phase5_natural` با هدایت مستقیم به `phase6_grafana`، و بررسی وجود واقعی فایل‌های `file_specs` روی دیسک در `_has_valid_local_media`.
* **امنیت، همزمانی و تاب‌آوری ابزارها (`src/tools/vm_runner.py`، `src/tools/gitlab_client.py` و `src/web/app.py`):**
  * افزودن `sanitize_identifier` و `format_remote_dir_for_shell` برای جلوگیری از تزریق شل در مسیرهای ریموت، بافرینگ `4096` بایتی در `_stream_command_output` به‌جای خواندن تک‌بایتی، و Retry محدود در SSH/SCP.
  * افزودن `HTTPAdapter` + `Retry` در `GitLabClient` برای درخواست‌های امن، استثنای ساخت‌یافته `GitLabAPIError`، فعال‌سازی `SQLite WAL` + `_db_lock`، ذخیره وضعیت `FAILED` در چک‌پوینت هنگام کرش ترد، کش لیست اجراها (`_summary_cache`) و محدودسازی پسوند و حجم (`15 MiB`) در آپلود گرافانا.
  * پارامتریک‌سازی چک مدت‌زمان پاسخ متناسب با `TIMEOUT` و قابلیت کنترل مکث لایسنس در `templates/k6_parametric_template.js`.

---

## [0.5.0] - 2026-12-14

### افزوده‌شده (`Added`)
* **بازطراحی کامل تجربه کاربری و رابط پنل وب (`src/web/static/index.html` و `src/web/app.py`):**
  * جداسازی شفاف ورودی‌های **ضروری** (فقط ۳ فیلد: نام سرویس، کارت انتخاب محیط اجرا `VM / Local` و دستور `cURL` همراه با تشخیص زنده اندپوینت و فیلد فایل) از تنظیمات **اختیاری**.
  * افزودن دو مسیر هوشمند برای تنظیمات اختیاری: (۱) **کادر متنی آزاد بزرگ برای درک مستقیم `LLM`** همراه با چیپ‌های درج سریع، و (۲) **دستیار پرسش‌وپاسخ ۵ مرحله‌ای (`GET /api/config/qa_schema`)** با گزینه‌های پیشنهادی آماده و امکان تایپ آزاد در هر سوال.
  * پیاده‌سازی اندپوینت استنباط تنظیمات (`POST /api/config/interpret`) و توسعه `ExtraContextExtraction` در `src/graph/workflow.py` برای استخراج ۱۹ پارامتر اختیاری (بستر، `SLA`، نقطه شکست، ورکرها، تایید دستی، مسیر مدیا، شماره ایشو/پروژه و نرخ قبلی).
  * افزودن نوار ۴ کارته سنجه‌های کلیدی (`KPI`)، بنر زنده پیشرفت در زمان اجرای گره‌های پس‌زمینه (`#workingBanner`)، سرو امن بندانگشتی تصاویر گرافانا (`GET /api/runs/{tid}/grafana/{filename}`), و نمایش ساختاریافته تحلیل گرافانا (`build_grafana_panel_summary`) شامل خلاصه مدیریتی، جدول ۵ ستونه کانتینرها و توصیه‌های اصلاحی.
  * پیاده‌سازی رندرر کامل و ایمن `GLFM` (`renderGlfmHtml`) در پنل وب برای نمایش صحیح جداول، بخش‌های تاشوی `<details>`، بلوک‌های کد، نقل‌قول‌های `[!WARNING]`، هایلایت‌های تفاضلی و تصاویر در پیش‌نمایش گزارش و بخش گرافانا.
* **الزامات جدید گزارش‌سازی نسخه ۲ (`src/tools/glfm_reporter.py` و `.agents/rules/glfm-commenting-rules.md`):**
  * افزودن تابع `_parse_grafana_resources` برای استخراج خلاصه ۲ خطی گرافانا و تبدیل بولت‌های کانتینرها به جدول ۵ ستونه تاشو.
  * افزودن `_derive_evidence_based_remediations` و `_build_persian_warning_text` برای حذف پیام‌های کلیشه‌ای متناقض با تحلیل `Vision` و حذف کپی متن انگلیسی خطا در بلوک `> [!WARNING]`.
  * افزودن تست‌های رگرسیون جدید در `tests/test_platform.py` (جمعاً **۲۰ تست** موفق) برای پوشش Q&A، بندانگشتی گرافانا، قوانین `v2` (ممنوعیت `<details>` تودرتو و جدول رهاشده) و توصیه‌های غیرمتناقض.

### بهبودیافته (`Changed`)
* **ساختار یک‌سطحی و تاشو بودن جداول در گزارش‌های `GLFM` (`src/tools/glfm_reporter.py`):**
  * حذف کامل بخش‌های تاشوی تودرتو (`Flat Only`) در هر سه قالب `Single`، `Master` و `Aborted`.
  * تجمیع آمار `k6` در یک جدول واحد منسجم (بدون تکرار واژه «مقدار»)، همراه با جدول زمان‌بندی خطاها و خروجی کنسول درون یک بخش `<details>` واحد.
  * ارتقای چیدمان نمودارهای ۳ کانتینر به بالا به شبکه دوتایی `{width=300}` و سخت‌گیری `GLFMValidator.validate()` روی عدم رهاشدن جداول تفصیلی در بدنه اصلی.
* **پایدارسازی تماس‌های `LLM / Vision` و لاگ زنده فاز ۶ (`src/llm/factory.py` و `src/graph/workflow.py`):**
  * محدودسازی `max_retries = 1` و `timeout = 45` (قابل تنظیم با `LLM_MAX_RETRIES` و `LLM_TIMEOUT`) برای جلوگیری از قفل‌شدن چنددقیقه‌ای هنگام خطای `504` شبکه، به‌همراه جلوگیری از فراخوانی غیرضروری `LLM` در فاز `۰` هنگام خالی بودن `extra_context` و افزودن لاگ‌های مرحله‌ای حین آپلود و تحلیل `Vision` در فاز ۶.

---

## [0.4.0] - 2026-12-14

### افزوده‌شده (`Added`)
* **دانشنامه کامل مهندسی کارایی (`docs/07_COMPLETE_PERFORMANCE_AGENT_PLAYBOOK.md`):**
  * تدوین مرجع جامع استانداردهای اسکریپت‌نویسی `k6` (انتخاب فایل رندم، `expected_response:true`، تایم‌استمپ شروع و پایان، آستانه‌های `abortOnFail`)، درخت تصمیم کامل فاز `۰` تا `۷` و ارجاع به اسکریپت‌های مرجع واقعی (`AGENTS.md`).
* **همبستگی ریشه‌ای خطاها و تحلیل زمان خرابی (`k6` + `Phase 6` + `Phase 7`):**
  * افزودن زمان دقیق (`Time`) و نام فایل انتخاب‌شده (`File`) در لاگ `[CHECK FAILED]` اسکریپت `templates/k6_parametric_template.js` و استخراج ساختاریافته تایم‌لاین خطا (`extract_failure_timeline`) در `src/tools/k6_analyzer.py` و `src/tools/vm_runner.py`.
  * استخراج سنجه‌های اختصاصی درخواست‌های موفق `http_req_duration{expected_response:true}` (`expected_avg_ms`, `expected_med_ms`, `expected_p90_ms`, `expected_p95_ms`, ...) در `K6SummaryMetrics` و نمایش تفکیکی آن‌ها در جدول و نتیجه‌گیری گزارش توقف (`src/tools/glfm_reporter.py`).
  * افزودن فیلد `grafana_window` در `StressTestState` (`src/graph/state.py`) و محاسبه خودکار بازه زمانی `۱` دقیقه قبل از اولین خطا/تست تا `۱` دقیقه بعد از پایان آزمون جهت هدایت دقیق کاربر و تحلیل `Vision` در `phase6_grafana_node` (`src/graph/workflow.py`).
  * افزودن راهنمای پرامپت ساختاریافته برای مدل `Vision` جهت کشف عدم تقارن Load Balancer بین کانتینرها و همبستگی سقوط ناگهانی حافظه (`OOMKill`/ری‌استارت ورکر) با تایم‌لاین خطای `HTTP 5xx`.
* **پوشش تست رگرسیون (`tests/test_platform.py`):**
  * گسترش تست‌ها به **۱۸ تست** خودکار شامل پوشش `extract_failure_timeline`، متریک‌های `expected_response:true`، هدایت مسیر توقف زودهنگام روی بار (`BLOCKED`) به `phase6_grafana` و اطمینان از عدم توقف تحلیل `Vision` هنگام خطای آپلود گیت‌لب (`test_gitlab_upload_failure_does_not_suppress_vision_analysis`).

### بهبودیافته (`Changed`)
* **مسیریابی هوشمند توقف زودهنگام به فاز گرافانا (`src/graph/workflow.py`):**
  * هدایت تمام شکست‌های رخ‌داده پس از شروع ارسال بار (`phase1_sanity`، `phase2_light`، `phase3_smoke` و `phase3_ramping`) به `phase6_grafana` (در صورت فعال بودن گرافانا و وجود تاریخچه اجرا) پیش از تولید گزارش نهایی `phase7_report`، به‌جای توقف مستقیم پیش از بررسی منابع.
  * جداسازی خطای آپلود تصاویر گیت‌لب (`upload_warning`) از `grafana_notes` در `phase6_grafana_node` تا خطای شبکه یا احراز هویت گیت‌لب مانع اجرای تحلیل `Vision` نشود و پیام خطای آپلود در گزارش نهایی نشت نکند.
  * حذف انتساب اشتباه اسکرین‌شات‌های `general` به جدول‌های `precheck_runs` (فازهای ۱ و ۲) در `phase7_report_node` برای جلوگیری از تکرار تصاویر در گزارش نهایی.
* **بهبود زمان تاخیر آستانه حفاظتی (`templates/k6_parametric_template.js`):**
  * افزایش پیش‌فرض `DELAY_ABORT_ERR` به `60s` و `DELAY_ABORT_P95` به `2m` در `templates/k6_parametric_template.js` و چاپ خلاصه تنظیمات و گاردها در خروجی ابتدای تست.
* **رفع باگ انتخاب فایل گرافانا در پنل وب (`src/web/static/index.html`):**
  * رفع پاک‌شدن فایل‌های انتخاب‌شده (`Choose Files`) در اثر رفرش ۲ثانیه‌ای فرم `Interrupt` با افزودن کلید تشخیص تغییر `lastInterruptKey`.
  * نمایش بازه زمانی پیشنهادی گرافانا، خلاصه خطاهای رخ‌داده، لیست فایل‌های انتخاب‌شده (`updateGrafanaFileList`) و وضعیت لحظه‌ای آپلود در فرم فاز ۶ پنل وب.

---

## [0.3.0] - 2026-12-13

### افزوده‌شده (`Added`)
* **پنل کنترل وب MVP (`src/web/` و `docs/WEB_PANEL_GUIDE.md`):**
  * پیاده‌سازی سرور `FastAPI` (`src/web/app.py`) و رابط کاربری راست‌چین تک‌صفحه‌ای (`src/web/static/index.html`) با اجرای پس‌زمینه روی `SqliteSaver`، قفل تک‌تست (`Single-Test Mutex`) و راهنمای استفاده در `docs/WEB_PANEL_GUIDE.md`.
  * افزودن اندپوینت چک سلامت پیش‌اجرا به صورت مرحله‌به‌مرحله (`/api/preflight?step=...` برای `k6` محلی، `SSH` ماشین تستر، گیت‌لب و `LLM/Vision`) همراه با نوار پیشرفت زنده در پنل.
  * افزودن پیش‌تنظیم‌ها (`Presets`)، نشانگرهای فیلد ضروری/اختیاری، بخش تاشوی تنظیمات پیشرفته و فیلد آزاد «اطلاعات و نکات تکمیلی» با استخراج هوشمند (`extract_extra_context` برای تعداد ورکرها، `skip_grafana`، حالت اجرا، تایم‌اوت و نرخ/SLA هدف).
  * اولویت‌بندی خودکار لیست اجراها (`is_working` -> `has_interrupt` -> `RUNNING` -> سایر وضعیت‌ها)، پایش زنده گره فعال گراف (`active_node` با `stream_mode=["tasks", "updates"]`)، دکمه ادامه از گره متوقف‌شده، و تولید گزارش خطا برای اجراهای `BLOCKED` (`/api/runs/{tid}/build_failure_report`).
  * پشتیبانی کامل از آپلود مرحله‌ای نمودارهای گرافانا (`/api/runs/{tid}/grafana`) به تفکیک هر تست و ادامه خودکار گراف.
* **حالت اجرای لوکال، عدم نیاز به گرافانا و پخش زنده لاگ‌ها (`src/graph/` و `src/tools/`):**
  * افزودن حالت اجرای محلی (`execution_mode="local"`) در کنار ماشین مجازی ریموت (`check_local_connectivity` و دریافت تعاملی مسیر مدیا در `local_media_dir`) و گزینه `skip_grafana` جهت عبور از فاز ۶ هنگام نبود گرافانا.
  * پیاده‌سازی پخش زنده خط‌به‌خط خروجی `k6` (`_stream_command_output`) و ثبت لحظه‌ای رویدادهای فاز `۰` و گره‌های گراف در پوشه ایزوله هر اجرا (`runs/issue_<iid>/<run_id>/debug.log`).
  * افزودن فیلد `failed_http_codes` به `K6RunResult` جهت تشخیص دقیق کدهای خطای HTTP (`4xx`/`5xx`) بدون آلوده کردن خروجی تمیز ترمینال گزارش‌ها.
* **قالب‌های سه‌گانه گزارش و اعتبارسنج قطعی `GLFMValidator` (`src/tools/glfm_reporter.py`):**
  * طراحی سه سازنده قطعی قالب گزارش: گزارش تست منفرد (`build_single_test_report`)، گزارش جامع چندفازی با بخش تاشوی تودرتو (`build_master_suite_report`) و گزارش توقف/انسداد (`build_aborted_blocked_report`).
  * پیاده‌سازی کلاس `GLFMValidator` (`sanitize`، `validate` و `verify_rendered_html`) برای اعمال خودکار تراز راست‌چین جدول‌ها (`<div dir="rtl">` و `| ---: |`)، تگ‌های `<details dir="rtl">` با `<div dir="ltr">` برای کدبلاک‌ها، Calloutهای دو بلوکی، هایلایت بدون بک‌تیک/بولد، لینک `[**این کامنت**](URL#note_id)`، اعداد انگلیسی در لیست‌های ترتیبی، سانسور IP خصوصی/توکن/مسیر محلی، و اعتبارسنجی HTML برگشتی از `/api/v4/markdown`.

### بهبودیافته (`Changed`)
* بازنویسی `extract_clean_k6_console` در `src/tools/k6_analyzer.py` جهت حذف خطوط پیشرفت لحظه‌ای `k6` (`[ % ] ... iters` و `running (...)`)، بنرهای SSH و لوگوی متنی، و نگه داشتن تایم‌استمپ شروع تست به همراه خلاصه نهایی.
* شفاف‌سازی نام فاز ۲ به «۵ کاربر × ۵ تکرار» در رابط وب و گزارش‌ها برای رفع ابهام با تست ۵ دقیقه‌ای.
* اصلاح متد `build_failure_report` در `src/web/app.py` تا مقدار `skip_grafana` را به‌اشتباه تغییر ندهد و علت توقف پیش از فاز ۶ را دقیق ثبت کند.
* گسترش مجموعه تست‌ها در `tests/test_platform.py` به **۱۵ تست** خودکار برای پوشش کامل پنل وب، حالت لوکال، پخش زنده لاگ، پاک‌سازی کنسول و قالب‌های سه‌گانه GLFM.

---

## [0.2.0] - 2026-12-12

### افزوده‌شده (`Added`)
* **مغز ارکستراسیون ۸ مرحله‌ای (`src/graph/` و `src/cli.py`):**
  * پیاده‌سازی ماشین حالت تطبیقی `StateGraph` از فاز `۰` (کشف قرارداد و بررسی سلامت) تا فاز `۷` (گزارش نهایی)، همراه با ذخیره‌سازی وضعیت در `SqliteSaver` (`runs/checkpoints.db`) جهت توقف‌های انسانی (`HITL`) و ادامه امن پس از قطعی.
  * افزودن زیرگراف بررسی اتصال ماشین تستر (`vm_subgraph.py`) با تشخیص خودکار وضعیت‌های `CONNECTED`، `VM_NETWORK_ISOLATED`، `BLOCKED` و `BUSY`.
  * افزودن قانون هوشمند توقف تکرارهای غیرضروری در فاز `۴` (`_is_chronic_sla_latency_breach`) هنگام نقض مکرر آستانه زمان پاسخگویی (`p95 > 3s`) با نرخ خطای زیر ۱٪.
* **موتور اجرای ریموت، آنالایزر و کشف قرارداد (`src/tools/`):**
  * ساخت ابزار پارس و کشف خودکار قرارداد پاسخ (`curl_discovery.py`) با پشتیبانی از تکرار سه‌مرحله‌ای در خطاهای موقت و استنتاج خودکار قوانین `SUCCESS_CHECKS_JSON`.
  * پیاده‌سازی رانر توزیع‌شده (`vm_runner.py`) شامل ثبت زمان شروع و پایان هر تست، همگام‌سازی فایل‌های چندرسانه‌ای در پوشه ایزوله، انتقال فشرده (`gzip`) فایل‌های `CSV` و سانسور خودکار داده‌های محرمانه در لاگ‌ها.
  * پیاده‌سازی آنالایزر `JSON` و `CSV` (`k6_analyzer.py`) برای برش زمانی تست پله‌ای (`ramping-vus`)، تحلیل پایداری شیب `p95` در تست ۱۰ دقیقه‌ای، و پاک‌سازی/بازتولید خروجی تمیز ترمینال (`extract_clean_k6_console`).
* **کلاینت گیت‌لب، تحلیل `Vision` و گزارش‌ساز قطعی (`GLFM`):**
  * پیاده‌سازی `GitLabClient` (`gitlab_client.py`) برای خواندن و ثبت یادداشت‌ها، آپلود تصاویر نمودارها (`upload_file`) و اعتبارسنجی رندر سمت سرور (`/api/v4/markdown`).
  * پیاده‌سازی گزارش‌ساز قطعی (`glfm_reporter.py`) با بخش‌بندی مجزا به ازای تک‌تک آزمون‌ها (زمان شروع/پایان، جدول کامل `SLA`، خروجی تمیز ترمینال و نمودارهای گرافانا در بخش‌های تاشو) و `۴` محور الزامی در بخش نتیجه‌گیری نهایی.
  * افزودن لایه انتزاعی `LLM` (`src/llm/factory.py`) با پشتیبانی از مدل‌های `Gemini` (شامل تحلیل `Vision` اسکرین‌شات‌های گرافانا در فاز `۶`) و ارائه‌دهندگان سازگار با OpenAI/Anthropic.
* **قوانین مهندسی، مهارت‌ها و تست‌های خودکار:**
  * تعریف قواعد مهندسی و گزارش‌دهی در `.agents/rules/` و `.agents/skills/` و اسکریپت بررسی اتصال گیت‌لب (`scripts/test_gitlab_connection.py`).
  * پیاده‌سازی مجموعه `۸` تست واحد و یکپارچه `Dry-Run` (`tests/test_platform.py`) برای پوشش کشف قرارداد، آنالایزر، گزارش‌ساز `GLFM` و مسیرهای کامل گراف.
  * افزودن گزارش وضعیت پیشرفت پروژه در `reports/GITLAB_PROGRESS_UPDATE.md`.

### بهبودیافته (`Changed`)
* ارتقای کامل قالب پارامتریک `templates/k6_parametric_template.js` برای پشتیبانی از `۵` سناریوی اجرایی (`per_vu_iterations`، `ramping`، `constant_vus`، `arrival_rate`، `ramping_arrival_rate`)، انتخاب رندم/وزنی فایل‌های چندرسانه‌ای و آستانه‌های `abortOnFail`.
* اصلاح باگ خالی‌ماندن ستون‌های `min`، `med`، `p90` و `max` برای متریک‌های `sending` و `waiting` در `k6_analyzer.py` و `glfm_reporter.py`.
* اصلاح مدیریت سرآیند `Expect:` و پرچم `--noproxy '*'` در اجرای `curl` کشف قرارداد برای جلوگیری از خطاهای `502` گیت‌وی و پراکسی.
* پاکسازی کامل تنظیمات و پیش‌فرض‌های حساس/سازمانی از کدها و الگوها و انتقال آن‌ها به متغیرهای محیطی (`.env` و `.env.example` شامل `TARGET_RESOLVE_IP`).
* به‌روزرسانی `README.md` و مستندات `docs/` مطابق با ساختار نهایی پوشه‌ها و جریان اجرایی جدید.

---

## [0.1.0] - 2026-12-09

### افزوده‌شده (`Added`)
* بنیان‌گذاری مخزن، ساختار مستندات طراحی معماری (`docs/01` تا `docs/07`) و راهنمای عامل (`AGENTS.md`).
* افزودن قالب اولیه `templates/k6_parametric_template.js`، اسکریپت‌های مرجع (`templates/reference_scripts/`) و رانر ریموت (`templates/run_remote_test.sh`).
* پیاده‌سازی مثال آموزشی اولیه `examples/01_hello_graph.py` و گزارش طراحی `reports/AGENTIC_STRESS_TEST_PROGRESS_REPORT.md`.
* اضافه شدن فایل `README.md` عمومی پروژه با فلوچارت معماری و دستورالعمل راه‌اندازی سریع.
