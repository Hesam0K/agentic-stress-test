import http from 'k6/http';
import { group, check } from 'k6';
import { Trend } from 'k6/metrics';

export function printTestStartTime() {
    console.log(`────────────────────────────────────────────────────────────`);
    console.log(`        load test started: ${new Date().toLocaleString('fa-IR')}             `);
    console.log(`────────────────────────────────────────────────────────────`);
}

//-----------------------------------------------------------------
// سنجه‌های اختصاصی برای تفکیک زمان پاسخ‌گویی FMS و Speech
const fmsDuration = new Trend('fms_req_duration', true);
const speechDuration = new Trend('speech_req_duration', true);
const totalFlowDuration = new Trend('total_flow_duration', true);

//-----------------------------------------------------------------
// وزن‌های توزیع حجم فایل‌ها مطابق آمار محیط عملیات (تحلیل_حجم_فایل_ها_.png - مجموع 1,148,078 درخواست)
// باکت 0MB (119,703) به باکت 1MB و باکت‌های 9..16MB (382) به باکت 8MB تجمیع شده‌اند
const PROD_SIZE_WEIGHTS = {
    1: 119703 + 565318, // 685,021 (~59.67%)
    2: 330710,          // 330,710 (~28.81%)
    3: 127757,          // 127,757 (~11.13%)
    4: 2339,            //   2,339 (~0.20%)
    5: 1130,            //   1,130 (~0.10%)
    6: 335,             //     335 (~0.03%)
    7: 280,             //     280 (~0.02%)
    8: 124 + 170 + 100 + 49 + 10 + 14 + 13 + 17 + 9, // 506 (~0.04%)
};

//-----------------------------------------------------------------
// loading files
const DATASET_DIR = '/home/hesamoddin.karimzade@part.local/Desktop/auth-dataset/videos_1_to_8mb';
const metadataList = JSON.parse(open(`${DATASET_DIR}/texts.json`));
const loadedVideoData = [];
let totalWeight = 0;

for (const item of metadataList) {
    try {
        // باز کردن فایل به صورت باینری ('b')
        const videoFile = open(`${DATASET_DIR}/${item.file}`, 'b');
        const sizeBucket = Math.min(8, Math.max(1, Math.round(item.size_mb)));
        const weight = PROD_SIZE_WEIGHTS[sizeBucket] || 1;
        totalWeight += weight;

        loadedVideoData.push({
            video: { data: videoFile, name: item.file, type: 'video/mp4' },
            text: item.text,
            sizeMb: item.size_mb,
            weight: weight,
            cumulativeWeight: totalWeight,
        });
    } catch (e) {
        console.error(`Error in loading files for video dataset (${item.file}): ${e}`);
    }
}

function selectWeightedRandomVideo() {
    const r = Math.random() * totalWeight;
    for (let i = 0; i < loadedVideoData.length; i++) {
        if (r <= loadedVideoData[i].cumulativeWeight) {
            return loadedVideoData[i];
        }
    }
    return loadedVideoData[0];
}
//-----------------------------------------------------------------

export const options = {
    insecureSkipTLSVerify: true,
    scenarios: {
        // VUs5_do_it_3_times: {
        //     executor: 'per-vu-iterations',
        //     vus: 5,
        //     iterations: 3,
        //     maxDuration: '10m',
        //     gracefulStop: '10s',
        // }, //---------------------------------------
        smoke_test_5vu_5min: {
            executor: 'constant-vus',
            vus: 5,
            duration: '5m',
            tags: { test_type: 'smoke' },
            gracefulStop: '10s',
        }, //---------------------------------------
        // smoke_test_10vu_10min: {
        //     executor: 'constant-vus',
        //     vus: 10,
        //     duration: '10m',
        //     tags: { test_type: 'smoke' },
        //     gracefulStop: '10s',
        // }, //---------------------------------------
        // stress_test_250_req_per_min: {
        //     executor: 'ramping-arrival-rate',
        //     startRate: 0,
        //     timeUnit: '1m',
        //     preAllocatedVUs: 200,
        //     maxVUs: 300,
        //     stages: [
        //         { duration: '10m', target: 250 },
        //         { duration: '15m', target: 250 },
        //         { duration: '5m', target: 0 },
        //     ],
        //     gracefulStop: '60s',
        // },
    },
    thresholds: {
        'http_req_failed': [{
            threshold: 'rate < 0.01',
            abortOnFail: true,
            delayAbortEval: '60s',
        }],
        'http_req_duration': [{
            threshold: 'p(95) < 30000',
            abortOnFail: true,
            delayAbortEval: '2m',
        }],
        'http_req_duration{step:fms}': ['p(95) < 15000'],
        'http_req_duration{step:speech}': ['p(95) < 30000'],
    },
};

