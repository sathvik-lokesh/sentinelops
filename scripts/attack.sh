#!/usr/bin/env bash
# Simple traffic generator. Two modes:
#   ./attack.sh normal   -> light, steady traffic (baseline)
#   ./attack.sh flood     -> aggressive burst (used in M3/M4 to trigger detection)
# Requires `make forward` running in another terminal (service on localhost:8080).
set -euo pipefail

MODE="${1:-normal}"
URL="http://localhost:8080"

case "$MODE" in
  normal)
    echo ">> normal traffic: 1 req every 0.5s for 30s"
    for _ in $(seq 1 60); do
      curl -s "$URL/" >/dev/null && echo -n "."
      sleep 0.5
    done
    echo " done"
    ;;
  flood)
    echo ">> FLOOD: 500 concurrent-ish hits on /work"
    for _ in $(seq 1 500); do
      curl -s "$URL/work" >/dev/null &
    done
    wait
    echo ">> flood complete"
    ;;
  *)
    echo "usage: $0 [normal|flood]" >&2
    exit 1
    ;;
esac
