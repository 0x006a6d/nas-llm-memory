"""Codex のフックの橋渡し(codex_hook_bridge)と、共通部品のプラグイン・if 条件の検査(Codex 本体は不要)。

実行: python3 -m unittest discover tests
"""
import io
import json
import os
import shlex
import shutil
import struct
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "terminal" / "hooks"))
import agent_convert  # noqa: E402
import agy_hook_bridge as base  # noqa: E402
import codex_hook_bridge as bridge  # noqa: E402
import hermes_hook_bridge as hermes  # noqa: E402


def item(**kw):
    return {"type": "event_msg", "payload": {"type": "item_completed", "item": kw}}


ROLLOUT = [
    {"type": "response_item", "payload": {"type": "message", "role": "user",
                                          "content": [{"text": "<environment_context>"}]}},
    item(type="UserMessage", id="u", content=[{"type": "text", "text": "直して"}]),
    item(type="CommandExecution", id="exec-1", command=["/bin/bash", "-lc", "ls"], status="completed",
         aggregated_output="a\n"),
    item(type="FileChange", id="exec-2", status="completed", stdout="ok",
         changes={"/w/n": {"type": "add", "content": "x"},
                  "/w/m": {"type": "update", "unified_diff": "@@ -1 +1 @@\n-a\n+b\n"}}),
    item(type="AgentMessage", id="m", content=[{"type": "Text", "text": "直しました"}]),
    {"type": "event_msg", "payload": {"type": "turn_aborted", "reason": "interrupted"}},
]
PATCH = """*** Begin Patch
*** Add File: new.txt
+一
+二
*** Update File: old.txt
@@
 同じ
-前
+後
*** End Patch"""


class Case(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp()).resolve()
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.settings = self.tmp / ".claude" / "settings.json"
        self.settings.parent.mkdir()
        self.rollout = self.tmp / "rollout.jsonl"
        self.rollout.write_text("\n".join(json.dumps(x, ensure_ascii=False) for x in ROLLOUT) + "\n", encoding="utf-8")
        self.seen = self.tmp / "seen"
        for p in (mock.patch.dict(os.environ, {"HOME": str(self.tmp), "AGY_BRIDGE_SETTINGS": str(self.settings),
                                               "AGY_BRIDGE_SKIP": ""}),       # 空なら既定の式
                  mock.patch.object(base, "CACHE_DIR", str(self.tmp / "cache"))):
            p.start()
            self.addCleanup(p.stop)
        for k in ("TMUX_PANE", "CLAUDECODE", "CODEX_HOME"):     # テストを流した側に左右されない (p.stop で戻る)
            os.environ.pop(k, None)

    def write(self, event, *commands, matcher="", **extra):
        self.settings.write_text(json.dumps({"hooks": {event: [
            {"matcher": matcher, "hooks": [dict(type="command", command=c, **extra) for c in commands]}]}}),
            encoding="utf-8")

    def says(self, event, **kw):
        out = {"hookSpecificOutput": dict(hookEventName=event, **kw)}
        return "cat >/dev/null; echo '%s'" % json.dumps(out)

    def call(self, event, **kw):
        return bridge.handle({"hook_event_name": event, "session_id": "s1", "cwd": str(self.tmp),
                              "transcript_path": str(self.rollout), **kw})

    def bash(self, command="ls", event="PreToolUse", **kw):
        return self.call(event, tool_name="Bash", tool_input={"command": command}, tool_use_id="exec-9", **kw)


class CodexHookBridgeTest(Case):
    def test_deny_and_input(self):
        self.write("PreToolUse", 'cat >> "%s"; echo だめ >&2; exit 2' % self.seen, matcher="Bash")
        out = self.bash()["hookSpecificOutput"]
        self.assertEqual((out["permissionDecision"], out["permissionDecisionReason"].strip()), ("deny", "だめ"))
        got = json.loads(self.seen.read_text())
        self.assertEqual((got["tool_name"], got["tool_input"], got["tool_use_id"], got["hook_event_name"]),
                         ("Bash", {"command": "ls"}, "exec-9", "PreToolUse"))
        self.assertTrue(got["transcript_path"])
        self.assertFalse(os.path.exists(got["transcript_path"]))        # 写しは消える

    def test_no_hooks_and_passing_hook_say_nothing(self):
        self.write("PreToolUse", "cat >/dev/null", matcher="Edit")
        self.assertEqual(self.bash(), {})
        self.write("PreToolUse", "cat >/dev/null")
        self.assertEqual(self.bash(), {})

    def test_answers_codex_accepts(self):
        self.write("PreToolUse", self.says("PreToolUse", additionalContext="文"))
        self.assertEqual(self.bash(), {"hookSpecificOutput": {"hookEventName": "PreToolUse", "additionalContext": "文"}})
        self.write("PreToolUse", self.says("PreToolUse", permissionDecision="allow"))
        self.assertEqual(self.bash(), {})
        self.write("PreToolUse", self.says("PreToolUse", permissionDecision="ask", permissionDecisionReason="聞く"))
        out = self.bash()["hookSpecificOutput"]
        self.assertEqual(out["permissionDecision"], "deny")
        self.assertIn("聞く", out["permissionDecisionReason"])

    def test_rewrite_needs_the_hooks_own_allow(self):
        new = {"command": "ls -l"}
        self.write("PreToolUse", self.says("PreToolUse", permissionDecision="allow", updatedInput=new))
        out = self.bash()["hookSpecificOutput"]
        self.assertEqual((out["permissionDecision"], out["updatedInput"]), ("allow", new))
        for before, after, want in (({"timeout": 9}, {"timeout": 9}, "allow"), ({"timeout": 9}, {"timeout": 1}, "deny"),
                                    ({"timeout": 9}, {}, "deny"), ({}, {"timeout": 1}, "deny")):
            self.write("PreToolUse", self.says("PreToolUse", permissionDecision="allow", updatedInput=dict(new, **after)))
            out = self.call("PreToolUse", tool_name="Bash", tool_input=dict(before, command="ls"), tool_use_id="t")
            self.assertEqual(out["hookSpecificOutput"]["permissionDecision"], want, (before, after))
        self.write("PreToolUse", self.says("PreToolUse", updatedInput=new))
        self.assertEqual(self.bash()["hookSpecificOutput"]["permissionDecision"], "deny")

    def test_patch_is_split_into_files(self):
        self.write("PreToolUse", 'cat > "%s.$$"' % self.seen, matcher="Edit|Write")
        self.assertEqual(self.call("PreToolUse", tool_name="apply_patch", tool_input={"command": PATCH},
                                   tool_use_id="t"), {})
        got = sorted((json.loads(p.read_text()) for p in self.tmp.glob("seen.*")), key=lambda d: d["tool_name"])
        self.assertEqual([(d["tool_name"], d["tool_input"]) for d in got], [
            ("Edit", {"file_path": str(self.tmp / "old.txt"), "old_string": "同じ\n前", "new_string": "同じ\n後"}),
            ("Write", {"file_path": str(self.tmp / "new.txt"), "content": "一\n二\n"})])

    def test_one_denied_file_denies_the_patch(self):
        self.write("PreToolUse", "cat >/dev/null; echo だめ >&2; exit 2", matcher="Write")
        out = self.call("PreToolUse", tool_name="apply_patch", tool_input={"command": PATCH}, tool_use_id="t")
        self.assertEqual(out["hookSpecificOutput"]["permissionDecision"], "deny")

    def test_input_as_plain_text_is_still_checked(self):
        self.write("PreToolUse", 'cat >> "%s"; echo だめ >&2; exit 2' % self.seen, matcher="Write")
        for patch in (PATCH, {"command": PATCH}):
            out = self.call("PreToolUse", tool_name="apply_patch", tool_input=patch, tool_use_id="t")
            self.assertIn("だめ", out["hookSpecificOutput"]["permissionDecisionReason"])
        self.write("PreToolUse", 'cat > "%s"' % self.seen, matcher="Bash")
        self.call("PreToolUse", tool_name="Bash", tool_input="ls", tool_use_id="t")
        self.assertEqual(json.loads(self.seen.read_text())["tool_input"], {"command": "ls"})

    def test_patch_without_readable_files_is_denied(self):
        for matcher in ("Write", "Edit"):
            self.write("PreToolUse", "cat >/dev/null", matcher=matcher)
            for patch in ("よめない", {"other": PATCH}, ["x"], None):
                out = self.call("PreToolUse", tool_name="apply_patch", tool_input=patch, tool_use_id="t")
                self.assertEqual(out["hookSpecificOutput"]["permissionDecisionReason"], bridge.UNREADABLE_PATCH)
        self.write("PreToolUse", "cat >/dev/null", matcher="Bash")
        self.assertEqual(self.call("PreToolUse", tool_name="apply_patch", tool_input="よめない"), {})

    def test_indented_header(self):
        def names(patch):
            return [(n, i["file_path"]) for n, i in bridge.patch_calls(patch, "/w")]
        self.assertEqual(names("*** Begin Patch\n  *** Add File: a\n+x\n  *** Update File: b\n@@\n-x\n+y\n"),
                         [("Write", "/w/a"), ("Edit", "/w/b")])
        self.assertEqual(names("*** Update File: a\n@@\n-x\n+y\n\t*** Add File: b\n+x\n"),
                         [("Edit", "/w/a"), ("Write", "/w/b")])
        # Update の本文の中では、変わらない行
        self.assertEqual(names("*** Update File: a\n@@\n *** Update File: b\n-x\n+y\n"), [("Edit", "/w/a")])

    def test_path_through_a_link_and_dotdot_is_denied(self):
        (self.tmp / "other" / "sub").mkdir(parents=True)
        (self.tmp / "link").symlink_to(self.tmp / "other" / "sub")
        (self.tmp / "dir").mkdir()
        self.write("PreToolUse", "cat >/dev/null")
        for patch in ("*** Update File: link/../t\n@@\n-x\n+y\n", "*** Add File: link/../t\n+x\n",
                      "*** Delete File: link/../t\n", "*** Update File: %s/link/../t\n@@\n-x\n+y\n" % self.tmp,
                      "*** Update File: a\n*** Move to: link/../t\n@@\n-x\n+y\n",
                      "*** Add File: a\n+x\n*** Add File: link/../t\n+x\n"):
            for given in (patch, {"command": patch}):
                out = self.call("PreToolUse", tool_name="apply_patch", tool_input=given)
                self.assertEqual(out["hookSpecificOutput"]["permissionDecisionReason"], base.AMBIGUOUS_PATH, patch)
        for path in ("a", "dir/../a", "link/a", "./a"):
            self.assertEqual(self.call("PreToolUse", tool_name="apply_patch",
                                       tool_input="*** Add File: %s\n+x\n" % path), {}, path)

    def test_tilde_in_a_patch_is_a_folder_name(self):
        """Codex 0.177.4 の apply_patch は ~ を展開せず、「~」という名前のフォルダに書く。"""
        patch = "*** Add File: ~/a\n+x\n*** Update File: b\n*** Move to: ~/c\n@@\n-x\n+y\n"
        self.assertEqual([i["file_path"] for _, i in bridge.patch_calls(patch, "/w")], ["/w/~/a", "/w/b", "/w/~/c"])

    def test_failed_selection_stops_the_tool_only(self):
        with mock.patch.object(base, "claude_hooks", side_effect=TypeError), mock.patch("sys.stderr"):
            self.assertEqual(self.bash()["hookSpecificOutput"]["permissionDecisionReason"], bridge.UNSELECTED)
            self.assertEqual(self.bash(event="PostToolUse", tool_response="x"), {})
            self.assertEqual(self.call("UserPromptSubmit", prompt="x"), {})
            self.assertEqual(self.call("Stop"), {})

    def test_settings_are_read_once_and_late_selection_denies(self):
        self.write("PreToolUse", "cat >/dev/null")
        many = "*** Begin Patch\n" + "".join("*** Add File: f%d\n+x\n" % n for n in range(5)) + "*** End Patch"
        with mock.patch.object(base, "read_settings", wraps=base.read_settings) as read:
            self.assertEqual(self.call("PreToolUse", tool_name="apply_patch", tool_input={"command": many}), {})
        self.assertEqual(read.call_count, 1)
        release = threading.Event()
        self.addCleanup(release.set)
        with mock.patch.object(base, "hook_groups", lambda event: release.wait(20) and []), \
                mock.patch.object(bridge, "SELECT_BUDGET", 0.1):
            self.assertEqual(self.bash()["hookSpecificOutput"]["permissionDecisionReason"], bridge.LATE)
            self.assertEqual(self.call("Stop"), {})

    def test_post_tool_denial_without_a_reason(self):
        self.write("PostToolUse", "cat >/dev/null; exit 2")
        out = self.bash(event="PostToolUse", tool_response="x")
        self.assertEqual(out["decision"], "block")
        self.assertTrue(out["reason"])

    def test_move_counts_both_paths(self):
        calls = bridge.patch_calls(
            "*** Begin Patch\n*** Update File: a\n*** Move to: b\n@@\n-x\n+y\n*** End Patch", "/w")
        self.assertEqual(calls, [("Edit", {"file_path": "/w/a", "old_string": "x", "new_string": "y"}),
                                 ("Write", {"file_path": "/w/b", "content": "y\n"})])
        # 移動の後ろの本文で、空白で始まる行は見出しではない。移動の無い Update は Edit のまま
        calls = bridge.patch_calls("*** Update File: a\n*** Move to: b\n@@\n *** Add File: c\n-x\n*** Update File: d\n+z", "/w")
        self.assertEqual([(n, i["file_path"]) for n, i in calls],
                         [("Edit", "/w/a"), ("Write", "/w/b"), ("Edit", "/w/d")])

    def test_write_hook_sees_the_place_a_file_is_moved_to(self):
        patch = "*** Update File: a\n*** Move to: b\n@@\n-x\n+y\n"
        for matcher, path in (("Write", "b"), ("Edit", "a")):
            self.write("PreToolUse", 'grep -q "/%s\\"" && exit 2; exit 0' % path, matcher=matcher)
            out = self.call("PreToolUse", tool_name="apply_patch", tool_input={"command": patch})
            self.assertEqual(out["hookSpecificOutput"]["permissionDecision"], "deny", matcher)

    def test_transcript(self):
        self.write("Stop", 'python3 -c "import json,sys;print(open(json.load(sys.stdin)[\'transcript_path\']).read())" '
                           '> "%s"' % self.seen)
        self.assertEqual(self.call("Stop", stop_hook_active=False, last_assistant_message="直しました"), {})
        rows = [json.loads(x) for x in self.seen.read_text().splitlines() if x.strip()]
        text = []
        for r in rows:
            c = r["message"]["content"]
            text.append((r["type"], c if isinstance(c, str) else
                         [b.get("text") or b.get("name") or b["type"] for b in c]))
        self.assertEqual(text, [
            ("user", "直して"), ("assistant", ["Bash"]), ("user", ["tool_result"]),
            ("assistant", ["Write"]), ("user", ["tool_result"]), ("assistant", ["Edit"]), ("user", ["tool_result"]),
            ("assistant", ["直しました"]), ("user", ["[Request interrupted by user]"])])

    def test_stop_prompt_and_post_tool(self):
        self.write("Stop", "cat >/dev/null; echo 続けて >&2; exit 2")
        out = self.call("Stop")
        self.assertEqual((out["decision"], out["reason"].strip()), ("block", "続けて"))
        self.assertEqual(self.call("Stop", agent_id="子"), {})
        self.write("UserPromptSubmit", "cat >/dev/null; echo 規律")
        self.assertEqual(self.call("UserPromptSubmit", prompt="x"), {"hookSpecificOutput": {
            "hookEventName": "UserPromptSubmit", "additionalContext": "規律"}})
        self.assertEqual(self.call("UserPromptSubmit", prompt="x", agent_id="子"), {})
        self.write("PostToolUse", 'tee "%s" | %s' % (self.seen, self.says("PostToolUse", additionalContext="後")),
                   matcher="Bash")
        out = self.bash(event="PostToolUse", tool_response="出力")
        self.assertEqual(out["hookSpecificOutput"]["additionalContext"], "後")
        self.assertEqual(json.loads(self.seen.read_text())["tool_response"]["stdout"], "出力")


