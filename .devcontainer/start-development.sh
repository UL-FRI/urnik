#!/usr/bin/env bash

set -euo pipefail

export PATH="$HOME/.local/bin:$PATH"
script_dir="$(dirname "$(realpath "${BASH_SOURCE[0]}")")"

bash "$script_dir/install-t3-tools.sh"
bash "$script_dir/start-t3.sh"

exec "$@"
