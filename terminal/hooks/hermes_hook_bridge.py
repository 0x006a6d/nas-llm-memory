#!/usr/bin/env python3
"""Hermes Agent の shell hooks から、Claude Code 用のフックをそのまま動かす橋渡し。

agy 用 (agy_hook_bridge.py) と同じ考え方で、Claude Code の設定 (~/.claude/settings.json) と
有効なプラグインの hooks を毎回読み、同じイベントに登録されているフックを Claude Code と同じ入力で動かして、結果を Hermes の
書式に直して返す。設定の読み取り・matcher の照合・フックの起動と打ち切りは agy 用の部品を使う。

イベントの対応 (Hermes v1.0.8 の文書とソース):
  - pre_tool_call -> PreToolUse。止める判定は {"action": "block"}、ask は {"action": "approve"}
    (Hermes では「人の確認を求める」の意味)。allow は判定なしにする (Hermes に確認を省く答えは無い)。
    入力の書き換え (updatedInput) は引数の名前が違って同じに表せないので、動かさずに止める
  - pre_llm_call -> UserPromptSubmit。additionalContext と、JSON でない標準出力を {"context": ...} で足す。
    decision: block と終了コード 2 は {"action": "block"}
  - pre_verify -> Stop。続けさせる判定は {"action": "continue"}。Hermes がこれを呼ぶのは、その番で
    コードを書き換えたときだけなので、書き換えの無い返答では Stop のフックは動かない

直す所:
  - 道具の名前と引数: terminal -> Bash、write_file -> Write、patch -> Edit、read_file -> Read、
    search_files -> Grep か Glob、web_search -> WebSearch、web_extract -> WebFetch (URL ごと)。execute_code と
    process_manage の入力 (submit・write) は、実行される中身を Bash のコマンドとして見せる。ほかはそのまま渡す
  - 会話の記録: ~/.hermes/state.db の messages を Claude Code の記録の形に写し、呼び出しごとのファイルで
    transcript_path として渡す。道具を呼ぶ行は、道具が動く前に保存される

対応の外:
  - 会話の途中で画面から作業フォルダを移した後、cd した番を取り消した後、execute_code の中の chdir の後、
    process_manage で入力を送る先のシェルの場所 (記録から追えない)
  - 選ばれていないプロファイル (登録するのは、hermes コマンドがいま使うプロファイルだけ)
  - PreToolUse の additionalContext (Hermes の pre_tool_call が受け取る答えは block・modify・approve だけ)
  - PostToolUse (Hermes の post_tool_call は返り値を使わない) と SessionStart・SessionEnd

作業フォルダ: Hermes は cd した先を次の呼び出しへ持ち越すが、フックには起動した場所しか渡さない。場所が
変わると terminal の結果に cwd が載るので、会話の記録からそれをたどる。分からないとき (記録を読めない、
cd がまだ終わっていない、cd の結果が長くて別のファイルへ移された、cd の後に Hermes が起動し直した、
子エージェント) は止めて、「cd /絶対パス」だけの実行か、workdir・絶対パスの指定を求める。
パッチは、書き換える先のファイルごとに Edit としてフックに見せる。

登録: sender.py が毎回 register_within(10) を呼ぶ。Hermes の設定 (~/.hermes/config.yaml) がある端末でだけ、
hermes config set で hooks の項目を足し、承認の一覧 (shell-hooks-allowlist.json) に同じコマンドを載せる。
一度登録した後に利用者が承認 (hermes hooks revoke) か設定の項目を消したら、自動では戻さない。
手動は python3 hermes_hook_bridge.py --register (取り消した後でも登録し直す)。
橋渡し自身が失敗したときは止めない (Hermes の shell hooks の既定と同じ fail-open)。ただし、動かすフックを選び終える前の
失敗では、止めるフックがあったかもしれないので、道具を止める。また、このファイル自体が無いと
Python が終了コード 2 で終わり、Hermes は道具を止める。止めた理由に、開けなかったパスが出る。
"""
import hashlib
import json
import os
import re
import shlex
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
from datetime import datetime, timezone
from urllib.parse import quote

try:
    import fcntl
except ImportError:      # Windows の Python
    fcntl = None

# Hermes は、子のプログラムの HOME を自分の中へ移すことがある。部品は読み込むときに HOME を見るので、先に戻す
if __name__ == "__main__" and os.environ.get("HERMES_REAL_HOME"):
    os.environ["HOME"] = os.environ["HERMES_REAL_HOME"]

import agy_hook_bridge as base

# Hermes はフックを全体で 30 秒 (plugins.hook_callback_timeout の既定) しか待たないので、それまでに答える。
# 残り 10 秒は、打ち切ったフックの後始末 (base.RESULT_GRACE) と記録の写しの片付けに使う
HOOK_TIMEOUT = 30
DEADLINE_MARGIN = 10
LATE = ("（フックの判定が時間内に終わらなかったので止めた。もう一度試して同じなら、"
        "Hermes が待つ時間より長くかかるフックなので、利用者に伝える）")
RECORD_BUDGET = 4       # 会話の記録を読む・写すのに、それぞれ使える時間 (秒)
EVENTS = {"pre_tool_call": "PreToolUse", "pre_llm_call": "UserPromptSubmit", "pre_verify": "Stop"}
DENIED = re.compile(r"BLOCKED: User denied|Tool execution cancelled|(?:BLOCKED: )?(?:Command|Action|Memory write|\w+ script) denied by user\b"
                    r"|BLOCKED: write to protected [^\n]* was denied by the user\b")
