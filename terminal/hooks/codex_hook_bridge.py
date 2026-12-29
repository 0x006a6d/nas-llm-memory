#!/usr/bin/env python3
"""Codex のフックから、Claude Code 用のフックをそのまま動かす橋渡し。

agy 用 (agy_hook_bridge.py) と同じ考え方で、Claude Code の設定 (~/.claude/settings.json) と有効なプラグインの
hooks を毎回読み、同じイベントに登録されているフックを Claude Code と同じ入力で動かして、結果を Codex の
書式に直して返す。設定の読み取り・matcher と if の照合・フックの起動と打ち切りは agy 用の部品を使う。

直す所 (Codex 0.177.4 の実測と、本体に入っているフックの入出力の定義):
  - イベント名は同じ。PreToolUse・PostToolUse・UserPromptSubmit・Stop を受ける
  - 道具: Bash は名前も引数も同じ。apply_patch は、書き換えるファイルごとに Write (新しく作る) か Edit に分ける。
    MCP の道具の名前は Claude Code と同じ mcp__<server>__<tool>
  - 会話の記録: rollout の item_completed (UserMessage・AgentMessage・CommandExecution・FileChange) を
    Claude Code の記録の形に写し、呼び出しごとのファイルで transcript_path として渡す。フックが終わったら消す
  - 出力 (PreToolUse): 止める判定は permissionDecision: deny。additionalContext はそのまま渡す。
    ask は Codex が受け付けない (「unsupported permissionDecision:ask」) ので、止めて理由に確認が要ることを書く。
    allow は、入力の書き換え (updatedInput) を伴うときだけ受け付けるので、書き換えの無い allow は判定なしにする
  - 出力 (PostToolUse・UserPromptSubmit・Stop): 止める判定は decision: block、文は additionalContext

動かさないフック: agy 用と同じ (agy_hook_bridge.py の claude_hooks の説明)。
hooks-manifest.json で claude 向けだけにしたフックも、Claude Code の設定に入っていれば動かす。Claude Code と同じ
フックを全部動かすのが目的なので、意図した動き (agy・Hermes の橋渡しも同じ)。

ペインの状態: Claude Code の設定に agent-state-hook (~/dotfiles/bin) の登録があれば、引数の claude を codex に替えて動かし、
tmux のペインの状態を書く。上の 4 つのほか、SessionStart・SessionEnd・PermissionRequest・SubagentStop・Interrupt を、
状態を書くためだけに受ける。Interrupt (利用者の中断) は Stop として渡し、待ちに戻す。Stop は、どのフックも続けさせなかったときだけ書く。UserPromptSubmit は先に作業中と書き、フックが拒否したら
待ちに戻す。Claude Code の中から起動されたとき (CLAUDECODE がある) は書かない。子エージェントの印 (agent_id) はそのまま渡す。
フックに TMUX_PANE が無ければ書かない。Codex を --no-daemon なしで起動すると、フックは共有の常駐サーバーの中で動くので、
ペインの番号が渡らず、書かれない。

対応の外:
  - 別に書かれた状態のフックのうち、config.toml の [hooks] に書いたものと、「スクリプト codex」の 2 語でない形のもの。
    見つけられないので、橋渡しと両方が状態を書く
  - Claude Code 側の SessionStart・SessionEnd・PermissionRequest・SubagentStop のフック (状態のフックを除く)。SessionStart と
    SessionEnd に登録されているのは会話の収集と設定の取り込みで、Codex の分は sender.py が行っている (両方動かすと、
    同じ会話を 2 回集める)
  - 子エージェントへの依頼の文 (利用者の発言ではないので、UserPromptSubmit のフックを動かさない)
  - exec_command の workdir (Codex はフックに渡さない。相対パスは会話の作業フォルダを基準に見る)
  - 会話の記録に無い道具 (Web 検索など) の呼び出し

登録: agent_convert.py が register() を呼ぶ。~/.codex がある端末でだけ、hooks.json の各イベントの末尾に
この橋渡しを足す。ほかの項目には触れず、順番も変えない (Codex は、信頼の記録を並びの番号で持つ)。
別に書かれた「…/agent-state-hook codex」の項目が hooks.json に 1 つでも残っている間は、二重に書かないよう、橋渡しは状態を
書かない。外すのは、利用者が python3 codex_hook_bridge.py --replace-state-entries を動かしたときだけ。登録済みの橋渡しが状態を
書く版で、いま書けると確かめられなければ外さない。外すと後ろの項目の番号が変わるので、Codex の /hooks で信頼し直すまで、
橋渡しも動かない。
設定リポジトリの hooks-manifest.json に codex 向けの項目が残っている間は、同じフックが hooks.json の項目と
この橋渡しの両方から 2 回動く。hooks_apply.py がその項目を書き直すと並びが変わり、信頼し直しも要る。
そのため agent_convert.py は、manifest から codex 向けの項目が無くなり、hooks_apply.py が書いた項目が hooks.json からも
消えるまで登録しない (--register は確かめずに登録する)。
登録した後、利用者が Codex の /hooks で信頼するまでは動かない。手動は python3 codex_hook_bridge.py --register。
"""
import contextlib
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

