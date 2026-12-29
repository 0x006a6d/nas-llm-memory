#!/usr/bin/env python3
"""agy (Antigravity CLI) のフックから、Claude Code 用のフックをそのまま動かす橋渡し。

agy の hooks.json には、この 1 本だけを PreToolUse・PreInvocation・Stop・SessionStart・PostToolUse に登録する。
橋渡しは Claude Code の設定 (~/.claude/settings.json) と有効なプラグインの hooks を毎回読み、
同じイベントに登録されているフックを Claude Code と同じ入力で動かして、
結果を agy の書式に直して返す。Claude Code 側にフックを足せば agy にも効くので、
フックを足すたびに agy 用の設定を書き足す必要はない。

直す所 (agy 1.5.25 で実測した形):
  - 入力: conversationId -> session_id、toolCall.name/args -> tool_name/tool_input
    (run_command -> Bash、write_file -> Write、edit_file -> Edit、read_file -> Read、
    search_web -> WebSearch。ほかの道具は名前も引数もそのまま渡す)
  - 会話の記録: agy の transcript (USER_INPUT / PLANNER_RESPONSE / 道具の結果) を
    Claude Code の記録の形に写して ~/.cache/agy-hook-bridge/ に呼び出しごとのファイルで置き、
    transcript_path として渡す (記録を読んで判定するフックのため。フックが終わったら消す)
  - 出力 (PreToolUse): 終了コード 2、permissionDecision: deny、decision: block は
    {"decision": "deny"}。permissionDecision: allow は {"decision": "auto_approve"}、ask は {"decision": "force_ask"} (必ず確認を出す)、
    defer (保留) と updatedInput (入力の書き換え) は agy で同じに表せないので {"decision": "deny"}
  - 出力 (Stop): 終了コード 2 と decision: block は {"decision": "continue"}
  - 発言時 (UserPromptSubmit): agy 1.6.4 の hooks.json に同じイベントは無い。モデルを呼ぶたびに動く
    PreInvocation のうち、発言の直後の 1 回目 (invocationNum が 0) だけで動かす。additionalContext と JSON でない
    標準出力は injectSteps の systemMessage、止める判定は errorMessage と terminationBehavior: terminate にする

動かさないフック: type が command でないもの、if 条件が Bash の全部・先頭・完全一致の形でないもの、async: true のもの
(asyncRewake も同じ)、shell が bash 以外のもの (理由は claude_hooks の説明)。同じイベントのフックは Claude Code と同じく同時に動かす。

ペインの状態: Claude Code の設定に agent-state-hook (~/dotfiles/bin) の登録があれば、引数の claude を agy に替えて動かし、
tmux のペインの状態を書く。TMUX_PANE を渡すのはこのときだけ。SessionStart、PreInvocation の 1 回目 (UserPromptSubmit)、
PreToolUse、PostToolUse、Stop で書く。SessionStart と PostToolUse は、状態を書くためだけに登録する。Stop は、どのフックも
続けさせなかったときだけ書く。フックが拒否した発言では作業中と書くが、agy が直後に Stop を送るので待ちに戻る (実測)。
子の会話と、Claude Code の中から起動されたとき (CLAUDECODE がある) は書かない。agy に承認と終了のイベントは無いので、承認待ちは作業中のままになり、
agy を終えても状態のファイルは残る。agy 1.6.4 の既定の起動と --no-server では、フックに起動したペインの番号が届く (実測)。

agy は終了コード 2 では止まらない (0 で JSON を返す決まり) ので、この橋渡しは常に 0 で終わる。
橋渡し自身が失敗したときは止めない (agy 1.5.25 の利用者フックと同じ fail-open)。ただし、動かすフックを選ぶ処理の
失敗では、止めるフックがあったかもしれないので、道具を止める。

登録: sender.py の main() が、送信の設定を見る前に毎回 register_agy_bridge() → register_within(10)
→ register() と呼ぶ (待つのは 10 秒まで。失敗しても送信は続ける)。手動は python3 agy_hook_bridge.py --register。
agy の設定フォルダ (~/.gemini/config) がある端末でだけ、hooks.json の "claude-code-hooks" の
項目をこの橋渡しに向ける。手書きのほかの項目には触れない。

対応の外:
  - ツール前フックの additionalContext。agy のツール前フックの答えに、モデルへ文を渡す項目が無い
  - 最初から読み込む MCP の道具 (eager。名前は mcp_<server>_<tool>)。サーバ名と道具名の切れ目が名前から
    決まらないので、Claude Code の mcp__<server>__<tool> に直さない (遅れて読み込む call_mcp_tool は直す)
  - 作業フォルダを信頼するかどうかの確認 (フックを動かすかどうかは agy の側の決まり。橋渡しが動かすのは
    利用者自身の ~/.claude/settings.json に書かれたフックだけ)
  - agy のほかのフックが overwrite で道具の引数を書き換えること (橋渡しが見るのは、agy から渡された引数。
    書き換えた後の引数でもう一度フックが呼ばれるかは agy の側の決まり)
  - 登録より前から動いている agy の会話への反映 (agy が設定を読む時機による。登録の後に始めた会話では動く)
  - フックが調べた後で、道具が開くまでの間にファイルやリンクが差し替わること (Claude Code でも同じ)
  - ツール前フックの continue: false でターンを終わらせること (agy に答えが無い。道具を動かさない所まで)
  - ペインの持ち主の見分け。Claude Code の中から起動されたかを CLAUDECODE の有無だけで決める。Codex か agy の中から
    別のエージェント (agy・codex exec) を起動すると、親のペインの状態を子が上書きする。tmux のサーバーを Claude Code の
    中から起動すると、全部のペインに CLAUDECODE が渡り、どのペインの状態も書かない (Codex の橋渡しも同じ)
  - Stop のフックの途中で中断されたときの、待ちの状態。Stop の状態はフックの答えの後に書くので、書かれない
    (agy に中断のイベントは無い)

前提 (agy 1.5.25 の実測と更新履歴):
  - フックの見張り役の子は、見張り役より後に終わる。親の無くなったプロセスは init (systemd・launchd) が
    回収する (WSL2 で 10 回動かして、回収されないプロセスが増えないことを確かめた)
  - ファイルの道具は read_file・write_file・edit_file の名前で、引数 Path で届く (旧い名前 view_file・
    write_to_file・replace_file_content は使われなくなったと文書にあり、実測でも届いたのは今の名前)
  - 1 回の返事で道具を複数呼んだとき、記録には結果が呼んだ順に並ぶ
  - Stop で続行を求め続けても、agy が 10 回で打ち切る (1.5.22 の更新履歴)。続行中は
    continuationActive が立ち、stop_hook_active としてフックに渡る
  - sender は register() の例外を捕まえて送信を続ける (register 自身も書けないときは "skipped" を返す)

環境変数:
  AGY_BRIDGE_SETTINGS  読む設定ファイル (既定 ~/.claude/settings.json)
  AGY_BRIDGE_SKIP      動かさないフックのコマンドに一致する正規表現
                       (既定 agent-state-hook: ペインの状態を書くフック。ほかのフックと一緒には動かさず、下の
                       「ペインの状態」のとおり別に動かす)。指定すると既定の式と置き換わり、
                       agent-state-hook に一致する式なら、状態も書かない。codex プラグイン (codex@openai-codex) のフックは、
                       この式とは別にプラグインの名前で除くので、何を指定しても動かさない (SKIP_PLUGINS)
"""
import codecs
import contextlib
import json
import os
import re
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time

try:
    import fcntl
except ImportError:      # Windows の Python
    fcntl = None

HOME =os.path.expanduser("~")
CACHE_DIR = os.path.join(HOME, ".cache", "agy-hook-bridge")
# agy のイベント -> Claude Code のイベント
EVENTS = {"PreToolUse": "PreToolUse", "PreInvocation": "UserPromptSubmit", "Stop": "Stop"}
STATE_ONLY = ("SessionStart", "PostToolUse")    # ペインの状態を書くためだけに受けるイベント。Claude Code のフックは動かさない
STATE_EVENTS = dict(EVENTS, **{e: e for e in STATE_ONLY})
TOOL_EVENTS = ("PreToolUse", "PostToolUse")     # matcher と if 条件を見るイベント
DEFAULT_TIMEOUT = 600    # timeout を書いていないフックの制限時間 (Claude Code の既定と同じ。実際は全体の持ち時間で切れる)
HOOK_TIMEOUT = 90        # agy の hooks.json に書く、この橋渡しの制限時間 (秒)
DEADLINE_MARGIN = 20     # 打ち切られる前に答えを返すための余裕 (秒)。結果の待ち (RESULT_GRACE)・記録の写しの後始末
                         # (CLEANUP_BUDGET)・起動と出力の時間を、HOOK_TIMEOUT の内に収める
RESULT_GRACE = 6         # 打ち切ったフックの後始末 (子の終了と回収) を待つ時間 (秒)。余裕より短くする
# 利用者が止めた・エラーで止まったときは、終了時のゲートで続行させない
NO_GATE_REASONS = ("USER_CANCELED", "ERROR", "MAX_INVOCATIONS",
                   "MAX_FORCED_INVOCATIONS", "MAX_TOKEN_BUDGET_EXCEEDED")
FAILED_HOOK = "（失敗したら止める設定のフックが、動かせなかったか失敗した）"
USER_REQUEST = re.compile(r"<USER_REQUEST>\n?(.*?)\n?</USER_REQUEST>", re.S)


def settings_path():
    return os.environ.get("AGY_BRIDGE_SETTINGS") or os.path.join(HOME, ".claude", "settings.json")


def skip_pattern():
    """動かさないフックの名前の式 (AGY_BRIDGE_SKIP)。読めない式なら警告して既定の式にする。"""
    try:
        return re.compile(os.environ.get("AGY_BRIDGE_SKIP") or r"agent-state-hook")
    except (re.error, OverflowError, RecursionError, ValueError):
        sys.stderr.write("WARN: AGY_BRIDGE_SKIP を正規表現として読めないので、既定の式を使う\n")
        return re.compile(r"agent-state-hook")


def skipped(skip, words, until):
    """フックのコマンドの語のどれかが、動かさない式に一致するか。

    既定の式 (文字列 agent-state-hook) はその場で調べる。利用者が決めた式は、照合が長引くことがあるので
    別のプロセスで時間の上限つきで調べ、決められなければ除外しない (フックは動かす)。
    """
    if skip.pattern == "agent-state-hook":
        return any("agent-state-hook" in w for w in words)
    for w in words:
        budget = min(MATCH_BUDGET, until - time.monotonic())
        hit = within(budget + 1, regex_hits, skip.pattern, w, budget)[1] if budget > 0 else None
        if hit:
            return True
    return False


def absolute(path, cwd):
    """ファイルの道具のパスを絶対パスにする (Claude Code はフックへ絶対パスを渡す)。"""
    if not isinstance(path, str) or not path:
        return path
    path = os.path.expanduser(path)
    if os.path.isabs(path) or not cwd:
        return path
    return os.path.normpath(os.path.join(cwd, path))


def path_is_ambiguous(path, cwd, workspaces=()):
    """読み方によって、指すファイルが変わるパスか。

    - 相対パスで、cwd から読むか作業フォルダ (workspacePaths) から読むかで別のファイルになる
    - 「..」をリンクより先に畳むか後に畳むかで別のファイルになる
    フックに渡すパスは cwd から読んで「..」を畳んだもの。道具が別の読み方で開くと、フックが
    調べたのと別のファイルになりうるので、どの読み方でも同じファイルになるパスだけを通す。
    """
    if not isinstance(path, str) or not path:
        return False
    path = os.path.expanduser(path)
    if os.path.isabs(path):
        bases = [""]
    else:
        bases = [b for b in [cwd] + [w for w in workspaces if isinstance(w, str)] if b]
    targets = set()
    for b in bases:
        joined = os.path.join(b, path)
        targets.add(resolve(joined))
        targets.add(resolve(os.path.normpath(joined)))
    return len(targets) > 1


def resolve(path):
    """リンクをたどった先のパス。まだ無いファイルはそのまま通し、権限が無い・リンクが輪になっている
    などでたどれないときは OSError (呼んだ側で「確かめられなかった」になる)。"""
    real = os.path.realpath(path)
    try:
        os.stat(path)               # realpath は、たどれないことを黙って通すので、ここで確かめる
    except (FileNotFoundError, NotADirectoryError):
        pass
    return real


UNSELECTED = ("（動かすフックを選ぶ処理が失敗し、フックで調べられないので止めた。Claude Code の設定ファイルと"
              "プラグインの一覧が、JSON として読めるかを確かめる）")
UNCHECKED_PATH = ("（パスの指す先を時間の内に確かめられなかった。フックが調べるファイルと道具が開くファイルが"
                  "同じと言えないので止めた）")
AMBIGUOUS_PATH = ("（このパスは、読み方 (相対パスの基準、リンクと「..」の順) によって別のファイルを指す。"
                  "フックが調べるファイルと道具が開くファイルを同じにできないので止めた。"
                  "「..」の無い絶対パスで指定する）")


