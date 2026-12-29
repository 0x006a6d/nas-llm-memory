# Changelog

このシステムの変更履歴。バージョンは 0.x 系で、1.0.0 は運用が納得できる形に
なったときのために取っておく。挙動・スキーマ・規程が変わる変更は MINOR、
修正のみは PATCH。dashboard など claude-config 側の変更もここに書く(一冊主義)。
v0.0.1 以前の経緯は git log と docs/ を参照。

## [v0.24.0] - 2026-12-29

### 端末: Codex と agy の橋渡しで、tmux のペインの状態も書く

Claude Code の設定に登録した `agent-state-hook` を、Codex と agy でも橋渡しが動かす。書き手の名前は引数の `claude` を `codex`・`agy` に替える。Hermes は、フックが常駐の gateway の中で動いてペインの番号が渡らないので、対象に入れていない (O-382)。

- Codex: SessionStart・SessionEnd・PermissionRequest・SubagentStop・Interrupt を、状態を書くためだけに登録に足す。SessionEnd と Interrupt の制限時間は 3 秒 (Codex 0.180.0 の上限)。Stop は、どのフックも続けさせなかったときだけ書く。発言が拒否されたときは入力待ちに戻す。
- Codex の `hooks.json` に別に書いた `agent-state-hook codex` の項目は、定期実行では外さない。残っている間は橋渡しが状態を書かない。切り替えは `python3 codex_hook_bridge.py --replace-state-entries` を手で動かし、Codex の `/hooks` で信頼し直す。
- agy: SessionStart・PreInvocation の 1 回目・PreToolUse・PostToolUse・Stop で書く。agy に承認と終了のイベントは無いので、承認待ちは作業中のままになり、終了しても状態ファイルは残る。
- Claude Code の中から起動された Codex・agy (`CLAUDECODE` がある) は、Claude Code のペインの状態を書かない。
- 変換: 有効なプラグインのフォルダが 1 つ無いと skills の配布を全部やめていたのを、その分だけ飛ばして残りを配るようにした。前に配ったリンクは残し、初めて見つけた回に WARN を出す。

## [v0.23.1] - 2026-12-29

### ingest: 会話記録のマスクを行ごとにかける

会話記録 (JSONL) の全体を1つの文字列としてマスクしていたので、離れた発言にある鍵の見出しどうしが対になって間の発言が消えたり、行が JSON として読めなくなって抜けたりしていた。行を JSON として読み、値ごとにかける。`db_password` や `Authorization` のように末尾が認証情報の名前のキーは、値が数字や入れ子でも伏せる。発言の中に U+2028 などがあると、その発言が抜けていたのも直した (O-385)。

## [v0.23.0] - 2026-12-29

### 索引: general の索引から端末ごとの環境を別ファイルに分ける

general の索引は半分が端末ごとの環境の説明で、どの端末でも全端末分を毎回読んでいた。端末の節を `memory/general/devices/<tag>.md` に分け、各端末は共通の索引と自分のファイルだけを読むようにした (O-384)。

- 夜間バッチ: 索引は今までどおり1本書かせ、端末の見出しで切り分ける。文面は変えない。共通の索引には、ほかの端末の接続先とファイルの場所を1行ずつ残す。見出しで見分けられない節は共通の索引に残る。2台以上で使う事実は「### 共通」に書くよう、索引を書くモデルへの指示に足した。今の索引の全文も土台として渡し、裏付けのある行を残させる。
- 端末: 自分のファイルは hostname で見分け、分からなければ全部を読む。Claude Code の `CLAUDE.md` の行は setup.sh と sender が足す。Codex・agy・Hermes には共通の索引とつなげて配る。Muse には共通の索引だけを渡す。
- 設定: NAS の `batch/config.json` の `devices` に端末の一覧を書く。書かなければ、これまでどおり1ファイルになる。

端末側の変更を先に配ってから `devices` を書くこと。逆にすると、端末の節がどの端末にも読まれない期間ができる。

## [v0.22.0] - 2026-12-29

### 夜間バッチ: 新しい会話を先に読み、溜まった分は残りの枠で読む

未処理の会話が溜まると、届いた順に読むので、新しい会話が記憶に入るまで何晩もかかっていた。やり直しの範囲より新しい会話を先に読み、1回の上限の残りの枠でやり直しを読むようにした。`nightly.py --queue-backlog` は、溜まった未処理分を2,500件ずつの範囲に分けて後回しにし、処理位置を現時点まで進める (O-385)。

失敗した範囲のやり直しも、新しい会話のあとになる。新しい会話だけで上限に達した回も、範囲を1つは読む。

失敗した範囲も 2,500件ずつに分けて残す。あとから読む範囲では、既存の事実と食い違う候補を会話の日付で比べ、既存のほうが新しければ登録しない。照合の応答が壊れていれば問い直し、直らなければ範囲を残して次の回に読む。範囲が残っている間、`--extend-watermark` は中止する (同じ会話を2つの経路で読むため)。

