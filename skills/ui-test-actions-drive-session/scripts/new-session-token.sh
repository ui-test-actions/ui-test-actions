#!/usr/bin/env bash
# Create a 256-bit session token in a private file and print only its SHA-256 digest.
# Usage: new-session-token.sh <token-file>
# Then: gh workflow run <workflow> -f token_sha256="$(new-session-token.sh ~/.ui-token)"
set -euo pipefail
token_file="${1:?Usage: $0 <token-file>}"
umask 077
token="$(openssl rand -hex 32)"
printf '%s\n' "$token" > "$token_file"
chmod 600 "$token_file"
printf '%s' "$token" | openssl dgst -sha256 | awk '{print $NF}'