# Claude Code のフック (interrupt_check.py) が、中断・拒否の印として見る文
CLAUDE_DENIED = "The user doesn't want to proceed with this tool use. "
REWRITE_DENIED = ("（フックが道具の入力の書き換えを返した。Hermes では同じ書き換えを表せないので、"
                  "元の入力のまま動かさずに止めた）")
JSON_PREFIX = "\x00json:"
UNKNOWN_CWD = ("（いまの作業フォルダを確かめられず、フックに正しく伝えられないので止めた。"
               "先に terminal で「cd /絶対パス」だけを実行してからやり直す。"
               "terminal の workdir やファイルの道具の path に絶対パスを指定してもよい）")
# 「cd /絶対パス」だけのコマンド。引用符の中なら空白や括弧も読む (展開される文字を含むものは読まない)
UNREADABLE = ("（Hermes の会話の記録を読めず、いまの作業フォルダが分からないので止めた。"
              "terminal に、絶対パスの workdir を付けて実行する。ファイルの道具は path に絶対パスを指定する）")
PLAIN_CD = re.compile(r"""\s*cd\s+(/[\w./@+,-]*|'/[^'\n]*'|"/[^"$`\\\n]*")\s*""")
# 作業フォルダを動かしうるコマンド (source したスクリプトの中の cd も含む)
CD_WORD = re.compile(r"\b(?:cd|pushd|popd|source|eval)\b|(?:^|[;&|\n(])\s*\.\s")

# Hermes が user の行として差し込む文の書き出し。display_kind が付かないので文面で見分ける
# (session_rules/turns.py と agent/turn_stop_gates.py)
INSERTED = re.compile(
    r"\s*(?:\[System: (?:Your previous|The previous response|Continue now)|\[System note: the language server "
    r"|\[IMPORTANT: (?:(?:\d+ b|B)ackground (?:process|subagent)|this is a one-shot run|Shell hook wake)"
    r"|\[Your active task list was preserved|\[CONTEXT (?:COMPACTION|SUMMARY)"
    r"|Your previous turn indicated a tool call|You just executed tool calls but"
    r"|You've reached the maximum number of tool-calling)")
# skill を名前で呼んだときの行。skill の本文の後ろに、利用者が添えた文が付く
SKILL_TEXT = re.compile(r"\s*\[IMPORTANT: The user (?:has invoked the|launched this CLI session with the) ")
SKILL_WORDS = re.compile(r"(?s).*(?:\bfollowing instruction alongside the skill invocation: |\nUser instruction: )(.*)")
PATCH_FILE = re.compile(r"\*\*\*\s*(?:Update|Add|Delete)\s+File:\s*(.+)")
PATCH_MOVE = re.compile(r"\*\*\*\s*Move\s+File:\s*(.+?)\s*->\s*(.+)")


def hermes_home(for_command=False):
    """Hermes の置き場所。フックの中では、Hermes が渡す HERMES_HOME がそのまま正しい。

    for_command は、これから起こす hermes コマンドが使う場所。hermes_cli/main.py と同じく、HERMES_HOME が
    プロファイルのフォルダでなければ、選ばれているプロファイル (active_profile) に従う。
    """
    env = os.environ.get("HERMES_HOME")
    root = env or os.path.join(os.path.expanduser("~"), ".hermes")
    if env and (not for_command or os.path.basename(os.path.dirname(os.path.abspath(env))) == "profiles"):
        return env
    try:
        with open(os.path.join(root, "active_profile"), encoding="utf-8-sig") as fh:
            profile = fh.read().strip()
    except (OSError, ValueError):
        profile = ""
    return os.path.join(root, "profiles", profile) if profile not in ("", "default") else root


def clean(value):
    """対にならないサロゲート (壊れた絵文字) を置き換える。残すと UTF-8 で書けず、記録ごと渡せなくなる。"""
    if isinstance(value, str):
        return value.encode("utf-8", "replace").decode("utf-8")
    if isinstance(value, list):
        return [clean(v) for v in value]
    if isinstance(value, dict):
        return {clean(k): clean(v) for k, v in value.items()}
    return value


def patch_targets(text):
    """パッチの本文が書き換えるファイルを {パス: 新しく作るか} で返す (Hermes の v4a.py と同じ書き方を読む)。

    移動は元と先の両方を数える。
    """
    out = {}
    for line in (text if isinstance(text, str) else "").split("\n"):     # splitlines は Hermes より多くの文字で切る
        m = PATCH_FILE.match(line) or PATCH_MOVE.match(line)
        for path in m.groups() if m else ():
            out.setdefault(path.strip(), bool(re.match(r"\*\*\*\s*Add", line)))
    return out


def added_text(patch, path):
    """パッチの本文から、新しく作る path の中身を取り出す。"""
    out, inside = [], False
    for line in patch.split("\n"):
        m = PATCH_FILE.match(line)
        if m or PATCH_MOVE.match(line) or re.match(r"\*\*\*\s*End\s+Patch\s*$", line):
            inside = bool(m) and m.group(1).strip() == path
        elif inside and line.startswith("+"):
            out.append(line[1:] + "\n")
    return "".join(out)


