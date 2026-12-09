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
    console.log(`  [Unencrypted Speech] 1 to 6 VUs Step Ramping Test Started: ${new Date().toLocaleString('fa-IR')} `);
    console.log(`  Config: 1->2->3->4->5->6 VUs, Duration: 6m, Step Ramping     `);
    console.log(`  Stages: 1m @ 1 VU -> 1m @ 2 VUs -> 1m @ 3 VUs -> 1m @ 4 VUs -> 1m @ 5 VUs -> 1m @ 6 VUs `);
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
        ramping_step_1to6vus_6min: {
            executor: 'ramping-vus',
            startVUs: 1,
            stages: [
                { duration: '1m', target: 1 }, // پله ۱: ۱ کاربر به مدت ۱ دقیقه
                { duration: '1m', target: 2 }, // پله ۲: ۲ کاربر به مدت ۱ دقیقه
                { duration: '1m', target: 3 }, // پله ۳: ۳ کاربر به مدت ۱ دقیقه
                { duration: '1m', target: 4 }, // پله ۴: ۴ کاربر به مدت ۱ دقیقه
                { duration: '1m', target: 5 }, // پله ۵: ۵ کاربر به مدت ۱ دقیقه
                { duration: '1m', target: 6 }, // پله ۶: ۶ کاربر به مدت ۱ دقیقه
            ],
            tags: { test_type: 'ramping' },
            gracefulRampDown: '10s',
            gracefulStop: '30s',
        },
    },
    thresholds: {
        'http_req_failed': [{
            threshold: 'rate < 0.01',
        }],
        'http_req_duration': [{
            threshold: 'p(95) < 3000',
        }],
    },
};

// آدرس سرویس رمزنگاری نشده تشخیص صوت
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

