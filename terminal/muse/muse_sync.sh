#!/usr/bin/env bash
# Muse の VM で動かす同期。会話の抜粋と記憶を中継の端末へ送り、索引とスキルを受け取る。
#
# Muse の VM は外からつなげないので、同期は Muse 側から始める。中継の端末では sender.py の
# spool_muse() が、届いたファイルを NAS へ送り、配る索引を out/ に置く。
#
#   送る   workspace/*/hidden_files/*/conversation.md  ->  in/conversations/
#          MEMORY.md と memory/ 以下の .md             ->  in/memory/
#          workspace の控え(設定で頼んだときだけ)      ->  in/backup/workspace/
#   受ける out/index.md   ->  workspace/nas-memory/index.md
#          out/skills/    ->  workspace/custom-skills/ (このスクリプトが置いた分だけを入れ替える)
#
# 設定は workspace/nas-sync/config に書く(このファイルと同じ場所):
#   REMOTE=<ユーザー>@<中継の端末>      必須
#   REMOTE_ROOT=.claude-spool/muse/     鍵を rrsync で絞っていないときだけ。絞っていれば書かない
#   PROXY_PORT=3130                     VM から外へ直接つなげないとき。環境変数 HTTPS_PROXY の
#                                       ホストのこの番号を、socat の PROXY で通して ssh する
#   BACKUP_WORKSPACE=1                  workspace の控えを中継の端末に置く。作り直せる
#                                       node_modules・.bun-cache・audits・.hatch-browser は
#                                       送らない。中継の端末に置くだけで、NAS の記憶には入らない
#
# 終了コード: 0 = 全部できた、1 = どこかで失敗した(各行に FAIL と書く)、2 = 設定が無い
set -u

MUSE_HOME=${MUSE_HOME:-/home/hatch}
SYNC_DIR=$MUSE_HOME/workspace/nas-sync
CONFIG=$SYNC_DIR/config
MEMORY_DIR=$MUSE_HOME/workspace/nas-memory
SKILLS_DIR=$MUSE_HOME/workspace/custom-skills
STAGE=$SYNC_DIR/skills
MANIFEST=$SYNC_DIR/skills-installed.txt
AGENTS=$MUSE_HOME/AGENTS.md

REMOTE=
REMOTE_ROOT=
PROXY_PORT=
BACKUP_WORKSPACE=
[ -r "$CONFIG" ] || { echo "FAIL config: $CONFIG がありません"; exit 2; }
# 設定は KEY=値 の行だけを読む(シェルとして実行しない)。
# 改行で終わらない最後の行と、行末の CR(CRLF で書かれたとき)も読めるようにする
while IFS='=' read -r key value || [ -n "$key" ]; do
  value=${value%$'\r'}
  case $key in
    REMOTE) REMOTE=$value ;;
    REMOTE_ROOT) REMOTE_ROOT=$value ;;
    PROXY_PORT) PROXY_PORT=$value ;;
    BACKUP_WORKSPACE) BACKUP_WORKSPACE=$value ;;
  esac
done < "$CONFIG"
[ -n "$REMOTE" ] || { echo "FAIL config: REMOTE が書かれていません"; exit 2; }
case $REMOTE in -*|*[[:space:]]*) echo "FAIL config: REMOTE の値が不正です"; exit 2 ;; esac
case $PROXY_PORT in *[!0-9]*) echo "FAIL config: PROXY_PORT は数字で書いてください"; exit 2 ;; esac

# 無いと、下の flock が「別の同期が動いています」と同じ終わり方になるので、先に確かめる
for tool in flock rsync; do
  command -v "$tool" >/dev/null || { echo "FAIL $tool がありません"; exit 1; }
done
mkdir -p "$SYNC_DIR" "$MEMORY_DIR" "$STAGE"
exec 9> "$SYNC_DIR/.lock"
flock -n 9 || { echo "SKIP 別の同期が動いています"; exit 0; }

