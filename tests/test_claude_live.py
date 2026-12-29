"""開いたままの Claude Code の会話を、sender が増えた分だけ送る経路の検査(DB・NAS不要)。

実行: python3 -m unittest discover tests
"""
import importlib.util
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
HOOKS = ROOT / "terminal" / "hooks"
sys.path.insert(0, str(ROOT / "nas" / "ingest"))
from parsers import parse_transcript  # noqa: E402

SID = "11111111-2222-3333-4444-555555555555"
# 秘密情報の検査に、本物の鍵と間違われないように分けて書く
BEGIN, END = (f"-----{w} PRIVATE " + "KEY-----" for w in ("BEGIN", "END"))
IMAGE = "iVBORw0KGgo" + "A" * 4000


def turn(n, content="本文"):
    return json.dumps({"type": "user", "uuid": f"u-{n}", "sessionId": SID,
                       "timestamp": "2026-12-29T00:00:00Z",
                       "message": {"role": "user", "content": content}}, ensure_ascii=False)


class LiveCase(unittest.TestCase):
    def setUp(self):
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        self.home = Path(d.name)
        self.spool = self.home / ".claude-spool"
        self.work = self.home / "work"
        self.work.mkdir()
        self.file = self.home / "talk.jsonl"
        with mock.patch.dict(os.environ, {"HOME": str(self.home)}), \
                mock.patch.object(sys, "path", [str(HOOKS), *sys.path]):
            spec = importlib.util.spec_from_file_location("sender_live", HOOKS / "sender.py")
            self.mod = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(self.mod)
        self.mod.CONFIG_DIR = self.home       # sync-exclude.txt をここに置く

    def hook(self, *args, **env):
        base = {k: v for k, v in os.environ.items()
                if k not in ("NAS_MEMORY_DISABLE", "CLAUDE_SPOOL_SKIP")}
        subprocess.run(
            [sys.executable, str(HOOKS / "spool_write.py"), *args], check=True,
            input=json.dumps({"session_id": SID, "transcript_path": str(self.file),
                              "cwd": str(self.work)}),
            text=True, env={**base, "HOME": str(self.home), **env})

    def marked(self):
        return (self.spool / "claude-live" / f"{SID}.json").exists()

    def write(self, *lines, end="\n"):
        with open(self.file, "a", encoding="utf-8") as h:
            h.write("\n".join(lines) + end)

    def payloads(self):
        return [json.loads(p.read_text("utf-8"))
                for p in sorted((self.spool / "pending").glob("*.json"))]

    def uuids(self):
        return [r["message_uuid"] for p in self.payloads() for r in parse_transcript(p, 1)]

    def test_open_session_is_sent_without_session_end(self):
        self.hook("--start")
        self.write(turn(1), turn(2))
        self.mod.spool_claude()
        self.assertEqual(self.uuids(), ["u-1", "u-2"])

    def test_only_new_lines_are_sent_next_time(self):
        self.hook("--start")
        self.write(turn(1))
        self.mod.spool_claude()
        self.mod.spool_claude()
        self.assertEqual(len(self.payloads()), 1)
        self.write(turn(2))
        self.mod.spool_claude()
        self.assertEqual(self.uuids(), ["u-1", "u-2"])
        self.assertEqual(len(self.payloads()), 2)

    def test_unfinished_line_waits(self):
        self.hook("--start")
        whole = turn(2)
        self.write(turn(1), whole[:20], end="")
        self.mod.spool_claude()
        self.assertEqual(self.uuids(), ["u-1"])
        self.write(whole[20:])
        self.mod.spool_claude()
        self.assertEqual(self.uuids(), ["u-1", "u-2"])

    def test_session_without_mark_is_not_sent(self):
        self.write(turn(1))
        self.mod.spool_claude()
        self.assertFalse((self.spool / "pending").exists())

    def test_batch_session_gets_no_mark(self):
        self.hook("--start", CLAUDE_SPOOL_SKIP="1")
        self.assertFalse(self.marked())

    def test_session_disabled_once_is_never_sent(self):
        self.hook("--start")
        self.write(turn(1))
        self.hook("--start", NAS_MEMORY_DISABLE="1")
        self.write(turn(2))
        self.mod.spool_claude()
        self.hook("--start")
        self.write(turn(3))
        self.mod.spool_claude()
        self.hook()                                  # 普通に終了しても書き出さない
        self.assertEqual(self.payloads(), [])

    def test_batch_run_on_a_marked_session_stops_it(self):
        self.hook("--start")
        self.write(turn(1))
        self.hook("--start", CLAUDE_SPOOL_SKIP="1")
        self.mod.spool_claude()
        self.assertEqual(self.payloads(), [])

    def test_lines_written_after_measuring_wait(self):
        self.hook("--start")
        self.write(turn(1))
        size = self.file.stat().st_size
        self.write(turn(2))
        got = list(self.mod._claude_chunks(self.file, 0, size))
        self.assertEqual([(a, b) for a, b, _ in got], [(0, size)])

    def test_only_turns_are_sent(self):
        self.hook("--start")
        self.write(turn(1), json.dumps({"type": "last-prompt", "lastPrompt": "控えの本文"}))
        self.mod.spool_claude()
        self.assertNotIn("控えの本文", self.payloads()[0]["transcript"])

    def test_words_typed_while_working_are_sent(self):
        self.hook("--start")
        self.write(json.dumps({"type": "attachment", "uuid": "q-1", "attachment": {
            "type": "queued_command", "prompt": "作業中の発言"}}, ensure_ascii=False),
            json.dumps({"type": "attachment", "attachment": {"type": "file", "x": "別の控え"}},
                       ensure_ascii=False))
        self.mod.spool_claude()
        sent = self.payloads()[0]["transcript"]
        self.assertIn("作業中の発言", sent)
        self.assertNotIn("別の控え", sent)

    def test_sender_looks_up_a_missing_remote(self):
        subprocess.run(["git", "init", "-q", str(self.work)], check=True)
        self.hook("--start")
        subprocess.run(["git", "-C", str(self.work), "remote", "add", "origin",
                        "https://example.com/a/b.git"], check=True)
        (self.home / "sync-exclude.txt").write_text("example.com/a/b\n", encoding="utf-8")
        self.write(turn(1))
        self.mod.spool_claude()
        self.assertEqual(self.payloads(), [])

    def test_broken_mark_falls_back_to_session_end(self):
        self.hook("--start")
        self.write(turn(1))
        (self.spool / "claude-live" / f"{SID}.json").write_text("", encoding="utf-8")
        self.hook()
        self.assertEqual(self.uuids(), ["u-1"])

    def test_project_stays_where_the_session_began(self):
        self.hook("--start")
        first, self.work = str(self.work), self.home / "other"
        self.work.mkdir()
        self.hook("--start")
        self.write(turn(1))
        self.mod.spool_claude()
        self.assertEqual(self.payloads()[0]["project_dir"], first)

    def test_excluded_repository_is_found_by_its_remote(self):
        repo = self.home / "repo"
        repo.mkdir()
        subprocess.run(["git", "init", "-q", str(repo)], check=True)
        subprocess.run(["git", "-C", str(repo), "remote", "add", "origin",
                        "https://example.com/a/b.git"], check=True)
        (self.home / "sync-exclude.txt").write_text("example.com/a/b\n", encoding="utf-8")
        self.hook("--start")
        self.write(turn(1), json.dumps({**json.loads(turn(2)), "cwd": str(repo)}))
        self.mod.spool_claude()
        self.assertEqual(self.uuids(), ["u-1"])

    def test_last_line_without_newline_is_sent_after_the_session_stops(self):
        self.hook("--start")
        self.write(turn(1), turn(2), end="")
        self.mod.spool_claude()
        self.assertEqual(self.uuids(), ["u-1"])
        old = time.time() - 7200
        os.utime(self.file, (old, old))
        self.mod.spool_claude()
        self.assertEqual(self.uuids(), ["u-1", "u-2"])
        self.write("", turn(3))
        self.mod.spool_claude()
        self.assertEqual(self.uuids(), ["u-1", "u-2", "u-3"])

    def test_session_disabled_from_the_beginning(self):
        self.hook("--start", NAS_MEMORY_DISABLE="1")
        self.write(turn(1))
        self.mod.spool_claude()
        self.assertEqual(self.payloads(), [])

    def test_lines_written_in_an_excluded_folder_are_not_sent(self):
        (self.home / "sync-exclude.txt").write_text("/secret/**\n", encoding="utf-8")
        self.hook("--start")
        inside = json.dumps({**json.loads(turn(2)), "cwd": "/secret/x"})
        self.write(turn(1), inside, turn(3))
        self.mod.spool_claude()
        self.assertEqual(self.uuids(), ["u-1", "u-3"])

    def test_excluded_folder_is_not_sent(self):
        (self.home / "sync-exclude.txt").write_text(f"{self.work}/**\n", encoding="utf-8")
        self.hook("--start")
        self.write(turn(1))
        self.mod.spool_claude()
        self.assertEqual(self.payloads(), [])

    def test_session_end_skips_marked_and_writes_unmarked(self):
        self.write(turn(1))
        self.hook()
        self.assertEqual(self.uuids(), ["u-1"])
        self.hook("--start")
        self.hook()
        self.assertEqual(len(self.payloads()), 1)

    def test_images_are_dropped_and_text_is_kept(self):
        img = {"type": "image", "source": {"type": "base64", "media_type": "image/png",
                                           "data": IMAGE}}
        self.hook("--start")
        self.write(turn(1, [{"type": "tool_result", "content": [
            {"type": "text", "text": "撮った画面"}, img]}, {"type": "text", "text": "見て"}]))
        self.mod.spool_claude()
        sent = self.payloads()[0]["transcript"]
        self.assertNotIn(IMAGE, sent)
        self.assertIn("data_sha256", sent)
        content = parse_transcript(self.payloads()[0], 1)[0]["content"]
        self.assertIn("撮った画面", content)
        self.assertIn("見て", content)

    def test_only_image_shapes_are_dropped(self):
        words = "hello world " * 100
        self.hook("--start")
        self.write(turn(1, [
            {"type": "tool_use", "name": "x", "input": {"data": words, "base64": words}},
            {"type": "image", "source": {"type": "base64", "data": "c2hvcnQ="}},
            {"type": "text", "text": '"base64"'}]))
        self.mod.spool_claude()
        sent = self.payloads()[0]["transcript"]
        self.assertEqual(sent.count(words), 2)
        self.assertNotIn("c2hvcnQ=", sent)

    def test_nul_from_a_crash_is_removed(self):
        self.hook("--start")
        self.write(turn(1), "\0" * 2871, "\0\0" + turn(2))
        self.mod.spool_claude()
        self.assertEqual(self.uuids(), ["u-1", "u-2"])
        self.assertNotIn("\0", self.payloads()[0]["transcript"])

    def test_large_session_is_split_in_order(self):
        self.hook("--start")
        self.write(*[turn(n, "あ" * 100) for n in range(30)])
        self.mod.CLAUDE_CHUNK_BYTES = 1000
        self.mod.spool_claude()
        self.assertGreater(len(self.payloads()), 5)
        self.assertEqual(self.uuids(), [f"u-{n}" for n in range(30)])
        ids = [p["event_id"] for p in self.payloads()]
        self.assertEqual(len(set(ids)), len(ids))
        self.assertLessEqual(max(map(len, ids)), 100)       # raw_payloads.event_id の上限

    def test_private_key_is_not_cut(self):
        self.hook("--start")
        self.write(turn(1, "x" * 300), turn(2, BEGIN + "k" * 300),
                   turn(3, "k" * 300), turn(4, END))
        self.mod.CLAUDE_CHUNK_BYTES = 900
        self.mod.spool_claude()
        self.assertTrue(any("BEGIN" in p["transcript"] and "END PRIVATE" in p["transcript"]
                            for p in self.payloads()))

    def test_unclosed_private_key_waits_for_the_rest(self):
        self.hook("--start")
        self.write(turn(1), turn(2, BEGIN + "kkk"))
        self.mod.spool_claude()
        self.assertEqual(self.uuids(), ["u-1"])
        self.write(turn(3, "kkk" + END))
        self.mod.spool_claude()
        self.assertEqual(self.uuids(), ["u-1", "u-2", "u-3"])
        last = self.payloads()[-1]["transcript"]
        self.assertIn("BEGIN PRIVATE", last)
        self.assertIn("END PRIVATE", last)

    def test_unclosed_private_key_is_sent_after_the_session_stops(self):
        self.hook("--start")
        self.write(turn(1, BEGIN + " という文字列の話"))
        old = time.time() - 7200
        os.utime(self.file, (old, old))
        self.mod.spool_claude()
        self.assertEqual(self.uuids(), ["u-1"])

    def test_rewritten_or_moved_file_is_sent_from_the_top(self):
        self.hook("--start")
        self.write(turn(1), turn(2))
        self.mod.spool_claude()
        self.file.write_text("\n".join(turn(n) for n in (3, 4, 5)) + "\n", encoding="utf-8")
        self.mod.spool_claude()
        self.assertEqual(sorted(self.uuids()), [f"u-{n}" for n in (1, 2, 3, 4, 5)])
        self.file = self.home / "moved.jsonl"
        self.write(*[turn(n) for n in (6, 7, 8, 9)])
        self.hook("--start")
        self.mod.spool_claude()
        self.assertEqual(sorted(self.uuids()), [f"u-{n}" for n in range(1, 10)])

    def test_one_broken_session_does_not_stop_the_rest(self):
        self.hook("--start")
        self.write(turn(1))
        (self.spool / "claude-live" / "0-broken.json").write_text("{}", encoding="utf-8")
        self.mod.spool_claude()
        self.assertEqual(self.uuids(), ["u-1"])
        self.assertIn("0-broken", (self.spool / "hook_errors.log").read_text("utf-8"))

    def test_shrunk_file_is_sent_again(self):
        self.hook("--start")
        self.write(turn(1), turn(2))
        self.mod.spool_claude()
        self.file.write_text(turn(3) + "\n", encoding="utf-8")
        self.mod.spool_claude()
        self.assertIn("u-3", self.uuids())

    def test_mark_of_a_missing_file_is_kept_while_new(self):
        self.hook("--start")
        self.mod.spool_claude()
        self.assertTrue(self.marked())
        old = time.time() - 91 * 86400
        os.utime(self.spool / "claude-live" / f"{SID}.json", (old, old))
        self.mod.spool_claude()
        self.assertFalse(self.marked())

    def test_remote_is_looked_up_again_when_it_was_missing(self):
        subprocess.run(["git", "init", "-q", str(self.work)], check=True)
        self.hook("--start")
        subprocess.run(["git", "-C", str(self.work), "remote", "add", "origin",
                        "https://example.com/a/b.git"], check=True)
        self.hook("--start")
        self.write(turn(1))
        self.mod.spool_claude()
        self.assertEqual(self.payloads()[0]["git_remote_url"], "https://example.com/a/b.git")

    def test_session_end_writes_a_file_the_mark_does_not_point_to(self):
        self.hook("--start")
        self.file = self.home / "other.jsonl"
        self.write(turn(1))
        self.hook()
        self.assertEqual(self.uuids(), ["u-1"])

    def test_backfill_puts_marks_and_respects_off(self):
        folder = self.home / ".claude" / "projects" / "p"
        folder.mkdir(parents=True)
        for sid in ("aaa", "bbb"):
            line = {**json.loads(turn(sid)), "sessionId": sid, "cwd": str(self.work)}
            (folder / f"{sid}.jsonl").write_text(json.dumps(line) + "\n", encoding="utf-8")
        live = self.spool / "claude-live"
        live.mkdir(parents=True)
        (live / "bbb.off").touch()
        for _ in range(2):
            subprocess.run(["bash", str(ROOT / "terminal" / "setup" / "backfill-claude.sh")],
                           check=True, capture_output=True,
                           env={**os.environ, "HOME": str(self.home)})
            self.mod.spool_claude()
        self.assertEqual(self.uuids(), ["u-aaa"])

    def test_parts_of_one_session_are_one_group(self):
        a, b = (self.mod._group(f"claude-{SID}-{n:012d}-{n + 5:012d}-{n:012x}.json") for n in (0, 5))
        self.assertEqual(a, f"claude-{SID}")
        self.assertEqual(a, b)


if __name__ == "__main__":
    unittest.main()