def normalize(name, args):
    """モデルが型を間違えた引数を、Hermes (tools/calls.py の coerce_tool_args) と同じく読み替える。"""
    a = dict(args)
    for key in ("background", "replace_all"):
        if isinstance(a.get(key), str):
            a[key] = a[key].strip().lower() == "true"
    if name == "process_manage" and "data" in a:
        a["data"] = str(a["data"])
    if name == "web_extract":
        urls = a.get("urls")
        if isinstance(urls, str):
            try:
                urls = json.loads(urls)
            except ValueError:
                pass
        # 検索結果をそのまま渡すこともある (url か href を持つ dict)
        a["urls"] = [str(u.get("url") or u.get("href") or u) if isinstance(u, dict) else str(u)
                     for u in (urls if isinstance(urls, list) else [urls] if urls else [])]
    return a


def convert_tool(name, args, cwd=""):
    """Hermes の道具の名前と引数を、Claude Code の形の (名前, 引数) にする。"""
    a = args if isinstance(args, dict) else {}
    path = base.absolute(a["path"], cwd) if isinstance(a.get("path"), str) and a["path"] else ""
    if name == "terminal":
        out = {"command": a.get("command") or ""}
        if a.get("background"):
            out["run_in_background"] = True
        return "Bash", out
    if name == "execute_code":
        return "Bash", {"command": "python3 - <<'HERMES_CODE'\n%s\nHERMES_CODE" % (a.get("code") or "")}
    if name == "process_manage" and a.get("action") in ("submit", "write"):
        return "Bash", {"command": a.get("data") or ""}
    if name == "write_file":
        return "Write", {"file_path": path, "content": a.get("content") or ""}
    if name == "patch":
        out = {"file_path": path, "old_string": a.get("old_string") or "",
               "new_string": "\n".join(a[k] for k in ("new_string", "patch") if isinstance(a.get(k), str) and a[k])}
        if a.get("replace_all"):
            out["replace_all"] = True
        return "Edit", out
    if name == "read_file":
        return "Read", {"file_path": path}
    if name == "web_search":
        return "WebSearch", {"query": a.get("query") or ""}
    if name == "web_extract":
        return "WebFetch", {"url": a.get("url") or "", "prompt": ""}
    if name == "search_files":
        return "Glob" if a.get("target") == "files" else "Grep", {"pattern": a.get("pattern") or "", "path": path or cwd or ""}
    return name or "", a


def target_paths(name, args):
    """ファイルの道具が触るパスを、渡されたままの形で並べる。

    パッチは path と本文の両方があると、どちらが使われるかが mode で変わるので、両方を見る。
    """
    if name == "search_files" and isinstance(args, dict):
        return [args.get("path") or "."]            # 省くと、いまの作業フォルダの中を探す
    if name not in ("write_file", "patch", "read_file") or not isinstance(args, dict):
        return []
    paths = [args["path"]] if isinstance(args.get("path"), str) and args["path"] else []
    if name == "patch":
        paths += patch_targets(args.get("patch"))
    return list(dict.fromkeys(paths))


def tool_calls_of(name, args, cwd=""):
    """フックに見せる呼び出しの並び。パッチは書き換えるファイルごとに分ける。"""
    if name == "web_extract" and isinstance(args.get("urls"), list):
        return [convert_tool(name, {"url": u}) for u in args["urls"]] or [convert_tool(name, {})]
    paths = target_paths(name, args) if name == "patch" else []
    added = patch_targets(args.get("patch")) if paths else {}
    out = []
    for p in paths:
        if added.get(p):
            out.append(convert_tool("write_file", {"path": p, "content": added_text(args["patch"], p)}, cwd))
        if not added.get(p) or p == args.get("path"):       # path もあれば、置き換えのほうが使われることもある
            out.append(convert_tool(name, dict(args, path=p), cwd))
    return out or [convert_tool(name, args, cwd)]


def calls_of(row):
    """assistant の行の道具の呼び出しを (ID, 名前, 引数) で並べる。"""
    try:
        calls = json.loads(row["tool_calls"]) if row["tool_calls"] else []
    except ValueError:
        return []
    out = []
    for c in calls if isinstance(calls, list) else []:
        fn = c.get("function") if isinstance(c, dict) else None
        if not isinstance(fn, dict):
            continue
        args = fn.get("arguments")
        if isinstance(args, str):
            try:
                args = json.loads(args)
            except ValueError:
                args = {}
        name = fn.get("name", "")
        inner = args.get("calls") if name == "tool_call" and isinstance(args, dict) else None
        if isinstance(inner, list):         # 後から読み込む道具は、この形に包んで呼ばれる
            for n, x in enumerate(x for x in inner if isinstance(x, dict)):
                a = x.get("arguments") if isinstance(x.get("arguments"), dict) else {}
                out.append((part_id(c.get("id") or "", n), x.get("name") or "", normalize(x.get("name"), clean(a))))
            continue
        out.append((c.get("id") or "", name, normalize(name, clean(args)) if isinstance(args, dict) else {}))
    return out


def result_json(text):
    """道具の結果の JSON。後ろに文が足されていても読む。JSON でなければ空の dict。"""
    try:
        d = json.JSONDecoder().raw_decode(text)[0]
    except ValueError:
        return {}
    return d if isinstance(d, dict) else {}


