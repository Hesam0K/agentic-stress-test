import http from 'k6/http';
import { sleep, group, check } from 'k6';

// مسیر پوشه ویدئوهای مربوط به سرویس تشخیص صوت
const basePath = '../k6_faceVerification_cando/data/random_speaking_videos';

// لیست نام فایل‌های ویدئویی 
const videoNames = [
    'video1.mp4', 'video2.mp4', 'video3.mp4',
    'video4.mp4', 'video5.mp4', 'video6.mp4', 'video7.mp4'
];

export function printTestStartTime() {
    console.log(`────────────────────────────────────────────────────────────`);
    console.log(`  [Unencrypted Speech - New Change Check] 10 VUs x 5 Min Stress Test Started: ${new Date().toLocaleString('fa-IR')} `);
    console.log(`  Config: 10 VUs, Duration: 5m, Continuous Stress               `);
    console.log(`  Guards: Abort on Error > 1% | Abort on P95 > 10.0s            `);
    console.log(`  Target: https://speech-recognition.test.local.farashenasa.partcorp.ir `);
    console.log(`────────────────────────────────────────────────────────────`);
}

// -----------------------------------------------------------------
// بارگذاری مستقیم فایل‌ها در یک آرایه معمولی در مرحله Init
const loadedVideoData = [];

for (const name of videoNames) {
    const filePath = `${basePath}/${name}`;
    try {
        const rawFile = open(filePath, 'b');
        loadedVideoData.push({
            name: name,
            type: 'video/mp4',
            data: rawFile
        });
    } catch (e) {
        console.error(`Error loading file ${filePath}: ${e}`);
    }
}

if (loadedVideoData.length === 0) {
    throw new Error("FATAL: No video files loaded! Check basePath: " + basePath);
}
// -----------------------------------------------------------------

export const options = {
    insecureSkipTLSVerify: true,
    hosts: {
        'speech-recognition.test.local.farashenasa.partcorp.ir': '10.30.30.3',
    },
    scenarios: {
        stress_test_10vus_5min: {
            executor: 'constant-vus',
            vus: 10,
            duration: '5m',
            tags: { test_type: 'stress' },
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
                threshold: 'p(95) < 10000',
                abortOnFail: true,
                delayAbortEval: '20s',
            },
        ],
    },
};

const apiURL = 'https://speech-recognition.test.local.farashenasa.partcorp.ir/SpeechRecognition';
const TIMEOUT = '60s';

export function setup() {
    printTestStartTime();
    return {};
}

export default function () {
    const randomIndex = Math.floor(Math.random() * loadedVideoData.length);
    const selectedData = loadedVideoData[randomIndex];

    group('SpeechRecognition_Service_Unencrypted', function () {
        const apiParams = {
            timeout: TIMEOUT,
        };
        const apiFormData = {
            text: '"از طرفی دانش بشر درباره رویا و خواب دیدن بسیار ناچیز است."',
            video: http.file(selectedData.data, selectedData.name, selectedData.type),
        };

        const Speech_Response = http.post(apiURL, apiFormData, apiParams);

        let isApiSuccess = false;

        if (Speech_Response.status === 200) {
            try {
                const responseData = Speech_Response.json();
                isApiSuccess = (responseData.status === 200) &&
                    (responseData.data) &&
                    (responseData.data.result) &&
                    (responseData.data.result.voiceCommand !== undefined);
            } catch (e) {
                console.error("Received status 200 but body is not valid JSON!");
            }
        }

        const ok = check(Speech_Response, {
            'Status is 200': (r) => r.status === 200,
            'Response time < 60s': (r) => r.timings.duration < 60000,
            'API success message': () => isApiSuccess,
        });

        if (!ok) {
            console.log("-----------------------------------------");
            console.log(`[CHECK FAILED] Duration: ${Speech_Response.timings.duration}ms`);
            console.log(`[STATUS CODE] ${Speech_Response.status}`);
            console.log(`[RAW RESPONSE BODY]: \n${Speech_Response.body}`);
            console.log("-----------------------------------------");
        }
    });
}