const fmsURL = 'https://filemanager.partcorp.ai/v1/files/stream';
const speechURL = 'https://cerebro.isahab.ir/service/video-speech-matching/request';
const API_KEY = __ENV.API_KEY || '';
if (!API_KEY) {
    console.warn('WARNING: API_KEY env var is empty. Pass it with: k6 run -e API_KEY="$API_KEY" ...');
}
const TIMEOUT = '60s';

export function setup() {
    printTestStartTime();
    return {};
}

export default function () {
    // انتخاب تصادفی یکی از ۸ ویدئو مطابق توزیع وزنی محیط عملیات
    const selectedData = selectWeightedRandomVideo();

    let fileId = null;
    let fmsDurationMs = 0;

    // -----------------------------------------------------------------
    // مرحله ۱: آپلود ویدئو به سرویس FMS
    // -----------------------------------------------------------------
    group('FMS_Upload', function () {
        const fmsParams = {
            headers: {
                'x-api-key': API_KEY,
            },
            tags: { step: 'fms' },
            timeout: TIMEOUT,
        };

        const fmsFormData = {
            file: http.file(selectedData.video.data, selectedData.video.name, selectedData.video.type),
        };

        const FMS_Response = http.post(fmsURL, fmsFormData, fmsParams);
        fmsDurationMs = FMS_Response.timings.duration;
        fmsDuration.add(fmsDurationMs);

        let isFmsSuccess = false;
        if (FMS_Response.status === 200 || FMS_Response.status === 201) {
            try {
                const fmsData = FMS_Response.json();
                fileId = fmsData.fileId;
                isFmsSuccess = Boolean(fileId);
            } catch (e) {
                console.error('FMS: Received 200/201 but body is not valid JSON!');
            }
        }

        const fmsOk = check(FMS_Response, {
            'FMS Status is 200/201': (r) => r.status === 200 || r.status === 201,
            'FMS Response time < 60s': (r) => r.timings.duration < 60000,
            'FMS fileId received': () => isFmsSuccess,
        });

        if (!fmsOk) {
            console.log('-----------------------------------------');
            console.log(`[FMS CHECK FAILED] File: ${selectedData.video.name} (${selectedData.sizeMb}MB) | Duration: ${FMS_Response.timings.duration}ms`);
            console.log(`[STATUS CODE] ${FMS_Response.status}`);
            console.log(`[RAW RESPONSE BODY]: \n${FMS_Response.body}`);
            console.log('-----------------------------------------');
        }
    });

    if (!fileId) {
        return;
    }

    // بدون هیچ‌گونه وقفه (sleep) بین FMS و سرویس هوش جهت بررسی رفتار همگام‌سازی

    // -----------------------------------------------------------------
    // مرحله ۲: استعلام فوری از سرویس هوش Speech
    // -----------------------------------------------------------------
    group('Speech_Matching', function () {
        const speechParams = {
            headers: {
                'Content-Type': 'application/json',
                'x-api-key': API_KEY,
            },
            tags: { step: 'speech' },
            timeout: TIMEOUT,
        };

        const speechPayload = JSON.stringify({
            text: selectedData.text,
            video: fileId,
        });

        const Speech_Response = http.post(speechURL, speechPayload, speechParams);
        speechDuration.add(Speech_Response.timings.duration);
        totalFlowDuration.add(fmsDurationMs + Speech_Response.timings.duration);

        let isApiSuccess = false;
        if (Speech_Response.status === 200 || Speech_Response.status === 201) {
            try {
                const responseData = Speech_Response.json();
                const aiStatus = responseData.data && responseData.data.aiResponse
                    ? String(responseData.data.aiResponse.status)
                    : '';
                isApiSuccess = responseData.status === 'success' && aiStatus === '2000';
            } catch (e) {
                console.error('Speech: Received 200/201 but body is not valid JSON!');
            }
        }

        const ok = check(Speech_Response, {
            'Speech Status is 200/201': (r) => r.status === 200 || r.status === 201,
            'Speech Response time < 60s': (r) => r.timings.duration < 60000,
            'Speech API success': () => isApiSuccess,
        });

        if (!ok) {
            console.log('-----------------------------------------');
            console.log(`[SPEECH CHECK FAILED] File: ${selectedData.video.name} (${selectedData.sizeMb}MB) | fileId: ${fileId} | Duration: ${Speech_Response.timings.duration}ms`);
            console.log(`[STATUS CODE] ${Speech_Response.status}`);
            console.log(`[RAW RESPONSE BODY]: \n${Speech_Response.body}`);
            console.log('-----------------------------------------');
        }
    });
}

