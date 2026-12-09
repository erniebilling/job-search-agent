#!/bin/bash
# Run one test model on pi5-llm-1 for the bench (docs/model-test-plan.md),
# in place of the production llama-server service.
#
#   serve_model.sh start MODEL.gguf [CONTEXT]   stop production, serve MODEL on :8091
#   serve_model.sh stop                         stop the test server, restart production
#   serve_model.sh status
#
# MODEL is a path, or a file name looked up in /opt/models-test and /opt/models.
# The test server uses production's settings (-t 4 -np 1 --jinja --metrics) and
# a 32k context by default, enough for the ~16k-token report prompt. Only start
# it between production runs (every 4 hours from 00:00, about 15 minutes each)
# or with the jobfit-worker CronJob suspended, and always finish with "stop".
set -euo pipefail

LLAMA=/usr/local/bin/llama-server
PORT=8091
PIDFILE=/tmp/bench-llama.pid
LOG=/tmp/bench-llama.log

resolve() {
  local m=$1
  for p in "$m" /opt/models-test/"$m" /opt/models/"$m"; do
    [ -f "$p" ] && { echo "$p"; return; }
  done
  echo "model not found: $m" >&2; exit 1
}

stop_test() {
  if [ -f $PIDFILE ] && kill -0 "$(cat $PIDFILE)" 2>/dev/null; then
    kill "$(cat $PIDFILE)"
    for _ in $(seq 30); do kill -0 "$(cat $PIDFILE)" 2>/dev/null || break; sleep 1; done
    kill -9 "$(cat $PIDFILE)" 2>/dev/null || true
  fi
  rm -f $PIDFILE
}

case "${1:-}" in
  start)
    model=$(resolve "${2:?model}")
    ctx=${3:-32768}
    stop_test
    sudo systemctl stop llama-server
    sleep 2
    setsid nohup $LLAMA -m "$model" --alias "$(basename "$model" .gguf)" --jinja -t 4 -c "$ctx" -np 1 \
      --metrics --host 0.0.0.0 --port $PORT >$LOG 2>&1 </dev/null &
    echo $! >$PIDFILE
    for _ in $(seq 300); do
      if curl -sf -m 2 http://127.0.0.1:$PORT/health >/dev/null; then
        echo "serving $(basename "$model" .gguf) on :$PORT (context $ctx, pid $(cat $PIDFILE))"
        exit 0
      fi
      kill -0 "$(cat $PIDFILE)" 2>/dev/null || { echo "llama-server exited; see $LOG" >&2; tail -5 $LOG >&2; sudo systemctl start llama-server; exit 1; }
      sleep 1
    done
    echo "not healthy after 300 s; see $LOG" >&2; exit 1
    ;;
  stop)
    stop_test
    sudo systemctl start llama-server
    echo "test server stopped; production llama-server $(systemctl is-active llama-server)"
    ;;
  status)
    if [ -f $PIDFILE ] && kill -0 "$(cat $PIDFILE)" 2>/dev/null; then
      echo "test server pid $(cat $PIDFILE): $(curl -s -m 2 http://127.0.0.1:$PORT/v1/models | grep -o '"id":"[^"]*"' | head -1)"
    else
      echo "no test server"
    fi
    echo "production llama-server: $(systemctl is-active llama-server)"
    ;;
  *)
    sed -n '2,13p' "$0"; exit 2
    ;;
esac