import agy_hook_bridge as base

EVENTS = ("PreToolUse", "PostToolUse", "UserPromptSubmit", "Stop")
# ペインの状態を書くためだけに受けるイベントと、その制限時間 (秒)。SessionEnd と Interrupt は、Codex 0.180.0 の上限が 3 秒で、
# 超えて書くと起動のたびに警告が出る (codex-rs/hooks の session_end.rs と discovery.rs。ほかに上限のあるイベントは無い)
STATE_ONLY = {"SessionStart": base.STATE_TIMEOUT, "PermissionRequest": base.STATE_TIMEOUT,
              "SubagentStop": base.STATE_TIMEOUT, "SessionEnd": 3, "Interrupt": 3}
ASK_TIMEOUT = 20        # 登録済みの橋渡しに --state-events を聞くときの制限時間 (秒)
SHORT_BUDGET = 2        # SessionEnd と Interrupt で状態を書くのに使える時間 (秒)。橋渡しの起動と終了の分を残す
HOOK_TIMEOUT = 90       # Codex の hooks.json に書く、この橋渡しの制限時間 (秒)
DEADLINE_MARGIN = 20    # 打ち切られる前に答えを返すための余裕 (秒)
SELECT_BUDGET = 35      # 動かすフックを選ぶ (設定とプラグインを読み、照合する) のに使える時間 (秒)
NAME = os.path.basename(__file__)
LATE = "（フックの判定が時間内に終わらなかったので止めた）"
UNSELECTED = base.UNSELECTED
UNREADABLE_PATCH ="（パッチから書き換えるファイルを読み取れず、フックで調べられないので止めた）"
ASK = "（フックが利用者の確認を求めている。Codex のフックは確認の画面を出せないので止めた。利用者に聞いてから進める）"
REWRITE_DENIED = ("（フックが道具の入力の書き換えを返した。Codex では同じ書き換えを表せないので、"
                  "元の入力のまま動かさずに止めた）")
PATCH_HEAD = re.compile(r"(\s*)\*\*\* (Add|Update|Delete) File: (.+)")
PATCH_MOVE = re.compile(r"\*\*\* Move to: (.+)")


# ---------------------------------------------------------------- 道具と記録

def patch_path(text):
    """パッチに書かれたパス。Codex 0.177.4 は ~ を展開しない (「~」という名前のフォルダに書く) ので、そう読める形にする。"""
    text = text.strip()
    return "./" + text if text.startswith("~") else text


def patch_files(patch):
    """apply_patch の本文を、ファイルごとの {kind, path (書かれたまま), old, new} に分ける。

    移動は、元 (Update) と先 (Move) の両方にする。
    """
    calls, cur = [], None
    for line in (patch if isinstance(patch, str) else "").split("\n"):
        head, move = PATCH_HEAD.match(line), PATCH_MOVE.match(line)
        # Codex は字下げした見出しも読む。ただし Update の本文の中では、空白で始まる行は変わらない行になる
        # (タブなどで始まる行は、0.177.4 ではパッチ全体の失敗になる。見落とさないよう、見出しとして見せる)
        if head and not (head.group(1).startswith(" ") and cur and cur["kind"] in ("Update", "Move")):
            cur = {"kind": head.group(2), "path": patch_path(head.group(3)), "old": [], "new": []}
            calls.append(cur)
        elif move and cur:
            # 後ろの本文は、元と先で同じ並びに足す
            cur = dict(cur, kind="Move", path=patch_path(move.group(1)))
            calls.append(cur)
        elif cur and line[:1] in ("+", "-", " "):
            if line[0] != "+":
                cur["old"].append(line[1:])
            if line[0] != "-":
                cur["new"].append(line[1:])
    return calls