class StateTest(Case):
    """ペインの状態を書くフック。にせの agent-state-hook が、受け取った名前・ペイン・入力を書き残す。"""

    def setUp(self):
        super().setUp()
        self.log = self.tmp / "state.log"
        self.hook = self.tmp / "dot files" / "agent-state-hook"
        self.hook.parent.mkdir()
        self.hook.write_text('#!/bin/sh\nprintf "%%s %%s %%s\\n" "$1" "$TMUX_PANE" "$(cat)" >> "%s"\n' % self.log)
        self.hook.chmod(0o755)
        self.command = '"$HOME/dot files/agent-state-hook" claude'
        p = mock.patch.dict(os.environ, {"TMUX_PANE": "%7"})
        p.start()
        self.addCleanup(p.stop)

    def conf(self, *stop, command=None, **extra):
        """状態のフックは SessionStart だけに登録する (Stop などの登録が無くても、対応するイベントで書く)。"""
        self.settings.write_text(json.dumps(dict({"hooks": {
            "SessionStart": [{"hooks": [{"type": "command", "command": command or self.command, "timeout": 5}]}],
            "Stop": [{"hooks": [{"type": "command", "command": c} for c in stop]}]}}, **extra)))

    def wrote(self):
        """書かれた (名前, ペイン, 入力) の並び。読んだら空にする。"""
        lines = self.log.read_text().splitlines() if self.log.exists() else []
        self.log.unlink(missing_ok=True)
        return [(*l.split(" ", 2)[:2], json.loads(l.split(" ", 2)[2])) for l in lines]

    def test_every_event_is_passed_on(self):
        self.conf()
        for event, kw in (("SessionStart", {"source": "compact"}), ("UserPromptSubmit", {"prompt": " 直して\n"}),
                          ("PreToolUse", {"tool_name": "Bash", "tool_input": {"command": "ls"}}),
                          ("PostToolUse", {"tool_name": "Bash", "tool_input": {}, "tool_response": "x" * 99}),
                          ("PermissionRequest", {"agent_id": "a1"}), ("SubagentStop", {"agent_id": "a1"}),
                          ("Stop", {}), ("SessionEnd", {})):
            self.assertEqual(self.call(event, **kw), {}, event)
            want = {k: v for k, v in kw.items() if k in ("source", "prompt", "agent_id")}
            self.assertEqual(self.wrote(), [("codex", "%7", dict(want, hook_event_name=event, session_id="s1"))])
        self.assertEqual(self.call("Interrupt"), {})        # 状態のフックは知らないイベントなので、Stop として渡す
        self.assertEqual(self.wrote(), [("codex", "%7", {"hook_event_name": "Stop", "session_id": "s1"})])
        self.assertEqual(self.call("PreCompact"), {})
        self.assertEqual(self.wrote(), [])

    def test_stop_is_written_only_when_the_turn_ends(self):
        for stop, ends in (("echo 続けて >&2; exit 2", False), ("echo '{\"decision\": \"block\", \"reason\": \"x\"}'", False),
                           ("exit 0", True), ("exit 1", True), ("echo '{\"continue\": false}'", True)):
            self.conf("exit 0", stop)
            self.assertEqual(bool(self.call("Stop")), not ends, stop)
            self.assertEqual(len(self.wrote()), int(ends), stop)
        with mock.patch.object(bridge, "answer", side_effect=RuntimeError):     # 橋渡しの失敗では、Codex は止まる
            self.assertRaises(RuntimeError, self.call, "Stop")
        self.assertEqual(len(self.wrote()), 1)

    def test_prompt_is_written_before_slow_hooks_end(self):
        """agentctl は受け付けを 10 秒までしか待たない。"""
        self.settings.write_text(json.dumps({"hooks": {"UserPromptSubmit": [{"hooks": [
            {"type": "command", "command": c} for c in (self.command, 'cat >/dev/null; sleep 1; cp "%s" "%s"' % (
                self.log, self.seen))]}]}}))
        self.assertEqual(self.call("UserPromptSubmit", prompt="p"), {})
        self.assertIn('"UserPromptSubmit"', self.seen.read_text())

    def test_idle_after_a_rejection_never_overtakes_working(self):
        """拒否の答えのほうが早く出ても、先の書き込みが終わってから待ちに戻す。終わらなければ書かない。"""
        slow = 'case "$b" in *UserPromptSubmit*) sleep %s;; esac'
        self.hook.write_text('#!/bin/sh\nb="$(cat)"\n' + slow % "0.7" + '\nprintf "%%s %%s %%s\\n" "$1" "$TMUX_PANE" "$b"'
                             ' >> "%s"\n' % self.log)
        self.settings.write_text(json.dumps({"hooks": {"UserPromptSubmit": [{"hooks": [
            {"type": "command", "command": c} for c in (self.command, "cat >/dev/null; exit 2")]}]}}))
        self.assertEqual(self.call("UserPromptSubmit", prompt="p")["decision"], "block")
        self.assertEqual([w[2]["hook_event_name"] for w in self.wrote()], ["UserPromptSubmit", "Stop"])
        started = []
        with mock.patch.object(base, "start_state", side_effect=lambda n, b, l: started.append(b) or (lambda extra=0: False)):
            self.assertEqual(self.call("UserPromptSubmit", prompt="p")["decision"], "block")
        self.assertEqual([b["hook_event_name"] for b in started], ["UserPromptSubmit"])

    def test_rejected_prompt_goes_back_to_idle(self):
        """Codex は拒否した発言の後に Stop を送らないので、橋渡しが待ちに戻す。"""
        conf = {"SessionStart": [{"hooks": [{"type": "command", "command": self.command}]}]}
        for hook, rejected in (("echo だめ >&2; exit 2", True), ("exit 1", False),
                               ("echo '{\"decision\": \"block\", \"reason\": \"x\"}'", True), ("echo 文脈", False)):
            self.settings.write_text(json.dumps({"hooks": dict(conf, UserPromptSubmit=[
                {"hooks": [{"type": "command", "command": hook}]}])}))
            self.assertEqual(self.call("UserPromptSubmit", prompt="p").get("decision") == "block", rejected, hook)
            want = [("codex", "%7", {"hook_event_name": "UserPromptSubmit", "session_id": "s1", "prompt": "p"})]
            if rejected:
                want.append(("codex", "%7", {"hook_event_name": "Stop", "session_id": "s1"}))
            self.assertEqual(self.wrote(), want, hook)

    def test_nothing_is_written_when_started_inside_claude_code(self):
        self.conf()
        with mock.patch.dict(os.environ, {"CLAUDECODE": "1"}):
            for event in ("SessionStart", "UserPromptSubmit", "PreToolUse", "Stop", "SessionEnd"):
                self.call(event)
        self.assertEqual(self.wrote(), [])

    def test_hooks_go_on_when_the_file_does_not_answer(self):
        """hooks.json を開いたまま返ってこない (相手のいない名前つきパイプ) とき、状態だけを書かず、ほかのフックは動く。"""
        path = self.tmp / ".codex" / "hooks.json"
        path.parent.mkdir()
        os.mkfifo(path)

        def release():      # 裏に残った読み取りを終わらせる
            try:
                os.close(os.open(path, os.O_WRONLY | os.O_NONBLOCK))
            except OSError:
                pass
        self.addCleanup(release)
        self.settings.write_text(json.dumps({"hooks": {"PreToolUse": [{"hooks": [
            {"type": "command", "command": c} for c in (self.command, "cat >/dev/null; echo だめ >&2; exit 2")]}]}}))
        started = time.monotonic()
        with mock.patch.object(base, "STATE_BUDGET", 0.5):
            self.assertEqual(self.bash()["hookSpecificOutput"]["permissionDecision"], "deny")
        self.assertLess(time.monotonic() - started, 5)
        self.assertEqual(self.wrote(), [])
        # 本体として動かしても、Codex の制限時間 (3 秒) までに答えて終わる
        started = time.monotonic()
        p = subprocess.run([sys.executable, bridge.__file__], input=b'{"hook_event_name": "Interrupt", "session_id": "s1"}',
                           capture_output=True, timeout=20)
        self.assertLess(time.monotonic() - started, bridge.STATE_ONLY["Interrupt"])
        self.assertEqual((p.returncode, json.loads(p.stdout)), (0, {}))
        self.assertEqual(self.wrote(), [])

    def test_time_spent_reading_is_taken_from_the_time_to_write(self):
        self.conf()
        with mock.patch.object(bridge, "state_entry_remains", side_effect=lambda: time.sleep(0.5)), \
                mock.patch.object(base, "start_state", return_value=lambda extra=0: True) as start:
            self.call("SessionEnd")
        self.assertLessEqual(start.call_args[0][2], bridge.SHORT_BUDGET - 0.5)

    def test_unfinished_reading_counts_as_remaining(self):
        for got, count in ((("late", None), 0), (("error", None), 0), (("ok", True), 0), (("ok", False), 1)):
            with mock.patch.object(base, "within", return_value=got), mock.patch.object(bridge, "answer", return_value={}), \
                    mock.patch.object(base, "start_state", return_value=lambda extra=0: True) as start:
                self.assertEqual(self.call("Stop"), {})
            self.assertEqual(start.call_count, count, got)

    def test_nothing_is_written_while_a_separate_entry_remains(self):
        """別に書かれた項目が、どのイベントに 1 つでも残っていれば書かない。CODEX_HOME があればその中を見る。"""
        self.conf()
        entry = {"type": "command", "command": "/x/agent-state-hook codex"}
        for folder, env in ((".codex", {}), ("other", {"CODEX_HOME": str(self.tmp / "other")})):
            path = self.tmp / folder / "hooks.json"
            path.parent.mkdir()
            with mock.patch.dict(os.environ, env):
                for text, count in ((json.dumps({"hooks": {"SessionEnd": [{"hooks": [{"command": "a"}, entry]}]}}), 0),
                                    ("{", 0), ('{"hooks": {"Stop": [{}]}}', 0),     # 読めなければ、残っているものとする
                                    (json.dumps({"hooks": {"Stop": [{"hooks": [{"type": "command", "command": "x"}]}]}}), 1),
                                    ('{"hooks": {}}', 1)):
                    path.write_text(text)
                    self.bash()
                    self.assertEqual(len(self.wrote()), count, text)

    def test_only_the_state_hook_gets_the_pane(self):
        """stop_chain.sh のように中から状態のフックを呼ぶフックにも、ペインは渡さない。"""
        chain = self.tmp / "stop_chain.sh"
        chain.write_text('echo "[$TMUX_PANE]" > "%s"\n"%s" claude </dev/null\n' % (self.seen, self.hook))
        self.conf("sh " + shlex.quote(str(chain)))
        self.call("Stop")
        self.assertEqual(self.seen.read_text().strip(), "[]")
        lines = self.log.read_text().splitlines()
        self.assertEqual([l.split(" ")[:2] for l in lines], [["claude", ""], ["codex", "%7"]])

    def test_nothing_is_written_without_registration_or_pane(self):
        self.write("PreToolUse", "exit 0")
        self.bash()
        self.settings.unlink()
        self.bash()
        for command in ("/x/other-hook claude", '"%s" codex' % self.hook, '"%s"' % self.hook, "echo '"):
            self.conf(command=command)
            self.bash()
        self.conf(disableAllHooks=True)
        self.bash()
        self.assertEqual(self.wrote(), [])
        self.conf()
        with mock.patch.dict(os.environ):
            del os.environ["TMUX_PANE"]
            with mock.patch.object(base, "state_command") as asked:
                self.bash()
            asked.assert_not_called()
        self.assertEqual(self.wrote(), [])

    def test_registration_with_args(self):
        self.settings.write_text(json.dumps({"hooks": {"Stop": [{"hooks": [
            {"type": "command", "command": str(self.hook), "args": ["claude"]}]}]}}))
        self.bash()
        self.assertEqual([w[:2] for w in self.wrote()], [("codex", "%7")])

    def test_quoted_name_is_replaced_and_the_path_is_still_expanded(self):
        path = '"$HOME/dot files/agent-state-hook"'
        for last in ("claude", '"claude"', "'claude'", '"claude"  \n'):
            self.conf(command=path + " " + last)
            self.assertEqual(base.state_command("codex"), path + " codex", last)
            self.bash()
            self.assertEqual([w[:2] for w in self.wrote()], [("codex", "%7")], last)

    def test_pattern_set_by_the_user_also_looks_at_args(self):
        """args の形の登録は、ほかのフックと同じく、引数とも照合する。文字列の登録は、全体とだけ照合する。"""
        for entry, pattern, count in (({"command": str(self.hook), "args": ["claude"]}, "^claude$", 0),
                                      ({"command": str(self.hook), "args": ["claude"]}, "^codex$", 1),
                                      ({"command": self.command}, "^claude$", 1)):
            self.settings.write_text(json.dumps({"hooks": {"Stop": [{"hooks": [dict(entry, type="command")]}]}}))
            with mock.patch.dict(os.environ, {"AGY_BRIDGE_SKIP": pattern}):
                self.bash()
                self.assertEqual(len(base.claude_hooks("Stop", "")), count)
            self.assertEqual(len(self.wrote()), count, pattern)

    def test_pattern_set_by_the_user_still_excludes_it(self):
        self.conf()
        for pattern, count in (("agent-state-hook", 0), ("state", 0), ("other", 1), ("(", 1)):
            with mock.patch.dict(os.environ, {"AGY_BRIDGE_SKIP": pattern}), mock.patch("sys.stderr"):
                self.bash()
            self.assertEqual(len(self.wrote()), count, pattern)

    def test_slow_or_broken_state_hook_changes_nothing(self):
        deny = "cat >/dev/null; echo だめ >&2; exit 2"
        for body in ("#!/bin/sh\nsleep 30\n", "#!/bin/sh\necho x >&2; exit 2\n", "#!/no/such/shell\n"):
            self.hook.write_text(body)
            conf = {"hooks": {"PreToolUse": [{"hooks": [{"type": "command", "command": c} for c in (self.command, deny)]}]}}
            self.settings.write_text(json.dumps(conf))
            started = time.monotonic()
            with mock.patch.object(base, "STATE_BUDGET", 1):
                self.assertEqual(self.bash()["hookSpecificOutput"]["permissionDecision"], "deny")
                self.assertEqual(self.call("SessionStart"), {})
            self.assertLess(time.monotonic() - started, 5)

    def test_state_is_written_while_other_hooks_run(self):
        self.settings.write_text(json.dumps({"hooks": {"PreToolUse": [{"hooks": [
            {"type": "command", "command": c} for c in (self.command, 'cat >/dev/null; sleep 1; cp "%s" "%s"' % (
                self.log, self.seen))]}]}}))
        self.bash()
        self.assertTrue(self.seen.exists())         # ほかのフックが終わる前に書かれている


