# استانداردهای اسکریپت‌نویسی `k6`، سناریوهای پرتکرار و سرویس آماده توسعه

این سند راهنمای عملی ایجنت `LangGraph` برای تولید خودکار اسکریپت‌های `k6` مطابق الگوی واقعی کاربر است.

---

## ۱. سرویس زنده آماده برای توسعه و تست (`Sandbox Target`)

در حال حاضر سرویس کندویی غیررمزنگاری‌شده **`speech-recognition`** از روی سیستم لوکال بدون نیاز به VPN/VM فعال و پاسخگو است و برای توسعه و تست گره‌های `LangGraph` مناسب‌ترین گزینه است:

* **نام سرویس:** `speech-recognition` (کندویی غیررمزنگاری‌شده — تک‌ویدئویی)
* **آدرس اندپوینت:** `https://speech-recognition.test.local.farashenasa.partcorp.ir/SpeechRecognition`
* **تنظیمات اتصال:** نیازمند `insecureSkipTLSVerify: true` در `k6` (یا `-k` در `curl`)، بدون نیاز به `x-api-key`.
* **فایل‌های نمونه:**
  * تک‌فایلی: `/home/hesamoddin.karimzade@part.local/Desktop/stress_pj/data/MyVideo.mp4`
  * چندفایلی: `/home/hesamoddin.karimzade@part.local/Desktop/stress_pj/data/random_speaking_videos/`

### دستور `curl` مرجع:
```bash
curl -k --location 'https://speech-recognition.test.local.farashenasa.partcorp.ir/SpeechRecognition' \
--form 'video=@"/home/hesamoddin.karimzade@part.local/Desktop/stress_pj/data/MyVideo.mp4"' \
--form 'text="از طرفی دانش بشر درباره رویا و خواب دیدن بسیار ناچیز است."'
```

### نمونه پاسخ موفق (`HTTP 200`):
```json
{
  "status": 200,
  "data": {
    "result": {
      "voiceCommand": 31,
      "voiceActivity": 5.53
    }
  },
  "meta": {
    "request_id": "06470030-27cb-490e-aefe-84d485ccf302",
    "date": "2026-12-09T16:19:04.547084+03:30"
  }
}
```

---

## ۲. ساختار اجباری اسکریپت‌های `k6` (الگوی استاندارد مخزن)

تمامی اسکریپت‌های تولیدشده توسط `LangGraph` باید از الگوهای زیر تبعیت کنند:

### الف) ثبت زمان شروع تست در لاگ ترمینال
تعریف تابع `printTestStartTime()` و فراخوانی آن در `setup()` برای ثبت زمان شروع به فرمت `fa-IR`:
```javascript
export function printTestStartTime() {
    console.log(`────────────────────────────────────────────────────────────`);
    console.log(`        load test started: ${new Date().toLocaleString('fa-IR')}             `);
    console.log(`────────────────────────────────────────────────────────────`);
}
export function setup() {
    printTestStartTime();
    return {};
}
```

### ب) بارگذاری فایل‌های متعدد در لایه `init` و انتخاب رندم (یا رندم وزنی)
* فایل‌های چندرسانه‌ای **منحصراً** در لایه `init` با `open(path, 'b')` خوانده و در آرایه `loadedVideoData` ذخیره می‌شوند تا در حین تست رم اشباع نشود.
* در هر تکرار (`default function`), یکی از فایل‌ها به‌صورت رندم انتخاب می‌شود (و در صورت داشتن توزیع آماری محیط عملیات، از انتخاب رندم وزنی مطابق `speech_fms_cerebro_5vus_5m.js` استفاده شود).

### ج) تعریف `thresholds` با سپر توقف اضطراری (`abortOnFail`)
```javascript
thresholds: {
    'http_req_failed': [{
        threshold: 'rate < 0.01',
        abortOnFail: true,
        delayAbortEval: '60s',
    }],
    'http_req_duration': [{
        threshold: 'p(95) < 30000', // آستانه نقطه شکست قابل تنظیم (پیش‌فرض 30s)
        abortOnFail: true,
        delayAbortEval: '2m',
    }],
}
```

### د) ساختار `group`، `check` و لاگ خطای دیباگ (`[CHECK FAILED]`)
* هر درخواست داخل `group('<ServiceName>', ...)` قرار می‌گیرد.
* سه چک پایه در تمام اسکریپت‌ها لحاظ می‌شود:
  1. تطابق HTTP Status (`200` یا `201`)
  2. زمان پاسخ زیر تایم‌اوت (`r.timings.duration < 60000`)
  3. صحت بدنه JSON پاسخ موفق (`isApiSuccess`)
