# nas-llm-memory

家庭内 NAS を中継点にして、複数端末の LLM エージェントのセッション記録を集約し、夜間バッチで「事実」に蒸留して全端末に配り直す記憶同期システム。

端末 A で学んだことが、翌朝には端末 B のセッションに載っている、を受け入れ基準として構築した。

## 構成

```text
[各端末 (Mac / WSL2)]
  SessionStart hook → ~/.claude-spool/claude-live/ に、送ってよい会話の印を置く
  sender → 印のある会話の増えた分を ~/.claude-spool/pending/ に書き出す
  sender (SessionStart hook + 1時間おき cron/launchd) → NAS へ POST
  SessionStart hook と sender の定期実行 → ~/claude-config を git pull --ff-only

[NAS]
  ingest API   : FastAPI (Docker), 自己署名 TLS + Bearer 認証, 受信時に秘密情報を正規表現マスク
  PostgreSQL   : 17 + PGroonga (Docker)
  設定リポジトリ : claude-config.git (bare)。skills / hooks / memory index を全端末に配布
  夜間バッチ    : cron → nightly.py (VERIFY → ORGANIZE → ENRICH → git push)
  バックアップ  : cron → pg_dump (直近14日 + 月次保持)
```

## ディレクトリ

- `terminal/` — 端末側。hooks (spool_write.py / sender.py / session_start.sh)、setup.sh、settings.json のテンプレート、sync-exclude.txt (収集除外リスト)、muse (Muse の VM で動かす同期と、書き出しの取り込み)
- `nas/` — NAS 側。ingest API (FastAPI + スキーマ SQL)、docker-compose、夜間バッチ、バックアップ、purge、crontab

## データの流れ

1. Claude Code のセッションが始まると SessionStart hook が会話に印を置き、sender が1時間おきに、印のある会話の増えた分をローカルスプールに書く。会話を開いたまま端末が止まっても、次に sender が動いたときに続きから送る
   - 画像などの base64 は送らず、ハッシュだけを残す。サブエージェントの会話は送らない
   - 印の無い会話 (この仕組みを入れる前に始めたもの) は、これまでどおり終了時に SessionEnd hook が書き出す
2. sender がスプールの未送信分を ingest API に POST する。at-least-once 送達で、重複は DB 側の `UNIQUE(session_id, message_uuid)` が吸収する
   - ingest が受け付けないファイルは `~/.claude-spool/rejected/` へ移し (理由は `rejected.log`)、残りの送信を続ける。100MB を超える会話は行の区切りで分けて送る
3. ingest は正規表現 (`ingest/redact_patterns.json`) で API キーや秘密鍵をマスクしてから保存する
4. 夜間バッチが `claude -p` で生ログから事実を抽出し、検証を通ったものを facts 層に入れ、プロジェクト別の memory index (Markdown) を生成して設定リポジトリに push する
   - 1 回で処理するのは 10,000 ターンまでで、残りは次の回が続きから処理する (後回しの範囲ややり直しがあれば、最大 2,500 ターンの範囲を1つ、上限を超えても処理する)。事実の新旧は、登録した日時ではなく根拠になった会話の日時で決める
   - `batch/config.json` の `engine`・`endpoint`・`roles.verify` で、事実の取り出しだけを OpenAI 互換のローカルのサーバーに回せる。`push` を false にすると、索引を配布せず `batch/index-unpublished/` に置く (項目の説明は `nas/batch/config.example.json`)
   - ユーザーの指示などの決まりは、印を付けた事実として `batch/rule.py` で登録する。要約に通さず、索引の先頭に文面のまま載せる。`index.md` は直接書かない (使い方は `rule.py` の冒頭)
5. 各端末は Claude Code のセッション開始時と、1時間おきの sender の実行時に git pull で index を受け取る。pull の後には、フックの設定 (hooks_apply.py) とプロジェクトの登録 (routing_apply.py) も適用する。NAS 自身は夜間バッチが同じ clone にコミットするので、定期実行では pull しない (origin がローカルのパスかどうかで見分けるので、NAS では `ssh://` ではなくパスで clone する)。全体の index は `~/.claude/CLAUDE.md` の @import で、プロジェクト別の index は登録したプロジェクトの `AGENTS.md` で注入する

## DB スキーマ (claude_memory)

- `raw_payloads` — 受信生データ (マスク済み)。パース失敗時の保険
- `turns` — 生ログ層。append-only
- `auto_memory_snapshots` — Claude Code の auto memory ファイルのスナップショット
- `facts` — 事実層。UPDATE せず `replaces` で系譜管理し、`current_facts` ビューが現在有効な事実を返す。類似 fact は週次の `batch/compact.py` が統合する (統合 fact が新しい側を `replaces`、古い側に `retired_by` を刻む。削除なしで系譜は双方向に追える)
- `batch_runs` — バッチ実行記録 + watermark
- `drafts` / `draft_log` / `draft_facts` — 起案・決裁ワークフローの書庫 (起案文書・回議録・登載 facts の紐付け。下記参照)

## 起案・決裁ワークフロー (公文書方式)

夜間バッチの判断を自治体の公文書の起案・回議・決裁になぞらえて構成できる。`batch/config.json` の `ringi.enabled` で切り替える (falsy なら従来パイプラインのまま)。前提スキーマは `012_ringi.sql` と `002_pgroonga.sql` の両方で、いずれかが未適用なら `enabled` を立てても従来経路で動く (バッチが WARN を出す)。