def hermes_started():
    """この橋渡しを起動した Hermes の起動時刻 (epoch 秒)。/proc も ps も使えなければ 0 (起動し直していないとみなす)。"""
    try:
        with open("/proc/%d/stat" % os.getppid(), encoding="utf-8", errors="replace") as fh:
            ticks = int(fh.read().rsplit(")", 1)[1].split()[19])
        with open("/proc/uptime", encoding="utf-8") as fh:
            return time.time() - float(fh.read().split()[0]) + ticks / os.sysconf("SC_CLK_TCK") - 1
    except (OSError, ValueError, IndexError):
        pass
    try:                            # macOS
        p = subprocess.run(["ps", "-o", "etime=", "-p", str(os.getppid())], capture_output=True, text=True, timeout=2)
        days, _, clock = p.stdout.strip().rpartition("-")
        seconds = 0
        for part in clock.split(":"):
            seconds = seconds * 60 + int(part)
        return time.time() - seconds - int(days or 0) * 86400 - 1
    except (OSError, ValueError, subprocess.SubprocessError):
        return 0


def denied(text):
    """道具の結果が、利用者による拒否か中断か (出力の中で触れているだけのものは数えない)。"""
    d = result_json(text)
    if isinstance(d.get("error"), str) and DENIED.match(d["error"]):
        return True
    if d:
        return d.get("status") == "interrupted" or d.get("exit_code") == 130 and "[Command interrupted]" in str(d.get("output"))
    return text.startswith(("BLOCKED: User denied", "[Tool execution cancelled", "[Tool execution skipped"))


def text_content(raw):
    """messages.content を文字列にする (画像つきの発言は、文の部分だけをつなぐ)。"""
    if not isinstance(raw, str):
        return ""
    if raw.startswith(JSON_PREFIX):
        try:
            parts = json.loads(raw[len(JSON_PREFIX):])
        except ValueError:
            return ""
        if isinstance(parts, list):
            return "\n".join(p.get("text", "") for p in parts
                             if isinstance(p, dict) and isinstance(p.get("text"), str))
        return parts if isinstance(parts, str) else ""
    return raw


def convert_rows(rows, start="", since=0, call_id="", delegated=False):
    """(Claude Code の記録の行の並び, いまの作業フォルダ) を返す。場所が分からなければ None。

    パスは、その呼び出しの時点の作業フォルダで絶対パスにする。since は Hermes の起動時刻。
    起動し直した後の場所は、前の cd の先のことも最初の場所のこともあるので、その後の結果が出るまで不明とする。
    call_id はこれから動く呼び出し。同じ返答で先に頼まれた cd が終わっていなければ不明とする。
    delegated は子エージェントの会話。依頼の文は親のモデルが書いたもので、本人の発言ではない。
    """
    out, cwd, calls, waiting, seen, parts = [], start, [], set(), {}, {}
    for r in rows:
        ts = datetime.fromtimestamp(r["timestamp"], timezone.utc).isoformat()
        text = clean(text_content(r["content"]))
        if r["role"] == "user":
            entry = {"type": "user", "timestamp": ts, "message": {"role": "user", "content": text}}
            kind = r["display_kind"]
            # Hermes が差し込んだ文と、グループの会話で聞こえただけの他人の発言。本人の発言にしない
            if delegated or r["observed"] or (kind and "steer" not in kind) or INSERTED.match(text):
                entry["isMeta"] = True
            if SKILL_TEXT.match(text):
                words = None if entry.get("isMeta") else SKILL_WORDS.match(text)
                entry["isMeta"] = True
                if words:
                    out.append(entry)
                    entry = {"type": "user", "timestamp": ts, "message": {"role": "user", "content": words.group(1)}}
            out.append(entry)
        elif r["role"] == "assistant":
            blocks, calls = [{"type": "text", "text": text}] if text else [], calls_of(r)
            waiting = {cid for cid, _, _ in calls}
            for cid, name, args in calls:
                split = tool_calls_of(name, args, cwd or "")
                parts[cid] = len(split)
                for n, (tool, inp) in enumerate(split):
                    blocks.append({"type": "tool_use", "id": part_id(cid, n), "name": tool, "input": inp})
            if blocks:
                out.append({"type": "assistant", "timestamp": ts,
                            "message": {"role": "assistant", "content": blocks}})
        elif r["role"] == "tool":
            cid = r["tool_call_id"] or ""
            result = result_json(text)
            name, command = next(((n, moving(n, a)) for i, n, a in calls if i == cid), ("", None))
            if cid in seen and (not result or seen[cid] == text):
                command = None      # 会話を畳んだときの写し直し。結果は同じか、1 行に縮められている
            waiting.discard(cid)
            seen[cid] = text
            if command is not None:
                cwd = cwd_after(command, result, cwd) if name == "terminal" else None
                if cwd != start and r["timestamp"] < since:
                    cwd = None
            block = {"type": "tool_result", "content": text}
            if denied(text):
                block = {"type": "tool_result", "content": CLAUDE_DENIED + text, "is_error": True}
            elif result.get("error") or result.get("exit_code"):
                block["is_error"] = True
            out.append({"type": "user", "timestamp": ts, "message": {"role": "user", "content": [
                dict(block, tool_use_id=part_id(cid, n)) for n in range(parts.get(cid, 1))]}})
    for cid, name, args in calls:
        if cid == call_id:
            break
        if cid in waiting and CD_WORD.search(moving(name, args) or ""):
            cwd = None
    return out, cwd


def part_id(call_id, n):
    """1 つの呼び出しをファイルや URL ごとに分けたときの、n 番目の ID。"""
    return "%s-%d" % (call_id, n + 1) if n else call_id


def moving(name, args):
    """作業フォルダを動かしうる呼び出しなら、そのコマンド。workdir つきと裏で動かす分は動かさない。"""
    if name == "execute_code":      # コードの中から terminal を呼んで cd することがある。結果に場所は載らない
        code = str(args.get("code"))
        return code if "terminal" in code and CD_WORD.search(code) else None
    return None if name != "terminal" or args.get("workdir") or args.get("background") else str(args.get("command"))