def patch_calls(patch, cwd):
    """apply_patch の本文を、ファイルごとの Claude Code の呼び出し (名前, 引数) に直す。

    移動の先はファイルを作るので Write にする。content は、パッチに書かれた分 (変えた行とその前後) だけになる。
    """
    out = []
    for c in patch_files(patch):
        path = base.absolute(c["path"], cwd)
        if c["kind"] in ("Add", "Move"):
            out.append(("Write", {"file_path": path, "content": "".join(x + "\n" for x in c["new"])}))
        else:
            out.append(("Edit", {"file_path": path, "old_string": "\n".join(c["old"]),
                                 "new_string": "\n".join(c["new"])}))
    return out


def tool_calls_of(name, args, cwd):
    """1 回の呼び出しを Claude Code の呼び出しの並びにする。入力は、項目の集まりでも文字列そのものでも読む。

    パッチからファイルを読み取れないときは、file_path が空の Edit と Write にする (handle_event が止める)。
    """
    if name == "apply_patch":
        return patch_calls(args.get("command") if isinstance(args, dict) else args, cwd) or [
            ("Edit", {"file_path": "", "old_string": "", "new_string": ""}), ("Write", {"file_path": "", "content": ""})]
    if name == "Bash" and isinstance(args, str):
        args = {"command": args}
    return [(name or "", args if isinstance(args, dict) else {})]


def change_call(path, change):
    """記録の FileChange の 1 ファイル分を、Claude Code の呼び出しにする。"""
    change = change if isinstance(change, dict) else {}
    if change.get("type") == "add":
        return "Write", {"file_path": path, "content": change.get("content") or ""}
    lines = [l for l in (change.get("unified_diff") or "").split("\n") if not l.startswith("@@")]
    return "Edit", {"file_path": path, "old_string": "\n".join(l[1:] for l in lines if l[:1] in ("-", " ")),
                    "new_string": "\n".join(l[1:] for l in lines if l[:1] in ("+", " "))}


def convert_rollout(lines):
    """Codex の会話の記録を、Claude Code の記録の行の並びにする。"""
    out = []

    def add(kind, ts, content):
        out.append({"type": kind, "timestamp": ts, "message": {"role": kind, "content": content}})

    def called(ts, tid, name, inp, result, error):
        add("assistant", ts, [{"type": "tool_use", "id": tid, "name": name, "input": inp}])
        block = {"type": "tool_result", "tool_use_id": tid, "content": result}
        add("user", ts, [dict(block, is_error=True) if error else block])

    for line in lines:
        try:
            d = json.loads(line)
            p = d["payload"] if d.get("type") == "event_msg" else None
        except Exception:
            continue
        if not isinstance(p, dict):
            continue
        ts = d.get("timestamp") or ""
        if p.get("type") == "turn_aborted" and p.get("reason") == "interrupted":
            add("user", ts, [{"type": "text", "text": "[Request interrupted by user]"}])
        item = p.get("item") if p.get("type") == "item_completed" else None
        if not isinstance(item, dict):
            continue
        kind, tid = item.get("type"), str(item.get("id") or "")
        if kind in ("UserMessage", "AgentMessage"):
            text = "\n".join(c["text"] for c in item.get("content") or []
                             if isinstance(c, dict) and isinstance(c.get("text"), str))
            if text and kind == "UserMessage":
                add("user", ts, text)
            elif text:
                add("assistant", ts, [{"type": "text", "text": text}])
        elif kind == "CommandExecution":
            cmd = item.get("command")
            # ["/bin/bash", "-lc", "コマンド"] の形なら、フックに渡るのと同じ中身だけにする
            if isinstance(cmd, list):
                cmd = cmd[2] if len(cmd) == 3 and cmd[1] in ("-lc", "-c") else shlex.join(str(c) for c in cmd)
            text = item.get("aggregated_output")
            if not isinstance(text, str):
                text = "".join(x for x in (item.get("stdout"), item.get("stderr")) if isinstance(x, str))
            called(ts, tid, "Bash", {"command": cmd or ""}, text, item.get("status") != "completed")
        elif kind == "FileChange":
            changes = item.get("changes") if isinstance(item.get("changes"), dict) else {}
            for n, (path, change) in enumerate(changes.items()):
                called(ts, tid if n == 0 else "%s_%d" % (tid, n), *change_call(path, change),
                       item.get("stdout") or "", item.get("status") != "completed")
    return out