def convert_tool(name, args, cwd=""):
    """agy の道具の名前と引数を Claude Code の形にする。対応が無いものはそのまま返す。"""
    a = args if isinstance(args, dict) else {}
    if name in ("write_file", "edit_file", "read_file"):
        a = dict(a, Path=absolute(a.get("Path", ""), cwd))
    if name == "run_command":
        return "Bash", {"command": a.get("CommandLine", "")}
    if name == "write_file":
        return "Write", {"file_path": a.get("Path", ""), "content": a.get("Content", "")}
    if name == "edit_file":
        return "Edit", {"file_path": a.get("Path", ""), "old_string": a.get("Target", ""),
                        "new_string": a.get("Replacement", "")}
    if name == "read_file":
        # 行の範囲 (StartLine・EndLine・ByteOffset) は渡さない。行番号の起点と終端を含むかが agy の文書に
        # 書かれておらず、違う範囲をフックに見せることになるので、ファイル全体を読むものとしてフックに見せる
        return "Read", {"file_path": a.get("Path", "")}
    if name == "call_mcp_tool":
        # 遅れて読み込む MCP の道具は、この包みの名前で届く (引数 ServerName・ToolName・Arguments)。
        # Claude Code の MCP の道具の名前 mcp__<server>__<tool> に直す
        server, tool = a.get("ServerName"), a.get("ToolName")
        if isinstance(server, str) and server and isinstance(tool, str) and tool:
            inner = a.get("Arguments")
            if isinstance(inner, str):
                try:
                    inner = json.loads(inner)
                except ValueError:
                    pass
            return "mcp__%s__%s" % (server, tool), inner if isinstance(inner, dict) else {}
    if name == "search_web":
        inp = {"query": a.get("query", "")}
        if isinstance(a.get("domain"), str) and a["domain"]:
            inp["allowed_domains"] = [a["domain"]]      # 検索を絞るドメイン (指定が無ければ入れない)
        return "WebSearch", inp
    return name, a


def convert_transcript(lines, cwd=""):
    """agy の記録の各行 (JSON の文字列) を Claude Code の記録の行 (dict) の並びにする。

    利用者の発言は type: user の文字列、モデルの返事と道具の呼び出しは type: assistant、
    道具の結果は type: user の tool_result にする。差し込まれた通知など、
    道具の呼び出しに対応しない行は利用者の発言と紛れないよう捨てる。
    """
    out, pending = [], []
    for line in lines:
        try:
            d = json.loads(line)
        except Exception:
            continue
        if not isinstance(d, dict):
            continue
        ts = d.get("created_at", "")
        kind = d.get("type")
        content = d.get("content")
        step = d.get("step_index")
        if kind == "USER_INPUT":
            text = content if isinstance(content, str) else ""
            m = USER_REQUEST.search(text)
            if m:
                text = m.group(1)
            pending = []
            out.append({"type": "user", "timestamp": ts, "message": {"role": "user", "content": text}})
        elif kind == "PLANNER_RESPONSE":
            blocks = []
            if isinstance(content, str) and content:
                blocks.append({"type": "text", "text": content})
            calls = d.get("tool_calls")
            for i, call in enumerate(calls if isinstance(calls, list) else []):
                if not isinstance(call, dict):
                    continue
                name, inp = convert_tool(call.get("name", ""), call.get("args"), cwd)
                tid = "agy_%s_%d" % (step, i)
                pending.append(tid)
                blocks.append({"type": "tool_use", "id": tid, "name": name, "input": inp})
            if blocks:
                out.append({"type": "assistant", "timestamp": ts,
                            "message": {"role": "assistant", "content": blocks}})
        elif (pending and isinstance(content, str)
              and kind != "SYSTEM_MESSAGE" and d.get("source") == "MODEL"):
            # 道具の結果は source: MODEL の行 (1.5.25 では type: GENERIC)。途中に差し込まれる
            # システムの通知 (source: SYSTEM) や source の無い行を結果と取り違えない。1 回の返事で道具を複数呼んだとき、
            # 結果は終わった順でなく呼んだ順に記録される (1.5.25 で実測) ので、先頭から対応させる
            tid = pending.pop(0)
            block = {"type": "tool_result", "tool_use_id": tid, "content": content}
            if d.get("status") not in (None, "DONE"):
                block["is_error"] = True
            out.append({"type": "user", "timestamp": ts,
                        "message": {"role": "user", "content": [block]}})
    return out


def within(budget, fn, *args):
    """fn(*args) を budget 秒まで待つ。("ok", 結果) / ("late", None) / ("error", None) を返す。

    応答しない置き場のファイルを読んで、持ち時間を使い切るのを防ぐ。待つのをやめた読み取りは
    裏に残るが、結果は使わない。
    """
    box = {}

    def work():
        try:
            box["value"] = fn(*args)
        except Exception:
            box["error"] = True

    t = threading.Thread(target=work, daemon=True)
    try:
        t.start()
    except Exception:               # スレッドを作れなかった
        return "error", None
    t.join(budget)
    if "value" in box:
        return "ok", box["value"]
    return ("error", None) if "error" in box else ("late", None)


def read_entries(src, cwd=""):
    """agy の記録を読み、Claude Code の形の行の並びにする。"""
    # 行は改行だけで区切る (文字列の中の、改行に似た文字で 1 件を割らない)
    with open(os.path.expanduser(src), encoding="utf-8", newline="\n") as fh:
        return convert_transcript(fh, cwd)


STALE_COPY = 600     # これより古い写し (秒) は、途中で止まった呼び出しの残り。次の呼び出しが消す


def remove_stale_copies():
    now = time.time()
    for name in os.listdir(CACHE_DIR):
        path = os.path.join(CACHE_DIR, name)
        try:
            if name.endswith(".jsonl") and now - os.stat(path).st_mtime > STALE_COPY:
                os.unlink(path)
        except OSError:
            pass


def write_transcript(src, conversation_id, cwd="", made=None, cancel=None, reader=None):
    """agy の記録を写した Claude Code の形の記録を書き、(パス, 行の並び) を返す。
    記録を読めなければ ("", [])。読めたが写しを作れなければ ("", 行の並び) (直前の返事などは渡せる)。

    made (一覧) があれば、写しを作る前にそのパスを入れる (呼んだ側が、途中までの写しも消せる)。
    cancel (threading.Event) が立っていたら、作らないか、作ったものを消して ("", []) を返す
    (呼んだ側が待つのをやめた後)。
    reader は記録の読み方 (無ければ agy の記録の形。Codex の橋渡しが差し替える)。
    """
    if not re.fullmatch(r"[A-Za-z0-9_-]+", conversation_id or ""):
        return "", []
    try:
        entries = (reader or read_entries)(src, cwd)
    except Exception:
        return "", []
    try:
        # 写した会話は持ち主だけが読めるようにする (元の記録より緩い権限にしない)
        os.makedirs(CACHE_DIR, mode=0o700, exist_ok=True)
        os.chmod(CACHE_DIR, 0o700)
        remove_stale_copies()
        # 同じ会話で橋渡しが同時に動いても互いの記録を置き換えないよう、呼び出しごとの名前にする
        # (handle が、フックを動かし終えたら消す)
        # 新しいファイルとして作る (同じ名前のものが残っていても、それを開き直さない)
        if cancel is not None and cancel.is_set():
            return "", []
        fd, dst = tempfile.mkstemp(prefix="%s." % conversation_id, suffix=".jsonl", dir=CACHE_DIR)
    except Exception:
        return "", entries
    try:
        if made is not None:
            made.append(dst)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            # フォルダや新しいファイルに ACL (権限の数字のほかの許可) が付いていたら、持ち主だけに
            # 絞れていない。確かめられないときも、会話は書かない (写しなしで進む)
            if has_acl(CACHE_DIR) is not False or has_acl(dst) is not False:
                raise OSError("写しの置き場に ACL が付いているか、付いていないと確かめられない")
            for e in entries:
                fh.write(json.dumps(e, ensure_ascii=False) + "\n")
        if cancel is not None and cancel.is_set():
            raise OSError("待つのをやめた後に書き終えた")    # 呼んだ側はもう結果を見ない
        return dst, entries
    except Exception:
        try:                        # 途中まで書いた記録を残さない
            os.unlink(dst)
        except OSError:
            pass
        return "", entries


def last_assistant_text(entries):
    for e in reversed(entries):
        if e.get("type") != "assistant":
            continue
        texts = [b.get("text", "") for b in e["message"]["content"] if b.get("type") == "text"]
        if texts:
            return "\n".join(texts)
    return ""


def pending_tool_use_id(entries, tool, tool_input):
    """写した記録の中で、今から動く道具の呼び出し (結果がまだ無いもの) の ID。見つからなければ空文字。

    フックが tool_use_id で記録の中の呼び出しを探せるよう、記録と同じ ID を入力に入れる。
    """
    answered = set()
    for e in entries:
        if e.get("type") == "user" and isinstance(e["message"]["content"], list):
            answered.update(b.get("tool_use_id") for b in e["message"]["content"])
    for e in reversed(entries):
        if e.get("type") != "assistant":
            continue
        for b in e["message"]["content"]:
            if (b.get("type") == "tool_use" and b["id"] not in answered
                    and b.get("name") == tool and b.get("input") == tool_input):
                return b["id"]
        break       # 見るのは最後の返事だけ
    return ""


def matcher_hits(matcher, tool):
    """matcher に一致するか。照合できない式は、見逃さないために一致として扱う。"""
    return matcher_state(matcher, tool) != "miss"


def matcher_state(matcher, tool, until=None):
    """matcher との照合の結果: "hit" (一致) / "miss" (不一致) / "unknown" (照合できない)。

    Claude Code の matcher の決まり: 空と * は全部、名前を | か , で並べたもの (前後の空白は可) は
    名前の一致、ほかは JavaScript の正規表現。正規表現は、Python でも同じ結果になると言える書き方
    (js_regex) だけを照合する。そう言えない書き方、読めない式、時間の内に終わらない照合は "unknown"。
    "unknown" のフックは、見逃さないために動かすが、そのフックの「許可」は採らない。
    until (time.monotonic の値) があれば、照合に使う時間をそこまでにする。
    """
    if not matcher or matcher == "*":
        return "hit"
    if re.fullmatch(r"[A-Za-z0-9_|, -]+", matcher):
        return "hit" if tool in [x.strip() for x in re.split(r"[|,]", matcher)] else "miss"
    rx = js_regex(matcher)
    hit = None
    # 道具の名前に改行や ASCII でない文字があると、$ や \s の意味が JavaScript と変わりうる
    if rx is not None and re.fullmatch(r"[\x20-\x7e]*", tool):
        budget = MATCH_BUDGET if until is None else min(MATCH_BUDGET, until - time.monotonic())
        # 照合のプロセスの起動そのものが固まることもあるので、待つのも時間の上限つき
        hit = within(budget + 1, regex_hits, rx, tool, budget)[1] if budget > 0 else None
    if hit is None:
        sys.stderr.write("WARN: matcher を JavaScript と同じ結果で照合できないので、一致したものとして"
                         "フックを動かす (このフックの許可は採らない): %s\n" % matcher)
        return "unknown"
    return "hit" if hit else "miss"


MATCH_BUDGET = 3     # 正規表現の matcher 1 つの照合に使える時間 (秒)
MATCH_TOTAL = 10     # 1 回の呼び出しで、正規表現の matcher の照合ぜんぶに使える時間 (秒)


def regex_hits(rx, tool, budget=MATCH_BUDGET):
    """正規表現 rx が tool に一致するか。式を読めない・時間の内に終わらないときは None。

    式によっては照合が終わらないほど長くかかり、その間は Python のほかのスレッドも進まない。
    別のプロセスで照合して、時間で打ち切る (名前を並べただけの matcher はここを通らない)。
    """
    code = ("import re, sys\ntry:\n    hit = re.search(sys.argv[1], sys.argv[2]) is not None\n"
            "except Exception:\n    sys.exit(2)\nsys.exit(0 if hit else 1)")
    try:
        p = subprocess.run([sys.executable or "python3", "-I", "-S", "-c", code, rx, tool],
                           stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                           timeout=budget)
    except Exception:
        return None
    return {0: True, 1: False}.get(p.returncode)


# バックスラッシュの後に来てよい文字 (JavaScript と Python で同じ意味になるもの)
SAME_ESCAPES = set("dDwWsS") | set(".-_()[]|*+?\\/^$ ,:")