- 専決規程 — 役割ごとに担当モデルを分掌する。`roles.kian` = 起案 (turns から事実候補を調べ上げる係員)、`roles.shinsa` = 審査 (既存 facts と照合する課長。軽易案件はここで専決)、`roles.kessai` = 決裁 (部長。既存 fact の置換・撤回・矛盾疑いの上申案件のみ)、`roles.enrich` = index 生成。上申するかどうかはコード側の機械判定で、モデルの裁量にしない
- 起案文書 — facts 登載・index 改定・skill 登載の判断を 1 件ずつ伺い文 (「下記のとおり登載してよろしいか」+ 別記) 付きの文書として起票し、年度別連番の文書番号を採番して `drafts` に保存する。処理履歴は回議録 (`draft_log`) に残る
- 差し戻し — 全階層共通で「メモを付与して前の担当者に戻す」。審査→起案者 (内容不備の補正指示、上限往復数超過で廃案)、決裁→審査 (再判定)、人間の後閲→決裁者 (翌晩の便で再審理し、是正の saishinri 文書を起票する)
- 未決繰越 — 決裁者の応答が形式不一致で決裁が付かない案件は、承認 (未レビューの置換が通る) にも否決 (watermark が進むので候補が二度と起票されない) にも倒さず、**未決**の文書として `pending_decision` のまま残す。まず 1 件ずつ問い直し、それでも決まらなければ翌晩の便が payload (候補本文と審査判定) から再審理する。決まった案件から順に施行し、残りは繰越を重ねて `ringi.max_miketsu_nights` (既定 3 晩) を超えたら廃案にする
- 後閲 — バッチは無人で施行まで進み (代決)、人間は dashboard の決裁・後閲タブで事後確認する。後閲印または差し戻し。skill の施行 (skills/ 本体への登載 = 全端末配布) だけは人間の後閲印を施行条件とする (`ringi.skill_auto_execute` で解除可)
- 試行 (第 1 期) — `ringi.trial` または `nightly.py --trial` で、起案候補モデル (`ringi.trial_models`) を本番 run の内側で並行実行し、審査モデルの突合で拾い漏れ率・誤拾い率を `batch/trial/summary.md` に実測する。facts には入れない。数晩の実測で `roles.kian` を決めてから `enabled` を入れる想定。所要時間は `ringi.trial_budget_min` (既定 25 分) で打ち止めし、04:00 チェーンの欠測を防ぐ (見送り・切り落とし分は突合表に記録される)

適用は 2 段階: コードを deploy しても `enabled` が立つまで挙動は変わらないので、先に配置して従来動作を確認してから config を切り替える。専決規程 (roles と主要フラグ) は dashboard の決裁・後閲タブからも変更できる (翌晩から反映)。

## 整理と管理簿 (公文書管理法5〜7条)

収集した記録は、分類・名称・保存期間・保存期間の満了する日・満了時の措置を与えて「行政文書ファイル」(集合物) にまとめ、管理簿に載せる (整理)。措置は満了より前に決めておく (レコードスケジュール)。

- 集合物の単位 — `(大分類, 中分類 = project_key, 期間)`。個々の行に保存期間を持たせない (法5条の「一の集合物にまとめる」に合わせ、廃棄・移管も集合物単位で行う)
- 期間の切り方 — 保存期間が年単位なら**年度** (4/1 区切り)、日単位なら**月**。日単位を年度でまとめると、その年度に行が入り続ける限り満了しないため月で締める
- 満了する日 — 年度起算は「作成年度の翌年度初めから N 年」= (年度+1+N)/3/31、日起算は「その月の末日から N 日」
- 標準文書保存期間基準 — `retention_rules` テーブルが規程の正 (大分類 → 保存期間・満了時の措置・施行ゲート)。`enabled` で 1 分類ずつ適用する。初期値は raw_payloads 90日 / turns 3年 / auto_memory 1年 / facts 常用 / drafts 10年で移管 / messages 1年 / batch_runs 3年
- 管理簿 — `record_files`。dashboard の「管理簿」タブが分類・名称・保存期間・満了する日・措置・件数・保存場所・状態を表示する (閲覧のみ。操作は夜間バッチと決裁・後閲タブ)
- どのテーブルをどう束ねるかは `batch/kanribo.py` の `SOURCES` が正で、規程 (015 の初期値) との一致は `tests/test_kanribo.py` が検査する

整理は夜間バッチの run 冒頭で行う (`seiri()`)。既存のパイプラインには触れず、失敗しても本体へ波及させない。

満了したファイルは措置に従って処理する。廃棄は必ず起案文書 (廃棄伺い) を通し、審査・決裁を経てから施行する。現用 facts の根拠になっている turns、watermark を持つ最新の成功 run、raw_payloads の受信証跡は保存期間が満了しても残す。施行の条件 (決裁で施行 / 人間の後閲印が条件) は分類ごとに規程で定める。運用の全体は `docs/bunsho-kanri.md` (文書管理規程) にまとめてある。

## 運用して踏んだ罠と対策 (実装済み)

1. 自己増殖ループ。バッチ自身の `claude -p` セッションが SessionEnd hook で収集されてしまう。バッチは `CLAUDE_SPOOL_SKIP=1` を付けて claude を起動し、spool_write.py は印を置かず、書き出しもしない
2. 捏造の事実化。ツール無効の `claude -p` はツール実行結果をでっち上げることがある。VERIFY プロンプトで「assistant の主張は `[tool_result]` の裏付けが無い限り verified=false」を強制する
3. UGOS (UGREEN NAS) のファイル転送制限。rsync/scp/sftp がラッパーでパス制限されるため、転送は `tar | ssh` か `ssh 'cat > file'` で行う

## セットアップ概要