## [v0.21.0] - 2026-12-29

### 収集: 開いたままの Claude Code の会話も送る

会話の書き出しは終了時の hook だけで動いていたので、会話を開いたまま端末が止まると、その会話は丸ごと届かなかった。sender が1時間おきに、増えた分を送るようにした (O-385)。

- 端末: SessionStart hook が会話に印を置き (`spool_write.py --start`)、sender は印のある会話だけを読む。夜間バッチの会話には印が付かない。`NAS_MEMORY_DISABLE=1` で一度でも動かした会話は、以後まるごと送らない。画像などの base64 は送らない。
- 初回移行 (`setup/backfill-claude.sh`): 過去の会話を丸ごと書き出すのをやめ、印だけを置く。送信は sender が同じ経路で行う。
- NAS: 受信した内容から、DB に入らない文字 (NUL と、対になっていないサロゲート) を取り除く。1文字でもあると 500 を返し、その会話が届かなかった。秘密鍵が2回に分かれて届いても、前半と後半をそれぞれマスクする。

## [v0.19.0] - 2026-12-29

### 収集と配布: Muse を対象に加える

Muse (Meta のアプリ) の会話と記憶を集め、索引を配る (O-372)。Muse のエージェントはクラウドの VM で動き、外からつなげないので、VM の側から中継の端末へ rsync で送る。中継の端末では sender が、届いたファイルを NAS へ送り、配る索引を置く。

- `terminal/muse/muse_sync.sh` — VM で動かす同期。会話の抜粋 (conversation.md) と記憶 (MEMORY.md、memory/) を送り、索引とスキルを受け取る。設定で頼めば workspace の控えも送る
- `terminal/muse/muse_import.py` — アプリの書き出し (zip) の manifest.json から、過去の会話を抜粋と同じ形に書き直す。zip は展開しない
- sender — `~/.claude-spool/muse/in/` に届いたファイルを送る。会話は中身の sha256 で、記憶は大きさと更新時刻で、送り済みかどうかを見分ける。このフォルダが無い端末では何もしない
- ingest — `agent='muse'` を受け付け、抜粋を turns に正規化する。`message_uuid` は Muse の message_id なので、同じ発言が複数の抜粋や書き出しに入っていても重複しない

配置順は ingest が先。止めるには sync-exclude.txt に `home-muse` と書く。用意の手順は README の「Muse 対応」。

## [v0.18.0] - 2026-12-29

### 端末: Claude Code の設定を Codex・agy・Hermes へ配る変換プログラムを足す

Claude Code の skills・MCP・サブエージェント・フックを、Codex、Antigravity CLI (agy)、Hermes Agent へ配る agent_convert.py を足した (O-366)。ツールごとの置き場所と書式の違いは、このファイルの先頭の表にまとめてある。sender.py が実行のたびに呼ぶ。手で動かすときは --dry-run で、書かずに予定だけを見られる。

- skills: 自作の skill に加えて、有効なプラグインと claude.ai から同期されたプラグインの skill を配る。Hermes へは専用の置き場を作って external_dirs に足す。codex と agy のプラグインの skill は、ほかのツールを呼ぶための手順なので配らない。
- MCP: 正本を設定リポジトリの mcp.json に置く。コマンドがその端末に無い項目は飛ばす。
- サブエージェント: Codex は TOML、agy は Markdown に書き換える。モデルは3段階で対応させる。道具の制限・permissionMode・専用のフックを配布先で再現できない定義は配らない。
- フック: Codex 用の橋渡し codex_hook_bridge.py を足した。apply_patch はファイルごとの Write・Edit に分けてフックに見せる。hooks-manifest.json に codex 向けの項目が残っている間は登録しない。

自分が書いた物は台帳 (~/.claude-spool/convert-state.json) に控え、手で書かれた物と後から変えられた物には触れない。

橋渡しの共通部品 (agy_hook_bridge.py の claude_hooks) も変えた。agy・Hermes・Codex の3つで、プラグインのフックと if 条件つきのフックが動くようになる。if 条件は、確実に読み取れたコマンドだけを条件と照合し、読み取れないコマンドではフックを動かす。設定ファイルかプラグインの一覧が壊れている間は、道具の実行を止める。codex プラグインのフックは動かさない。

使える if 条件の形と、対応していないことは README に書いた。Codex の MCP の配布には Python 3.11 以上が要る。

## [v0.17.0] - 2026-12-29

### skills: grove-insight、grove-search と文章規範3本を足す

claude-config の skill に、調査用の grove-insight と grove-search を足した (O-368)。grove-search は、検索役を並列に走らせてリンクや変更履歴まで辿り、集めた資料をまとめる。grove-insight は、問いの木を伸ばして事実を集め、一本の報告に組み直す。検索役の既定は Codex で、使えなければ Claude Haiku になる。調査の作業場所は ~/research/ の下に作る。