def js_regex(rx):
    r"""JavaScript の正規表現を、同じ結果になる Python の正規表現に直す。そう言えない書き方があれば None。

    通すのは、どちらでも同じ意味の書き方だけ: 文字、. ^ $ |、( ) と (?: ) と先読み (?= ) (?! )、
    後読み (?<= ) (?<! )、名前つきグループ (?<name> ) (Python の (?P<name> ) に直す)、* + ? とその
    最短一致、[ ] の文字の集まり、\d \w \s \b とその大文字、記号のエスケープ。
    空の文字の集まり [^] (どの 1 文字にも一致) と [] (何にも一致しない) は Python に無いので書き換える。
    それ以外 (参照 \1 \k<name>、{ } の回数指定、\a などの英字のエスケープ、(?i) などの指定、
    *+ などの書き方) は、JavaScript と Python で意味が違うか、違わないと言い切れないので None。
    """
    out, i, in_class, prev = [], 0, False, ""
    while i < len(rx):
        c = rx[i]
        if c == "\\":
            n = rx[i + 1:i + 2]
            if not n or not (n in SAME_ESCAPES or (n in "bB" and not in_class)):
                return None
            out.append(rx[i:i + 2])
            i, prev = i + 2, "\\"
            continue
        if c in "{}":
            return None
        if in_class:
            if c == "[":
                return None
            in_class = c != "]"
        elif rx.startswith("[^]", i):       # JavaScript では「どの 1 文字にも一致」
            out.append("[\\s\\S]")
            i, prev = i + 3, "]"
            continue
        elif rx.startswith("[]", i):        # JavaScript では「何にも一致しない」
            out.append("(?!)")
            i, prev = i + 2, "]"
            continue
        elif c == "[":
            in_class = True
        elif c == "(" and rx[i + 1:i + 2] == "?":
            if rx[i + 2:i + 3] in (":", "=", "!") or rx[i + 2:i + 4] in ("<=", "<!"):
                pass
            elif re.match(r"\(\?<[A-Za-z_][A-Za-z0-9_]*>", rx[i:]):
                out.append("(?P<")
                i, prev = i + 3, "<"
                continue
            else:
                return None
        elif c == "+" and prev in ("*", "+", "?"):
            return None                     # *+ ++ ?+ は、Python では別の意味の書き方
        out.append(c)
        i, prev = i + 1, c
    return None if in_class else "".join(out)


def expand_project_dir(text, project_dir, env=None):
    """シェルを通さない形のコマンドと引数にある $CLAUDE_PROJECT_DIR と、env (プラグインの環境変数) の ${名前} を置き換える。

    1 回でまとめて置き換える。入れた値の中に ${名前} と読める文字があっても、もう一度は置き換えない。
    """
    values = dict(env or {}, CLAUDE_PROJECT_DIR=project_dir)
    return re.sub(r"\$\{([A-Za-z0-9_]+)\}|\$(CLAUDE_PROJECT_DIR)(?![A-Za-z0-9_])",
                  lambda m: values.get(m[1] or m[2], m[0]), text)


@contextlib.contextmanager
def file_lock(path, wait=None):
    """path のロックを取っている間だけ中を動かす。wait 秒 (None なら無期限) で取れなければ TimeoutError。

    待つのを呼び出したスレッドで行うので、「取れなかった」と答えた後に中が動くことは無い。
    """
    with open(path, "w") as lock:
        until = None if wait is None else time.monotonic() + wait
        while fcntl:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if until is not None and time.monotonic() >= until:
                    raise TimeoutError("%s 秒待ってもロックを取れない: %s" % (wait, path)) from None
                time.sleep(0.1)
        yield


# 名前だけのコマンドを探す場所。PATH の短い cron からも見つかるよう、決めておく
COMMAND_DIRS = ("~/.local/bin", "/opt/homebrew/bin", "/usr/local/bin", "/usr/bin", "/bin")


def find_command(command, home, use_path=False):
    """コマンドの実体のパス。無ければ None。

    use_path なら PATH も見る。順は ~/.local/bin、PATH、残りの決まった場所。付けなければ、cron と端末で結果が変わらない。
    """
    paths = [command] if os.path.isabs(command) else \
        [os.path.join(d.replace("~", str(home)), command) for d in COMMAND_DIRS]
    if use_path:
        paths.insert(1, shutil.which(command))
    return next((p for p in paths if p and os.path.isfile(p) and os.access(p, os.X_OK)), None)


def behind_link(path):
    """開けなかった path がリンクか、途中のフォルダが切れたリンクか。そうなら「置いていない」とは言えない。"""
    path = os.path.abspath(path)
    if os.path.islink(path):
        return True
    while os.path.dirname(path) != path:
        path = os.path.dirname(path)
        if os.path.islink(path) and not os.path.exists(path):
            return True
    return False


def load_if_placed(path, default):
    """JSON のファイルを読む。置いていなければ default。リンク先が無いときや、中身が壊れているときは例外。"""
    try:
        with open(path, encoding="utf-8-sig") as fh:
            return json.load(fh)
    except FileNotFoundError:
        if behind_link(path):
            raise
        return default


REREAD_WAITS = (0.2, 0.2)       # 読めなかったときに、読み直すまで置く間 (秒)


def reread(fn, *args):
    """fn(*args)。読めなければ、間を置いて読み直す。書き換えの途中では、空や書きかけに見えたり、一瞬無くなったりする。"""
    for wait in REREAD_WAITS:
        try:
            return fn(*args)
        except (OSError, ValueError):
            time.sleep(wait)
    return fn(*args)


def item(data, key, kind):
    """data の key の項目。書いていなければ空の kind。kind でなければ (null も) TypeError。空とみなすと、壊れた設定に気づけない。"""
    value = data.get(key, kind())
    if not isinstance(value, kind):
        raise TypeError("%s の形が違う" % key)
    return value


def read_settings():
    return load_if_placed(settings_path(), {})


# フックを動かさないプラグイン (「プラグイン@マーケットプレイス」の名前)。codex の Stop のフックは Codex を起動するので、
# Codex の Stop から動かすと入れ子になる。agy・Hermes でも、持ち時間の内に終わらず結果を使えない
SKIP_PLUGINS = ("codex@openai-codex",)


def plugin_groups(conf, event):
    """有効なプラグインのフックの組を (組, プラグインの環境変数) の並びで返す。SKIP_PLUGINS の分は除く。

    プラグインの hooks/hooks.json と、plugin.json の hooks (パス・中身・その並び) を読む。中身を直接書く形は、
    イベント名の表だけ ({"hooks": …} で包んだ形は、Claude Code 2.1.358 でも動かない)。
    読めないファイルは、そのファイルだけ飛ばす。plugin.json を読めないプラグインは、全部飛ばす (どちらも 2.1.358 の実測と同じ)。
    プラグインの一覧を読めないときと、一覧や enabledPlugins の形が違うときは例外。一覧が無ければ、入れたプラグインは無い。
    """
    enabled = item(conf, "enabledPlugins", dict)
    if True not in enabled.values():
        return []
    base = os.path.join(os.path.dirname(settings_path()), "plugins")

    def load(path):
        with open(path, encoding="utf-8-sig") as fh:
            return json.load(fh)

    installed = item(load_if_placed(os.path.join(base, "installed_plugins.json"), {}), "plugins", dict)
    out = []
    for name in enabled:
        if enabled[name] is not True or name in SKIP_PLUGINS:
            continue
        entries = item(installed, name, list)
        try:
            for entry in entries:
                if entry.get("scope") != "user":
                    continue
                root = entry["installPath"]
                env = {"CLAUDE_PLUGIN_ROOT": root,
                       "CLAUDE_PLUGIN_DATA": os.path.join(base, "data", re.sub(r"[^A-Za-z0-9_-]", "-", name))}
                manifest = os.path.join(root, ".claude-plugin", "plugin.json")
                default = os.path.join(root, "hooks", "hooks.json")
                files, maps, found = [default] if os.path.isfile(default) else [], [], []
                extra = load(manifest).get("hooks") if os.path.isfile(manifest) else None
                for x in extra if isinstance(extra, list) else [extra]:
                    if isinstance(x, str):
                        path = os.path.normpath(os.path.join(root, x))
                        if path not in files:
                            files.append(path)
                    elif isinstance(x, dict):
                        maps.append(x)
                for x in files + maps:      # 1 つを読めなくても、ほかのファイルの止めるフックを落とさない
                    try:
                        found += [(g, env) for g in (load(x)["hooks"] if isinstance(x, str) else x).get(event) or []]
                    except Exception as e:
                        sys.stderr.write("WARN: プラグイン %s のフックのうち、読めない %s の分は動かさない: %r\n"
                                         % (name, x if isinstance(x, str) else "plugin.json の中身", e))
                out += found
        except Exception as e:
            sys.stderr.write("WARN: プラグイン %s のフックを読めないので動かさない: %r\n" % (name, e))
    return out


ASSIGNMENT = re.compile(r"[A-Za-z_][A-Za-z0-9_]*\+?=")
# 前に付いても、後ろのコマンドを動かすだけの語 (Claude Code の許可の規則が除くものと同じ)。語を空白 1 つでつないだ形と照合する。
# 外すのは、オプションが無いときだけ。オプションがあれば LAUNCHERS として扱う
WRAPPERS = re.compile(r"(?:timeout [0-9.]+[smhd]? |(?:time|nohup|nice|command|builtin) )(?!-)")
# 後ろに書いたコマンドを動かす語。1 行目と 2 行目は、Claude Code 2.1.358 が後ろのコマンドも照合することを確かめた物。
# 3 行目は、確かめていないが同じ働きの物。どこからがコマンドかは、オプションの決まりを知らないと分からない
LAUNCHERS = re.compile(r"(?:\S*/)?(?:timeout|time|nice|nohup|stdbuf|builtin|command(?!\s+-[vV]\b)"
                       r"|env|xargs|exec|sudo|setsid|ionice|chrt|taskset|flock|watch"
                       r"|doas|runuser|setpriv|prlimit|numactl|chroot|unshare|nsenter|systemd-run|strace|parallel|caffeinate"
                       r")(?:\s|$)")
# 値の決まらない所などに置く印。$() のあった所、$VAR の前、引用符の中の空白
SUBST, VAR, SPACE = "\0", "\1", "\2"
SIMPLE_VAR = re.compile(r"\$(?:[A-Za-z_][A-Za-z0-9_]*|[0-9@*#?!$-]|\{(?:[A-Za-z_][A-Za-z0-9_]*|[0-9]+|[@*#?!$-])\})")
SEPARATOR = re.compile(r"&&|\|\||\|&|;(?!;)|\||&|\n")
REDIRECT = re.compile(r"&>>?|>>|>\||>&|<&|<>|[<>](?![<>(&|])")
RESERVED = ("if", "then", "elif", "else", "fi", "for", "while", "until", "do", "done", "case", "esac", "select", "function",
            "!", "[[", "coproc")


class Unsure(Exception):
    """シェルのコマンドを、確実には読み取れない。"""


def read_commands(text):
    """シェルのコマンドを (コマンドの並び, 展開の有無) に読む。確実に読める書き方だけを読み、ほかは全部 Unsure にする。

    コマンドは (語の並び, 終わりの位置)、語は (引用符を除いた文字, 始まりの位置)。$() の中のコマンドも並びに入る。

    読むのは次の物だけ。ここに無い記号や形が 1 つでもあれば Unsure (知らない形を「読めた」にしない):
      - 引用符の外の文字: 文字と数字、_ - . / : = , + @ % ^ ~ * ? [ ] !、語の途中の #、{} という 2 文字、
        ASCII でない印字できる文字
      - '…' と "…"。"…" の中の逆斜線は、後ろが $・逆引用符・改行でないときだけ
      - $名前、${名前}、$1 や $? など。引用符の外の $(…) (中も同じ決まりで読む)
      - 区切り: && || ; | |& & 改行。語の始まりの # から行の終わりまでの注釈
      - 入出力の向け先: > >> < >| >& <& <> &> &>> と、その後ろの 1 語 (コマンドの語には入れない)
    Unsure になる主な物: 引用符の外の逆斜線、逆引用符、"…" の中の $()、{a,b}、括弧、制御構文、ヒアドキュメント、$((…))、
    $'…'、名前だけでない ${…}、値に引用符のある代入、閉じていない引用符、$() の直後の #、>&- と <&-、
    空白・タブ・改行のほかの空白と制御文字。
    """
    commands, expands = [], []
    if any(mark in text for mark in (SUBST, VAR, SPACE)):
        raise Unsure

    def expansion(i, quoted):
        """text[i] の $ から読んだ (語に足す文字, 次の位置)。"""
        m = SIMPLE_VAR.match(text, i)
        if m:
            expands.append(True)
            return VAR + m.group(), m.end()
        if not quoted and text.startswith("$(", i) and not text.startswith("$((", i):
            expands.append(True)
            return SUBST, block(i + 2, ")")
        if quoted and text[i + 1:i + 2] not in ("(", "{", "["):
            return "$", i + 1
        raise Unsure

    def spaces(s):
        return re.sub(r"\s", SPACE, s)

    def double(i):
        """二重引用符の中身を text[i] から読んだ (文字, 閉じる引用符の次の位置)。"""
        out = ""
        while text[i:i + 1] != '"':
            c = text[i:i + 1]
            if c == "\\" and text[i + 1:i + 2] not in ("", "$", "`", "\n"):
                out += text[i + 1] if text[i + 1] in '"\\' else c + spaces(text[i + 1])
                i += 2
            elif c == "$":
                add, i = expansion(i, True)
                out += add
            elif c in ("", "\\", "`"):
                raise Unsure
            else:
                out += spaces(c)
                i += 1
        return out, i + 1

    def block(i, end):
        """text[i] から end (最後までなら空) までのコマンドを commands に足し、次の位置を返す。"""
        words, word, at, quoted, target = [], None, i, False, False

        def flush():
            nonlocal word, quoted, target
            if word is not None and target:
                target = False          # 向け先は、コマンドの語ではない
            elif word is not None:
                if quoted and ASSIGNMENT.match(word) and all(ASSIGNMENT.match(w) for w, _ in words):
                    raise Unsure        # 値に引用符のある代入。Claude Code 2.1.358 も、条件を見ずに動かす
                words.append((word, at))
            word, quoted = None, False

        def finish(i):
            nonlocal words
            flush()
            if target or (words and words[0][0] in RESERVED):
                raise Unsure
            if words:
                commands.append((words, i))
            words = []

        while True:
            c = text[i:i + 1]
            if c == end:
                finish(i)
                return i + len(end)
            to = REDIRECT.match(text, i)
            sep = SEPARATOR.match(text, i)
            if to:
                if word is not None and not quoted and word.isdigit() and c != "&" and not target:
                    word = None         # 2> の 2 は、語ではなく出力の番号
                flush()
                if target or (to.group()[-1] == "&" and text.startswith("-", to.end())):
                    raise Unsure        # 2>&-x の x は、向け先ではなく次の語になる
                target, i = True, to.end()
            elif sep:
                finish(i)
                i = sep.end()
            elif c in (" ", "\t"):
                flush()
                i += 1
            elif c == "#" and word is None:
                i = text.find("\n", i)
                i = len(text) if i < 0 else i
            else:
                if word is None:
                    word, at = "", i
                if c == "'":
                    close = text.find("'", i + 1)
                    if close < 0:
                        raise Unsure
                    word, quoted, i = word + spaces(text[i + 1:close]), True, close + 1
                elif c == '"':
                    add, i = double(i + 1)
                    word, quoted = word + add, True
                elif c == "$":
                    add, i = expansion(i, False)
                    word += add
                elif text.startswith("{}", i):
                    word, i = word + "{}", i + 2
                elif c == "#" and word.endswith(SUBST):
                    raise Unsure        # Claude Code 2.1.358 は、条件を見ずに動かす
                elif c and (c.isalnum() or c in "_-./:=,+@%^~*?[]!#" or (ord(c) > 127 and c.isprintable())):
                    word, i = word + c, i + 1
                else:
                    raise Unsure

    block(0, "")
    return commands, bool(expands)


