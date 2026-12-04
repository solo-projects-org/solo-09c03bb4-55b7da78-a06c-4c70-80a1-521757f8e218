#!/usr/bin/env bash
# Trial-run the field-stop switch API with curl.
#
# Usage:
#   BASE_URL=http://127.0.0.1:8000 ./scripts/trial_switch.sh
#
# Against Docker Compose the default http://127.0.0.1:8000 works once
# `docker compose up --build` is healthy.  The script is a readable request
# walkthrough; scripts/trial_switch.py is the asserting runner.
set -euo pipefail

BASE_URL="${BASE_URL:-http://127.0.0.1:8000}"
BIZ_DATE="${BIZ_DATE:-2026-12-03}"

# Pretty-print JSON if python3 is available, otherwise raw output.
pp_file() {
  local file="$1"
  if command -v python3 >/dev/null 2>&1 \
     && python3 -c 'import json,sys; json.load(open(sys.argv[1], encoding="utf-8"))' "$file" 2>/dev/null; then
    python3 -m json.tool "$file"
  else
    cat "$file"
  fi
}

req() {
  local method="$1" path="$2" body="${3:-}"
  local tmp; tmp="$(mktemp)"
  echo
  echo "=================================================================="
  echo "$method $BASE_URL$path"
  if [[ -n "$body" ]]; then echo "body: $body"; fi
  echo "------------------------------------------------------------------"
  local code
  if [[ -n "$body" ]]; then
    code=$(curl -sS -X "$method" -H 'Content-Type: application/json' \
      -o "$tmp" -w '%{http_code}' "$BASE_URL$path" --data "$body")
  else
    code=$(curl -sS -X "$method" -H 'Accept: application/json' \
      -o "$tmp" -w '%{http_code}' "$BASE_URL$path")
  fi
  echo "[HTTP $code]"
  pp_file "$tmp"
  rm -f "$tmp"
}

echo "### 0. (optional) reset the demo catalog for a repeatable run"
req POST /api/v1/admin/reset-demo '{}' || true

echo "### 1. health + current version"
req GET /api/v1/health
req GET "/api/v1/supply-list?biz_date=$BIZ_DATE"

echo "### 2. PREVIEW a batch that must be BLOCKED on timing:"
echo "    stop F01,F03 -> M-PEAK earliest 02:20 UTC > cutoff 02:00 UTC"
req POST /api/v1/switch-previews '{"field_ids":["F01","F03"],"biz_date":"'"$BIZ_DATE"'"}'

echo "### 3. SUBMIT the same blocked batch -> HTTP 409, original list/formulas stay"
req POST /api/v1/switch-requests '{"field_ids":["F01","F03"],"note":"curl trial: blocked timing"}' || true

echo "### 4. SUBMIT the viable batch -> HTTP 201, version 2 published"
echo "    stop F07,F08,F09,F11,F12 (late/redundant totals and spot meters)"
req POST /api/v1/switch-requests '{"field_ids":["F07","F08","F09","F11","F12"],"note":"curl trial: apply good batch"}'

echo "### 5. Downstream: same-version supply list + alternative formulas"
req GET "/api/v1/supply-list?biz_date=$BIZ_DATE"

echo "### 6. PREVIEW stopping the critical tie field F10 on v2 -> blocked (no formula)"
req POST /api/v1/switch-previews '{"field_ids":["F10"]}'

echo "### 7. Version history and pinned v1 (original supply list)"
req GET /api/v1/supply-list/versions
req GET /api/v1/supply-list/versions/1

echo "### 8. Exact equality self-checks (random arbitrary loop net values)"
req POST /api/v1/verify/random-check '{"iterations":200,"seed":20261204}'
req POST /api/v1/verify/formula '{
  "metric_code":"M-BAL",
  "loop_values":{"C01":10,"C02":7,"C03":0,"C04":20,"C05":11,"C06":0,
                 "C07":30,"C08":13,"C09":0,"C10":0}
}'

echo
echo "Done. Asserting end-to-end runner: python3 scripts/trial_switch.py"
