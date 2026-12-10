#!/usr/bin/env bash
# Wait for a session's ui-session-* artifact and download connection.json.
# Job logs are not readable until the job ends, so watch for the artifact instead.
# Usage: fetch-connection.sh <owner/repo> <run-id> <out-dir> [timeout-seconds=900]
set -euo pipefail
repo="${1:?owner/repo}"; run="${2:?run id}"; out="${3:?output dir}"; limit="${4:-900}"
deadline=$(( $(date +%s) + limit ))
while :; do
  name=$(gh api "repos/$repo/actions/runs/$run/artifacts" \
    --jq '[.artifacts[] | select(.name | startswith("ui-session-"))][0].name // empty')
  [[ -n "$name" ]] && break
  status=$(gh api "repos/$repo/actions/runs/$run" --jq .status)
  if [[ "$status" == completed ]]; then
    echo "run $run ended before publishing a session" >&2; exit 1
  fi
  (( $(date +%s) < deadline )) || { echo "timed out waiting for $run" >&2; exit 1; }
  sleep 10
done
mkdir -p "$out"
gh run download "$run" --repo "$repo" --name "$name" --dir "$out"
test -s "$out/connection.json"
echo "$out/connection.json"