def if_state(cond, tool, tool_input):
    """フックの if 条件の結果: "hit" / "miss" / "unknown" (Claude Code が条件を見ずに動かす場合) / None (再現できない形)。

    再現するのは「Bash」「Bash(*)」「Bash()」(全部)、「Bash(先頭*)」(と、同じ意味の「Bash(先頭:*)」)、* の無い
    「Bash(完全一致)」。決まりは Claude Code の文書 (hooks の How if patterns match Bash commands と permissions) と
    2.1.358 の実測: 区切りごとのコマンドと $() の中を見る、前の VAR=値 は除く、「先頭 *」は引数の無い形にも一致する、
    コマンドは書かれたままの形と、引用符・余分な空白・向け先を除いた形の両方で照合する。

    "hit" と "miss" は、コマンドの全体を確実に読み取れたときだけ (読み取れる書き方は read_commands の説明)。次の物は "unknown":
      - read_commands が Unsure にしたもの
      - コマンド名に展開・* ? [・引用符の中の空白があるもの、空のもの
      - コマンド名より長い条件で、$() か $VAR があるもの (「git push*」と「git push $X」のように、展開を含まない所だけで
        条件に一致すれば "hit")
      - 条件そのものに $ があり、コマンドに展開があって、書かれたままの文字が一致するもの
      - 引用符の中の空白を、語の区切りとみなせば一致するもの
      - sudo・env・xargs など (LAUNCHERS) にオプションが付いているもの、後ろに条件の最初の語か展開があるもの
    "unknown" のフックは、見逃さないために動かすが、そのフックの「許可」は採らない (claude_hooks の 4 つ目)。
    """
    m = re.fullmatch(r"Bash(?:\((.*)\))?", cond, re.S) if isinstance(cond, str) else None
    if not m:
        return None
    if tool != "Bash":
        return "miss"
    want = (m.group(1) or "").strip()
    if want in ("", "*"):
        return "hit"
    if "*" in want[:-1] or want.endswith("\\*"):
        return None
    prefix = want[:-1] if want.endswith("*") else None
    if prefix and prefix.endswith(":"):
        prefix = prefix[:-1] + " "
    command = tool_input.get("command") if isinstance(tool_input, dict) else None
    if not isinstance(command, str):
        return "unknown"
    try:
        commands, expands = read_commands(command)
    except (Unsure, RecursionError):
        return "unknown"

    def matches(text):
        return (text == want if prefix is None else
                text.startswith(prefix) or (prefix.endswith(" ") and text == prefix.rstrip()))

    unsure = False
    for words, end in commands:
        while True:
            while words and ASSIGNMENT.match(words[0][0]):
                words = words[1:]
            if not words:               # 代入だけ。$() の中のコマンドは、別に並びに入っている
                break
            part = " ".join(w for w, _ in words)
            shown = part.replace(VAR, "")
            if matches(command[words[0][1]:end].strip()) or matches(shown):
                # 条件に $ があれば、書かれたままの文字が同じでも、展開した後のコマンドが同じとは限らない
                return "unknown" if expands and "$" in want else "hit"
            loose = shown.replace(SPACE, " ").split()
            unsure = unsure or matches(" ".join(loose))
            wrapper = WRAPPERS.match(part)
            if wrapper:
                words = words[wrapper.group().count(" "):]
                continue
            name = words[0][0]
            if LAUNCHERS.match(part):
                # どこからがコマンドか分からない。条件の最初の語が後ろのどこかにあるか、展開があれば、一致しうる。
                # この語に付いたオプションは、値の中にコマンドを書けるもの (env --split-string=…) があるので、
                # 1 つでもあれば読めたことにしない。後ろの語より後のオプションは、中に条件の最初の語があるときだけ
                first = ((want if prefix is None else prefix).split() or [""])[0]
                whole_word = prefix is None or " " in prefix
                rest = [w for w in loose[1:] if not ASSIGNMENT.match(w)]
                unsure = unsure or SUBST in part or VAR in part or rest[:1] and rest[0].startswith("-") or any(
                    w == first if whole_word else w.startswith(first) for w in loose[1:]) or any(
                    w.startswith("-") and first in w for w in rest)
            elif not name or name in RESERVED or (name != "[" and re.search(r"[*?\[\0\1\2]", name)):
                unsure = True
            break
    if unsure or (expands and " " in (want if prefix is None else prefix.strip())):
        return "unknown"
    return "miss"


class Unreadable(Exception):
    """Claude Code の設定かプラグインの一覧があるのに、読めなかった。"""


def hook_groups(event):
    """Claude Code の設定と有効なプラグインにある、このイベントのフックの組を (組, プラグインの環境変数) の並びで返す。

    設定かプラグインの一覧を、読み直しても (reread) 読めなかったときは、WARN を書く。道具の前 (PreToolUse) では、止めるフックがあったかもしれない
    ので Unreadable にし、呼び出し側が道具を止める。ほかのイベントでは、読めた分だけを返す。
    設定ファイルを置いていないのは「読めなかった」に入れない (フックなし)。
    """
    def unreadable(what, status):
        sys.stderr.write("WARN: %sを%s読めなかったので、そのフックを動かせない\n"
                         % (what, " %s 秒で" % SETTINGS_BUDGET if status == "late" else ""))
        if event == "PreToolUse":
            raise Unreadable(what)

    status, conf = within(SETTINGS_BUDGET, reread, read_settings)
    groups = []
    if status == "ok":
        try:
            if conf.get("disableAllHooks") is True:     # Claude Code でフックを全部止めてあれば、agy でも動かさない
                return []
            groups = [(g, {}) for g in item(item(conf, "hooks", dict), event, list)]
        except Exception:                               # JSON ではあるが、設定の形でない
            status = "error"
    if status != "ok":
        unreadable("Claude Code の設定 (%s) " % settings_path(), status)
        return []
    status, found = within(SETTINGS_BUDGET, reread, plugin_groups, conf, event)
    if status != "ok":
        unreadable("プラグインの一覧", status)
    return groups + (found if status == "ok" else [])


UNSUPPORTED_IF = set()      # 動かさないと知らせた if 条件 (1 回の呼び出しで同じ文を繰り返さない)


def claude_hooks(event, tool, project_dir="", tool_input=None, groups=None, match_until=None):
    """Claude Code の設定と有効なプラグインから、このイベントで動かす command フックを順に返す。

    1 回の呼び出しで何度も使うときは、groups (hook_groups の結果) と match_until (照合を終える時刻) を渡して共用する。

    1 本は (コマンド, 制限時間, 失敗したら止めるか, 条件に確かに一致したか, プラグインの環境変数)。コマンドは、args つきなら引数の並び
    (シェルを通さない)、無ければシェルに渡す文字列 (Claude Code は macOS と Linux では、
    shell の指定が無くても "bash" でも sh で動かすので、同じく sh)。3 つ目は onFailure: "block" の指定で、
    ツール前のフックに限り、起動できない・時間切れ・0 と 2 以外の終了コード・決まりに合わない
    出力を「止める」として扱う。次のフックは動かさない:
      - if 条件が if_state で再現できる形でないもの: 条件の決まり (ファイルのパスの照合など) を同じに再現できず、
        条件を無視して動かすと関係のない道具まで止めてしまう。飛ばすときは標準エラーに WARN を書く。
        道具のイベント以外の if つきは Claude Code でも動かない
      - async: true / asyncRewake: true: 裏で動かすフックで、その場の止める・続行させる判定に使われない
      - shell が bash 以外 (powershell) で args の無いもの: この橋渡しは文字列のコマンドを sh に渡すので、動かせない
    """
    groups = hook_groups(event) if groups is None else groups
    skip, out = skip_pattern(), []
    # 正規表現の matcher の照合ぜんぶに使う時間の上限 (フックを動かす時間を残す)
    match_until = time.monotonic() + MATCH_TOTAL if match_until is None else match_until
    for g, env in groups:
        if not isinstance(g, dict):
            continue
        matcher = g.get("matcher")
        if matcher is not None and not isinstance(matcher, str):
            sys.stderr.write("WARN: matcher が文字列でないフックの組は動かさない: %r\n" % (matcher,))
            continue
        state = matcher_state(matcher, tool, match_until) if event in TOOL_EVENTS else "hit"
        if state == "miss":
            continue
        handlers = g.get("hooks")
        if not isinstance(handlers, list):      # 形の壊れた組は、その組だけ飛ばす
            continue
        for h in handlers:
            if not isinstance(h, dict) or h.get("type") != "command":     # type は必須 (Claude Code と同じ)
                continue
            cmd = h.get("command")
            if not cmd or not isinstance(cmd, str):
                continue
            # 除外の判定は、引数の並び (args) に書かれたスクリプトの名前も見る
            words = [cmd] + [str(a) for a in h["args"]] if isinstance(h.get("args"), list) else [cmd]
            if skipped(skip, words, match_until):
                continue
            if h.get("async") is True or h.get("asyncRewake") is True:
                continue
            cond = "hit"
            if h.get("if"):
                cond = if_state(h["if"], tool, tool_input) if event in TOOL_EVENTS else "miss"
                if cond is None and str(h["if"]) not in UNSUPPORTED_IF:
                    UNSUPPORTED_IF.add(str(h["if"]))
                    sys.stderr.write("WARN: if 条件を Claude Code と同じに判定できないので、このフックは動かさない: %s\n"
                                     % (h["if"],))
                if cond in (None, "miss"):
                    continue
            if not isinstance(h.get("args"), list) and h.get("shell") not in (None, "bash"):
                continue
            args = h.get("args")
            if isinstance(args, list):
                # シェルに渡す文字列は置き換えない。シェルが環境変数として読む (Claude Code 2.1.358 も同じ)。置き換えると、
                # パスの中の $ や引用符をシェルが読んでしまう
                cmd = [expand_project_dir(str(a), project_dir, env) for a in [cmd] + args]
            timeout = h.get("timeout")
            if isinstance(timeout, bool) or not isinstance(timeout, (int, float)) or timeout <= 0:
                timeout = DEFAULT_TIMEOUT       # 数でない・0 以下の指定は既定の制限時間にする
            out.append((cmd, timeout, h.get("onFailure") == "block", state == cond == "hit", env))
    return out


# ペインの状態を書くフック (agent-state-hook)。Claude Code の設定にある登録からスクリプトの場所を取り、書き手の名前だけを
# 替えて動かす。ほかのフックと違って TMUX_PANE を渡す。Codex と agy の橋渡しが使う (Hermes は、フックが常駐の gateway の
# 中で動いて TMUX_PANE が渡らないので、使わない)
STATE_BUDGET = 5        # 設定を読んで状態を書き終えるまでの上限 (秒)
UNDO_GRACE = 2          # 状態を戻す前に、先の書き込みの終わりを上限より長く待つ時間 (秒)
STATE_TIMEOUT = 10     # 状態を書くためだけに登録するイベントの制限時間 (秒)


