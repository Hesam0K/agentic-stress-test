# راهنمای عامل معماری و توسعه پلتفرم اتوماسیون تست فشار (Agentic Stress Test Platform)

این مخزن برای طراحی، پیاده‌سازی و استقرار **پلتفرم ایجنتیک خودکار تست فشار سرویس‌های هوش مصنوعی فراشناسا** ایجاد شده است.

---

## ۱. هویت و نقش شما (Agent Role)

* **نقش شما:** معمار ارشد سیستم‌های ایجنتیک و مهندس اتوماسیون کارایی (Senior Performance Automation & LangGraph Architect).
* **هدف اصلی:** تبدیل فرآیند دستی تست فشار `k6` به یک **موتور هوشمند، ماژولار و تمام‌خودکار** مبتنی بر **قالب واحد پارامتریک `k6`**، **LangGraph** و **ربات گیت‌لب** که با دریافت مشخصات یک سرویس (نام، دستور `curl`، نمونه پاسخ موفق و خطا)، کل چرخه تست، تحلیل و گزارش‌دهی را به صورت تطبیقی انجام دهد.

---

## ۲. پشته فنی و معماری هدف

* **موتور تست بار:** `k6` با اجرای پارامتریک (`__ENV`) و خروجی ماشینی `--summary-export summary.json`.
* **مغز ارکستراسیون ایجنتیک:** `Python` + `LangGraph` (ماشین حالت تطبیقی برای تصمیم‌گیری پس از هر تست).
* **لایه سرویس و صف‌بندی (برای سرور دائم‌کار):** `FastAPI` (دریافت Webhook گیت‌لب) + `Redis / Celery` (صف تک‌تست / Mutex Lock جهت جلوگیری از اجرای همزمان دو تست روی یک کلاستر).
* **اتصال به گیت‌لب:** `python-gitlab` برای خواندن ایشوها و ثبت گزارش‌های مرحله‌ای و نهایی.
* **پایش منابع و گزارش‌دهی (فازهای ۶ و ۷):** دریافت تصاویر گرافانا در انتهای تست‌ها، تحلیل و اعتبارسنجی درستی/کامل بودن داده‌ها (فاز ۶) و ترکیب با نتایج `k6` برای صدور گزارش جامع نهایی (فاز ۷)؛ همراه با آماده‌سازی هوک برای اتصال آینده به API پرومتئوس/گرافانا.

---

## ۳. قوانین مهندسی و محدودیت‌های حیاتی

1. **مرجع فقط‌خواندنی (`stress_pj`):**  
   پروژه جاری تست‌های دستی کاربر در مسیر `/home/hesamoddin.karimzade@part.local/Desktop/stress_pj` قرار دارد. در صورت نیاز به مشاهده اسکریپت‌های قدیمی (مثل `gesture` یا `signature`)، **فقط به صورت Read-Only** از آن بخوانید و هرگز فایلی در `stress_pj` تغییر ندهید.
2. **عدم اسکرپ کردن لاگ متنی ترمینال:**  
   در این پلتفرم، استخراج سنجه‌ها (`p95`، `avg`، `http_req_failed`، `iterations`، `dropped_iterations`) منحصراً از طریق خروجی JSON استاندارد `k6` (`--summary-export`) انجام می‌شود.
3. **قفل همزمانی تک‌تست (Single-Test Mutex):**  
   هیچ‌گاه دو تست فشار نباید همزمان روی یک سرور هدف اجرا شوند؛ سیستم صف باید اجرای ترتیبی را تضمین کند.
4. **رعایت خط قرمز SLA سازمانی و نرخ هدف:**  
   * نرخ خطای مجاز: `http_req_failed < 0.01` (زیر ۱٪؛ هدف صفر درصد).
   * تاخیر صدک ۹۵: `p(95) < 3.0s` (۳۰۰۰ میلی‌ثانیه).
   * نرخ هدف پیش‌فرض (شرط ورود به فاز ۵ / شبیه‌ساز ترافیک طبیعی): `200 RPM` با حفظ SLA (`p(95) < 3.0s` و خطای زیر ۱٪).
5. **سپرهای حفاظتی پیش‌فرض (`abortOnFail`):**  
   تمامی سناریوهای اکتشافی و پله‌ای باید دارای شرط توقف اضطراری برای نرخ خطای بالای ۱٪ و `p(95)` بالای آستانه اضطراری (۱۰ تا ۲۰ ثانیه متناسب با سرویس) باشند.
6. **پاسخ‌دهی راست‌چین:**  
   در پاسخ‌های فارسی چت، کل پیام را درون `<div dir="rtl" style="text-align: right;">` با یک خط خالی در ابتدا و انتها محصور کنید.