grove-insight が報告を書くときに読む文章規範として、yomiyasu、japanese-tech-writing-gen、cognitive-rhythm-writing も足した。yomiyasu はプラグイン 3.6.1 の中身の写しで、プラグインを更新したら写し直す。

PDF の図表の照合は macOS 専用で、ほかの端末では動かない。

## [v0.16.0] - 2026-12-27

### 端末: 1時間おきの sender の実行でも設定リポジトリを取り込む

cron と launchd から動く sender が、送信の前に claude-config を git pull する (O-353)。これまで pull は Claude Code のセッション開始時にしか動かず、Codex など他のツールだけを使う端末では index が古いままになっていた。pull の後には、セッション開始時と同じく hooks_apply.py と routing_apply.py も実行する。定期実行の登録は変えないので、次に claude-config を取り込んだ端末から有効になる。

NAS は、夜間バッチが同じ clone にコミットするので対象から外す。origin がその端末の中のパスかどうかで見分ける。

hooks_apply.py は、hooks-manifest.json を読めないとき、配布済みのフックを消さずにエラーで終わる。これまでは空の一覧として扱い、配布したフックを全部消していた。

dashboard: 設定同期の警告は、続けて失敗し、かつ最後の成功から1日以上たったときに出す。成功の記録が無い端末では、これまでどおり2回続けて失敗したら出す。

## [v0.15.0] - 2026-12-27

### 端末: プロジェクト別の記憶を AGENTS.md に直接書く

登録したプロジェクトの index を、AGENTS.override.md ではなく AGENTS.md の管理セクションに展開する (O-351)。Codex と Claude Code (2.1.281 以降) が同じファイルを直接読むので、CLAUDE.md に取り込みの行を書く必要が無くなる。CLAUDE.md があると Claude Code は既定で AGENTS.md を読まないため、手書きの指示は AGENTS.md にまとめる。

git の管理下にある AGENTS.md には書かない。git の状態を読めないとき、git に未登録の手書きがあるとき、除外の設定が打ち消されているときも書かない。

旧方式の AGENTS.override.md は、次の同期で消す。CLAUDE.md がこれを取り込んでいる間は更新を止め、警告を出す。

routing_apply.py は、記憶を取り除けなかったプロジェクトだけを登録に残し、ほかの変更は反映する。

## [v0.14.0] - 2026-12-26

### skills: agent-desktop を足す

claude-config の skill に agent-desktop を足した (O-336, O-337)。アプリの画面を、ボタンや入力欄の一覧で読み、番号を指定して操作する。WSL からは Windows の画面、Mac と Linux ではその端末の画面を扱う。既定では、マウスも前面の窓も奪わない。

入口の ad は、agent-desktop の本体が無ければ npm の公式の配布物から入れる。版を固定し、ハッシュが合わなければ入れない。Node も管理者権限も要らない。Linux で扱うのはログイン中の画面だけで、画面の無い端末では入れずに止まる。Mac では、アクセシビリティの許可を人間が与える必要がある。

## [v0.13.0] - 2026-12-26

### claude-config: 裏の待ちが、止まった作業に気づくようにする

hooks/wait_watch.py を足した (O-328)。裏の作業が終わるのを待つ共通のスクリプトで、完了のほか、進みが 5 分変わらない、処理が落ちた、確認できない状態が 5 分続いた、30 分たった、でも終わって Claude に知らせる。

hooks/wait_gate.py（PreToolUse）は、裏で動かす Bash のうち、sleep を挟む while / until の繰り返しと tail -f などで待つものを実行前に止め、このスクリプトを使うよう促す。コマンドの文面で判定するので、変わった書き方の待ちは見逃す。

skill の robust-download と kindle-capture-ocr の待ち方を、このスクリプトに合わせた。robust-download の取得には、データが来なくなったら切ってつなぎ直す指定を足した。

## [v0.12.0] - 2026-12-26

適用の順: schema/021_rules.sql を流してから nas/batch を配置する (O-322)。

### 夜間バッチ: 決まりを文面のまま索引に載せる

facts.rule_section を足し、ユーザーの指示などの決まりに印を付ける。印のある行は、索引の先頭に見出しごとに文面のまま写し、残りの事実だけを LLM がまとめる。general の 18,000 文字は両方を合わせた上限とする。夜間バッチは印のある行を置き換えず、統合もしない。

### 決まりの登録

batch/rule.py で決まりの一覧、追加、訂正、取り下げを行う。変えると、次の夜間バッチが索引を作り直す。索引を直接書く必要が無くなる。決まりは合計 12,000 文字までとし、超える登録は断る。

