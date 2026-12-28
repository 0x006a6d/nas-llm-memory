"""Muse 収集経路の検査(DB・NAS不要)。

sender.spool_muse() は一時の受け取りフォルダに対して、
parsers.parse_muse() は sender が作るスプール形式に対して検査する。
実行: python3 -m unittest discover tests
"""
import importlib.util
import json
import os
import shutil
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "nas" / "ingest"))

import parsers  # noqa: E402

CHAT = "11111111-2222-3333-4444-555555555555"

# 実物の conversation.md と同じ並び(見出し・Chat ID・source の見出し・時刻の行・引用の本文)
SAMPLE = f"""# Main chat

Chat ID: {CHAT}

## [source:59] user [NEW]

2026-12-27T05:18:31Z (UTC) · message_id: `aaaa-1`

> これは何
> [The user attached a photo: workspace/user/files/x.jpg. Open it with `muse.read`.]

## [source:60] assistant [NEW]

2026-12-27T05:18:33Z (UTC) · message_id: `assistant-msg-bbbb-2`

> 一行目
>
> ## [source:99] user
> - Detail: `~/memory/topics/a.md`

## [source:61] user

2026-12-27T05:31:57Z (UTC) · message_id: `cccc-3`

> 了解
"""


def load_sender(home: Path):
    """HOMEを一時ディレクトリに向けてsender.pyをロードする(SPOOL等がHOME依存)。"""
    with mock.patch.dict(os.environ, {"HOME": str(home)}):
        spec = importlib.util.spec_from_file_location(
            "sender_under_test", ROOT / "terminal" / "hooks" / "sender.py")
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
    return mod


def payload(text, **kw):
    p = {"device": "muse", "kind": "transcript", "agent": "muse",
         "session_id": None, "project_dir": "/home/hatch", "transcript": text}
    p.update(kw)
    return p