def state_command(name):
    """状態を書くコマンド。Claude Code の設定に「…/agent-state-hook claude」の登録が 1 つも無ければ None。

    どのイベントの登録でもよい (Stop には直接の登録が無く、stop_chain.sh が呼んでいることがある)。
    利用者が AGY_BRIDGE_SKIP で決めた式に一致すれば None (既定の式は、状態のフックをほかと分けるためだけに使う)。
    """
    status, conf = within(SETTINGS_BUDGET, reread, read_settings)
    if status != "ok" or not isinstance(conf, dict) or conf.get("disableAllHooks") is True:
        return None
    events, own = conf.get("hooks"), os.environ.get("AGY_BRIDGE_SKIP")
    skip = skip_pattern() if own else None
    for groups in events.values() if isinstance(events, dict) else ():
        for g in groups if isinstance(groups, list) else ():
            handlers = g.get("hooks") if isinstance(g, dict) else None
            for h in handlers if isinstance(handlers, list) else ():
                cmd = h.get("command") if isinstance(h, dict) and h.get("type") == "command" else None
                if not isinstance(cmd, str):
                    continue
                args = h.get("args")
                try:
                    words = [cmd] + args if isinstance(args, list) else shlex.split(cmd)
                except ValueError:
                    continue
                if len(words) != 2 or words[1] != "claude" or os.path.basename(words[0]) != "agent-state-hook":
                    continue
                # 読めない式のときは、skip_pattern が既定の式を返す (利用者の式ではない)
                if own and skip.pattern == own and skipped(skip, words if isinstance(args, list) else [cmd],
                                                           time.monotonic() + MATCH_TOTAL):     # claude_hooks と同じ照合
                    return None
                if isinstance(args, list):
                    return [cmd, name]
                last = re.search(r"""(?<=\s)(["']?)claude\1\s*\Z""", cmd)
                if last:        # $HOME などはシェルが展開するので、名前だけを替える
                    return cmd[:last.start()] + name
    return None


def start_state(name, body, limit=STATE_BUDGET):
    """状態を書くフックを裏で始め、終わりを待つ関数を返す。待つのは、始めてから limit 秒 (+ 引数の秒数) まで。
    その関数は、書く処理がもう動いていなければ True を返す。

    失敗と時間切れは、ほかのフックの結果に影響しない。残ったものは kill_leftovers が終わらせる。
    """
    pane, until = os.environ.get("TMUX_PANE"), time.monotonic() + limit
    # TMUX_PANE が無いのは、tmux の外か、常駐サーバーの中。CLAUDECODE があるのは、Claude Code の中から起動されたときで、
    # 引き継いだ TMUX_PANE は Claude Code のペイン。どちらも何も起こさない (この判定の限界は、冒頭の「対応の外」)
    if not pane or os.environ.get("CLAUDECODE"):
        return lambda extra=0: True

    def work():
        try:
            cmd = state_command(name)
            if cmd:
                run_hook(cmd, limit, body, "", "", until, {"TMUX_PANE": pane})
        except Exception:
            pass

    t = threading.Thread(target=work, daemon=True)
    try:
        t.start()
    except RuntimeError:
        return lambda extra=0: True

    def wait(extra=0):
        t.join(max(until - time.monotonic() + extra, 0))
        return not t.is_alive()
    return wait


def with_state(name, body, answer, blocks, limit=STATE_BUDGET, undo=None):
    """answer() の答えを返し、あわせて状態を書く。body は状態のフックに渡す入力 (書かないなら None)。

    状態は、ほかのフックと同時に書く。Stop だけは答えが出た後で、止める答え (blocks) なら書かない。
    undo は、止める答えのときに後から書く入力 (書いた状態を戻す)。先の書き込みが終わってから書き、終わらなければ書かない。
    """
    last = body is not None and body["hook_event_name"] == "Stop"
    wait = start_state(name, body, limit) if body is not None and not last else None
    out = {}
    try:
        out = answer()
        return out
    finally:
        if last and not blocks(out):
            wait = start_state(name, body, limit)
        if wait and undo and blocks(out):       # 時間切れの書き込みが打ち切られるまで、少し長く待つ
            wait = start_state(name, undo, limit) if wait(UNDO_GRACE) else None
        if wait:
            wait()


STARTED = []     # 起動したフック。答えを出して終わるとき、終わっていないものを終わらせる
FINISHED = set() # そのうち、期限の内に普通に終わったもの (残した裏の処理には手を出さない)
START_LOCK = threading.Lock()


CLOSING = [False]


def close_pipes(p):
    """フックとの口を閉じる (開けたまま残さない)。"""
    for f in (p.stdin, p.stdout, p.stderr):
        try:
            f.close()
        except Exception:
            pass


def kill_group(p):
    try:
        os.killpg(p.pid, signal.SIGKILL)
    except Exception:
        try:
            p.kill()
        except Exception:
            pass


def kill_leftovers():
    """普通に終わらなかったフックを、起こした子ごと終わらせる (答えを出した後に残さない)。

    終わらせられるのは、フックと同じプロセスグループに残っている子まで。自分で別のセッションや
    グループに移った子 (setsid など) は終わらせない (その子が持つ出力の口は、待たずに閉じる)。

    起動の途中で控えにまだ載っていないフックは、見張り役 (SUPERVISOR) が、この橋渡しが
    終わったのを見て終わらせる。
    """
    with START_LOCK:
        CLOSING[0] = True
        started = list(STARTED)
        finished = set(FINISHED)
    for p in started:
        # 普通に終わらなかったフックは、本体が終わっていても、起こした子がグループに残りうる
        if p not in finished:
            kill_group(p)


# フックの見張り役。フックごとに 1 つ起こし、その下でフックを動かす (同じプロセスグループ)。
# 引数: 1 橋渡しとの口 (読む側) の番号、2 期限 (time.monotonic の値。過ぎていたらフックを起こさない)、
#       3 作業フォルダ (空なら移らない。移れなければフックを起こさず、終了コード 126)、
#       4 形 ("sh" ならその後ろの 1 つをシェルで動かす、"exec" ならその後ろの並びをそのまま動かす)
# 始めに、自分をプロセスグループの先頭にして (ほかのプロセスを巻き込まない)、見張りの子を分ける。見張りは口を読み、橋渡しから「受け取った」の 1 文字が来たら何もせず終わり、
# 何も来ずに口が閉じたら (橋渡しが、出力を受け取り終える前に終わった・時間切れで閉じた) グループごと
# 終わらせる。本体はフックを動かし、同じ終了コードで終わる。見張りは、橋渡しが出力を受け取り終えるまで
# 残る (フックの本体が終わった後、フックが起こした子が出力の口を持ったままのときのため)。
# 橋渡しが受け取り終えた後は、フックが残した裏の処理には手を出さない。
SUPERVISOR = r"""
import json, os, signal, subprocess, sys, time
fd, deadline, cwd, form = int(sys.argv[1]), float(sys.argv[2]), sys.argv[3], sys.argv[4]
cmd = sys.argv[5] if form == "sh" else sys.argv[5:]
me = os.getpid()
try:
    os.setpgid(0, 0)
except OSError:
    pass
if os.fork() == 0:
    for n in (0, 1, 2):
        try:
            os.close(n)
        except OSError:
            pass
    try:
        got = os.read(fd, 1)
    except OSError:
        got = b""
    if not got:
        try:
            if os.getpgrp() == me:
                os.killpg(me, signal.SIGKILL)
            else:
                os.kill(me, signal.SIGKILL)
        except OSError:
            pass
    os._exit(0)
os.close(fd)
if cwd:
    try:
        os.chdir(cwd)
    except OSError as e:
        sys.stderr.write("cwd: %s\\n" % e)
        sys.stderr.flush()
        os._exit(126)
if time.monotonic() >= deadline:
    os._exit(124)
try:
    p = subprocess.Popen(cmd, shell=isinstance(cmd, str))
except Exception as e:
    sys.stderr.write("%s\n" % e)
    sys.stderr.flush()
    os._exit(127)
rc = p.wait()
os._exit(rc if rc >= 0 else 128 - rc)
"""


def run_hook(cmd, timeout, payload, cwd, project_dir="", deadline=None, plugin_env=None):
    """フックを 1 本動かし、(終了コード, 標準出力, 標準エラー) を返す。動かせなければ None。

    deadline (time.monotonic の値) があれば、起動にかかった時間も含めてそこまでに打ち切る。
    """
    started = time.monotonic()
    if deadline is None:
        deadline = started + timeout
    deadline = min(deadline, started + timeout)
    if deadline <= started:
        return None
    env = dict(os.environ)
    env.pop("TMUX_PANE", None)      # フックの中からペインの状態を書かせない (書くのは start_state だけ。plugin_env で渡す)
    # フックのコマンドが $CLAUDE_PROJECT_DIR を使うことがある。ほかの会話から引き継いだ値は使わない
    env.pop("CLAUDE_PROJECT_DIR", None)
    if project_dir:
        env["CLAUDE_PROJECT_DIR"] = project_dir
    env.update(plugin_env or {})
    if deadline <= time.monotonic():        # 起動の直前にもう一度。期限を過ぎてから新しく起こさない
        return None
    try:
        life_r, life_w = os.pipe()          # 見張り役との口。書く側は、フックが終わるまで橋渡しが持つ
    except OSError:
        return None
    try:
        return supervised(cmd, payload, cwd, env, deadline, life_r, life_w)
    finally:
        try:                                # 口を閉じる。まだ動いている見張り役は、これでフックを終わらせる
            os.close(life_w)
        except OSError:
            pass


def blocks(out):
    """フックの標準出力が、止める向きの判定か (ツール前の拒否・確認・入力の書き換え (橋渡しでは止める)、
    終了時の続行の求め・終える指定)。"""
    try:
        return (pre_tool_decision(0, out, "")[0] in ("deny", "ask") or rewrites_input(out)
                or bool(stop_decision(0, out, ""))
                or structured(out, "Stop").get("continue") is False)
    except Exception:
        return False


OUTPUT_LIMIT = 1_000_000   # フック 1 本から受け取る出力の上限 (標準出力・標準エラーそれぞれ、文字)


class OutputTooLarge(Exception):
    pass


def collect(p, data, deadline):
    """フックに data を渡し、(標準出力, 標準エラー) を受け取る (communicate の代わり)。

    出力はそれぞれ OUTPUT_LIMIT 文字まで受け取り、超えたら OutputTooLarge (超えた分は読み捨てる)。
    deadline (time.monotonic の値) までに受け取り終えなければ、本体の終了コード (rc。終わっていなければ
    None) と、それまでに受け取った出力を持った TimeoutExpired を出す。そのときはフックのグループを
    終わらせ、読み取りを少し待ってから口を閉じる。
    """
    got = {"out": [], "err": []}
    over = set()                    # 上限を超えた口の名前 (1 回だけ入る)
    lock = threading.Lock()         # 受け取りの確定 (時刻の確認・出力・上限超過) と、期限での取り出しを分ける
    sealed = []                     # 期限で取り出した後は、何も足さない

    def feed():
        try:
            p.stdin.write(data)
        except Exception:
            pass
        try:
            p.stdin.close()
        except Exception:
            pass

    def drain(name, stream):
        dec = codecs.getincrementaldecoder("utf-8")("replace")
        size = 0
        try:
            raw = stream.buffer if hasattr(stream, "buffer") else stream
            while True:
                chunk = raw.read1(65536) if hasattr(raw, "read1") else raw.read(65536)
                if not chunk:
                    break
                text = dec.decode(chunk) if isinstance(chunk, bytes) else chunk
                with lock:
                    if sealed or time.monotonic() > deadline:
                        continue            # 期限の後に届いた分は判定に使わない (口は最後まで読む)
                    if size + len(text) > OUTPUT_LIMIT:
                        over.add(name)      # 超えた分は読み捨てる (口は最後まで読む)
                        size = OUTPUT_LIMIT + 1
                        continue
                    size += len(text)
                    got[name].append(text)
            with lock:
                if not sealed:
                    got[name].append(dec.decode(b"", final=True))
        except Exception:
            pass

    threads = [threading.Thread(target=feed, daemon=True),
               threading.Thread(target=drain, args=("out", p.stdout), daemon=True),
               threading.Thread(target=drain, args=("err", p.stderr), daemon=True)]
    for t in threads:
        t.start()
    for t in threads[1:]:
        t.join(max(deadline - time.monotonic(), 0))
    done = not any(t.is_alive() for t in threads[1:])
    if done:
        try:
            p.wait(timeout=max(deadline - time.monotonic(), 0.001))
        except subprocess.TimeoutExpired:
            done = False
    if not done:
        rc = p.poll()
        with lock:                  # ここまでに確定した出力と上限超過を、一緒に取り出す
            sealed.append(True)
            e = subprocess.TimeoutExpired(p.args, 0, output="".join(got["out"]), stderr="".join(got["err"]))
            e.rc, e.over = rc, bool(over)   # over: 出力が上限を超えた (出力は判定に使わない)
        kill_group(p)

        def cleanup():              # 後始末は裏で (受け取った結果を待たせない)
            for t in threads[1:]:
                t.join(5)
            close_pipes(p)
            try:
                p.wait(timeout=2)
            except Exception:
                pass

        try:
            threading.Thread(target=cleanup, daemon=True).start()
        except Exception:           # 後始末を起こせなくても、受け取った結果は返す
            pass
        raise e
    # 受け取り終えた口を閉じる。標準入力は渡す側 (feed) が閉じる (書き込みが止まっていても待たない)
    for f in (p.stdout, p.stderr):
        try:
            f.close()
        except Exception:
            pass
    if over:
        raise OutputTooLarge(p.returncode)
    return "".join(got["out"]), "".join(got["err"])


def partial_output(e):
    """communicate の時間切れの例外から、そこまでに読めた (標準出力, 標準エラー) を取り出す。"""
    def text(v):
        if isinstance(v, bytes):
            return v.decode("utf-8", "replace")
        return v if isinstance(v, str) else ""
    return text(getattr(e, "stdout", None)), text(getattr(e, "stderr", None))


