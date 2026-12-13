#!/usr/bin/env bash
# Start / stop the local stack: two mock providers + the gateway.
#   ./scripts/dev_up.sh start     # background; logs and pids in var/
#   ./scripts/dev_up.sh stop
#   FRESH=1 ./scripts/dev_up.sh start   # also wipe the local database first
set -euo pipefail
cd "$(dirname "$0")/.."
PY=${PY:-python3}
mkdir -p var

wait_for() {  # wait_for <url> <name>
  for _ in $(seq 1 50); do
    if $PY -c "import urllib.request,sys; urllib.request.urlopen('$1', timeout=1)" 2>/dev/null; then return 0; fi
    sleep 0.2
  done
  echo "ERROR: $2 did not become healthy ($1); see var/$2.log" >&2
  exit 1
}

start() {
  stop >/dev/null 2>&1 || true
  if [[ "${FRESH:-0}" == "1" ]]; then rm -f var/prism.db var/prism.db-wal var/prism.db-shm; fi
  $PY scripts/mock_provider.py --port 9001 --name alpha > var/alpha.log 2>&1 & echo $! > var/alpha.pid
  $PY scripts/mock_provider.py --port 9002 --name beta  > var/beta.log  2>&1 & echo $! > var/beta.pid
  wait_for http://localhost:9001/health alpha
  wait_for http://localhost:9002/health beta
  $PY -m prism > var/gateway.log 2>&1 & echo $! > var/gateway.pid
  wait_for http://localhost:8080/healthz gateway
  echo "Prism is up:  gateway http://localhost:8080  console http://localhost:8080/console/"
  echo "              mocks   http://localhost:9001 (alpha)  http://localhost:9002 (beta)"
}

stop() {
  for name in gateway alpha beta; do
    if [[ -f var/$name.pid ]]; then kill "$(cat var/$name.pid)" 2>/dev/null || true; rm -f var/$name.pid; fi
  done
  echo "Prism stopped."
}

case "${1:-start}" in
  start) start ;;
  stop) stop ;;
  *) echo "usage: $0 start|stop" >&2; exit 2 ;;
esac