class ParseMuse(unittest.TestCase):
    def test_rows(self):
        rows = parsers.parse_muse(payload(SAMPLE), 7)
        self.assertEqual([r["message_uuid"] for r in rows],
                         ["aaaa-1", "assistant-msg-bbbb-2", "cccc-3"])
        self.assertEqual([r["role"] for r in rows], ["user", "assistant", "user"])
        self.assertTrue(all(r["session_id"] == f"muse:{CHAT}" for r in rows))
        self.assertTrue(all(r["agent"] == "muse" and r["payload_id"] == 7 for r in rows))
        self.assertEqual(rows[0]["ts"], "2026-12-27T05:18:31Z")
        self.assertEqual(rows[0]["project_key"], "home-muse")
        self.assertEqual(rows[2]["content"], "了解")

    def test_quote_is_stripped_and_kept_whole(self):
        rows = parsers.parse_muse(payload(SAMPLE), 1)
        self.assertEqual(
            rows[0]["content"],
            "これは何\n[The user attached a photo: workspace/user/files/x.jpg. "
            "Open it with `muse.read`.]")
        # 引用の中の見出しに見える行は本文のまま(次の発言として切らない)
        self.assertEqual(
            rows[1]["content"],
            "一行目\n\n## [source:99] user\n- Detail: `~/memory/topics/a.md`")

    def test_two_chats_in_one_file(self):
        other = SAMPLE.replace(CHAT, "side-chat-1").replace("aaaa-1", "zzzz-9")
        rows = parsers.parse_muse(payload(SAMPLE + "\n" + other), 1)
        self.assertEqual(len(rows), 6)
        self.assertEqual({r["session_id"] for r in rows},
                         {f"muse:{CHAT}", "muse:side-chat-1"})

    def test_unknown_role_is_system(self):
        text = SAMPLE.replace("## [source:61] user", "## [source:61] tool")
        rows = parsers.parse_muse(payload(text), 1)
        self.assertEqual(rows[2]["role"], "system")

    def test_without_message_id_gets_stable_id(self):
        text = SAMPLE.replace(" · message_id: `cccc-3`", "")
        a = parsers.parse_muse(payload(text), 1)
        b = parsers.parse_muse(payload(text), 2)
        self.assertTrue(a[2]["message_uuid"].startswith("h-"))
        self.assertEqual(a[2]["message_uuid"], b[2]["message_uuid"])
        self.assertNotEqual(a[2]["message_uuid"], a[0]["message_uuid"])

    def test_unreadable_timestamp_is_skipped_with_warning(self):
        # 読めた発言は返し、読めなかった件数を warning に入れる(ingest が parse_error に残す)
        for bad in ("", "2026-12-27T05:31:57Z (UTC) · message_id: `cccc-3` · edited\n"):
            text = SAMPLE.replace(
                "2026-12-27T05:31:57Z (UTC) · message_id: `cccc-3`\n", bad)
            rows = parsers.parse_muse(payload(text), 1)
            self.assertEqual([r["message_uuid"] for r in rows],
                             ["aaaa-1", "assistant-msg-bbbb-2"])
            self.assertIn("1 件", rows.warning)
        self.assertIsNone(parsers.parse_muse(payload(SAMPLE), 1).warning)
        # 全角の数字の時刻も、読めない発言として扱う
        rows = parsers.parse_muse(
            payload(SAMPLE.replace("2026-12-27T05:31:57Z", "２０２６-12-27T05:31:57Z")), 1)
        self.assertEqual(len(rows), 2)
        self.assertIn("1 件", rows.warning)
        # 発言の中に引用でない行があれば、取り込まずに warning を付ける
        rows = parsers.parse_muse(payload(SAMPLE.replace("> 了解", "> 了解\n引用でない行")), 1)
        self.assertEqual(rows[2]["content"], "了解")
        self.assertIn("1 行", rows.warning)
        # 形は合っていても日付として成り立たない時刻は、読めない発言として扱う
        for bad in ("2026-13-27T05:31:57Z", "2026-02-30T05:31:57Z", "2026-12-27T25:31:57Z"):
            rows = parsers.parse_muse(
                payload(SAMPLE.replace("2026-12-27T05:31:57Z", bad)), 1)
            self.assertEqual(len(rows), 2)
            self.assertIn("1 件", rows.warning)
        # 本文の無い発言は、落としても失うものが無いので数えない
        empty = SAMPLE + "\n## [source:62] user\n"
        self.assertIsNone(parsers.parse_muse(payload(empty), 1).warning)

    def test_chat_id_falls_back_to_payload(self):
        text = SAMPLE.replace(f"Chat ID: {CHAT}\n", "")
        rows = parsers.parse_muse(payload(text, session_id="from-payload"), 1)
        self.assertEqual(rows[0]["session_id"], "muse:from-payload")

    def test_second_chat_without_id_does_not_inherit(self):
        second = SAMPLE.replace(f"Chat ID: {CHAT}\n", "").replace("aaaa-1", "eeee-5") \
            .replace("bbbb-2", "ffff-6").replace("cccc-3", "gggg-7")
        rows = parsers.parse_muse(payload(SAMPLE + "\n" + second, session_id=CHAT), 1)
        self.assertEqual([r["session_id"] for r in rows],
                         [f"muse:{CHAT}"] * 3 + ["muse:unknown"] * 3)
        third = SAMPLE.replace(CHAT, "other-chat").replace("aaaa-1", "hhhh-8")
        rows = parsers.parse_muse(payload(SAMPLE + "\n" + second + "\n" + third), 1)
        self.assertEqual(rows[-1]["session_id"], "muse:other-chat")

    def test_only_quoted_lines_are_body(self):
        text = (f"# Main chat\n\nChat ID: {CHAT}\n\n## [source:1] user\n\n"
                "2026-12-27T05:18:31Z (UTC) · message_id: `p-1`\n\n"
                "> # 引用の中の見出し\n> 本文\n引用でない行\n\n"
                "## [source:2] user\n\n2026-12-27T05:19:00Z (UTC) · message_id: `p-2`\n\n"
                "引用の無い発言\n")
        rows = parsers.parse_muse(payload(text), 1)
        self.assertEqual([r["message_uuid"] for r in rows], ["p-1"])
        self.assertEqual(rows[0]["content"], "# 引用の中の見出し\n本文")

    def test_mask_keeps_structure(self):
        # 改行をまたいで次の行の先頭を潰すマスクでも、見出しと引用の記号は残る
        import re
        rx = re.compile(r"(?i)(password\s*[=:]\s*)[^\s]+")
        mask = lambda t: rx.sub(lambda m: m.group(1) + "[X]", t)  # noqa: E731
        text = SAMPLE.replace("> これは何", "> Password:\n> hunter2").replace(
            "> 一行目", "> 一行目\n> password:")
        # そのままかけると、値は残り、引用の記号が潰れる
        self.assertIn("hunter2", mask(text))
        self.assertIn("\n[X]\n", mask(text))
        masked = parsers.muse_mask_transcript(text, mask)
        self.assertNotIn("hunter2", masked)
        rows = parsers.parse_muse(payload(masked), 1)
        self.assertEqual([r["message_uuid"] for r in rows],
                         ["aaaa-1", "assistant-msg-bbbb-2", "cccc-3"])
        self.assertTrue(rows[0]["content"].startswith("Password:\n[X]"))
        # 引用になっていない複数行も、ひとかたまりでかける(区切りの行は巻き込まない)
        pem = re.compile(r"-----BEGIN KEY-----[\s\S]*?-----END KEY-----")
        loose = SAMPLE + "\n-----BEGIN KEY-----\nAAAA\nBBBB\n-----END KEY-----\n\n## [source:62] user\n"
        out = parsers.muse_mask_transcript(loose, lambda t: pem.sub("[PEM]", t))
        self.assertNotIn("AAAA", out)
        self.assertIn("[PEM]", out)
        self.assertIn("\n## [source:62] user\n", out)
        tail = SAMPLE + "\npassword:\n## [source:62] user\n\n2026-12-27T06:00:00Z (UTC) · message_id: `x`\n\n> 次\n"
        out = parsers.muse_mask_transcript(tail, mask)
        self.assertEqual(len(parsers.parse_muse(payload(out), 1)), 4)
        # 1つの発言の引用が空行で分かれていても、つないでかける
        split = SAMPLE.replace("> これは何", "> Password:\n\n> hunter2")
        out = parsers.muse_mask_transcript(split, mask)
        self.assertNotIn("hunter2", out)
        self.assertNotIn("hunter2", parsers.parse_muse(payload(out), 1)[0]["content"])
        # 発言の途中に時刻の形の行があっても、前後の引用をつないでかける(パーサと同じ単位)
        mid = SAMPLE.replace("> これは何", "> Password:\n2026-12-29T00:00:00Z (UTC)\n> hunter2")
        out = parsers.muse_mask_transcript(mid, mask)
        self.assertNotIn("hunter2", out)
        self.assertIn("\n2026-12-29T00:00:00Z (UTC)\n", out)
        self.assertNotIn("hunter2", parsers.parse_muse(payload(out), 1)[0]["content"])
        # ID がパターンに合っても、別の発言と同じ ID にしない
        ids = SAMPLE.replace("aaaa-1", "password=one").replace("cccc-3", "password=two")
        ids = ids.replace(CHAT, "password=chat")
        # ID の位置がパターンに合うときは、元の ID から決まる別の名前に替える(秘密の形を残さない)
        out = parsers.muse_mask_transcript(ids, mask)
        self.assertNotIn("password=one", out)
        self.assertNotIn("password=chat", out)
        rows = parsers.parse_muse(payload(out), 1)
        self.assertEqual(len({r["message_uuid"] for r in rows}), 3)
        self.assertTrue(rows[0]["message_uuid"].startswith("redacted-"))
        self.assertEqual(rows[1]["message_uuid"], "assistant-msg-bbbb-2")
        self.assertTrue(rows[0]["session_id"].startswith("muse:redacted-"))
        self.assertEqual(out, parsers.muse_mask_transcript(ids, mask))
        # かけるものが無ければ、文は変わらない
        self.assertEqual(parsers.muse_mask_transcript(SAMPLE, lambda t: t), SAMPLE)
        self.assertEqual(parsers.muse_mask_transcript(SAMPLE.replace("\n", "\r\n"), lambda t: t),
                         SAMPLE.replace("\n", "\r\n"))

    def test_other_section_ends_the_turn(self):
        # 発言ではない節の引用は、前の発言に足さない(最初の発言の前にあるものも取り込まない)
        summary = "## Summary of the earlier part\n\n> 前の部分の要約\n\n"
        text = SAMPLE.replace("## [source:59] user [NEW]", summary + "## [source:59] user [NEW]")
        text += "\n" + summary
        rows = parsers.parse_muse(payload(text), 1)
        self.assertEqual([r["message_uuid"] for r in rows],
                         ["aaaa-1", "assistant-msg-bbbb-2", "cccc-3"])
        self.assertEqual(rows[2]["content"], "了解")
        self.assertIsNone(rows.warning)

    def test_conversation_without_heading_does_not_lend_its_chat_id(self):
        turn = ("## [source:1] user\n\n2026-12-27T05:00:0{n}Z (UTC) · message_id: `{i}`\n\n> {i}\n\n")
        text = ("Chat ID: AAA\n\n" + turn.format(n=1, i="a-1")
                + "# 別の会話\n\n" + turn.format(n=2, i="b-1"))
        rows = parsers.parse_muse(payload(text), 1)
        self.assertEqual([r["session_id"] for r in rows], ["muse:AAA", "muse:unknown"])
        self.assertIn("Chat ID の分からない発言が 1 件", rows.warning)
        # 先頭が見出しのときは、送られてきた session_id を使う
        rows = parsers.parse_muse({**payload("# 会話\n\n" + turn.format(n=1, i="a-1")),
                                   "session_id": "ZZZ"}, 1)
        self.assertEqual(rows[0]["session_id"], "muse:ZZZ")
        self.assertIsNone(rows.warning)

    def test_nothing_readable_leaves_a_warning(self):
        text = SAMPLE.replace("## [source:", "## [src:")
        rows = parsers.parse_muse(payload(text), 1)
        self.assertEqual(rows, [])
        self.assertIn("1件も読めません", rows.warning)
        self.assertIsNone(parsers.parse_muse(payload("# Main chat\n\nChat ID: x\n"), 1).warning)

    def test_empty_and_nul(self):
        self.assertEqual(parsers.parse_muse(payload(""), 1), [])
        self.assertEqual(parsers.parse_muse(payload("# Main chat\n\nChat ID: x\n"), 1), [])
        rows = parsers.parse_muse(payload(SAMPLE.replace("了解", "了\x00解")), 1)
        self.assertEqual(rows[2]["content"], "了解")

    def test_crlf(self):
        rows = parsers.parse_muse(payload(SAMPLE.replace("\n", "\r\n")), 1)
        self.assertEqual(len(rows), 3)
        self.assertEqual(rows[2]["content"], "了解")