class StateRegisterTest(Case):
    def setUp(self):
        super().setUp()
        self.HOOK = str(self.tmp / "dotfiles" / "bin" / "agent-state-hook")
        Path(self.HOOK).parent.mkdir(parents=True)
        Path(self.HOOK).write_text("#!/bin/sh\n")
        Path(self.HOOK).chmod(0o755)
        self.cfg = self.tmp / ".codex"
        self.cfg.mkdir()
        self.path = self.cfg / "hooks.json"

    def entry(self, command, **kw):
        return dict({"type": "command", "command": command, "timeout": 5}, **kw)

    def register(self):
        with mock.patch("sys.stderr", io.StringIO()) as err:
            got = bridge.register(str(self.cfg))
        return got, json.loads(self.path.read_text())["hooks"], err.getvalue()

    def old(self):
        ours = self.entry(self.HOOK + " codex")
        hooks = {e: [{"hooks": [ours]}] for e in ("SessionStart", "SessionEnd", "PermissionRequest", *bridge.EVENTS)}
        hooks["Stop"].append({"hooks": [self.entry("mine")]})
        hooks["PreToolUse"] = [{"matcher": "Bash", "hooks": [self.entry("a"), ours, self.entry("b")]}]
        hooks["PreCompact"] = [{"hooks": [self.entry(c) for c in (
            self.HOOK + " claude", self.HOOK + " codex x", "env A=1 " + self.HOOK + " codex", "x-agent-state-hook codex")]}]
        return hooks

    def test_new_events_and_timeouts(self):
        self.path.write_text('{"hooks": {}}')
        got, hooks, err = self.register()
        self.assertEqual((got, err), ("written", ""))
        self.assertEqual({e: g[0]["hooks"][0]["timeout"] for e, g in hooks.items()}, {
            "PreToolUse": 90, "PostToolUse": 90, "UserPromptSubmit": 90, "Stop": 90,
            "SessionStart": 10, "PermissionRequest": 10, "SubagentStop": 10, "SessionEnd": 3, "Interrupt": 3})

    def replace(self):
        with mock.patch("sys.stderr", io.StringIO()) as err:
            got = bridge.replace_state_entries(str(self.cfg))
        return got, json.loads(self.path.read_text())["hooks"], err.getvalue()

    def test_nothing_to_remove_when_the_file_has_no_hooks(self):
        self.write("SessionStart", '"%s" claude' % self.HOOK)
        for text in ("{}", '{"hooks": null}', '{"hooks": {}}'):
            self.path.write_text(text)
            with mock.patch("sys.stderr", io.StringIO()) as err:
                self.assertEqual(bridge.replace_state_entries(str(self.cfg)), "unchanged", text)
            self.assertEqual((self.path.read_text(), err.getvalue()), (text, ""))

    def test_registering_keeps_every_existing_entry_in_place(self):
        """定期実行の経路。状態を書ける端末でも、信頼の記録が使う並びの番号を変えない。"""
        self.write("SessionStart", '"%s" claude' % self.HOOK)
        self.path.write_text(json.dumps({"hooks": self.old()}))
        conv = agent_convert.Convert(self.tmp)
        with mock.patch.object(conv, "manifest_blocks", return_value=""):
            conv.apply_hooks("codex", "codex_hook_bridge", None)
        self.assertEqual((len(conv.report["added"]), conv.report["errors"]), (1, []))
        hooks = json.loads(self.path.read_text())["hooks"]
        for event, groups in self.old().items():
            self.assertEqual(hooks[event][:len(groups)], groups, event)
        for event in (*bridge.EVENTS, *bridge.STATE_ONLY):
            self.assertEqual(len(hooks[event]), len(self.old().get(event, [])) + 1, event)
        self.assertEqual(self.register(), ("unchanged", hooks, ""))

    def test_separate_entries_are_removed_only_when_asked(self):
        self.write("SessionStart", '"%s" claude' % self.HOOK)
        self.path.write_text(json.dumps({"hooks": self.old()}))
        self.register()
        got, hooks, err = self.replace()
        self.assertEqual((got, err.count("\n"), "7 件外した" in err, "/hooks" in err), ("written", 1, True, True))
        commands = {e: [[h["command"] for h in g["hooks"]] for g in groups] for e, groups in hooks.items()}
        mine = [bridge.bridge_command()]
        self.assertEqual(commands["PreToolUse"], [["a", "b"], mine])
        self.assertEqual(commands["Stop"], [["mine"], mine])
        for event in ("SessionStart", "SessionEnd", "PermissionRequest", "SubagentStop", "PostToolUse", "UserPromptSubmit"):
            self.assertEqual(commands[event], [mine], event)
        self.assertEqual(hooks["PreCompact"], self.old()["PreCompact"])      # 形の違う物は残す
        self.assertEqual(hooks["PreToolUse"][0]["matcher"], "Bash")
        self.assertEqual(self.replace(), ("unchanged", hooks, ""))

    def test_separate_entries_stay_unless_the_registered_bridge_can_write(self):
        """登録が足りない・Claude Code の設定に登録が無い・読めない・利用者の式で除いている・版が古いか動かない。"""
        def refused(why):
            before = self.path.read_text()
            got, _, err = self.replace()
            self.assertEqual((got, err.count("\n"), why in err), ("refused", 1, True), err)
            self.assertEqual(self.path.read_text(), before)
        good = '"%s" claude' % self.HOOK
        self.write("SessionStart", good)
        self.path.write_text(json.dumps({"hooks": self.old()}))
        refused("登録されていないイベント")
        self.register()
        self.write("Stop", "x")
        refused("状態を書けない")
        self.settings.write_text("{")
        refused("状態を書けない")
        self.write("SessionStart", good)
        with mock.patch.dict(os.environ, {"AGY_BRIDGE_SKIP": "agent-state"}):
            refused("状態を書けない")
        registered = self.path.read_text()
        other = self.tmp / "clone" / "codex_hook_bridge.py"
        other.parent.mkdir()
        for body in ("print('{}')", "raise SystemExit(1)",          # 1 つ目は、引数を知らない前の版の答え
                     "print('{\"events\": [\"Stop\"], \"ready\": true}')"):
            other.write_text(body)
            self.path.write_text(registered.replace(bridge.bridge_command(), "%s %s" % (sys.executable, other)))
            refused("版だと確かめられない")

    def test_entries_stay_unless_the_script_can_run(self):
        """登録の文字列だけでなく、指しているスクリプトを確かめる。Claude Code の中では、書けないと答える。"""
        self.write("SessionStart", '"%s" claude' % self.HOOK)
        self.path.write_text(json.dumps({"hooks": self.old()}))
        self.register()
        plain, folder = self.tmp / "plain" / "agent-state-hook", self.tmp / "folder" / "agent-state-hook"
        plain.parent.mkdir()
        plain.write_text("#!/bin/sh\n")
        folder.mkdir(parents=True)
        for command, extra in (('"$HOME/gone/agent-state-hook" claude', {}), ("%s claude" % plain, {}),
                               ("%s claude" % folder, {}), ("'$HOME/dotfiles/bin/agent-state-hook' claude", {}),
                               ("%s claude" % os.path.relpath(self.HOOK), {}), ("agent-state-hook claude", {}),
                               ("$HOME/dotfiles/bin/agent-state-hook", {"args": ["claude"]})):
            self.write("SessionStart", command, **extra)
            before = self.path.read_text()
            with mock.patch.dict(os.environ, {"PATH": "/usr/bin:/bin"}):    # 本物の agent-state-hook が見えないように
                got, _, err = self.replace()
            self.assertEqual((got, "実行できない" in err, self.path.read_text() == before), ("refused", True, True), command)
        self.write("SessionStart", '"$HOME/dotfiles/bin/agent-state-hook" claude')
        with mock.patch.dict(os.environ, {"CLAUDECODE": "1"}):
            got, _, err = self.replace()
            self.assertEqual((got, "CLAUDECODE" in err, self.path.read_text() == before), ("refused", True, True))
        for command, extra, env in (('"$HOME/dotfiles/bin/agent-state-hook" claude', {}, {}),
                                    ("~/dotfiles/bin/agent-state-hook claude", {}, {}), (self.HOOK, {"args": ["claude"]}, {}),
                                    ("agent-state-hook claude", {}, {"PATH": "%s:%s" % (Path(self.HOOK).parent, os.environ["PATH"])})):
            self.write("SessionStart", command, **extra)
            with mock.patch.dict(os.environ, env):
                self.assertEqual(bridge.state_events()["why"], "", command)
        self.write("SessionStart", '"$HOME/dotfiles/bin/agent-state-hook" claude')
        self.assertEqual(self.replace()[0], "written")

    def test_codex_home_is_the_place_that_is_changed(self):
        self.write("SessionStart", '"%s" claude' % self.HOOK)
        other = self.tmp / "other" / "hooks.json"
        other.parent.mkdir()
        for path in (self.path, other):
            path.write_text(json.dumps({"hooks": self.old()}))
        before = self.path.read_text()
        with mock.patch.dict(os.environ, {"CODEX_HOME": str(other.parent), "TMUX_PANE": "%7"}), \
                mock.patch("sys.stderr", io.StringIO()) as err:
            self.assertEqual(bridge.register(), "written")
            self.assertTrue(bridge.state_entry_remains())
            self.assertEqual(bridge.replace_state_entries(), "written")
            self.assertFalse(bridge.state_entry_remains())
            self.assertIn(str(other), err.getvalue())
        self.assertEqual(self.path.read_text(), before)
        self.assertTrue(bridge.state_entry_remains())       # CODEX_HOME が無ければ ~/.codex
        with mock.patch.dict(os.environ, {"CODEX_HOME": str(self.tmp / "none")}):
            self.assertEqual(bridge.register(), "none")

    def test_replace_is_reached_from_the_command_line(self):
        self.write("SessionStart", '"%s" claude' % self.HOOK)
        self.path.write_text(json.dumps({"hooks": self.old()}))
        run = lambda *a: subprocess.run([sys.executable, bridge.__file__, *a], stdin=subprocess.DEVNULL,
                                        capture_output=True, text=True)
        p = run("--replace-state-entries")
        self.assertEqual((p.returncode, p.stdout), (1, "refused\n"))
        self.assertEqual(run("--register").stdout, "written\n")
        p = run("--replace-state-entries")
        self.assertEqual((p.returncode, p.stdout), (0, "written\n"))
        self.assertNotIn("agent-state-hook codex\"", json.dumps(json.loads(self.path.read_text())["hooks"]["Stop"]))

    def test_new_events_use_the_script_already_registered(self):
        other = self.tmp / "clone" / "codex_hook_bridge.py"
        other.parent.mkdir()
        other.write_text("")
        command = "%s %s" % (sys.executable, other)
        self.path.write_text(json.dumps({"hooks": {"Stop": [{"hooks": [self.entry(command)]}]}}))
        _, hooks, _ = self.register()
        self.assertEqual({h["command"] for groups in hooks.values() for g in groups for h in g["hooks"]}, {command})


