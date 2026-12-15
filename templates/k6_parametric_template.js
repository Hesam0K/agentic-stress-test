import http from 'k6/http';
import { group, check, sleep } from 'k6';

/**
 * قالب واحد پارامتریک k6 برای پلتفرم اتوماسیون تست فشار
 * منطبق با استانداردهای سند 03 تا 06:
 *   - پشتیبانی از سناریوهای: per_vu_iterations | ramping | constant_vus | arrival_rate | ramping_arrival_rate
 *   - تزریق پوشه دیتا از طریق __ENV.DATA_DIR و انتخاب تصادفی/وزنی در فاز Init
 *   - ثبت زمان شروع تست (fa-IR)، لاگ [CHECK FAILED]، سپرهای abortOnFail و مکث لایسنس
 */

const SERVICE_NAME = __ENV.SERVICE_NAME || 'AI_Service';
const TARGET_URL = __ENV.TARGET_URL || 'http://localhost:8000/predict';
const TARGET_HOST = __ENV.TARGET_HOST || '';
const TARGET_IP = __ENV.TARGET_IP || '';
const HTTP_METHOD = (__ENV.HTTP_METHOD || 'POST').toUpperCase();
const SCENARIO_TYPE = __ENV.SCENARIO_TYPE || 'constant_vus';

const SLA_P95_MS = Number(__ENV.SLA_P95_MS || 3000);
const BREAKPOINT_P95_MS = Number(__ENV.BREAKPOINT_P95_MS || __ENV.ABORT_P95_MS || 30000);
const ABORT_ERR_RATE = Number(__ENV.ABORT_ERR_RATE || 0.01);
const ABORT_ON_FAIL = (__ENV.ABORT_ON_FAIL || 'true').toLowerCase() !== 'false';
const DELAY_ABORT_ERR = __ENV.DELAY_ABORT_ERR || '60s';
const DELAY_ABORT_P95 = __ENV.DELAY_ABORT_P95 || '2m';
const TIMEOUT = __ENV.TIMEOUT || '60s';
const DATA_DIR = (__ENV.DATA_DIR || '').replace(/\/+$/, '');
const LICENSE_RETRY_ENABLED = (__ENV.LICENSE_RETRY || 'true').toLowerCase() !== 'false';
const RETRY_ON_TEXT = __ENV.RETRY_ON_TEXT || 'License verification failed';

function parseDurationMs(raw, fallbackMs) {
    const s = String(raw || '').trim().toLowerCase();
    const m = /^(\d+(?:\.\d+)?)(ms|s|m|h)?$/.exec(s);
    if (!m) return fallbackMs;
    const val = Number(m[1]);
    const unit = m[2] || 'ms';
    if (unit === 'ms') return val;
    if (unit === 's') return val * 1000;
    if (unit === 'm') return val * 60000;
    if (unit === 'h') return val * 3600000;
    return fallbackMs;
}
const CHECK_MAX_DURATION_MS = Number(__ENV.CHECK_MAX_DURATION_MS || parseDurationMs(TIMEOUT, 60000));

const EXPECTED_STATUSES = (__ENV.EXPECTED_STATUS || '200')
    .split(',')
    .map((s) => Number(s.trim()))
    .filter((n) => !Number.isNaN(n));

// نگاشت دامنه به IP در options.hosts
const hostsMap = {};
if (TARGET_HOST && TARGET_IP) {
    hostsMap[TARGET_HOST] = TARGET_IP;
}

export function printTestStartTime() {
    const mediaInfo = loadedPackages.length > 0 ? `, Files: ${loadedPackages.length}` : '';
    const vusInfo = __ENV.VUS ? `VUs=${__ENV.VUS}` : (__ENV.RATE ? `Rate=${__ENV.RATE}/${__ENV.TIME_UNIT || '1m'}` : '');
    const durInfo = __ENV.DURATION ? `, Duration=${__ENV.DURATION}` : (__ENV.ITERATIONS ? `, Iterations=${__ENV.ITERATIONS}` : '');
    console.log(`────────────────────────────────────────────────────────────`);
    console.log(`  [${SERVICE_NAME} | ${SCENARIO_TYPE}] load test started: ${new Date().toLocaleString('fa-IR')}`);
    console.log(`  Config: ${vusInfo}${durInfo}${mediaInfo}`);
    console.log(`  Guards: Abort on Error > ${ABORT_ERR_RATE * 100}% (${DELAY_ABORT_ERR}) | Abort on P95 > ${BREAKPOINT_P95_MS / 1000}s (${DELAY_ABORT_P95})`);
    console.log(`  Target: ${TARGET_URL}`);
    console.log(`────────────────────────────────────────────────────────────`);
}