### dashboard: 決まりの訂正と取り下げを断る

印のある事実は rule.py でだけ直す。schema 021 の後に配布する。

## [v0.11.0] - 2026-12-25

適用の順: schema/020_observed_retry.sql を流してから nas/batch を配置し、crontab を入れ替える (O-316)。

### 夜間バッチ: 失敗したプロジェクトだけをやり直す

一部のプロジェクトが失敗しても処理位置を進め、失敗した範囲を batch_retry に残して次の回の先頭でやり直す。やり直しの行数だけ、その回の新しい分を減らす (最低 1,000 行は進める)。失敗が出たらモデルに 1 回問い合わせ、応答が無ければ障害とみなして失敗の回数に数えない。障害で全部が失敗した回は処理位置を進めない。5 回失敗した範囲は自動のやり直しから外し、毎回警告する。索引づくりだけが失敗したときは、登録した事実を残して、索引を次の回に作り直す。

### 夜間バッチ: 事実に会話の日時を持たせる

facts.observed_at を足し、登録時に根拠のターンの時刻、自動メモなら更新時刻を入れる。会話と自動メモは別々に、自動メモは最も新しい版だけを 1 ファイルずつ読ませる。根拠の番号が無い候補は、渡した範囲の最も古い時刻とし、既存の事実を置き換えない。決裁の経路でも、古い会話の候補は置き換えない。

### 夜間バッチ: general の索引を 18,000 文字に収める

Hermes と agy が省かずに読める大きさにする。超えたら 2 回まで書き直させ、それでも超える分は末尾の行から落とす。

### 夜間バッチ: 退避した索引を配布の再開時に配る

push を有効に戻した最初の配布で、止めていた間の索引も事実から作り直してまとめて配る。push が無効の間は、決裁が有効でも索引の改定伺いを起票しない。

### 夜間バッチ: 定期実行を1本の列にする

nightly_chain.sh が nightly、backfill、edges、skill_scout、日曜の compact を順に流す。時刻で分けていたときは、前の処理が延びるとロックが重なって後ろが欠けていた。

## [v0.10.0] - 2026-12-25

### sender: 受け付けられないファイルで後ろの送信を止めない

ingest が 400・413・422 で断ったファイルと、1 日以上にわたって 5 回 5xx になったファイルを ~/.claude-spool/rejected/ へ移し、理由を rejected.log に残す。移すのは、同じ回にほかの記録を保存できたときだけにする。失敗したファイルは次回から後ろに回す。到達できないとき、認証の失敗、ingest が未対応の種類は、これまでどおり pending/ に残して送り直す (O-213)。

### sender: 大きい会話を分けて送る

100MB を超える Claude Code の会話を、行の区切りで分けて送る。中身は変えない。ingest は会話を jsonb の 1 値に保存するため、約 268MB を超えるものは入らなかった。

### dashboard: 送信の滞りを知らせる

送信待ちが 1 日以上残っているときと、rejected/ にファイルがあるときに警告を出す。

## [v0.9.0] - 2026-12-25

### 夜間バッチ: 事実の新旧を根拠の会話の日時で決める

索引づくりの日付と並び、突き合わせでの置き換えの判断に、登録した日時ではなく、根拠になったターンの最も新しい日時を使う。溜まった古い会話を後から処理しても、古い内容は新しい事実を置き換えない。人手の登録と訂正は登録した日時のままとし、統合した事実は統合の元の人手の登録も見る。DB の中身とスキーマは変えない。起案・決裁の経路は未対応 (O-312)。

### 夜間バッチ: 1 回の量を区切る

1 回で処理するのは 10,000 ターンまでで、残りは次の回が続きから処理する。開始位置の集計から skill_scout の記録を外し、廃棄の処理は両方の処理位置を別々に残す。

### 夜間バッチ: 事実の取り出しをローカルのサーバーに回す設定

config.json の engine・endpoint・roles.verify で、事実の取り出しだけを OpenAI 互換のサーバーに回せる。空の応答、途中で切れた応答、形の違う応答は問い直す。

### 夜間バッチ: 索引の材料と配布

索引に渡す事実を 4,000 件・80 万字まで、索引の大きさを 60,000 バイトまでに増やす。push を false にすると、索引を配布せず batch/index-unpublished/ に置く。purge.py はこの写しも消す。

## [v0.8.0] - 2026-12-23

### Hermes Agent に索引とフックを配る

sender.py が、Hermes の設定がある端末で、共通の索引を ~/.hermes/SOUL.md の管理セクションへ書き、Claude Code の PreToolUse・UserPromptSubmit・Stop のフックを動かす橋渡し (hermes_hook_bridge.py) を Hermes の shell hooks に登録する。道具の名前・引数・会話の記録は Claude Code の形に直して渡す。いまの作業フォルダを確かめられないときは、道具を止めて絶対パスを求める。Hermes の仕様により、Stop のフックはコードを書き換えた番だけで動き、PostToolUse のフックは動かない。利用者が承認か設定の項目を消したら、自動では戻さない。

