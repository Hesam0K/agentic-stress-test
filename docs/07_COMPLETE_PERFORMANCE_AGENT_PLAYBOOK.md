# کتابچه جامع مهندسی، اسکریپت‌نویسی `k6` و درخت تصمیم تست فشار (Performance Agent Playbook)

این سند چکیده کامل دانش فنی، استانداردهای اسکریپت‌نویسی `k6`، سناریوهای `options`، الگوریتم‌های تحلیل داده و فرآیندهای پرتکرار تصمیم‌گیری است که برای پیاده‌سازی موتور خودکار `LangGraph` تدوین شده است.

---

## ۱. استانداردهای قطعی اسکریپت‌نویسی `k6`

تمامی اسکریپت‌هایی که توسط ایجنت تولید می‌شوند (یا در قالب واحد پارامتریک پیاده‌سازی می‌گردند) باید ساختار زیر را رعایت کنند:

### الف) بارگذاری فایل‌ها در لایه `init` و انتخاب تصادفی
* فایل‌های چندرسانه‌ای (ویدئو و تصویر) **منحصراً** در لایه `init` با `open(filePath, 'b')` خوانده می‌شوند و در آرایه‌ای مانند `loadedVideoData` ذخیره می‌گردند تا در حین تست رم ماشین اجراکننده اشباع نشود.
* **نکته مهم (`No SharedArray` در فایل‌های حجیم):** در فایل‌های باینری متعدد یا حجیم، استفاده مستقیم از آرایه باینری در `init` (مطابق الگوی `NoShArray`) ساده، پایدار و بدون خطای سریال‌سازی است.
* **انتخاب تصادفی ساده یا وزنی:**
  * در حالت عادی: `loadedVideoData[Math.floor(Math.random() * loadedVideoData.length)]`.
  * در صورت داشتن آمار حجم محیط عملیات (مانند `texts.json` و توزیع `1,148,078` درخواست محیط عملیات): استفاده از تابع انتخاب وزنی `selectWeightedRandomVideo()` بر اساس وزن تجمعی.

### ب) ثبت زمان شروع تست در کنسول (`setup`)
هر اسکریپت باید تابع `printTestStartTime()` را در `setup()` فراخوانی کند تا زمان شروع به فرمت `fa-IR`، پیکربندی و هدف تست در ابتدای لاگ ثبت شود:
```javascript
export function printTestStartTime() {
    console.log(`────────────────────────────────────────────────────────────`);
    console.log(`  [Service - Scenario] Started: ${new Date().toLocaleString('fa-IR')}`);
    console.log(`────────────────────────────────────────────────────────────`);
}
export function setup() {
    printTestStartTime();
    return {};
}
```

### ج) پیکربندی شبکه، SSL و `hosts` در `options`
* `insecureSkipTLSVerify: true`: برای تمامی اندپوینت‌های داخلی (`*.test.local.farashenasa.partcorp.ir` و `internal.cerebro.partdp.ai`) الزامی است.
* نگاشت `hosts` در ماشین مجازی (`<VM_HOST>`): برای دامنه‌های کندویی که در DNS ماشین مجازی ثبت نیستند:
  ```javascript
  hosts: {
      'lip-reading.test.local.farashenasa.partcorp.ir': '<TARGET_RESOLVE_IP>',
  }
  ```

### د) الگوهای استاندارد `scenarios` در `options`
۱. **تست سلامت و همزمانی خیلی سبک (`per-vu-iterations`):**
   ```javascript
   sanity_1vu_1iter: { executor: 'per-vu-iterations', vus: 1, iterations: 1, maxDuration: '2m', gracefulStop: '10s' }
   light_5vu_5iter:  { executor: 'per-vu-iterations', vus: 5, iterations: 5, maxDuration: '10m', gracefulStop: '10s' }
   ```
۲. **تست پایه و پایداری همزمان (`constant-vus`):**
   ```javascript
   smoke_3vu_5min:  { executor: 'constant-vus', vus: 3, duration: '5m', gracefulStop: '30s' }
   load_5vu_5min:   { executor: 'constant-vus', vus: 5, duration: '5m', gracefulStop: '30s' }
   load_10vu_10min: { executor: 'constant-vus', vus: 10, duration: '10m', gracefulStop: '30s' }
   ```