function buildScenarios() {
    if (SCENARIO_TYPE === 'per_vu_iterations') {
        return {
            per_vu_test: {
                executor: 'per-vu-iterations',
                vus: Number(__ENV.VUS || 1),
                iterations: Number(__ENV.ITERATIONS || 1),
                maxDuration: __ENV.MAX_DURATION || '5m',
                gracefulStop: '10s',
            },
        };
    }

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
                startVUs: Number(__ENV.START_VUS || 1),
                stages: stages,
                gracefulRampDown: __ENV.GRACEFUL_RAMP_DOWN || '10s',
                gracefulStop: __ENV.GRACEFUL_STOP || '30s',
                tags: { test_type: 'ramping' },
            },
        };
    }

    if (SCENARIO_TYPE === 'arrival_rate') {
        return {
            arrival_rate_test: {
                executor: 'constant-arrival-rate',
                rate: Number(__ENV.RATE || 60),
                timeUnit: __ENV.TIME_UNIT || '1m',
                duration: __ENV.DURATION || '10m',
                preAllocatedVUs: Number(__ENV.PRE_ALLOCATED_VUS || 10),
                maxVUs: Number(__ENV.MAX_VUS || 50),
                gracefulStop: __ENV.GRACEFUL_STOP || '30s',
                tags: { test_type: 'arrival_rate' },
            },
        };
    }

    if (SCENARIO_TYPE === 'ramping_arrival_rate') {
        const stages = __ENV.STAGES_JSON
            ? JSON.parse(__ENV.STAGES_JSON)
            : [
                { duration: '2m', target: 100 },
                { duration: '5m', target: 200 },
                { duration: '2m', target: 100 },
            ];
        return {
            ramping_arrival_test: {
                executor: 'ramping-arrival-rate',
                startRate: Number(__ENV.START_RATE || 50),
                timeUnit: __ENV.TIME_UNIT || '1m',
                preAllocatedVUs: Number(__ENV.PRE_ALLOCATED_VUS || 20),
                maxVUs: Number(__ENV.MAX_VUS || 100),
                stages: stages,
                gracefulStop: __ENV.GRACEFUL_STOP || '30s',
                tags: { test_type: 'ramping_arrival_rate' },
            },
        };
    }

    return {
        constant_vus_test: {
            executor: 'constant-vus',
            vus: Number(__ENV.VUS || 5),
            duration: __ENV.DURATION || '5m',
            gracefulStop: __ENV.GRACEFUL_STOP || '30s',
            tags: { test_type: 'constant_vus' },
        },
    };
}

function buildThresholds() {
    if (SCENARIO_TYPE === 'per_vu_iterations' && !ABORT_ON_FAIL) {
        return {
            http_req_failed: [{ threshold: `rate < ${ABORT_ERR_RATE}` }],
        };
    }

    const failedRule = { threshold: `rate < ${ABORT_ERR_RATE}` };
    const breakpointRule = { threshold: `p(95) < ${BREAKPOINT_P95_MS}` };

    if (ABORT_ON_FAIL && SCENARIO_TYPE !== 'per_vu_iterations') {
        failedRule.abortOnFail = true;
        failedRule.delayAbortEval = DELAY_ABORT_ERR;
        breakpointRule.abortOnFail = true;
        breakpointRule.delayAbortEval = DELAY_ABORT_P95;
    }

    return {
        http_req_failed: [failedRule],
        http_req_duration: [
            { threshold: `p(95) < ${SLA_P95_MS}` },
            breakpointRule,
        ],
    };
}

export const options = {
    insecureSkipTLSVerify: true,
    hosts: hostsMap,
    scenarios: buildScenarios(),
    thresholds: buildThresholds(),
};

function resolveFilePath(rawPath) {
    if (!rawPath) return '';
    if (rawPath.startsWith('/') || !DATA_DIR) {
        return rawPath;
    }
    return `${DATA_DIR}/${rawPath.replace(/^\.\//, '')}`;
}

// بارگذاری فایل‌های چندرسانه‌ای در لایه Init
// فرمت FILE_SPEC_JSON: آرایه‌ای از پکیج‌ها؛ هر پکیج: { "_weight": 1, "video": { "path": "...", "name": "...", "mime": "video/mp4" } }
const loadedPackages = [];
let totalWeight = 0;
const fileSpecs = __ENV.FILE_SPEC_JSON ? JSON.parse(__ENV.FILE_SPEC_JSON) : [];