* در صورت شکست هر چک (`!ok`)، جزئیات کامل (`Duration`, `STATUS CODE`, `RAW RESPONSE BODY`) در کنسول چاپ می‌شود.

### هـ) الزام تفکیک `Trend` و `tags` در سناریوهای چند-API (مانند `FMS + Speech`)
هرگاه یک جریان تست نیازمند فراخوانی بیش از یک API باشد (مثلاً آپلود به `FMS` و سپس استعلام از سرویس هوش):
* برای **هر API به‌صورت مجزا** یک متریک `Trend` اختصاصی (`fms_req_duration`، `speech_req_duration`) و یک `Trend` برای کل جریان (`total_flow_duration`) تعریف شود.
* هر درخواست با `tags: { step: '<api_name>' }` برچسب‌گذاری شود و `thresholds` مجزا نیز روی هر تگ (`http_req_duration{step:<api_name>}`) اعمال گردد تا آمار `avg`، `med`، `p(90)` و `p(95)` هر سرویس به صورت تفکیک‌شده در خروجی ثبت شود.

---

## ۳. اسکریپت‌های مرجع پیوست‌شده

چهار اسکریپت واقعی از تست‌های قبلی به عنوان الگو در مسیر `templates/reference_scripts/` قرار داده شده‌اند:

1. [`templates/reference_scripts/cando_speech_recognition_noShA_unsafe_ramping.js`](file:///home/hesamoddin.karimzade@part.local/Desktop/agentic-stress-test-prj/templates/reference_scripts/cando_speech_recognition_noShA_unsafe_ramping.js) — الگوی **تست پله‌ای (`ramping-vus`)** با بارگذاری چند ویدئو در `init`.
2. [`templates/reference_scripts/cando_speech_recognition_noShA_unsafe_10vus_5m.js`](file:///home/hesamoddin.karimzade@part.local/Desktop/agentic-stress-test-prj/templates/reference_scripts/cando_speech_recognition_noShA_unsafe_10vus_5m.js) — الگوی **تست همزمانی ثابت (`constant-vus`)** با `abortOnFail`.
3. [`templates/reference_scripts/cando_lipReading_arrival_45rpm_5m.js`](file:///home/hesamoddin.karimzade@part.local/Desktop/agentic-stress-test-prj/templates/reference_scripts/cando_lipReading_arrival_45rpm_5m.js) — الگوی **تست نرخ ورود ثابت (`constant-arrival-rate`)** برای مدل Open-Loop.
4. [`templates/reference_scripts/speech_fms_cerebro_5vus_5m.js`](file:///home/hesamoddin.karimzade@part.local/Desktop/agentic-stress-test-prj/templates/reference_scripts/speech_fms_cerebro_5vus_5m.js) — الگوی **سناریوی چند-API (`FMS + Speech`)** با `Trend` تفکیکی، تگ‌های `step` و انتخاب رندم وزنی مطابق توزیع محیط عملیات.

---

## ۴. سناریوهای پرتکرار، اهداف و تحلیل‌های خروجی

| سناریو (`executor`) | پیکربندی رایج | هدف اجرا | تحلیل و خروجی مورد انتظار |
| :--- | :--- | :--- | :--- |
| **۱. تست سلامت / سبک** (`per-vu-iterations`) | `1 VU × 1 iter` یا `5 VUs × 3 iters` | اطمینان از برقراری اتصال، صحت فرمت پاسخ و رفتار همگام‌سازی (مثل نبود وقفه در FMS) | تایید `0%` خطا، سلامت چک‌های JSON و برآورد اولیه تاخیر تک‌درخواست |
| **۲. تست همزمانی ثابت** (`constant-vus`) | `5 VUs × 5m` یا `10 VUs × 5m/10m` | سنجش پایداری سرویس تحت همزمانی مشخص و مشاهده بروز خطاهای `502`/تایم‌اوت | گزارش `Throughput (RPM & req/s)`، نرخ خطا، `p95` و پایداری در طول زمان |
| **۳. تست پله‌ای** (`ramping-vus`) | پله‌های افزایشی VU (مثلاً `1→5→10→15→20`) با `--out csv/json` | کشف **پله اشباع تروپوت** و **نقطه شکست** (`p95 >= 30s` قابل تنظیم) | استخراج `RPM` و `p95` هر پله با برش زمانی؛ تعیین کاندیدای نرخ پایدار زیر `3s` |
| **۴. تست نرخ ورود ثابت** (`constant-arrival-rate`) | `10m` روی نرخ کاندیدا | تایید نهایی **حداکثر نرخ پایدار تحت SLA** در ترافیک Open-Loop | اطمینان از `dropped_iterations == 0`، خطای `< 1%` و نبود رشد شیب `p95` در طول زمان |
| **۵. شبیه‌ساز ترافیک طبیعی** (`ramping-arrival-rate`) | صعود به نرخ هدف، تثبیت و افت ملایم | ارزیابی واکنش سیستم به موج افزایش و بازگشت ترافیک محیط عملیات | بررسی توانایی بازیابی صف پس از پیک ترافیک و حفظ SLA |

---

## ۵. کشف قرارداد پاسخ (`Response Contract`) و درس‌آموخته‌های میدانی

پیش از نوشتن اسکریپت `k6` برای هر سرویس جدید، ایجنت `LangGraph` باید نکات تجربی زیر را رعایت کند:

1. **کشف ساختار پاسخ موفق و ناموفق پیش از تولید اسکریپت:**
   * پیش از نوشتن `check`ها، چند درخواست واقعی آزمایشی (`curl` با ورودی سالم و در صورت نیاز ورودی نامعتبر) به سرور ارسال شود تا ساختار دقیق پاسخ موفق و خطا مشخص گردد؛ زیرا سرویس‌ها متفاوت‌اند (برای نمونه، سرویس‌های کندو معمولاً `HTTP 200` با `status: 200` برمی‌گردانند، اما سرویس‌های `Cerebro` کد `HTTP 201` با `"status": "success"` و `aiResponse.status` برابر `1000` یا `"2000"` برمی‌گردانند).
   * بر اساس همین خروجی واقعی، **۱ تا ۲ `check` ساده و دقیق** (تطابق کد HTTP + بررسی فیلد کلیدی موفقیت در JSON) در اسکریپت `k6` تنظیم شود.
2. **اعتبارسنجی سریع اسکریپت پیش از اجرا (`k6 inspect`):**
   * پیش از اجرای هر اسکریپت تولیدشده، دستور `k6 inspect <script.js>` اجرا شود تا صحت مسیر فایل‌های `init` و ساختار `options` بدون ارسال ترافیک بررسی گردد.
3. **اصول ارسال `curl` و SSL داخلی:**
   * برای اندپوینت‌های داخلی با گواهی خودامضا، در `k6` گزینه `insecureSkipTLSVerify: true` و در `curl` پرچم `-k` قرار گیرد.
   * در `curl` هنگام استفاده از `--form`، هدر دستی `Content-Type: multipart/form-data; boundary=<calculated...>` نباید قرار داده شود؛ خود `curl` مقدار `boundary` را تولید می‌کند.
   * هنگام تست اندپوینت‌های آپلود فایل با `curl`، به‌دلیل تزریق خودکار هدر `Expect: 100-continue` توسط `curl` (که می‌تواند باعث خطای `HTTP 502` در `apiGateway` شود)، حتماً هدر `-H 'Expect:'` و `--noproxy '*'` در اجرای کلاینت قرار گیرد.
4. **تشخیص سریع `502` گیت‌وی و خطای شبکه مبدا:**
   * دریافت `HTTP 502` از `apiGateway` (معمولاً زیر `200ms`) نشانه پایین بودن سرویس بالادستی است و باید تست را فوراً با وضعیت `BLOCKED` متوقف کرد.
   * خطای `Resolving timed out` نشانه محدودیت DNS/شبکه ماشین مبدا است (نه خرابی سرویس مقصد).
5. **تفکیک سهم آپلود شبکه از پردازش واقعی سرور (`sending` در برابر `waiting`):**
   * در سرویس‌های دارای آپلود فایل حجیم (به‌ویژه هنگام اجرا از سیستم شخصی)، گزارش تحلیلی باید سهم `http_req_sending` (زمان آپلود شبکه) را از `http_req_waiting` (زمان انتظار/پردازش سرور) تفکیک کند تا کندی شبکه آپلود به اشتباه به عنوان گلوگاه هوش مصنوعی تلقی نشود.