۳. **تست پله‌ای (`ramping-vus`) — همراه با `--out csv` / `--out json`:**
   ```javascript
   step_ramping: {
       executor: 'ramping-vus',
       startVUs: 0,
       stages: [
           { duration: '1m', target: 1 }, { duration: '1m', target: 2 },
           { duration: '1m', target: 3 }, { duration: '1m', target: 5 },
           { duration: '1m', target: 7 }, { duration: '1m', target: 10 },
       ],
       gracefulRampDown: '30s',
   }
   ```
۴. **تست اثبات نرخ پایدار (`constant-arrival-rate`):**
   ```javascript
   prove_sustainable_rate: {
       executor: 'constant-arrival-rate',
       rate: 180, timeUnit: '1m', duration: '10m',
       preAllocatedVUs: 30, maxVUs: 100, gracefulStop: '30s',
   }
   ```
۵. **تست شبیه‌ساز ترافیک طبیعی (`ramping-arrival-rate` — فاز ۵ شرطی):**
   ```javascript
   natural_traffic_wave: {
       executor: 'ramping-arrival-rate',
       startRate: 0, timeUnit: '1m',
       preAllocatedVUs: 50, maxVUs: 200,
       stages: [
           { duration: '2m', target: 100 },
           { duration: '5m', target: 200 },
           { duration: '2m', target: 100 },
       ],
       gracefulStop: '30s',
   }
   ```

### هـ) آستانه‌ها (`thresholds`) و گاردهای ایمنی (`abortOnFail`)
* **سپر خطا (توقف اضطراری):** `http_req_failed`: `[{ threshold: 'rate < 0.01', abortOnFail: true, delayAbortEval: '60s' }]`
* **سپر نقطه شکست تاخیر (توقف اضطراری قابل تنظیم):** `http_req_duration`: `[{ threshold: 'p(95) < 30000', abortOnFail: true, delayAbortEval: '2m' }]`
* **خط قرمز SLA (بدون abort در تست‌های اکتشافی، برای ثبت انطباق):** `[{ threshold: 'p(95) < 3000' }]`

### و) ساختار `group`، `check` و لاگ خطای دیباگ
* هر درخواست درون `group('<ServiceName>', ...)` قرار می‌گیرد و ۳ چک استاندارد دارد:
  1. کد وضعیت HTTP منطبق بر قرارداد کشف‌شده (`200` برای کندو، `201`/`200` برای `Cerebro`)
  2. زمان پاسخ زیر تایم‌اوت (`r.timings.duration < 60000`)
  3. صحت بدنه JSON (`isApiSuccess`)
* در صورت شکست (`!ok`)، نام فایل، `Duration`، `STATUS CODE` و `RAW RESPONSE BODY` با برچسب `[CHECK FAILED]` چاپ می‌شود.
* **کنترل هجوم لایسنس (`Anti-Flood`):** در سرویس‌های رمزنگاری‌شده در صورت دریافت `400` + `License verification failed.` باید `sleep(1)` اجرا شود.

### ز) الزام تفکیک `Trend` و `tags` در سناریوهای چند-API (مانند `FMS + AI`)
در سرویس‌هایی که چند API پیاپی فراخوانی می‌شوند (مثل آپلود فایل به `FMS` و سپس ارسال `fileId` به سرویس هوش):
* برای هر API یک `Trend` اختصاصی (`fms_req_duration`, `speech_req_duration`, `total_flow_duration`) و یک تگ (`tags: { step: 'fms' }`, `tags: { step: 'speech' }`) تعریف می‌شود تا `avg`, `med`, `p(90)`, `p(95)` هر API کاملاً تفکیک‌شده استخراج شوند.
* در تست اولیه (`5 VUs × 3 Iterations`) بین دو مرحله هیچ `sleep` گذاشته نمی‌شود تا رفتار همگام‌سازی فوری سنجیده شود.

---

## ۲. ترتیب چرخه تست و درخت تصمیم‌گیری تطبیقی (فاز ۰ تا ۷)