for (const pkg of fileSpecs) {
    const loadedPkg = { _weight: Number(pkg._weight || 1), files: {} };
    for (const [field, meta] of Object.entries(pkg)) {
        if (field === '_weight') continue;
        const resolved = resolveFilePath(meta.path);
        const binaryData = open(resolved, 'b');
        loadedPkg.files[field] = {
            data: binaryData,
            name: meta.name || resolved.split('/').pop(),
            mime: meta.mime || 'application/octet-stream',
        };
    }
    totalWeight += loadedPkg._weight;
    loadedPkg._cumulative = totalWeight;
    loadedPackages.push(loadedPkg);
}

if (fileSpecs.length > 0 && loadedPackages.length === 0) {
    throw new Error('FATAL: FILE_SPEC_JSON provided but no media files were loaded.');
}

const formFields = __ENV.FORM_FIELDS_JSON ? JSON.parse(__ENV.FORM_FIELDS_JSON) : {};
const customHeaders = __ENV.HEADERS_JSON ? JSON.parse(__ENV.HEADERS_JSON) : {};
if (__ENV.API_KEY && !customHeaders['x-api-key'] && !customHeaders['X-API-Key']) {
    customHeaders['x-api-key'] = __ENV.API_KEY;
}
const jsonBodyRaw = __ENV.JSON_BODY || '';
const successChecks = __ENV.SUCCESS_CHECKS_JSON ? JSON.parse(__ENV.SUCCESS_CHECKS_JSON) : [];

function selectPackage() {
    if (loadedPackages.length === 0) return null;
    if (loadedPackages.length === 1) return loadedPackages[0];
    const r = Math.random() * totalWeight;
    for (const pkg of loadedPackages) {
        if (r <= pkg._cumulative) {
            return pkg;
        }
    }
    return loadedPackages[0];
}

function getByPath(obj, dottedPath) {
    return dottedPath.split('.').reduce((acc, part) => {
        if (acc === null || acc === undefined) return undefined;
        return acc[part];
    }, obj);
}

function evaluateApiSuccess(body) {
    if (successChecks.length === 0) {
        return body.status === 200 || body.status === 'success';
    }
    for (const rule of successChecks) {
        const actual = getByPath(body, rule.path);
        const op = rule.op || 'eq';
        if (op === 'exists') {
            if (actual === undefined || actual === null) return false;
        } else if (op === 'in') {
            if (!Array.isArray(rule.value) || !rule.value.includes(actual)) return false;
        } else if (actual !== rule.value) {
            return false;
        }
    }
    return true;
}

export function setup() {
    printTestStartTime();
    return {};
}

export default function () {
    group(`${SERVICE_NAME}_Test`, function () {
        let payload = null;
        const params = {
            timeout: TIMEOUT,
            headers: { ...customHeaders },
        };

        let selectedName = 'none';
        if (jsonBodyRaw) {
            payload = jsonBodyRaw;
            if (!params.headers['Content-Type'] && !params.headers['content-type']) {
                params.headers['Content-Type'] = 'application/json';
            }
        } else {
            const formData = { ...formFields };
            const pkg = selectPackage();
            if (pkg) {
                const names = [];
                for (const [field, fileObj] of Object.entries(pkg.files)) {
                    formData[field] = http.file(fileObj.data, fileObj.name, fileObj.mime);
                    names.push(fileObj.name);
                }
                if (names.length > 0) selectedName = names.join(',');
            }
            payload = formData;
        }

        const res = http.request(HTTP_METHOD, TARGET_URL, payload, params);

        if (LICENSE_RETRY_ENABLED && RETRY_ON_TEXT && res.status === 400 && res.body && res.body.includes(RETRY_ON_TEXT)) {
            sleep(1);
        }

        let isApiSuccess = false;
        const statusMatched = EXPECTED_STATUSES.includes(res.status);
        if (statusMatched) {
            try {
                const body = res.json();
                isApiSuccess = evaluateApiSuccess(body);
            } catch (e) {
                isApiSuccess = false;
            }
        }

        const durationLabel = `Response time < ${Math.round(CHECK_MAX_DURATION_MS / 1000)}s`;
        const ok = check(res, {
            'Expected HTTP status': () => statusMatched,
            [durationLabel]: (r) => r.timings.duration < CHECK_MAX_DURATION_MS,
            'API success': () => isApiSuccess,
        });

        if (!ok) {
            const bodyPreview = res.body ? String(res.body).slice(0, 600) : '';
            console.log('-----------------------------------------');
            console.log(`[CHECK FAILED] Time: ${new Date().toISOString()} | File: ${selectedName} | Duration: ${res.timings.duration}ms`);
            console.log(`[STATUS CODE] ${res.status}`);
            console.log(`[RAW RESPONSE BODY]: \n${bodyPreview}`);
            console.log('-----------------------------------------');
        }
    });
}