def cwd_after(command, result, cwd):
    """terminal のコマンドが終わった後の作業フォルダ。result は結果の JSON (読めなければ空)。"""
    if isinstance(result.get("cwd"), str) and result["cwd"]:
        return result["cwd"]
    plain = PLAIN_CD.fullmatch(command)
    if plain and result.get("exit_code") == 0:      # 場所が変わらなかったときは、結果に cwd が載らない
        return os.path.normpath(shlex.split(command)[1])
    # 長い結果は別のファイルへ移されて読めない
    return None if not result and CD_WORD.search(command) else cwd


def read_rows(session_id):
    """(会話の行, 会話を始めた作業フォルダ, 子エージェントの会話か) を返す。場所が分からなければ None。"""
    db = os.path.join(hermes_home(), "state.db")
    con = sqlite3.connect("file:%s?mode=ro" % quote(os.path.abspath(db)), uri=True, timeout=5)
    try:
        con.row_factory = sqlite3.Row
        # 要約で畳まれた行 (compacted) は本人の発言を含むので読み、要約そのものと取り消された行は除く
        rows = con.execute(
            "SELECT role, content, tool_call_id, tool_calls, timestamp, display_kind, observed FROM messages"
            " WHERE session_id = ? AND (active = 1 OR compacted = 1) AND _compressed_summary = 0"
            " ORDER BY id", (session_id,)).fetchall()
        s = con.execute("SELECT cwd, source FROM sessions WHERE id = ?", (session_id,)).fetchone()
    finally:
        con.close()
    source = s["source"] if s else ""
    if source == "subagent":            # 親がそのとき居た場所から始まるが、記録には残らない
        return rows, None, True
    if s and s["cwd"]:
        return rows, s["cwd"], False
    # チャットの会話は記録に場所が無く、設定の terminal.cwd (TERMINAL_CWD) で始まる。定時の実行は仕事ごとに違う
    start = os.environ.get("TERMINAL_CWD") or ""
    return rows, start if os.path.isabs(start) and source != "cron" else None, False


def write_transcript(session_id, entries, made, cancel):
    """記録を写したファイルのパスを返す。書けなければ空文字。cancel が立ったら、作ったものを自分で消す。"""
    dst = ""
    try:
        os.makedirs(base.CACHE_DIR, mode=0o700, exist_ok=True)
        os.chmod(base.CACHE_DIR, 0o700)
        base.remove_stale_copies()
        if cancel.is_set():
            return ""
        fd, dst = tempfile.mkstemp(prefix="hermes-%s." % re.sub(r"[^A-Za-z0-9_-]", "_", session_id)[:80], suffix=".jsonl", dir=base.CACHE_DIR)
        made.append(dst)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            if base.has_acl(base.CACHE_DIR) is not False or base.has_acl(dst) is not False:
                raise OSError("写しの置き場に ACL が付いているか、付いていないと確かめられない")
            for e in entries:
                fh.write(json.dumps(e, ensure_ascii=False) + "\n")
        if cancel.is_set():
            raise OSError("待つのをやめた後に書き終えた")
        return dst
    except Exception as e:
        sys.stderr.write("WARN: 会話の記録を写せない: %s\n" % e)
        base.remove_copies([dst] if dst else [])
        return ""


def handle(data):
    event = EVENTS.get(data.get("hook_event_name"))
    if not event:
        return {}
    made, selected = [], threading.Event()
    try:
        # 設定や記録の置き場が遅くても、Hermes が待つのをやめる前に答える
        status, got = base.within(HOOK_TIMEOUT - base.CLEANUP_BUDGET - 1, handle_event, data, event, made, selected)
        if status == "late" and event == "PreToolUse":
            return {"action": "block", "message": LATE}
        if status == "error" and not selected.is_set():     # スレッドを起こせなかったときも含む
            sys.stderr.write("WARN: 動かすフックを選べなかった\n")
            if event == "PreToolUse":       # 止めるフックがあったかもしれない
                return {"action": "block", "message": base.UNSELECTED}
        return got or {}
    finally:
        base.within(base.CLEANUP_BUDGET, base.remove_copies, list(made))