۱. **فاز ۰ (کشف و بررسی اتصال توزیع‌شده):**
   * ارسال چند `curl` واقعی برای کشف کد HTTP موفق (`200` یا `201`)، ساختار JSON موفق و ساختار خطا؛ تنظیم `1–2 check` دقیق بر اساس همین خروجی.
   * **زیرگراف بررسی اتصال VM (`<VM_HOST>:<VM_PORT>`):** تست `curl` از داخل VM (مستقیم و با `--resolve <domain>:<port>:<TARGET_RESOLVE_IP>`). اگر `502` گیت‌وی بود ← `BLOCKED`؛ اگر فقط VM دسترسی DNS نداشت (سرویس‌های بیرونی مثل `Cerebro`/`FMS`) ← اعلام `VM_NETWORK_ISOLATED`.
   * اعتبارسنجی اسکریپت با `k6 inspect` روی سیستم مبدا و سپس روی محیط لینوکسی VM.
۲. **فاز ۱ (`1 VU × 1 Iteration` روی VM):** تست سلامت اجرا، بارگذاری فایل‌ها و ثبت آمار.
۳. **فاز ۲ (`5 VUs × 5 Iterations` روی VM):** تست همزمانی خیلی سبک برای اطمینان از نبود خطای کلاینت/سرور در همزمانی.
۴. **فاز ۳ (`Smoke`: `3 VUs × 5 Min` روی VM):**
   * **اگر `p(95) > 3.0s`:** اجرای `ramping-vus` (`1 → 10` کاربر با `--out csv/json` و `abortOnFail` روی `p95 > 30s`) ← استخراج نرخ پایدار کاندیدا، نرخ حداکثری (Plateau) و نقطه شکست ← رفتن به فاز ۴.
   * **اگر `p(95) <= 3.0s` و خطا `< 1%`:** اجرای `ramping-vus` (`1 → 10`) + اجرای `5-5` ← اگر `5-5` موفق بود و تست پله‌ای با `abortOnFail` لغو نشده بود، اجرای `10-10` ← رفتن به فاز ۴.
   * *(بین هر تست سنگین `30–60s` وقفه خنک‌سازی `Cool-down` رعایت شود).*
۵. **فاز ۴ (`Constant Arrival Rate — 10 Min`):** اثبات نرخ پایدار کاندیدا با شرط `error < 1%`، `p(95) < 3.0s`، `dropped_iterations == 0` و عدم رشد شیب `p(95)` در ۲ دقیقه پایانی نسبت به ۲ دقیقه اول. (در صورت رد شدن، کاهش ۱۰٪ نرخ و تکرار).
۶. **فاز ۵ (شرطی — `Ramping Arrival Rate`):** تنها در صورتی اجرا می‌شود که در فازهای قبل به نرخ هدف (`200 RPM` با `p(95) < 3s`) رسیده باشیم.
۷. **فاز ۶ (تحلیل و اعتبارسنجی گرافانا):** دریافت نمودارهای مصرف CPU/RAM کانتینرها، بررسی تطابق بازه زمانی، کشف عدم توازن Load Balancer (مثل ارسال بار فقط به ۲ کانتینر از ۸ کانتینر) و تشخیص `OOMKill` (عبور Process Memory از ۱۰۰٪ و سقوط ناگهانی رم).
۸. **فاز ۷ (گزارش جامع نهایی):** خلاصه مدیریتی در ابتدا (حداکثر نرخ پایدار SLA بر حسب `RPM` و `req/s`، نرخ حداکثری خام، نقطه شکست، تحقق نرخ هدف `200 RPM`) + جزئیات مرحله‌به‌مرحله + تفکیک `http_req_sending` از `http_req_waiting` + خروجی تمیز ترمینال تاشو.

---

## ۳. آدرس اسکریپت‌های مرجع واقعی برای مطالعه و ساخت قالب

ایجنت توسعه می‌تواند اسکریپت‌های زیر را در مسیر `stress_pj` بخواند و الگوهای `options`، `init`، `check` و `thresholds` را مستقیم از آن‌ها استخراج کند:

### الف) سرویس‌های تک-API و چندفایلی رندم (`Constant VUs` و `Smoke`)
* [`cando_lipReading_3vus_5m_random.js`](file:///home/hesamoddin.karimzade@part.local/Desktop/stress_pj/candoo/lipReading/cando_lipReading_3vus_5m_random.js) — **الگوی Smoke `3-5`** با ۷ ویدئوی رندم، `hosts` نگاشت `TARGET_RESOLVE_IP` و گاردهای `abortOnFail`.
* [`cando_speech_recognition_noShA_unsafe_10vus_5m.js`](file:///home/hesamoddin.karimzade@part.local/Desktop/stress_pj/candoo/speech/cando_speech_recognition_noShA_unsafe_10vus_5m.js) — **الگوی `10 VUs × 5 Min`** بدون `SharedArray`.
* [`faceVer_cando_5vus_5m.js`](file:///home/hesamoddin.karimzade@part.local/Desktop/stress_pj/candoo/faceVerification/faceVer_cando_5vus_5m.js) و [`faceVer_cando_10vus_5m.js`](file:///home/hesamoddin.karimzade@part.local/Desktop/stress_pj/candoo/faceVerification/faceVer_cando_10vus_5m.js) — **الگوهای `5-5` و `10-5`** برای سرویس‌های ۳ فایلی (`video` + `selfie` + `personalPicture`).
* [`faceVer_cerebro_5vus_5m_local.js`](file:///home/hesamoddin.karimzade@part.local/Desktop/stress_pj/back-moshtarek/face-verification/faceVer_cerebro_5vus_5m_local.js) — **الگوی بک مشترک (`Cerebro`)** با `x-api-key`، چک کد `201` و ساختار پاسخ `aiResponse`.
* [`gesture-manner.js`](file:///home/hesamoddin.karimzade@part.local/Desktop/stress_pj/back-moshtarek/gesture/gesture-manner.js) — **الگوی چندسناریویی در `options`** (دارای سناریوهای کامنت‌شده برای سوئیچ سریع بین `per-vu-iterations`، `constant-vus` و `ramping-arrival-rate`).

### ب) تست‌های پله‌ای (`Ramping VUs`) و نرخ ورود ثابت (`Constant Arrival Rate`)
* [`cando_lipReading_ramping_1to10vus_10m.js`](file:///home/hesamoddin.karimzade@part.local/Desktop/stress_pj/candoo/lipReading/cando_lipReading_ramping_1to10vus_10m.js) — **الگوی پله‌ای ۱ تا ۱۰ کاربر** (۱۰ پله ۱ دقیقه‌ای).
* [`cando_speech_recognition_noShA_unsafe_ramping.js`](file:///home/hesamoddin.karimzade@part.local/Desktop/stress_pj/candoo/speech/cando_speech_recognition_noShA_unsafe_ramping.js) — **الگوی پله‌ای گفتار** با فایل‌های رندم.
* [`faceVer_cando_ramping_1to10vus_10m.js`](file:///home/hesamoddin.karimzade@part.local/Desktop/stress_pj/candoo/faceVerification/faceVer_cando_ramping_1to10vus_10m.js) — **الگوی پله‌ای تطبیق چهره** ۱ تا ۱۰ کاربر.
* [`cando_lipReading_arrival_45rpm_5m.js`](file:///home/hesamoddin.karimzade@part.local/Desktop/stress_pj/candoo/lipReading/cando_lipReading_arrival_45rpm_5m.js) و [`faceVer_cando_arrival_180rpm_5m.js`](file:///home/hesamoddin.karimzade@part.local/Desktop/stress_pj/candoo/faceVerification/faceVer_cando_arrival_180rpm_5m.js) — **الگوهای `constant-arrival-rate`** برای اثبات نرخ پایدار بر حسب `RPM`.

### ج) سناریوهای چند-API (`FMS + AI`) و انتخاب وزنی
* [`speech_fms_cerebro_5vus_3iter.js`](file:///home/hesamoddin.karimzade@part.local/Desktop/stress_pj/back-moshtarek/speech/speech_fms_cerebro_5vus_3iter.js) — **الگوی `5 VUs × 3 Iterations`** برای تست زنجیره‌ای `FMS → Speech` بدون وقفه.
* [`speech_fms_cerebro_5vus_5m.js`](file:///home/hesamoddin.karimzade@part.local/Desktop/stress_pj/back-moshtarek/speech/speech_fms_cerebro_5vus_5m.js) — **الگوی `5 VUs × 5 Min`** با `Trend` تفکیکی (`fms_req_duration`, `speech_req_duration`, `total_flow_duration`)، تگ‌های `step` و انتخاب رندم وزنی مطابق توزیع محیط عملیات.

