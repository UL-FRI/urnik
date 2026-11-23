#!/usr/bin/env bash

set -euo pipefail

export PATH="$HOME/.local/bin:$PATH"
port=3775
state_dir="$HOME/.local/state/t3-devcontainer"
log="$state_dir/server.log"

server_ready() {
    curl --noproxy '*' -fsS --max-time 1 \
        "http://127.0.0.1:$port/.well-known/t3/environment" >/dev/null 2>&1
}

if server_ready; then
    exit 0
fi

# T3 may print a one-time pairing link on startup; keep the log private.
umask 077
mkdir -p "$state_dir"
nohup flock --nonblock --close "$state_dir/server.lock" \
    t3 serve --host 127.0.0.1 --port "$port" /workspace \
    </dev/null >>"$log" 2>&1 &

for ((attempt = 0; attempt < 30; attempt++)); do
    if server_ready; then
        printf 'T3 Code is listening on container port %s. Run t3 pair to connect.\n' "$port"
        exit 0
    fi
    sleep 1
done

printf 'T3 Code did not start. Check %s\n' "$log" >&2
exit 1
