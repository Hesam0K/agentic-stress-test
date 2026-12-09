#!/usr/bin/env bash
# ==============================================================================
# Remote k6 Stress Test Execution & Live Terminal Log Streaming
# ==============================================================================

set -o pipefail

PROJECT_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." >/dev/null 2>&1 && pwd)"

if [ -f "${PROJECT_ROOT}/.env" ]; then
    set -a
    # shellcheck disable=SC1091
    source "${PROJECT_ROOT}/.env"
    set +a
fi

REMOTE_HOST="${REMOTE_HOST:-${VM_HOST:-}}"
REMOTE_PORT="${REMOTE_PORT:-${VM_PORT:-22}}"
REMOTE_USER="${REMOTE_USER:-${VM_USER:-}}"
REMOTE_DIR="${REMOTE_DIR:-~/k6_safe_candoo}"
SCRIPT_NAME="${SCRIPT_NAME:-cando_speech_recognition_noShA.js}"
LOG_PREFIX="${LOG_PREFIX:-remote_speech_enc_5vu_5m}"
OPEN_TERMINAL="${OPEN_TERMINAL:-true}"

if [ -z "$REMOTE_HOST" ] || [ -z "$REMOTE_USER" ]; then
    echo "ERROR: VM_HOST/REMOTE_HOST and VM_USER/REMOTE_USER must be set (e.g. in .env)." >&2
    exit 1
fi
TARGET_DIR="${PROJECT_ROOT}/logs/terminal_outputs/candoo"
mkdir -p "$TARGET_DIR"

TIMESTAMP=$(date +"%Y%m%d_%H%M%S")
LOCAL_LOG="${TARGET_DIR}/${LOG_PREFIX}_${TIMESTAMP}.log"
touch "${LOCAL_LOG}"

# ساخت سیم‌لینک سریع به آخرین فایل لاگ
ln -sfn "$(basename "${LOCAL_LOG}")" "${TARGET_DIR}/latest_${SCRIPT_NAME%.*}.log"

echo "════════════════════════════════════════════════════════════════════"
echo "  [Farashenasa Remote Test Runner]                                  "
echo "  سرور تست ریموت : ${REMOTE_USER}@${REMOTE_HOST}:${REMOTE_PORT}     "
echo "  پوشه در سرور   : ${REMOTE_DIR}                                     "
echo "  اسکریپت اجرا   : ${SCRIPT_NAME}                                    "
echo "  سناریو         : 5 VUs, Duration: 5m, Continuous Stress            "
echo "  زمان شروع      : $(TZ="Asia/Tehran" date +"%Y-%m-%d %H:%M:%S")    "
echo "  فایل آرشیو     : ${LOCAL_LOG}                                      "
echo "════════════════════════════════════════════════════════════════════"

# باز کردن یک ترمینال زنده در دسکتاپ کاربر برای مشاهده لحظه‌ای خروجی
if [ "$OPEN_TERMINAL" = "true" ] && [ -n "$DISPLAY" ]; then
    DISPLAY="${DISPLAY:-:1}" gnome-terminal --title="k6 Live Monitor - ${SCRIPT_NAME}" -- bash -c "
        echo '════════════════════════════════════════════════════════════════════'
        echo '  پنجره مانیتورینگ زنده خروجی ترمینال تست بار k6                   '
        echo '  اسکریپت: ${SCRIPT_NAME} | سرور: ${REMOTE_HOST}:${REMOTE_PORT}   '
        echo '  مسیر لاگ: ${LOCAL_LOG}                                            '
        echo '════════════════════════════════════════════════════════════════════'
        echo ''
        tail -f '${LOCAL_LOG}'
        echo ''
        echo '────────────────────────────────────────────────────────────────────'
        echo '  تست به پایان رسید. برای بستن این پنجره Enter یا کلید ترکیبی بزنید.'
        echo '────────────────────────────────────────────────────────────────────'
        read -r
    " >/dev/null 2>&1 &
fi

# اجرای تست روی ماشین ریموت با تخصیص ترمینال مجازی (-tt) و استریم زنده به لاگ محلی
ssh -tt -p ${REMOTE_PORT} ${REMOTE_USER}@${REMOTE_HOST} \
  "cd ${REMOTE_DIR} && k6 run ${SCRIPT_NAME}" 2>&1 | tee "${LOCAL_LOG}"
EXIT_CODE="${PIPESTATUS[0]}"

# پایان استریم در لاگ
echo -e "\n--- [k6 execution finished on remote server with exit code: ${EXIT_CODE}] ---" >> "${LOCAL_LOG}"

# پاکسازی و فشرده‌سازی خودکار خطوط تیک پیشرفت k6
if [ -f "${PROJECT_ROOT}/scripts/clean_k6_log.py" ]; then
    python3 "${PROJECT_ROOT}/scripts/clean_k6_log.py" "${LOCAL_LOG}" >/dev/null 2>&1 || true
fi

echo ""
echo "────────────────────────────────────────────────────────────────────"
echo "  پایان تست ریموت در زمان: $(TZ="Asia/Tehran" date +"%Y-%m-%d %H:%M:%S")"
echo "  کد خروج        : ${EXIT_CODE}"
echo "  فایل آرشیو شده : ${LOCAL_LOG}"
echo "────────────────────────────────────────────────────────────────────"

exit "$EXIT_CODE"
