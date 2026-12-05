#!/bin/bash
# 夜間バッチ共通ラッパー — cronの素のPATH(/usr/bin:/bin)にはclaude(nvmのnode配下)が無く、
# python3を直接起動したバッチはask_claudeでFileNotFoundErrorになる(edges.logで実証)。
# nightly.shと同じPATH組み立てでbatch/配下のスクリプトを起動する。
# usage: run_batch.sh <スクリプト名(拡張子なし)> [引数...]
set -u

export HOME="${HOME:-/volume1/homes/NAS_USER}"
export PATH="$HOME/.local/bin:$HOME/.nvm/versions/node/current/bin:/usr/bin:/bin"
# nvmのnodeを解決(claudeのshimが必要とする)
if [ -d "$HOME/.nvm/versions/node" ]; then
    NODE_BIN=$(ls -d "$HOME"/.nvm/versions/node/*/bin 2>/dev/null | sort -V | tail -1)
    [ -n "$NODE_BIN" ] && export PATH="$NODE_BIN:$PATH"
fi

# claude CLI の認証: 長期トークン(claude setup-token で発行)をファイルから環境変数へ渡す。
# 対話ログインの資格情報は期限が来ると更新できず、無人のバッチが全部失敗する(2026-11-04〜12-05)。
# ファイルが無ければ何もしない(従来どおりログイン済みの資格情報を使う)。
CLAUDE_TOKEN_FILE="${CLAUDE_TOKEN_FILE:-/volume2/claude-system/batch/secrets/claude_oauth_token}"
if [ -r "$CLAUDE_TOKEN_FILE" ]; then
    CLAUDE_TOKEN_VALUE=$(tr -d " \r\n" < "$CLAUDE_TOKEN_FILE")
    [ -n "$CLAUDE_TOKEN_VALUE" ] && export CLAUDE_CODE_OAUTH_TOKEN="$CLAUDE_TOKEN_VALUE"
    unset CLAUDE_TOKEN_VALUE
fi

SCRIPT_DIR=$(cd -- "$(dirname -- "$0")" && pwd) || exit 1
NAME="$1"
shift
exec python3 "$SCRIPT_DIR/$NAME.py" "$@"