def supervised(cmd, payload, cwd, env, deadline, life_r, life_w):
    try:
        # 見張り役の下でフックを動かす。時間切れのときにフックが起こした子も一緒に終わらせられるよう、
        # 別のプロセスグループにする。文字列のコマンドは sh で動かす (見張り役がシェルに渡す)。
        # 起動は鍵の外 (1 本の起動が固まっても、ほかのフックは起こせる)
        # 期限と作業フォルダは見張り役に渡す (作業フォルダへ移るのも、期限の確かめも、フックを起こす直前)
        # コマンドは、シェルに渡す文字列なら 1 つの引数、引数の並びならそのまま 1 つずつ渡す
        form = ["sh", cmd] if isinstance(cmd, str) else ["exec"] + [str(c) for c in cmd]
        p = subprocess.Popen([sys.executable or "python3", "-I", "-S", "-c", SUPERVISOR, str(life_r),
                              repr(deadline), cwd or ""] + form,
                             stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                             text=True, encoding="utf-8", errors="replace",   # 読めないバイトで終了コードを失わない
                             env=env, start_new_session=True, pass_fds=(life_r,))
    except Exception:
        return None
    finally:
        try:
            os.close(life_r)
        except OSError:
            pass
    with START_LOCK:                        # 鍵は控えの更新だけ
        STARTED.append(p)
        late = CLOSING[0]
    if late or deadline <= time.monotonic():
        # 後始末が始まった後に起動が済んだか、起動だけで期限を使い切った。起こした側で終わらせる。
        # 見張り役が終了コード 2 (フックが止めた) で既に終わっていれば、それは止める判定として残す
        rc = p.poll()
        kill_group(p)
        close_pipes(p)
        try:
            p.wait(timeout=2)
        except Exception:
            pass
        if rc == 2:
            return 2, "", "（フックが終了コード 2 で止めた。期限の間際に終わったので理由は受け取っていない）"
        return None
    try:
        out, err = collect(p, json.dumps(payload, ensure_ascii=False), deadline)
    except OutputTooLarge as e:
        sys.stderr.write("WARN: フックの出力が %d 文字を超えたので、出力は判定に使わない\n" % OUTPUT_LIMIT)
        if e.args and e.args[0] == 2:       # 終了コード 2 は、出力を使わずに止める判定として残す
            return 2, "", "（フックが終了コード 2 で止めた。出力が多すぎるので理由は省いた）"
        return None
    except subprocess.TimeoutExpired as e:
        # フック本体は終わったのに、起こした子が出力の口を持ったまま、ということがある。
        # 本体が終わっていれば、その終了コードと、期限までに受け取った出力を判定に使う
        # (期限の後に出てきた出力では判定を変えない)
        rc = e.rc
        out, err = partial_output(e)
        if getattr(e, "over", False):       # 出力が多すぎた。出力は使わず、終了コード 2 だけを残す
            sys.stderr.write("WARN: フックの出力が %d 文字を超えたので、出力は判定に使わない\n" % OUTPUT_LIMIT)
            return (2, "", "（フックが終了コード 2 で止めた。出力が多すぎるので理由は省いた）") if rc == 2 else None
        # 期限の後で分かった結果なので、止める向きにだけ使う。
        # 許可などは採らず、時間切れとして扱う (onFailure の判定に回る)
        if rc == 2 or (rc is not None and blocks(out)):
            # 終了コード 2、または本体が終わっていて、期限までに受け取った「止める・続行させる」の JSON
            return rc, out or "", err or ""
        return None
    if time.monotonic() > deadline and not (p.returncode == 2 or blocks(out)):
        # 期限の内に受け取ったと言えない結果。止める向きの判定は残し、許可などは採らない
        # (時間切れのフックとして、残した子ごと終わらせる)
        kill_group(p)
        return None
    with START_LOCK:
        FINISHED.add(p)
    try:                                    # 出力を受け取り終えた。見張りに知らせる (残った裏の処理はそのまま)
        os.write(life_w, b"k")
    except OSError:
        pass
    return p.returncode, out, err


HOOK_FIELDS = ("continue", "stopReason", "suppressOutput", "systemMessage", "decision", "reason",
               "hookSpecificOutput", "terminalSequence")


def json_log_lines(text):
    """1 行ずつが JSON で、どの行もフックの出力の項目を持たないなら、ただのログ (通常の文) とみなす。"""
    lines = [l for l in text.splitlines() if l.strip()]
    if len(lines) < 2:
        return False
    for l in lines:
        try:
            d = strict_loads(l)
        except Exception:
            return False
        if isinstance(d, dict) and any(k in d for k in HOOK_FIELDS):
            return False
    return True


def output_is_valid(out, event="PreToolUse"):
    """終了コード 0 のフックの出力が、決まりどおりの形か。JSON でない文は通常の出力として認める。"""
    text = out.strip()
    if not (text.startswith("{") and text.endswith("}")):
        return True
    try:
        d = strict_loads(text)
    except Exception:
        return json_log_lines(text)
    if not isinstance(d, dict):
        return False
    hso = d.get("hookSpecificOutput", {})
    if not isinstance(hso, dict):
        return False
    if "hookSpecificOutput" in d and hso.get("hookEventName") != event:
        return False        # hookSpecificOutput には、そのイベントの名前が要る
    if "permissionDecision" in hso and hso["permissionDecision"] not in ("allow", "deny", "ask", "defer"):
        return False
    for holder, key in ((hso, "permissionDecisionReason"), (hso, "additionalContext"), (d, "reason")):
        if holder.get(key) is not None and not isinstance(holder[key], str):
            return False
    if "updatedInput" in hso and not isinstance(hso["updatedInput"], dict):
        return False
    for key, kind in (("continue", bool), ("suppressOutput", bool), ("stopReason", str), ("systemMessage", str),
                      ("terminalSequence", str)):
        if key in d and not isinstance(d[key], kind):
            return False
    return d.get("decision") in (None, "approve", "block")


def run_all(hooks, deadline, payload, cwd, project_dir, block_on_failure=False):
    """フックを同時に動かし、結果を登録順に返す (Claude Code も同じイベントのフックを同時に動かす)。

    どのフックも全体の持ち時間の内に打ち切るので、遅いフックが後ろのフックの判定を消すことはない。
    block_on_failure はツール前のときだけ立てる (onFailure は終了時のフックには適用されない)。
    """
    if not hooks:
        return []
    def one(h):
        try:
            r = run_hook(h[0], h[1], payload, cwd, project_dir, deadline, *h[4:5])
        except Exception:               # 1 本の失敗で、ほかのフックの判定を失わない
            r = None
        try:
            # 終了時 (Stop) に Python がスクリプトを開けずに返した終了コード 2 は、フックの判定ではなく起動の失敗。
            # 動かせなかったものとして無視する。ツール前は Claude Code と同じく、止める判定のまま残す
            if (not block_on_failure and r is not None and r[0] == 2 and not r[1].strip()
                    and launch_target_missing(h[0], r[2], cwd, project_dir, *h[4:5])):
                sys.stderr.write("WARN: フックのスクリプトを開けず、起動できなかった: %s\n" % r[2].strip())
                r = None
        except Exception:
            pass
        if block_on_failure and h[2] and (r is None or r[0] not in (0, 2)
                                          or (r[0] == 0 and not output_is_valid(r[1]))):
            # onFailure: "block" のフックが動かなかった・失敗した・壊れた JSON を返した。終了コード 2 と同じに扱う
            return 2, "", FAILED_HOOK + ((": " + r[2].strip()) if r and r[2].strip() else "")
        return r
    # 起動や後始末で固まったフックがあっても、持ち時間の内に、終わった分の結果で答える
    # 結果の受け口は、スレッドを起こす前にここで用意する。スレッドを起こせなかったフックは
    # 動かない (動かせなかったものとして扱う)。起こせたフックの結果は、必ずここに入る
    results, threads = [None] * len(hooks), []

    def runner(i, h):
        results[i] = (one(h),)

    for i, h in enumerate(hooks):
        t = threading.Thread(target=runner, args=(i, h), daemon=True)
        try:
            t.start()
            threads.append(t)
        except Exception:
            pass
    limit = deadline + RESULT_GRACE
    for t in threads:
        t.join(max(limit - time.monotonic(), 0))
    out = []
    for h, got in zip(hooks, list(results)):
        if got is not None:
            out.append(got[0])
        else:                           # 間に合わなかった・動かせなかったフック。失敗したら止める設定なら止める
            out.append((2, "", FAILED_HOOK) if block_on_failure and h[2] else None)
    return out


def as_text(value):
    """理由を文字列にする (フックが文字列以外を返しても、まとめるときに失敗しないように)。"""
    if value is None or value == "":
        return ""
    return value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)


def strict_loads(text):
    """JSON を読む。NaN や Infinity (JSON の決まりに無い数) は読めないものとして例外にする。"""
    def refuse(name):
        raise ValueError("JSON の決まりに無い数: " + name)
    return json.loads(text, parse_constant=refuse)


def parse_json(text):
    try:
        d = strict_loads(text)
    except Exception:
        return {}
    return d if isinstance(d, dict) else {}


def structured(out, event):
    """フックの標準出力が、そのイベントの決まりに合う JSON なら dict で返す。ほかは空の dict。

    決まりに合わない JSON は、判定にも入力の書き換えにも使わない。
    """
    text = out.strip()
    if not (text.startswith("{") and text.endswith("}") and output_is_valid(text, event)):
        return {}
    return parse_json(text)     # 複数行のログは 1 つの JSON として読めないので、空になる




def script_argument(words):
    """インタプリタのコマンド (語の並び) から、渡したスクリプトの名前を取る。無ければ空文字。"""
    python = os.path.basename(words[0]).startswith(("python", "pypy"))
    skip, ended = False, False
    for w in words[1:]:
        if ended:                   # -- の後は、- で始まってもスクリプトの名前 (単独の - は標準入力)
            return "" if w == "-" else w
        if skip:                    # 前のオプションの値
            skip = False
        elif w == "--":
            ended = True
        elif w == "-":
            return ""               # 標準入力から読む
        elif python and w in ("-W", "-X", "--check-hash-based-pycs"):
            skip = True
        elif python and (w in ("-c", "-m") or (w.startswith("-") and not w.startswith("--")
                                               and w[-1:] in ("c", "m") and "W" not in w and "X" not in w)):
            return ""               # スクリプトではなく、コードやモジュールを動かす
        elif not w.startswith("-"):
            return w
    return ""




# スクリプトが無い ([Errno 2]) か、読む権限が無い ([Errno 13])
PYTHON_CANT_OPEN = re.compile(r"can't open file (['\"])(.+)\1: \[Errno (?:2|13)\]")
FS_BUDGET = 3        # ファイルの有無やリンク先を調べるのに使える時間 (秒)


def launch_target_missing(cmd, err, cwd="", project_dir="", plugin_env=None):
    """フックの起動対象のスクリプトが無くて、起動そのものができなかったか。

    終了コード 2 で起動の失敗を知らせるのは Python (スクリプトを開けないとき)。標準エラーが
    その診断 1 行だけで、開けなかったと書かれたファイルが、コマンドで Python に渡したスクリプトと
    同じときだけ真。フックが動いたうえで出した文 (必要なファイルが無い、など) は偽。
    """
    lines = [l for l in err.splitlines() if l.strip()]
    m = PYTHON_CANT_OPEN.search(lines[0]) if len(lines) == 1 else None
    if not m:
        return False
    base = cwd or os.getcwd()
    shown = os.path.normpath(m.group(2) if os.path.isabs(m.group(2)) else os.path.join(base, m.group(2)))
    # 起動のときに開けなかった、という診断そのものが証拠 (後からファイルの有無を見直さない)。
    # cwd がリンクのとき、Python は移った先の実際のフォルダを基準に診断を書くので、そちらも基準にする
    status, candidates = within(FS_BUDGET, launch_candidates, cmd, base, project_dir, plugin_env)   # cd -P はリンクをたどる
    if status != "ok":
        return False
    if shown in candidates:
        return True
    # cwd や cd の先がリンクのとき、Python は移った先の実際のフォルダを基準に診断を書く。
    # 名前が同じ候補について、フォルダのリンクをたどった先が同じかを、時間の上限つきで比べる
    same_name = [c for c in candidates if os.path.basename(c) == os.path.basename(shown)]
    if not same_name:
        return False
    real_dir = lambda d: os.path.realpath(d)
    status, hit = within(FS_BUDGET, lambda: any(
        real_dir(os.path.dirname(c)) == real_dir(os.path.dirname(shown)) for c in same_name))
    return status == "ok" and bool(hit)


