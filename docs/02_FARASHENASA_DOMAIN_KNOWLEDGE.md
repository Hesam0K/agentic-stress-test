# دانشنامه تخصصی محیط تست و سرویس‌های هوش مصنوعی فراشناسا

این سند خلاصه تجربیات میدانی و نکات فنی کشف‌شده در تست‌های واقعی مخزن `stress_pj` است.

---

## ۱. زیرساخت اجرای تست (Test Runner VM)

* **آدرس ماشین تست ریموت:** مقداردهی از طریق متغیرهای محیطی `.env` شامل `${VM_USER}@${VM_HOST}` و پورت `${VM_PORT}` با احراز هویت کلید SSH (`${VM_SSH_KEY}`).
* **پوشه‌های موجود در ماشین ریموت:**
  * `~/k6_unencrypted_cando/` — اسکریپت‌های سرویس‌های بدون رمز
  * `~/k6_safe_candoo/` — اسکریپت‌های سرویس‌های رمزنگاری‌شده
  * `~/k6_faceVerification_cando/data/` — داده‌های چندرسانه‌ای آزمون (ویدئوها و تصاویر)
* **نکته بسیار مهم شبکه و DNS (`10.30.30.3`):**
  * دامنه‌های `*.test.local.farashenasa.partcorp.ir` در DNS پیش‌فرض ماشین ریموت ثبت نیستند (`DNS_NOT_FOUND`).
  * بنابراین **الزاماً** باید در `k6` بخش `hosts` دامنه را به `10.30.30.3` نگاشت کند و `insecureSkipTLSVerify: true` فعال باشد (و در `curl` از `--resolve domain:port:10.30.30.3` و `-k` استفاده شود).

---

## ۲. سرویس‌های ۴گانه + لب‌خوانی و ساختار درخواست‌ها

تمامی سرویس‌ها ورودی `multipart/form-data` دریافت می‌کنند:

| سرویس | اندپوینت نمونه (بدون رمز) | فیلدهای فرم (`multipart`) | شرط موفقیت JSON در پاسخ `HTTP 200` |
| :--- | :--- | :--- | :--- |
| **تشخیص گفتار (`Speech`)** | `https://speech-recognition.test.local.farashenasa.partcorp.ir/SpeechRecognition` | `text` + `video` (`.mp4`) | `body.status === 200 && body.data?.result?.voiceCommand !== undefined` |
| **تطبیق چهره (`FaceVer`)** | `https://face-verification-liveness.test.local.farashenasa.partcorp.ir/faceVerification` | `personalPicture` + `selfie` + `video` (`.mp4`/`.webm`) | `body.status === 'success'` |
| **لب‌خوانی (`LipReading`)** | `http://lip-reading.test.local.farashenasa.partcorp.ir/lipReading` | `gt_text` + `video` (`.mp4`) | `body.status === 200 && body.data?.message === 'success' && body.data?.similarity !== undefined` |
| **ژست حرکتی (`Gesture`)** | `http://gesture-recognition-enc.test.local.farashenasa.partcorp.ir/gesture` | `video` | بررسی ساختار پاسخ سرویس در `stress_pj` |
| **امضا (`Signature`)** | `http://signature-recognition-enc.test.local.farashenasa.partcorp.ir/signature` | `image` | بررسی ساختار پاسخ سرویس در `stress_pj` |

---

## ۳. الگوهای خطا و درس‌آموخته‌های زیرساختی واقعی

1. **خطای `HTTP 502 Bad Gateway` از `apiGateway`:**  
   نشانه کرش یا ری‌استارت پادهای بک‌اند (غالباً به دلیل `OOMKill` هنگام کمبود رم، مثل سرویس `lipReading` قبل از ارتقا به ۱۰ گیگ رم) یا بالا نبودن سرویس مقصد.
2. **خطای سقف لایسنس (`HTTP 400` + `status: 403` در بدنه JSON):**  
   در نسخه‌های رمزنگاری‌شده، هنگام رسیدن به سقف لایسنس پیام `"License verification failed."` برمی‌گردد. در صورت مشاهده باید مکانیزم `sleep(1)` (Anti-Flood) فعال شود.
3. **تاثیر `CFS Quota` در برابر `Core Indexing`:**  
   در مدل‌های سنگین شبکه عصبی (مثل گفتار)، سهم‌بندی زمانی `CFS Quota` باعث CPU Throttling شدید و پرش تاخیر به بالای ۱۰ ثانیه می‌شود؛ در حالی که اختصاص هسته شاخص‌دار (`Core Indexing`) با رم بدون Overcommit توان کلاستر گفتار را به **۴۸۲ RPM** (`p95 = 1.80s`) رساند.
4. **رکوردهای مرجع فعلی سرویس‌ها (آذر ۱۴۰۵):**
   * **گفتار بدون رمز (`4 Cores / 6 GiB` × ۴ کانتینر):** پایدار تا **۴۸۲ RPM** (`8.03 req/s`)، `p95 = 1.80s`، خطا `0%`.
   * **تطبیق چهره بدون رمز:** نرخ پایدار تحت SLA برابر **۱۸۰ RPM** (`p95 = 1.72s`) و مرز `5 VUs` برابر **۱۹۵.۸ RPM** (`p95 = 2.54s`)؛ سقف اشباع **~۲۰۰ RPM**.
   * **لب‌خوانی (`10 GiB RAM`):** نرخ پایدار تحت SLA برابر **۴۵ RPM** (`p95 = 2.70s`)؛ سقف اشباع **~۸۰–۸۴ RPM**.

