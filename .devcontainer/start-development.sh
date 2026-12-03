#!/usr/bin/env bash

set -euo pipefail

export PATH="$HOME/.local/bin:$PATH"
script_dir="$(dirname "$(realpath "${BASH_SOURCE[0]}")")"

# T3 Code is optional: never let it keep the app from starting.
if ! { bash "$script_dir/install-t3-tools.sh" && bash "$script_dir/start-t3.sh"; }; then
    printf 'T3 Code is unavailable; starting the app without it.\n' >&2
fi

exec "$@"