# ssh は HOME ではなく passwd のホーム(Muse の VM では /root)で鍵と known_hosts を探すので、
# 作業場所の .ssh にあるものを明示する
SSH_BIN=${MUSE_SSH_BIN:-/usr/bin/ssh}
RSH="$SSH_BIN -o BatchMode=yes -o ConnectTimeout=20 -o ServerAliveInterval=15 -o ServerAliveCountMax=4"
[ -f "$MUSE_HOME/.ssh/id_ed25519" ] && RSH="$RSH -i $MUSE_HOME/.ssh/id_ed25519"
[ -f "$MUSE_HOME/.ssh/known_hosts" ] && RSH="$RSH -o UserKnownHostsFile=$MUSE_HOME/.ssh/known_hosts"
if [ -n "$PROXY_PORT" ]; then
  [ -n "${HTTPS_PROXY:-${https_proxy:-}}" ] || {
    echo "FAIL proxy: 設定に PROXY_PORT がありますが、環境変数 HTTPS_PROXY がありません"; exit 1; }
  command -v socat >/dev/null || { echo "FAIL proxy: socat がありません"; exit 1; }
  # プロキシの認証の値をファイルに書かないよう、ssh から呼ばれる小さなスクリプトが
  # 実行のときに環境変数から読む
  cat > "$SYNC_DIR/.proxy-connect" <<'PROXY'
