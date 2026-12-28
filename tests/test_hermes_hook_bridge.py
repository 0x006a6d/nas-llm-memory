"""Hermes のフックの橋渡し(hermes_hook_bridge)の検査(Hermes 本体は不要)。

一時フォルダに設定・フック・Hermes の会話 DB を置き、Hermes の形の入力を渡して返り値を見る。
実行: python3 -m unittest discover tests
"""
import io
import json
import os
import shlex
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
import traceback
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
BRIDGE = ROOT / "terminal" / "hooks" / "hermes_hook_bridge.py"
sys.path.insert(0, str(BRIDGE.parent))
import hermes_hook_bridge as bridge  # noqa: E402

SCHEMA = """CREATE TABLE messages (id INTEGER PRIMARY KEY AUTOINCREMENT, session_id TEXT, role TEXT, content TEXT,
 tool_call_id TEXT, tool_calls TEXT, timestamp REAL, display_kind TEXT, active INTEGER DEFAULT 1,
 compacted INTEGER DEFAULT 0, observed INTEGER DEFAULT 0, _compressed_summary INTEGER DEFAULT 0)"""


class HermesHookBridgeTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.home = self.tmp / "hermes"
        self.home.mkdir()
        self.settings = self.tmp / "claude.json"
        self.seen = self.tmp / "seen.json"
        con = sqlite3.connect(self.home / "state.db")
        con.execute(SCHEMA)
        call = [{"id": "c1", "type": "function",
                 "function": {"name": "terminal", "arguments": json.dumps({"command": ": '宣言'"})}}]
        con.execute("CREATE TABLE sessions (id TEXT, cwd TEXT, source TEXT)")
        con.execute("INSERT INTO sessions VALUES ('s1', ?, 'cli')", (str(self.tmp),))
        rows = [("s1", "user", "すすめて", None, None, None, 1),
                ("s1", "assistant", "はい", None, json.dumps(call), None, 1),
                ("s1", "tool", '{"output": "結果"}', "c1", None, None, 1),
                ("s1", "user", "差し込み", None, None, "hidden", 1),
                ("s1", "user", "取り消した発言", None, None, None, 0),
                ("other", "user", "別の会話", None, None, None, 1)]
        con.executemany("INSERT INTO messages (session_id, role, content, tool_call_id, tool_calls, display_kind,"
                        " active, timestamp) VALUES (?,?,?,?,?,?,?,1.0)", rows)
        con.commit()
        con.close()

    def hook(self, body, event="PreToolUse", matcher=None):
        """入力と会話の記録を写してから body を実行するフックを登録する。"""
        script = self.tmp / "hook.py"
        script.write_text(
            "import json, sys\nd = json.load(sys.stdin)\n"
            "try:\n    d['lines'] = [json.loads(l) for l in open(d['transcript_path'], encoding='utf-8')]\n"
            "except OSError:\n    d['lines'] = None\n"
            "open(%r, 'a').write(json.dumps(d) + '\\n')\n%s\n" % (str(self.seen), body), encoding="utf-8")
        group = {"hooks": [{"type": "command", "command": shlex.join([sys.executable, str(script)])}]}
        if matcher:
            group["matcher"] = matcher
        self.settings.write_text(json.dumps({"hooks": {event: [group]}}), encoding="utf-8")

    def run_bridge(self, event, tool=None, args=None, **extra):
        env = dict(os.environ, HERMES_HOME=str(self.home), AGY_BRIDGE_SETTINGS=str(self.settings),
                   HOME=str(self.tmp), TERMINAL_CWD="/")
        p = subprocess.run([sys.executable, str(BRIDGE)], capture_output=True, text=True, env=env, timeout=60,
                           input=json.dumps({"hook_event_name": event, "tool_name": tool, "tool_input": args,
                                             "session_id": "s1", "cwd": "/", "extra": extra}))
        self.assertEqual(p.returncode, 0, p.stderr)
        return json.loads(p.stdout)

    def calls(self):
        return [json.loads(l) for l in self.seen.read_text().splitlines()] if self.seen.exists() else []

    def test_exit_code_2_blocks_with_reason(self):
        self.hook("sys.stderr.write('だめ')\nsys.exit(2)", matcher="Bash")
        self.assertEqual(self.run_bridge("pre_tool_call", "terminal", {"command": "ls"}),
                         {"action": "block", "message": "だめ"})
        self.assertEqual(self.calls()[0]["tool_input"], {"command": "ls"})

    def test_failed_selection_stops_the_tool_only(self):
        """動かすフックを選ぶ処理が失敗したら、道具の前だけ止める。発言と会話の終わりは止めない。"""
        def call(event):
            return bridge.handle({"hook_event_name": event, "tool_name": "terminal", "tool_input": {"command": "ls"},
                                  "session_id": "s1", "cwd": "/", "extra": {}})
        blocked = {"action": "block", "message": bridge.base.UNSELECTED}
        hooks = [("exit 0", 5, False, True, {})]
        env = {"HERMES_HOME": str(self.home), "AGY_BRIDGE_SETTINGS": str(self.settings), "HOME": str(self.tmp)}
        with mock.patch.dict(os.environ, env), mock.patch("sys.stderr"):
            with mock.patch.object(bridge.base, "claude_hooks", side_effect=TypeError):
                self.assertEqual([call(e) for e in ("pre_tool_call", "pre_llm_call", "pre_verify")], [blocked, {}, {}])
            # 会話を始めた場所で選び直すときの失敗と、選ぶ処理のスレッドを起こせないとき
            with mock.patch.object(bridge.base, "claude_hooks", side_effect=[{"Bash": hooks}, TypeError]) as again:
                self.assertEqual(call("pre_tool_call"), blocked)
                self.assertEqual(again.call_count, 2)
            with mock.patch.object(bridge.base, "within", return_value=("error", None)):
                self.assertEqual([call(e) for e in ("pre_tool_call", "pre_verify")], [blocked, {}])
            # 選び終えた後の失敗は、選べなかったことにしない
            with mock.patch.object(bridge.base, "claude_hooks", return_value=hooks), \
                    mock.patch.object(bridge, "convert_rows", side_effect=TypeError):
                self.assertEqual(call("pre_tool_call"), {})

    def test_settings_are_read_once_per_call(self):
        """道具の名前が複数でも、会話を始めた場所で選び直しても、設定を読むのは 1 回。"""
        self.hook("sys.exit(0)")
        patch = "*** Begin Patch\n*** Update File: a.py\n*** Add File: b.py\n+x\n*** End Patch"
        env = {"HERMES_HOME": str(self.home), "AGY_BRIDGE_SETTINGS": str(self.settings), "HOME": str(self.tmp)}
        real = bridge.base.claude_hooks
        with mock.patch.dict(os.environ, env), mock.patch("sys.stderr"), \
                mock.patch.object(bridge.base, "read_settings", wraps=bridge.base.read_settings) as read, \
                mock.patch.object(bridge.base, "claude_hooks", side_effect=real) as chosen:
            self.assertEqual(bridge.handle({"hook_event_name": "pre_tool_call", "tool_name": "patch", "cwd": "/",
                                            "tool_input": {"patch": patch}, "session_id": "s1", "extra": {}}), {})
        self.assertEqual((read.call_count, chosen.call_count), (1, 4))      # Edit と Write を、2 つの場所で

    def test_matcher_uses_claude_names(self):
        self.hook("sys.exit(2)", matcher="Edit|Write")
        self.assertEqual(self.run_bridge("pre_tool_call", "terminal", {"command": "ls"}), {})
        self.assertEqual(self.run_bridge("pre_tool_call", "write_file", {"path": "a", "content": "x"})["action"], "block")
        self.assertEqual(self.calls()[0]["tool_input"]["file_path"], str(self.tmp / "a"))

    def test_multi_file_patch_checks_every_file(self):
        self.hook("sys.exit(2 if d['tool_input']['file_path'].endswith('b.py') else 0)", matcher="Edit")
        patch = "*** Begin Patch\n*** Update File: a.py\n*** Update File: b.py\n*** End Patch"
        self.assertEqual(self.run_bridge("pre_tool_call", "patch", {"patch": patch})["action"], "block")

    def test_transcript_is_claude_shaped(self):
        self.hook("sys.exit(0)")
        self.assertEqual(self.run_bridge("pre_tool_call", "terminal", {"command": "ls"}), {})
        lines = self.calls()[0]["lines"]
        self.assertEqual([l["type"] for l in lines], ["user", "assistant", "user", "user"])
        self.assertEqual(lines[0]["message"]["content"], "すすめて")
        self.assertEqual(lines[1]["message"]["content"][1],
                         {"type": "tool_use", "id": "c1", "name": "Bash", "input": {"command": ": '宣言'"}})
        self.assertEqual(lines[2]["message"]["content"][0]["content"], '{"output": "結果"}')
        self.assertTrue(lines[3]["isMeta"])
        self.assertEqual(list((self.tmp / ".cache" / "agy-hook-bridge").glob("*.jsonl")), [])

    def test_ask_becomes_human_approval(self):
        self.hook("print(json.dumps({'hookSpecificOutput': {'hookEventName': 'PreToolUse',"
                  " 'permissionDecision': 'ask', 'permissionDecisionReason': '確認'}}))")
        self.assertEqual(self.run_bridge("pre_tool_call", "terminal", {"command": "ls"}),
                         {"action": "approve", "message": "確認",
                          "rule_key": self.run_bridge("pre_tool_call", "terminal", {"command": "ls"})["rule_key"]})
        self.assertNotEqual(self.run_bridge("pre_tool_call", "terminal", {"command": "ls"})["rule_key"],
                            self.run_bridge("pre_tool_call", "terminal", {"command": "rm x"})["rule_key"])

    def test_prompt_context(self):
        self.hook("print(json.dumps({'hookSpecificOutput': {'hookEventName': 'UserPromptSubmit',"
                  " 'additionalContext': '規律'}}))", event="UserPromptSubmit")
        self.assertEqual(self.run_bridge("pre_llm_call", user_message="やって"), {"context": "規律"})
        self.assertEqual(self.calls()[0]["prompt"], "やって")

    def test_stop_continues(self):
        self.hook("print(json.dumps({'decision': 'block', 'reason': '確かめて'}))", event="Stop")
        self.assertEqual(self.run_bridge("pre_verify", final_response="できた", attempt=1),
                         {"action": "continue", "message": "確かめて"})
        self.assertEqual(self.calls()[0]["last_assistant_message"], "できた")
        self.assertTrue(self.calls()[0]["stop_hook_active"])

    def test_denied_result_is_marked(self):
        row = {"role": "tool", "content": json.dumps({"error": "BLOCKED: User denied this command."}), "tool_call_id": "x",
               "tool_calls": None, "timestamp": 1.0, "display_kind": None}
        text = bridge.convert_rows([row])[0][0]["message"]["content"][0]["content"]
        self.assertTrue(text.startswith("The user doesn't want to proceed with this tool use"))

    def add_command(self, command, result=None, when=None, **args):
        """terminal の呼び出しを記録に足す。result が None なら、まだ終わっていない。"""
        con = sqlite3.connect(self.home / "state.db")
        cid = "call-%d" % time.time_ns()
        call = [{"id": cid, "function": {"name": "terminal", "arguments": json.dumps(dict(args, command=command))}}]
        when = when or time.time() + 5
        con.execute("INSERT INTO messages (session_id, role, tool_calls, timestamp) VALUES ('s1','assistant',?,?)",
                    (json.dumps(call), when))
        if result is not None:
            con.execute("INSERT INTO messages (session_id, role, content, tool_call_id, timestamp)"
                        " VALUES ('s1','tool',?,?,?)", (json.dumps(result), cid, when))
        con.commit()
        con.close()

    def seen_cwd(self):
        self.assertEqual(self.run_bridge("pre_tool_call", "terminal", {"command": "ls"}), {})
        return self.calls()[-1]["cwd"]

    def test_cwd_follows_reported_cd(self):
        self.hook("sys.exit(0)")
        sub = self.tmp / "sub"
        sub.mkdir()
        self.add_command("git commit -m 'fix cd'", {"output": ""})
        self.assertEqual(self.seen_cwd(), str(self.tmp))
        self.add_command("cd sub", {"error": "フックが止めた"})
        self.assertEqual(self.seen_cwd(), str(self.tmp))
        self.add_command("cd sub", {"output": "", "cwd": str(sub)})
        self.add_command("cd x", {"output": "", "cwd": "/"}, workdir="/usr")
        self.assertEqual(self.seen_cwd(), str(sub))
        self.run_bridge("pre_tool_call", "write_file", {"path": "a", "content": ""})
        self.assertEqual(self.calls()[-1]["tool_input"]["file_path"], str(sub / "a"))

    def test_cwd_after_restart_needs_plain_cd(self):
        self.hook("sys.exit(0)")
        self.add_command("cd /", {"output": "", "exit_code": 0, "cwd": "/"}, when=2)
        self.assertEqual(self.run_bridge("pre_tool_call", "terminal", {"command": "ls"})["action"], "block")
        self.assertEqual(self.run_bridge("pre_tool_call", "terminal", {"command": "cd /usr"}), {})
        self.add_command("cd /usr", {"output": "", "exit_code": 0})
        self.assertEqual(self.seen_cwd(), "/usr")

    def rows(self, *items):
        """(役, 中身, 呼び出し, 結果の ID) を、記録の行にする。"""
        return [{"role": role, "content": content, "tool_call_id": cid, "timestamp": 1.0, "display_kind": None,
                 "observed": 0, "tool_calls": json.dumps([{"id": c, "function": {"name": n, "arguments": json.dumps(a)}}
                                                          for c, n, a in calls])}
                for role, content, calls, cid in items]

    def test_only_earlier_cd_makes_cwd_unknown(self):
        rows = self.rows(("assistant", "", [("a", "write_file", {"path": "x"}),
                                            ("b", "terminal", {"command": "cd sub"}),
                                            ("c", "read_file", {"path": "x"})], None))
        self.assertEqual(bridge.convert_rows(rows, "/repo", 0, "a")[1], "/repo")
        self.assertIsNone(bridge.convert_rows(rows, "/repo", 0, "c")[1])

    def test_words_of_others_are_not_the_users(self):
        rows = self.rows(("user", "進めて", [], None))
        self.assertNotIn("isMeta", bridge.convert_rows(rows)[0][0])
        self.assertTrue(bridge.convert_rows(rows, delegated=True)[0][0]["isMeta"])
        rows[0]["content"] = ('[IMPORTANT: The user has invoked the "x" skill.]\n本文\nThe user has provided the '
                              'following instruction alongside the skill invocation: 直して')
        body, words = bridge.convert_rows(rows)[0]
        self.assertTrue(body["isMeta"])
        self.assertEqual(words["message"]["content"], "直して")
        self.assertNotIn("isMeta", words)
        rows[0]["observed"] = 1
        self.assertTrue(bridge.convert_rows(rows)[0][0]["isMeta"])

    def test_start_folder_by_kind_of_session(self):
        env = {"HERMES_HOME": str(self.home), "TERMINAL_CWD": "/usr"}
        for source, cwd, want in (("oneshot", "/repo", "/repo"), ("telegram", None, "/usr"), ("cron", None, None),
                                  ("subagent", "/repo", None)):
            con = sqlite3.connect(self.home / "state.db")
            con.execute("UPDATE sessions SET source = ?, cwd = ?", (source, cwd))
            con.commit()
            con.close()
            with mock.patch.dict(os.environ, env):
                self.assertEqual(bridge.read_rows("s1")[1:], (want, source == "subagent"))

    def test_history_uses_cwd_of_its_time(self):
        rows = self.rows(
            ("assistant", "", [("1", "read_file", {"path": "a"})], None),
            ("assistant", "", [("2", "terminal", {"command": "cd sub"})], None),
            ("tool", json.dumps({"output": "", "cwd": "/repo/sub"}) + "\n\n[note]", [], "2"),
            ("assistant", "", [("3", "patch", {"patch": "*** Update File: a\n*** Add File: b"})], None),
            ("user", "[IMPORTANT: Background process 1 finished", [], None))
        entries, cwd = bridge.convert_rows(rows, "/repo")
        self.assertEqual(cwd, "/repo/sub")
        self.assertEqual([b["input"]["file_path"] for e in entries if e["type"] == "assistant"
                          for b in e["message"]["content"] if b["name"] != "Bash"],
                         ["/repo/a", "/repo/sub/a", "/repo/sub/b"])
        self.assertTrue(entries[-1]["isMeta"])

    def test_unknown_cwd_asks_for_absolute_path(self):
        self.hook("sys.exit(0)")
        self.add_command("cd sub")
        for _ in range(2):          # 終わっていない cd がある場合と、記録を読めない場合
            self.assertEqual(self.run_bridge("pre_tool_call", "terminal", {"command": "ls"})["action"], "block")
            self.assertEqual(self.run_bridge("pre_tool_call", "write_file", {"path": "a"})["action"], "block")
            self.assertEqual(self.run_bridge("pre_tool_call", "terminal", {"command": "ls", "workdir": "/"}), {})
            self.assertEqual(self.run_bridge("pre_tool_call", "write_file", {"path": "/x/a"}), {})
            (self.home / "state.db").write_text("壊れた記録")

    def test_execute_code_goes_through_bash_hooks(self):
        self.hook("sys.exit(2 if 'git push' in d['tool_input']['command'] else 0)", matcher="Bash")
        self.assertEqual(self.run_bridge("pre_tool_call", "execute_code", {"code": "os.system('git push')"})["action"],
                         "block")
        self.assertEqual(self.run_bridge("pre_tool_call", "execute_code", {"code": "1"}), {})

    def test_other_tools_use_claude_names(self):
        self.assertEqual(bridge.convert_tool("process_manage", {"action": "submit", "data": "git push"}),
                         ("Bash", {"command": "git push"}))
        self.assertEqual(bridge.convert_tool("process_manage", {"action": "poll"})[0], "process_manage")
        self.assertEqual([i["url"] for _, i in bridge.tool_calls_of("web_extract", {"urls": ["http://a", "http://b"]})],
                         ["http://a", "http://b"])
        for urls, want in (("http://a", ["http://a"]), ('["http://a"]', ["http://a"]),
                           ([{"url": "http://a"}, {"href": "http://b"}], ["http://a", "http://b"])):
            self.assertEqual(bridge.normalize("web_extract", {"urls": urls})["urls"], want)
        self.assertIs(bridge.normalize("terminal", {"background": "false"})["background"], False)
        self.assertEqual(bridge.convert_tool("search_files", {"pattern": "x", "path": "sub"}, "/repo"),
                         ("Grep", {"pattern": "x", "path": "/repo/sub"}))
        self.assertEqual(bridge.convert_tool("search_files", {"pattern": "*.env", "target": "files"})[0], "Glob")
        self.assertEqual(bridge.convert_tool("patch", {"new_string": "a", "patch": "b"})[1]["new_string"], "a\nb")

    def test_task_for_subagent_is_not_a_prompt(self):
        self.hook("print('文脈')", event="UserPromptSubmit")
        self.assertEqual(self.run_bridge("pre_llm_call", user_message="依頼"), {"context": "文脈"})
        con = sqlite3.connect(self.home / "state.db")
        con.execute("UPDATE sessions SET source = 'subagent'")
        con.commit()
        con.close()
        self.assertEqual(self.run_bridge("pre_llm_call", user_message="依頼"), {})
        self.hook("print('続ける', file=sys.stderr); sys.exit(2)", event="Stop")
        self.assertEqual(self.run_bridge("pre_verify", final_response="済"), {})

    def test_slow_preparation_blocks_tools_only(self):
        with mock.patch.object(bridge.base, "within", lambda *a: ("late", None)):
            self.assertEqual(bridge.handle({"hook_event_name": "pre_tool_call"})["action"], "block")
            self.assertEqual(bridge.handle({"hook_event_name": "pre_verify"}), {})

    def test_answers_before_hermes_gives_up(self):
        self.assertLessEqual(bridge.HOOK_TIMEOUT, 30)
        self.assertLessEqual(bridge.base.RESULT_GRACE + bridge.base.CLEANUP_BUDGET, bridge.DEADLINE_MARGIN)

    def test_cd_with_lost_result_is_unknown(self):
        rows = self.rows(("assistant", "", [("1", "terminal", {"command": "cd sub && make"})], None),
                         ("tool", "<persisted-output>\n...", [], "1"))
        self.assertIsNone(bridge.convert_rows(rows, "/repo")[1])
        rows[1]["content"] = '{"output": "", "cwd": "/repo/sub"}'
        self.assertEqual(bridge.convert_rows(rows, "/repo")[1], "/repo/sub")
        again = rows + self.rows(("assistant", "", [("1", "terminal", {"command": "cd sub && make"})], None),
                                 ("tool", "[terminal] ran `cd sub && make`", [], "1"))
        self.assertEqual(bridge.convert_rows(again, "/repo")[1], "/repo/sub")
        again[-1]["content"] = '{"output": "", "cwd": "/b"}'        # 同じ ID が別の呼び出しに使われた
        self.assertEqual(bridge.convert_rows(again, "/repo")[1], "/b")
        self.assertIsNone(bridge.convert_rows(again[:-1], "/repo")[1])

    def test_replayed_rows_do_not_move_back(self):
        first = self.rows(("assistant", "", [("1", "terminal", {"command": "cd a"})], None),
                          ("tool", '{"output": "", "cwd": "/repo/a"}', [], "1"))
        later = self.rows(("assistant", "", [("2", "terminal", {"command": "cd /b"})], None),
                          ("tool", '{"output": "", "cwd": "/b"}', [], "2"))
        self.assertEqual(bridge.convert_rows(first + later + first, "/repo")[1], "/b")

    def test_long_output_keeps_folder_unless_it_may_move(self):
        for command, want in (("cat big.log", "/repo"), ("source ./x.sh", None), (". ./x.sh", None), ("ls ./a", "/repo")):
            self.assertEqual(bridge.cwd_after(command, {}, "/repo"), want)

    def test_settings_come_from_real_home(self):
        self.hook("sys.exit(2)")
        (self.tmp / ".claude").mkdir()
        self.settings.rename(self.tmp / ".claude" / "settings.json")
        env = {k: v for k, v in os.environ.items() if k != "AGY_BRIDGE_SETTINGS"}
        env.update(HERMES_HOME=str(self.home), HOME=str(self.home), HERMES_REAL_HOME=str(self.tmp))
        p = subprocess.run([sys.executable, str(BRIDGE)], capture_output=True, text=True, env=env, timeout=60,
                           input=json.dumps({"hook_event_name": "pre_tool_call", "tool_name": "terminal",
                                             "tool_input": {"command": "ls"}, "session_id": "s1", "cwd": "/"}))
        self.assertEqual(json.loads(p.stdout)["action"], "block")

    def test_failed_result_is_marked(self):
        for content, want in (('{"error": "File not found"}', True), ('{"output": "", "exit_code": 1}', True),
                              ('{"output": "", "exit_code": 0, "error": null}', None)):
            rows = self.rows(("tool", content, [], "1"))
            self.assertEqual(bridge.convert_rows(rows)[0][0]["message"]["content"][0].get("is_error"), want)

    def test_call_from_inside_execute_code(self):
        rows = self.rows(("assistant", "", [("1", "execute_code", {"code": "terminal('cd sub && make')"})], None))
        self.assertEqual(bridge.convert_rows(rows, "/repo", 0, "1")[1], "/repo")
        self.assertIsNone(bridge.convert_rows(rows, "/repo", 0, "")[1])      # 中からの呼び出し。cd の後かもしれない

    def test_wrapped_calls_are_unwrapped(self):
        rows = self.rows(("assistant", "", [("1", "tool_call", {"calls": [
            {"name": "computer_use", "arguments": {"action": "capture"}}]})], None))
        self.assertEqual(bridge.convert_rows(rows)[0][0]["message"]["content"][0]["name"], "computer_use")

    def test_added_text_reads_like_hermes(self):
        self.assertEqual(bridge.added_text("*** Add File: a\n+one\n*** x\n+two\n*** Add File: b\n+three", "a"), "one\ntwo\n")

    def test_stop_hook_reads_final_answer(self):
        self.hook("sys.exit(0)", event="Stop")
        self.run_bridge("pre_verify", final_response="直りました")
        last = self.calls()[0]["lines"][-1]
        self.assertEqual((last["type"], last["message"]["content"][0]["text"]), ("assistant", "直りました"))

    def test_hook_cut_off_by_bridge_blocks(self):
        jobs, hooks = [("Bash", {"command": "x"})], {"Bash": [("sleep 5", 60, False, True)]}
        got = bridge.pre_tool(jobs, hooks, {"cwd": "/"}, {}, "/", "/", time.monotonic() + 0.3)
        self.assertEqual(got, {"action": "block", "message": bridge.LATE})

    def test_cd_inside_execute_code_is_unknown(self):
        rows = self.rows(("assistant", "", [("1", "execute_code", {"code": "terminal('cd /b')"})], None),
                         ("tool", '{"output": ""}', [], "1"))
        self.assertIsNone(bridge.convert_rows(rows, "/repo")[1])

    def test_plain_cd_with_quotes(self):
        for command, want in (("cd '/mnt/c/A, B (1)'", "/mnt/c/A, B (1)"), ('cd "/a b"', "/a b"), ("cd '/a\"'", '/a"'), ("cd /a/../b", "/b")):
            self.assertEqual(bridge.cwd_after(command, {"exit_code": 0}, None), want)
        for command in ('cd "/$(x)"', "cd /a; rm x", "cd /a && ls", "cd sub"):
            self.assertIsNone(bridge.PLAIN_CD.fullmatch(command))

    def test_split_call_has_matching_results(self):
        rows = self.rows(("assistant", "", [("1", "patch", {"patch": "*** Update File: a\n*** Update File: b"})], None),
                         ("tool", "{}", [], "1"))
        used, got = [e["message"]["content"] for e in bridge.convert_rows(rows, "/repo")[0]]
        self.assertEqual([b["id"] for b in used], ["1", "1-2"])
        self.assertEqual([b["tool_use_id"] for b in got], ["1", "1-2"])

    def test_hermes_started_reads_parent(self):
        self.assertLess(bridge.hermes_started(), time.time())
        with mock.patch.object(bridge.os, "sysconf", side_effect=ValueError), \
                mock.patch.object(bridge.subprocess, "run", return_value=mock.Mock(stdout=" 1-02:03:04\n")):
            self.assertAlmostEqual(time.time() - bridge.hermes_started(), 86400 + 7384 + 1, delta=2)

    def test_missing_workdir_still_runs_hooks(self):
        self.hook("sys.exit(2)")
        self.assertEqual(self.run_bridge("pre_tool_call", "terminal",
                                         {"command": "ls", "workdir": "/workspace-in-container"})["action"], "block")

    def test_patch_headers_match_hermes(self):
        self.assertEqual(bridge.patch_targets("***Update File: a\n*** Move File: b -> c\n+*** Add File: d\n"
                                              "+x\x0c*** Add File: e"), {"a": False, "b": False, "c": False})
        self.assertEqual(bridge.tool_calls_of("patch", {"patch": "*** Add File: /n\n+x"}),
                         [("Write", {"file_path": "/n", "content": "x\n"})])
        self.assertEqual(bridge.target_paths("patch", {"path": "x", "patch": "*** Update File: a"}), ["x", "a"])

    def test_slow_file_does_not_hold_other_files(self):
        self.hook("import time\nif d['tool_input']['file_path'].endswith('a.py'): time.sleep(3)\n"
                  "else: open(%r, 'w').write(str(time.time()))" % str(self.tmp / "b_done"), matcher="Edit")
        start = time.time()
        self.run_bridge("pre_tool_call", "patch", {"patch": "*** Update File: a.py\n*** Update File: b.py"})
        self.assertLess(float((self.tmp / "b_done").read_text()) - start, 2.5)

    def test_broken_emoji_keeps_transcript(self):
        self.hook("sys.exit(0)")
        self.add_command("echo \ud83d")
        self.run_bridge("pre_tool_call", "terminal", {"command": "ls"})
        self.assertIsNotNone(self.calls()[0]["lines"])

    def test_home_with_special_characters(self):
        self.home = self.home.rename(self.tmp / "h#%3f")
        self.hook("sys.exit(0)")
        self.run_bridge("pre_tool_call", "terminal", {"command": "ls"})
        self.assertIsNotNone(self.calls()[0]["lines"])

    def test_output_mentioning_denial_is_not_denied(self):
        self.assertFalse(bridge.denied(json.dumps({"output": "BLOCKED: User denied", "error": None})))
        self.assertFalse(bridge.denied(json.dumps({"error": "open failed: access denied by user namespace policy"})))
        for text in ("BLOCKED: Command denied by user. Stop", "Memory write denied by user.",
                     "BLOCKED: write to protected file(s) (/x/AGENTS.md) was denied by the user."):
            self.assertTrue(bridge.denied(json.dumps({"error": text})), text)
        self.assertTrue(bridge.denied(json.dumps({"output": "x\n[Command interrupted]", "exit_code": 130, "error": None})))
        self.assertTrue(bridge.denied(json.dumps({"error": "Tool execution cancelled.", "status": "cancelled"})))
        self.assertTrue(bridge.denied("[Tool execution cancelled — user sent a message]"))

    def test_project_dir_ignores_workdir(self):
        self.hook("import os; open(%r, 'w').write(os.environ['CLAUDE_PROJECT_DIR'])" % str(self.tmp / "proj"))
        self.run_bridge("pre_tool_call", "terminal", {"command": "ls", "workdir": "/"})
        self.assertEqual((self.tmp / "proj").read_text(), str(self.tmp))

    def test_registration_respects_user(self):
        """偽の hermes で登録し、利用者が消したものは戻さず、置き場所の移動は引き継ぐ。"""
        cfg, allow = self.home / "config.yaml", self.home / "shell-hooks-allowlist.json"
        store = self.tmp / "hooks.json"
        store.write_text("{}")
        cfg.write_text("")
        exe = self.tmp / "hermes-bin"
        exe.write_text("#!%s\nimport json, os, sys\ns, c = %r, os.environ['HERMES_HOME'] + '/config.yaml'\n"
                       "assert sys.argv[1:3] == ['--profile', 'default']; del sys.argv[1:3]\n"
                       "d = json.load(open(s))\nif sys.argv[2] == 'get': print(json.dumps(d)); sys.exit()\n"
                       "k = sys.argv[3].split('.')[1:]\n"
                       "if len(k) == 3: d[k[0]][int(k[1])][k[2]] = sys.argv[4]\n"
                       "else: d[k[0]] = json.loads(sys.argv[4])\njson.dump(d, open(s, 'w'))\n"
                       "open(c, 'w').write(''.join('- command: %%s\\n' %% h['command'] for v in d.values() for h in v))\n"
                       % (sys.executable, str(store)))
        exe.chmod(0o755)
        commands = lambda: {a["command"] for a in json.loads(allow.read_text())["approvals"]}
        with mock.patch.dict(os.environ, HERMES_HOME=str(self.home)), \
                mock.patch.object(bridge, "hermes_binary", lambda: str(exe)):
            self.assertEqual(bridge.register("/a/bridge.py"), "written")
            self.assertEqual(bridge.register("/a/bridge.py"), "unchanged")
            edited = {e: [dict(h[0], fail_closed=True)] for e, h in json.loads(store.read_text()).items()}
            store.write_text(json.dumps(edited))
            exe.chmod(0o644)            # 設定を書けない間は、動いている前の承認を消さない
            with self.assertRaises(OSError):
                bridge.register("/b/bridge.py")
            self.assertIn(bridge.bridge_command("/a/bridge.py"), commands())
            exe.chmod(0o755)
            self.assertEqual(bridge.register("/b/bridge.py"), "written")
            self.assertTrue(all(h[0]["fail_closed"] for h in json.loads(store.read_text()).values()))
            self.assertEqual(commands(), {bridge.bridge_command("/b/bridge.py")})
            self.assertEqual(cfg.read_text().count("/b/bridge.py"), 3)
            with mock.patch.object(bridge, "run_hermes", lambda *a: mock.Mock(returncode=0, stdout="{}")):
                self.assertEqual(bridge.register("/d/bridge.py"), "skipped")    # 断られたのに終了コードは 0
            self.assertEqual(bridge.register("/b/bridge.py"), "unchanged")
            allow.write_text('{"approvals": []}')
            self.assertEqual(bridge.register("/c/bridge.py"), "revoked")
            self.assertEqual(commands(), set())
            self.assertEqual(bridge.register("/b/bridge.py", force=True), "written")
            kept = bridge.bridge_command("/b/bridge.py")
            with mock.patch.object(bridge.sys, "_base_executable", "/other/python3"):
                self.assertEqual(bridge.bridge_command("/b/bridge.py", kept), kept)
                self.assertNotEqual(bridge.bridge_command("/c/bridge.py", kept), kept)
            custom = cfg.read_text().replace("command: ", "command: env X=1 ")
            cfg.write_text(custom)
            self.assertEqual(bridge.register("/c/bridge.py"), "unchanged")
            self.assertEqual(cfg.read_text(), custom)
            cfg.write_text("")
            self.assertEqual(bridge.register("/b/bridge.py"), "revoked")
            self.assertEqual(cfg.read_text(), "")

    def test_masked_values_are_not_written_back(self):
        """鍵らしい名前の値があるフックの後ろに橋渡しを足しても、値は元のまま。値はエラー文にも出さない。"""
        secret, store, exe = "dummy-secret-0123456789", self.tmp / "hooks.json", self.tmp / "hermes-bin"
        mine = {"command": "x", "api_key": secret}
        (self.home / "config.yaml").write_text("")
        fake = ("#!%s\nimport json, sys\ns = %r\ndel sys.argv[1:3]\nd = json.load(open(s))\nif sys.argv[2] == 'get':\n"
                "    if '--raw' not in sys.argv: d['pre_tool_call'][0]['api_key'] = 'dumm...6789'\n"
                "    print(json.dumps(d)); sys.exit()\n"
                "d[sys.argv[3].split('.')[1]] = json.loads(sys.argv[4])\njson.dump(d, open(s, 'w'))\n"
                % (sys.executable, str(store)))
        loud = "import sys\nprint(sys.argv, %r); print(sys.argv, %r, file=sys.stderr)\n" % (secret, secret)
        timeout = subprocess.TimeoutExpired(["hermes", secret], 60, secret)
        with mock.patch.dict(os.environ, HERMES_HOME=str(self.home)), \
                mock.patch.object(bridge, "hermes_binary", lambda: str(exe)):
            for body, error in ((fake.replace("d = json.load", loud + "sys.exit(1)\nd = json.load"), None),
                                (fake.replace("d = json.load", loud + "sys.exit(0)\nd = json.load"), None),
                                (fake.replace("d[sys", loud + "sys.exit(1)\nd[sys"), None), (fake, timeout)):
                store.write_text(json.dumps({"pre_tool_call": [mine]}))
                exe.write_text(body)
                exe.chmod(0o755)
                run = mock.patch.object(bridge, "run_hermes", side_effect=error) if error else mock.patch("sys.stdin")
                with run, mock.patch("sys.stderr", new_callable=io.StringIO) as err:
                    try:
                        self.assertEqual(bridge.register("/a/bridge.py", force=True), "skipped")
                        text = err.getvalue()
                    except RuntimeError:
                        text = err.getvalue() + traceback.format_exc()
                self.assertTrue(text)
                self.assertNotIn(secret, text)
            store.write_text(json.dumps({"pre_tool_call": [mine]}))
            self.assertEqual(bridge.register("/a/bridge.py", force=True), "written")
        got = json.loads(store.read_text())["pre_tool_call"]
        self.assertEqual((got[0], len(got)), (mine, 2))

    def test_hooks_with_variables_are_not_rewritten(self):
        cfg = self.home / "config.yaml"
        cfg.write_text("hooks:\n  pre_tool_call:\n  - command: x ${SECRET}\n  pre_verify:\n  - command: y bridge.py\n")
        with mock.patch.dict(os.environ, HERMES_HOME=str(self.home)), \
                mock.patch.object(bridge, "hermes_binary", lambda: "hermes"), \
                mock.patch.object(bridge, "config_hooks", lambda *a: {"pre_tool_call": [{"command": "x 平文"}],
                                                                        "pre_verify": [{"command": "y bridge.py"}]}), \
                mock.patch.object(bridge, "run_hermes") as run:
            self.assertEqual(bridge.register("/a/bridge.py"), "skipped")
        run.assert_not_called()
        self.assertFalse((self.home / "shell-hooks-allowlist.json").exists())

    def test_home_follows_active_profile(self):
        (self.tmp / ".hermes").mkdir()
        (self.tmp / ".hermes" / "active_profile").write_text("work\n")
        env = {k: v for k, v in os.environ.items() if k != "HERMES_HOME"}
        with mock.patch.dict(os.environ, dict(env, HOME=str(self.tmp)), clear=True):
            work = str(self.tmp / ".hermes" / "profiles" / "work")
            self.assertEqual(bridge.hermes_home(), work)
            os.environ["HERMES_HOME"] = str(self.tmp / ".hermes")
            self.assertEqual(bridge.hermes_home(), str(self.tmp / ".hermes"))
            self.assertEqual(bridge.hermes_home(for_command=True), work)
            os.environ["HERMES_HOME"] = work
            self.assertEqual(bridge.hermes_home(for_command=True), work)

    def test_command_is_pinned_to_the_chosen_home(self):
        """プロファイルのフォルダでなければ、hermes が選ばれているプロファイルへ移らないよう、既定を名指しする。"""
        for home, flag in (("/h/.hermes", ["--profile", "default"]), ("/h/.hermes/profiles/work", [])):
            with mock.patch.object(bridge.subprocess, "run") as run:
                bridge.run_hermes("hermes", home, "config", "get", "x")
            self.assertEqual(run.call_args[0][0], ["hermes"] + flag + ["config", "get", "x"])
            self.assertEqual(run.call_args[1]["env"]["HERMES_HOME"], home)

    def test_broken_input_does_not_block(self):
        p = subprocess.run([sys.executable, str(BRIDGE)], input="{", capture_output=True, text=True, timeout=60)
        self.assertEqual((p.returncode, p.stdout.strip()), (0, "{}"))


if __name__ == "__main__":
    unittest.main()