def read_entries(src, cwd=""):
    with open(src, encoding="utf-8", newline="\n") as fh:
        return convert_rollout(fh)


# ---------------------------------------------------------------- フック

def handle(data):
    event = data.get("hook_event_name")
    body, remains = None, True
    limit = SHORT_BUDGET if event in ("SessionEnd", "Interrupt") else base.STATE_BUDGET
    if (event in EVENTS or event in STATE_ONLY) and os.environ.get("TMUX_PANE"):
        # 置き場が応答しなくても、ほかのフックへ進む。時間切れは、読めないときと同じく「残っている」とみなす。
        # 読むのにかかった分は、状態を書くのに使える時間から引く
        started = time.monotonic()
        status, found = base.within(limit, state_entry_remains)
        remains = status != "ok" or found
        limit = max(limit - (time.monotonic() - started), 0)
    if not remains:
        # 状態のフックが読む項目だけを渡す。値の扱い (compact の後の SessionStart、子エージェント) はフックの側が決める
        body = {k: data[k] for k in ("hook_event_name", "session_id", "agent_id", "source", "prompt") if data.get(k)}
        if event == "Interrupt":        # 利用者がターンを中断した。状態のフックはこの名前を知らないので、Stop として渡す
            body["hook_event_name"] = "Stop"
    # 発言は、agentctl が受け付けを 10 秒までしか待たないので、ほかのフックを待たずに作業中と書く。Codex 0.180.0 は、
    # フックが拒否した発言の後に Stop を送らない (実測) ので、拒否したときは、橋渡しが Stop と同じ入力で待ちに戻す
    undo = None
    if body and event == "UserPromptSubmit":
        undo = dict({k: body[k] for k in ("session_id", "agent_id") if k in body}, hook_event_name="Stop")
    return base.with_state("codex", body, lambda: answer(data, event), lambda out: out.get("decision") == "block",
                           limit, undo)


def answer(data, event):
    # 子エージェントへの依頼は利用者の発言ではなく、子の終わりは会話の終わりではない (Claude Code では SubagentStop)
    if event not in EVENTS or (event in ("UserPromptSubmit", "Stop") and data.get("agent_id")):
        return {}
    made = []
    try:
        return handle_event(data, event, made)
    finally:
        base.within(base.CLEANUP_BUDGET, base.remove_copies, list(made))