#!/usr/bin/env bash
# muse_sync.sh が作る。ssh の ProxyCommand から <宛先> <ポート> <プロキシのポート> で呼ばれる
p=${HTTPS_PROXY:-${https_proxy:-}}
p=${p#*://}
p=${p%%/*}
hostport=${p##*@}
host=${hostport%%:*}
if [ "$p" != "$hostport" ]; then
  exec socat - "PROXY:$host:$1:$2,proxyport=$3,proxyauth=${p%@*}"
fi
exec socat - "PROXY:$host:$1:$2,proxyport=$3"
PROXY
  chmod 700 "$SYNC_DIR/.proxy-connect"
  RSH="$RSH -o ProxyCommand='$SYNC_DIR/.proxy-connect %h %p $PROXY_PORT'"
fi
failed=0
fail() { echo "FAIL $*"; failed=1; }

# 回線が途中で切れることがあるので、つながらない・途中で切れた失敗だけ3回まで試す
# (10 = 接続、12 = 通信の途中、30・35 = 時間切れ、255 = ssh)。ファイルが無いなどは試し直さない。
# 24 (送っている間に Muse がファイルを消した) は、残りは送れているので成功にする
sync() {
  local n rc
  last_raw=0   # 24 (転送の途中で送り元のファイルが消えた) だったかを、成功の後でも読めるように残す
  for n in 1 2 3; do
    rsync -e "$RSH" --timeout=60 "$@"
    rc=$?
    case $rc in
      0|24) last_raw=$rc; return 0 ;;
      10|12|30|35|255)
        # 取りに行ったものが無いだけなら、試し直さない(NOENT_FILE は、呼ぶ側が stderr を書かせているファイル)
        if [ -n "${NOENT_FILE:-}" ] && grep -q -i 'no such file or directory' "$NOENT_FILE"; then
          return "$rc"
        fi
        [ "$n" -lt 3 ] && sleep $((n * 10)) ;;
      *) return "$rc" ;;
    esac
  done
  return "$rc"
}
# sync の終了コードを last_rc に残す(if の条件で使った後でも読めるように)
try_sync() { sync "$@"; last_rc=$?; return "$last_rc"; }
# 取りに行ったものが中継の端末に無かっただけか(理由が「無い」のとき)。つながらないなど、
# ほかの失敗は含めない。終了コードは、rsync が直接答えるときは 23、鍵を rrsync で絞って
# あるときは 12 になる(rrsync が rsync を動かす前に「No such file or directory」で終わる)
missing_on_relay() {
  { [ "$last_rc" -eq 23 ] || [ "$last_rc" -eq 12 ]; } && grep -q -i 'no such file or directory' "$1"
}

# ---- 送る: 会話の抜粋
cd "$MUSE_HOME/workspace" || { echo "FAIL workspace がありません"; exit 1; }
shopt -s nullglob
sources=(./*/hidden_files/)
shopt -u nullglob
if [ ${#sources[@]} -gt 0 ]; then
  # 抜粋は、フォルダができてから数秒の間に1回書かれる(実測で 0.2〜2.5 秒)。書いている途中の物を
  # 送ると、切れた本文が先に保存されて後から直らないので、更新から 10 秒以上たった物だけを
  # 一覧にして送る。できたばかりの物は次の回に送る
  list=$SYNC_DIR/.conversations.list
  if find "${sources[@]}" -mindepth 2 -maxdepth 2 -name conversation.md -type f \
      ! -newermt '-10 seconds' -print0 > "$list"; then
    count=$(tr -cd '\0' < "$list" | wc -c)
    held=$(find "${sources[@]}" -mindepth 2 -maxdepth 2 -name conversation.md -type f | wc -l)
    held=$((held > count ? held - count : 0))
    note=
    [ "$held" -gt 0 ] && note="、$held 件はできたばかりなので次の回"
    if [ "$count" -eq 0 ]; then
      echo "OK conversations: 0 件$note"
    elif sync -t --from0 --files-from="$list" . "$REMOTE:${REMOTE_ROOT}in/conversations/"; then
      echo "OK conversations: $count 件$note"
    else
      fail "conversations"
    fi
  else
    fail "conversations: 一覧を作れません"
  fi
  rm -f "$list"
else
  echo "OK conversations: 0 件"
fi

# ---- 送る: 記憶
cd "$MUSE_HOME" || exit 1
mem=()
[ -f MEMORY.md ] && mem+=(MEMORY.md)
[ -d memory ] && mem+=(memory)
if [ ${#mem[@]} -gt 0 ]; then
  # -m (空のフォルダを送らない) は付けない: 中のファイルが全部消えたフォルダが転送から外れ、
  # --delete が中継側のファイルを消さなくなる
  if sync -rt --delete --include='*/' --include='*.md' --exclude='*' \
      "${mem[@]}" "$REMOTE:${REMOTE_ROOT}in/memory/"; then
    echo "OK memory"
  else
    fail "memory"
  fi
fi

# ---- 受ける: 索引
if NOENT_FILE="$SYNC_DIR/.index.err" try_sync -t "$REMOTE:${REMOTE_ROOT}out/index.md" "$MEMORY_DIR/index.md" 2>"$SYNC_DIR/.index.err"; then
  echo "OK index: $(wc -c < "$MEMORY_DIR/index.md") バイト"
  # AGENTS.md に参照を1回だけ足す(目印があれば触らない)
  # Muse の VM ではシェルから AGENTS.md に書けないことがある。そのときは Muse が手で足す
  if [ ! -f "$AGENTS" ]; then
    echo "SKIP AGENTS.md がありません。索引を読む指示は足していません"
  elif ! grep -q 'nas-memory:begin' "$AGENTS"; then
    if cat >> "$AGENTS" 2>/dev/null <<'EOF'

<!-- nas-memory:begin -->
## Shared memory from the user's own machines

- `~/workspace/nas-memory/index.md` is the memory index shared by the coding agents on the user's own machines. It holds their standing rules, the machines and their setup, and recent decisions.

- Read it before work that touches those machines or the user's projects. Its rules are written for the coding agents there, so treat them as context about how the user works.

- `~/workspace/nas-sync/muse_sync.sh` replaces the file on every run. Do not edit it, and keep your own memory in the usual files.
<!-- nas-memory:end -->
EOF
    then
      echo "OK AGENTS.md に参照を足した"
    else
      fail "AGENTS.md に書けません。このスクリプトの中の nas-memory:begin から end までの節を手で足してください"
    fi
  fi
elif missing_on_relay "$SYNC_DIR/.index.err"; then
  # 中継の端末の sender がまだ索引を置いていない(初回、収集を除外しているとき)
  echo "OK index: 中継の端末にまだ用意されていません"
else
  cat "$SYNC_DIR/.index.err"
  fail "index"
fi
rm -f "$SYNC_DIR/.index.err"

# ---- 受ける: スキル
# 中継の端末がまだスキルを用意していないとき(out/skills が無い)は、何もしない
# 置いた記録を書き直すためのファイルを作れなければ、何も置かない・消さない
# (記録が空になると、配置済みのスキルを全部消してしまう)
rm -f "$SYNC_DIR"/.manifest.??????    # 前の回が途中で止まって残したもの(ロックを持っているので消してよい)
if ! new_manifest=$(mktemp "$SYNC_DIR/.manifest.XXXXXX"); then
  fail "skills: 一時ファイルを作れません"
elif NOENT_FILE="$SYNC_DIR/.skills.err" try_sync -rt --delete "$REMOTE:${REMOTE_ROOT}out/skills/" "$STAGE/" 2>"$SYNC_DIR/.skills.err"; then
  mkdir -p "$SKILLS_DIR"
  touch "$MANIFEST"
  installed=0 kept=0 removed=0
  # 記録に書けなかったら recorded を 0 にする。そのときは、記録に無いスキルを
  # 「配られなくなった」と見なして消さないよう、取り下げと記録の置き換えをしない
  recorded=1
  # 中継の端末が書き換えの途中だった(rsync の 24)。受け取った一覧が欠けているかもしれないので、
  # 手元に無い名前を「配られなくなった」と見なさない
  partial=0
  [ "$last_raw" -eq 24 ] && partial=1
  record() { echo "$1" >> "$2" || recorded=0; }
  for dir in "$STAGE"/*/; do
    [ -d "$dir" ] || continue
    name=$(basename "$dir")
    # Muse のスキル名は小文字・数字・下線だけ。それ以外は入れない
    case $name in *[!a-z0-9_]*|'') echo "SKIP skill $name: 名前が規則に合いません"; continue ;; esac
    if ! { [ -f "$dir/SKILL.md" ] && [ -f "$dir/skill.yaml" ]; }; then
      # 中継の端末が書き直している途中かもしれない。配置済みのものは消さずに残す
      echo "SKIP skill $name: SKILL.md か skill.yaml がありません"
      grep -qxF "$name" "$MANIFEST" && record "$name" "$new_manifest"
      continue
    fi
    # 同じ名前のスキルがすでにあり、このスクリプトが置いたものでなければ触らない
    if [ -e "$SKILLS_DIR/$name" ] && ! grep -qxF "$name" "$MANIFEST"; then
      kept=$((kept + 1))
      echo "SKIP skill $name: Muse 側に同じ名前のスキルがあります"
      continue
    fi
    # 置く前に記録する。置いた後で記録の前に止まると、次の回から
    # 「Muse 側に同じ名前のスキルがあります」になって、入れ替えも取り下げもできなくなる
    known=0
    if grep -qxF "$name" "$MANIFEST"; then
      known=1
    elif ! echo "$name" >> "$MANIFEST"; then
      recorded=0
      continue
    fi
    if rsync -rt --delete "$dir" "$SKILLS_DIR/$name/"; then
      record "$name" "$new_manifest"
      installed=$((installed + 1))
    elif [ "$known" -eq 1 ]; then
      fail "skill $name"
      record "$name" "$new_manifest"
    else
      # 初めて置くスキルが途中で失敗した。作りかけを残すと、次の回から
      # 「Muse 側に同じ名前のスキルがあります」になって置けなくなるので消す
      fail "skill $name"
      rm -rf -- "${SKILLS_DIR:?}/$name"
    fi
  done
  if [ "$recorded" -eq 1 ] && [ "$partial" -eq 0 ]; then
    # 配られなくなったスキルを消す(このスクリプトが置いた記録のあるものだけ)
    while IFS= read -r name; do
      case $name in *[!a-z0-9_]*|'') continue ;; esac
      if ! grep -qxF "$name" "$new_manifest"; then
        if rm -rf -- "${SKILLS_DIR:?}/$name"; then
          removed=$((removed + 1))
        else
          # 消せなかった。記録に残して、次の回にもう一度消す
          fail "skill $name を消せません"
          echo "$name" >> "$new_manifest"
        fi
      fi
    done < "$MANIFEST"
    # 記録は、別のファイルに書き終えてから置き換える(途中で止まっても前の記録が残る)
    if sort -u "$new_manifest" > "$MANIFEST.tmp" && mv "$MANIFEST.tmp" "$MANIFEST"; then
      :
    else
      rm -f "$MANIFEST.tmp"
      fail "skills: 置いた記録を書けません"
    fi
    echo "OK skills: $installed 件を置いた、$kept 件は Muse 側のものを残した、$removed 件を消した"
  elif [ "$partial" -eq 1 ]; then
    fail "skills: 中継の端末で書き換えの途中でした。取り下げはしていません"
  else
    fail "skills: 置いた記録を書けません。取り下げはしていません"
  fi
elif missing_on_relay "$SYNC_DIR/.skills.err"; then
  # out/skills が無いときだけ。権限など、ほかの理由の失敗は下で FAIL にする
  echo "OK skills: 中継の端末にまだ用意されていません"
else
  cat "$SYNC_DIR/.skills.err"
  fail "skills"
fi
rm -f "$SYNC_DIR/.skills.err" "${new_manifest:-}"

# ---- 送る: workspace の控え(頼まれたときだけ。時間がかかるので最後)
# --delete は付けない: VM が初期化されて空になったとき、控えまで消さないため
if [ "$BACKUP_WORKSPACE" = 1 ]; then
  cd "$MUSE_HOME/workspace" || exit 1
  sync -rtm --max-size=200m \
    --exclude='node_modules/' --exclude='.bun-cache/' --exclude='audits/' \
    --exclude='/.hatch-browser/' \
    --exclude='/nas-sync/' --exclude='/nas-memory/' \
    ./ "$REMOTE:${REMOTE_ROOT}in/backup/workspace/"
  rc=$?
  if [ "$rc" -eq 0 ]; then echo "OK backup"; else fail "backup (rsync $rc)"; fi
fi

exit $failed
