#!/usr/bin/env bash
# Entry point container worker GPU (CMD di Dockerfile.worker).
# Siklus: laporkan running -> pipeline -> upload -> laporkan terminal.
# Kontrol destroy instance milik orchestrator (Fase 2); trap ini hanya
# laporan cadangan dan tidak men-destroy apa pun.
set -euo pipefail

JOB_ID="${VAST_JOB_ID:-}"
ORCH_URL="${ORCHESTRATOR_URL:-}"
OUTPUT_DIR="${OSC_OUTPUT_DIR:-/app/out}"

if [ -z "$JOB_ID" ]; then
  echo "[worker] VAST_JOB_ID kosong: tidak ada job, keluar." >&2
  exit 0
fi

STATUS_URL="${ORCH_URL%/}/api/cloud/jobs/${JOB_ID}/status"
# Optional: the orchestrator rejects callbacks when WORKER_CALLBACK_TOKEN is set.
WORKER_TOKEN="${WORKER_CALLBACK_TOKEN:-}"

report() {
  local state="$1" progress="${2:-0}" message="${3:-}"
  [ -n "$ORCH_URL" ] || return 0
  local payload
  if ! payload=$(python3 - "$state" "$progress" "$message" <<'PY'
import json
import sys
print(json.dumps({
    "state": sys.argv[1],
    "progress": int(sys.argv[2]),
    "message": sys.argv[3],
}))
PY
); then
    echo "[worker] payload status tidak dapat dibuat" >&2
    return 0
  fi
  local -a auth=()
  if [ -n "$WORKER_TOKEN" ]; then
    auth=(-H "X-Worker-Token: ${WORKER_TOKEN}")
  fi
  if curl -fsS --max-time 15 -o /dev/null -X POST "$STATUS_URL" \
    -H 'Content-Type: application/json' ${auth[@]+"${auth[@]}"} --data-binary "$payload"; then
    echo "[worker] status ${state} terkirim"
  else
    echo "[worker] gagal mengirim status ${state}" >&2
  fi
}

FAILED_REPORTED=0

fail_job() {
  FAILED_REPORTED=1
  report failed 0 "$1"
  exit 1
}

cleanup() {
  local status=$?
  trap - EXIT
  if [ "$FAILED_REPORTED" -eq 0 ] && [ "$status" -ne 0 ]; then
    report failed 0 "Worker berhenti sebelum menyelesaikan proses (exit ${status})."
  fi
}
trap cleanup EXIT

# The primary output dir can be an unwritable mount (root-owned volume);
# fall back to a temp dir rather than failing the whole job.
if ! mkdir -p "$OUTPUT_DIR" 2>/dev/null || ! [ -w "$OUTPUT_DIR" ]; then
  FALLBACK_DIR="${OSC_OUTPUT_FALLBACK_DIR:-/tmp/osc-outputs}/${JOB_ID}"
  echo "[worker] ${OUTPUT_DIR} tidak dapat ditulis; fallback ke ${FALLBACK_DIR}" >&2
  mkdir -p "$FALLBACK_DIR"
  OUTPUT_DIR="$FALLBACK_DIR"
fi
export OSC_OUTPUT_DIR="$OUTPUT_DIR"

echo "[worker] job=${JOB_ID} output=${OUTPUT_DIR}"

report running 5 "Worker mulai untuk job ${JOB_ID}."

python3 -m worker.pipeline --job-id "$JOB_ID" --output-dir "$OUTPUT_DIR" \
  || fail_job "Pipeline clipping gagal untuk job ${JOB_ID}."

python3 -m worker.upload --job-id "$JOB_ID" --output-dir "$OUTPUT_DIR" \
  || fail_job "Upload hasil ke S3/R2 gagal untuk job ${JOB_ID}."

FAILED_REPORTED=1
report completed 100 "Selesai: hasil job ${JOB_ID} sudah diunggah ke S3/R2."
echo "[worker] job ${JOB_ID} selesai."