### 索引の書き込みで権限を保つ

agents_sync.py が管理セクションを書き換えるとき、元のファイルの権限を引き継ぐ。

## [v0.7.3] - 2026-12-16

### hooks: push 後のボード確認が小文字の接頭辞のカード ID を読む

claude-config の `hooks/board_after_push.py` が、カード ID の接頭辞を大文字 1 字に限っていたのをやめ、
小文字の接頭辞 (k-314 など) のカードも読むようにした。「カード ID の無いコミット」の判定は、ボードの行か
issues のノートにある ID だけを数える。カードが 1 枚も無いときは前と同じ形で見る (A-35)。

## [v0.7.2] - 2026-12-16

### skills: kindle-capture-ocr を今の運用に合わせる

claude-config の skill kindle-capture-ocr に、保存先の分野別フォルダ、読む向きの確かめ方、1 画面 1 ページの
本の切り分け (`--nosplit`)、OCR までを何冊も続けて流す型、英文と漢字の読み直し、PDF の確かめ方、
タブレットの縦向き用の PDF の作り方を足した。ふりがなと漢字の直しの事例は references に分けた (k-314)。

## [v0.7.1] - 2026-12-14

### skills: 端末ごとの場所を共通の補助スクリプトで決める

claude-config の skill に直書きしていた Windows 側のユーザーフォルダ・Godot・ゲームの場所を、
`skills/_shared/skill_env.sh` (bash / zsh) と `skill_env.py` で端末ごとに決めるようにした。WSL は
`%USERPROFILE%` と `%TEMP%` を cmd.exe から読み、Linux・Mac はホームと PATH から探す。どれも環境変数
(`SK_HOME` `SK_TMP` `GODOT` `SEVENTEEN_DIR`) で上書きでき、WSL では Windows の形のパスも受ける。決まらない値は
渡すべき名前を出して止まる。Godot を使う skill、vrm-qc、windows-chrome-from-wsl、wezterm-herdr などをこれに
合わせ、blender-cel-look-godot と kindle-capture-ocr を追加した (O-239)。

## [v0.7.0] - 2026-12-13

### agy (Antigravity CLI) の会話を収集する

sender が `~/.gemini/antigravity-cli/brain/*/.system_generated/logs/transcript_full.jsonl` を走査し、
Codex と同じく送信済み行数 (`~/.claude-spool/agy-sent.jsonl`) から先の完全行だけを、mtime が 5 分以上前の
ファイルに限って送る。プロジェクトと除外は会話DB (`conversations/<会話ID>.db`) に
登録された作業フォルダで決める。登録済みのフォルダに `--add-dir` でさらに足して作業フォルダが 2 つ以上ある会話は、
どれが起動したフォルダか分からないので送らない。起動のしかた (会話DBの印。対話 / `-p`) を `originator` に
`interactive` / `print` として入れる。ingest は `agent='agy'` を受け付け、`parse_agy` で turns に正規化する
(USER_INPUT→source が USER_EXPLICIT のときだけ user で `<USER_REQUEST>` があればその中身だけ、それ以外の source は system、PLANNER_RESPONSE→assistant、道具の結果→tool。
SYSTEM_MESSAGE は送り主で分け、コマンドの結果→tool、親の会話からの指示やフックの差し戻しなど→system。thinking と
ERROR_MESSAGE は保存しない、本文の NUL は取り除く、ID は `<会話ID>:S<step_index>`)。作業フォルダが決まらない会話は送らない。送信済みの記録に無い会話は、送る条件を初めて満たした走査で先頭から送る (手元に残っている会話も送られる)。配置は ingest を先に更新してから sender (O-209)。

## [v0.6.0] - 2026-12-06

### agy (Antigravity CLI) で Claude Code 用のフックを動かす

`terminal/hooks/agy_hook_bridge.py` を足した。agy のツール前 (PreToolUse) と終了時 (Stop) のフックから
呼ばれ、`~/.claude/settings.json` と作業フォルダの `.claude/settings*.json` に書いた Claude Code の
command フックを、入力 (道具の名前と引数、会話の記録) を Claude Code の形に直して動かし、結果を agy の
判定 (deny / force_ask / auto_approve / allow、Stop は continue) に戻す。フックを足すたびに agy 側の
設定を書き換える必要はない。agy の打ち切り (90 秒) より前に答えを返すよう、フックごとの時間・出力の
上限を設け、期限の後に届いた結果では許可しない。入力の書き換え (updatedInput) は同じ結果にできない
ので止める。追記 (Append) とサンドボックスの外での実行 (BypassSandbox) では、フックの許可で確認を
省かない。終了時に Python がスクリプトを開けずに返した終了コード 2 は起動の失敗として無視し、
ツール前は Claude Code と同じく止める。