def handle_event(data, event, made):
    deadline = time.monotonic() + HOOK_TIMEOUT - DEADLINE_MARGIN
    cwd = data.get("cwd") or ""
    tooling = event in base.TOOL_EVENTS
    jobs = tool_calls_of(data.get("tool_name"), data.get("tool_input"), cwd) if tooling else [("", {})]

    def select():       # 設定を読むのは 1 回だけ。照合の時間も、ファイルの数によらず全部で MATCH_TOTAL 秒まで
        groups = base.hook_groups(event)
        until = time.monotonic() + base.MATCH_TOTAL
        return [(t, i, base.claude_hooks(event, t, cwd, i, groups, until)) for t, i in jobs]

    status, jobs = base.within(SELECT_BUDGET, select)
    if status != "ok":      # 止めるフックがあったかもしれないので、道具の前なら止める
        sys.stderr.write("WARN: 動かすフックを選べなかった (%s)\n" % status)
        return deny(LATE if status == "late" else UNSELECTED) if event == "PreToolUse" else {}
    if not any(hooks for _, _, hooks in jobs):      # 動かすフックが無ければ、会話の記録も写さない
        return {}
    if event == "PreToolUse" and data.get("tool_name") == "apply_patch":
        if not all(i["file_path"] for _, i, _ in jobs):
            return deny(UNREADABLE_PATCH)
        # フックに渡すパスは「..」を畳んである。検査には、パッチに書かれたままのパスを使う。0.177.4 も先に畳むが、
        # 版が変わってリンクを先にたどるようになっても、フックが調べたのと別のファイルに書かせない
        args = data.get("tool_input")
        paths = [c["path"] for c in patch_files(args.get("command") if isinstance(args, dict) else args)]
        status, ambiguous = base.within(base.FS_BUDGET,
                                        lambda: any(base.path_is_ambiguous(p, cwd) for p in paths))
        if status != "ok" or ambiguous:
            return deny(base.AMBIGUOUS_PATH if status == "ok" else base.UNCHECKED_PATH)
    cancel = threading.Event()
    status, got = base.within(base.TRANSCRIPT_BUDGET, base.write_transcript, data.get("transcript_path") or "",
                              data.get("session_id") or "", cwd, made, cancel, read_entries)
    if status == "late":
        cancel.set()
        sys.stderr.write("WARN: 会話の記録を写せなかったので、記録なしでフックを動かす\n")
    # Codex の入力は Claude Code と同じ名前の項目を持つので、記録の場所と道具だけを差し替える
    payload = dict(data, transcript_path=got[0] if status == "ok" else "")
    if tooling:
        response = data.get("tool_response")
        bodies = []
        for n, (tool, inp, _) in enumerate(jobs):
            tid = str(data.get("tool_use_id") or "")
            body = dict(payload, tool_name=tool, tool_input=inp, tool_use_id=tid if n == 0 else "%s_%d" % (tid, n))
            if event == "PostToolUse" and isinstance(response, str):
                body["tool_response"] = {"stdout": response, "stderr": "", "interrupted": False}
            bodies.append(body)
    else:
        bodies = [payload]
    results = run_jobs(jobs, bodies, deadline, cwd, event == "PreToolUse")
    if event == "PreToolUse":
        return pre_tool(jobs, results, deadline)
    results = [r for found in results for r in found]
    if event == "PostToolUse":
        return post_tool(results)
    if event == "UserPromptSubmit":
        stops, texts = base.prompt_decision(results)
        return block("\n\n".join(stops)) if stops else context(event, texts)
    if any(r is not None and base.structured(r[1], "Stop").get("continue") is False for r in results):
        return {}
    reasons = [x for x in (base.stop_decision(*r) for r in results if r is not None) if x]
    return block("\n\n".join(reasons)) if reasons else {}


def run_jobs(jobs, bodies, deadline, cwd, block_on_failure):
    """全部のファイルのフックを同時に動かす。順に待つと、遅い 1 本が残りのファイルの判定を消してしまう。"""
    results = [[None] * len(hooks) for _, _, hooks in jobs]

    def work(n):
        results[n] = base.run_all(jobs[n][2], deadline, bodies[n], cwd, cwd, block_on_failure)

    threads = []
    for n in range(len(jobs)):
        t = threading.Thread(target=work, args=(n,), daemon=True)
        try:
            t.start()
            threads.append(t)
        except RuntimeError:
            work(n)
    for t in threads:
        t.join(max(deadline + base.RESULT_GRACE + 1 - time.monotonic(), 0))
    return list(results)


def deny(reason):
    return {"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "deny",
                                   "permissionDecisionReason": reason}}


def block(reason):
    return {"decision": "block", "reason": reason}


def context(event, texts):
    texts = [t for t in texts if t.strip()]
    return {"hookSpecificOutput": {"hookEventName": event, "additionalContext": "\n\n".join(texts)}} if texts else {}


def added_context(out, event):
    hso = base.structured(out, event).get("hookSpecificOutput")
    text = hso.get("additionalContext") if isinstance(hso, dict) else None
    return text if isinstance(text, str) else ""


def pre_tool(jobs, results, deadline):
    denies, texts, rewrites = [], [], []
    for (tool, inp, hooks), found in zip(jobs, results):
        for h, r in zip(hooks, found):
            if r is None:
                if time.monotonic() >= deadline:    # 橋渡しの持ち時間で打ち切った。判定が無いまま通さない
                    denies.append(LATE)
                continue
            verdict, reason = base.pre_tool_decision(*r)
            if verdict == "deny":
                denies.append(reason or "（フックが理由なしで止めた）")
                continue
            if verdict == "ask":
                denies.append("\n".join(x for x in (reason, ASK) if x))
                continue
            if base.rewrites_input(r[1]):
                new = base.structured(r[1], "PreToolUse")["hookSpecificOutput"]["updatedInput"]
                # Codex は allow を伴う書き換えだけを受け付ける。フックが許可していない物を許可に変えない。
                # 書き換えられるのは command だけなので、ほかの項目 (timeout など) も変える書き換えは止める
                if (tool == "Bash" and verdict == "approve" and h[3] and isinstance(new.get("command"), str)
                        and dict(new, command="") == dict(inp, command="")):
                    rewrites.append(dict(inp, command=new["command"]))
                else:
                    denies.append(REWRITE_DENIED)
            texts.append(added_context(r[1], "PreToolUse"))
    if len(rewrites) > 1 and any(x != rewrites[0] for x in rewrites):
        denies.append(REWRITE_DENIED)
    if denies:
        return deny("\n\n".join(dict.fromkeys(denies)))
    out = context("PreToolUse", list(dict.fromkeys(texts)))
    if rewrites:
        out.setdefault("hookSpecificOutput", {"hookEventName": "PreToolUse"}).update(
            permissionDecision="allow", updatedInput=rewrites[0])
    return out


