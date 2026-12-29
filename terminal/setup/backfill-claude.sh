#!/bin/bash
# 初回データ移行(追補設計書§1): 過去のClaude Codeトランスクリプトとauto memoryを
# 定常経路に載せる。各端末で一度だけ実行する。トランスクリプトは、sender が読む印
# (~/.claude-spool/claude-live/)を置くだけで、auto memoryはローカルスプールに書き出す。
#
# - ネットワークには触らない。送信は通常のsenderに任せる
# - 再実行しても無害: event_idは内容位置から決定的に生成され、ingest側の
#   UNIQUE(event_id) / UNIQUE(session_id, message_uuid) が重複を吸収する
# - Claude Codeのローカル保持期間で古いセッションは消えるため、稼働開始の最初期に実行する
set -euo pipefail

BACKFILL_CONFIG_DIR="$(cd -- "$(dirname -- "$0")/.." && pwd)" || exit 1
export BACKFILL_CONFIG_DIR

# 動くpython3を使う(存在するだけの壊れた python3 を掴まない。find_python.sh 参照)
. "$BACKFILL_CONFIG_DIR/hooks/find_python.sh"
PY=$(find_python) || { echo "ERROR: 動く python3 が見つかりません" >&2; exit 1; }

exec "$PY" - <<'PYEOF'
import hashlib
import json
import os
import socket
import subprocess
import sys
import time
from pathlib import Path

sys.path.insert(0, os.path.join(os.environ["BACKFILL_CONFIG_DIR"], "hooks"))
import exclude

SPOOL = Path.home() / ".claude-spool" / "pending"
LIVE = Path.home() / ".claude-spool" / "claude-live"
PROJECTS = Path.home() / ".claude" / "projects"
DEVICE = socket.gethostname()
EXCLUDES = exclude.load_entries(
    Path(os.environ["BACKFILL_CONFIG_DIR"]) / "sync-exclude.txt")


def iso(ts):
    t = time.localtime(ts)
    s = time.strftime("%Y-%m-%dT%H:%M:%S%z", t)
    return s[:-2] + ":" + s[-2:]


def git_remote(cwd):
    try:
        r = subprocess.run(["git", "-C", cwd, "remote", "get-url", "origin"],
                           capture_output=True, text=True, timeout=5)
        out = r.stdout.strip()
        return out if r.returncode == 0 and out else None
    except Exception:
        return None


def event_id(kind, path, mtime):
    # 決定的なID: 再実行時に同じスプール名/同じevent_idになり、二重投入されない
    h = hashlib.sha1(f"{DEVICE}:{kind}:{path}:{int(mtime)}".encode()).hexdigest()
    return f"backfill-{h}"


def spool(payload, name):
    SPOOL.mkdir(parents=True, exist_ok=True)
    tmp = SPOOL / (name + ".tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    tmp.rename(SPOOL / name)


def main():
    if not PROJECTS.exists():
        print(f"{PROJECTS} がありません。この端末に移行対象はありません")
        return
    n_t = n_m = n_skip = 0
    for proj_dir in sorted(PROJECTS.iterdir()):
        if not proj_dir.is_dir():
            continue
        proj_cwd = proj_remote = None  # このプロジェクトの実cwd(auto memoryで使う)

        # --- 過去トランスクリプト
        for jl in sorted(proj_dir.glob("*.jsonl")):
            # project_keyはディレクトリ名(復元が曖昧)ではなくJSONL内のcwdから解決する(§1)
            cwd = session_id = None
            try:
                with open(jl, encoding="utf-8", errors="replace") as h:
                    for line in h:       # 数GBになりうるので、分かったところで読むのをやめる
                        try:
                            obj = json.loads(line)
                            cwd = cwd or obj.get("cwd")
                            session_id = session_id or obj.get("sessionId")
                        except Exception:
                            continue
                        if cwd and session_id:
                            break
            except OSError:
                n_skip += 1
                continue
            if not cwd and not session_id:
                n_skip += 1  # パース可能な行が無い
                continue
            remote = git_remote(cwd) if cwd and Path(cwd).is_dir() else None
            if cwd and not proj_cwd:
                proj_cwd, proj_remote = cwd, remote
            # 収集除外(設計書§8.3)
            if exclude.is_excluded(
                    EXCLUDES,
                    project_key=exclude.normalize_project_key(remote, cwd),
                    project_dir=cwd,
                    munged_dir=proj_dir.name if not cwd else None):
                n_skip += 1
                continue
            # 印だけを置く。中身は sender が、画像を除き、分けて送る(sender.py spool_claude)。
            # 送らないと決めた会話(.off)と、もう印のある会話には触れない
            mark = LIVE / f"{jl.stem}.json"
            if mark.exists() or mark.with_suffix(".off").exists():
                n_skip += 1
                continue
            LIVE.mkdir(parents=True, exist_ok=True)
            tmp = mark.with_suffix(".tmp")
            tmp.write_text(json.dumps({
                "transcript_path": str(jl), "project_dir": cwd,
                "git_remote_url": remote, "git_branch": None,
            }, ensure_ascii=False), encoding="utf-8")
            tmp.rename(mark)
            n_t += 1

        # --- auto memory
        # 収集除外(設計書§8.3): transcriptから解決した実cwdで正確に判定し、
        # 解決できないプロジェクトのみmunged名のフォールバック判定
        if proj_cwd:
            mem_excluded = exclude.is_excluded(
                EXCLUDES,
                project_key=exclude.normalize_project_key(proj_remote, proj_cwd),
                project_dir=proj_cwd)
        else:
            mem_excluded = exclude.is_excluded(EXCLUDES, munged_dir=proj_dir.name)
        for md in proj_dir.glob("memory/**/*.md"):
            if mem_excluded:
                n_skip += 1
                continue
            try:
                mtime = md.stat().st_mtime
                content = md.read_text(errors="replace")
            except Exception:
                n_skip += 1
                continue
            eid = event_id("auto_memory", md, mtime)
            spool({
                "device": DEVICE,
                "kind": "auto_memory",
                "agent": "claude-code",
                "event_id": eid,
                # 実cwdが解決できればtranscriptと同じproject_keyに正規化される
                "project_dir": proj_cwd or proj_dir.name,
                "git_remote_url": proj_remote,
                "file_path": str(md),
                "content": content,
                "file_mtime": iso(mtime),
                "captured_at": iso(time.time()),
                "backfill": True,
            }, f"{eid}.json")
            n_m += 1

    print(f"backfill spooled: transcripts={n_t} memories={n_m} skipped={n_skip}")
    print("送信はsenderが行います(次のSessionStart、または hooks/sender.py を手動実行)")


main()
PYEOF