sender は実行のたびに、この橋渡しを `~/.gemini/config/hooks.json` に登録する (登録済みなら何もしない。
送信の設定が無い端末でも行う)。agy の設定は端末ごとなので、端末ごとに登録される。

## [v0.5.0] - 2026-12-06

### agents_sync: general index を agy (Antigravity CLI) にも配る

sender が general index を `~/.gemini/config/AGENTS.md` と `~/.gemini/config/GEMINI.md` の
管理セクションに分けて展開する。agy は1ファイルを 24,000 バイトで切り捨てるため、
`## ` 見出しの境目のうち両方が上限に収まり前半が最も大きくなる所で分ける。上限は手書き本文を
含めた大きさで判定し、収まる境目が無いときは警告を出す。index が小さくなって片方が不要に
なったら、その管理セクションを取り除く。`~/.gemini/config` が無い端末では何もしない。
agy 向けの失敗はプロジェクト側の同期を止めない。

## [v0.4.4] - 2026-12-06

### skills: coderabbit-release に別ペインでの /code-review を加え、CodeRabbit も別ペインで流す

push 前のレビューを、CodeRabbit CLI と Claude Code の /code-review の二本にした。どちらも agentctl で
出した別ペインで流し、両方の指摘が 0 件になるまで修正と再レビューを繰り返す。CodeRabbit は結果を
ファイルにも書かせて読み、再レビューには --fresh を付ける。/code-review はペインの中で背景の
エージェントとして動くので、完了は画面の表示とペインの状態で見分ける。tmux の外では止まって伝える。

## [v0.4.3] - 2026-12-06

### 夜間バッチ: claude の認証を長期トークンで渡し、1呼び出しの上限を 1800 秒にする

nightly.sh と run_batch.sh が、`claude setup-token` で発行した長期トークンをファイル
(既定は batch/secrets/claude_oauth_token、`CLAUDE_TOKEN_FILE` で変更可)から読み、
`CLAUDE_CODE_OAUTH_TOKEN` として渡す。ファイルが無いか空のときは何もしない。
対話ログインの資格情報が期限切れで更新できなくなり、無人のバッチの呼び出しが全部失敗していた。
nightly.py の `CLAUDE_TIMEOUT` は 600 秒から 1800 秒にした。事実の多いプロジェクトの索引生成が
1回に約10分かかり、時間切れでその回の追加分が取り消されていた。

## [v0.4.2] - 2026-11-25

### skills: wezterm-tmux を wezterm-herdr に改名

RTX5090 機の端末を tmux から herdr に一本化したのに合わせ、スキル名と現行構成の記述を直した。
leader+g は herdr に新しいタブを作って claude を起動する herdr-claude-tab、端末起動時は
herdr-autoattach.sh で herdr に入る。dotfiles-maintenance の claude-pick と旧スキル名の参照も更新した。

## [v0.4.1] - 2026-11-09

### skills: vrm-anime-toon-lab を追加、vrm-skin-cleanup を登載

claude-config/skills に 2 本を足した。vrm-anime-toon-lab は VRM のキャラを Godot 4 の MToon で
アニメ調（2 段のベタ影・色付きの細い輪郭・SDF 顔影）に寄せる手順と、その lab（lab.gd・写しシェーダー・
テクスチャ平坦化・輪郭の色と実効幅の測定・UV 展開のスクリプト）。参照画像の実測から値を逆算し、
同じコマ・同倍率の並置で合わせる。vrm-skin-cleanup は S-598 の肌テクスチャ修復の手順と
スクリプト（未コミットだったものを登載）。

CodeRabbit の指摘に沿って両スキルのスクリプトを直した: 出力パスの派生を splitext に統一、
モーフターゲットと normalized 属性の書き戻し、空入力・σ=0・退化三角形・画像端のガード、
差し替え 0 件やサイズ不一致で止まる検査、継ぎ目で重なる辺の距離を最小で取る、
展開済み材質のスキップを環境変数に、プリミティブ書き出しスクリプトの追加。

## [v0.4.0] - 2026-10-29

### step-gate: 指示や承認された作り方に無いやり方で進むのを止めるフックを足した

PreToolUse の step-gate.py（dotfiles）を足した。実行・生成・書き込みの前に、何もしないコマンド
`: '原文: … / やること: … / 原文に無いこと: …'` で、原文（会話にそのまま出ている指示や作り方の文）と
これからやることを書かせ、原文が会話に無い・原文に無いことにユーザーの承認が無い場合は止める。
照合は会話の記録だけで行い、ファイルを使わない（共通のファイルにすると、ほかの会話と取り合いになった）。
返答の文は作業の途中では記録に入らないので、宣言はコマンドで打つ。ユーザーが ~/.claude/step_gate_off を
置いた間は止めない。このフック・cause-gate.py・settings.json を Claude が書き換えるのも止める。
general/index.md の決まりも「原文に書いていない所は、できるかどうかに関わらず埋めずに止める」に書き直した。