def post_tool(results):
    reasons, texts = [], []
    for r in results:
        if r is None:
            continue
        rc, out, err = r
        d = base.structured(out, "PostToolUse")
        if d.get("decision") == "block" or d.get("continue") is False:
            reasons.append(base.as_text(d.get("reason") or d.get("stopReason")) or "（フックが理由なしで止めた）")
        elif rc == 2:
            reasons.append(err.strip() or "（フックが終了コード 2 で止めた。理由は出力されていない）")
        texts.append(added_context(out, "PostToolUse"))
    return {**(block("\n\n".join(dict.fromkeys(reasons))) if reasons else {}),
            **context("PostToolUse", list(dict.fromkeys(texts)))}


# ---------------------------------------------------------------- 登録

def bridge_command(before=""):
    """登録するコマンド。前に登録した橋渡しのスクリプトと Python がまだあれば使い続ける (信頼し直しを避ける)。

    置き場が 2 つある端末 (開発用のリポジトリと配布先) でも、先に登録したほうのスクリプトがある間は、そちらのままにする。
    """
    path = os.path.abspath(__file__)
    try:
        old = shlex.split(before)
    except ValueError:
        old = []
    if len(old) == 2 and os.path.isabs(old[1]) and os.path.isfile(old[1]):
        if shutil.which(old[0]):
            return before
        path = old[1]
    # 仮想環境の Python は消えることがあるので、その元の Python を使う
    python = getattr(sys, "_base_executable", None) or sys.executable
    python = python if python and os.path.isabs(python) else "python3"
    return shlex.quote(python) + " " + shlex.quote(path)


def is_ours(handler):
    """この橋渡しを動かす項目か。bridge_command() と同じ「Python スクリプト」の形で、スクリプトの名前が同じものだけ。"""
    try:
        words = shlex.split(handler["command"])
    except (TypeError, KeyError, ValueError, AttributeError):
        return False
    return len(words) == 2 and os.path.basename(words[1]) == NAME


def updated(data):
    """hooks.json の中身に、この橋渡しを足した (場所が変わっていれば直した) ものを返す。形が違えば例外。"""
    data = json.loads(json.dumps(data))
    hooks = data.setdefault("hooks", {})
    timeouts = dict(dict.fromkeys(EVENTS, HOOK_TIMEOUT), **STATE_ONLY)
    # 足すイベントにも、前に登録したのと同じ置き場のスクリプトを使う
    known = next((h["command"] for e in timeouts for g in hooks.get(e, []) for h in g["hooks"] if is_ours(h)), "")
    for event, timeout in timeouts.items():
        groups = hooks.setdefault(event, [])
        ours = [h for g in groups for h in g["hooks"] if is_ours(h)]
        if ours:
            for h in ours:
                h["command"] = bridge_command(h["command"])
        else:
            groups.append({"hooks": [{"type": "command", "command": bridge_command(known), "timeout": timeout}]})
    return data


def is_state_entry(handler):
    """別に書かれた、状態のフックを直接動かす項目か。「…/agent-state-hook codex」の形だけ。"""
    try:
        words = shlex.split(handler["command"]) if handler.get("type") == "command" else []
    except (TypeError, KeyError, ValueError, AttributeError):
        return False
    return len(words) == 2 and os.path.basename(words[0]) == "agent-state-hook" and words[1] == "codex"


def codex_home():
    """Codex の設定の場所。Codex と同じく、環境変数 CODEX_HOME があればそこ。"""
    return os.environ.get("CODEX_HOME") or os.path.expanduser("~/.codex")