class SpoolMuse(unittest.TestCase):
    def setUp(self):
        self.home = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.home, True)
        self.sender = load_sender(self.home)
        self.spool = self.home / ".claude-spool"
        self.inbox = self.spool / "muse" / "in"
        self.conf = self.home / "conf"
        self.conf.mkdir()
        self.sender.CONFIG_DIR = self.conf

    def write(self, rel, text, age=600):
        f = self.inbox / rel
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text(text, encoding="utf-8")
        t = time.time() - age
        os.utime(f, (t, t))
        return f

    def run_scan(self, later=0):
        # 前の回が置いたファイルを消してから走らせ、この回が置いた分だけを返す
        for old in (self.spool / "pending").glob("*.json"):
            old.unlink()
        with mock.patch.object(self.sender.time, "time",
                               return_value=time.time() + later):
            self.sender.spool_muse()
        out = []
        for f in sorted((self.spool / "pending").glob("*.json")):
            out.append(json.loads(f.read_text(encoding="utf-8")))
        return out

    def test_no_inbox_does_nothing(self):
        self.sender.spool_muse()
        self.assertFalse((self.spool / "pending").exists())

    def test_index_is_staged_for_muse(self):
        src = self.conf / "memory" / "general" / "index.md"
        src.parent.mkdir(parents=True)
        src.write_text("# General index\n", encoding="utf-8")
        self.sender.spool_muse()                      # muse のフォルダが無い端末では写さない
        self.assertFalse((self.spool / "muse").exists())
        (self.spool / "muse").mkdir(parents=True)
        self.sender.spool_muse()
        dst = self.spool / "muse" / "out" / "index.md"
        self.assertEqual(dst.read_text(encoding="utf-8"), "# General index\n")
        before = dst.stat().st_mtime_ns
        self.sender.spool_muse()                      # 同じ中身なら書き直さない
        self.assertEqual(dst.stat().st_mtime_ns, before)
        src.write_text("# General index\n- a\n", encoding="utf-8")
        self.sender.spool_muse()
        self.assertEqual(dst.read_text(encoding="utf-8"), "# General index\n- a\n")
        self.assertEqual([f.name for f in dst.parent.iterdir()], ["index.md"])

    def test_conversation_is_spooled_once_and_removed(self):
        f = self.write("conversations/self_improvement/1-a/conversation.md", SAMPLE)
        got = self.run_scan(later=120)
        self.assertEqual(len(got), 1)
        p = got[0]
        self.assertEqual((p["kind"], p["agent"], p["device"]),
                         ("transcript", "muse", "muse"))
        self.assertEqual(p["session_id"], CHAT)
        self.assertEqual(p["project_dir"], "/home/hatch")
        self.assertEqual(len(parsers.parse_muse(p, 1)), 3)
        self.assertFalse(f.exists())
        # Muse 側に残っている間は同じ中身が別の名前でも届く。二度は送らない
        g = self.write("conversations/proactivity/2-b/conversation.md", SAMPLE)
        self.assertEqual(self.run_scan(later=120), [])
        self.assertFalse(g.exists())

    def test_chat_id_is_taken_from_first_chat_only(self):
        no_id = SAMPLE.replace(f"Chat ID: {CHAT}\n", "")
        later = SAMPLE.replace(CHAT, "later-chat").replace("aaaa-1", "eeee-5")
        self.write("conversations/a/conversation.md", no_id + "\n" + later)
        got = self.run_scan(later=120)
        self.assertIsNone(got[0]["session_id"])
        rows = parsers.parse_muse(got[0], 1)
        self.assertEqual(rows[0]["session_id"], "muse:unknown")
        self.assertEqual(rows[-1]["session_id"], "muse:later-chat")

    def test_turns_before_the_only_heading_do_not_take_its_chat_id(self):
        loose = ("## [source:1] user\n\n2026-12-27T05:00:00Z (UTC) · message_id: `z-0`\n\n> 前\n\n")
        self.write("conversations/a/conversation.md", loose + SAMPLE)
        got = self.run_scan(later=120)
        self.assertIsNone(got[0]["session_id"])
        rows = parsers.parse_muse(got[0], 1)
        self.assertEqual(rows[0]["session_id"], "muse:unknown")
        self.assertEqual(rows[1]["session_id"], f"muse:{CHAT}")

    def test_changed_conversation_is_sent_again(self):
        self.write("conversations/a/conversation.md", SAMPLE)
        first = self.run_scan(later=120)
        self.write("conversations/a/conversation.md", SAMPLE + "\n## [source:62] user\n\n"
                   "2026-12-27T06:00:00Z (UTC) · message_id: `dddd-4`\n\n> 追加\n")
        got = self.run_scan(later=120)
        self.assertEqual(len(got), 1)
        self.assertNotEqual(got[0]["event_id"], first[0]["event_id"])

    def test_fresh_file_waits(self):
        f = self.write("conversations/a/conversation.md", SAMPLE, age=0)
        self.assertEqual(self.run_scan(), [])
        self.assertTrue(f.exists())
        # mtime が古くても、置かれた直後(ctime が新しい)なら待つ
        g = self.write("conversations/b/conversation.md", SAMPLE.replace("了解", "別"), age=600)
        self.assertEqual(self.run_scan(), [])
        self.assertTrue(g.exists())
        self.assertEqual(len(self.run_scan(later=120)), 2)

    def test_partial_and_hidden_are_ignored(self):
        self.write("conversations/a/.conversation.md.Ab12Cd", SAMPLE)
        self.write("conversations/.hidden/conversation.md", SAMPLE)
        self.write("conversations/a/notes.txt", "x")
        self.assertEqual(self.run_scan(later=120), [])

    def test_memory_is_sent_when_changed(self):
        self.write("memory/MEMORY.md", "# MEMORY.md\n")
        self.write("memory/memory/topics/a.md", "a\n")
        self.write("memory/memory/people/avatars/x.jpg", "bin")
        got = self.run_scan(later=120)
        self.assertEqual(sorted(p["file_path"] for p in got),
                         ["/home/hatch/MEMORY.md", "/home/hatch/memory/topics/a.md"])
        self.assertTrue(all(p["kind"] == "auto_memory" and p["agent"] == "muse"
                            and p["device"] == "muse" for p in got))
        self.assertTrue((self.inbox / "memory/MEMORY.md").exists())
        # 変わっていなければ送らない
        self.assertEqual(self.run_scan(later=120), [])
        self.write("memory/MEMORY.md", "# MEMORY.md\n\n## Facts\n", age=300)
        got = self.run_scan(later=120)
        self.assertEqual([p["file_path"] for p in got], ["/home/hatch/MEMORY.md"])

    def test_excluded_project_sends_nothing(self):
        (self.conf / "sync-exclude.txt").write_text("home-muse\n", encoding="utf-8")
        f = self.write("conversations/a/conversation.md", SAMPLE)
        self.write("memory/MEMORY.md", "x\n")
        src = self.conf / "memory" / "general" / "index.md"
        src.parent.mkdir(parents=True)
        src.write_text("# General index\n", encoding="utf-8")
        self.assertEqual(self.run_scan(later=120), [])
        self.assertTrue(f.exists())
        self.assertFalse((self.spool / "muse" / "out" / "index.md").exists())   # 索引も配らない

    def test_oversize_is_skipped(self):
        self.sender.MUSE_MAX_BYTES = 10
        f = self.write("conversations/a/conversation.md", SAMPLE)
        m = self.write("memory/MEMORY.md", "x" * 20)
        self.assertEqual(self.run_scan(later=120), [])
        # 会話は黙って残さず rejected/ へ移して理由を残す。記憶は残す
        self.assertFalse(f.exists())
        moved = self.spool / "rejected" / "muse-conversations_a_conversation.md"
        self.assertEqual(moved.read_text(encoding="utf-8"), SAMPLE)
        self.assertIn("too large", (self.spool / "rejected.log").read_text(encoding="utf-8"))
        self.assertTrue(m.exists())

    def test_file_grown_after_check_is_not_sent_cut(self):
        f = self.write("conversations/a/conversation.md", SAMPLE)
        self.sender.MUSE_MAX_BYTES = len(SAMPLE.encode("utf-8")) + 10
        st = os.stat(f, follow_symlinks=False)
        self.assertEqual(self.sender._muse_read(f, st), SAMPLE.encode("utf-8"))
        with open(f, "a", encoding="utf-8") as fh:      # 確かめた後に、上限を超えるまで伸びる
            fh.write("> " + "x" * 50 + "\n")
        with self.assertRaises(OSError):
            self.sender._muse_read(f, st)

    def test_symlink_is_not_followed(self):
        target = self.home / "secret.md"
        target.write_text(SAMPLE, encoding="utf-8")
        t = time.time() - 600
        os.utime(target, (t, t))
        d = self.inbox / "conversations" / "a"
        d.mkdir(parents=True)
        (d / "conversation.md").symlink_to(target)
        self.assertEqual(self.run_scan(later=120), [])
        self.assertTrue(target.exists())

    def old_file(self, path, text=SAMPLE):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
        t = time.time() - 600
        os.utime(path, (t, t))
        return path

    def test_linked_folder_is_not_followed(self):
        outside = self.old_file(self.home / "elsewhere" / "conversation.md")
        self.old_file(self.home / "elsewhere" / "MEMORY.md", "x\n")
        for sub in ("conversations", "memory"):
            (self.inbox / sub).mkdir(parents=True)
            (self.inbox / sub / "linked").symlink_to(self.home / "elsewhere")
        self.assertEqual(self.run_scan(later=120), [])
        self.assertTrue(outside.exists())

    def test_linked_top_folder_is_not_read(self):
        outside = self.old_file(self.home / "elsewhere" / "conversation.md")
        self.inbox.mkdir(parents=True)
        (self.inbox / "conversations").symlink_to(self.home / "elsewhere")
        self.assertEqual(self.run_scan(later=120), [])
        self.assertTrue(outside.exists())

    def test_linked_inbox_is_not_read(self):
        outside = self.old_file(self.home / "elsewhere" / "conversations" / "conversation.md")
        (self.spool / "muse").mkdir(parents=True)
        self.inbox.symlink_to(self.home / "elsewhere")
        self.assertEqual(self.run_scan(later=120), [])
        self.assertTrue(outside.exists())

    def test_index_is_not_written_through_links(self):
        src = self.conf / "memory" / "general" / "index.md"
        src.parent.mkdir(parents=True)
        src.write_text("# General index\n", encoding="utf-8")
        victim = self.home / "victim.txt"
        victim.write_text("keep\n", encoding="utf-8")
        out = self.spool / "muse" / "out"
        out.mkdir(parents=True)
        (out / ".index.md.tmp").symlink_to(victim)
        self.sender.spool_muse()
        self.assertEqual(victim.read_text(encoding="utf-8"), "keep\n")
        self.assertEqual((out / "index.md").read_text(encoding="utf-8"), "# General index\n")
        # 置いてある index.md が同じ大きさのリンクや名前付きパイプでも、たどらず・待たずに置き直す
        dst = out / "index.md"
        same = self.home / "same.txt"
        same.write_text("# General index\n", encoding="utf-8")
        dst.unlink()
        dst.symlink_to(same)
        self.sender.spool_muse()
        self.assertFalse(dst.is_symlink())
        dst.unlink()
        os.mkfifo(dst)
        self.sender.spool_muse()
        self.assertEqual(dst.read_text(encoding="utf-8"), "# General index\n")
        # out そのものがリンクなら、その先には書かない
        shutil.rmtree(out)
        other = self.home / "other"
        other.mkdir()
        out.symlink_to(other)
        self.sender.spool_muse()
        self.assertEqual(list(other.iterdir()), [])

    def test_name_that_is_not_utf8_is_skipped(self):
        d = self.inbox / "conversations" / "a"
        d.mkdir(parents=True)
        bad = os.fsdecode(os.fsencode(str(d)) + b"/\xff-conversation.md")
        with open(bad, "w", encoding="utf-8") as fh:
            fh.write(SAMPLE)
        mem = self.inbox / "memory"
        mem.mkdir(parents=True)
        with open(os.fsdecode(os.fsencode(str(mem)) + b"/\xff.md"), "w", encoding="utf-8") as fh:
            fh.write("x\n")
        t = time.time() - 600
        for q in (bad, os.fsdecode(os.fsencode(str(mem)) + b"/\xff.md")):
            os.utime(q, (t, t))
        ok = self.write("conversations/b/conversation.md", SAMPLE)
        self.write("memory/z.md", "z\n")
        got = self.run_scan(later=120)
        self.assertEqual(sorted(p["kind"] for p in got), ["auto_memory", "transcript"])
        self.assertFalse(ok.exists())
        self.assertTrue(os.path.exists(bad))
        self.assertTrue((self.spool / "muse-sent.jsonl").exists())

    def test_file_replaced_just_before_removal_is_kept(self):
        f = self.write("conversations/a/conversation.md", SAMPLE)
        newer = SAMPLE.replace("了解", "了解しました")
        real = os.rename

        def arrive_then_rename(src, dst, *a, **kw):
            if str(dst).endswith("muse-claim.md"):
                tmp = f.with_name(".conversation.md.tmp")      # 同期が新しい物を置く
                tmp.write_text(newer, encoding="utf-8")
                real(tmp, f)
            return real(src, dst, *a, **kw)

        with mock.patch.object(os, "rename", arrive_then_rename):
            got = self.run_scan(later=120)
        self.assertEqual(len(got), 1)
        self.assertEqual(f.read_text(encoding="utf-8"), newer)   # 読んでいない物は消さない
        self.assertFalse((self.spool / "muse-claim.md").exists())
        got = self.run_scan(later=300)
        self.assertIn("了解しました", got[-1]["transcript"])
        self.assertFalse(f.exists())

    def test_claimed_link_is_not_put_back(self):
        self.spool.mkdir(parents=True, exist_ok=True)
        outside = self.spool / "outside.md"
        outside.write_text(SAMPLE, encoding="utf-8")
        conv = self.inbox / "conversations"
        conv.mkdir(parents=True, exist_ok=True)
        claim = self.spool / "muse-claim.md"
        os.symlink(outside, claim)
        self.sender._muse_return(claim, conv / "x.md", conv)
        self.assertFalse(os.path.lexists(claim))
        self.assertEqual(list(conv.iterdir()), [])
        self.assertTrue(outside.exists())

    def test_leftover_claim_is_not_written_through_a_linked_inbox(self):
        self.spool.mkdir(parents=True, exist_ok=True)
        outside = self.spool / "elsewhere"
        outside.mkdir()
        self.inbox.mkdir(parents=True, exist_ok=True)
        os.symlink(outside, self.inbox / "conversations")
        claim = self.spool / "muse-claim.md"
        claim.write_text(SAMPLE, encoding="utf-8")
        self.run_scan(later=120)
        self.assertEqual(list(outside.iterdir()), [])
        self.assertTrue(claim.exists())

    def test_leftover_claim_is_read_again(self):
        self.write("conversations/a/keep.md", "x")
        (self.spool / "muse-claim.md").write_text(SAMPLE, encoding="utf-8")
        t = time.time() - 600
        os.utime(self.spool / "muse-claim.md", (t, t))
        got = self.run_scan(later=120)
        self.assertFalse((self.spool / "muse-claim.md").exists())
        self.assertTrue(any(SAMPLE == p.get("transcript") for p in got))
        self.assertEqual(list((self.inbox / "conversations").glob("returned-*.md")), [])

    def test_nul_is_removed_before_sending(self):
        self.write("conversations/a/conversation.md", SAMPLE.replace("了解", "了\x00解"))
        self.write("memory/MEMORY.md", "a\x00b\n")
        got = self.run_scan(later=120)
        self.assertEqual(len(got), 2)
        self.assertFalse(any("\x00" in json.dumps(p, ensure_ascii=False) for p in got))
        self.assertFalse(any("\\u0000" in json.dumps(p) for p in got))

    def test_fifo_swapped_in_is_not_waited_on(self):
        f = self.write("conversations/a/conversation.md", SAMPLE)
        st = os.stat(f, follow_symlinks=False)
        f.unlink()
        os.mkfifo(f)
        with self.assertRaises(OSError):
            self.sender._muse_read(f, st)

    def test_file_swapped_for_link_before_open_is_not_read(self):
        secret = self.old_file(self.home / "secret.md")
        f = self.write("conversations/a/conversation.md", SAMPLE)
        m = self.write("memory/MEMORY.md", "x\n")
        real = os.stat
        swapped = set()

        def stat_then_swap(path, *a, **kw):
            st = real(path, *a, **kw)
            p = Path(os.fspath(path))
            if p in (f, m) and p not in swapped and kw.get("follow_symlinks") is False:
                swapped.add(p)        # 確かめた直後に、同じ名前をリンクに差し替える
                p.unlink()
                p.symlink_to(secret)
            return st

        with mock.patch.object(self.sender.os, "stat", stat_then_swap):
            got = self.run_scan(later=120)
        self.assertEqual(swapped, {f, m})
        self.assertEqual(got, [])
        self.assertTrue(secret.exists())

    def test_file_replaced_while_reading_is_kept(self):
        f = self.write("conversations/a/conversation.md", SAMPLE)
        newer = SAMPLE.replace("了解", "差し替え後")
        real = self.sender._muse_read

        def read_then_replace(path, st):
            data = real(path, st)
            if path == f:
                # Muse 側の rsync と同じく、別のファイルを作って名前を付け替える
                tmp = f.with_name(".conversation.md.Ab12Cd")
                tmp.write_text(newer, encoding="utf-8")
                tmp.rename(f)
            return data

        with mock.patch.object(self.sender, "_muse_read", read_then_replace):
            got = self.run_scan(later=120)
        self.assertEqual(len(got), 1)
        self.assertTrue(f.exists())
        got = self.run_scan(later=240)
        self.assertEqual(len(got), 1)
        self.assertIn("差し替え後", got[0]["transcript"])
        self.assertFalse(f.exists())


if __name__ == "__main__":
    unittest.main()
