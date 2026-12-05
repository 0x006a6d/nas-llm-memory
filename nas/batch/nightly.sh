#!/bin/bash
# 夜間統合バッチ(設計書§6)— NASホストのcronから日次実行
# 実体は nightly.py(VERIFY→ORGANIZE→ENRICH→push)。cron向けにPATHを整えるだけのラッパー。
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

# deploy_nas_batch.sh が nightly.py を同じディレクトリに配置する
# 引数はそのまま渡す(--init-watermark / --backfill-distill N)
SCRIPT_DIR=$(cd -- "$(dirname -- "$0")" && pwd) || exit 1
exec python3 "$SCRIPT_DIR/nightly.py" "$@"