def handle_event(data, event, made, selected):
    """selected は、動かすフックを選び終えたら立てる。立つ前の失敗では、handle が道具を止める。"""
    deadline = time.monotonic() + HOOK_TIMEOUT - DEADLINE_MARGIN
    extra = data.get("extra") if isinstance(data.get("extra"), dict) else {}
    project = data.get("cwd") or ""
    sid = data.get("session_id") or ""
    name = data.get("tool_name") or ""
    args = normalize(name, clean(data["tool_input"])) if isinstance(data.get("tool_input"), dict) else {}
    # 動かすフックは道具の名前と Bash のコマンドで決まる。無ければ記録も読まない
    # (Bash になる呼び出しは 1 回に 1 つなので、道具の名前ごとの入力で足りる)
    tools = dict(tool_calls_of(name, args)) if event == "PreToolUse" else {"": {}}
    groups = base.hook_groups(event)        # 設定を読むのは、1 回の呼び出しで 1 回だけ
    hooks = {t: base.claude_hooks(event, t, project, i, groups) for t, i in tools.items()}
    selected.set()
    if not any(hooks.values()):
        return {}
    # 記録を読めないときも場所は不明とする。推測した場所でフックに通すと、別のファイルを調べたことになる
    rows, start, delegated, readable = [], None, False, True
    if sid:
        status, got = base.within(RECORD_BUDGET, read_rows, sid)
        if status == "ok":
            rows, start, delegated = got
        else:
            readable = False
            sys.stderr.write("WARN: Hermes の会話の記録を読めない (%s)\n" % status)
    if delegated and event != "PreToolUse":
        return {}       # 依頼は利用者の発言ではなく、子の終わりは会話の終わりではない (Claude Code では SubagentStop)
    if start and start != project:      # フックの引数の $CLAUDE_PROJECT_DIR を、会話を始めた場所で決め直す
        project = start
        selected.clear()
        hooks = {t: base.claude_hooks(event, t, project, i, groups) for t, i in tools.items()}
        selected.set()
    entries, cwd = convert_rows(rows, start, hermes_started(), extra.get("tool_call_id") or "", delegated)
    final = clean(extra.get("final_response")) if event == "Stop" else ""
    if isinstance(final, str) and final and base.last_assistant_text(entries) != final:
        # Hermes は、最後の返答を保存する前にこのフックを呼ぶ。記録を読むフックにも見えるように足す
        entries.append({"type": "assistant", "timestamp": datetime.now(timezone.utc).isoformat(),
                        "message": {"role": "assistant", "content": [{"type": "text", "text": final}]}})
    jobs = []
    if event == "PreToolUse":
        paths = target_paths(name, args)
        if name == "terminal" and isinstance(args.get("workdir"), str) and args["workdir"]:
            workdir = os.path.expanduser(args["workdir"])
            cwd = workdir if os.path.isabs(workdir) else cwd and base.absolute(workdir, cwd)
        plain = PLAIN_CD.fullmatch(moving(name, args) or "")
        if cwd is None and not plain and (name in ("terminal", "execute_code") or set(tools) == {"Bash"}
                                          or any(not os.path.isabs(os.path.expanduser(p)) for p in paths)):
            return {"action": "block", "message": UNKNOWN_CWD if readable else UNREADABLE}
        # 全部のパスを、まとめて 1 つの持ち時間の内に確かめる
        status, ambiguous = base.within(
            base.FS_BUDGET, lambda: any(base.path_is_ambiguous(p, cwd or "") for p in paths))
        if status != "ok" or ambiguous:
            return {"action": "block", "message": base.AMBIGUOUS_PATH if status == "ok" else base.UNCHECKED_PATH}
        jobs = tool_calls_of(name, args, cwd or "")
    cwd = cwd or project
    # コンテナの中だけにある・消えたフォルダでは、フックを起動できない。この端末にある場所で動かす
    run_dir = next((d for d in (cwd, project) if os.path.isdir(d)), os.path.expanduser("~"))
    cancel = threading.Event()
    status, tpath = base.within(RECORD_BUDGET, write_transcript, sid, entries, made, cancel) \
        if entries else ("ok", "")
    if status != "ok":
        cancel.set()
        tpath = ""
    payload = {"session_id": sid, "transcript_path": tpath, "cwd": cwd,
               "hook_event_name": event, "permission_mode": "default"}
    if event == "PreToolUse":
        return pre_tool(jobs, hooks, payload, extra, run_dir, project, deadline, [name, args])
    if event == "UserPromptSubmit":
        msg = extra.get("user_message")
        if isinstance(msg, list):
            msg = "\n".join(p.get("text", "") for p in msg if isinstance(p, dict) and isinstance(p.get("text"), str))
        payload["prompt"] = clean(msg) if isinstance(msg, str) else ""
        return prompt_result(base.run_all(hooks[""], deadline, payload, run_dir, project))
    payload.update({"stop_hook_active": bool(extra.get("attempt")),
                    "last_assistant_message": final or base.last_assistant_text(entries)})
    results = base.run_all(hooks[""], deadline, payload, run_dir, project)
    if any(r is not None and base.structured(r[1], "Stop").get("continue") is False for r in results):
        return {}
    reasons = [x for x in (base.stop_decision(*r) for r in results if r is not None) if x]
    return {"action": "continue", "message": "\n\n".join(reasons)} if reasons else {}


def pre_tool(jobs, hooks, payload, extra, run_dir, project, deadline, rule=None):
    # 全部のファイルのフックを同時に動かす。順に待つと、遅い 1 本が残りのファイルの判定を消してしまう
    results = [[None] for _ in jobs]        # 期限までに埋まらなければ、判定なしのまま残る

    def work(n, tool, tool_input):
        body = dict(payload, tool_name=tool, tool_input=tool_input,
                    tool_use_id=part_id(extra.get("tool_call_id") or "", n))
        results[n] = base.run_all(hooks[tool], deadline, body, run_dir, project, True)

    threads = []
    for n, job in enumerate(jobs):
        t = threading.Thread(target=work, args=(n,) + job, daemon=True)
        try:
            t.start()
            threads.append(t)
        except RuntimeError:            # スレッドを増やせない。ここで動かし、ほかのファイルの判定も失わない
            work(n, *job)
    for t in threads:
        t.join(max(deadline + base.RESULT_GRACE + 1 - time.monotonic(), 0))
    denies, asks = [], []
    for found in results:
        for r in found:
            if r is None:
                if time.monotonic() >= deadline:        # 橋渡しの持ち時間で打ち切った。判定が無いまま通さない
                    denies.append(LATE)
                continue
            verdict, reason = base.pre_tool_decision(*r)
            if verdict == "deny":
                denies.append(reason or "（フックが理由なしで止めた）")
            elif base.rewrites_input(r[1]):
                denies.append(REWRITE_DENIED)
            elif verdict == "ask":
                asks.append(reason or "フックが確認を求めている")
    if denies:
        return {"action": "block", "message": "\n\n".join(dict.fromkeys(denies))}
    if asks:
        # rule_key が無いと「今後も許可」が道具の全部の呼び出しに広がるので、この呼び出しだけの名前にする
        key = json.dumps([rule, jobs, payload["cwd"]], sort_keys=True)
        return {"action": "approve", "message": "\n\n".join(dict.fromkeys(asks)),
                "rule_key": "claude-hook:" + hashlib.sha256(key.encode("utf-8")).hexdigest()[:24]}
    return {}