### hooks: cause-gate・cause_gate・interrupt_check を登録し、判定を直した

- cause-gate.py（PreToolUse）: 退避コピーの判定を、区切られた before / backup / bak だけにした。
  項目の読み取りが改行をまたいで空の項目を次の行で埋めていたのを直した。
- cause_gate.py（Stop）: 「原因は何ですか？」のような問いを断定として止めないようにした。
  失敗した呼び出しや結果が空の呼び出しを「確かめた」に数えないようにした。
- interrupt_check.py（UserPromptSubmit）: 中断の印を、ユーザー側の記録で印から始まるものだけにした。
- settings.json: フックを python3 経由で起動し、claude-config のパスを $HOME 基準にした。

### claude-config: スキル 5 本を足した

skin-weight-viz、song-mv、tripo-blender-character-build、vrm-mouth、vrm-qc。
skin-weight-viz の smooth_weights.py は、指定外の骨の重みを枠も値も残すようにし、正規化整数の重みの
読み書きに対応し、5 本以上の骨の重みは書き出さずに止める。weight_paint.sh は Godot の失敗を隠さず、
出力が無ければ失敗にする。vrm-qc の qc_sheet.py は、一時サーバを 127.0.0.1 で起動して自分の分だけ止め、
Chrome の操作口を起動ごとに空いている番号にした。

## [v0.3.3] - 2026-08-21

### hooks_apply: 同じhookが多重登録されるのを止めた

新母艦のsettings.jsonでSessionEndが3件、SessionStartが2件に増えていた。
存在判定が手書きの `$HOME` 表記と展開済み絶対パスを別物として扱うため、
applyのたびに展開形が積み増されていた。commandの同一性を $HOME 展開と
引用符の差を吸収して判定し、あわせてmatcher・timeout・ifも一致条件に含めた
(同じcommandをmatcher違いで登録する構成を取り違えないため)。dashboardの
適用状態表示も同じ判定にそろえた。既存の重複エントリは端末側で手動整理した。
引用符の差を吸収するのは、グロブや区切り文字など引用で意味が変わる文字を
含まない場合に限る。commandがstrでないエントリ(壊れた設定)は比較対象から外す。

### claude-config: SOPスキル6本を新母艦の実測で更新

- github-via-gcm: GCMの資格情報キーは箱ごとに違い、新母艦は `git:https://github.com`
  (username無し)。SOP通りに `username=Flowers-of-Romance` を付けるとアカウント選択待ちで
  無反応になる。判別方法と箱ごとの形を表にした。トークンが空のまま進めない確認も足した。
