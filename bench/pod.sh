#!/bin/bash
# Run the bench in a throwaway pod that uses the app's own image (the Mac's
# Python lacks the app's packages). From the repo root:
#
#   bench/pod.sh up                     start pod jobfit-bench (image of the jobfit-worker CronJob)
#   bench/pod.sh sync [FILE...]         copy jobfit/ and bench/ (with fixtures) and FILEs to /work
#   bench/pod.sh run SCRIPT [ARGS...]   e.g. run run_phase1.py Qwen3.5-4B-Q4_K_M F1 --cv profile.json
#   bench/pod.sh fetch                  copy /work/bench/results back to bench/results
#   bench/pod.sh down                   delete the pod
#   bench/pod.sh servers                base urls of the ready bench-llm pods (bench/llm-pods.yaml), comma-separated
set -euo pipefail
NS=jobfit
POD=jobfit-bench

case "${1:-}" in
  up)
    img=$(kubectl -n $NS get cronjob jobfit-worker -o jsonpath='{.spec.jobTemplate.spec.template.spec.containers[0].image}')
    kubectl -n $NS run $POD --image="$img" --restart=Never --labels=app=jobfit-bench \
      --overrides='{"spec":{"containers":[{"name":"jobfit-bench","image":"'"$img"'","command":["sleep","infinity"],
        "resources":{"requests":{"cpu":"100m","memory":"256Mi"},"limits":{"memory":"1Gi"}}}]}}'
    kubectl -n $NS wait --for=condition=Ready pod/$POD --timeout=180s
    ;;
  sync)
    shift
    kubectl -n $NS exec $POD -- mkdir -p /work
    tar cf - --exclude='bench/results' --exclude='__pycache__' jobfit bench | kubectl -n $NS exec -i $POD -- tar xf - -C /work
    for f in "$@"; do
      tar cf - -C "$(dirname "$f")" "$(basename "$f")" | kubectl -n $NS exec -i $POD -- tar xf - -C /work
    done
    echo "synced to $POD:/work"
    ;;
  run)
    shift
    script=$1; shift
    kubectl -n $NS exec $POD -- env -C /work PYTHONUNBUFFERED=1 python "bench/$script" "$@"
    ;;
  fetch)
    mkdir -p bench/results
    kubectl -n $NS exec $POD -- tar cf - -C /work/bench results | tar xf - -C bench
    echo "fetched to bench/results"
    ;;
  down)
    kubectl -n $NS delete pod $POD --wait=false
    ;;
  servers)
    kubectl -n $NS get pods -l app=bench-llm -o jsonpath='{range .items[?(@.status.containerStatuses[0].ready==true)]}http://{.status.podIP}:8080,{end}' | sed 's/,$//'
    echo
    ;;
  *)
    sed -n '2,11p' "$0"; exit 2
    ;;
esac