def launch_candidates(cmd, base, project_dir="", plugin_env=None):
    """コマンドが Python に渡すスクリプトのうち、「開けなければ、その終了コードが全体の終了コードになる」
    ものの絶対パスの一覧 (診断のパスと、そのまま比べる)。

    引数の並びなら、そのコマンドのスクリプト (渡した引数そのまま。展開し直さない)。
    シェルに渡す文字列なら、&& と ; でつないだコマンドを順に見る:
      - cd DIR は、その後ろのコマンドの基準のフォルダを変える
      - Python のコマンドは、後ろが && だけでつながっているとき (失敗すれば後ろは動かず、その終了コードが
        全体の終了コードになる) だけ対象にする。後ろに ; があると、終了コードは後ろのコマンドのもの
      - 標準出力だけの書き出し先 (> ファイル、>> ファイル) は飛ばす (Python の診断は標準エラーに出る)
      - 先頭の exec・env・VAR=値 は飛ばす。exec で起こした Python は、後ろに ; があっても対象 (後ろは動かない)。|| | ( ) < & や標準エラーの書き出し先の指定があれば、対象にしない
    シェルが展開する書き方 ($VAR や ~) は、展開した形と、そのままの形 (引用符の中) の両方を挙げる。
    """
    full = lambda b, x: os.path.normpath(x if os.path.isabs(x) else os.path.join(b, x))
    if not isinstance(cmd, str):
        words = [str(w) for w in (cmd or [])]
        if words and os.path.basename(words[0]) == "env":     # env [-i] [VAR=値 ...] python ...
            words = words[1:]
            while words and (words[0] in ("-i", "--ignore-environment", "-")
                             or re.match(r"^[A-Za-z_][A-Za-z0-9_]*=", words[0])):
                words = words[1:]
        if words and os.path.basename(words[0]).startswith(("python", "pypy")):
            script = script_argument(words)
            return [full(base, script)] if script else []
        return []
    if "\n" in cmd.strip():
        return []                           # 複数行 (どの行の終了コードが全体の終了コードか、ここでは決めない)
    try:
        lex = shlex.shlex(cmd, posix=True, punctuation_chars=True)
        lex.whitespace_split = True
        tokens = list(lex)
    except ValueError:
        return []
    commands, cur, k = [], [], 0            # (語の並び, 後ろの区切り)
    while k < len(tokens):
        t = tokens[k]
        if t in (">", ">>") and k + 1 < len(tokens) and not (cur and cur[-1] in ("2", "&")):
            # 標準出力だけの書き出し先の指定 (> ファイル)。診断は標準エラーに残るので、コマンドは見る
            if cur and cur[-1] == "1":
                cur.pop()
            k += 2
            continue
        if t and all(c in "();<>|&" for c in t):
            commands.append((cur, t))
            cur = []
        else:
            cur.append(t)
        k += 1
    commands.append((cur, ""))
    while len(commands) > 1 and not commands[-1][0] and commands[-2][1] == ";":
        commands.pop()                      # 末尾の ; (後ろにコマンドが無い)
        commands[-1] = (commands[-1][0], "")
    if any(op not in ("&&", ";", "") for _, op in commands):
        return []                           # 単純な順番の実行ではない (パイプ、リダイレクト、括弧など)
    # フックに渡したのと同じ変数で、1 回だけ展開する (値の中の $ は、シェルと同じく展開し直さない)
    values = dict(os.environ, **({"CLAUDE_PROJECT_DIR": project_dir} if project_dir else {}), **(plugin_env or {}))
    expand = lambda x: os.path.expanduser(re.sub(
        r"\$(?:([A-Za-z_][A-Za-z0-9_]*)|\{([A-Za-z_][A-Za-z0-9_]*)\})",
        lambda m: values.get(m.group(1) or m.group(2), m.group()), x))
    # 診断と終了コードが同じ起動から来たと言えるのは、Python のコマンドが 1 つだけで、その前が cd だけのとき
    pythons = 0
    found, bases = [], [base]
    for n, (words, _) in enumerate(commands):
        after = [op for _, op in commands[n:]]
        replaced = False                    # exec は、シェルをそのコマンドに置き換える (後ろは動かない)
        env_seen = False                    # env の後ろの -i (環境を空にする) は飛ばす
        while words and (words[0] in ("exec", "env") or re.match(r"^[A-Za-z_][A-Za-z0-9_]*=", words[0])
                         or (env_seen and words[0] in ("-i", "--ignore-environment", "-"))):
            replaced = replaced or words[0] == "exec"
            env_seen = env_seen or words[0] == "env"
            words = words[1:]
        physical = len(words) == 3 and words[0] == "cd" and words[1] == "-P"
        if len(words) == 3 and words[0] == "cd" and words[1] in ("-P", "-L"):
            words = ["cd", words[2]]
        if len(words) == 2 and words[0] == "cd":
            if pythons:
                return []
            # cd -P は、「..」を畳む前にリンクをたどる。ふつうの cd は、文字の上で「..」を畳む
            step = (lambda b, d: os.path.realpath(os.path.join(b, d))) if physical else full
            bases = sorted({step(b, d) for b in bases for d in {words[1], expand(words[1])}})
            continue
        if words and os.path.basename(words[0]).startswith(("python", "pypy")):
            pythons += 1
            if pythons > 1:
                return []
        elif not pythons:
            return []                       # Python の前に cd 以外のコマンドがある
        if (words and os.path.basename(words[0]).startswith(("python", "pypy"))
                and (replaced or all(op in ("&&", "") for op in after))):
            script = script_argument(words)
            if script:
                found += sorted({full(b, x) for b in bases for x in {script, expand(script)}})
    return found


def pre_tool_decision(rc, out, err):
    """Claude Code のツール前フックの結果を (deny|ask|approve|None, 理由) にする。

    決まりに合う JSON の判定は終了コードに関わらず採る。終了コード 2 は JSON が許可でも止める。
    """
    d = structured(out, "PreToolUse")
    if d.get("continue") is False:
        # 作業そのものを止める指定。agy のツール前フックにはターンを終わらせる答えが無い (対応外) ので、
        # 止めた作業の中で道具が動かないことだけを守る (道具を動かさず、stopReason を理由として返す)
        return "deny", as_text(d.get("stopReason")) or "（フックが continue: false で止めた）"
    hso = d.get("hookSpecificOutput") if isinstance(d.get("hookSpecificOutput"), dict) else {}
    pd = hso.get("permissionDecision")
    # 止める判定 (新旧どちらの書き方でも、終了コード 2 でも) を、確認を求める判定より先に採る
    if pd == "deny":
        return "deny", as_text(hso.get("permissionDecisionReason") or d.get("reason"))
    if d.get("decision") == "block":
        return "deny", as_text(d.get("reason"))
    if rc == 2:
        return "deny", err.strip() or "（フックが終了コード 2 で止めた。理由は出力されていない）"
    if pd == "ask":
        return "ask", as_text(hso.get("permissionDecisionReason") or d.get("reason"))
    if pd == "defer":
        # 道具の実行を後回しにする指定。agy には保留が無いので、動かさずに止める
        return "deny", (as_text(hso.get("permissionDecisionReason") or d.get("reason"))
                        or "（フックが defer で保留にした。agy では保留を表せないので止める）")
    if pd == "allow" or (pd is None and d.get("decision") == "approve"):
        # はっきり許可した (判定なしとは別)。decision: "approve" は旧い書き方の許可
        return "approve", ""
    return None, ""


def rewrites_input(out):
    """フックが道具の入力の書き換え (updatedInput) を返したか。"""
    hso = structured(out, "PreToolUse").get("hookSpecificOutput")
    return isinstance(hso, dict) and "updatedInput" in hso


REWRITE_DENIED = ("（フックが道具の入力の書き換えを返した。agy では同じ書き換えを表せないので、"
                  "元の入力のまま動かさずに止めた）")


def stop_decision(rc, out, err):
    """Claude Code の終了時フックの結果を、続行させる理由 (止めないなら空文字) にする。"""
    d = structured(out, "Stop")
    if d.get("decision") == "block":
        return as_text(d.get("reason")) or "（終了時のフックが理由なしで止めた）"
    hso = d.get("hookSpecificOutput") if isinstance(d.get("hookSpecificOutput"), dict) else {}
    if isinstance(hso.get("additionalContext"), str) and hso["additionalContext"].strip():
        return hso["additionalContext"]     # 終える前に渡す指示。agy では続行の理由として渡す
    if rc == 2:
        return err.strip() or "（フックが終了コード 2 で止めた。理由は出力されていない）"
    return ""


def prompt_decision(results):
    """発言時のフックの結果を (止める理由の並び, 足す文の並び) にする。

    スクリプトが無くて起動できなかったフックは None で来る。発言を止めると、ファイルが 1 つ消えただけで
    会話が全部できなくなるので、止めない。
    """
    blocks, texts = [], []
    for r in results:
        if r is None:
            continue
        rc, out, err = r
        d = structured(out, "UserPromptSubmit")
        if d.get("decision") == "block" or d.get("continue") is False:
            blocks.append(as_text(d.get("reason") or d.get("stopReason")) or "（フックが理由なしで止めた）")
        elif rc == 2:
            blocks.append(err.strip() or "（フックが終了コード 2 で止めた。理由は出力されていない）")
        elif rc == 0:
            hso = d.get("hookSpecificOutput")
            if isinstance(hso, dict) and isinstance(hso.get("additionalContext"), str):
                texts.append(hso["additionalContext"])
            elif not d and not re.fullmatch(r"\s*(?:\{\s*\})?\s*", out) and output_is_valid(out, "UserPromptSubmit"):
                # Claude Code と同じく、JSON でない標準出力も文として足す。2.1.358 の実測: 閉じていない「{…」と、
                # JSON が並ぶ複数行のログは文になる。「{…}」と閉じていて JSON として読めない物は、文にもならない
                texts.append(out.strip())
    return blocks, [t for t in texts if t.strip()]


TRANSCRIPT_BUDGET = 20   # 会話の記録を読んで写すのに使える時間 (秒)。超えたら記録なしでフックを動かす
SETTINGS_BUDGET = 10     # Claude Code の設定を読むのに使える時間 (秒)。超えたら読めなかったものとして扱う


def project_dir_of(agy):
    """agy の作業フォルダ (workspacePaths の先頭。無ければ cwd)。"""
    ws = agy.get("workspacePaths")
    if isinstance(ws, list) and ws and isinstance(ws[0], str) and ws[0]:
        return ws[0]
    return agy.get("cwd") or ""


def handle(agy):
    return with_state("agy", state_body(agy), lambda: answer(agy), lambda out: out.get("decision") == "continue")


def state_body(agy):
    """ペインの状態のフックに渡す入力。状態を変えない呼び出しなら None。"""
    event = STATE_EVENTS.get(agy.get("hookEventName"))
    # 子の会話は、親のペインの状態を変えない。PreInvocation は、発言の直後の 1 回目だけが利用者の発言に当たる
    if not event or agy.get("parentConversationId") or (
            event == "UserPromptSubmit" and agy.get("invocationNum", 0) != 0):
        return None
    body = {"hook_event_name": event, "session_id": agy.get("conversationId") or ""}
    if event == "UserPromptSubmit" and isinstance(agy.get("lastUserInput"), str):
        body["prompt"] = agy["lastUserInput"]
    return body


def answer(agy):
    event = agy.get("hookEventName")
    if event in STATE_ONLY:
        return {}           # 状態を書くためだけに受ける。決まりに無い項目は返さない
    if event not in EVENTS:
        return {"decision": "allow"}
    if event == "PreInvocation" and agy.get("invocationNum", 0) != 0:
        return {}           # 発言の直後の 1 回目だけ (0 の項目が省かれていても 1 回目とみなす)
    if event == "PreInvocation" and agy.get("parentConversationId"):
        return {}           # 親の会話が起こした子。依頼文は利用者の発言ではない (項目名は agy 1.6.4 の本体の定義)
    made = []
    try:
        return handle_event(agy, event, made)
    finally:
        within(CLEANUP_BUDGET, remove_copies, list(made))   # 応答しない置き場で、答えを遅らせない


CLEANUP_BUDGET = 3


def remove_copies(paths):
    for path in paths:              # 写した記録は、フックを動かし終えたら残さない
        try:
            os.unlink(path)
        except OSError:
            pass