def state_entry_remains():
    """いまの Codex の hooks.json に、別に書かれた状態のフックが 1 つでも残っているか。フックのたびに、1 ファイルだけを読む。

    残っている間は、二重に書かないよう、橋渡しは状態を書かない。読めないときも、残っているものとして扱う。
    """
    try:
        with open(os.path.join(codex_home(), "hooks.json"), encoding="utf-8-sig") as fh:
            hooks = json.load(fh).get("hooks") or {}
        return any(is_state_entry(h) for groups in hooks.values() for g in groups for h in g["hooks"])
    except FileNotFoundError:
        return False
    except Exception:
        return True


def why_no_state():
    """いまの設定と環境で、橋渡しが状態を書けない理由。書けるなら空。フックのたびには確かめない (--state-events だけが使う)。"""
    if os.environ.get("CLAUDECODE"):
        return "環境変数 CLAUDECODE があるので、橋渡しは状態を書かない。Claude Code の外のシェルで動かす"
    command = base.state_command("codex")
    if command is None:
        return ("Claude Code の設定に agent-state-hook の登録が無いか読めない、"
                "または AGY_BRIDGE_SKIP の式が agent-state-hook に一致する")
    if isinstance(command, list):       # args のある登録は、シェルを通さずに動く
        script = command[0]
    else:                               # フックを動かすのと同じシェルに、$HOME などを展開させる
        try:
            script = subprocess.run("printf %s " + command[:-len("codex")], shell=True, stdin=subprocess.DEVNULL,
                                    capture_output=True, text=True, timeout=5).stdout
        except (OSError, ValueError, subprocess.SubprocessError):
            script = ""
    # 名前だけなら PATH から探す。相対パスは、フックが動くフォルダで変わるので確かめられない
    found = shutil.which(script) if script and (os.path.isabs(script) or os.sep not in script) else None
    if not found or not os.path.isfile(found):
        return "登録されている agent-state-hook のスクリプトが無いか、実行できない: %s" % (script or command)
    return ""


def state_events():
    """--state-events の答え。この版が状態を書くイベントと、いまの設定と環境で書けるか (書けなければ理由)。"""
    why = why_no_state()
    return {"events": [*EVENTS, *STATE_ONLY], "ready": not why, "why": why}


def why_not_replace(data):
    """別に書かれた状態のフックを外してはいけない理由。外してよければ空。

    登録済みの橋渡しを実際に動かして聞く。--state-events を知らない古い版は {} を返すので、対応した版と区別できる。
    """
    commands = {e: [h["command"] for g in data["hooks"].get(e, []) for h in g["hooks"] if is_ours(h)]
                for e in (*EVENTS, *STATE_ONLY)}
    missing = [e for e, found in commands.items() if not found]
    if missing:
        return "橋渡しが登録されていないイベントがある (%s)。先に登録する" % "・".join(missing)
    for command in sorted({c for found in commands.values() for c in found}):
        try:
            p = subprocess.run(shlex.split(command) + ["--state-events"], stdin=subprocess.DEVNULL,
                               capture_output=True, timeout=ASK_TIMEOUT)
            got = json.loads(p.stdout)
            events, ready, why = set(got["events"]), got["ready"], got.get("why")
        except Exception:
            events, ready, why = set(), False, ""
        if not events >= set(commands):
            return "登録済みの橋渡しが、状態を書く版だと確かめられない: %s" % command
        if ready is not True:
            return "橋渡しが状態を書けない。%s" % (why or "理由は分からない")
    return ""


def without_state_entries(data):
    """(別に書かれた状態のフックを外した中身, 外した数) を返す。同じグループに並んだほかの項目は残す。"""
    data, count = json.loads(json.dumps(data)), 0
    for groups in (data.get("hooks") or {}).values():
        for g in list(groups):
            left =[h for h in g["hooks"] if not is_state_entry(h)]
            if len(left) == len(g["hooks"]):
                continue
            count += len(g["hooks"]) - len(left)
            g["hooks"] = left
            if not left:
                groups.remove(g)
    return data, count


def is_registered(codex_dir):
    """hooks.json にこの橋渡しの項目があるか。読めなければ None。"""
    try:
        with open(os.path.join(codex_dir, "hooks.json"), encoding="utf-8-sig") as fh:
            hooks = json.load(fh).get("hooks") or {}
        return any(is_ours(h) for groups in hooks.values() for g in groups for h in g["hooks"])
    except FileNotFoundError:
        return False
    except Exception:
        return None