class RegisterTest(Case):
    def test_appended_after_existing_hooks_once(self):
        cfg = self.tmp / ".codex"
        self.assertEqual(bridge.register(str(cfg)), "none")
        cfg.mkdir()
        path = cfg / "hooks.json"
        old = {"hooks": {e: [{"hooks": [{"type": "command", "command": "agent-state-hook codex"}]}]
                         for e in ("PreToolUse", "SessionStart", "Stop")}}
        path.write_text(json.dumps(old))
        self.assertEqual(bridge.register(str(cfg), dry_run=True), "written")
        self.assertEqual(json.loads(path.read_text()), old)
        self.assertEqual(bridge.register(str(cfg)), "written")
        new = json.loads(path.read_text())["hooks"]
        for event, groups in old["hooks"].items():
            self.assertEqual(new[event][:1], groups)
        for event in (*bridge.EVENTS, *bridge.STATE_ONLY):
            self.assertIn("codex_hook_bridge.py", new[event][-1]["hooks"][0]["command"])
        self.assertEqual(bridge.register(str(cfg)), "unchanged")

    def test_dry_run_creates_nothing(self):
        cfg = self.tmp / ".codex"
        cfg.mkdir()
        with mock.patch.dict(os.environ, {"HOME": str(self.tmp / "home")}):
            (self.tmp / "home").mkdir(exist_ok=True)
            before = sorted(self.tmp.rglob("*"))
            self.assertEqual(bridge.register(str(cfg), dry_run=True), "written")
            self.assertEqual(sorted(self.tmp.rglob("*")), before)

    @unittest.skipUnless(base.fcntl, "ロックの無い環境")
    def test_gives_up_on_a_held_lock_without_writing_later(self):
        cfg, spool = self.tmp / ".codex", self.tmp / "home" / ".claude-spool"
        cfg.mkdir()
        spool.mkdir(parents=True)
        with mock.patch.dict(os.environ, {"HOME": str(self.tmp / "home")}), mock.patch("sys.stderr"):
            with open(spool / ".hooks_apply.lock", "w") as held:
                base.fcntl.flock(held, base.fcntl.LOCK_EX)
                threads = threading.active_count()
                self.assertEqual(bridge.register(str(cfg), wait=0.3), "skipped")
                self.assertEqual(threading.active_count(), threads)     # 後で書くスレッドを残さない
            self.assertEqual(list(cfg.iterdir()), [])
            self.assertEqual(bridge.register(str(cfg), wait=0.3), "written")

    def test_only_the_bridge_itself_is_replaced(self):
        hand = ["python3 /custom/backup_codex_hook_bridge.py", "/x/log.sh codex_hook_bridge.py a", "echo 'x"]
        data = {"hooks": {"Stop": [{"hooks": [{"type": "command", "command": c} for c in hand]},
                                   {"hooks": [{"type": "command", "command": "python3 /old/codex_hook_bridge.py"}]}]}}
        got = [h["command"] for g in bridge.updated(data)["hooks"]["Stop"] for h in g["hooks"]]
        self.assertEqual(got, hand + [bridge.bridge_command()])

    def test_bridge_registered_from_another_place_is_kept_while_it_exists(self):
        cfg, other = self.tmp / ".codex", self.tmp / "my clone" / "codex_hook_bridge.py"
        cfg.mkdir()
        other.parent.mkdir()
        other.write_text("")
        quoted = "'%s'" % other

        def data(python):
            return {"hooks": {e: [{"hooks": [{"type": "command", "command": python + " " + quoted, "timeout": 90}]}]
                              for e in (*bridge.EVENTS, *bridge.STATE_ONLY)}}
        path = cfg / "hooks.json"
        path.write_text(json.dumps(data(sys.executable)))
        before = path.read_text()
        self.assertEqual(bridge.register(str(cfg)), "unchanged")
        self.assertEqual(path.read_text(), before)
        # Python だけが無くなったら、スクリプトの場所は変えずに Python を直す
        path.write_text(json.dumps(data("/gone/python3")))
        self.assertEqual(bridge.register(str(cfg)), "written")
        got = json.loads(path.read_text())["hooks"]["Stop"][0]["hooks"][0]["command"]
        self.assertTrue(got.endswith(" " + quoted) and not got.startswith("/gone"), got)
        # スクリプトが無くなったら、自分の場所に直す
        other.unlink()
        self.assertEqual(bridge.register(str(cfg)), "written")
        self.assertEqual(json.loads(path.read_text())["hooks"]["Stop"][0]["hooks"][0]["command"], bridge.bridge_command())

    def test_change_made_while_registering_is_kept(self):
        cfg = self.tmp / ".codex"
        cfg.mkdir()
        path = cfg / "hooks.json"
        path.write_text('{"hooks": {}}')
        real, left = bridge.updated, ["1 回だけ"]

        def edited_meanwhile(data):
            new = real(data)
            if left:
                left.pop()
                path.write_text(json.dumps({"hooks": {"Stop": [{"hooks": [{"type": "command", "command": "mine"}]}]}}))
            return new
        with mock.patch.object(bridge, "updated", edited_meanwhile):
            self.assertEqual(bridge.register(str(cfg)), "written")
        stop = json.loads(path.read_text())["hooks"]["Stop"]
        self.assertEqual((stop[0]["hooks"][0]["command"], len(stop)), ("mine", 2))
        self.assertEqual([p.name for p in cfg.iterdir()], ["hooks.json"])

    def acl(self, path, name):
        """名前を挙げた利用者 1 人に読むことを許す ACL を付ける。付けられない置き場なら飛ばす。"""
        rows = ((1, 6, 0xffffffff), (2, 4, 12345), (4, 4, 0xffffffff), (16, 4, 0xffffffff), (32, 0, 0xffffffff))
        try:
            os.setxattr(path, name, struct.pack("<I", 2) + b"".join(struct.pack("<HHI", *r) for r in rows))
        except (AttributeError, OSError):
            self.skipTest("ACL を付けられない置き場")

    def test_acl_and_group_are_kept(self):
        cfg, access = self.tmp / ".codex", "system.posix_acl_access"
        cfg.mkdir()
        path = cfg / "hooks.json"
        path.write_text('{"hooks": {}}')
        path.chmod(0o640)
        other = [g for g in os.getgroups() if g != os.getgid()] or [os.getgid()]
        os.chown(path, -1, other[0])
        self.acl(cfg, "system.posix_acl_default")       # フォルダから受け継ぐ ACL は、足さない
        self.assertEqual(bridge.register(str(cfg)), "written")
        self.assertEqual((path.stat().st_gid, path.stat().st_mode & 0o777), (other[0], 0o640))
        self.assertNotIn(access, os.listxattr(path))
        path.write_text('{"hooks": {}}')
        self.acl(path, access)                          # ファイルに付いた ACL は、そのまま残す
        before = os.getxattr(path, access)
        self.assertEqual(bridge.register(str(cfg)), "written")
        self.assertEqual(os.getxattr(path, access), before)

    def test_access_that_cannot_be_kept_stops_the_write(self):
        cfg = self.tmp / ".codex"
        cfg.mkdir()
        (cfg / "hooks.json").write_text('{"hooks": {}}')
        with mock.patch.object(base, "has_acl", return_value=None), mock.patch("sys.stderr"):
            self.assertEqual(bridge.register(str(cfg)), "skipped")
        self.assertEqual([(p.name, p.read_text()) for p in cfg.iterdir()], [("hooks.json", '{"hooks": {}}')])

    def test_broken_file_is_kept(self):
        cfg = self.tmp / ".codex"
        cfg.mkdir()
        (cfg / "hooks.json").write_text("{")
        with mock.patch("sys.stderr"):
            self.assertEqual(bridge.register(str(cfg)), "skipped")
        self.assertEqual((cfg / "hooks.json").read_text(), "{")