def handle_event(agy, event, made):
    # agy はこの橋渡しを HOOK_TIMEOUT 秒で打ち切り、打ち切ると止めない扱いにする。
    # それより前に答えを返せるよう、全体の持ち時間を決めてフックごとの制限を残り時間に収める
    deadline = time.monotonic() + HOOK_TIMEOUT - DEADLINE_MARGIN
    sid = agy.get("conversationId") or ""
    cwd = agy.get("cwd") or ""
    project_dir = project_dir_of(agy)
    tool, tool_input, call = "", {}, {}
    if event == "PreToolUse":
        call = agy.get("toolCall") if isinstance(agy.get("toolCall"), dict) else {}
        tool, tool_input = convert_tool(call.get("name", ""), call.get("args"), cwd)
    elif agy.get("terminationReason") in NO_GATE_REASONS:
        return {"decision": "allow"}
    try:
        hooks = claude_hooks(EVENTS[event], tool, project_dir, tool_input)
    except Exception as e:          # 止めるフックがあったかもしれないので、道具の前なら止める
        sys.stderr.write("WARN: 動かすフックを選べなかった: %r\n" % (e,))
        if event == "PreToolUse":
            return {"decision": "deny", "reason": UNSELECTED}
        hooks = []
    if not hooks:                  # 動かすフックが無ければ、会話の記録も写さない
        return {} if event == "PreInvocation" else {"decision": "allow"}
    if (event == "PreToolUse" and call.get("name") in ("write_file", "edit_file", "read_file")
            and isinstance(call.get("args"), dict)):
        status, ambiguous = within(FS_BUDGET, path_is_ambiguous, call["args"].get("Path"), cwd,
                                   agy.get("workspacePaths") if isinstance(agy.get("workspacePaths"), list) else ())
        if status != "ok":          # 置き場が応答しないなどで、同じファイルを指すと確かめられなかった
            return {"decision": "deny", "reason": UNCHECKED_PATH}
        if ambiguous:
            return {"decision": "deny", "reason": AMBIGUOUS_PATH}
    # 記録を読んで写すのは、時間の上限つき (元の記録の置き場も、写しの置き場も、応答しないことがある)。
    # 待つのをやめたら、記録なしでフックを動かす。途中までの写しは made から消し、それでも残ったものは
    # 次の呼び出しが消す (remove_stale_copies)
    cancel = threading.Event()
    status, got = within(TRANSCRIPT_BUDGET, write_transcript, agy.get("transcriptPath") or "", sid, cwd, made, cancel)
    if status == "late":
        cancel.set()
        sys.stderr.write("WARN: 会話の記録を %s 秒で写せなかったので、記録なしでフックを動かす\n" % TRANSCRIPT_BUDGET)
    tpath, entries = got if status == "ok" else ("", [])
    payload = {"session_id": sid, "transcript_path": tpath, "cwd": cwd,
               "hook_event_name": EVENTS[event], "permission_mode": "default"}

    if event == "PreInvocation":
        payload["prompt"] = as_text(agy.get("lastUserInput"))
        stops, texts = prompt_decision(run_all(hooks, deadline, payload, cwd, project_dir))
        if stops:
            return {"injectSteps": [{"errorMessage": {"userMessage": "\n\n".join(stops)}}],
                    "terminationBehavior": "terminate"}
        return {"injectSteps": [{"systemMessage": {"systemMessage": t}} for t in texts]} if texts else {}

    if event == "PreToolUse":
        # agy 1.5.25 の run_command の引数に作業フォルダは無い (文書と実機の記録)。
        # 渡されたときは、コマンドが動く場所として、フックに渡す cwd に使う
        run_cwd = call.get("args", {}).get("Cwd") if isinstance(call.get("args"), dict) else None
        if call.get("name") == "run_command" and isinstance(run_cwd, str) and run_cwd:
            payload["cwd"] = cwd = absolute(run_cwd, cwd)      # フックもそのフォルダで動かす
        payload.update({"tool_name": tool, "tool_input": tool_input,
                        "tool_use_id": pending_tool_use_id(entries, tool, tool_input) or call.get("id", "")})
        denies, asks, approved = [], [], False
        # agy の write_file の追記 (Append) は、Claude Code の Write (作るか置き換える) と同じではない。
        # フックには Write として見せるが、フックの許可で確認を省くことはしない (止める判定と確認は採る)
        # run_command のサンドボックスの外での実行 (BypassSandbox) も、Claude Code の Bash には無い条件なので同じ扱い
        appends = ((call.get("name") == "write_file" and bool(call.get("args", {}).get("Append")))
                   or (call.get("name") == "run_command" and bool(call.get("args", {}).get("BypassSandbox"))))
        for h, r in zip(hooks, run_all(hooks, deadline, payload, cwd, project_dir, True)):
            if r is None:
                continue
            verdict, reason = pre_tool_decision(*r)
            if verdict == "deny":
                denies.append(reason)
                continue
            if rewrites_input(r[1]):
                # Claude Code の書き換えは入力の全体を置き換える。agy の overwrite は元の引数に重ねるだけで、
                # 引数の名前も道具ごとに違う。同じ結果にできないので、書き換え前の入力では動かさない
                denies.append(REWRITE_DENIED)
            elif verdict == "ask":
                asks.append(reason)
            elif verdict == "approve" and h[3] and not appends:
                # 式を読めずに念のため動かしたフックの許可は採らない (止める判定と確認は採る)
                approved = True
        if denies:
            return {"decision": "deny", "reason": "\n\n".join(x for x in denies if x)}
        if asks:
            # agy の ask は「常に許可」の設定があると確認を出さない。Claude Code の ask は必ず確認なので force_ask
            return {"decision": "force_ask", "reason": "\n\n".join(x for x in asks if x)}
        # フックのはっきりした許可は、Claude Code では確認を省く。agy では auto_approve
        # (既定なら確認が出る所を通す。利用者が決めた規則は引き続き効く)。判定なしは allow
        return {"decision": "auto_approve" if approved else "allow"}

    payload.update({"stop_hook_active": bool(agy.get("continuationActive")),
                    "last_assistant_message": last_assistant_text(entries)})
    reasons = []
    results = run_all(hooks, deadline, payload, cwd, project_dir)
    # continue: false (ここで終える指定) は、ほかのフックの「続けさせる」より優先する
    if any(r is not None and structured(r[1], "Stop").get("continue") is False for r in results):
        return {"decision": "allow"}
    for r in results:
        if r is None:
            continue
        reason = stop_decision(*r)
        if reason:
            reasons.append(reason)
    if reasons:
        return {"decision": "continue", "reason": "\n\n".join(reasons)}
    return {"decision": "allow"}


def has_acl(path):
    """ファイルに ACL (権限の数字のほかの許可) が付いているか。確かめられなければ None。

    Linux は拡張属性で見る。拡張属性を読めない OS (macOS など) は ls -lde の表示で見る。
    """
    if hasattr(os, "listxattr"):
        try:
            return any(x in ("system.posix_acl_access", "system.nfs4_acl", "system.richacl")
                       for x in os.listxattr(path))
        except OSError:
            return None
    try:
        out = subprocess.run(["ls", "-lde", path], capture_output=True, text=True, timeout=5)
    except Exception:
        return None
    lines = out.stdout.splitlines() if out.returncode == 0 else []
    field = lines[0].split(None, 1)[0] if lines and lines[0].split() else ""
    if len(field) < 10:
        return None
    # 権限の欄の末尾の + が ACL の印。拡張属性もあると @ になるので、-e が続けて出す ACL の行 (" 0: …") も見る
    return "+" in field[10:] or any(re.match(r"\s*\d+: ", l) for l in lines[1:])


HOOK_NAME = "claude-code-hooks"


def bridge_entry(script):
    """agy の hooks.json に置く、この橋渡しの項目 (PreToolUse・PostToolUse は全部の道具、SessionStart、PreInvocation、Stop)。"""
    def handler(timeout=HOOK_TIMEOUT):
        # いまこの登録を動かしている Python (動くことが分かっているもの) を、絶対パスで書く。
        # agy の PATH に、同じ python3 があるとは限らない
        python = sys.executable if sys.executable and os.path.isabs(sys.executable) else "python3"
        return {"type": "command", "command": shlex.quote(python) + " " + shlex.quote(str(script)),
                "timeout": timeout}
    return {"PreToolUse": [{"matcher": "*", "hooks": [handler()]}], "PreInvocation": [handler()],
            "Stop": [handler()], "SessionStart": [handler(STATE_TIMEOUT)],
            "PostToolUse": [{"matcher": "*", "hooks": [handler(STATE_TIMEOUT)]}]}


def register(agy_config_dir=None, script=None):
    """agy の hooks.json に、この橋渡しの項目を足す (中身が同じなら書かない)。

    返り値: "none" (agy の設定フォルダが無い) / "unchanged" / "written" /
    "skipped" (hooks.json が読めない形、または書き換えが重なって触れなかった)。
    利用者が項目に付けた enabled はそのまま残す (false で止めてあれば止めたまま)。
    読んでから書くまでの間に利用者がファイルを書き換えていたら、その内容を消さないよう読み直す。
    最後の確認から置き換えまでの一瞬は守れない (agy や利用者のエディタと共有できる鍵が無い)。
    書くのは項目が無いか違うときだけなので、起きうるのは初回の登録と置き場が変わったときに限られる。
    """
    cfg = agy_config_dir or os.path.join(os.path.expanduser("~"), ".gemini", "config")
    if not os.path.isdir(cfg):
        return "none"
    link = os.path.join(cfg, "hooks.json")

    def meta(path):
        try:
            st = os.stat(path)
        except FileNotFoundError:
            return None
        # ctime は、中身のほか、権限や ACL が変わったときにも進む
        return st.st_mtime_ns, st.st_size, st.st_ino, st.st_mode, st.st_ctime_ns

    for _ in range(3):
        # hooks.json が別の場所 (dotfiles など) へのリンクなら、リンクを残してリンク先を書き換える。
        # 比べる値は「読むのに使ったパス」とその状態。書く直前に、リンク先を解決し直して比べるので、
        # 中身の書き換えも、リンクの切り替えも分かる
        path = os.path.realpath(link)
        try:
            before = (path, meta(path))
        except OSError as e:        # リンク先の状態を見られない (権限が無いなど)
            sys.stderr.write("WARN: agy の hooks.json を見られないので、橋渡しを登録しない: %s (%s)\n" % (path, e))
            return "skipped"
        data = {}
        if before[1] is not None:
            try:
                with open(path, encoding="utf-8-sig") as fh:
                    data = json.load(fh)
            except Exception:
                data = None
            if not isinstance(data, dict):
                sys.stderr.write("WARN: agy の hooks.json が読めない形なので、橋渡しを登録しない: %s\n" % path)
                return "skipped"
        entry = bridge_entry(script or os.path.abspath(__file__))
        old = data.get(HOOK_NAME)
        if isinstance(old, dict) and "enabled" in old:
            entry["enabled"] = old["enabled"]
        if old == entry:
            return "unchanged"
        data[HOOK_NAME] = entry
        # 元のファイルより緩い権限にしない (新しく作るときは持ち主だけ)
        mode = (before[1][3] & 0o777) if before[1] is not None else 0o600
        tmp = None
        try:
            # 一時ファイルは、置き換え先と同じフォルダに、この呼び出しだけのものとして新しく作る
            fd, tmp = tempfile.mkstemp(prefix=".hooks.json.", suffix=".tmp", dir=os.path.dirname(path))
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                # 一時ファイルが親フォルダの既定の ACL を受け継いでいたら、権限の数字だけでは相手を
                # 絞れない (初めての登録でも同じ)。確かめられないときも書かない
                if has_acl(tmp) is not False:
                    raise OSError("一時ファイルに ACL が付いているか、付いていないと確かめられない")
                if before[1] is not None:
                    # 置き換えると、元のファイルに付いた ACL (名前を挙げた相手への許可) は引き継げない。
                    # ACL つきのファイル、ACL の有無を確かめられないファイルは置き換えない
                    if has_acl(path) is not False:
                        raise OSError("ACL が付いているか、付いていないと確かめられない")
                    # 元のファイルの持ち主とグループを保つ (権限の数字が指す相手を変えない)。
                    # 保てなければ OSError で、元のファイルを残して "skipped"
                    old, new = os.stat(path), os.fstat(fd)
                    if (old.st_uid, old.st_gid) != (new.st_uid, new.st_gid):
                        os.fchown(fd, old.st_uid if old.st_uid != new.st_uid else -1,
                                  old.st_gid if old.st_gid != new.st_gid else -1)
                os.fchmod(fd, mode)
                json.dump(data, fh, ensure_ascii=False, indent=2)
                fh.write("\n")
            if (os.path.realpath(link), meta(path)) != before:
                continue
            os.replace(tmp, path)
            tmp = None
            return "written"
        except OSError as e:
            sys.stderr.write("WARN: agy の hooks.json に書けないので、橋渡しを登録しない: %s (%s)\n" % (path, e))
            return "skipped"
        finally:                    # 置き換えに使わなかった一時ファイルは残さない
            if tmp:
                try:
                    os.unlink(tmp)
                except OSError:
                    pass
    return "skipped"


def register_within(wait=10):
    """register() を、wait 秒までしか待たずに行う (sender 用。置き場が応答しなくても送信を止めない)。

    間に合わなければ "skipped"。続きは裏のスレッドに残るが、プロセスの終了は妨げない。
    """
    box = []

    def work():
        try:
            box.append(register())
        except Exception:
            box.append("skipped")

    t = threading.Thread(target=work, daemon=True)
    t.start()
    t.join(wait)
    return box[0] if box else "skipped"


def main():
    if sys.argv[1:] == ["--register"]:
        print(register())
        return 0
    try:
        # 端末の文字コードの設定に左右されないよう、入力はバイト列のまま JSON として読む (UTF-8)
        agy = json.loads(sys.stdin.buffer.read().decode("utf-8-sig"))
        agy = agy if isinstance(agy, dict) else {}
    except Exception:
        agy = {}
    try:
        result = handle(agy)
    except Exception:           # PreInvocation などの答えは、決まりに無い項目があると全部捨てられる
        result = {} if agy.get("hookEventName") in ("PreInvocation",) + STATE_ONLY else {"decision": "allow"}
    # 標準出力の文字コードに左右されないよう、ASCII だけの JSON で返す
    try:
        text = json.dumps(result, allow_nan=False)
    except Exception:
        text = '{"decision": "allow"}'
    sys.stdout.write(text + "\n")
    return 0


if __name__ == "__main__":
    code = main()
    # 起動の途中で固まったフックのスレッドが残っていても、答えを出したらすぐ終わる
    # (普通の終了は残ったスレッドを待つので、agy の制限時間を超えて答えが捨てられる)
    sys.stdout.flush()
    sys.stderr.flush()
    kill_leftovers()
    os._exit(code)