NAS 側: `nas/` を配置し、`ingest/secrets/` に `api_token` と `db_password` を置き (600)、`ingest/gen_tls_cert.sh <NASのIP>` で TLS 証明書を生成、`nas/.env` に `INGEST_BIND_IP=<NASのLAN IP>` と `INGEST_UID=<secrets の所有 uid (通常 id -u)>` を書いてから `docker compose up -d`。スキーマは番号順に適用する (`002_pgroonga.sql` は PGroonga で全文検索する場合のみ):

```bash
cd nas
for f in ingest/schema/001_init.sql ingest/schema/003_p2.sql \
         ingest/schema/004_event_id.sql ingest/schema/005_backfill.sql \
         ingest/schema/006_agent.sql ingest/schema/007_originator.sql \
         ingest/schema/008_reader.sql ingest/schema/009_edges.sql \
         ingest/schema/010_messages.sql ingest/schema/011_retired.sql \
         ingest/schema/012_ringi.sql ingest/schema/013_ringi_fixup.sql \
         ingest/schema/014_miketsu.sql ingest/schema/015_kanribo.sql \
         ingest/schema/016_flags.sql ingest/schema/017_genpon.sql \
         ingest/schema/018_shakuran.sql ingest/schema/019_kessai_gate.sql \
         ingest/schema/020_observed_retry.sql ingest/schema/021_rules.sql; do
  docker compose exec -T db psql -U claude -d claude_memory -v ON_ERROR_STOP=1 -f - < "$f"
done
```

cron は `nas/batch/crontab.txt` を参考に登録する (配置は `terminal/setup/deploy_nas_batch.sh`)。

端末側:

```bash
git clone ssh://NAS_USER@NAS_IP/volume2/claude-system/repos/claude-config.git ~/claude-config
# NAS 自身では、ssh:// ではなくパスで clone する (定期実行の pull から外す目印になる)
#   git clone /volume2/claude-system/repos/claude-config.git ~/claude-config
NAS_IP=<NASのIP> ~/claude-config/setup/setup.sh
```

setup.sh は冪等で、skills の symlink、settings.json への hooks マージ、スプール設定、sender の定期実行登録 (macOS は launchd、Linux は cron)、ユーザーレベル CLAUDE.md への index @import を行う。

## 収集除外 (オプトアウト)

同期・収集したくないプロジェクトは claude-config リポジトリ直下の `sync-exclude.txt` に書く (1 回の編集で全端末に配布される)。書式は project_key の完全一致か、`~/private/**` のようなパス glob。三重に効く:

1. 端末側 — hook / sender (Codex rollout 走査含む) / backfill がスプールに書かない (データが端末の外に出ない)
2. NAS 側 — ingest API も同リストを読み、該当 POST を保存せず捨てる (古い端末や設定ミスからの漏れ止め)。docker-compose が claude-config clone を読み取り専用マウントする (`nas/.env` の `CLAUDE_CONFIG_DIR`)
3. 配布側 — turns が無いため index も生成されない

一時的にセッション単位で止めるには `NAS_MEMORY_DISABLE=1` を立てて起動する (Claude Code のみ。一度でもこれで動かした会話は、あとで普通に再開しても送らない。ただし `--fork-session` で分けた会話は別の会話として扱う。Codex は hook を使わず sender の走査で収集されるため対象外 — Codex を止めるには sync-exclude.txt に書く)。収集済みデータの事後除外は NAS 上で `python3 /volume2/claude-system/batch/purge.py --project <key>` (件数を表示して確認後、turns / raw_payloads / auto_memory_snapshots / facts / 配布済み index を削除し、purge.log に記録する)。

## Codex CLI 対応

OpenAI Codex CLI のセッションも同じ経路に載る (`docs` の追補設計):

