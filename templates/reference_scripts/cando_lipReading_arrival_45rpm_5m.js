import http from 'k6/http';
import { group, check } from 'k6';

// مسیر فایل ویدئوی آزمون لب‌خوانی در ماشین ریموت
const videoPath = '../k6_faceVerification_cando/data/MyVideo.mp4';

// بارگذاری فایل ویدئویی در فاز Init به صورت باینری
const testVideo = open(videoPath, 'b');

export function printTestStartTime() {
    console.log(`────────────────────────────────────────────────────────────`);
    console.log(`  [Lip Reading - Constant Arrival Rate] 45 RPM (0.75 req/s) x 5 Min Started: ${new Date().toLocaleString('fa-IR')} `);
    console.log(`  Config: rate=45/1m (0.75 req/s), preAllocatedVUs=5, maxVUs=15, duration=5m `);
    console.log(`  Guards: Abort on Error > 1% | Abort on P95 > 20.0s         `);
    console.log(`  Target: http://lip-reading.test.local.farashenasa.partcorp.ir/lipReading `);
    console.log(`────────────────────────────────────────────────────────────`);
}

export const options = {
    insecureSkipTLSVerify: true,
    hosts: {
        'lip-reading.test.local.farashenasa.partcorp.ir': '10.30.30.3',
    },
    scenarios: {
        sustained_arrival_45rpm_5m: {
            executor: 'constant-arrival-rate',
            rate: 45,
            timeUnit: '1m',
            duration: '5m',
            preAllocatedVUs: 5,
            maxVUs: 15,
            tags: { test_type: 'arrival_rate' },
            gracefulStop: '30s',
        },
    },
    thresholds: {
        'http_req_failed': [{
            threshold: 'rate < 0.01',
            abortOnFail: true,
            delayAbortEval: '15s',
        }],
        'http_req_duration': [
            { threshold: 'p(95) < 3000' },
            {
                threshold: 'p(95) < 20000',
                abortOnFail: true,
                delayAbortEval: '20s',
            },
        ],
    },
};

const apiURL = 'http://lip-reading.test.local.farashenasa.partcorp.ir/lipReading';
const TIMEOUT = '60s';

export function setup() {
    printTestStartTime();
    return {};
}

export default function () {
    group('LipReading_Service', function () {
        const apiParams = {
            timeout: TIMEOUT,
        };
        const apiFormData = {
            gt_text: '"از پنج تیم بالای این جدول فقط با این تیم بازی کرده ایم."',
            video: http.file(testVideo, 'MyVideo.mp4', 'video/mp4'),
        };

        const response = http.post(apiURL, apiFormData, apiParams);

        let isApiSuccess = false;

        if (response.status === 200) {
            try {
                const responseData = response.json();
                isApiSuccess = (responseData.status === 200) &&
                    (responseData.data) &&
                    (responseData.data.message === 'success') &&
                    (responseData.data.similarity !== undefined);
            } catch (e) {
                console.error("Received status 200 but body is not valid JSON!");
            }
        }

        const ok = check(response, {
            'Status is 200': (r) => r.status === 200,
            'Response time < 60s': (r) => r.timings.duration < 60000,
            'API success message': () => isApiSuccess,
        });

        if (!ok) {
            console.log("-----------------------------------------");
            console.log(`[CHECK FAILED] Duration: ${response.timings.duration}ms`);
            console.log(`[STATUS CODE] ${response.status}`);
            console.log(`[RAW RESPONSE BODY]: \n${response.body}`);
            console.log("-----------------------------------------");
        }
    });
}