@contextlib.contextmanager
def hooks_lock(spool, wait):
    """hooks_apply.py も同じファイルを書くので、同じロックを使う。wait 秒 (None なら無期限) で取れなければ TimeoutError。"""
    os.makedirs(spool, exist_ok=True)
    with base.file_lock(os.path.join(spool, ".hooks_apply.lock"), wait):
        yield


def register(codex_dir=None, dry_run=False, wait=None):
    """この橋渡しを登録する。既にある項目は外さず、並びも変えない。返り値は rewrite と同じ。"""
    return rewrite(lambda data: updated(data), codex_dir, dry_run, wait)


def replace_state_entries(codex_dir=None):
    """別に書かれた状態のフックを外し、橋渡しに任せる。利用者が引数で明示したときだけ呼ぶ (信頼し直しが要るため)。

    返り値は rewrite と同じで、外してはいけないときは "refused"。
    """
    said = {}

    def change(data):
        said.clear()
        new, said["gone"] = without_state_entries(data)
        said["why"] = why_not_replace(data) if said["gone"] else ""
        return data if said["why"] else new

    got = rewrite(change, codex_dir)
    if said.get("why"):
        sys.stderr.write("別に書かれた agent-state-hook の項目を外さない: %s\n" % said["why"])
        return "refused"
    if got == "written":
        sys.stderr.write("%s から、別に書かれた agent-state-hook の項目を %d 件外した (橋渡しが代わりに動かす)。"
                         "Codex を起動し直し、/hooks で信頼し直す。それまで橋渡しのフックは動かない\n"
                         % (os.path.join(codex_dir or codex_home(), "hooks.json"), said["gone"]))
    return got


def rewrite(change, codex_dir=None, dry_run=False, wait=None):
    """hooks.json を change(中身) の結果に書き換える。codex_dir が無ければ codex_home() の中のものを使う。

    返り値: "none" (Codex が無い) / "unchanged" / "written" / "skipped" (読めない・書けない・書き換えが重なった)。
    dry_run では、ロックのファイルも含めて何も作らない。wait はロックを待つ秒数 (None なら取れるまで)。
    """
    from agent_convert import keep_access
    home = os.path.expanduser("~")
    cfg = codex_dir or codex_home()
    if not os.path.isdir(cfg):
        return "none"
    link = os.path.join(cfg, "hooks.json")
    path = os.path.realpath(link)
    spool, tmp = os.path.join(home, ".claude-spool"), None

    def now():
        """リンク先と、その中身の状態。読んでから書くまでに利用者が書き換えたら変わる。"""
        real = os.path.realpath(link)
        try:
            st = os.stat(real)
        except FileNotFoundError:
            return real, None
        return real, (st.st_mtime_ns, st.st_size, st.st_ino, st.st_ctime_ns)

    try:
        with contextlib.nullcontext() if dry_run else hooks_lock(spool, wait):
            for _ in range(3):
                before = now()
                path = before[0]
                try:
                    with open(path, encoding="utf-8-sig") as fh:
                        data = json.load(fh)
                except FileNotFoundError:
                    data = {"hooks": {}}
                new = change(data)
                if new == data:
                    return "unchanged"
                if dry_run:
                    return "written"
                fd, tmp = tempfile.mkstemp(prefix=".hooks.json.", dir=os.path.dirname(path))
                with os.fdopen(fd, "w", encoding="utf-8") as fh:
                    keep_access(Path(path), fd, tmp)    # 読める相手を変えない。保てなければ例外で "skipped"
                    json.dump(new, fh, ensure_ascii=False, indent=2)
                    fh.write("\n")
                if now() == before:
                    os.replace(tmp, path)
                    tmp = None
                    return "written"
                os.unlink(tmp)         # 利用者の書き換えを消さないよう、読み直す
                tmp = None
            return "skipped"
    except Exception as e:
        sys.stderr.write("WARN: Codex の hooks.json を書き換えられない: %s (%r)\n" % (path, e))
        return "skipped"
    finally:
        if tmp and os.path.exists(tmp):
            os.unlink(tmp)


def main():
    if sys.argv[1:] == ["--register"]:
        print(register())
        return 0
    if sys.argv[1:] == ["--replace-state-entries"]:
        got = replace_state_entries()
        print(got)
        return 1 if got in ("refused", "skipped") else 0
    if sys.argv[1:] == ["--state-events"]:
        print(json.dumps(state_events()))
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
