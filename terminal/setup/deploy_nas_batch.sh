#!/bin/bash
# NASバッチスクリプトの配置(NAS上で実行)
# リポジトリの nas/batch/ を /volume2/claude-system/batch/ にコピーして実行権限を付ける
set -eu

REPO_DIR="${1:-$HOME/nas-llm-memory}"
SRC="$REPO_DIR/nas/batch"
DEST="/volume2/claude-system/batch"

mkdir -p "$DEST"
# 動作中のスクリプトを上書きすると、bash が続きを新しい中身から読んで壊れる。別名で置いてから入れ替える
for f in nightly.sh nightly_chain.sh run_batch.sh backup.sh \
         nightly.py ringi.py kanribo.py purge.py compact.py edges_backfill.py skill_scout.py rule.py; do
    cp "$SRC/$f" "$DEST/.$f.new"
    case "$f" in *.sh) chmod +x "$DEST/.$f.new" ;; esac
    mv -f "$DEST/.$f.new" "$DEST/$f"
done
# crontab.txt の NAS_USER プレースホルダーは実行ユーザーで展開して配置する
sed "s|NAS_USER|$(id -un)|g" "$SRC/crontab.txt" > "$DEST/crontab.txt"
# バッチ共通設定は配置先ローカルの設定ファイル: 無いときだけ例から作り、既存は上書きしない
[ -f "$DEST/config.json" ] || cp "$SRC/config.example.json" "$DEST/config.json"
echo "deployed to $DEST"