7. **قواعد انتشار و نگارش در گیت‌لب (GLFM):**  
   * پیش از ثبت یا ویرایش هر کامنت در گیت‌لب، ابتدا پیش‌نویس آن را به کاربر نمایش دهید و تا تایید صریح کاربر چیزی منتشر نکنید (مگر اینکه کاربر صراحتاً اجازه ارسال بدون تایید داده باشد).
   * برای حفظ راست‌چینی در گیت‌لب، تمام بولت‌ها و بندها با کلمه فارسی شروع شوند، لیست‌های ترتیبی با اعداد انگلیسی (`1. `, `2. `) نوشته شوند، جدول‌ها و `<details dir="rtl" align="right">` درون `<div dir="rtl" align="right">` قرار بگیرند، ارجاع به کامنت‌ها در قالب `[**این کامنت**](URL#note_id)` باشد، و `@username` بدون بک‌تیک نوشته شود (و تا دستور کاربر نباشد کسی خودکار تگ نشود).

---

## ۴. نقشه فایل‌های آنبوردینگ

پیش از شروع طراحی یا کدنویسی، اسناد زیر را مطالعه کنید:
1. [`docs/01_VISION_AND_REQUIREMENTS.md`](file:///home/hesamoddin.karimzade@part.local/Desktop/agentic-stress-test-prj/docs/01_VISION_AND_REQUIREMENTS.md) — دورنما، ورودی/خروجی‌ها و معماری ربات گیت‌لب.
2. [`docs/02_FARASHENASA_DOMAIN_KNOWLEDGE.md`](file:///home/hesamoddin.karimzade@part.local/Desktop/agentic-stress-test-prj/docs/02_FARASHENASA_DOMAIN_KNOWLEDGE.md) — دانشنامه سرویس‌های هوش، سرور ریموت و رکوردهای واقعی.
3. [`docs/03_ADAPTIVE_TEST_FLOW.md`](file:///home/hesamoddin.karimzade@part.local/Desktop/agentic-stress-test-prj/docs/03_ADAPTIVE_TEST_FLOW.md) — ماشین حالت تطبیقی ۸ مرحله‌ای (فاز ۰ تا فاز ۷: از کشف `curl` و `1×1`/`5×5`/`3-5` تا تست پله‌ای، اثبات نرخ پایدار، شرط فاز ۵، اعتبارسنجی گرافانا و گزارش نهایی).
4. [`docs/04_STEPPED_ANALYSIS_AND_SUSTAINABLE_RATE.md`](file:///home/hesamoddin.karimzade@part.local/Desktop/agentic-stress-test-prj/docs/04_STEPPED_ANALYSIS_AND_SUSTAINABLE_RATE.md) — مشخصات تحلیل پله‌ای (`ramping-vus`) با برش زمانی CSV/JSON، تعریف نقطه شکست (`p95` قابل تنظیم پیش‌فرض 30s) و الگوریتم ۲ مرحله‌ای تعیین حداکثر نرخ پایدار SLA.
5. [`docs/05_K6_SCRIPT_STANDARDS_AND_SCENARIOS.md`](file:///home/hesamoddin.karimzade@part.local/Desktop/agentic-stress-test-prj/docs/05_K6_SCRIPT_STANDARDS_AND_SCENARIOS.md) — اطلاعات سرویس آماده `speech-recognition` برای توسعه، استانداردهای کدنویسی `k6` (تایم شروع، فایل‌های رندم، `Trend` تفکیکی چند-API) و جدول سناریوهای پرتکرار.
6. [`docs/06_DISTRIBUTED_VM_ARCHITECTURE.md`](file:///home/hesamoddin.karimzade@part.local/Desktop/agentic-stress-test-prj/docs/06_DISTRIBUTED_VM_ARCHITECTURE.md) — مشخصات متغیرمحیطی VM تستر، تقسیم نقش بین سیستم مبدا/Always-On و VM، و زیرگراف بررسی اتصال VM.
7. [`docs/07_IMPLEMENTATION_PLAN.md`](file:///home/hesamoddin.karimzade@part.local/Desktop/agentic-stress-test-prj/docs/07_IMPLEMENTATION_PLAN.md) — نقشه راه گام‌به‌گام پیاده‌سازی پلتفرم به همراه تصمیمات معماری توافق‌شده.
8. [`docs/07_COMPLETE_PERFORMANCE_AGENT_PLAYBOOK.md`](file:///home/hesamoddin.karimzade@part.local/Desktop/agentic-stress-test-prj/docs/07_COMPLETE_PERFORMANCE_AGENT_PLAYBOOK.md) — **کتابچه جامع مرجع:** تمام استانداردهای اسکریپت‌نویسی `k6`، الگوهای `options`/`scenarios`، درخت تصمیم فاز ۰ تا ۷ و فهرست کامل آدرس اسکریپت‌های واقعی `stress_pj` برای مطالعه و الگوبرداری.
9. [`templates/k6_parametric_template.js`](file:///home/hesamoddin.karimzade@part.local/Desktop/agentic-stress-test-prj/templates/k6_parametric_template.js) — الگوی پیشنهادی اسکریپت پارامتریک `k6`.
10. [`templates/reference_scripts/`](file:///home/hesamoddin.karimzade@part.local/Desktop/agentic-stress-test-prj/templates/reference_scripts/) — مجموعه ۴ اسکریپت مرجع واقعی (`ramping-vus`، `constant-vus`، `constant-arrival-rate` و سناریوی چند-API `FMS + Speech`).

