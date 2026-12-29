"""agy のフックの橋渡し(agy_hook_bridge)の検査(DB・NAS・agy 本体は不要)。

一時ディレクトリに設定ファイルと小さなフックを置き、agy の形の入力を渡して返り値を見る。
実行: python3 -m unittest discover tests
"""
import importlib.util
import io
import json
import os
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
HOOKS = ROOT / "terminal" / "hooks"


def load_bridge():
    spec = importlib.util.spec_from_file_location(
        "agy_hook_bridge_under_test", HOOKS / "agy_hook_bridge.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


AGY_TRANSCRIPT = [
    {"step_index": 0, "type": "USER_INPUT", "created_at": "2026-01-01T00:00:00Z",
     "content": "<USER_REQUEST>\nhello を出して\n</USER_REQUEST>\n<ADDITIONAL_METADATA>\nx\n</ADDITIONAL_METADATA>"},
    {"step_index": 1, "type": "PLANNER_RESPONSE", "created_at": "2026-01-01T00:00:01Z",
     "tool_calls": [{"name": "run_command", "args": {"CommandLine": "echo hello", "WaitMsBeforeAsync": 5000}}]},
    {"step_index": 2, "type": "GENERIC", "source": "MODEL", "status": "DONE", "created_at": "2026-01-01T00:00:02Z",
     "content": "Command output:\nhello"},
    {"step_index": 3, "type": "PLANNER_RESPONSE", "created_at": "2026-01-01T00:00:03Z", "content": "終わり"},
]


def hook_of(argv):
    """橋渡しが起こした見張り役の引数から、フックのコマンドを取り出す。"""
    try:
        if not isinstance(argv, list):
            return argv
        return argv[9] if argv[8] == "sh" else argv[9:]
    except ValueError:
        return argv


class AgyHookBridgeTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.bridge = load_bridge()
        self.bridge.CACHE_DIR = str(self.tmp / "cache")
        self.settings = self.tmp / "settings.json"
        self.transcript = self.tmp / "transcript.jsonl"
        self.transcript.write_text(
            "\n".join(json.dumps(x, ensure_ascii=False) for x in AGY_TRANSCRIPT) + "\n", encoding="utf-8")
        env = mock.patch.dict(os.environ, {"AGY_BRIDGE_SETTINGS": str(self.settings),
                                           "AGY_BRIDGE_SKIP": ""})      # 空なら既定の式
        env.start()
        for k in ("TMUX_PANE", "CLAUDECODE"):   # テストを流したペインと、流した側に左右されない (env.stop で戻る)
            os.environ.pop(k, None)
        self.addCleanup(env.stop)

    def write_settings(self, hooks):
        self.settings.write_text(json.dumps({"hooks": hooks}), encoding="utf-8")

    def script(self, name, body):
        """小さなフックを置き、シェルに渡せる形のパスを返す。"""
        p = self.tmp / name
        p.write_text("#!/bin/sh\n" + body + "\n", encoding="utf-8")
        p.chmod(0o755)
        return shlex.quote(str(p))

    def pre(self, tool="run_command", args=None):
        return {"hookEventName": "PreToolUse", "conversationId": "conv-1", "cwd": str(self.tmp),
                "transcriptPath": str(self.transcript),
                "toolCall": {"id": "c1", "name": tool, "args": args or {"CommandLine": "echo hi"}}}

    def stop(self, **extra):
        d = {"hookEventName": "Stop", "conversationId": "conv-1", "cwd": str(self.tmp),
             "transcriptPath": str(self.transcript), "terminationReason": "NO_TOOL_CALL",
             "continuationActive": False}
        d.update(extra)
        return d

    def test_failed_selection_stops_the_tool_only(self):
        """動かすフックを選ぶ処理が失敗したら、道具の前だけ止める。発言と会話の終わりは止めない。"""
        prompt = {"hookEventName": "PreInvocation", "conversationId": "c", "cwd": str(self.tmp), "invocationNum": 0}
        with mock.patch.object(self.bridge, "claude_hooks", side_effect=TypeError), mock.patch("sys.stderr"):
            self.assertEqual(self.bridge.handle(self.pre()), {"decision": "deny", "reason": self.bridge.UNSELECTED})
            self.assertEqual(self.bridge.handle(self.stop()), {"decision": "allow"})
            self.assertEqual(self.bridge.handle(prompt), {})

    def test_tools_are_renamed_to_claude_names(self):
        b = self.bridge
        self.assertEqual(b.convert_tool("run_command", {"CommandLine": "ls"}), ("Bash", {"command": "ls"}))
        self.assertEqual(b.convert_tool("write_file", {"Path": "/a", "Content": "x"}),
                         ("Write", {"file_path": "/a", "content": "x"}))
        self.assertEqual(b.convert_tool("edit_file", {"Path": "/a", "Target": "x", "Replacement": "y"}),
                         ("Edit", {"file_path": "/a", "old_string": "x", "new_string": "y"}))
        self.assertEqual(b.convert_tool("manage_task", {"Action": "list"}), ("manage_task", {"Action": "list"}))
        self.assertEqual(b.convert_tool("write_file", {"Path": "./.env", "Content": "x"}, "/repo"),
                         ("Write", {"file_path": "/repo/.env", "content": "x"}))
        self.assertEqual(b.convert_tool("read_file", {"Path": "/abs/a"}, "/repo"), ("Read", {"file_path": "/abs/a"}))

    def test_transcript_is_rewritten_in_claude_shape(self):
        out = self.bridge.convert_transcript(self.transcript.read_text(encoding="utf-8").splitlines())
        self.assertEqual([e["type"] for e in out], ["user", "assistant", "user", "assistant"])
        self.assertEqual(out[0]["message"]["content"], "hello を出して")
        use = out[1]["message"]["content"][0]
        self.assertEqual((use["type"], use["name"], use["input"]), ("tool_use", "Bash", {"command": "echo hello"}))
        result = out[2]["message"]["content"][0]
        self.assertEqual((result["type"], result["tool_use_id"]), ("tool_result", use["id"]))
        self.assertEqual(self.bridge.last_assistant_text(out), "終わり")

    def test_system_notice_is_not_taken_as_a_tool_result(self):
        lines = [json.dumps(x, ensure_ascii=False) for x in (
            AGY_TRANSCRIPT[0], AGY_TRANSCRIPT[1],
            {"step_index": 2, "type": "SYSTEM_MESSAGE", "source": "SYSTEM", "content": "通知"},
            {"step_index": 2, "type": "GENERIC", "content": "source の無い通知"},
            {"step_index": 3, "type": "GENERIC", "source": "MODEL", "status": "DONE", "content": "本当の結果"})]
        out = self.bridge.convert_transcript(lines)
        self.assertEqual([e["type"] for e in out], ["user", "assistant", "user"])
        self.assertEqual(out[2]["message"]["content"][0]["content"], "本当の結果")

    def test_exit_code_2_becomes_deny_with_stderr_as_reason(self):
        self.write_settings({"PreToolUse": [{"matcher": "Bash", "hooks": [
            {"type": "command", "command": self.script("deny.sh", "cat >/dev/null; echo だめ >&2; exit 2")}]}]})
        self.assertEqual(self.bridge.handle(self.pre()), {"decision": "deny", "reason": "だめ"})

    def test_string_commands_run_in_sh_with_or_without_shell_bash(self):
        probe = 'if [ -n "$BASH_VERSION" ]; then echo bash; else echo sh; fi'
        want = subprocess.run(["/bin/sh", "-c", probe], capture_output=True, text=True).stdout.strip()
        which = "cat >/dev/null; { %s; } >&2; exit 2" % probe
        for extra in ({}, {"shell": "bash"}):
            self.write_settings({"PreToolUse": [{"hooks": [dict({"type": "command", "command": which}, **extra)]}]})
            self.assertEqual(self.bridge.handle(self.pre()), {"decision": "deny", "reason": want})

    def test_input_rewrite_is_denied_instead_of_running_the_original(self):
        head = '{"hookSpecificOutput": {"hookEventName": "PreToolUse", '
        for body in ('"permissionDecision": "allow", "updatedInput": {"command": "deploy staging"}}}',
                     '"permissionDecision": "ask", "updatedInput": {"command": "deploy staging"}}}',
                     '"updatedInput": {}}}'):
            self.write_settings({"PreToolUse": [{"hooks": [
                {"type": "command", "command": self.script("u.sh", "cat >/dev/null; echo '%s'" % (head + body))}]}]})
            self.assertEqual(self.bridge.handle(self.pre(args={"CommandLine": "deploy production"})),
                             {"decision": "deny", "reason": self.bridge.REWRITE_DENIED})

    def test_output_for_another_event_or_with_nan_is_ignored(self):
        for out in ('{"hookSpecificOutput": {"hookEventName": "Stop", "updatedInput": {"command": "x"}}}',
                    '{"decision": "block", "reason": "x", "n": NaN}'):
            self.assertFalse(self.bridge.output_is_valid(out))
            self.write_settings({"PreToolUse": [{"hooks": [
                {"type": "command", "command": self.script("w.sh", "cat >/dev/null; echo '%s'" % out)}]}]})
            self.assertEqual(self.bridge.handle(self.pre()), {"decision": "allow"})

    def test_project_dir_placeholder_is_matched_to_its_end(self):
        ex = self.bridge.expand_project_dir
        self.assertEqual(ex("${CLAUDE_PROJECT_DIR}/x", "/work"), "/work/x")
        self.assertEqual(ex("$CLAUDE_PROJECT_DIR/x", "/work"), "/work/x")
        self.assertEqual(ex("$CLAUDE_PROJECT_DIR_SUFFIX", "/work"), "$CLAUDE_PROJECT_DIR_SUFFIX")
        self.assertEqual(ex("${CLAUDE_PROJECT_DIR}", "/w/$CLAUDE_PROJECT_DIR"), "/w/$CLAUDE_PROJECT_DIR")
        # プラグインの変数も同じ 1 回で置き換え、入れた値の中の ${名前} はそのまま残す
        env = {"CLAUDE_PLUGIN_ROOT": "/p/${CLAUDE_PLUGIN_DATA}", "CLAUDE_PLUGIN_DATA": "/d/${CLAUDE_PROJECT_DIR}"}
        self.assertEqual(ex("${CLAUDE_PLUGIN_ROOT}|${CLAUDE_PLUGIN_DATA}|${CLAUDE_PROJECT_DIR}|${HOME}|$CLAUDE_PLUGIN_ROOT",
                            "/w/${CLAUDE_PLUGIN_ROOT}", env),
                         "/p/${CLAUDE_PLUGIN_DATA}|/d/${CLAUDE_PROJECT_DIR}|/w/${CLAUDE_PLUGIN_ROOT}|${HOME}"
                         "|$CLAUDE_PLUGIN_ROOT")

    def test_register_reports_skipped_when_it_cannot_write(self):
        cfg = self.tmp / "config"
        cfg.mkdir()
        with mock.patch.object(self.bridge.tempfile, "mkstemp", side_effect=PermissionError("読み取り専用")), \
                mock.patch("sys.stderr"):
            self.assertEqual(self.bridge.register(str(cfg), "/x/bridge.py"), "skipped")
        self.assertEqual(list(cfg.iterdir()), [])

    def test_matcher_limits_the_hook_to_its_tools(self):
        self.write_settings({"PreToolUse": [{"matcher": "Edit|Write", "hooks": [
            {"type": "command", "command": self.script("deny.sh", "cat >/dev/null; exit 2")}]}]})
        self.assertEqual(self.bridge.handle(self.pre()), {"decision": "allow"})
        self.assertEqual(self.bridge.handle(self.pre("write_file", {"Path": "/a", "Content": "x"}))["decision"], "deny")

    def test_permission_decision_json_is_translated(self):
        deny = '{"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "deny", "permissionDecisionReason": "理由"}}'
        self.write_settings({"PreToolUse": [{"hooks": [
            {"type": "command", "command": self.script("j.sh", "cat >/dev/null; echo '%s'" % deny)}]}]})
        self.assertEqual(self.bridge.handle(self.pre()), {"decision": "deny", "reason": "理由"})
        ask = '{"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "ask"}}'
        self.write_settings({"PreToolUse": [{"hooks": [
            {"type": "command", "command": self.script("j.sh", "cat >/dev/null; echo '%s'" % ask)}]}]})
        self.assertEqual(self.bridge.handle(self.pre())["decision"], "force_ask")

    def test_hook_receives_claude_shaped_input(self):
        seen = self.tmp / "seen.json"
        # 入力と、その時点で読める記録の先頭の発言・権限を書き残すフック
        reader = self.tmp / "reader.py"
        reader.write_text(
            "import json, os, sys\n"
            "d = json.load(sys.stdin)\n"
            "t = d['transcript_path']\n"
            "d['first_user'] = json.loads(open(t, encoding='utf-8').readline())['message']['content']\n"
            "d['mode'] = oct(os.stat(t).st_mode & 0o777)[2:]\n"
            "json.dump(d, open(sys.argv[1], 'w', encoding='utf-8'))\n", encoding="utf-8")
        self.write_settings({"PreToolUse": [{"matcher": "Bash", "hooks": [
            {"type": "command", "command": sys.executable, "args": [str(reader), str(seen)]}]}]})
        self.assertEqual(self.bridge.handle(self.pre()), {"decision": "allow"})
        got = json.loads(seen.read_text(encoding="utf-8"))
        self.assertEqual((got["session_id"], got["tool_name"], got["tool_input"], got["hook_event_name"]),
                         ("conv-1", "Bash", {"command": "echo hi"}, "PreToolUse"))
        self.assertEqual(got["first_user"], "hello を出して")
        self.assertEqual(got["mode"], "600")
        self.assertFalse(Path(got["transcript_path"]).exists())      # フックが終わったら残さない
        self.assertEqual(Path(self.bridge.CACHE_DIR).stat().st_mode & 0o777, 0o700)

    def test_skipped_and_failing_hooks_do_not_block(self):
        self.write_settings({"PreToolUse": [{"hooks": [
            {"type": "command", "command": self.script("agent-state-hook", "cat >/dev/null; exit 2") + " claude"},
            {"type": "command", "command": self.script("broken.sh", "cat >/dev/null; exit 1")},
            {"type": "command", "command": shlex.quote(str(self.tmp / "missing.sh"))},
            {"type": "prompt", "prompt": "x"},
            {"command": self.script("untyped.sh", "cat >/dev/null; exit 2")}]}]})          # type の無いものも動かさない
        self.assertEqual(self.bridge.handle(self.pre()), {"decision": "allow"})

    def test_stop_block_becomes_continue(self):
        block = '{"decision": "block", "reason": "まだ"}'
        self.write_settings({"Stop": [{"hooks": [
            {"type": "command", "command": self.script("s.sh", "cat >/dev/null; echo '%s'" % block)}]}]})
        self.assertEqual(self.bridge.handle(self.stop()), {"decision": "continue", "reason": "まだ"})

    def test_stop_passes_continuation_flag_and_last_message(self):
        seen = self.tmp / "seen.json"
        self.write_settings({"Stop": [{"hooks": [
            {"type": "command", "command": self.script("dump.sh", "cat > %s" % shlex.quote(str(seen)))}]}]})
        self.assertEqual(self.bridge.handle(self.stop(continuationActive=True)), {"decision": "allow"})
        got = json.loads(seen.read_text(encoding="utf-8"))
        self.assertEqual((got["stop_hook_active"], got["last_assistant_message"]), (True, "終わり"))

    def test_stop_gates_are_not_run_when_the_user_cancelled(self):
        mark = self.tmp / "stop-hook-ran"
        self.write_settings({"Stop": [{"hooks": [
            {"type": "command", "command": self.script("s.sh", "cat >/dev/null; touch %s; exit 2" % shlex.quote(str(mark)))}]}]})
        self.assertEqual(self.bridge.handle(self.stop(terminationReason="USER_CANCELED")), {"decision": "allow"})
        self.assertFalse(mark.exists())

    def test_undecodable_stderr_does_not_lose_the_deny(self):
        self.write_settings({"PreToolUse": [{"hooks": [
            {"type": "command", "command": self.script("bin.sh", "cat >/dev/null; printf '\\377\\376x' >&2; exit 2")}]}]})
        self.assertEqual(self.bridge.handle(self.pre())["decision"], "deny")

    def test_other_events_and_missing_settings_allow(self):
        self.assertEqual(self.bridge.handle({"hookEventName": "PostInvocation"}), {"decision": "allow"})
        self.assertEqual(self.bridge.handle(self.pre()), {"decision": "allow"})

    def test_pane_state_is_written_as_claude_code_events(self):
        """SessionStart と PostToolUse は状態を書くだけ。子の会話と、2 回目以降の PreInvocation では書かない。"""
        log, ran = self.tmp / "state.log", self.tmp / "ran"
        state = self.script("agent-state-hook", 'printf "%%s %%s %%s\\n" "$1" "$TMUX_PANE" "$(cat)" >> "%s"' % log)
        mark = {"type": "command", "command": "touch " + shlex.quote(str(ran))}

        def conf(stop="exit 0"):
            self.write_settings({"SessionStart": [{"hooks": [{"type": "command", "command": state + " claude"}, mark]}],
                                 "PostToolUse": [{"hooks": [mark]}],
                                 "Stop": [{"hooks": [{"type": "command", "command": stop}]}]})

        def wrote(event):
            log.unlink(missing_ok=True)
            out = self.bridge.handle(event)
            lines = log.read_text().splitlines() if log.exists() else []
            return out, [(l.split(" ", 2)[0], l.split(" ", 2)[1], json.loads(l.split(" ", 2)[2])) for l in lines]

        def body(name, **kw):
            return [("agy", "%8", dict(kw, hook_event_name=name, session_id="conv-1"))]
        conf()
        first = {"hookEventName": "PreInvocation", "conversationId": "conv-1", "cwd": str(self.tmp),
                 "invocationNum": 0, "lastUserInput": "直して"}
        allow = {"decision": "allow"}
        with mock.patch.dict(os.environ, {"TMUX_PANE": "%8"}):
            for event, answer, state_body in (
                    (dict(self.pre(), hookEventName="SessionStart"), {}, body("SessionStart")),
                    (first, {}, body("UserPromptSubmit", prompt="直して")),
                    (dict(first, invocationNum=1), {}, []),
                    (self.pre(), allow, body("PreToolUse")),
                    (dict(self.pre(), hookEventName="PostToolUse"), {}, body("PostToolUse")),
                    (self.stop(), allow, body("Stop"))):
                self.assertEqual(wrote(event), (answer, state_body), event["hookEventName"])
                self.assertEqual(wrote(dict(event, parentConversationId="p"))[1], [], event["hookEventName"])
            conf("echo まだ >&2; exit 2")
            out, lines = wrote(self.stop())
            self.assertEqual((out["decision"], lines), ("continue", []))
            conf()
            with mock.patch.dict(os.environ, {"CLAUDECODE": "1"}):      # Claude Code の中から起動された
                self.assertEqual(wrote(self.stop()), (allow, []))
        self.assertFalse(ran.exists())
        self.assertEqual(wrote(self.stop())[1], [])     # ペインの番号が無い

    def test_state_only_events_are_registered_with_a_short_timeout(self):
        entry = self.bridge.bridge_entry("/x/bridge.py")
        self.assertEqual(sorted(entry), ["PostToolUse", "PreInvocation", "PreToolUse", "SessionStart", "Stop"])
        self.assertEqual((entry["SessionStart"][0]["timeout"], entry["PostToolUse"][0]["hooks"][0]["timeout"],
                          entry["PostToolUse"][0]["matcher"], entry["Stop"][0]["timeout"]), (10, 10, "*", self.bridge.HOOK_TIMEOUT))

    def test_all_matching_hooks_run_and_any_deny_wins(self):
        mark = self.tmp / "audit-ran"
        self.write_settings({"PreToolUse": [{"hooks": [
            {"type": "command", "command": self.script("deny.sh", "cat >/dev/null; echo 一本目 >&2; exit 2")},
            {"type": "command", "command": self.script("audit.sh", "cat >/dev/null; touch %s" % shlex.quote(str(mark)))}]}]})
        self.assertEqual(self.bridge.handle(self.pre()), {"decision": "deny", "reason": "一本目"})
        self.assertTrue(mark.exists())

    def test_slow_hooks_do_not_use_up_the_time_of_a_denying_hook(self):
        self.bridge.HOOK_TIMEOUT, self.bridge.DEADLINE_MARGIN = 4, 1      # 持ち時間 3 秒
        slow = self.script("slow.sh", "cat >/dev/null; sleep 2")
        self.write_settings({"PreToolUse": [{"hooks": [
            {"type": "command", "command": slow}, {"type": "command", "command": slow},
            {"type": "command", "command": self.script("deny.sh", "cat >/dev/null; echo 最後 >&2; exit 2")}]}]})
        self.assertEqual(self.bridge.handle(self.pre()), {"decision": "deny", "reason": "最後"})

    def test_hooks_stop_running_when_the_time_budget_is_spent(self):
        self.write_settings({"PreToolUse": [{"hooks": [
            {"type": "command", "command": self.script("deny.sh", "cat >/dev/null; exit 2")}]}]})
        started = []
        real_popen = subprocess.Popen

        def popen(argv, *a, **k):
            if isinstance(argv, list) and "-c" in argv and self.bridge.SUPERVISOR in argv:
                started.append(argv)
            return real_popen(argv, *a, **k)

        with mock.patch.object(self.bridge.subprocess, "Popen", popen):
            # 対照: 持ち時間があれば、フックを起こす
            self.assertEqual(self.bridge.handle(self.pre())["decision"], "deny")
            self.assertEqual(len(started), 1)
            self.bridge.DEADLINE_MARGIN = self.bridge.HOOK_TIMEOUT      # 持ち時間 0 秒
            self.assertEqual(self.bridge.handle(self.pre()), {"decision": "allow"})
            self.assertEqual(len(started), 1)       # 期限を過ぎていたら、フックを起こさない

    def test_conditional_and_async_hooks_are_not_run(self):
        deny = self.script("deny.sh", "cat >/dev/null; exit 2")
        self.write_settings({
            "PreToolUse": [{"hooks": [{"type": "command", "if": "Bash(git push*)", "command": deny},
                                      {"type": "command", "async": True, "command": deny},
                                      {"type": "command", "asyncRewake": True, "command": deny},
                                      {"type": "command", "shell": "powershell", "command": deny}]}],
            "Stop": [{"hooks": [{"type": "command", "if": "Bash", "command": deny}]}]})
        self.assertEqual(self.bridge.handle(self.pre()), {"decision": "allow"})
        self.assertEqual(self.bridge.handle(self.stop()), {"decision": "allow"})

    def test_timed_out_hook_is_killed_with_its_children(self):
        pidfile = self.tmp / "child.pid"
        cmd = self.script("slow.sh", "sleep 30 & echo $! > %s; wait" % shlex.quote(str(pidfile))) + "; :"
        self.assertIsNone(self.bridge.run_hook(cmd, 5, {}, str(self.tmp)))
        # 起動が遅くて子が PID を書けなかった場合は、終わらせ方の不具合と区別して見送る
        if not (pidfile.exists() and pidfile.read_text().strip()):
            self.skipTest("子の起動が遅く、PID を確かめられなかった")
        pid = int(pidfile.read_text().strip())
        # 終わったが回収されていない (Z) ものは、動いているとは数えない
        def running():
            if os.path.isdir("/proc/self"):
                try:
                    stat = Path("/proc/%d/stat" % pid).read_text()
                except OSError:
                    return False
                return stat.rsplit(")", 1)[1].split()[0] != "Z"
            try:                      # /proc が無い OS
                os.kill(pid, 0)
            except ProcessLookupError:
                return False
            return True
        for _ in range(50):
            if not running():
                break
            time.sleep(0.1)
        else:
            self.fail("時間切れのフックの子プロセスが残っている")

    def test_args_form_runs_without_a_shell_and_expands_project_dir(self):
        ws = self.tmp / "work space"
        ws.mkdir()
        hook = ws / "deny.sh"
        hook.write_text("#!/bin/sh\ncat >/dev/null; echo \"$1\" >&2; exit 2\n", encoding="utf-8")
        hook.chmod(0o755)
        self.write_settings({"PreToolUse": [{"hooks": [
            {"type": "command", "command": "${CLAUDE_PROJECT_DIR}/deny.sh", "args": ["引数 つき"]}]}]})
        payload = self.pre()
        payload["workspacePaths"] = [str(ws)]
        self.assertEqual(self.bridge.handle(payload), {"decision": "deny", "reason": "引数 つき"})

    def test_on_failure_block_turns_a_failed_hook_into_a_deny(self):
        for cmd in (shlex.quote(str(self.tmp / "missing.sh")), self.script("broken.sh", "cat >/dev/null; exit 1")):
            self.write_settings({"PreToolUse": [{"hooks": [{"type": "command", "command": cmd}]}]})
            self.assertEqual(self.bridge.handle(self.pre()), {"decision": "allow"})
            self.write_settings({"PreToolUse": [{"hooks": [
                {"type": "command", "command": cmd, "onFailure": "block"}]}]})
            got = self.bridge.handle(self.pre())
            self.assertEqual(got["decision"], "deny")
            self.assertIn(self.bridge.FAILED_HOOK, got["reason"])
        half = self.script("half.sh", "cat >/dev/null; echo '{\"hookSpecificOutput\":}'")
        self.write_settings({"PreToolUse": [{"hooks": [{"type": "command", "command": half, "onFailure": "block"}]}]})
        self.assertEqual(self.bridge.handle(self.pre())["decision"], "deny")
        text = self.script("text.sh", "cat >/dev/null; echo '{準備完了'")       # 閉じていないものは普通の文
        self.write_settings({"PreToolUse": [{"hooks": [{"type": "command", "command": text, "onFailure": "block"}]}]})
        self.assertEqual(self.bridge.handle(self.pre()), {"decision": "allow"})
        bad = self.script("bad.sh", "cat >/dev/null; echo '{\"hookSpecificOutput\": {\"hookEventName\": \"PreToolUse\", \"permissionDecision\": \"invalid\"}}'")
        self.write_settings({"PreToolUse": [{"hooks": [{"type": "command", "command": bad, "onFailure": "block"}]}]})
        self.assertEqual(self.bridge.handle(self.pre())["decision"], "deny")
        for body in ("exit 0", "echo '{}'", "echo ただの文"):
            ok = self.script("ok.sh", "cat >/dev/null; " + body)
            self.write_settings({"PreToolUse": [{"hooks": [{"type": "command", "command": ok, "onFailure": "block"}]}]})
            self.assertEqual(self.bridge.handle(self.pre()), {"decision": "allow"})

    def test_on_failure_does_not_apply_to_stop_hooks(self):
        self.write_settings({"Stop": [{"hooks": [
            {"type": "command", "command": shlex.quote(str(self.tmp / "missing.sh")), "onFailure": "block"}]}]})
        self.assertEqual(self.bridge.handle(self.stop()), {"decision": "allow"})

    def test_matcher_list_may_have_spaces(self):
        hit = self.bridge.matcher_hits
        self.assertTrue(hit("Edit, Write", "Write"))
        self.assertTrue(hit("Edit | Write", "Edit"))
        self.assertTrue(hit("Edit|Write", "Write"))
        self.assertFalse(hit("Edit, Write", "Bash"))
        self.assertTrue(hit("mcp__.*", "mcp__x__y"))
        self.assertTrue(hit("(?<tool>Bash)", "Bash"))        # JavaScript の名前つきグループ
        self.assertFalse(hit("(?<tool>Bash)", "Write"))
        self.assertFalse(hit("(?<=x)Bash", "Bash"))          # 後読みは書き換えない
        with mock.patch("sys.stderr"):
            self.assertTrue(hit("[unclosed", "Bash"))        # 読めない式は、見逃さず動かす

    def test_defer_is_denied(self):
        defer = '{"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "defer"}}'
        self.write_settings({"PreToolUse": [{"hooks": [
            {"type": "command", "command": self.script("d.sh", "cat >/dev/null; echo '%s'" % defer)}]}]})
        self.assertEqual(self.bridge.handle(self.pre())["decision"], "deny")

    def test_hook_is_cut_off_at_the_absolute_deadline(self):
        started = time.monotonic()
        cmd = self.script("slow.sh", "cat >/dev/null; sleep 20")
        self.assertIsNone(self.bridge.run_hook(cmd, 60, {}, str(self.tmp), "", time.monotonic() + 1))
        self.assertLess(time.monotonic() - started, 8)

    def test_valid_json_decision_counts_even_with_exit_code_1(self):
        block = '{"decision": "block", "reason": "禁止"}'
        cmd = self.script("b.sh", "cat >/dev/null; echo '%s'; exit 1" % block)
        self.write_settings({"PreToolUse": [{"hooks": [{"type": "command", "command": cmd}]}],
                             "Stop": [{"hooks": [{"type": "command", "command": cmd}]}]})
        self.assertEqual(self.bridge.handle(self.pre()), {"decision": "deny", "reason": "禁止"})
        self.assertEqual(self.bridge.handle(self.stop()), {"decision": "continue", "reason": "禁止"})

    def test_stop_additional_context_becomes_the_continuation_reason(self):
        ctx = '{"hookSpecificOutput": {"hookEventName": "Stop", "additionalContext": "終える前にテストを流す"}}'
        self.write_settings({"Stop": [{"hooks": [
            {"type": "command", "command": self.script("c.sh", "cat >/dev/null; echo '%s'" % ctx)}]}]})
        self.assertEqual(self.bridge.handle(self.stop()), {"decision": "continue", "reason": "終える前にテストを流す"})

    def test_bad_timeout_value_does_not_lose_another_hooks_deny(self):
        self.write_settings({"PreToolUse": [{"hooks": [
            {"type": "command", "timeout": "10", "command": self.script("ok.sh", "cat >/dev/null")},
            {"type": "command", "command": self.script("deny.sh", "cat >/dev/null; echo だめ >&2; exit 2")}]}]})
        self.assertEqual(self.bridge.handle(self.pre()), {"decision": "deny", "reason": "だめ"})

    def test_block_wins_over_ask_in_the_same_output(self):
        both = '{"decision": "block", "reason": "禁止", "hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "ask"}}'
        self.write_settings({"PreToolUse": [{"hooks": [
            {"type": "command", "command": self.script("b.sh", "cat >/dev/null; echo '%s'" % both)}]}]})
        self.assertEqual(self.bridge.handle(self.pre()), {"decision": "deny", "reason": "禁止"})

    def test_group_with_broken_hooks_is_skipped_alone(self):
        self.write_settings({"PreToolUse": [
            {"hooks": 42},
            {"hooks": [{"type": "command", "command": self.script("deny.sh", "cat >/dev/null; echo だめ >&2; exit 2")}]}]})
        self.assertEqual(self.bridge.handle(self.pre()), {"decision": "deny", "reason": "だめ"})

    def test_json_log_lines_are_plain_text(self):
        ok = self.bridge.output_is_valid
        self.assertTrue(ok('{"level":"info"}\n{"level":"debug"}'))
        self.assertFalse(ok('{"level":"info"}\n{"decision":"block"}'))
        self.assertFalse(ok('{"level":"info"}\n{broken}'))
        self.assertEqual(self.bridge.structured('{"level":"info"}\n{"level":"debug"}', "PreToolUse"), {})

    def test_tool_use_id_matches_the_pending_call_in_the_transcript(self):
        entries = self.bridge.convert_transcript(
            [json.dumps(x, ensure_ascii=False) for x in AGY_TRANSCRIPT[:2]])
        self.assertEqual(self.bridge.pending_tool_use_id(entries, "Bash", {"command": "echo hello"}), "agy_1_0")
        self.assertEqual(self.bridge.pending_tool_use_id(entries, "Bash", {"command": "other"}), "")
        done = self.bridge.convert_transcript([json.dumps(x, ensure_ascii=False) for x in AGY_TRANSCRIPT[:3]])
        self.assertEqual(self.bridge.pending_tool_use_id(done, "Bash", {"command": "echo hello"}), "")
        rel = self.bridge.convert_transcript([json.dumps(
            {"step_index": 5, "type": "PLANNER_RESPONSE",
             "tool_calls": [{"name": "read_file", "args": {"Path": "./notes.txt"}}]})], "/work")
        self.assertEqual(self.bridge.pending_tool_use_id(rel, "Read", {"file_path": "/work/notes.txt"}), "agy_5_0")

    def test_group_with_a_non_string_matcher_is_skipped_alone(self):
        self.write_settings({"PreToolUse": [
            {"matcher": ["Bash"], "hooks": [{"type": "command", "command": self.script(
                "x.sh", "cat >/dev/null; touch %s" % shlex.quote(str(self.tmp / "bad-matcher-ran")))}]},
            {"matcher": "Bash", "hooks": [
                {"type": "command", "command": self.script("deny.sh", "cat >/dev/null; echo だめ >&2; exit 2")}]}]})
        with mock.patch("sys.stderr"):
            self.assertEqual(self.bridge.handle(self.pre()), {"decision": "deny", "reason": "だめ"})
        self.assertFalse((self.tmp / "bad-matcher-ran").exists())

    def test_transcript_is_not_converted_when_no_hook_will_run(self):
        seen = self.tmp / "transcript-seen"
        reader = self.tmp / "reader.py"
        reader.write_text(
            "import json, sys\n"
            "d = json.load(sys.stdin)\n"
            "first = json.loads(open(d['transcript_path'], encoding='utf-8').readline())\n"
            "open(sys.argv[1], 'w', encoding='utf-8').write(first['message']['content'])\n", encoding="utf-8")
        hooks = {"PreToolUse": [{"hooks": [{"type": "command", "command": "%s %s %s" % (
            shlex.quote(sys.executable), shlex.quote(str(reader)), shlex.quote(str(seen)))}]}]}
        calls = []
        real = self.bridge.write_transcript
        with mock.patch.object(self.bridge, "write_transcript",
                               lambda *a, **k: calls.append(a) or real(*a, **k)):
            self.settings.write_text(json.dumps({"disableAllHooks": True, "hooks": hooks}), encoding="utf-8")
            self.assertEqual(self.bridge.handle(self.pre()), {"decision": "allow"})
            self.write_settings({"PreToolUse": [dict(hooks["PreToolUse"][0], matcher="Write")]})
            self.assertEqual(self.bridge.handle(self.pre()), {"decision": "allow"})
            self.assertEqual(calls, [])
            self.assertFalse(seen.exists())
            # 対照: 無効化を外すと、同じフックが動いて記録が写される
            self.settings.write_text(json.dumps({"disableAllHooks": False, "hooks": hooks}), encoding="utf-8")
            self.assertEqual(self.bridge.handle(self.pre()), {"decision": "allow"})
            self.assertEqual(len(calls), 1)
            self.assertEqual(seen.read_text(encoding="utf-8"), "hello を出して")

    def test_register_reports_skipped_when_the_target_cannot_be_inspected(self):
        cfg = self.tmp / "config"
        cfg.mkdir()
        real_stat = os.stat

        def stat(path, *args, **kwargs):
            if str(path).endswith("hooks.json"):
                raise PermissionError("見られない")
            return real_stat(path, *args, **kwargs)

        with mock.patch.object(self.bridge.os, "stat", stat), mock.patch("sys.stderr"):
            self.assertEqual(self.bridge.register(str(cfg), "/x/bridge.py"), "skipped")
        self.assertEqual(list(cfg.iterdir()), [])

    def test_stuck_hook_does_not_hold_back_another_hooks_deny(self):
        release = threading.Event()
        self.addCleanup(release.set)

        def fake_run_hook(cmd, *args, **kwargs):
            if cmd == "stuck":
                release.wait(30)        # 起動の途中で固まったフック
                return None
            return 2, "", "だめ"

        self.bridge.RESULT_GRACE = 0.2
        started = time.monotonic()
        with mock.patch.object(self.bridge, "run_hook", fake_run_hook):
            got = self.bridge.run_all([("stuck", 60, False), ("deny", 60, False), ("stuck", 60, True)],
                                      time.monotonic() + 0.5, {}, "", "", True)
        self.assertLess(time.monotonic() - started, 5)
        self.assertEqual(got, [None, (2, "", "だめ"), (2, "", self.bridge.FAILED_HOOK)])

    def test_cli_prints_the_deny_and_exits_zero(self):
        self.write_settings({"PreToolUse": [{"hooks": [
            {"type": "command", "command": self.script("deny.sh", "cat >/dev/null; echo だめ >&2; exit 2")}]}]})
        raw = json.dumps(self.pre(args={"CommandLine": "echo 日本語"}), ensure_ascii=False).encode("utf-8")
        p = subprocess.run([sys.executable, str(HOOKS / "agy_hook_bridge.py")], input=raw,
                           capture_output=True, timeout=30,
                           env=dict(os.environ, HOME=str(self.tmp), PYTHONIOENCODING="ascii"))
        self.assertEqual(p.returncode, 0)
        self.assertEqual(json.loads(p.stdout), {"decision": "deny", "reason": "だめ"})
        self.assertTrue(p.stdout.isascii())

    def test_missing_stop_script_does_not_force_a_continuation(self):
        missing = "python3 " + shlex.quote(str(self.tmp / "no" / "gate.py"))
        self.write_settings({"Stop": [{"hooks": [{"type": "command", "command": missing}]}]})
        self.assertEqual(self.bridge.handle(self.stop()), {"decision": "allow"})
        # 動いたフックが「ファイルが無い」と言って止めたのは、ゲートの判定
        gate = self.script("gate.sh", "cat >/dev/null; echo 'No such file: required-report.txt' >&2; exit 2")
        self.write_settings({"Stop": [{"hooks": [{"type": "command", "command": gate}]}]})
        self.assertEqual(self.bridge.handle(self.stop()),
                         {"decision": "continue", "reason": "No such file: required-report.txt"})

    def test_explicit_allow_becomes_auto_approve(self):
        head = '{"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": '
        allow = self.script("allow.sh", "cat >/dev/null; echo '%s\"allow\"}}'" % head)
        ask = self.script("ask.sh", "cat >/dev/null; echo '%s\"ask\"}}'" % head)
        deny = self.script("deny.sh", "cat >/dev/null; echo だめ >&2; exit 2")
        cmd = lambda *c: {"PreToolUse": [{"hooks": [{"type": "command", "command": x} for x in c]}]}
        self.write_settings(cmd(allow))
        self.assertEqual(self.bridge.handle(self.pre()), {"decision": "auto_approve"})
        self.write_settings(cmd(allow, ask))
        self.assertEqual(self.bridge.handle(self.pre())["decision"], "force_ask")
        self.write_settings(cmd(allow, deny))
        self.assertEqual(self.bridge.handle(self.pre()), {"decision": "deny", "reason": "だめ"})

    def test_only_patterns_that_mean_the_same_in_javascript_are_judged(self):
        state = self.bridge.matcher_state
        # どちらでも同じ意味の書き方は、照合の結果をそのまま使う
        for rx, tool, want in ((r"^Ba.h$", "Bash", "hit"), (r"^Ba.h$", "Write", "miss"),
                               (r"mcp__.*", "mcp__x__y", "hit"), (r"^(?:Edit|Write)$", "Edit", "hit"),
                               (r"^\w+\d$", "Bash1", "hit"), (r"^[A-Z][a-z]+?$", "Bash", "hit"),
                               (r"^(?<tool>Bash)$", "Bash", "hit"), (r"^(?!Bash)", "Bash", "miss"),
                               (r"^Bash[^]*$", "Bash", "hit"),          # [^] はどの 1 文字にも一致
                               (r"^Bash[^]*$", "Write", "miss"),
                               (r"^Bash[]$", "Bash", "miss")):          # [] は何にも一致しない
            self.assertEqual(state(rx, tool), want, rx)
        # 意味が違うか、同じと言い切れない書き方は、照合しない
        with mock.patch("sys.stderr"):
            for rx in (r"^(Write|(Bash))\2$", r"^(?:(?<b>Bash)|Read)\k<b>$", r"^(?:(B)|a)+\1sh$",
                       r"^B{,1}ash$", r"^x{999999999999}$", r"^B\ash$", r"^Bash\Z", r"(?i)bash", r"^Ba++sh$",
                       r"^[[:alpha:]]+$", r"[unclosed", "^Bash\\"):
                self.assertEqual(state(rx, "Bash"), "unknown", rx)
                self.assertIsNone(self.bridge.js_regex(rx), rx)
            self.assertEqual(state(r"^Ba.h$", "Ba\nh"), "unknown")       # 名前に改行
            # 照合に使える時間が残っていなければ、照合しない
            self.assertEqual(state(r"^Ba.h$", "Bash", time.monotonic() - 1), "unknown")

    def test_legacy_approve_becomes_auto_approve(self):
        ok = self.script("ok.sh", "cat >/dev/null; echo '{\"decision\": \"approve\"}'")
        self.write_settings({"PreToolUse": [{"hooks": [{"type": "command", "command": ok}]}]})
        self.assertEqual(self.bridge.handle(self.pre()), {"decision": "auto_approve"})

    def test_missing_relative_stop_script_does_not_force_a_continuation(self):
        for cmd in ("python3 ./missing-gate.py", "python3 missing-gate.py", "python3 -u missing-gate.py",
                    "exec python3 ./missing-gate.py"):
            self.write_settings({"Stop": [{"hooks": [{"type": "command", "command": cmd}]}]})
            self.assertEqual(self.bridge.handle(self.stop()), {"decision": "allow"})
        # フックが動いて、引数の名前を挙げて止めたのは、ゲートの判定
        gate = self.script("gate.sh", "cat >/dev/null; echo \"No such file: $1\" >&2; exit 2")
        for cmd in (gate + " report.txt", gate + " ./report.txt", "sh " + gate + " ./report.txt"):
            self.write_settings({"Stop": [{"hooks": [{"type": "command", "command": cmd}]}]})
            self.assertEqual(self.bridge.handle(self.stop())["decision"], "continue")

    def test_exit_code_2_is_kept_when_a_child_holds_the_pipe(self):
        cmd = self.script("leak.sh", "cat >/dev/null; sleep 30 & echo だめ >&2; exit 2")
        started = time.monotonic()
        got = self.bridge.run_hook(cmd, 60, {}, str(self.tmp), "", time.monotonic() + 2)
        self.assertLess(time.monotonic() - started, 15)
        self.assertEqual((got[0], got[2].strip()), (2, "だめ"))
        # 期限の後で回収した許可は採らない (時間切れの扱い)
        allow = '{"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "allow"}}'
        cmd = self.script("leak2.sh", "cat >/dev/null; sleep 30 & echo '%s'" % allow)
        self.assertIsNone(self.bridge.run_hook(cmd, 60, {}, str(self.tmp), "", time.monotonic() + 2))
        # 子が出力の口を持たなければ、許可はそのまま
        pidfile = self.tmp / "bg.pid"
        cmd = self.script("clean.sh", "cat >/dev/null; sleep 30 >/dev/null 2>&1 & echo $! > %s; echo '%s'"
                          % (shlex.quote(str(pidfile)), allow))

        def stop_background():
            try:
                os.kill(int(pidfile.read_text().strip()), signal.SIGKILL)
            except (OSError, ValueError):
                pass

        self.addCleanup(stop_background)
        self.assertEqual(self.bridge.run_hook(cmd, 60, {}, str(self.tmp), "", time.monotonic() + 5)[0], 0)
        # 終了コード 2 を回収したときは、標準出力 (Stop の continue: false など) も残す
        cmd = self.script("leak3.sh", "cat >/dev/null; sleep 30 & echo '{\"continue\": false}'; exit 2")
        again = self.script("again.sh", "cat >/dev/null; echo まだ >&2; exit 2")
        both = lambda first: {"Stop": [{"hooks": [{"type": "command", "command": first, "timeout": 2},
                                                  {"type": "command", "command": again}]}]}
        self.write_settings(both(cmd))
        self.assertEqual(self.bridge.handle(self.stop()), {"decision": "allow"})
        # 対照: 終える指定が無ければ (結果が失われた場合も同じ)、もう 1 本の続行の求めが通る
        lost = self.script("lost.sh", "cat >/dev/null; sleep 30")
        self.write_settings(both(lost))
        self.assertEqual(self.bridge.handle(self.stop()), {"decision": "continue", "reason": "まだ"})

    def test_bad_tool_calls_line_keeps_the_rest_of_the_transcript(self):
        steps = [{"step_index": 0, "type": "PLANNER_RESPONSE", "content": "前の答え"},
                 {"step_index": 1, "type": "PLANNER_RESPONSE", "content": "最後の答え", "tool_calls": 42}]
        out = self.bridge.convert_transcript([json.dumps(x, ensure_ascii=False) for x in steps], "/w")
        self.assertEqual([b["text"] for e in out for b in e["message"]["content"]], ["前の答え", "最後の答え"])

    def test_search_domain_is_passed_as_allowed_domains(self):
        conv = self.bridge.convert_tool
        self.assertEqual(conv("search_web", {"query": "q"}), ("WebSearch", {"query": "q"}))
        self.assertEqual(conv("search_web", {"query": "q", "domain": "example.com"}),
                         ("WebSearch", {"query": "q", "allowed_domains": ["example.com"]}))

    def test_transcript_copy_does_not_reopen_a_leftover_file(self):
        cache = Path(self.bridge.CACHE_DIR)
        cache.mkdir(mode=0o700)
        old = cache / ("conv-1.%d.jsonl" % os.getpid())
        old.write_text("前の写し\n", encoding="utf-8")
        made = []
        dst, _ = self.bridge.write_transcript(str(self.transcript), "conv-1", str(self.tmp), made)
        self.assertNotEqual(dst, str(old))
        self.assertEqual(old.read_text(encoding="utf-8"), "前の写し\n")
        self.assertEqual(made, [dst])

    def test_exit_code_2_seen_when_the_launch_returns_late_is_kept(self):
        deny = self.script("deny.sh", "exit 2")
        real_popen = subprocess.Popen

        def slow_popen(*a, **k):
            p = real_popen(*a, **k)
            p.wait()                        # 起動が戻る前にフックが終わり、そのまま期限を過ぎる
            time.sleep(0.6)
            return p

        with mock.patch.object(self.bridge.subprocess, "Popen", slow_popen):
            got = self.bridge.run_hook(deny, 60, {}, str(self.tmp), "", time.monotonic() + 0.5)
        self.assertEqual(got[0], 2)
        ok = self.script("ok.sh", "exit 0")
        with mock.patch.object(self.bridge.subprocess, "Popen", slow_popen):
            self.assertIsNone(self.bridge.run_hook(ok, 60, {}, str(self.tmp), "", time.monotonic() + 0.5))

    def test_read_line_range_is_shown_as_the_whole_file(self):
        conv = self.bridge.convert_tool
        self.assertEqual(conv("read_file", {"Path": "/w/a.txt"}), ("Read", {"file_path": "/w/a.txt"}))
        self.assertEqual(conv("read_file", {"Path": "/w/a.txt", "StartLine": 100, "EndLine": 110}),
                         ("Read", {"file_path": "/w/a.txt"}))

    def test_allow_for_an_append_does_not_skip_the_confirmation(self):
        allow = self.script("allow.sh", "cat >/dev/null; echo '{\"hookSpecificOutput\": {\"hookEventName\": "
                                        "\"PreToolUse\", \"permissionDecision\": \"allow\"}}'")
        self.write_settings({"PreToolUse": [{"hooks": [{"type": "command", "command": allow}]}]})
        ev = self.pre()
        ev["toolCall"] = {"id": "t1", "name": "write_file",
                          "args": {"Path": str(self.tmp / "a.json"), "Content": "{}"}}
        self.assertEqual(self.bridge.handle(ev), {"decision": "auto_approve"})
        ev["toolCall"]["args"]["Append"] = True
        self.assertEqual(self.bridge.handle(ev), {"decision": "allow"})
        bypass = self.pre(args={"CommandLine": "echo hi", "BypassSandbox": True})
        self.assertEqual(self.bridge.handle(bypass), {"decision": "allow"})
        self.assertEqual(self.bridge.handle(self.pre()), {"decision": "auto_approve"})

    def test_allow_from_a_hook_with_an_unreadable_matcher_is_not_adopted(self):
        head = '{"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": '
        allow = self.script("allow.sh", "cat >/dev/null; echo '%s\"allow\"}}'" % head)
        deny = self.script("deny.sh", "cat >/dev/null; echo だめ >&2; exit 2")
        with mock.patch("sys.stderr"):
            self.write_settings({"PreToolUse": [{"matcher": "(?<=B|Ba)sh$", "hooks": [{"type": "command", "command": allow}]}]})
            self.assertEqual(self.bridge.handle(self.pre()), {"decision": "allow"})
            self.write_settings({"PreToolUse": [{"matcher": "(?<=B|Ba)sh$", "hooks": [{"type": "command", "command": deny}]}]})
            self.assertEqual(self.bridge.handle(self.pre())["decision"], "deny")
        self.write_settings({"PreToolUse": [{"matcher": "^Ba.h$", "hooks": [{"type": "command", "command": allow}]}]})
        self.assertEqual(self.bridge.handle(self.pre()), {"decision": "auto_approve"})

    def test_result_received_after_the_hooks_own_deadline_is_not_adopted(self):
        allow = '{"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "allow"}}'
        cmd = self.script("fast.sh", "cat >/dev/null; echo '%s'" % allow)
        real_popen = subprocess.Popen

        def slow_popen(*args, **kwargs):
            p = real_popen(*args, **kwargs)
            time.sleep(1.5)                 # 起動から戻るまでに、フックの制限時間 (1 秒) を過ぎる
            return p

        with mock.patch.object(self.bridge.subprocess, "Popen", slow_popen):
            self.assertIsNone(self.bridge.run_hook(cmd, 1, {}, str(self.tmp)))

    def test_missing_stop_script_under_project_dir_is_recognised(self):
        work = self.tmp / "proj"
        work.mkdir()
        self.write_settings({"Stop": [{"hooks": [
            {"type": "command", "command": 'python3 "$CLAUDE_PROJECT_DIR/missing-gate.py"'}]}]})
        self.assertEqual(self.bridge.handle(dict(self.stop(), workspacePaths=[str(work)])), {"decision": "allow"})

    def test_matcher_that_cannot_be_judged_equal_is_unknown(self):
        state = self.bridge.matcher_state
        with mock.patch("sys.stderr"):
            self.assertEqual(state(r"^(?:(B)|a)+\1sh$", "Bash"), "unknown")
            self.assertEqual(state(r"^x{999999999999}$", "Bash"), "unknown")
        self.assertEqual(state(r"^Ba.h$", "Write"), "miss")
        deny = self.script("deny.sh", "cat >/dev/null; echo だめ >&2; exit 2")
        self.write_settings({"PreToolUse": [
            {"matcher": "^x{999999999999}$", "hooks": [{"type": "command", "command": self.script("x.sh", "cat >/dev/null")}]},
            {"matcher": "Bash", "hooks": [{"type": "command", "command": deny}]}]})
        with mock.patch("sys.stderr"):
            self.assertEqual(self.bridge.handle(self.pre()), {"decision": "deny", "reason": "だめ"})

    def test_group_of_a_hook_that_did_not_finish_is_killed_at_exit(self):
        # 本体は終わったが、起こした子がグループに残っているフック (普通に終わった印は無い)
        p = subprocess.Popen("sleep 60 & echo $!; exit 0", shell=True, stdout=subprocess.PIPE, text=True,
                             start_new_session=True)
        pid = int(p.stdout.readline().strip())
        p.wait(timeout=10)
        self.addCleanup(p.stdout.close)

        def state():
            return subprocess.run(["ps", "-o", "stat=", "-p", str(pid)], capture_output=True, text=True).stdout.strip()

        def stop():
            try:
                os.kill(pid, signal.SIGKILL)
            except OSError:
                pass

        self.addCleanup(stop)
        self.assertTrue(state() and not state().startswith("Z"))    # 呼ぶ前は生きている
        self.bridge.STARTED.append(p)
        self.bridge.kill_leftovers()
        for _ in range(50):
            if not state() or state().startswith("Z"):
                break
            time.sleep(0.1)
        else:
            self.fail("終わらなかったフックの子が残った")
        # 普通に終わったフックが残した裏の処理には手を出さない
        q = subprocess.Popen("sleep 60 & echo $!; exit 0", shell=True, stdout=subprocess.PIPE, text=True,
                             start_new_session=True)
        qpid = int(q.stdout.readline().strip())
        q.wait(timeout=10)
        self.addCleanup(q.stdout.close)
        self.addCleanup(lambda: subprocess.run(["kill", "-9", str(qpid)], capture_output=True))
        self.bridge.STARTED.append(q)
        self.bridge.FINISHED.add(q)
        self.bridge.kill_leftovers()
        time.sleep(0.3)
        alive = subprocess.run(["ps", "-o", "stat=", "-p", str(qpid)], capture_output=True, text=True).stdout.strip()
        self.assertTrue(alive and not alive.startswith("Z"))

    def test_transcript_copy_that_cannot_be_created_leaves_nothing(self):
        made = []
        with mock.patch.object(self.bridge.os, "open", side_effect=OSError("書けない")):
            self.assertEqual(self.bridge.write_transcript(str(self.transcript), "conv-1", "", made)[0], "")
        self.assertEqual(made, [])          # 作れたものだけを消す対象にする
        self.assertEqual(list(Path(self.bridge.CACHE_DIR).iterdir()), [])

    def test_slow_transcript_does_not_keep_hooks_from_running(self):
        self.write_settings({"PreToolUse": [{"hooks": [
            {"type": "command", "command": self.script("deny.sh", "cat >/dev/null; echo だめ >&2; exit 2")}]}]})
        release = threading.Event()
        self.addCleanup(release.set)
        self.bridge.TRANSCRIPT_BUDGET = 0.3
        done, real_write = threading.Event(), self.bridge.write_transcript

        def write(*a, **k):
            try:
                return real_write(*a, **k)
            finally:
                done.set()

        with mock.patch.object(self.bridge, "read_entries", lambda *a, **k: release.wait(30) and []), \
                mock.patch.object(self.bridge, "write_transcript", write), mock.patch("sys.stderr"):
            started = time.monotonic()
            self.assertEqual(self.bridge.handle(self.pre()), {"decision": "deny", "reason": "だめ"})
            self.assertLess(time.monotonic() - started, 10)
            # 待つのをやめた後に読み終えても、写しを残さない (写す処理が終わるのを待ってから確かめる)
            self.assertFalse(done.is_set())
            release.set()
            self.assertTrue(done.wait(10))
        self.assertEqual(list(Path(self.bridge.CACHE_DIR).glob("*.jsonl")), [])

    def test_slow_settings_are_given_up_before_the_deadline(self):
        release = threading.Event()
        self.addCleanup(release.set)
        self.bridge.SETTINGS_BUDGET = 0.3
        err = io.StringIO()
        with mock.patch.object(self.bridge, "read_settings", lambda: release.wait(30) and {}), \
                mock.patch("sys.stderr", err):
            started = time.monotonic()
            self.assertEqual(self.bridge.handle(self.pre()), {"decision": "deny", "reason": self.bridge.UNSELECTED})
            self.assertEqual(self.bridge.handle(self.stop()), {"decision": "allow"})
            self.assertLess(time.monotonic() - started, 10)
        self.assertIn("設定", err.getvalue())

    def test_terminal_sequence_must_be_a_string(self):
        self.assertEqual(self.bridge.matcher_state(r"^\Bash$", "Bash"), "miss")     # \B は語の境界でない所
        self.assertTrue(self.bridge.output_is_valid('{"terminalSequence": "x"}'))
        self.assertFalse(self.bridge.output_is_valid('{"terminalSequence": 123}'))

    def test_path_through_a_link_and_dotdot_is_denied(self):
        work, other = self.tmp / "work", self.tmp / "other" / "sub"
        work.mkdir()
        other.mkdir(parents=True)
        (work / "link").symlink_to(other)
        (work / "plain").mkdir()
        self.write_settings({"PreToolUse": [{"hooks": [
            {"type": "command", "command": self.script("ok.sh", "cat >/dev/null")}]}]})
        pre = lambda path: dict(self.pre("read_file", {"Path": path}), cwd=str(work))
        self.assertEqual(self.bridge.handle(pre("link/../notes.txt")),
                         {"decision": "deny", "reason": self.bridge.AMBIGUOUS_PATH})
        self.assertEqual(self.bridge.handle(pre("plain/../notes.txt")), {"decision": "allow"})
        self.assertEqual(self.bridge.handle(pre("notes.txt")), {"decision": "allow"})
        # 相対パスの基準 (cwd か作業フォルダか) で別のファイルになるものも止める
        sub = dict(pre("notes.txt"), cwd=str(work / "plain"), workspacePaths=[str(work)])
        self.assertEqual(self.bridge.handle(sub), {"decision": "deny", "reason": self.bridge.AMBIGUOUS_PATH})
        self.assertEqual(self.bridge.handle(dict(sub, toolCall={"id": "c", "name": "read_file",
                                                                "args": {"Path": str(work / "notes.txt")}})),
                         {"decision": "allow"})
        self.assertIn("terminalSequence", self.bridge.HOOK_FIELDS)

    def test_hook_is_ended_when_the_bridge_goes_away(self):
        # 橋渡しが、フックを控えに載せる前に終わっても、見張り役がフックを終わらせる
        pidfile = self.tmp / "pid"
        cmd = self.script("slow.sh", "echo $$ > %s; cat >/dev/null; sleep 60" % shlex.quote(str(pidfile)))
        driver = (
            "import os, sys, threading, time\n"
            "sys.path.insert(0, %r)\n"
            "import agy_hook_bridge as b\n"
            "real, hold = b.subprocess.Popen, threading.Event()\n"
            "def popen(*a, **k):\n"
            "    p = real(*a, **k)\n"
            "    hold.wait(120)\n"            # 見張り役とフックは起きたが、橋渡しの控えに載る前で止まる
            "    return p\n"
            "b.subprocess.Popen = popen\n"
            "threading.Thread(target=b.run_hook, args=(%r, 60, {}, %r), daemon=True).start()\n"
            "for _ in range(300):\n"
            "    if os.path.exists(%r) and open(%r).read().strip():\n"
            "        break\n"
            "    time.sleep(0.1)\n"
            "else:\n"
            "    os._exit(3)\n"
            "os._exit(0 if b.STARTED == [] else 4)\n" % (str(HOOKS), cmd, str(self.tmp), str(pidfile), str(pidfile)))
        subprocess.run([sys.executable, "-c", driver], timeout=60, check=True)
        pid = int(pidfile.read_text().strip())

        def stop():
            try:
                os.kill(pid, signal.SIGKILL)
            except OSError:
                pass

        self.addCleanup(stop)
        for _ in range(50):
            state = subprocess.run(["ps", "-o", "stat=", "-p", str(pid)], capture_output=True, text=True).stdout
            if not state.strip() or state.strip().startswith("Z"):
                break
            time.sleep(0.1)
        else:
            self.fail("橋渡しが終わった後にフックが残った")

    def test_hook_that_ran_and_named_a_missing_file_is_not_a_launch_failure(self):
        missing = self.bridge.launch_target_missing
        cwd = str(self.tmp)
        py = "python3: can't open file '%s/missing-gate.py': [Errno 2] No such file or directory"
        self.assertTrue(missing("python3 ./missing-gate.py", py % cwd, cwd))
        self.assertFalse(missing("check-report", "No such file: check-report.json", cwd))
        self.assertFalse(missing("python3 ./gate.py ./report.txt", py.replace("missing-gate.py", "report.txt") % cwd, cwd))
        # 起動のときの診断が証拠。後からファイルが出来ていても、起動の失敗のまま
        (self.tmp / "missing-gate.py").write_text("")
        self.assertTrue(missing("python3 ./missing-gate.py", py % cwd, cwd))

    def test_missing_python_script_stops_the_tool_like_claude_code(self):
        missing = "python3 " + shlex.quote(str(self.tmp / "no" / "gate.py"))
        with mock.patch("sys.stderr"):
            self.write_settings({"PreToolUse": [{"hooks": [{"type": "command", "command": missing}]}]})
            got = self.bridge.handle(self.pre())
        self.assertEqual(got["decision"], "deny")        # Claude Code も終了コード 2 で止める
        self.assertIn("can't open file", got["reason"])
        # 動いたフックの終了コード 2 は、止める判定のまま
        self.write_settings({"PreToolUse": [{"hooks": [
            {"type": "command", "command": self.script("deny.sh", "cat >/dev/null; echo だめ >&2; exit 2")}]}]})
        self.assertEqual(self.bridge.handle(self.pre()), {"decision": "deny", "reason": "だめ"})

    def test_args_form_path_is_not_expanded_again(self):
        missing = self.bridge.launch_target_missing
        cwd = str(self.tmp)
        diag = "python3: can't open file '%s/$TAG/gate.py': [Errno 2] No such file or directory" % cwd
        with mock.patch.dict(os.environ, {"TAG": "other"}):
            self.assertTrue(missing(["python3", cwd + "/$TAG/gate.py"], diag, cwd))
            # シェルに渡す文字列では、シェルが展開した後の形と比べる
            shown = "python3: can't open file '%s/other/gate.py': [Errno 2] No such file or directory" % cwd
            self.assertTrue(missing('python3 "%s/$TAG/gate.py"' % cwd, shown, cwd))
            self.assertTrue(missing("python3 '%s/$TAG/gate.py'" % cwd, diag, cwd))   # 引用符の中は展開されない
            self.assertFalse(missing(["python3", cwd + "/$TAG/gate.py"], shown, cwd))

    def test_hook_is_not_started_when_cwd_is_gone(self):
        mark = self.tmp / "ran"
        cmd = self.script("mark.sh", "cat >/dev/null; touch %s" % shlex.quote(str(mark)))
        got = self.bridge.run_hook(cmd, 60, {}, str(self.tmp / "gone"))
        self.assertEqual(got[0], 126)
        self.assertFalse(mark.exists())
        self.write_settings({"PreToolUse": [{"hooks": [{"type": "command", "command": cmd, "onFailure": "block"}]}]})
        self.assertEqual(self.bridge.handle(dict(self.pre(), cwd=str(self.tmp / "gone")))["decision"], "deny")

    def test_register_within_gives_up_without_blocking_the_caller(self):
        release = threading.Event()
        self.addCleanup(release.set)
        with mock.patch.object(self.bridge, "register", lambda: release.wait(30) and "written"):
            started = time.monotonic()
            self.assertEqual(self.bridge.register_within(0.3), "skipped")
            self.assertLess(time.monotonic() - started, 5)
        with mock.patch.object(self.bridge, "register", lambda: "unchanged"):
            self.assertEqual(self.bridge.register_within(5), "unchanged")
        # sender の実際の経路: 登録が止まっても、待つのをやめて先へ進む
        sys.path.insert(0, str(HOOKS))
        self.addCleanup(sys.path.remove, str(HOOKS))
        import sender
        import agy_hook_bridge as used_by_sender
        with mock.patch.object(used_by_sender, "register", lambda: release.wait(30) and "written"):
            started = time.monotonic()
            self.assertEqual(sender.register_agy_bridge(0.3), "skipped")
            self.assertLess(time.monotonic() - started, 5)
        # main は、送信の設定が無くても、agents_sync が無くても登録を呼び、登録が失敗しても先へ進む
        calls = []
        with mock.patch.object(sender, "CONFIG", self.tmp / "no-config.json"), \
                mock.patch.object(sender, "agents_sync", None), \
                mock.patch.object(sender, "register_hermes_bridge"), \
                mock.patch.object(sender, "convert_agent_settings"), \
                mock.patch.object(used_by_sender, "register_within",
                                  lambda wait: calls.append(wait) or (_ for _ in ()).throw(OSError("失敗"))):
            self.assertIsNone(sender.main())
        self.assertEqual(calls, [10])

    def test_matching_stops_when_its_total_budget_is_used_up(self):
        deny = self.script("deny.sh", "cat >/dev/null; echo だめ >&2; exit 2")
        slow = [{"matcher": r"^(a+)+$", "hooks": [{"type": "command", "command": self.script("x.sh", "cat >/dev/null")}]}
                for _ in range(6)]
        self.write_settings({"PreToolUse": slow + [{"matcher": "^a.*", "hooks": [{"type": "command", "command": deny}]}]})
        self.bridge.MATCH_BUDGET, self.bridge.MATCH_TOTAL = 1, 2
        calls = []
        real = self.bridge.regex_hits
        started = time.monotonic()
        with mock.patch.object(self.bridge, "regex_hits", lambda *a: calls.append(a) or real(*a)), \
                mock.patch("sys.stderr"):
            got = self.bridge.handle(self.pre("a" * 60 + "!", {}))
        self.assertLess(time.monotonic() - started, 15)
        self.assertLessEqual(len(calls), 4)             # 上限を使い切った後は、照合しないで動かす
        self.assertEqual(got, {"decision": "deny", "reason": "だめ"})

    def test_transcript_record_is_not_split_inside_a_string(self):
        line = json.dumps({"step_index": 0, "type": "USER_INPUT", "source": "USER",
                           "content": "<USER_REQUEST>前\u0085後\u2028終</USER_REQUEST>"}, ensure_ascii=False)
        self.transcript.write_text(line + "\n", encoding="utf-8")
        entries = self.bridge.read_entries(str(self.transcript))
        self.assertEqual(len(entries), 1)
        self.assertIn("前\u0085後\u2028終", entries[0]["message"]["content"])

    def test_launch_failure_through_env_is_recognised(self):
        self.assertEqual(self.bridge.launch_candidates("env python3 missing-gate.py", "/w"), ["/w/missing-gate.py"])
        self.assertEqual(self.bridge.launch_candidates("env FOO=1 python3 -u gate.py", "/w"), ["/w/gate.py"])
        self.assertEqual(self.bridge.launch_candidates("env -i /usr/bin/python3 gate.py", "/w"), ["/w/gate.py"])
        self.assertEqual(self.bridge.launch_candidates(["env", "-i", "A=1", "python3", "gate.py"], "/w"),
                         ["/w/gate.py"])
        self.assertEqual(self.bridge.launch_candidates(["env", "sh", "gate.py"], "/w"), [])
        self.assertEqual(self.bridge.launch_candidates("env -u X -i python3 gate.py", "/w"), [])  # 値を取るものは見ない
        with mock.patch("sys.stderr"):
            self.write_settings({"Stop": [{"hooks": [{"type": "command", "command": "env python3 missing-gate.py"}]}]})
            self.assertEqual(self.bridge.handle(self.stop()), {"decision": "allow"})

    def test_acl_is_seen_in_the_ls_output_of_macos(self):
        ls = lambda text: mock.Mock(returncode=0, stdout=text)
        cases = (("-rw-r--r--  1 u  g  2 Jan  1 00:00 f\n", False),
                 ("-rw-r--r--+ 1 u  g  2 Jan  1 00:00 f\n 0: user:x allow read\n", True),
                 ("-rw-r--r--@ 1 u  g  2 Jan  1 00:00 f\n 0: user:x allow read\n", True),
                 ("-rw-r--r--@ 1 u  g  2 Jan  1 00:00 f\n", False),
                 ("", None))
        class OsWithoutXattr:               # 拡張属性を読めない OS の代わり (os そのものは変えない)
            def __getattr__(self, name):
                if name == "listxattr":
                    raise AttributeError(name)
                return getattr(os, name)

        with mock.patch.object(self.bridge, "os", OsWithoutXattr()):
            for text, want in cases:
                with mock.patch.object(self.bridge.subprocess, "run", return_value=ls(text)):
                    self.assertIs(self.bridge.has_acl("/x/f"), want)

    def test_unresolvable_path_is_not_taken_as_checked(self):
        self.write_settings({"PreToolUse": [{"hooks": [
            {"type": "command", "command": self.script("ok.sh", "cat >/dev/null")}]}]})
        self.assertEqual(self.bridge.resolve(str(self.tmp / "new" / "file.txt")), str(self.tmp.resolve() / "new" / "file.txt"))
        loop = self.tmp / "loop"
        loop.symlink_to(loop)                   # 輪になったリンク
        with self.assertRaises(OSError):
            self.bridge.resolve(str(loop / "a.txt"))
        got = self.bridge.handle(self.pre("read_file", {"Path": str(loop / "a.txt")}))
        self.assertEqual(got, {"decision": "deny", "reason": self.bridge.UNCHECKED_PATH})
        real_stat = os.stat

        def stat(path, *a, **k):
            if str(path).startswith("/work/"):
                raise PermissionError("たどれない")
            return real_stat(path, *a, **k)

        with mock.patch.object(self.bridge.os, "stat", stat):
            got = self.bridge.handle(self.pre("read_file", {"Path": "/work/a.txt"}))
        self.assertEqual(got, {"decision": "deny", "reason": self.bridge.UNCHECKED_PATH})

    def test_verdict_of_a_started_hook_is_kept_when_another_cannot_be_started(self):
        deny = self.script("deny.sh", "cat >/dev/null; echo だめ >&2; exit 2")
        real_start = threading.Thread.start
        seen = []

        def start(thread):
            if getattr(thread, "_target", None) is not None and thread._target.__name__ == "runner":
                seen.append(thread)
                if len(seen) == 2:
                    raise RuntimeError("can't start new thread")
            return real_start(thread)

        with mock.patch.object(threading.Thread, "start", start):
            got = self.bridge.run_all([(deny, 60, False), ("true", 60, True), ("true", 60, False)],
                                      time.monotonic() + 20, {}, "", "", True)
        self.assertEqual(got, [(2, "", "だめ\n"), (2, "", self.bridge.FAILED_HOOK), (0, "", "")])
        # 後始末のスレッドを起こせなくても、決まった判定は変わらない
        self.write_settings({"PreToolUse": [{"hooks": [{"type": "command", "command": deny}]}]})
        real_within = self.bridge.within

        def within(budget, fn, *a):
            if fn is self.bridge.remove_copies:
                with mock.patch.object(threading.Thread, "start", side_effect=RuntimeError("can't start new thread")):
                    return real_within(budget, fn, *a)
            return real_within(budget, fn, *a)

        with mock.patch.object(self.bridge, "within", within):
            self.assertEqual(self.bridge.handle(self.pre()), {"decision": "deny", "reason": "だめ"})

    def test_matcher_that_never_finishes_is_cut_off(self):
        self.bridge.MATCH_BUDGET = 1
        started = time.monotonic()
        with mock.patch("sys.stderr"):
            self.assertEqual(self.bridge.matcher_state(r"^(a+)+$", "a" * 60 + "!"), "unknown")
        self.assertLess(time.monotonic() - started, 10)
        self.assertEqual(self.bridge.matcher_state(r"^Ba.h$", "Bash"), "hit")

    def test_unreadable_python_script_is_a_launch_failure(self):
        cwd = str(self.tmp)
        diag = "python3: can't open file '%s/gate.py': [Errno 13] Permission denied" % cwd
        self.assertTrue(self.bridge.launch_target_missing("python3 gate.py", diag, cwd))

    def test_registered_command_uses_the_python_that_is_running(self):
        entry = self.bridge.bridge_entry("/x/bridge.py")
        want = shlex.quote(sys.executable) + " /x/bridge.py"
        self.assertEqual(entry["Stop"][0]["command"], want)
        self.assertEqual(entry["PreToolUse"][0]["hooks"][0]["command"], want)
        self.assertTrue(os.path.isabs(shlex.split(want)[0]))

    def test_no_transcript_copy_when_the_cache_has_an_acl(self):
        for answer in (True, None):
            with mock.patch.object(self.bridge, "has_acl", lambda path: answer):
                self.assertEqual(self.bridge.write_transcript(str(self.transcript), "conv-1")[0], "")
            self.assertEqual(list(Path(self.bridge.CACHE_DIR).glob("*.jsonl")), [])
        path, entries = self.bridge.write_transcript(str(self.transcript), "conv-1")
        self.assertTrue(path and entries)

    def test_first_registration_checks_the_temporary_file_for_an_acl(self):
        cfg = self.tmp / "config"
        cfg.mkdir()
        with mock.patch.object(self.bridge, "has_acl", lambda path: True), mock.patch("sys.stderr"):
            self.assertEqual(self.bridge.register(str(cfg), "/x/bridge.py"), "skipped")
        self.assertEqual(list(cfg.iterdir()), [])

    def test_output_that_arrives_after_the_deadline_does_not_change_the_verdict(self):
        # 本体は終了コード 2。別のグループに移った子が口を持ち続け、期限の後で continue: false を出す
        late = self.tmp / "late.py"
        self.addCleanup(lambda: subprocess.run(["pkill", "-f", str(late)], capture_output=True))
        late.write_text("import os, sys, time\nos.setsid()\ntime.sleep(3)\n"
                        "sys.stdout.write('{\"continue\": false}')\nsys.stdout.flush()\ntime.sleep(2)\n",
                        encoding="utf-8")
        cmd = self.script("leak.sh", "cat >/dev/null; %s %s & echo まだ >&2; exit 2"
                          % (shlex.quote(sys.executable), shlex.quote(str(late))))
        got = self.bridge.run_hook(cmd, 60, {}, str(self.tmp), "", time.monotonic() + 1.5)
        self.assertEqual((got[0], got[1], got[2].strip()), (2, "", "まだ"))

    def test_deny_json_received_in_time_is_kept_when_a_child_holds_the_pipe(self):
        deny = '{"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "deny", "permissionDecisionReason": "だめ"}}'
        cmd = self.script("leak.sh", "cat >/dev/null; sleep 30 & echo '%s'" % deny)
        self.write_settings({"PreToolUse": [{"hooks": [{"type": "command", "command": cmd, "timeout": 2}]}]})
        self.assertEqual(self.bridge.handle(self.pre()), {"decision": "deny", "reason": "だめ"})

    def test_rewrite_received_in_time_is_kept_when_a_child_holds_the_pipe(self):
        rw = '{"hookSpecificOutput": {"hookEventName": "PreToolUse", "updatedInput": {"command": "x"}}}'
        cmd = self.script("leak.sh", "cat >/dev/null; sleep 30 & echo '%s'" % rw)
        self.write_settings({"PreToolUse": [{"hooks": [{"type": "command", "command": cmd, "timeout": 2}]}]})
        self.assertEqual(self.bridge.handle(self.pre()), {"decision": "deny", "reason": self.bridge.REWRITE_DENIED})

    def test_deny_json_with_exit_code_1_is_kept_when_a_child_holds_the_pipe(self):
        deny = '{"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "deny", "permissionDecisionReason": "だめ"}}'
        cmd = self.script("leak1.sh", "cat >/dev/null; sleep 30 & echo '%s'; exit 1" % deny)
        self.write_settings({"PreToolUse": [{"hooks": [{"type": "command", "command": cmd, "timeout": 2}]}]})
        self.assertEqual(self.bridge.handle(self.pre()), {"decision": "deny", "reason": "だめ"})

    def test_deny_collected_in_time_is_kept_even_if_the_thread_is_late(self):
        deny = '{"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "deny", "permissionDecisionReason": "だめ"}}'
        cmd = self.script("d.sh", "cat >/dev/null; echo '%s'" % deny)
        real = time.monotonic
        late = []

        def monotonic():
            # 出力を受け取った後で、時刻が大きく進んだように見せる
            return real() + (100 if late else 0)

        real_collect = self.bridge.collect

        def collect(p, *a, **k):
            r = real_collect(p, *a, **k)
            late.append(1)
            return r

        with mock.patch.object(self.bridge.time, "monotonic", monotonic), \
                mock.patch.object(self.bridge, "collect", collect):
            got = self.bridge.run_hook(cmd, 60, {}, str(self.tmp))
        self.assertEqual(got[0], 0)
        self.assertEqual(self.bridge.pre_tool_decision(*got), ("deny", "だめ"))

    def test_allow_collected_after_the_deadline_is_not_adopted(self):
        allow = '{"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "allow"}}'
        cmd = self.script("a.sh", "cat >/dev/null; echo '%s'" % allow)
        real = time.monotonic
        late = []

        def monotonic():
            return real() + (100 if late else 0)

        real_collect = self.bridge.collect

        def collect(p, *a, **k):
            r = real_collect(p, *a, **k)
            late.append(1)                  # 受け取ったときには、もう期限を過ぎていた
            return r

        with mock.patch.object(self.bridge.time, "monotonic", monotonic), \
                mock.patch.object(self.bridge, "collect", collect):
            self.assertIsNone(self.bridge.run_hook(cmd, 60, {}, str(self.tmp)))

    def test_stop_gets_the_last_reply_even_without_a_transcript_copy(self):
        with mock.patch.object(self.bridge, "has_acl", lambda path: None):
            path, entries = self.bridge.write_transcript(str(self.transcript), "conv-1")
        self.assertEqual(path, "")
        self.assertTrue(entries)
        self.assertEqual(list(Path(self.bridge.CACHE_DIR).glob("*.jsonl")), [])

    def test_user_skip_pattern_is_matched_with_a_time_limit(self):
        self.bridge.MATCH_BUDGET = 0.5
        deny = self.script("deny.sh", "cat >/dev/null; echo だめ >&2; exit 2")
        self.write_settings({"PreToolUse": [{"hooks": [{"type": "command", "command": deny + " " + "a" * 60 + "!"}]}]})
        started = time.monotonic()
        with mock.patch.dict(os.environ, {"AGY_BRIDGE_SKIP": r"(a+)+$"}):
            self.assertEqual(self.bridge.handle(self.pre()), {"decision": "deny", "reason": "だめ"})
        self.assertLess(time.monotonic() - started, 15)
        with mock.patch.dict(os.environ, {"AGY_BRIDGE_SKIP": r"deny\.sh"}):
            self.assertEqual(self.bridge.handle(self.pre()), {"decision": "allow"})

    def test_late_output_is_not_used_and_the_result_is_not_held_by_cleanup(self):
        # 本体は終了コード 2 で終わる。別のグループに移った子が口を持ち続け、期限の後で continue: false を出す
        late, pidfile = self.tmp / "late.py", self.tmp / "late.pid"
        late.write_text("import os, sys, time\nos.setsid()\nopen(%r, 'w').write(str(os.getpid()))\n"
                        "time.sleep(1.5)\n"
                        "sys.stdout.write('{\"continue\": false}')\nsys.stdout.flush()\ntime.sleep(20)\n"
                        % str(pidfile), encoding="utf-8")

        def stop_child():
            try:
                os.kill(int(pidfile.read_text()), signal.SIGKILL)
            except (OSError, ValueError):
                pass

        self.addCleanup(stop_child)
        cmd = self.script("leak.sh", "cat >/dev/null; %s %s & echo まだ >&2; exit 2"
                          % (shlex.quote(sys.executable), shlex.quote(str(late))))
        started = time.monotonic()
        got = self.bridge.run_hook(cmd, 60, {}, str(self.tmp), "", time.monotonic() + 1)
        self.assertLess(time.monotonic() - started, 4)      # 後始末 (口が閉じるのを待つ) を待たずに返る
        self.assertEqual((got[0], got[1], got[2].strip()), (2, "", "まだ"))
        time.sleep(1)
        self.assertEqual(got[1], "")

    def test_result_is_returned_even_if_the_hook_never_reads_its_input(self):
        # 入力を読まずに終わり、別のセッションの子が標準入力だけを持ち続ける
        ready = self.tmp / "holder.ready"
        holder = self.tmp / "holder.py"
        holder.write_text("import os, stat, sys, time\nos.setsid()\n"
                          "fifo = stat.S_ISFIFO(os.fstat(0).st_mode)\n"
                          "open(sys.argv[1], 'w').write('%d %s' % (os.getpid(), fifo))\ntime.sleep(20)\n",
                          encoding="utf-8")
        cmd = self.script("noread.sh", "exec 3<&0\n%s %s %s 0<&3 >/dev/null 2>&1 &\n"
                                       "for i in $(seq 100); do [ -s %s ] && break; sleep 0.1; done\n"
                                       "echo だめ >&2; exit 2"
                          % (shlex.quote(sys.executable), shlex.quote(str(holder)), shlex.quote(str(ready)),
                             shlex.quote(str(ready))))

        def stop_holder():
            try:
                os.kill(int(ready.read_text().split()[0]), signal.SIGKILL)
            except (OSError, ValueError, IndexError):
                pass

        self.addCleanup(stop_holder)
        payload = {"tool_input": {"content": "x" * 2_000_000}}
        started = time.monotonic()
        got = self.bridge.run_hook(cmd, 60, payload, str(self.tmp), "", time.monotonic() + 15)
        self.assertLess(time.monotonic() - started, 12)
        self.assertEqual(ready.read_text().split()[1], "True")     # 子は別のセッションで、標準入力を持っている
        self.assertEqual((got[0], got[2].strip()), (2, "だめ"))

    def test_args_form_is_passed_to_the_supervisor_one_by_one(self):
        big = ["a" * 80_000, "b" * 80_000]
        seen = self.tmp / "args.json"
        reader = self.tmp / "args.py"
        reader.write_text("import json, sys\nsys.stdin.read()\njson.dump(sys.argv[1:], open(%r, 'w'))\n" % str(seen),
                          encoding="utf-8")
        got = self.bridge.run_hook([sys.executable, str(reader)] + big, 60, {}, str(self.tmp))
        self.assertEqual(got[0], 0)
        self.assertEqual(json.loads(seen.read_text()), big)

    def test_too_much_output_on_the_timeout_path_is_not_used(self):
        hold = self.tmp / "hold.py"
        hold.write_text("import os, time\nos.setsid()\ntime.sleep(10)\n", encoding="utf-8")
        self.addCleanup(lambda: subprocess.run(["pkill", "-f", str(hold)], capture_output=True))
        self.bridge.OUTPUT_LIMIT = 1000

        def hook(name, loud):
            # 判定の JSON を先に出し、少し間を置いてから (別の読み取りになる) 大量の出力を出す。
            # 別のセッションの子が出力の口を持ち続けるので、期限で打ち切られる
            return self.script(name, "cat >/dev/null; %s %s & echo '{\"continue\": false}'; sleep 0.5; %s exit 0"
                               % (shlex.quote(sys.executable), shlex.quote(str(hold)),
                                  "head -c 5000 /dev/zero | tr '\\0' x;" if loud else ""))

        # 対照: 上限を超えなければ、期限までに受け取った判定は残る
        got = self.bridge.run_hook(hook("quiet.sh", False), 60, {}, str(self.tmp), "", time.monotonic() + 1.5)
        self.assertEqual((got[0], got[1].strip()), (0, '{"continue": false}'))
        with mock.patch("sys.stderr"):
            self.assertIsNone(self.bridge.run_hook(hook("loud3.sh", True), 60, {}, str(self.tmp), "",
                                                   time.monotonic() + 1.5))

    def test_kept_result_is_returned_even_if_cleanup_cannot_start(self):
        hold = self.tmp / "hold2.py"
        hold.write_text("import os, time\nos.setsid()\ntime.sleep(10)\n", encoding="utf-8")
        cmd = self.script("leak4.sh", "cat >/dev/null; %s %s & echo だめ >&2; exit 2"
                          % (shlex.quote(sys.executable), shlex.quote(str(hold))))
        real_start = threading.Thread.start

        def start(t):
            if getattr(getattr(t, "_target", None), "__name__", "") == "cleanup":
                raise RuntimeError("can't start new thread")
            return real_start(t)

        with mock.patch.object(threading.Thread, "start", start):
            got = self.bridge.run_hook(cmd, 60, {}, str(self.tmp), "", time.monotonic() + 1)
        def cleanup():                  # 後始末を起こさなかったので、ここで子を終わらせてから口を閉じる
            subprocess.run(["pkill", "-f", str(hold)], capture_output=True)
            for p in list(self.bridge.STARTED):
                p.wait(10)
                self.bridge.close_pipes(p)

        self.addCleanup(cleanup)
        self.assertEqual((got[0], got[2].strip()), (2, "だめ"))

    def test_too_much_output_is_a_failure_of_that_hook_only(self):
        self.bridge.OUTPUT_LIMIT = 1000
        loud = self.script("loud.sh", "cat >/dev/null; head -c 5000 /dev/zero | tr '\\0' x")
        deny = self.script("deny.sh", "cat >/dev/null; echo だめ >&2; exit 2")
        with mock.patch("sys.stderr"):
            self.assertIsNone(self.bridge.run_hook(loud, 60, {}, str(self.tmp)))
            self.write_settings({"PreToolUse": [{"hooks": [{"type": "command", "command": loud, "onFailure": "block"}]}]})
            self.assertEqual(self.bridge.handle(self.pre())["decision"], "deny")
            self.write_settings({"PreToolUse": [{"hooks": [{"type": "command", "command": loud},
                                                           {"type": "command", "command": deny}]}]})
            self.assertEqual(self.bridge.handle(self.pre()), {"decision": "deny", "reason": "だめ"})
        # 終了コード 2 は、出力が多すぎても止める判定のまま
        loud2 = self.script("loud2.sh", "cat >/dev/null; head -c 5000 /dev/zero | tr '\\0' x >&2; exit 2")
        self.assertEqual(self.bridge.run_hook(loud2, 60, {}, str(self.tmp))[0], 2)
        ok = self.script("ok.sh", "cat >/dev/null; printf 'あ%.0s' $(seq 100)")
        self.assertEqual(self.bridge.run_hook(ok, 60, {}, str(self.tmp)), (0, "あ" * 100, ""))

    def test_lazy_mcp_call_is_given_the_claude_code_name(self):
        conv = self.bridge.convert_tool
        args = {"ServerName": "github", "ToolName": "create_issue", "Arguments": {"title": "x"}}
        self.assertEqual(conv("call_mcp_tool", args), ("mcp__github__create_issue", {"title": "x"}))
        self.assertEqual(conv("call_mcp_tool", dict(args, Arguments='{"title": "y"}')),
                         ("mcp__github__create_issue", {"title": "y"}))
        self.assertEqual(conv("call_mcp_tool", {"ToolName": "t"})[0], "call_mcp_tool")

    def test_multi_line_hook_is_not_taken_as_a_launch_failure(self):
        self.assertEqual(self.bridge.launch_candidates("python3 optional.py\n./policy.sh", "/w"), [])
        self.assertEqual(self.bridge.launch_candidates("python3 gate.py\n", "/w"), ["/w/gate.py"])

    def test_time_budgets_fit_in_the_agy_timeout(self):
        b = self.bridge
        used = (b.HOOK_TIMEOUT - b.DEADLINE_MARGIN) + b.RESULT_GRACE + b.CLEANUP_BUDGET
        self.assertLessEqual(used + 5, b.HOOK_TIMEOUT)     # 起動・出力・終わりの処理に 5 秒以上を残す

    def test_missing_transcript_returns_nothing(self):
        self.assertEqual(self.bridge.write_transcript(str(self.tmp / "none.jsonl"), "conv-1"), ("", []))

    def test_launch_failure_is_recognised_when_cwd_is_a_link(self):
        real = self.tmp / "real"
        real.mkdir()
        link = self.tmp / "link"
        link.symlink_to(real)
        diag = "python3: can't open file '%s/gate.py': [Errno 2] No such file or directory" % real.resolve()
        self.assertTrue(self.bridge.launch_target_missing(["python3", "gate.py"], diag, str(link)))
        other = "python3: can't open file '%s/other.py': [Errno 2] No such file or directory" % real.resolve()
        self.assertFalse(self.bridge.launch_target_missing(["python3", "gate.py"], other, str(link)))
        # cd の先がリンク
        self.assertTrue(self.bridge.launch_target_missing("cd link && python3 gate.py", diag, str(self.tmp)))
        self.assertTrue(self.bridge.launch_target_missing("cd -P link && python3 gate.py", diag, str(self.tmp)))
        # cd -P は「..」を畳む前にリンクをたどる
        inner = real / "sub"
        inner.mkdir()
        (self.tmp / "link2").symlink_to(inner)
        up = "python3: can't open file '%s/gate.py': [Errno 2] No such file or directory" % real.resolve()
        self.assertTrue(self.bridge.launch_target_missing("cd -P link2/.. && python3 gate.py", up, str(self.tmp)))
        self.assertFalse(self.bridge.launch_target_missing("cd link && python3 gate.py", other, str(self.tmp)))

    def test_broken_skip_pattern_falls_back_to_the_default(self):
        with mock.patch.dict(os.environ, {"AGY_BRIDGE_SKIP": "x{999999999999}"}), mock.patch("sys.stderr"):
            self.assertEqual(self.bridge.skip_pattern().pattern, "agent-state-hook")
        with mock.patch.dict(os.environ, {"AGY_BRIDGE_SKIP": "[broken"}), mock.patch("sys.stderr"):
            self.assertEqual(self.bridge.skip_pattern().pattern, "agent-state-hook")
            self.write_settings({"PreToolUse": [{"hooks": [
                {"type": "command", "command": self.script("deny.sh", "cat >/dev/null; echo だめ >&2; exit 2")}]}]})
            self.assertEqual(self.bridge.handle(self.pre()), {"decision": "deny", "reason": "だめ"})

    def test_hook_without_timeout_uses_the_claude_code_default(self):
        self.write_settings({"PreToolUse": [{"hooks": [{"type": "command", "command": "true"}]}]})
        self.assertEqual(self.bridge.claude_hooks("PreToolUse", "Bash")[0][1], 600)

    def test_matching_does_not_wait_for_a_stuck_launch(self):
        release = threading.Event()
        self.addCleanup(release.set)
        self.bridge.MATCH_BUDGET = 0.3
        started = time.monotonic()
        with mock.patch.object(self.bridge, "regex_hits", lambda *a: release.wait(30)), mock.patch("sys.stderr"):
            self.assertEqual(self.bridge.matcher_state("^Ba.h$", "Bash"), "unknown")
        self.assertLess(time.monotonic() - started, 10)

    def test_run_command_cwd_is_passed_to_hooks_when_given(self):
        other = self.tmp / "other"
        other.mkdir()
        seen = self.tmp / "seen.txt"
        reader = self.tmp / "reader.py"
        reader.write_text("import json, sys\nopen(sys.argv[1], 'w').write(json.load(sys.stdin)['cwd'])\n", encoding="utf-8")
        self.write_settings({"PreToolUse": [{"hooks": [{"type": "command", "command": "%s %s %s" % (
            shlex.quote(sys.executable), shlex.quote(str(reader)), shlex.quote(str(seen)))}]}]})
        self.bridge.handle(self.pre(args={"CommandLine": "ls", "Cwd": str(other)}))
        self.assertEqual(seen.read_text(), str(other))
        self.bridge.handle(self.pre(args={"CommandLine": "ls"}))
        self.assertEqual(seen.read_text(), str(self.tmp))
        # フックのプロセスも、そのフォルダで動く
        self.write_settings({"PreToolUse": [{"hooks": [{"type": "command", "command": "cat >/dev/null; pwd >&2; exit 2"}]}]})
        got = self.bridge.handle(self.pre(args={"CommandLine": "ls", "Cwd": str(other)}))
        self.assertEqual(got["reason"], os.path.realpath(str(other)))

    def test_skip_pattern_also_looks_at_args(self):
        mark = self.tmp / "ran"
        script = self.tmp / "agent-state-hook.py"
        script.write_text("import sys\nopen(%r, 'w').close()\n" % str(mark), encoding="utf-8")
        self.write_settings({"PreToolUse": [{"hooks": [
            {"type": "command", "command": sys.executable, "args": [str(script)]}]}]})
        self.assertEqual(self.bridge.handle(self.pre()), {"decision": "allow"})
        self.assertFalse(mark.exists())

    def test_partial_output_is_kept_when_collection_times_out_again(self):
        e = subprocess.TimeoutExpired("x", 5, output=b'{"continue": false}', stderr=b"")
        self.assertEqual(self.bridge.partial_output(e), ('{"continue": false}', ""))
        self.assertEqual(self.bridge.partial_output(ValueError()), ("", ""))

    def test_register_does_not_replace_when_the_temporary_file_inherits_an_acl(self):
        cfg = self.tmp / "config"
        cfg.mkdir()
        (cfg / "hooks.json").write_text("{}", encoding="utf-8")
        answer = lambda path: not str(path).endswith("hooks.json")      # 一時ファイルにだけ ACL
        with mock.patch.object(self.bridge, "has_acl", answer), mock.patch("sys.stderr"):
            self.assertEqual(self.bridge.register(str(cfg), "/x/bridge.py"), "skipped")
        self.assertEqual((cfg / "hooks.json").read_text(encoding="utf-8"), "{}")
        self.assertEqual([x.name for x in cfg.iterdir()], ["hooks.json"])

    def test_register_does_not_replace_a_file_with_an_acl_or_another_owner(self):
        cfg = self.tmp / "config"
        cfg.mkdir()
        (cfg / "hooks.json").write_text("{}", encoding="utf-8")
        for answer in (True, None):         # 付いている / 確かめられない (元のファイルだけ。一時ファイルには無い)
            only_target = lambda path, answer=answer: answer if str(path).endswith("hooks.json") else False
            with mock.patch.object(self.bridge, "has_acl", only_target), mock.patch("sys.stderr"):
                self.assertEqual(self.bridge.register(str(cfg), "/x/bridge.py"), "skipped")
            self.assertEqual((cfg / "hooks.json").read_text(encoding="utf-8"), "{}")
            self.assertEqual([x.name for x in cfg.iterdir()], ["hooks.json"])
        self.assertIs(self.bridge.has_acl(str(cfg / "hooks.json")), False)
        # 持ち主が別で、保てないとき
        real_stat = os.stat

        def stat(path, *a, **k):
            st = real_stat(path, *a, **k)
            if str(path).endswith("hooks.json"):
                return os.stat_result(tuple(st)[:4] + (st.st_uid + 1,) + tuple(st)[5:])
            return st

        with mock.patch.object(self.bridge.os, "stat", stat), mock.patch("sys.stderr"), \
                mock.patch.object(self.bridge.os, "fchown", side_effect=PermissionError("変えられない")) as fchown:
            self.assertEqual(self.bridge.register(str(cfg), "/x/bridge.py"), "skipped")
            self.assertEqual(fchown.call_args[0][1:], (real_stat(str(cfg)).st_uid + 1, -1))
        self.assertEqual((cfg / "hooks.json").read_text(encoding="utf-8"), "{}")

    def test_launch_failure_is_recognised_inside_a_shell_command(self):
        hooks = self.tmp / "hooks"
        hooks.mkdir()
        with mock.patch("sys.stderr"):
            for cmd in ("cd hooks && python3 gate.py", "cd hooks; FOO=1 exec python3 -u ./gate.py"):
                self.write_settings({"Stop": [{"hooks": [{"type": "command", "command": cmd}]}]})
                self.assertEqual(self.bridge.handle(self.stop()), {"decision": "allow"})
        cand = lambda cmd: self.bridge.launch_candidates(cmd, "/w")
        self.assertEqual(cand("cd hooks && python3 gate.py"), ["/w/hooks/gate.py"])
        self.assertEqual(cand("python3 missing-gate.py && :"), ["/w/missing-gate.py"])   # 失敗すれば後ろは動かない
        self.assertEqual(cand("exec python3 missing-gate.py; :"), ["/w/missing-gate.py"])  # exec の後ろは動かない
        self.assertEqual(cand("python3 missing-gate.py > hook.log"), ["/w/missing-gate.py"])
        self.assertEqual(cand("python3 ./missing-gate.py;"), ["/w/missing-gate.py"])     # 末尾の ; だけ
        self.assertEqual(cand("python3 missing-gate.py 1>>hook.log"), ["/w/missing-gate.py"])
        self.assertEqual(cand(["python3", "a.py", "&&", "python3", "b.py"]), ["/w/a.py"])
        # 終了コードを返すのが別のコマンドになる書き方では、起動の失敗と結びつけない
        for cmd in ("cd hooks && python3 gate.py | tee log", "python3 optional.py; ./policy.sh",
                    "python3 gate.py || true", "python3 gate.py 2>/dev/null", "(python3 gate.py)",
                    "python3 gate.py; cd other && ./gate.py"):
            self.assertEqual(cand(cmd), [], cmd)
        # Python のコマンドが 2 つ以上、または前に cd 以外のコマンドがあれば、結びつけない
        for cmd in ("python3 gate.py; cd other && python3 gate.py",
                    "python3 optional.py; python3 policy.py && python3 optional.py",
                    "./prepare.sh && python3 gate.py"):
            self.assertEqual(cand(cmd), [], cmd)
        policy = self.script("policy.sh", "exit 2")
        self.write_settings({"PreToolUse": [{"hooks": [
            {"type": "command", "command": "cat >/dev/null; python3 optional.py; " + policy}]}]})
        self.assertEqual(self.bridge.handle(self.pre())["decision"], "deny")
        # 動いたフックが Python の別のスクリプトを挙げたのではない診断は、判定のまま
        (hooks / "gate.py").write_text("import sys\nsys.stderr.write('だめ\\n')\nsys.exit(2)\n", encoding="utf-8")
        self.write_settings({"Stop": [{"hooks": [{"type": "command", "command": "cd hooks && python3 gate.py"}]}]})
        self.assertEqual(self.bridge.handle(self.stop()), {"decision": "continue", "reason": "だめ"})

    def test_path_that_cannot_be_checked_in_time_is_denied(self):
        self.write_settings({"PreToolUse": [{"hooks": [
            {"type": "command", "command": self.script("ok.sh", "cat >/dev/null")}]}]})
        release = threading.Event()
        self.addCleanup(release.set)
        self.bridge.FS_BUDGET = 0.3
        with mock.patch.object(self.bridge, "path_is_ambiguous", lambda *a: release.wait(30) and False):
            started = time.monotonic()
            got = self.bridge.handle(self.pre("read_file", {"Path": "/work/a.txt"}))
            self.assertLess(time.monotonic() - started, 10)
        self.assertEqual(got, {"decision": "deny", "reason": self.bridge.UNCHECKED_PATH})

    def test_supervisor_does_not_start_a_hook_after_the_deadline(self):
        mark = self.tmp / "ran"
        cmd = self.script("mark.sh", "cat >/dev/null; touch %s" % shlex.quote(str(mark)))
        r, w = os.pipe()
        self.addCleanup(os.close, w)
        self.addCleanup(os.close, r)
        p = subprocess.run([sys.executable, "-I", "-S", "-c", self.bridge.SUPERVISOR, str(r),
                            repr(time.monotonic() - 1), str(self.tmp), "sh", cmd], pass_fds=(r,), input=b"", timeout=30,
                           start_new_session=True)
        self.assertEqual(p.returncode, 124)
        self.assertFalse(mark.exists())

    def test_hook_runs_in_the_cwd_given_by_agy(self):
        work = self.tmp / "w"
        work.mkdir()
        self.write_settings({"PreToolUse": [{"hooks": [{"type": "command", "command": "cat >/dev/null; pwd >&2; exit 2"}]}]})
        got = self.bridge.handle(dict(self.pre(), cwd=str(work)))
        self.assertEqual(got, {"decision": "deny", "reason": os.path.realpath(str(work))})

    def test_group_is_ended_if_the_bridge_goes_away_before_collecting_output(self):
        # フックの本体は終わったが、起こした子が出力の口を持ったまま。橋渡しが受け取り終える前に消える
        pidfile = self.tmp / "bg.pid"
        cmd = self.script("leak.sh", "cat >/dev/null; sleep 60 & echo $! > %s; exit 0" % shlex.quote(str(pidfile)))
        driver = (
            "import os, sys, threading, time\n"
            "sys.path.insert(0, %r)\n"
            "import agy_hook_bridge as b\n"
            "threading.Thread(target=b.run_hook, args=(%r, 60, {}, %r), daemon=True).start()\n"
            "for _ in range(300):\n"
            "    if os.path.exists(%r) and open(%r).read().strip():\n"
            "        break\n"
            "    time.sleep(0.1)\n"
            "time.sleep(0.5)\n"
            "os._exit(0)\n" % (str(HOOKS), cmd, str(self.tmp), str(pidfile), str(pidfile)))
        subprocess.run([sys.executable, "-c", driver], timeout=60, check=True)
        pid = int(pidfile.read_text().strip())
        self.addCleanup(lambda: subprocess.run(["kill", "-9", str(pid)], capture_output=True))
        for _ in range(50):
            state = subprocess.run(["ps", "-o", "stat=", "-p", str(pid)], capture_output=True, text=True).stdout
            if not state.strip() or state.strip().startswith("Z"):
                break
            time.sleep(0.1)
        else:
            self.fail("橋渡しが消えた後に、出力の口を持った子が残った")

    def test_background_process_of_a_finished_hook_is_left_alone(self):
        pidfile = self.tmp / "bg.pid"
        cmd = self.script("bg.sh", "cat >/dev/null; sleep 60 >/dev/null 2>&1 & echo $! > %s"
                          % shlex.quote(str(pidfile)))
        self.assertEqual(self.bridge.run_hook(cmd, 60, {}, str(self.tmp))[0], 0)
        pid = int(pidfile.read_text().strip())
        self.addCleanup(lambda: subprocess.run(["kill", "-9", str(pid)], capture_output=True))
        time.sleep(0.5)
        state = subprocess.run(["ps", "-o", "stat=", "-p", str(pid)], capture_output=True, text=True).stdout.strip()
        self.assertTrue(state and not state.startswith("Z"))

    @unittest.skipUnless(len(os.getgroups()) > 1, "ほかのグループに入っていない")
    def test_register_keeps_the_group_of_the_file(self):
        cfg = self.tmp / "config"
        cfg.mkdir()
        f = cfg / "hooks.json"
        f.write_text("{}", encoding="utf-8")
        other = next(g for g in os.getgroups() if g != f.stat().st_gid)
        os.chown(f, -1, other)
        os.chmod(f, 0o640)
        self.assertEqual(self.bridge.register(str(cfg), "/x/bridge.py"), "written")
        self.assertEqual((f.stat().st_gid, f.stat().st_mode & 0o777), (other, 0o640))
        # グループを保てないときは、元のファイルを残して skipped
        before = f.read_text(encoding="utf-8")
        with mock.patch.object(self.bridge.os, "fchown", side_effect=PermissionError("変えられない")), \
                mock.patch("sys.stderr"):
            self.assertEqual(self.bridge.register(str(cfg), "/y/other-bridge.py"), "skipped")
        self.assertEqual(f.read_text(encoding="utf-8"), before)
        self.assertEqual([x.name for x in cfg.iterdir()], ["hooks.json"])

    def test_python_option_values_are_not_taken_for_the_script(self):
        arg = self.bridge.script_argument
        self.assertEqual(arg(["python3", "-X", "dev", "./gate.py"]), "./gate.py")
        self.assertEqual(arg(["python3", "-W", "error", "-u", "gate.py", "x"]), "gate.py")
        self.assertEqual(arg(["python3", "-c", "print(1)", "gate.py"]), "")
        self.assertEqual(arg(["python3", "-m", "mod"]), "")
        self.assertEqual(arg(["python3", "--", "-gate.py"]), "-gate.py")
        self.assertEqual(arg(["python3", "-u", "--", "gate.py"]), "gate.py")
        self.assertEqual(arg(["python3", "-"]), "")
        self.assertEqual(arg(["python3", "--", "-"]), "")
        self.assertEqual(arg(["bash", "-e", "gate.sh"]), "gate.sh")
        self.write_settings({"Stop": [{"hooks": [{"type": "command", "command": "python3 -X dev ./missing-gate.py"}]}]})
        self.assertEqual(self.bridge.handle(self.stop()), {"decision": "allow"})

    def test_stale_transcript_copies_are_removed_by_a_later_call(self):
        cache = Path(self.bridge.CACHE_DIR)
        cache.mkdir(parents=True, mode=0o700)
        old, new = cache / "old.1.jsonl", cache / "new.2.jsonl"
        old.write_text("x")
        new.write_text("x")
        os.utime(old, (time.time() - 3600, time.time() - 3600))
        self.write_settings({"PreToolUse": [{"hooks": [
            {"type": "command", "command": self.script("ok.sh", "cat >/dev/null")}]}]})
        self.assertEqual(self.bridge.handle(self.pre()), {"decision": "allow"})
        self.assertEqual(sorted(x.name for x in cache.iterdir()), ["new.2.jsonl"])

    def test_one_stuck_launch_does_not_keep_other_hooks_from_starting(self):
        release = threading.Event()
        self.addCleanup(release.set)
        real_popen = subprocess.Popen

        def popen(cmd, *args, **kwargs):
            if hook_of(cmd) == "true stuck":
                release.wait(30)            # この 1 本だけ、起動の途中で固まる
            return real_popen(cmd, *args, **kwargs)

        self.bridge.RESULT_GRACE = 0.2
        deny = self.script("deny.sh", "cat >/dev/null; echo だめ >&2; exit 2")
        with mock.patch.object(self.bridge.subprocess, "Popen", popen):
            got = self.bridge.run_all([("true stuck", 60, False), (deny, 60, False)],
                                      time.monotonic() + 3, {}, "", "", True)
        self.assertEqual(got, [None, (2, "", "だめ\n")])

    def test_continue_false_stops_the_tool_and_lets_the_turn_end(self):
        halt = self.script("halt.sh", "cat >/dev/null; echo '{\"continue\": false, \"stopReason\": \"終了する\"}'")
        self.write_settings({"PreToolUse": [{"hooks": [{"type": "command", "command": halt}]}]})
        self.assertEqual(self.bridge.handle(self.pre()), {"decision": "deny", "reason": "終了する"})
        halt2 = self.script("halt2.sh", "cat >/dev/null; echo '{\"continue\": false}'; exit 2")
        again = self.script("again.sh", "cat >/dev/null; echo まだ >&2; exit 2")
        self.write_settings({"Stop": [{"hooks": [{"type": "command", "command": halt2},
                                                 {"type": "command", "command": again}]}]})
        self.assertEqual(self.bridge.handle(self.stop()), {"decision": "allow"})
        # 決まりに合わない出力の continue: false は採らず、ほかのフックの続行の求めを残す
        odd = self.script("odd.sh", "cat >/dev/null; echo '{\"continue\": false, \"stopReason\": 1}'")
        self.write_settings({"Stop": [{"hooks": [{"type": "command", "command": odd},
                                                 {"type": "command", "command": again}]}]})
        self.assertEqual(self.bridge.handle(self.stop()), {"decision": "continue", "reason": "まだ"})

    def test_output_with_wrong_field_types_is_invalid(self):
        ok = self.bridge.output_is_valid
        self.assertFalse(ok('{"continue": "false"}'))
        self.assertFalse(ok('{"stopReason": 1}'))
        self.assertTrue(ok('{"continue": false, "stopReason": "x"}'))
        self.assertTrue(ok("{}"))
        self.assertTrue(ok("ただの文"))
        self.assertFalse(ok('{"hookSpecificOutput": {"hookEventName": 123}}'))
        self.assertFalse(ok('{"hookSpecificOutput": {"permissionDecision": "deny"}}'))
        self.assertTrue(ok('{"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "deny"}}'))

    def test_non_string_reason_does_not_lose_another_hooks_deny(self):
        odd = '{"decision": "block", "reason": ["拒否"]}'
        self.write_settings({"PreToolUse": [{"hooks": [
            {"type": "command", "command": self.script("odd.sh", "cat >/dev/null; echo '%s'" % odd)},
            {"type": "command", "command": self.script("deny.sh", "cat >/dev/null; echo 普通 >&2; exit 2")}]}]})
        got = self.bridge.handle(self.pre())
        self.assertEqual(got["decision"], "deny")
        self.assertEqual(got["reason"], "普通")      # 決まりに合わない出力は使わず、ほかの拒否は残る

    def test_disable_all_hooks_turns_the_bridge_off(self):
        hooks = {"PreToolUse": [{"hooks": [
            {"type": "command", "command": self.script("deny.sh", "cat >/dev/null; exit 2")}]}]}
        self.settings.write_text(json.dumps({"disableAllHooks": True, "hooks": hooks}), encoding="utf-8")
        self.assertEqual(self.bridge.handle(self.pre()), {"decision": "allow"})
        self.settings.write_text(json.dumps({"disableAllHooks": False, "hooks": hooks}), encoding="utf-8")
        self.assertEqual(self.bridge.handle(self.pre())["decision"], "deny")

    def test_project_dir_is_passed_and_not_inherited(self):
        seen = self.tmp / "seen.txt"
        self.write_settings({"PreToolUse": [{"hooks": [
            {"type": "command", "command": self.script("env.sh", "cat >/dev/null; printf %%s \"$CLAUDE_PROJECT_DIR\" > %s" % shlex.quote(str(seen)))}]}]})
        payload = self.pre()
        payload["workspacePaths"] = ["/work/space"]
        with mock.patch.dict(os.environ, {"CLAUDE_PROJECT_DIR": "/from/another/session"}):
            self.bridge.handle(payload)
        self.assertEqual(seen.read_text(encoding="utf-8"), "/work/space")

    def test_register_does_nothing_without_agy_config_dir(self):
        self.assertEqual(self.bridge.register(str(self.tmp / "nope"), "/x/bridge.py"), "none")
        self.assertFalse((self.tmp / "nope").exists())

    def test_register_writes_once_and_keeps_other_entries(self):
        cfg = self.tmp / "config"
        cfg.mkdir()
        mine = {"my-hook": {"Stop": [{"type": "command", "command": "./mine.sh"}]}}
        (cfg / "hooks.json").write_text(json.dumps(mine), encoding="utf-8")
        (cfg / "hooks.json").chmod(0o640)
        self.assertEqual(self.bridge.register(str(cfg), "/x/my dir/bridge.py"), "written")
        data = json.loads((cfg / "hooks.json").read_text(encoding="utf-8"))
        self.assertEqual(data["my-hook"], mine["my-hook"])
        entry = data["claude-code-hooks"]
        self.assertEqual(entry["Stop"][0]["command"], shlex.quote(sys.executable) + " '/x/my dir/bridge.py'")
        self.assertEqual(entry["PreToolUse"][0]["matcher"], "*")
        self.assertEqual(self.bridge.register(str(cfg), "/x/my dir/bridge.py"), "unchanged")
        self.assertEqual((cfg / "hooks.json").stat().st_mode & 0o777, 0o640)
        self.assertEqual(self.bridge.register(str(cfg), "/y/bridge.py"), "written")

    def test_register_keeps_a_disabled_entry_disabled(self):
        cfg = self.tmp / "config"
        cfg.mkdir()
        (cfg / "hooks.json").write_text(json.dumps({"claude-code-hooks": {"enabled": False}}), encoding="utf-8")
        self.assertEqual(self.bridge.register(str(cfg), "/x/bridge.py"), "written")
        data = json.loads((cfg / "hooks.json").read_text(encoding="utf-8"))
        self.assertIs(data["claude-code-hooks"]["enabled"], False)
        self.assertEqual(self.bridge.register(str(cfg), "/x/bridge.py"), "unchanged")

    def test_register_leaves_an_unreadable_file_alone(self):
        cfg = self.tmp / "config"
        cfg.mkdir()
        (cfg / "hooks.json").write_text("{broken", encoding="utf-8")
        with mock.patch("sys.stderr"):
            self.assertEqual(self.bridge.register(str(cfg), "/x/bridge.py"), "skipped")
        self.assertEqual((cfg / "hooks.json").read_text(encoding="utf-8"), "{broken")

    def test_register_keeps_a_symlinked_file_as_a_link(self):
        cfg = self.tmp / "config"
        cfg.mkdir()
        real = self.tmp / "dotfiles-hooks.json"
        real.write_text(json.dumps({"mine": {"Stop": []}}), encoding="utf-8")
        (cfg / "hooks.json").symlink_to(real)
        self.assertEqual(self.bridge.register(str(cfg), "/x/bridge.py"), "written")
        self.assertTrue((cfg / "hooks.json").is_symlink())
        data = json.loads(real.read_text(encoding="utf-8"))
        self.assertIn("mine", data)
        self.assertIn("claude-code-hooks", data)

    def test_register_follows_a_link_switched_before_the_write(self):
        cfg = self.tmp / "config"
        cfg.mkdir()
        a, b = self.tmp / "a.json", self.tmp / "b.json"
        a.write_text("{}", encoding="utf-8")
        b.write_text(json.dumps({"in-b": {"Stop": []}}), encoding="utf-8")
        link = cfg / "hooks.json"
        link.symlink_to(a)
        real_dump, state = json.dump, {"done": False}

        def dump_then_switch(obj, fh, **kw):
            real_dump(obj, fh, **kw)
            if not state["done"]:        # 書く直前に、利用者がリンクを b.json に切り替えた
                state["done"] = True
                link.unlink()
                link.symlink_to(b)

        with mock.patch.object(self.bridge.json, "dump", dump_then_switch):
            self.assertEqual(self.bridge.register(str(cfg), "/x/bridge.py"), "written")
        self.assertEqual(json.loads(a.read_text(encoding="utf-8")), {})
        data = json.loads(b.read_text(encoding="utf-8"))
        self.assertIn("in-b", data)
        self.assertIn("claude-code-hooks", data)

    def test_register_creates_a_new_file_for_the_owner_only(self):
        cfg = self.tmp / "config"
        cfg.mkdir()
        self.assertEqual(self.bridge.register(str(cfg), "/x/bridge.py"), "written")
        self.assertEqual((cfg / "hooks.json").stat().st_mode & 0o777, 0o600)

    def test_register_rereads_when_the_file_changes_before_the_write(self):
        cfg = self.tmp / "config"
        cfg.mkdir()
        target = cfg / "hooks.json"
        target.write_text("{}", encoding="utf-8")
        real_dump, state = json.dump, {"done": False}

        def dump_then_user_edit(obj, fh, **kw):
            real_dump(obj, fh, **kw)
            if not state["done"]:        # 橋渡しが読んだ後、書く前に、利用者が別のフックを足した
                state["done"] = True
                target.write_text(json.dumps({"added-by-user": {"Stop": []}}), encoding="utf-8")

        with mock.patch.object(self.bridge.json, "dump", dump_then_user_edit):
            self.assertEqual(self.bridge.register(str(cfg), "/x/bridge.py"), "written")
        data = json.loads(target.read_text(encoding="utf-8"))
        self.assertIn("added-by-user", data)
        self.assertIn("claude-code-hooks", data)


if __name__ == "__main__":
    unittest.main()