- bookshelf-launch: WSLがmirroredなのでportproxyは不要(実測)。証明書を新母艦のIPで
  再発行する手順、移行時に手で運ぶファイル(.env/*.pem/books.db)の確認手順を追加。
- ds4-launch: CUDAビルドと81GBフル常駐の初回実測(ビルド約2分、起動約2分、7.8秒/応答)。
- comfyui-launch: ffmpegをaptで導入済み。rembgをonnxruntime-gpuで動かすにはcuDNNの
  場所を渡す必要がある(モデルの置き場も ~/.rembg に変わった)。
- claude-config-backup: 新母艦のパスに更新し、robocopy3本の終了コードを集約する形にした。
- nas-memory-message: 申し送りの宛先端末一覧に `poptones` を追加した。

## [v0.3.2] - 2026-08-20

### claude-config: SOPスキル5本を新母艦(RTX 5090機)の実態に更新

母艦移行(EVO-X2 ROCm→RTX 5090 CUDA)に伴い、comfyui-launch・ds4-launch・
vid2vid-pose-transfer・model-backup-nas・wezterm-tmuxのROCm前提の記述
(HSA環境変数、SSD streaming必須、DWPoseのtorchscript回避、設定パス等)を
新環境で検証した値に書き換えた。未実測の箇所(ds4のCUDA初回ビルド・起動)と
移行で消えたローカルパッチ・補助スクリプトはその旨を明記した。

## [v0.3.1] - 2026-08-18

### claude-config: dotfiles-maintenanceスキルのGitHubアカウント名を修正

スキルのdescriptionと本文が旧アカウント名Flowers-of-Romanceのままだったため、
リネーム後の0x006a6dに直した。GCMの資格情報キーとremote URLのusernameは
旧名のままで動くため、そちらは変更していない。

### テストのSQLリテラルをSQLite 3.45系でも通る書き方に直す

test_opencode.pyがSQL文字列に数値リテラル9_999_000を直書きしており、
アンダースコア区切りに対応しないSQLite 3.46未満ではunrecognized tokenで
落ちていた。区切りを外した。Python側のリテラルとバインドパラメータは変更なし。

## [v0.3.0] - 2026-08-05

### skill改善提案(improve)を起案・決裁ワークフローへ

夜間バッチが kind=improve のスキル候補を改定伺いとして起票するようにした。
審査(課長)が現行SKILL.mdへ改善断片を溶かし込んだ改定後全文を作って上申し、
人間の決裁後、翌晩の施行が封緘済みの全文で skills/ 側を上書きして候補を削除する。
現行本文が15,000字を超える候補は全文を審査に渡せないため起票しない。

### dashboard: 後閲表示の整合と閲覧手段の追加

回議録に後閲の記帳が無い文書(人間決裁等)を「後閲済」でなく「後閲不要」と表示し、
原本の決裁欄と矛盾しないようにした。スキルタブは候補一覧に起票状態
(文書番号・状態)列を、スキル・コマンド・エージェント一覧に実体ファイルの
インライン表示(開く)を追加。収受簿は数値列の整列を直し、処理状況フィルタと
エラー内容の展開表示を追加。逓送タブは夜間便リプレイを先頭に移した。

## [v0.2.0] - 2026-08-05

### ingest自己修復watchdogの追加

NAS再起動時にeth0のアドレス取得よりdocker起動が先行すると、ingestの
LAN IP(INGEST_BIND_IP)へのbindが失敗したままexitedで取り残される(restartポリシーは
起動失敗をリトライしない)。この取り残しを回復するwatchdogを追加した。
cron 5分毎に/healthをピン止め証明書で確認し、不通ならforce-recreateする。
bind先アドレスが未割当の間は待機し、compose操作には実行時間の上限を設けた。
配置はdeploy_nas_batch.sh(claude-config側)の配布リストに追加した。

## [v0.1.0] - 2026-08-05

### dashboard: タブ再編 — 決裁・後閲と逓送の分離

書庫タブに同居していた決裁操作・路線図・夜間便リプレイを分離した。決裁・後閲タブは
人間の要処理(決裁待ち・未決/差し戻し・再審理中/後閲待ち/決裁済・施行待ちの4キュー)と
専決規程、逓送タブは夜間便の記録(crontab・実行履歴・便リプレイ)、書庫は完結文書の
閲覧専用とした。監理は接続設定・hook・配布リポジトリの確認に純化し、収受除外
(sync-exclude)は収受簿へ移した。あわせて shelf のフィルタを整理し、未決に審査中を
含め、終端廃案は完結文書として書庫に収めた。全状態×後閲状態の組がいずれかの一覧
から到達できることを実測で確認した。経緯は docs/bunsho-kanri-sekkei.md §7。

## [v0.0.3] - 2026-08-05

### バッチ失敗時の原因表示

claude CLI が非ゼロ終了したとき、stderr が空でも stdout の envelope から
result 本文(使用量上限の通知等)と subtype を例外メッセージに含めるようにした。
batch_runs の notes と dashboard の注意欄に失敗原因がそのまま残る。

## [v0.0.2] - 2026-08-02

### ライセンス

WTFPL を設定 (LICENSE 新設、README に明記)。

## [v0.0.1] - 2026-08-02

変更履歴の起点。この時点で稼働しているもの:

- 収受 — 各端末の hook/sender → ingest (HTTPS + Bearer、正規表現マスク、収集除外、
  event_id 冪等) → raw_payloads / turns / auto_memory_snapshots。
  Claude Code / Codex / opencode の transcript に対応
- 蒸留 — 夜間バッチが VERIFY (事実候補の抽出) → ORGANIZE (二段照合) → ENRICH →
  index.md 生成・全端末配布。claude 不調への耐性 (応答内 JSON の問い直し、
  プロジェクト単位の隔離と partial 記録)
- 検索 — PGroonga 全文 + 関連展開 (fact_edges / provenance / 類似)。
  読み取り専用ロール reader
- 稟議 — 起案・審査・決裁・施行・後閲の状態機械と回議録 (drafts / draft_log)。
  skill 登載と生ログ廃棄は人間の決裁事項 (schema 019)。人間の決裁者が差し戻した
  上申文書は審査が再検討する (補正して再上申または廃案)
- 文書管理 — 保存期間基準・管理簿・満了検出・廃棄/移管 (文書管理規程 docs/bunsho-kanri.md)。
  原本封緘 (sealed_sha) と改変禁止トリガ (017)、借覧簿 (閲覧・検索・貸出・供覧, 018)、
  公文書館の利用請求
- 端末間 — 申し送り (messages / inbox)、skills・hooks・記憶 index の git 配布
- dashboard (claude-config 側) — 書庫 (決裁・後閲・夜間便リプレイ)・管理簿・
  収受簿・スキル・監理ほか
