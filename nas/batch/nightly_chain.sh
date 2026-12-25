#!/bin/bash
# 夜間の処理を1本の列で流す(cronから日次実行)。
# どの処理も .nightly.lock を非ブロッキングで取り合うため、時刻で分けると、
# 前の処理が延びた日に後ろの処理が欠ける。前が失敗しても後ろは流す。
# - nightly:     会話から事実を取り出し、索引を作る
# - backfill:    初回移行の過去分(全プロジェクトが完了していれば何もしない)
# - edges:       補足関係(fact_edges)の付与
# - skill_scout: スキル候補の発掘
# - compact:     似た事実の統合(日曜だけ)
set -u

SCRIPT_DIR=$(cd -- "$(dirname -- "$0")" && pwd) || exit 1
cd "$SCRIPT_DIR" || exit 1

# 前の日の列がまだ動いていたら、割り込まずに今日の分を見送る
exec 9> "$SCRIPT_DIR/.nightly_chain.lock"
if ! flock -n 9; then
    echo "$(date '+%F %T') nightly_chain: 前の回がまだ動いているため見送り" >> nightly.log
    exit 0
fi

WEEKDAY=$(date +%u)   # 列の途中で日付が変わっても、始めた日の曜日で決める
./nightly.sh >> nightly.log 2>&1 9>&-
./nightly.sh --backfill-distill 2 >> backfill.log 2>&1 9>&-
./run_batch.sh edges_backfill --yes >> edges.log 2>&1 9>&-
./run_batch.sh skill_scout >> skill_scout.log 2>&1 9>&-
if [ "$WEEKDAY" = 7 ]; then
    ./run_batch.sh compact --yes >> compact.log 2>&1 9>&-
fi
exit 0
