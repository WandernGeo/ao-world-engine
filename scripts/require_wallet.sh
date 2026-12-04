#!/bin/sh
# Resolve WALLET_PATH for deploy scripts. Source this; do not execute it.
# Uses WALLET_PATH when set, otherwise ./wallet.json next to the repo root.

resolve_wallet() {
    script_dir="$1"
    if [ -n "${WALLET_PATH:-}" ]; then
        return 0
    fi
    if [ -f "$script_dir/../wallet.json" ]; then
        WALLET_PATH="$script_dir/../wallet.json"
        return 0
    fi
    echo "WALLET_PATH is required. Set it to your Arweave JWK file. See .env.example." >&2
    exit 1
}