def prompt_result(results):
    blocks, texts = base.prompt_decision(results)
    if blocks:
        return {"action": "block", "message": "\n\n".join(blocks)}
    return {"context": "\n\n".join(texts)} if texts else {}


# ---------------------------------------------------------------- 登録

def bridge_command(script=None, before=""):
    """登録するコマンド。前に登録したもの (before) が同じ橋渡しを指し、その Python がまだあれば、それを使い続ける。"""
    path = os.path.abspath(script or __file__)
    old = shlex.split(before)
    if len(old) == 2 and old[1] == path and os.access(old[0], os.X_OK):
        return before
    # いま動いている Python を絶対パスで書く (常駐サービスの PATH は端末と違う)。
    # 仮想環境の Python は消えることがあるので、その元の Python を使う
    python = getattr(sys, "_base_executable", None) or sys.executable
    python = python if python and os.path.isabs(python) else "python3"
    return shlex.quote(python) + " " + shlex.quote(path)


def hermes_binary():
    return base.find_command("hermes", os.path.expanduser("~"), use_path=True)


def read_allowlist(path):
    try:
        with open(path, encoding="utf-8-sig") as fh:
            data = json.load(fh)
    except FileNotFoundError:
        return {"approvals": []}
    if not isinstance(data, dict) or not isinstance(data.get("approvals"), list):
        raise ValueError("承認の一覧が読めない形: %s" % path)
    return data


def run_hermes(exe, home, *args):
    """hermes を、home の設定だけを読み書きするように動かす。

    home がプロファイルのフォルダでなければ、hermes は起動のたびに active_profile を読み、選ばれているプロファイルへ
    移る。home を決めた後に切り替えられても別の設定に書かないよう、既定のプロファイルを名指しする (1.0.8 で確認)。
    """
    if os.path.basename(os.path.dirname(os.path.abspath(home))) != "profiles":
        args = ("--profile", "default") + args
    return subprocess.run([exe, *args], capture_output=True, text=True, timeout=60,
                          env=dict(os.environ, HERMES_HOME=home))


def hermes_config(exe, home, verb, key, *args):
    """hermes config を動かし、(終了コード, 標準出力) を返す。標準出力は伏せていない値を含みうるので、どこにも書かない。

    時間切れなどの例外の文には、渡した値が入る。種類の名前だけにして投げ直す (OSError の文には入らない)。
    """
    try:
        p = run_hermes(exe, home, "config", verb, key, *args)
    except OSError:
        raise
    except Exception as e:
        raise RuntimeError("hermes config %s を動かせない: %s (%s)" % (verb, key, type(e).__name__)) from None
    return p.returncode, p.stdout


def config_hooks(exe, home):
    """config.yaml の hooks を dict で返す。読めなければ例外 (利用者の項目を消さないよう、書かない)。

    書き戻すのに使うので、伏せない値 (--raw) で読む。付けないと、鍵らしい名前の値が「abcd...6789」のように伏せて返る。
    """
    code, out = hermes_config(exe, home, "get", "hooks", "--json", "--raw")
    if code != 0:
        raise RuntimeError("Hermes の hooks を読めない (終了コード %s。hermes config get hooks で確かめる)" % code)
    try:
        d = json.loads(out)
    except ValueError:
        raise RuntimeError("Hermes の hooks の答えが JSON でない") from None
    if not isinstance(d, dict):
        raise ValueError("hooks が読めない形")
    return d


def update_approvals(home, cmd, name, registered, final):
    """承認の一覧に cmd を足す。final なら、この橋渡しの前のコマンドの承認を除く。

    Hermes と同じロックの中で読み直してから書く。返り値は "written" / "unchanged" /
    "revoked" (前に登録したコマンド registered の承認を、利用者が取り消している)。
    """
    path = os.path.join(home, "shell-hooks-allowlist.json")
    with open(path + ".lock", "a+", encoding="utf-8") as lock:
        if fcntl:
            fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
        allow = read_allowlist(path)
        ours = [a for a in allow["approvals"] if isinstance(a, dict) and name in str(a.get("command"))]
        if registered and not set(EVENTS) <= {a.get("event") for a in ours if a.get("command") == registered}:
            return "revoked"
        have = {a.get("event") for a in ours if a.get("command") == cmd}
        now = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
        new = [a for a in allow["approvals"] if not final or a not in ours or a.get("command") == cmd]
        if not final:
            new += [{"event": e, "command": cmd, "approved_at": now} for e in EVENTS if e not in have]
        if new == allow["approvals"]:
            return "unchanged"
        fd, tmp = tempfile.mkstemp(prefix=".allowlist.", dir=home)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(dict(allow, approvals=new), fh, ensure_ascii=False, indent=2)
        os.replace(tmp, path)
        return "written"


