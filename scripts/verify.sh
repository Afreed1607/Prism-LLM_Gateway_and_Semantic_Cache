#!/usr/bin/env bash
# Full verification run. Starts a fresh local stack, runs every check, saves
# each output under reports/, and stops the stack again.
#
#   ./scripts/verify.sh      (or: make verify)
set -uo pipefail
cd "$(dirname "$0")/.."
PY=${PY:-python3}
URL=http://localhost:8080
ADMIN="Authorization: Bearer ${PRISM_ADMIN_TOKEN:-prism-admin-dev-token}"
mkdir -p reports
status=0

step() { echo; echo "=================== $1 ==================="; }
run() {  # run <report-name> <command...>
  local name=$1; shift
  "$@" 2>&1 | tee "reports/$name.txt"
  local code=${PIPESTATUS[0]}
  [[ $code -ne 0 ]] && { echo "!! $name exited with $code"; status=1; }
  return 0
}

step "1. Unit + integration tests"
run tests $PY -m pytest

step "2. Routing eval"
run routing_eval $PY scripts/routing_eval.py

step "3. Start fresh stack"
FRESH=1 ./scripts/dev_up.sh start || exit 1
trap './scripts/dev_up.sh stop >/dev/null' EXIT

step "4. Smoke test"
run smoke_test $PY scripts/smoke_test.py --url $URL --key prism-sk-search-1a2b3c --model fast

step "5. Load test + usage API reconciliation"
run load_test $PY scripts/load_test.py --url $URL --key prism-sk-free-7g8h9i --model fast \
    --requests 30 --concurrency 10 --rpm-limit 10
curl -s "$URL/admin/usage?key=prism-sk-free-7g8h9i" -H "$ADMIN" | $PY -m json.tool | tee reports/load_test_usage_api.json

step "6. Budget edge (budget-demo key)"
for i in 1 2; do
  curl -s -o /dev/null -w "request $i -> HTTP %{http_code}\n" $URL/v1/chat/completions \
    -H "Authorization: Bearer prism-sk-budget-demo-0j1k2l" -H "Content-Type: application/json" \
    -d '{"model":"fast","messages":[{"role":"user","content":"hello budget"}]}'
done | tee reports/budget_edge.txt

step "7. Live drills: cache pairs, failover, added latency"
run drills $PY scripts/drills.py all

step "8. Routing eval through the running gateway"
run routing_eval_gateway $PY scripts/routing_eval.py --url $URL --out reports/routing_eval_gateway.json

echo
[[ $status -eq 0 ]] && echo "VERIFY: ALL CHECKS PASSED (reports in reports/)" || echo "VERIFY: SOME CHECKS FAILED (see above)"
exit $status
