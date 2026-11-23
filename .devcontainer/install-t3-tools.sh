#!/usr/bin/env bash

set -euo pipefail

export PATH="$HOME/.local/bin:$PATH"

if ! command -v t3 >/dev/null; then
    curl -fsSL --retry 3 https://t3.codes/install.sh | sh
fi
if ! command -v claude >/dev/null; then
    curl -fsSL --retry 3 https://claude.ai/install.sh | bash -s stable
fi
if ! command -v codex >/dev/null; then
    curl -fsSL --retry 3 https://chatgpt.com/codex/install.sh | CODEX_NON_INTERACTIVE=1 sh
fi

t3 --version
claude --version
codex --version