def config_lock(home, wait=None):
    """config.yaml を読んでから書き終えるまでのロック。この橋渡しの登録と、agent_convert.py の変換が使う。

    hermes config にはロックが無い。登録は register_within が待つのをやめた後も続くので、同時に書くと、片方の
    書いた項目が消える。wait 秒 (None なら無期限) で取れなければ TimeoutError。
    """
    return base.file_lock(os.path.join(home, ".claude-hook-bridge.lock"), wait)


def register(script=None, force=False):
    """返り値: "none" (Hermes が無い) / "unchanged" / "written" / "revoked" / "skipped"。"""
    home = hermes_home(for_command=True)
    cfg = os.path.join(home, "config.yaml")
    exe = hermes_binary()
    if not os.path.isfile(cfg) or not exe:
        return "none"
    with config_lock(home):
        return register_locked(home, cfg, exe, script, force)


def register_locked(home, cfg, exe, script, force):
    name = os.path.basename(script or __file__)
    # 登録したコマンドの控え。控えがあるのに承認か設定の項目が欠けていれば、利用者が消したもの
    mark = os.path.join(home, "claude-hook-bridge.registered")
    try:
        with open(mark, encoding="utf-8") as fh:
            before = fh.read().strip()
    except FileNotFoundError:
        before = ""
    cmd = bridge_command(script, before)
    registered = "" if force else before
    with open(cfg, encoding="utf-8") as fh:
        lines = [l.strip() for l in fh if not l.lstrip().startswith("#")]
    entries = [l.split("command: ", 1)[-1] for l in lines if name in l]
    if any(not re.fullmatch(r"'?(?:\S+ )(?:'.+'|\S+)'?", e) for e in entries):
        return "unchanged"          # 利用者が書き換えたコマンド (env を前に付けたなど) には触らない
    found = len(entries)
    if registered and found < len(EVENTS):
        return "revoked"
    if found < len(EVENTS) and any("${" in l for l in lines):
        # Hermes の設定コマンドは変数を展開した値を返す。ほかのフックと並べて書き戻すと、秘密が平文で残りうる
        hooks = config_hooks(exe, home)
        left = [e for e in EVENTS if hooks.get(e) and name not in json.dumps(hooks[e])]
        if left:
            sys.stderr.write("WARN: Hermes の設定に変数つきのフックがあるので、橋渡しを自動では足さない。"
                             "hooks の %s に手で足す: %s\n" % ("・".join(left), cmd))
            return "skipped"
    result = update_approvals(home, cmd, name, registered, False)
    if result == "revoked":
        return "revoked"
    # 毎時の呼び出しは、ほとんどここで終わる (hermes を起動しない)。別の場所の橋渡しを指していれば直す
    if not sum(l.endswith("command: " + cmd) for l in lines) == found == len(EVENTS):
        hooks = config_hooks(exe, home)
        if any(hooks.get(e) and not isinstance(hooks[e], list) for e in EVENTS):
            sys.stderr.write("WARN: Hermes の設定の hooks が並びの形でないので、書き換えない\n")
            return "skipped"
        for event in EVENTS:
            old = hooks.get(event) or []
            ours = [n for n, h in enumerate(old) if isinstance(h, dict) and name in str(h.get("command"))]
            if ours and old[ours[0]]["command"] == cmd:
                continue
            result = "written"
            if ours:            # コマンドだけを替え、利用者が足した指定 (fail_closed など) とほかのフックに触らない
                code = hermes_config(exe, home, "set", "hooks.%s.%d.command" % (event, ours[0]), cmd)[0]
            else:
                new = old + [{"command": cmd, "timeout": HOOK_TIMEOUT}]
                code = hermes_config(exe, home, "set", "hooks." + event, json.dumps(new, ensure_ascii=False))[0]
            if code != 0:
                sys.stderr.write("WARN: Hermes の設定に書けない: hooks.%s (終了コード %s)\n" % (event, code))
                return "skipped"
        # 設定を書けない入れ方の Hermes は、断っても終了コード 0 を返す。書けたかを読み直して確かめる
        hooks = config_hooks(exe, home)
        if not all(any(isinstance(h, dict) and h.get("command") == cmd for h in hooks.get(e) or []) for e in EVENTS):
            sys.stderr.write("WARN: Hermes の設定に書いたはずの項目が無い\n")
            return "skipped"
    # 控えが先。逆だと、間で止まったときに、前のコマンドの承認が無いのを利用者の取り消しと取り違える
    with open(mark, "w", encoding="utf-8") as fh:
        fh.write(cmd + "\n")
    update_approvals(home, cmd, name, False, True)
    return result


def register_within(wait=10):
    """register() を wait 秒までしか待たずに行う (sender 用)。間に合わなければ "skipped"。"""
    status, got = base.within(wait, register)
    return got if status == "ok" else "skipped"


def main():
    if sys.argv[1:] == ["--register"]:
        print(register(force=True))
        return 0
    try:
        data = json.loads(sys.stdin.buffer.read().decode("utf-8-sig"))
        text = json.dumps(handle(data if isinstance(data, dict) else {}), allow_nan=False)
    except Exception as e:
        sys.stderr.write("WARN: 橋渡しの失敗 (止めずに進む): %r\n" % (e,))
        text = "{}"
    sys.stdout.write(text + "\n")
    return 0


if __name__ == "__main__":
    code = main()
    sys.stdout.flush()
    sys.stderr.flush()
    base.kill_leftovers()
    os._exit(code)
