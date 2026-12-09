import http from 'k6/http';
import { group, check, sleep } from 'k6';

/**
 * قالب واحد پارامتریک k6 برای پلتفرم اتوماسیون تست فشار
 * تمام تنظیمات از طریق متغیرهای محیطی (__ENV) تزریق می‌شوند تا نیاز به تولید کدهای تکراری نباشد.
 *
 * متغیرهای ورودی نمونه:
 *   TARGET_URL, TARGET_HOST, TARGET_IP, SCENARIO_TYPE (ramping|constant_vus|arrival_rate),
 *   VUS, DURATION, STAGES_JSON, RATE, TIME_UNIT, PRE_ALLOCATED_VUS, MAX_VUS,
 *   ABORT_P95_MS, ABORT_ERR_RATE, FORM_FIELDS_JSON, FILE_SPEC_JSON, SUCCESS_KEY, SUCCESS_VAL
 */

const TARGET_URL = __ENV.TARGET_URL || 'https://speech-recognition.test.local.farashenasa.partcorp.ir/SpeechRecognition';
const TARGET_HOST = __ENV.TARGET_HOST || 'speech-recognition.test.local.farashenasa.partcorp.ir';
const TARGET_IP = __ENV.TARGET_IP || '10.30.30.3';
const SCENARIO_TYPE = __ENV.SCENARIO_TYPE || 'constant_vus'; // ramping | constant_vus | arrival_rate
const ABORT_P95_MS = Number(__ENV.ABORT_P95_MS || 20000);
const ABORT_ERR_RATE = Number(__ENV.ABORT_ERR_RATE || 0.01);
const TIMEOUT = __ENV.TIMEOUT || '60s';

// نگاشت دامنه به IP در options.hosts
const hostsMap = {};
if (TARGET_HOST && TARGET_IP) {
    hostsMap[TARGET_HOST] = TARGET_IP;
}

// ساخت سناریو بر اساس SCENARIO_TYPE
function buildScenarios() {
    if (SCENARIO_TYPE === 'ramping') {
        const stages = __ENV.STAGES_JSON
            ? JSON.parse(__ENV.STAGES_JSON)
            : [
                { duration: '1m', target: 1 },
                { duration: '1m', target: 2 },
                { duration: '1m', target: 3 },
                { duration: '1m', target: 4 },
                { duration: '1m', target: 5 },
            ];
        return {
            ramping_test: {
                executor: 'ramping-vus',
                startVUs: 1,
                stages: stages,
                gracefulRampDown: '10s',
                gracefulStop: '30s',
            },
        };
    }

    if (SCENARIO_TYPE === 'arrival_rate') {
        return {
            arrival_rate_test: {
                executor: 'constant-arrival-rate',
                rate: Number(__ENV.RATE || 60),
                timeUnit: __ENV.TIME_UNIT || '1m',
                duration: __ENV.DURATION || '5m',
                preAllocatedVUs: Number(__ENV.PRE_ALLOCATED_VUS || 5),
                maxVUs: Number(__ENV.MAX_VUS || 25),
                gracefulStop: '30s',
            },
        };
    }

    // پیش‌فرض: constant_vus
    return {
        constant_vus_test: {
            executor: 'constant-vus',
            vus: Number(__ENV.VUS || 5),
            duration: __ENV.DURATION || '5m',
            gracefulStop: '30s',
        },
    };
}

export const options = {
    insecureSkipTLSVerify: true,
    hosts: hostsMap,
    scenarios: buildScenarios(),
    thresholds: {
        http_req_failed: [{
            threshold: `rate < ${ABORT_ERR_RATE}`,
            abortOnFail: true,
            delayAbortEval: '15s',
        }],
        http_req_duration: [
            { threshold: 'p(95) < 3000' },
            {
                threshold: `p(95) < ${ABORT_P95_MS}`,
                abortOnFail: true,
                delayAbortEval: '20s',
            },
        ],
    },
};

// بارگذاری فایل‌های چندرسانه‌ای در مرحله Init
// فرمت FILE_SPEC_JSON: آرایه‌ای از پکیج‌ها، هر پکیج یک آبجکت از فیلد -> { path, name, mime }
const loadedPackages = [];
const fileSpecs = __ENV.FILE_SPEC_JSON ? JSON.parse(__ENV.FILE_SPEC_JSON) : [];

for (const pkg of fileSpecs) {
    const loadedPkg = {};
    for (const [field, meta] of Object.entries(pkg)) {
        loadedPkg[field] = {
            data: open(meta.path, 'b'),
            name: meta.name,
            mime: meta.mime,
        };
    }
    loadedPackages.push(loadedPkg);
}

const formFields = __ENV.FORM_FIELDS_JSON ? JSON.parse(__ENV.FORM_FIELDS_JSON) : {};

export default function () {
    group('Parametric_AI_Service_Test', function () {
        const formData = { ...formFields };

        if (loadedPackages.length > 0) {
            const pkg = loadedPackages[Math.floor(Math.random() * loadedPackages.length)];
            for (const [field, fileObj] of Object.entries(pkg)) {
                formData[field] = http.file(fileObj.data, fileObj.name, fileObj.mime);
            }
        }

        const res = http.post(TARGET_URL, formData, { timeout: TIMEOUT });

        // مکث ضد هجوم در صورت برخورد با خطای لایسنس
        if (res.status === 400 && res.body && res.body.includes('License verification failed')) {
            sleep(1);
        }

        let isApiSuccess = false;
        if (res.status === 200) {
            try {
                const body = res.json();
                isApiSuccess = (body.status === 200 || body.status === 'success');
            } catch (e) {
                isApiSuccess = false;
            }
        }

        check(res, {
            'Status is 200': (r) => r.status === 200,
            'Response time < 60s': (r) => r.timings.duration < 60000,
            'API success': () => isApiSuccess,
        });
    });
}