class SharedHooksTest(Case):
    """agy・Hermes・Codex の 3 つが使う claude_hooks の、if 条件とプラグイン。"""

    def test_if_condition(self):
        push, rm = "Bash(git push*)", "Bash(rm *)"
        for cond, command, want in (
                (push, "git push", "hit"), (push, "cd x && git push origin", "hit"), (push, "A=b git push", "hit"),
                (push, "timeout 30 git push", "hit"), (push, "a|git push", "hit"), (push, 'echo "$(git push)"', "unknown"),
                (push, "git status", "miss"), (push, "echo 'git push'", "miss"), (push, "echo a 2>&1; ls", "miss"),
                (push, "ls # git push", "miss"), (push, "echo $X", "unknown"), (push, "cat <<E\nx\nE", "unknown"),
                (push, 'echo "a', "unknown"), (push, "for i in 1; do git push; done", "unknown"),
                (rm, "echo $(rm -r x)", "hit"), (rm, "echo `rm x`", "unknown"), (rm, "rm", "hit"),
                (rm, "echo $(date)", "miss"), (rm, "rmdir x", "miss"), ("Bash(rm:*)", "rm x", "hit")):
            self.assertEqual(base.if_state(cond, "Bash", {"command": command}), want, (cond, command))
        self.assertEqual(base.if_state(push, "Edit", {}), "miss")
        self.assertIsNone(base.if_state("Edit(*.ts)", "Edit", {}))

    def test_if_condition_as_measured_on_claude_code(self):
        """Claude Code 2.1.358 で、if つきのフックが動いた形は "hit" か "unknown"、動かなかった形は "miss" になる。"""
        every, head, exact = ("Bash", "Bash(*)", "Bash()"), "Bash(echo hel*)", "Bash(echo hello)"
        sure = ("echo hello", '"echo" hello', 'echo "hello"', "A=1 echo hello", "true && echo hello", "echo  hello",
                "echo hello > /dev/null", 'echo hel"lo"', ">out echo hello", "2>&1 echo hello", "echo hello 2>&1")
        for command in sure + ("ec\\ho hello", '"echo hello"'):
            for cond in every:
                self.assertEqual(base.if_state(cond, "Bash", {"command": command}), "hit", (cond, command))
            for cond in (head, exact, "Bash( echo hello )", "Bash(echo hello *)", "Bash(echo hello:*)"):
                self.assertEqual(base.if_state(cond, "Bash", {"command": command}),
                                 "hit" if command in sure else "unknown", (cond, command))
        for cond, command, want in (
                (head, "echo hello there", "hit"), (exact, "echo hello there", "miss"),
                ("Bash(true && echo hello)", "true && echo hello", "miss"), ("Bash(printf)", "printf x", "miss"),
                ("Bash(echo a b*)", 'echo "a b"', "unknown"), ("Bash(echo a b*)", "echo 'a  b'", "unknown"),
                ('Bash(echo "hello")', 'echo "hello"', "hit"), ('Bash(echo "hello")', "echo hello", "miss"),
                (exact, "echo $(date)", "unknown"), ("Bash(*)", "echo 'a", "hit"),
                ("Bash(git push*)", '"git" push', "hit"), ("Bash(git push*)", 'git "push" origin', "hit"),
                ("Bash(git push*)", "echo 'git push'", "miss"), ("Bash(git push*)", "echo 2 > git", "miss")):
            self.assertEqual(base.if_state(cond, "Bash", {"command": command}), want, (cond, command))
        for cond in every + (exact,):
            self.assertEqual(base.if_state(cond, "Edit", {}), "miss")
        for cond in ("Bash(git * main)", "Bash(* --help *)", "Bash(find \\*)", "Bashful", 3):
            self.assertIsNone(base.if_state(cond, "Bash", {"command": "ls"}), cond)

    def test_if_condition_that_cannot_be_decided(self):
        """判定が確実でない書き方は "miss" にも "hit" にもしない。フックは動かし、その許可は採らない。"""
        rm, push = "Bash(rm *)", "Bash(git push*)"
        for command in ("echo a\\ #; ls", "echo $(true)#; ls", "echo `true`#; ls", "ec$(printf ho) x", "$(printf echo) x",
                        "ec$X x", "timeout $T ls", "$'ls' x", '$"ls" x', "echo ${x/ #/}; ls", "ls ${x:-1}", "ls$(true) x",
                        "sudo $X", "echo \0 x"):
            for cond in (rm, push, "Bash(git push)"):
                self.assertEqual(base.if_state(cond, "Bash", {"command": command}), "unknown", (cond, command))
        for cond, command, want in (
                (push, "git$(printf evil) push", "unknown"), (push, "git pu`x`sh", "unknown"),
                (push, "git$X push", "unknown"), (push, "git push $(x)", "hit"), (push, "git push $X", "hit"),
                (rm, "echo a\\ #; rm -rf x", "unknown"), (rm, "echo $(true)#; rm -rf x", "unknown"),
                (rm, "echo a\u00a0#; rm -rf x", "unknown"), (rm, "echo a # rm x", "miss"), (rm, "A=a\\ b rm x", "unknown"),
                (rm, 'A="a\\" b" rm x', "unknown"), (rm, "X=$(date); echo $X", "miss"), (rm, 'X="a $(date) b"', "unknown"),
                (rm, "X=$(rm y)", "hit"), (rm, "command -v git", "miss"), (rm, "echo ${HOME} $X", "miss"),
                # 条件に $ があるとき。文字が同じでも、展開した後が同じとは限らない
                ("Bash(echo $HOME*)", "echo $HOME/x", "unknown"), ("Bash(git $ARGS)", "git $ARGS", "unknown"),
                ("Bash(git $ARGS)", "ls; timeout 5 git $ARGS", "unknown"), ("Bash($CMD)", "$CMD", "unknown"),
                ("Bash($CMD x*)", "$CMD x y", "unknown"), ("Bash(git ${A}*)", 'git "${A}"', "unknown"),
                ("Bash(git $(x))", "git $(x)", "unknown"), ("Bash(echo '$X')", "echo '$X'", "hit"),
                ("Bash(git $ARGS)", "git status", "miss")):
            self.assertEqual(base.if_state(cond, "Bash", {"command": command}), want, (cond, command))

    def test_commands_that_cannot_be_read_for_sure_run_the_hook(self):
        """確実に読める書き方でなければ、条件と関係が無さそうに見えても "miss" にしない。"""
        for command in (
                'MSG="a b" git  push', 'MSG="a b" "git" push', "MSG='a b' git push", 'A=1 B="x" ls', 'X="a b"; echo $X',
                "echo \\>& rm -rf x", "echo \\<& rm -rf x", "echo a\\ b", "echo \\", "ls \\\n -la",
                "echo `echo \\`rm -rf x\\``", "echo `date`", 'echo "`date`"', 'echo "$(date)"', "echo $(ls; echo `x`)",
                "echo {a,b}", "{ ls; }", "(ls)", "! ls", "if ls; then ls; fi", "f() { ls; }", "cat <<E\nx\nE", "cat <<< x",
                "diff <(ls) x", "echo $((1+1))", "echo $[1]", 'echo "$((1))"', 'echo "${x:-1}"', "echo a;; ls", "echo $",
                "ls >", "ls > > x", "2<&-rm x", "ls 2>&-", "echo 'a", 'echo "a', "echo $(ls", 'echo "a\\$(ls)"', 'echo "a\\`"',
                "echo a\rls", "echo a\u3000b", "echo \x07", "/bin/r?", "r[m] x", "* x", '"" x', '"a b" x', "$X", "time ! ls"):
            self.assertEqual(base.if_state("Bash(zzz *)", "Bash", {"command": command}), "unknown", command)
        self.assertEqual(base.if_state("Bash(zzz *)", "Bash", {"command": "echo " + "$(" * 100000}), "unknown")

    def test_ordinary_commands_are_still_read(self):
        """ふだんの書き方が "unknown" ばかりにならない。どれも、関係の無い条件のフックは動かさない。"""
        for command in (
                "git status", "ls -la", "cd x && npm test", 'echo "a b" > f', "git diff --stat HEAD~1 | head -20",
                "git -C /a/b log --oneline -5", "git add -A && git commit -m 'fix: a (b) {c}; d'", 'git commit -m "it\'s done"',
                "npm run build 2>&1 | tail -5", "python3 -m unittest test_a &> out.log", "ls *.py [a-c]?.txt",
                'grep -rn "a\\|b\\.c" src/ --include=*.py', "find . -name '*.x' -o -name \"y\"", "find . -type f -exec wc -l {} +",
                "sed -n '1,20p' a.txt", "sed -i 's/a\\/b/c$/' f", "awk '{print $1}' f | sort | uniq -c", "echo $HOME/${USER} $?",
                "X=$(date +%s); echo $X", "cd $(git rev-parse --show-toplevel) && ls", "FOO=1 BAR=a/b make -j8",
                "sleep 5 & wait", "[ -f a ] && echo yes || echo no", "curl -s https://example.com/a?b=c -o /dev/null",
                "ls # 注釈 `x` (y)\npwd", "echo 日本語 > メモ.md", "ssh host 'cd /x && ls'", "docker run --rm -v $PWD:/w img",
                "timeout 60 make test", "sudo apt list", "ls | xargs echo", "sudo apt install -y a", "env A=1 make -j8","python3 -c 'print(\"a\")'", "a |& b; c", ""):
            self.assertEqual(base.if_state("Bash(zzz *)", "Bash", {"command": command}), "miss", command)

    def test_if_condition_behind_a_launcher(self):
        """Claude Code 2.1.358 で「Bash(printf *)」のフックが動いた形は、どれも "miss" にしない (2026-12-28 の実測)。"""
        hit = ("timeout 5", "timeout 1.5m", "nohup nice", "builtin", "nohup", "time", "command")
        unknown = ("/usr/bin/timeout 5", "echo a | xargs", "echo a | /usr/bin/xargs", "env", "env X=1", "/usr/bin/env",
                   "exec", "X=1 exec", "setsid", "taskset 1", "flock /tmp")
        # オプションが付いていれば、後ろに何があっても読めたことにしない
        options = ("timeout --signal=KILL 10", "timeout --kill-after=5 10", "timeout -k5 10", "timeout --foreground 10",
                   "timeout -v 10", "nice -n 5", "nice -n -5", "nice -5", "stdbuf -oL", "stdbuf -oL -eL",
                   "timeout -k 5 10", "timeout -s 9 10", "timeout --signal KILL 10", "timeout -- 10", "time -p", "time  -p",
                   "command -p", "nohup --", "echo a | xargs -n 1", "env -i", "env A=1 -i", "ionice -c 3", "sudo -n",
                   "chrt -b 0", "watch -n 1 -g", "time nice -n 5",
                   # Claude Code では動かなかった形。確実には読み取れないので、動かす側にする
                   "nice --adjustment 5", "nice --adjustment=5", "nice -n5", "stdbuf -o L", "stdbuf --output=L")
        for form in options:
            for cond in ("Bash(printf *)", "Bash(true *)", "Bash(true)", "Bash(tr*)"):
                self.assertEqual(base.if_state(cond, "Bash", {"command": form + " printf a"}), "unknown", (cond, form))
        for command in ("env --split-string='git push'", "env -S'git push'", "env -S 'git push'", "sudo --shell=x",
                        "flock /tmp --command='git push'", "flock /tmp -c'git push'", "xargs --max-args=1 git push"):
            self.assertEqual(base.if_state("Bash(git push*)", "Bash", {"command": command}), "unknown", command)
        for want, forms in (("hit", hit), ("unknown", unknown)):
            for form in forms:
                for cond, command in (("Bash(printf *)", "printf a"), ("Bash(git push*)", "git push"),
                                      ("Bash(git push)", "git push"), ("Bash(rm:*)", '"rm" -rf x'), ("Bash(gi*)", "git x")):
                    got = base.if_state(cond, "Bash", {"command": form + " " + command})
                    self.assertEqual(got, want, (cond, form))
                self.assertEqual(base.if_state("Bash(true *)", "Bash", {"command": form + " printf a"}), "miss", form)
        for command in ("/usr/bin/printf a", "echo printf a", "find . -exec printf {} +", "sudo ls -l", "command -v printf"):
            self.assertEqual(base.if_state("Bash(printf *)", "Bash", {"command": command}), "miss", command)
        self.assertEqual(base.if_state("Bash(:*)", "Bash", {"command": "sudo ls"}), "miss")

    def test_allow_is_not_taken_when_the_condition_is_uncertain(self):
        agy = {"hookEventName": "PreToolUse", "conversationId": "c", "workspacePaths": [str(self.tmp)],
               "cwd": str(self.tmp), "transcriptPath": ""}
        for cond, command, want in (("Bash(git push*)", "git push", "auto_approve"),
                                    ("Bash(git push*)", "git$(printf evil) push", "allow"),
                                    ("Bash(git $ARGS)", "git $ARGS", "allow")):
            self.write("PreToolUse", self.says("PreToolUse", permissionDecision="allow"), **{"if": cond})
            out = base.handle(dict(agy, toolCall={"name": "run_command", "args": {"CommandLine": command}}))
            self.assertEqual(out["decision"], want, command)

    def test_unsupported_if_is_reported_once(self):
        self.write("PreToolUse", "exit 2", "exit 2", **{"if": "Bash(git * main)"})
        with mock.patch("sys.stderr", io.StringIO()) as err, mock.patch.object(base, "UNSUPPORTED_IF", set()):
            self.assertEqual(self.bash("git push main"), {})
        self.assertEqual(err.getvalue().count("WARN: if 条件"), 1)
        self.assertIn("Bash(git * main)", err.getvalue())

    def test_if_hooks_run_only_when_matched(self):
        self.write("PreToolUse", "cat >/dev/null; echo だめ >&2; exit 2", matcher="Bash", **{"if": "Bash(git push*)"})
        self.assertEqual(self.bash("git status"), {})
        self.assertEqual(self.bash("git push")["hookSpecificOutput"]["permissionDecision"], "deny")
        self.write("PreToolUse", "exit 2", **{"if": "Edit(*.ts)"})
        self.assertEqual(self.bash("git push"), {})
        self.write("Stop", "exit 2", **{"if": "Bash(git push*)"})
        self.assertEqual(self.call("Stop"), {})

    def plugin(self, enabled=True, own=None):
        root = self.tmp / "plug"
        (root / "hooks").mkdir(parents=True, exist_ok=True)
        (root / ".claude-plugin").mkdir(exist_ok=True)

        def hooks(command):
            return {"UserPromptSubmit": [{"hooks": [{"type": "command", "command": "cat >/dev/null; " + command}]}]}
        (root / "hooks" / "hooks.json").write_text(json.dumps(
            {"hooks": hooks('cat "${CLAUDE_PLUGIN_ROOT}/t"; echo "$CLAUDE_PLUGIN_DATA"')}))
        (root / ".claude-plugin" / "plugin.json").write_text(json.dumps({"name": "p", "hooks": hooks("echo inline")}))
        (root / "t").write_text("プラグインの文\n")
        plugins = self.settings.parent / "plugins"
        plugins.mkdir(exist_ok=True)
        (plugins / "installed_plugins.json").write_text(json.dumps(
            {"plugins": {"p@m": [{"scope": "user", "installPath": str(root)}]}}))
        self.settings.write_text(json.dumps({"enabledPlugins": {"p@m": enabled}, "hooks": hooks(own) if own else {}}))
        return root

    def test_plugin_hooks(self):
        self.plugin()
        text = self.call("UserPromptSubmit", prompt="x")["hookSpecificOutput"]["additionalContext"]
        self.assertIn("プラグインの文\n%s" % (self.settings.parent / "plugins" / "data" / "p-m"), text)
        self.assertIn("inline", text)
        self.plugin(enabled=False)
        self.assertEqual(self.call("UserPromptSubmit", prompt="x"), {})

    def test_plugin_variables_as_measured_on_claude_code(self):
        """シェルの文字列は環境変数として読み、args の並びは置き換える (2.1.358 の実測。置き場所の名前に $ がある場合)。"""
        root = self.tmp / "$local" / "p"
        (root / "hooks").mkdir(parents=True)
        say = "cat >/dev/null; printf '%s\\n' "
        (root / "hooks" / "hooks.json").write_text(json.dumps({"hooks": {"UserPromptSubmit": [{"hooks": [
            {"type": "command", "command": say + 'double-"${CLAUDE_PLUGIN_ROOT}"'},
            {"type": "command", "command": say + "single-'${CLAUDE_PLUGIN_ROOT}'"},
            {"type": "command", "command": sys.executable,
             "args": ["-c", "import sys; print('args-' + sys.argv[1])", "${CLAUDE_PLUGIN_ROOT}"]}]}]}}))
        (self.settings.parent / "plugins").mkdir()
        (self.settings.parent / "plugins" / "installed_plugins.json").write_text(json.dumps(
            {"plugins": {"p@m": [{"scope": "user", "installPath": str(root)}]}}))
        self.settings.write_text(json.dumps({"enabledPlugins": {"p@m": True}}))
        text = self.call("UserPromptSubmit", prompt="x")["hookSpecificOutput"]["additionalContext"]
        self.assertEqual(text.split(), ["double-%s" % root, "single-${CLAUDE_PLUGIN_ROOT}", "args-%s" % root])

    def test_missing_plugin_script_is_not_a_decision(self):
        """プラグインの Python スクリプトが無いだけで、発言を止めたり、終わりを続行させたりしない。"""
        root = self.tmp / "$local" / "p"
        (root / "hooks").mkdir(parents=True)
        command = shlex.quote(sys.executable) + ' "%s/hooks/gone.py"'
        (root / "hooks" / "hooks.json").write_text(json.dumps({"hooks": {e: [{"hooks": [
            {"type": "command", "command": command % v} for v in ("${CLAUDE_PLUGIN_ROOT}", "$CLAUDE_PLUGIN_ROOT")]}]
            for e in ("UserPromptSubmit", "Stop")}}))
        (self.settings.parent / "plugins").mkdir()
        (self.settings.parent / "plugins" / "installed_plugins.json").write_text(json.dumps(
            {"plugins": {"p@m": [{"scope": "user", "installPath": str(root)}]}}))
        self.settings.write_text(json.dumps({"enabledPlugins": {"p@m": True}}))
        with mock.patch("sys.stderr"):
            self.assertEqual(self.call("UserPromptSubmit", prompt="x"), {})
            self.assertEqual(self.call("Stop"), {})
        # スクリプトが動いて出した終了コード 2 は、止める判定のまま
        (root / "hooks" / "gone.py").write_text("import sys; sys.exit('だめ' and 2)")
        self.assertEqual(self.call("UserPromptSubmit", prompt="x")["decision"], "block")

    def test_plugins_that_cannot_be_read_in_time_are_reported(self):
        self.write("Stop", "exit 2")
        release = threading.Event()
        self.addCleanup(release.set)
        for found, budget in ((lambda *a: release.wait(20) and [], 0.2), (mock.Mock(side_effect=OSError), 10)):
            with mock.patch.object(base, "plugin_groups", found), mock.patch.object(base, "SETTINGS_BUDGET", budget), \
                    mock.patch("sys.stderr", new_callable=io.StringIO) as err:
                self.assertEqual(len(base.hook_groups("Stop")), 1)      # 自分のフックは動かす
                self.assertRaises(base.Unreadable, base.hook_groups, "PreToolUse")
            self.assertEqual(err.getvalue().count("WARN: プラグインの一覧を"), 2)

    def test_unreadable_settings_stop_the_tool_in_each_bridge(self):
        """設定かプラグインの一覧があるのに読めなければ、道具だけを止める。置いていなければ、フックなしとして通す。"""
        agy = {"conversationId": "c", "cwd": str(self.tmp), "transcriptPath": ""}
        tools = {
            "codex": lambda: self.bash("ls").get("hookSpecificOutput", {}).get("permissionDecisionReason"),
            "agy": lambda: base.handle(dict(agy, hookEventName="PreToolUse", toolCall={
                "name": "run_command", "args": {"CommandLine": "ls"}})).get("reason"),
            "hermes": lambda: hermes.handle({"hook_event_name": "pre_tool_call", "cwd": str(self.tmp),
                                             "tool_name": "terminal", "tool_input": {"command": "ls"}}).get("message")}
        others = {
            "codex": lambda: self.call("UserPromptSubmit", prompt="x") or self.call("Stop"),
            "agy": lambda: base.handle(dict(agy, hookEventName="PreInvocation", invocationNum=0)),
            "hermes": lambda: hermes.handle({"hook_event_name": "pre_llm_call", "cwd": str(self.tmp), "extra": {}})}
        listed = self.settings.parent / "plugins" / "installed_plugins.json"
        listed.parent.mkdir()
        gone, on = self.tmp / "gone", '{"enabledPlugins": {"p@m": true}}'
        for settings, plugins, stopped in (
                ('{"hooks": {},}', None, True), ("", None, True), ("[]", None, True), ('{"hooks": ["x"]}', None, True),
                ('{"hooks": {"PreToolUse": 1}}', None, True), (gone, None, True),
                (on, "{", True), (on, '{"plugins": [1]}', True), (on, "[]", True), (on, gone, True),
                # 型の違う項目は、空や null でも「書いていない」とはみなさない
                (on, '{"plugins": []}', True), (on, '{"plugins": null}', True), (on, '{"plugins": {"p@m": {}}}', True),
                ('{"enabledPlugins": []}', None, True), ('{"enabledPlugins": null}', None, True),
                ('{"hooks": []}', None, True), ('{"hooks": null}', None, True),
                ('{"hooks": {"PreToolUse": {}}}', None, True), ('{"hooks": {"PreToolUse": ""}}', None, True),
                (on, "{}", False), (on, '{"version": 2}', False), ('{"hooks": {"PreToolUse": []}}', None, False),
                (None, None, False), ("{}", "{", False), (on, None, False), (on, '{"plugins": {}}', False),
                ('\ufeff{"hooks": {}}', None, False), ('{"disableAllHooks": true, "hooks": 1}', None, False)):
            for path, text in ((self.settings, settings), (listed, plugins)):
                path.unlink(missing_ok=True)
                if text is gone:
                    path.symlink_to(gone)       # リンクはあるのに、先が無い
                elif text is not None:
                    path.write_text(text, encoding="utf-8")
            for name in tools:
                with mock.patch("sys.stderr", new_callable=io.StringIO) as err:
                    self.assertEqual(tools[name](), base.UNSELECTED if stopped else None, (name, settings, plugins))
                    self.assertEqual("WARN" in err.getvalue(), stopped, (name, settings, plugins))
                    self.assertEqual(others[name](), {}, (name, settings, plugins))

    def test_settings_being_rewritten_are_read_again(self):
        """書き換えの途中 (空・書きかけ・リンク先が一瞬無い) に当たっても、読み直して止めない。続けて読めなければ止める。"""
        listed = self.settings.parent / "plugins" / "installed_plugins.json"
        listed.parent.mkdir()
        good = {self.settings: '{"enabledPlugins": {"p@m": true}, "hooks": {"PreToolUse": [{"hooks": []}]}}',
                listed: '{"plugins": {}}'}
        for path in good:
            for broken in ("", '{"hooks": {', None):
                for times, stopped in ((1, False), (2, False), (3, True)):
                    for p, text in good.items():
                        p.unlink(missing_ok=True)
                        p.write_text(text)
                    path.unlink()
                    path.symlink_to(self.tmp / "gone") if broken is None else path.write_text(broken)
                    waits = []

                    def sleep(seconds):
                        waits.append(seconds)
                        if len(waits) == times:
                            path.unlink()
                            path.write_text(good[path])
                    with mock.patch.object(base.time, "sleep", sleep), mock.patch("sys.stderr"):
                        case = (path.name, broken, times)
                        if stopped:
                            self.assertRaises(base.Unreadable, base.hook_groups, "PreToolUse")
                        else:
                            self.assertEqual(base.hook_groups("PreToolUse"), [({"hooks": []}, {})], case)
                    self.assertEqual(waits, [0.2] * min(times, 2), case)

    def test_text_that_starts_with_a_brace_is_added(self):
        """発言時のフックの出力のうち、文として足す物 (Claude Code 2.1.358 の実測)。"""
        logs = '{"level":"a"}\n{"level":"b"}'
        for out, want in (("{準備完了\n", ["{準備完了"]), (logs, [logs]), ("[文]", ["[文]"]), ("文", ["文"]),
                          ("{文}", []), ('{"a":"文",}', []), ("{文\n文}", []), ('{"x": "文"}', []), ('{"x": NaN}', []),
                          ('{"decision": "文"}', []), ("{}", []), (" { }\n", []), ("", []), (" \n", [])):
            self.assertEqual(base.prompt_decision([(0, out, "")]), ([], want), out)

    def plugins(self, **found):
        """プラグイン名を _at_ で書いた {名前: イベントの並び} を入れる。動いたフックは「名前 イベント」を seen に書く。"""
        installed = {}
        for n, (name, events) in enumerate(found.items()):
            name, root = name.replace("_at_", "@").replace("_", "-"), self.tmp / ("p%d" % n)
            (root / "hooks").mkdir(parents=True, exist_ok=True)
            (root / "hooks" / "hooks.json").write_text(json.dumps({"hooks": {e: [{"hooks": [
                {"type": "command", "command": "cat >/dev/null; echo '%s %s' >> \"%s\"" % (name, e, self.seen)}]}]
                for e in events}}))
            installed[name] = [{"scope": "user", "installPath": str(root)}]
        (self.settings.parent / "plugins").mkdir(exist_ok=True)
        (self.settings.parent / "plugins" / "installed_plugins.json").write_text(json.dumps({"plugins": installed}))
        self.settings.write_text(json.dumps({"enabledPlugins": dict.fromkeys(installed, True)}))

    def ran_in_each_bridge(self):
        """3 つの橋渡しで発言・Bash・終わりを 1 回ずつ起こし、動いたプラグインのフックを {ツール: 並び} で返す。"""
        agy = {"conversationId": "c", "workspacePaths": [str(self.tmp)], "cwd": str(self.tmp), "transcriptPath": ""}
        her = {"cwd": str(self.tmp)}        # 会話の番号が無ければ、記録は読まない
        calls = {
            "codex": lambda: (self.call("UserPromptSubmit", prompt="x"), self.bash("ls"), self.call("Stop")),
            "agy": lambda: [base.handle(dict(agy, **x)) for x in (
                {"hookEventName": "PreInvocation", "lastUserInput": "x", "invocationNum": 0},
                {"hookEventName": "PreToolUse", "toolCall": {"name": "run_command", "args": {"CommandLine": "ls"}}},
                {"hookEventName": "Stop"})],
            "hermes": lambda: [hermes.handle(dict(her, **x)) for x in (
                {"hook_event_name": "pre_llm_call", "extra": {"user_message": "x"}},
                {"hook_event_name": "pre_tool_call", "tool_name": "terminal",
                 "tool_input": {"command": "ls", "workdir": str(self.tmp)}},
                {"hook_event_name": "pre_verify", "extra": {"final_response": "済", "attempt": 0}})]}
        out = {}
        for tool, call in calls.items():
            self.seen.write_text("")
            call()
            out[tool] = sorted(self.seen.read_text().splitlines())
        return out

    def test_codex_plugin_hooks_do_not_run_in_any_bridge(self):
        three = ("codex", "agy", "hermes")
        self.plugins(codex_at_openai_codex=("SessionStart", "SessionEnd", "Stop"),
                     claude_guardrails_at_x=("UserPromptSubmit", "PreToolUse"))
        guard = ["claude-guardrails@x PreToolUse", "claude-guardrails@x UserPromptSubmit"]
        self.assertEqual(self.ran_in_each_bridge(), dict.fromkeys(three, guard))
        # 利用者が AGY_BRIDGE_SKIP を決めても、codex プラグインは除いたまま
        with mock.patch.dict(os.environ, {"AGY_BRIDGE_SKIP": "UserPromptSubmit"}):
            self.assertEqual(self.ran_in_each_bridge(), dict.fromkeys(three, guard[:1]))
        # 除く決まりが無ければ、3 つとも動く形であること
        with mock.patch.object(base, "SKIP_PLUGINS", ()):
            self.assertEqual(self.ran_in_each_bridge(), dict.fromkeys(three, guard + ["codex@openai-codex Stop"]))
        # 名前の一部が同じだけの、別のプラグインは動く
        self.plugins(codex_at_other=("Stop",), my_codex_at_openai_codex=("Stop",))
        self.assertEqual(self.ran_in_each_bridge(),
                         dict.fromkeys(three, ["codex@other Stop", "my-codex@openai-codex Stop"]))

    def test_broken_plugin_does_not_stop_own_hooks(self):
        """読めないファイルだけを飛ばし、plugin.json を読めないプラグインは全部飛ばす (Claude Code 2.1.358 の実測と同じ)。"""
        root = self.plugin(own="echo 自分の")
        default, manifest = root / "hooks" / "hooks.json", root / ".claude-plugin" / "plugin.json"
        good = default.read_text()
        group = lambda text: {"UserPromptSubmit": [{"hooks": [{"type": "command", "command": "echo " + text}]}]}
        (root / "ok.json").write_text(json.dumps({"hooks": group("追加")}))
        (root / "bad.json").write_text("{")

        def texts():
            with mock.patch("sys.stderr"):
                out = self.call("UserPromptSubmit", prompt="x")
            return out["hookSpecificOutput"]["additionalContext"].split("\n\n")
        default.write_text("{")
        self.assertEqual(texts(), ["自分の", "inline"])
        default.write_text(good)
        manifest.write_text('{"name": "p"}')
        only = texts()
        self.assertGreater(len(only), 1)
        for extra in ("./gone.json", "./bad.json", {"hooks": group("包んだ形")}, {"UserPromptSubmit": 1}):
            manifest.write_text(json.dumps({"name": "p", "hooks": extra}))
            self.assertEqual(texts(), only, extra)
        manifest.write_text(json.dumps({"name": "p", "hooks": ["./gone.json", "./ok.json"]}))
        self.assertEqual(texts(), only + ["追加"])
        manifest.write_text("{")
        self.assertEqual(texts(), ["自分の"])

    def test_agy_first_invocation_stands_in_for_the_prompt(self):
        self.write("UserPromptSubmit", 'cat > "%s"; echo 規律' % self.seen)
        agy = {"hookEventName": "PreInvocation", "conversationId": "c1", "workspacePaths": [str(self.tmp)],
               "transcriptPath": "", "lastUserInput": "発言", "invocationNum": 0}
        self.assertEqual(base.handle(agy), {"injectSteps": [{"systemMessage": {"systemMessage": "規律"}}]})
        got = json.loads(self.seen.read_text())
        self.assertEqual((got["hook_event_name"], got["prompt"]), ("UserPromptSubmit", "発言"))
        self.assertEqual(base.handle(dict(agy, invocationNum=1)), {})
        # 親の会話が起こした子の 1 回目は、利用者の発言ではない
        self.seen.unlink()
        self.assertEqual(base.handle(dict(agy, parentConversationId="c0")), {})
        self.assertFalse(self.seen.exists())
        self.assertTrue(base.handle(dict(agy, parentConversationId="", rootConversationId="c1")))
        self.write("UserPromptSubmit", "cat >/dev/null; echo だめ >&2; exit 2")
        self.assertEqual(base.handle(agy), {"injectSteps": [{"errorMessage": {"userMessage": "だめ"}}],
                                            "terminationBehavior": "terminate"})
        self.settings.write_text("{}")
        self.assertEqual(base.handle(agy), {})


if __name__ == "__main__":
    unittest.main()