- 収集 — sender が `~/.codex/sessions/**/rollout-*.jsonl` を走査し、未送信分をスプールに包んで送る (hook 不要。mtime 5 分未満の書きかけは次回に回す)。rollout は append-only なので**増分送信**: 送信済み行数を `~/.claude-spool/codex-sent.jsonl` に記録し、新しい完全行だけを `line_offset` 付き・8MB チャンクで送る。常駐セッションの巨大 rollout (実測 100MB 級) を成長のたびに全量再送しない
- 蒸留 — ingest が rollout を `agent='codex'` の turns に正規化 (role は user/assistant/tool へ写像、reasoning は暗号化のため対象外、ID は行番号から決定的に生成 = 再送で重複しない)。夜間バッチはエージェントを問わず同じ facts 層に蒸留する
- 端末ごとの環境 — NAS の `batch/config.json` に `devices` を書くと、夜間バッチが general index から端末ごとの節を `memory/general/devices/<tag>.md` に分ける。各端末は共通の index と、hostname が一致した自分のファイルだけを読む (Claude Code は `~/.claude/CLAUDE.md` の `@import`、Codex・agy・Hermes は index の中の、端末ごとの環境の案内の次に入れる)。どれとも一致しない端末は全部を読む。Muse には共通の index だけを渡す
- 配布 — sender が general index を `~/.codex/AGENTS.md` のマーカー区切り管理セクション (`nas-memory:begin/end`) に展開する。手書き本文には触れない
- agy (Antigravity CLI) への配布 — 同じ general index を `~/.gemini/config/AGENTS.md` と `~/.gemini/config/GEMINI.md` の管理セクションに分けて展開する (agy は1ファイルを 24,000 バイトで切り捨てるため)。`~/.gemini/config` が無い端末では何もしない
- agy のフック — `terminal/hooks/agy_hook_bridge.py` が、Claude Code の settings.json に書いた command フックと、有効なプラグインの command フック (PreToolUse / UserPromptSubmit / Stop) を agy のフックとして動かす。agy に発言時のイベントは無いので、UserPromptSubmit は PreInvocation の 1 回目で代用する。sender が実行のたびに `~/.gemini/config/hooks.json` へ登録する (端末ごと、登録済みなら何もしない)。道具の名前と引数、会話の記録は Claude Code の形に直して渡す
- Hermes Agent への配布 — 同じ general index を `~/.hermes/SOUL.md` の管理セクションに展開する。`SOUL.md` が無い端末では何もしない
- Hermes Agent のフック — `terminal/hooks/hermes_hook_bridge.py` が、Claude Code の settings.json に書いた command フックと、有効なプラグインの command フック (PreToolUse / UserPromptSubmit / Stop) を Hermes の shell hooks (pre_tool_call / pre_llm_call / pre_verify) として動かす。sender が `~/.hermes/config.yaml` と承認の一覧へ登録する。pre_verify はコードを書き換えた番でしか呼ばれないので、それ以外の返答では Stop のフックは動かない
- Codex のフック — `terminal/hooks/codex_hook_bridge.py` が、同じフック (PreToolUse / PostToolUse / UserPromptSubmit / Stop) を Codex のフックとして動かす。`~/.codex/hooks.json` の各イベントの末尾に登録し、利用者が Codex の `/hooks` で信頼するまでは動かない。`hooks-manifest.json` に codex 向けの項目が残っている間は、同じフックが 2 回動き、`hooks_apply.py` が項目を書き直すと並びが変わって信頼し直しになる。そのため、manifest から codex 向けの項目が無くなり、`hooks_apply.py` が書いた項目が `~/.codex/hooks.json` からも消えるまで (どちらかを確かめられないときも) sender は橋渡しを登録しない。manifest を置いていない端末は、項目が無いのと同じに扱う。manifest の場所は `hooks_apply.py` と同じ決め方で、環境変数 `HOOKS_MANIFEST`、無ければ `hooks_apply.py` の隣。登録した後に codex 向けの項目が戻ったときは、橋渡しは外さず、2 回動くことをエラーに出す。`hooks-manifest.json` で claude 向けだけにしたフックも、橋渡しを通して Codex で動く。Claude Code と同じフックを全部動かすのが目的なので、意図した動きで、agy と Hermes の橋渡しも同じ。対応の外: Codex がシェルの中で `apply_patch` を呼ぶと、Bash の 1 件として扱うので、Write・Edit 向けのフックは動かない。manifest を確かめてから橋渡しを登録するまでの間に `hooks_apply.py` が codex 向けの項目を書くと、同じフックが 2 回動く。manifest に codex 向けの項目を足すときは、橋渡しとの重なりに注意する
- ペインの状態 — Claude Code の設定に `agent-state-hook` (tmux のペインの状態を書くフック。`…/agent-state-hook claude` の形) の登録があれば、Codex と agy の橋渡しが、同じスクリプトを引数 `codex`・`agy` で動かして状態を書く。登録が 1 つも無い端末では書かない。スクリプトの場所はその登録から取る。`TMUX_PANE` を渡すのはこのときだけで、ほかのフックには渡さない。Codex は PreToolUse・PostToolUse・UserPromptSubmit・Stop・SessionStart・SessionEnd・PermissionRequest・SubagentStop・Interrupt、agy は SessionStart・PreInvocation の 1 回目・PreToolUse・PostToolUse・Stop で書く (Codex の後ろの 5 つと、agy の SessionStart・PostToolUse は、状態を書くためだけに登録する)。Codex の Interrupt (利用者の中断) は、待ちに戻すために Stop として渡す。Stop は、どのフックも続けさせなかったときだけ書く。UserPromptSubmit は、ほかのフックを待たずに作業中と書く。フックが発言を拒否したとき、Codex は Stop を送らないので、橋渡しが待ちに戻す (agy は Stop を送るので、それで戻る)。agy の子の会話と、Claude Code の中から起動されたとき (`CLAUDECODE` がある) は書かない。状態のフックが失敗しても、5 秒 (SessionEnd と Interrupt は 2 秒) で終わらなくても、ほかのフックの結果は変わらない。Codex の `hooks.json` に別に書かれた `…/agent-state-hook codex` の項目が 1 つでも残っている間は、二重に書かないよう、Codex の橋渡しは状態を書かない (`hooks.json` を読めないときと、状態を書く時間の上限までに読み終わらないときも書かない。ほかのフックは続ける)。定期実行の登録は、この項目を外さず、並びも変えない。橋渡しに任せるときは、手で次の順に行う。(1) Codex の `hooks.json` に登録されている `codex_hook_bridge.py` を、Codex を起動するのと同じ環境のシェルで `--replace-state-entries` を付けて動かす (Claude Code の中では外さない)。登録済みの橋渡しが状態を書く版で、`agent-state-hook` のスクリプトを実行でき、いま書けると確かめられなければ、外さずに理由を出す。書き換えるのは `CODEX_HOME` の中の `hooks.json` で、`CODEX_HOME` が無ければ `~/.codex` の中のもの (手動の `--register` も同じ)。(2) Codex を起動し直し、`/hooks` で信頼し直す。項目の並びが変わるので、信頼し直すまで、道具を止めるフックも含めて橋渡しのフックは動かない。外した後に書くかどうかは、Codex を動かす環境の `AGY_BRIDGE_SKIP` で決まる。外すときの環境に無かった式が Codex の環境にあり、`agent-state-hook` に一致すると、状態は書かれない。sender の定期実行 (cron) からの登録は、`CODEX_HOME` の有無に関係なく `~/.codex/hooks.json` に行う。`CODEX_HOME` で別の場所を使う端末では、その環境のシェルで `codex_hook_bridge.py --register` を手で動かして登録する。Codex を `--no-daemon` なしで起動すると、フックは共有の常駐サーバーの中で動き、ペインの番号が渡らないので、状態は書かれない (別に書かれた項目でも同じ)。agy 1.6.4 には承認と終了のイベントが無いので、承認待ちは作業中のままになり、agy を終えても状態のファイルは残る。Hermes は、フックが常駐の gateway の中で動いてペインの番号が渡らないので、状態を書かない。対応の外: Claude Code の中から起動されたかは `CLAUDECODE` の有無だけで決め、ペインの持ち主は確かめない。Codex か agy の中から別のエージェント (agy・`codex exec` など) を起動すると、親のペインの状態が子の状態で上書きされる。tmux のサーバーを Claude Code の中から起動すると、全部のペインに `CLAUDECODE` が渡るので、Codex と agy の橋渡しはどのペインの状態も書かない。この環境では `--replace-state-entries` も項目を外さない。別に書かれた項目として見つけるのは、`hooks.json` にある「スクリプト codex」の 2 語の形だけで、Codex の `config.toml` の `[hooks]` に書いた登録と、`env A=1 …/agent-state-hook codex` のような形の登録は見つけられず、橋渡しと両方が状態を書く。agy で Stop のフックの途中に中断すると、待ちの状態が書かれず、作業中のまま残る。Codex のターンの途中に送った 2 件以上の発言がまとめて処理され、先の発言が通って最後の発言をフックが拒否すると、ターンは続くのに待ちと書かれる (次の道具のイベントかターンの終わりまで)
- 動かさないフック — 3 つの橋渡しは、コマンドが `AGY_BRIDGE_SKIP` の正規表現 (既定 `agent-state-hook`。Codex と agy では、上の「ペインの状態」のとおり別に動かす。式を自分で決めて `agent-state-hook` に一致させると、状態も書かない) に一致するフックと、codex プラグイン (`codex@openai-codex`) のフックを動かさない。codex プラグインの Stop のフックは Codex を起動するので、Codex の Stop から動かすと入れ子になる。codex プラグインはプラグインの名前で除くので、`AGY_BRIDGE_SKIP` に何を指定しても動かない。ほかの有効なプラグインのフックは動かす。Claude Code の設定ファイルかプラグインの一覧があるのに読めないとき (JSON の書き間違いなど) は、止めるフックがあったかもしれないので、3 つとも道具を止める。ファイルを置いていない端末では、フックなしとして通す
- フックの `if` 条件 — 3 つの橋渡しは、`Bash`・`Bash(*)`・`Bash(先頭*)`・`Bash(完全一致)` の形だけを Claude Code と同じに判定する。ほかの形 (`Edit(*.ts)`、途中に `*` があるもの) のフックは動かさず、標準エラーに WARN を書く。コマンドを確実に読み取れないとき (引用符の外の `\`、逆引用符、括弧、制御構文など) は、条件に関係が無さそうでもフックを動かし、そのフックの「許可」は採らない。対応の外: `if` に頼って必ず止めるフックは、このようなコマンドを、条件に関係が無くても止める。関係の無いコマンドを通すには、フックのスクリプトの中でもコマンドを確かめる
- skills・MCP・サブエージェントの配布 — `terminal/hooks/agent_convert.py` が、Claude Code の設定をツールごとの場所と書式に直して書く。ツールごとの違いはこのファイルの `TOOLS` の表だけに書く。MCP の正本は claude-config の `mcp.json` (Claude Code と同じ `mcpServers` の書式)。書いた分は `~/.claude-spool/convert-state.json` に記録し、手で書かれた物には触れない。skills は `~/.claude/skills`、端末で入れて有効にしたプラグイン、claude.ai から同期されたプラグインの順に優先して配る。同期されたプラグインは、`~/.claude/plugins/synced/` の中の `manifest.json` の `appliedListIds` に載っているものだけを対象にする。codex プラグイン (`codex@openai-codex`) と agy プラグイン (`agy@agy-staff`) の skills は、Claude Code から Codex や agy を呼ぶための物なので、Codex・agy・Hermes のどれにも配らない。同期されたプラグインも、`manifest.json` の `name` と `marketplaceName` で同じに除く。既に配ったリンクは次の実行で外す。有効なプラグインのフォルダが無いときは、そのプラグインの分だけを飛ばして `kept:` に 1 行出し、前に配ったリンクは残す。初めて見つけた回だけ、定期実行 (`--quiet`) でも標準エラーに `WARN` を 1 行出す (終了コードは 0 のまま。フォルダが戻り、また無くなれば、もう一度出す)。同じプラグインの別のフォルダに同じ名前の skill があれば、そちらに付け替える。配る先のフォルダが `~/.claude/skills` と同じ場所かその中を指すツールには、skills を配らない。除くプラグインは `agent_convert.py` の `SKIP_SKILL_PLUGINS` に名前で書く。Hermes には、プラグインの skills のリンクを `~/.claude-spool/convert-skills/hermes` に作り、`~/.hermes/config.yaml` の `skills.external_dirs` の末尾にその場所を 1 件足す (`~/.claude/skills` は手で書いておく)。`hermes` のコマンドは、`~/.local/bin`、`PATH`、`/opt/homebrew/bin`・`/usr/local/bin`・`/usr/bin`・`/bin` の順に探し、どこにも無ければ Hermes の分を行わない (フックの橋渡しの登録も同じ)。設定の場所は、`HERMES_HOME` と選ばれているプロファイルに従う。コマンドを 5 か所以外に入れた端末では、`PATH` の短い cron からは見つからないので、SessionStart からの実行で行われる。使える道具を絞ったサブエージェント (`tools` か `disallowedTools` のあるもの) は、Codex に道具を絞る項目が無いので、Codex には配らない。`permissionMode` か専用の `hooks` のあるサブエージェントは、その制約を再現できないので、Codex にも agy にも配らない。どちらも、前に配った分は次の実行で外す。sender が実行のたびに呼ぶ。手動は `python3 agent_convert.py [--dry-run]`。Codex への MCP の配布だけは Python 3.11 以上が要る (`config.toml` を読む `tomllib` が無いと、エラーに出して配らない)。対応の外: Hermes の設定コマンドは、確認なしで使える渡し方が引数しか無い (1.0.8)。`mcp.json` の `env` と `headers` の値は、書き込む間だけ同じ端末のほかの利用者が `ps` で読めるので、秘密の値を書かない。`command` を `cwd` から見た相対パスで書いた MCP サーバーは、`cwd` からは探さず、コマンドがこの端末に無いものとして配らない
- プロジェクト別の配布 — `agents_sync.py register <project-dir>` か `routing.json` で登録したプロジェクトでは、そのプロジェクトの index を `<project>/AGENTS.md` の管理セクションに展開する。Codex と Claude Code (2.1.281 以降) が同じファイルを直接読む。Claude Code は `CLAUDE.md` があると既定で `AGENTS.md` を読まないので、手書きの指示は `AGENTS.md` にまとめる。記憶がコミットに混ざらないよう `AGENTS.md` を `.git/info/exclude` で追跡から外し、git の管理下にある `AGENTS.md` には書かない。git 2.36 以降が必要で、状態を読めないときは何も書かない

## opencode 対応

opencode (kimi 等を動かす CLI) のセッションも同じ経路に載る。opencode は JSONL ではなく SQLite に持つので、収集はファイル走査ではなく DB の読み取りになる。

- 収集 — sender が `~/.local/share/opencode/opencode.db` (`XDG_DATA_HOME` 尊重、`OPENCODE_DB` で上書き可) を読み取り専用で開き、`session` / `message` / `part` の3表から message 1 件 = JSONL 1 行に組み直して送る。**増分送信**: セッションごとに送信済みの最大 `message.time_created` を `~/.claude-spool/opencode-sent.jsonl` に記録し、それより新しい message だけを送る。書きかけの応答を取り込まないよう、最終更新が 5 分以内の message は次回に回す
- 蒸留 — ingest が `agent='opencode'` の turns に正規化する。`message_uuid` は opencode の message.id (DB 全体で一意) をそのまま使うので再送しても重複しない。part のうち text / tool (呼び出しと結果) / subtask を本文に落とし、reasoning は Claude Code の thinking と同じく保存しない。`originator` にはエージェント種別 (build / plan 等) が入る
- 除外 — セッションの作業ディレクトリで sync-exclude.txt を適用する (Codex と同じく hook 経路ではないので `NAS_MEMORY_DISABLE` は効かない)
- 配置順 — ingest を先に更新すること。未対応の ingest は `agent='opencode'` を 400 で拒否し、そのファイルは ingest を更新するまで `~/.claude-spool/pending/` に残る

## agy (Antigravity CLI) 対応

agy の会話も同じ経路に載る。agy は会話ごとに `~/.gemini/antigravity-cli/brain/<会話ID>/.system_generated/logs/transcript_full.jsonl` を持ち、1行が1 step (step_index は 0 からの行番号と一致)。

- 収集 — sender が transcript_full.jsonl を走査し、Codex と同じく**増分送信**する: 送信済み行数を `~/.claude-spool/agy-sent.jsonl` に記録し、mtime が 5 分以上前のファイルの新しい完全行だけを `line_offset` 付き・8MB チャンクで送る (8MB は行をまとめるときの目安で、1行が 8MB を超えるときはその行だけで1ペイロードにする)。既存の行は書き換わらない (裏で動かしたコマンドの step は RUNNING のまま残り、結果は後の SYSTEM_MESSAGE の step として追記される) ので、step の status では待たない
- 作業フォルダ — 会話DB `~/.gemini/antigravity-cli/conversations/<会話ID>.db` の `trajectory_metadata_blob` に登録された作業フォルダでプロジェクト (project_key) と除外 (sync-exclude.txt) を決める (会話記録には無い)。ここは会話を作ったときに決まり、別のフォルダから再開しても、会話の中で cd しても変わらない (Claude Code の cwd、Codex の開始時の cwd に当たる)。Claude から agy を呼ぶプラグインは `--add-dir <リポジトリ>` を付けて起動するので、そのリポジトリが1つだけ登録される。作業フォルダが 2 つ以上あるのは、登録済みのフォルダで起動して `--add-dir` でさらに足したときだけで、どれが起動したフォルダかの印が無く除外判定ができないので送らない。`file:///` 以外の作業フォルダがある・読めない形のときも送らない。送らないと決まった会話は大きさと時刻だけ記録し、ファイルが変わるまで読み直さない。DB が無い・まだ書かれていない・ロック中・壊れて見えるときは記録せず次の回に試す。フォルダは会話記録を読む前に決めるので、試し直しは DB を開くだけで済む。作業フォルダの `.` や `..` は畳んでから除外と照合する
- 起動のしかた — 会話DBの外側のフィールド25 (1 = 対話、2 = `-p`) を turns の `originator` に `interactive` / `print` として入れる。`-p` は Claude などほかのエージェントからの呼び出しを含む。Claude Code・Codex と同じく役割 (user) は変えず、区別は `originator` で行う
- 蒸留 — ingest が `agent='agy'` の turns に正規化する。USER_INPUT は user (source が USER_EXPLICIT のときだけ。それ以外は system。agy が本人の入力を `<USER_REQUEST>` で包み時刻や設定の変更を書き足すので、`<USER_REQUEST>` があればその中身だけを保存し、無ければ入力をそのまま保存する)、PLANNER_RESPONSE は assistant (本文と道具の呼び出し。thinking は保存しない)、GENERIC (道具の結果) は tool (失敗した step は content の後に `[error]` で失敗の理由をつなげる)。SYSTEM_MESSAGE は本人の発言ではないので user にせず、送り主で分ける: 裏で動かしたコマンドの結果 (sender が `<会話ID>/task-N`) は tool (`[tool_result]` 付き)、それ以外 (親の会話からサブエージェントへの指示 = sender が会話ID、フックの差し戻し等) は system。時刻は ISO8601 として読めるものだけ、Postgres が読める形に書き直して保存する。SYSTEM_MESSAGE の送り主は最初の `<SYSTEM_MESSAGE>` の行の直後の見出しだけで決める (本文に引用された見出しでは決めない)。本文の NUL と単独のサロゲートは Postgres の text に入らないので取り除き (サロゲートは ? に置き換える)、それらを含むモデル名は保存しない。`<USER_REQUEST>` が1つの入力に複数あるときは全部つなぐ。ERROR_MESSAGE (モデル出力のエラー) は対象外。`message_uuid` は `<会話ID>:S<step_index>` なので再送しても重複しない
- 初回 — `agy-sent.jsonl` に載っていない会話は、送る条件 (5 分以上止まっている・作業フォルダが決まる) を初めて満たした走査で先頭から送る。sender を入れた端末では、手元に残っている agy の会話がこれで全部送られる (バックフィルを別に流す必要は無い)。送りたくない会話のフォルダは、sender が初めて動く前に sync-exclude.txt に書いておく
- 除外 — hook 経路ではないので `NAS_MEMORY_DISABLE` は効かない。止めるには sync-exclude.txt に書く
- 配置順 — ingest を先に更新すること (opencode と同じ理由)

## Muse 対応

Muse (Meta のアプリ) のエージェントは、端末の中ではなくクラウドの VM で動く。VM には外からつなげないので、sender が直接ファイルを読むことはできない。同期は VM の側から始め、sender の動いている端末のどれか 1 台を中継にする。

```text
[Muse の VM]  muse_sync.sh (Muse の定期実行で動かす)
     │  rsync over ssh (VM から中継の端末へ。逆向きにはつながない)
     ▼
[中継の端末]  ~/.claude-spool/muse/in/   Muse から届いたファイル
              ~/.claude-spool/muse/out/  Muse が持っていくファイル
     │  sender.py の spool_muse()
     ▼
[NAS]         ingest (agent='muse')
```

- 収集 (会話) — Muse は会話の全文をファイルに持たない。記憶の整理などの裏の処理に渡す抜粋を `~/workspace/*/hidden_files/<ID>/conversation.md` として残し、約 1 日で消す。`terminal/muse/muse_sync.sh` がこれを中継の端末の `in/conversations/` へ送る (書いている途中の物を送らないよう、更新から 10 秒たっていない抜粋は次の回に送る)。sender は中身の sha256 を `~/.claude-spool/muse-sent.jsonl` に記録し、同じ中身は二度送らない。スプールに包んだファイルは `in/conversations/` から消す
- 収集 (記憶) — `~/MEMORY.md` と `~/memory/` 以下の `.md` を `in/memory/` へ送り、sender が大きさか更新時刻の変わったファイルだけを auto_memory として送る
- 蒸留 — ingest が抜粋を `agent='muse'` の turns に正規化する。`session_id` は `muse:<Chat ID>`、`message_uuid` は Muse の message_id なので、同じ発言が別の抜粋に入っていても、再送しても重複しない。役割は user と assistant をそのまま使い、それ以外は system にする。本文は引用の行 (行頭が `>`) だけを読む。device は `muse`、project_key は `home-muse` になる
- 配布 (索引) — sender が general index を `out/index.md` に写し、muse_sync.sh が VM の `~/workspace/nas-memory/index.md` に置く。`~/AGENTS.md` には、このファイルを読むよう伝える節を 1 回だけ足す (`nas-memory:begin/end` の目印があれば触らない)。VM のシェルから `AGENTS.md` に書けないときは FAIL になるので、スクリプトの中の節を Muse に足してもらう
- 配布 (スキル) — muse_sync.sh は `out/skills/<名前>/` (SKILL.md と skill.yaml) を `~/workspace/custom-skills/` に置き、自分が置いた記録のあるものだけを入れ替える・消す。Muse 側に同じ名前のスキルがあれば触らない。中継の端末で `out/skills/` を作る処理はまだ無いので、今は何も配られない
- 過去の会話 — 抜粋に残っていない過去の会話は、アプリの設定の書き出し (zip) から取り込む。`python3 terminal/muse/muse_import.py <zip> --chat-id <Chat ID> --out <中継の端末の in/conversations の下のフォルダ>` が、zip の中の `manifest.json` だけを読み、発言を抜粋と同じ形の Markdown (1 日 1 ファイル) に書き直す。zip は展開しない。画像などの添付は取り込まない。書き出しには Chat ID が入っていないので、抜粋の `Chat ID:` の行から写して渡す。message_id は抜粋と同じなので、抜粋から取り込み済みの発言とは重複しない (添付や選択肢の書き方は抜粋と書き出しで違い、同じ発言は先に入ったほうの本文が残る)。sender の送信が済んだら、NAS で `nightly.py --extend-watermark` を実行する (「初回データ移行」の 4 と同じ。過去の発言を定常の夜間バッチではなく backfill-distill に回し、古い発言から出た事実が今の事実を置き換えないようにする)。定常の夜間バッチが動く前に行う。進める範囲に backfill 完了済みのプロジェクトの未処理の発言があると `--extend-watermark` は中止する (ほかの端末の発言が同じ時に届いているとき、`home-muse` の backfill が完了した後に追加で取り込んだとき)。中止したときは、取り込んだ過去の発言を定常の夜間バッチが新しい発言として扱う
- 控え — 設定に `BACKUP_WORKSPACE=1` を書くと、VM の `~/workspace` を中継の端末の `in/backup/workspace/` へ送る (`node_modules`・`.bun-cache`・`audits`・`.hatch-browser` と 200MB を超えるファイルは除く)。VM を作り直したときに戻すための控えで、sender は読まない。VM 側で消えたファイルも控えには残す
- 除外 — sync-exclude.txt に `home-muse` と書くと、sender は Muse から届いたファイルを送らず、索引も `out/` に写さない。除外している間に届いたファイルは `in/` に残り、除外を外すと送られる (Codex などの走査と違い、除外中の分が後から送られる)。送りたくない分は、除外を外す前に `in/` から消す (すでに置いた `out/index.md` は消さないので、配布を取り消すときは手で消す)

### Muse 側の用意

VM を作り直したとき (アプリのリセットなど) は、鍵・設定・定期実行が消えるので、次を最初からやり直す。作業は Muse に頼んで VM の中で行う。

1. 中継の端末で `mkdir -p ~/.claude-spool/muse/{in/conversations,in/memory,in/backup,out}` を作る
2. VM で `mkdir -p -m 700 ~/.ssh` の後に `ssh-keygen -t ed25519 -N '' -f ~/.ssh/id_ed25519` で鍵を作り、公開鍵を中継の端末の `~/.ssh/authorized_keys` に、できることを絞って登録する。rrsync (rsync に同梱) を使うと、この鍵では受け渡しのフォルダの中の rsync だけができる:
   `command="/usr/bin/rrsync -munge /home/<ユーザー>/.claude-spool/muse",restrict ssh-ed25519 AAAA...`
   (`-munge` は、この鍵で送られたリンクを、たどれない形にして置く。muse_sync.sh はリンクを送らないので、同期には影響しない)
3. VM の `~/.ssh/known_hosts` に中継の端末のホスト鍵を入れる。ssh は鍵と known_hosts を passwd のホームで探すので、muse_sync.sh は `~/.ssh` のものを明示して渡す
4. `terminal/muse/muse_sync.sh` を VM の `~/workspace/nas-sync/` に置き、同じ場所に `config` を書く (項目はスクリプトの冒頭)。VM から外へ直接 ssh できないときは `PROXY_PORT` を書く。環境変数 `HTTPS_PROXY` のホストのその番号を、socat の PROXY で通す
5. Muse に、このスクリプトを一定の間隔で実行する定期実行を登録してもらう。Muse は外の宛先への接続を、実行の文脈 (対話、定期実行のジョブ) ごとに人間に承認させる。定期実行の初回は承認待ちで失敗するので、アプリで承認してからもう一度実行する

配置順は opencode と同じで、ingest を先に更新する。Postgres と ingest の接続情報は VM に置かない。

新しいツールを収集対象に加えるときは、この 2 か所 (sender の走査 + ingest のパーサ) を足す。保存形式がツールごとに違うため共通化はしていない。

## 初回データ移行 (バックフィル)

定常経路は「今後発生するログ」のみを扱う。既存の過去ログは稼働開始の最初期に一度だけ流し込む (Claude Code のローカル保持期間で古いセッションから消えるため、遅らせない)。詳細は `docs/backfill.md`。

1. 各端末で `terminal/setup/backfill-claude.sh` を実行 (過去トランスクリプトと auto memory をスプールへ。送信は sender 任せ、再実行無害)
2. 送信が済んだら NAS で `nightly.py --init-watermark` を一度実行 (過去分を定常バッチの対象外にする)
3. 過去分の蒸留は `nightly.py --backfill-distill 2` を夜間に回す (プロジェクト×月チャンク、アクティブ優先、既存事実と矛盾する過去の事実は常に負ける)。`nas/batch/crontab.txt` の `nightly_chain.sh` が毎晩流し、全プロジェクトが完了したら何もしない
4. **後から端末を追加した場合**: 新端末で backfill-claude.sh → sender 送信後、NAS で `nightly.py --extend-watermark` を実行する (watermark-init を現時点まで進め、投入分を distill 経路へ回す。device 別内訳を表示して確認、backfill 完了済みプロジェクトの turns が混ざる場合は安全側に中止する)
5. **未処理の会話が溜まった場合**: NAS で `nightly.py --queue-backlog` を実行する。未処理分を小さい範囲に分けて後回しにし、定常バッチは新しい会話を先に読み、1回の上限 (1万件) の残りの枠で古い範囲を読む (枠が残らない回も、範囲を1つは読む)。古い会話の内容は、日付の新しい事実を置き換えない。過去の会話をまとめて送ったあとにも使える (4 は、過去分の処理が完了したプロジェクトが混ざると使えない)

## 前提

- 端末: git、python3 (3.9+。Codex へ MCP を配る端末は 3.11+)、Claude Code。hooks は POSIX 前提 (Windows は WSL2 で使う)
- NAS: Docker が動く Linux NAS。実環境は UGREEN (UGOS) だが依存はない。NAS 上でも Claude Code CLI を認証済みにしておく (夜間バッチが使う)
- 秘密情報 (API トークン、DB パスワード) はこのリポジトリには含まれない。各自が secrets ファイルとして配置する

## ライセンス

[WTFPL](LICENSE)。
