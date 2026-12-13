"""agy (Antigravity CLI) 収集経路の検査(DB・NAS不要)。

sender.spool_agy() は一時HOMEに実物と同じ配置の会話記録と会話DBを作って、
parsers.parse_agy() は sender が作るスプール形式に対して検査する。
実行: python3 -m unittest discover tests
"""
import contextlib
import importlib.util
import json
import os
import shutil
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "nas" / "ingest"))

import parsers  # noqa: E402

CONV = "e4005ab3-3c8c-43e2-8e58-e6cd1ef81de6"
# 会話DBの外側のフィールド25(起動のしかた): タグ 25<<3|0 = 200 の varint は c8 01
LAUNCH_INTERACTIVE = b"\xc8\x01\x01"
LAUNCH_PRINT = b"\xc8\x01\x02"


def load_sender(home: Path):
    with mock.patch.dict(os.environ, {"HOME": str(home)}):
        spec = importlib.util.spec_from_file_location(
            "sender_agy_under_test", ROOT / "terminal" / "hooks" / "sender.py")
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
    return mod


def varint(n: int) -> bytes:
    """protobuf の長さの varint。"""
    out = bytearray()
    while True:
        b = n & 0x7F
        n >>= 7
        if n:
            out.append(b | 0x80)
        else:
            out.append(b)
            return bytes(out)


def nest(uri: bytes, tail: bytes = b"") -> bytes:
    """実物と同じ形: 外側のフィールド1 → 内側のフィールド1 → URI。"""
    inner = b"\x0a" + varint(len(uri)) + uri + tail
    return b"\x0a" + varint(len(inner)) + inner


def steps():
    """実物の transcript_full.jsonl と同じ形の step 列。"""
    return [
        {"step_index": 0, "source": "USER_EXPLICIT", "type": "USER_INPUT", "status": "DONE",
         "created_at": "2026-12-06T14:38:40Z",
         "content": "<USER_REQUEST>\nこれはどういうことなの？\n</USER_REQUEST>"},
        {"step_index": 1, "source": "MODEL", "type": "PLANNER_RESPONSE", "status": "DONE",
         "created_at": "2026-12-06T14:38:50Z", "model": "gemini-4-carbon-medium",
         "thinking": "考えている途中", "tool_calls": [
             {"name": "run_command", "args": {"CommandLine": "echo hi"}}]},
        {"step_index": 2, "source": "MODEL", "type": "GENERIC", "status": "RUNNING",
         "created_at": "2026-12-06T14:39:15Z",
         "content": "Tool is running as a background task"},
        {"step_index": 3, "source": "SYSTEM", "type": "ERROR_MESSAGE", "status": "DONE",
         "created_at": "2026-12-06T14:39:20Z", "content": "Error: model output error"},
        {"step_index": 4, "source": "MODEL", "type": "GENERIC", "status": "ERROR",
         "created_at": "2026-12-06T14:39:30Z", "content": "Created At: x",
         "error": "quota exceeded"},
        {"step_index": 5, "source": "MODEL", "type": "PLANNER_RESPONSE", "status": "DONE",
         "created_at": "2026-12-06T14:40:00Z", "model": "gemini-4-carbon-medium",
         "content": "答えです。\u2028続き"},
        {"step_index": 6, "source": "SYSTEM", "type": "SYSTEM_MESSAGE", "status": "DONE",
         "created_at": "2026-12-06T14:40:10Z",
         "content": "<SYSTEM_MESSAGE>\n[Message] timestamp=2026-12-06T14:40:10Z "
                    f"sender={CONV}/task-2 priority=MESSAGE_PRIORITY_HIGH "
                    "content=Task finished with result:\nfin\n</SYSTEM_MESSAGE>"},
        {"step_index": 7, "source": "SYSTEM", "type": "SYSTEM_MESSAGE", "status": "DONE",
         "created_at": "2026-12-06T14:40:20Z",
         "content": "<SYSTEM_MESSAGE>\n[Message] timestamp=2026-12-06T14:40:20Z "
                    "sender=8a0df9eb-c1e4-4db9-a4e9-9188f2786878 priority=MESSAGE_PRIORITY_HIGH "
                    "content=Generate ONE image\n</SYSTEM_MESSAGE>"},
        {"step_index": 8, "source": "SYSTEM", "type": "SYSTEM_MESSAGE", "status": "DONE",
         "created_at": "2026-12-06T14:40:30Z",
         "content": "<SYSTEM_MESSAGE>\nStop hook blocked termination: x\n</SYSTEM_MESSAGE>"},
    ]


class TestSpoolAgy(unittest.TestCase):
    def setUp(self):
        self.home = Path(tempfile.mkdtemp(prefix="agy-home-"))
        self.addCleanup(shutil.rmtree, self.home, ignore_errors=True)
        (self.home / ".claude-spool").mkdir()
        self.mod = load_sender(self.home)
        self.mod.SPOOL = self.home / ".claude-spool"
        # 除外リストは実物(配布用の checkout)を読まない
        self.mod.CONFIG_DIR = self.home / "claude-config"
        self.mod.CONFIG_DIR.mkdir()
        root = self.home / ".gemini" / "antigravity-cli"
        self.log = root / "brain" / CONV / ".system_generated" / "logs" / "transcript_full.jsonl"
        self.log.parent.mkdir(parents=True)
        (root / "conversations").mkdir(parents=True)
        self.workspace = self.home / "my proj"
        self.workspace.mkdir()
        con = sqlite3.connect(root / "conversations" / f"{CONV}.db")
        con.execute("CREATE TABLE trajectory_metadata_blob (id text, data blob)")
        uri = ("file://" + str(self.workspace).replace(" ", "%20")).encode()
        con.execute("INSERT INTO trajectory_metadata_blob VALUES ('main', ?)",
                    (nest(uri) + b"\x12\x05other" + LAUNCH_PRINT,))
        con.commit()
        con.close()

    def write(self, rows, mtime=1_000.0, tail=""):
        # 実物と同じく U+2028 はエスケープせずに書く
        self.log.write_text("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in rows)
                            + tail, encoding="utf-8")
        os.utime(self.log, (mtime, mtime))

    def run_scan(self, now=10_000.0):
        with mock.patch.dict(os.environ, {"HOME": str(self.home)}), \
             mock.patch.object(self.mod.time, "time", return_value=now):
            self.mod.spool_agy()
        out = []
        for f in sorted((self.mod.SPOOL / "pending").glob("*.json")):
            out.append(json.loads(f.read_text(encoding="utf-8")))
            f.unlink()
        return out

    def test_sends_all_lines_with_workspace(self):
        self.write(steps())
        [p] = self.run_scan()
        self.assertEqual(p["agent"], "agy")
        self.assertEqual(p["session_id"], CONV)
        self.assertEqual(p["line_offset"], 0)
        self.assertEqual(p["project_dir"], str(self.workspace))
        self.assertEqual(p["originator"], "print")
        lines = p["transcript"].split("\n")
        self.assertEqual(len(lines), 9)
        self.assertEqual([json.loads(x)["step_index"] for x in lines], list(range(9)))

    def test_partial_last_line_waits(self):
        self.write(steps()[:2], tail='{"step_index": 2, "sou')
        [p] = self.run_scan()
        self.assertEqual(len(p["transcript"].split("\n")), 2)

    def test_last_line_without_newline_sent_when_complete(self):
        rows = steps()
        self.write(rows[:2], tail=json.dumps(rows[2], ensure_ascii=False))
        [p] = self.run_scan()
        self.assertEqual(len(p["transcript"].split("\n")), 3)
        # 後から改行と続きが足されても、送った行は送り直さない
        self.write(rows[:4], mtime=2_000.0)
        [p2] = self.run_scan()
        self.assertEqual(p2["line_offset"], 3)

    def test_chunks_named_in_line_order(self):
        self.write(steps())
        with mock.patch.object(self.mod, "AGY_CHUNK_BYTES", 1):
            with mock.patch.dict(os.environ, {"HOME": str(self.home)}), \
                 mock.patch.object(self.mod.time, "time", return_value=10_000.0):
                self.mod.spool_agy()
        files = sorted((self.mod.SPOOL / "pending").glob("*.json"))
        offsets = [json.loads(f.read_text(encoding="utf-8"))["line_offset"] for f in files]
        self.assertEqual(offsets, list(range(9)))

    def test_missing_db_not_sent(self):
        (self.home / ".gemini" / "antigravity-cli" / "conversations" / f"{CONV}.db").unlink()
        self.write(steps())
        self.assertEqual(self.run_scan(), [])
        # DB は後からできるかもしれない: 記録せず、次の回に試す(会話記録は読まない)
        self.assertFalse((self.mod.SPOOL / "agy-sent.jsonl").exists())

    def test_recent_file_waits(self):
        self.write(steps(), mtime=9_900.0)
        self.assertEqual(self.run_scan(now=10_000.0), [])

    def test_incremental(self):
        self.write(steps()[:3])
        [p1] = self.run_scan()
        self.assertEqual(self.run_scan(), [])   # 変わっていなければ送らない
        self.write(steps(), mtime=2_000.0)
        [p2] = self.run_scan()
        self.assertEqual(p2["line_offset"], 3)
        self.assertEqual(len(p2["transcript"].split("\n")), 6)
        self.assertEqual(p2["context_model"], "gemini-4-carbon-medium")
        self.assertNotEqual(p1["event_id"], p2["event_id"])

    def test_excluded_workspace_not_sent(self):
        self.write(steps())
        with mock.patch.object(self.mod.exclude, "is_excluded", return_value=True):
            self.assertEqual(self.run_scan(), [])
        self.assertTrue((self.mod.SPOOL / "agy-sent.jsonl").exists())

    @contextlib.contextmanager
    def count_log_reads(self):
        """会話記録を読んだ回数を数える(spool_agy は読み取りの例外を握るので、例外では見ない)。"""
        reads = []
        real_read = Path.read_text

        def counting(path, *a, **k):
            if path == self.log:
                reads.append(path)
            return real_read(path, *a, **k)

        with mock.patch.object(Path, "read_text", counting):
            yield reads

    def blob_db(self, blob, name="w.db"):
        db = self.home / name
        con = sqlite3.connect(db)
        con.execute("CREATE TABLE trajectory_metadata_blob (id text, data blob)")
        con.execute("INSERT INTO trajectory_metadata_blob VALUES ('main', ?)", (blob,))
        con.commit()
        con.close()
        return db

    def ws(self, db):
        return self.mod._agy_resolve_workspace(db)[0]

    def test_workspace_cut_by_length(self):
        uri = b"file:///tmp/private"
        db = self.blob_db(nest(uri, b"\x22\x01x"))
        self.assertEqual(self.ws(db), "/tmp/private")
        long_uri = b"file:///" + b"a" * 200   # 長さが2バイトの varint
        db = self.blob_db(nest(long_uri, b"\x22\x01x"), name="w2.db")
        self.assertEqual(self.ws(db), "/" + "a" * 200)

    def test_workspace_only_from_known_field(self):
        # 決まった位置以外にある file:/// (添付など) は作業フォルダとして拾わない
        att = b"file:///tmp/attach"
        # 内側: フィールド1が無く、フィールド3に URI がある(形は正しい)
        other = b"\x12\x05hello\x1a" + varint(len(att)) + att
        db = self.blob_db(b"\x0a" + varint(len(other)) + other, name="w3.db")
        self.assertEqual(self.mod._agy_resolve_workspace(db), (None, True, None))
        # 外側: 作業フォルダはフィールド1にあり、フィールド4に同じ形の URI がある
        inner4 = b"\x0a" + varint(len(att)) + att
        blob = nest(b"file:///w/main") + b"\x22" + varint(len(inner4)) + inner4
        db = self.blob_db(blob, name="w4.db")
        self.assertEqual(self.mod._agy_resolve_workspace(db), ("/w/main", True, None))
        # 外側のフィールド4にだけ URI がある: 作業フォルダとしては拾わない
        db = self.blob_db(b"\x22" + varint(len(inner4)) + inner4, name="w4b.db")
        self.assertEqual(self.mod._agy_resolve_workspace(db), (None, True, None))
        db = self.blob_db(nest(b"file:///tmp/x")[:-3], name="w5.db")   # 途中で切れた blob
        self.assertEqual(self.mod._agy_resolve_workspace(db), (None, True, None))
        db = self.blob_db(nest(b"vscode-remote://x/y"), name="w7.db")   # file:/// 以外
        self.assertEqual(self.mod._agy_resolve_workspace(db), (None, True, None))
        # URI の後ろのフィールドが途中で切れている: 決めない
        db = self.blob_db(nest(b"file:///tmp/project", b"\x12\x09ab"), name="w8.db")
        self.assertEqual(self.mod._agy_resolve_workspace(db), (None, True, None))

    def test_workspace_odd_values_not_decided(self):
        r = self.mod._agy_resolve_workspace
        # %00 を戻すと NUL になる
        self.assertEqual(r(self.blob_db(nest(b"file:///w/a%00b"), name="n1.db")),
                         (None, True, None))
        self.assertEqual(self.ws(self.blob_db(nest(b"file:///w/a%20b"), name="n2.db")), "/w/a b")
        # 戻すと UTF-8 として成り立たない
        self.assertEqual(r(self.blob_db(nest(b"file:///w/%FF"), name="n5.db")),
                         (None, True, None))
        # 外側のフィールド1に文字列でない値が続く
        self.assertEqual(r(self.blob_db(nest(b"file:///w/a") + b"\x08\x01", name="n3.db")),
                         (None, True, None))
        # 内側のフィールド1に文字列でない値が続く
        uri = b"file:///w"
        inner = b"\x0a" + varint(len(uri)) + uri + b"\x08\x01"
        self.assertEqual(r(self.blob_db(b"\x0a" + varint(len(inner)) + inner, name="n4.db")),
                         (None, True, None))

    def test_bad_percent_not_decided(self):
        r = self.mod._agy_resolve_workspace
        self.assertEqual(r(self.blob_db(nest(b"file:///work/proj%ZZ"), name="q1.db")),
                         (None, True, None))
        self.assertEqual(r(self.blob_db(nest(b"file:///work/p%2"), name="q2.db")),
                         (None, True, None))
        self.assertEqual(self.ws(self.blob_db(nest(b"file:///work/a%2fb"), name="q3.db")),
                         "/work/a/b")

    def test_deep_nesting_last_line(self):
        # 改行の無い最後の行が深すぎる入れ子でも、走査は止まらず他の行を送る
        rows = steps()[:2]
        self.write(rows, tail="[" * 100000)
        [p] = self.run_scan()
        self.assertEqual(len(p["transcript"].split("\n")), 2)

    def test_excluded_by_real_list(self):
        (self.mod.CONFIG_DIR / "sync-exclude.txt").write_text(
            str(self.workspace) + "/**\n", encoding="utf-8")
        self.write(steps())
        self.assertEqual(self.run_scan(), [])

    def test_workspace_not_yet_readable(self):
        # DB が無い・行が無い・中身が空・壊れて見える: 次の回に試す
        r = self.mod._agy_resolve_workspace
        self.assertEqual(r(self.home / "none.db"), (None, False, None))
        self.assertEqual(r(self.blob_db(b"", name="e1.db")), (None, False, None))
        db = self.home / "e2.db"
        con = sqlite3.connect(db)
        con.execute("CREATE TABLE trajectory_metadata_blob (id text, data blob)")
        con.commit()
        con.close()
        self.assertEqual(r(db), (None, False, None))
        bad = self.home / "e3.db"
        bad.write_bytes(b"not a database" * 100)
        self.assertEqual(r(bad), (None, False, None))

    def test_workspace_dots_folded(self):
        # 除外の照合は前方一致なので、.. を含む書き方は畳む
        db = self.blob_db(nest(b"file:///home/dev/other/../private/"), name="d1.db")
        self.assertEqual(self.ws(db), "/home/dev/private")
        db = self.blob_db(nest(b"file:////w/x"), name="d2.db")
        self.assertEqual(self.ws(db), "/w/x")

    def test_added_dirs_not_decided(self):
        # --add-dir の会話: 作業フォルダが名前順に並び、どれが起動したフォルダか分からない
        blob = b"".join(nest(u, b"\x1a\x00") for u in
                        (b"file:///w/aa", b"file:///w/main", b"file:///w/zz"))
        db = self.blob_db(blob + b"\x3a\x0cfile:///w/aa" + LAUNCH_INTERACTIVE,
                          name=f"{CONV}.db")
        self.assertEqual(self.mod._agy_workspaces(db),
                         (["/w/aa", "/w/main", "/w/zz"], True, "interactive"))
        self.assertEqual(self.mod._agy_resolve_workspace(db), (None, True, "interactive"))

    def test_launch_mode(self):
        base = nest(b"file:///w/p")
        self.assertEqual(self.mod._agy_resolve_workspace(self.blob_db(base + LAUNCH_INTERACTIVE)),
                         ("/w/p", True, "interactive"))
        self.assertEqual(self.mod._agy_resolve_workspace(
            self.blob_db(base + LAUNCH_PRINT, name="p2.db")), ("/w/p", True, "print"))
        # 印が無い・知らない値は None(送ることは止めない)
        self.assertEqual(self.mod._agy_resolve_workspace(self.blob_db(base, name="p3.db")),
                         ("/w/p", True, None))
        self.assertEqual(self.mod._agy_resolve_workspace(
            self.blob_db(base + b"\xc8\x01\x07", name="p4.db")), ("/w/p", True, None))

    def test_workspace_after_other_field(self):
        # 作業フォルダの間に別のフィールドが入っても全部読む
        blob = nest(b"file:///w/aa") + b"\x10\x05" + nest(b"file:///w/main")
        db = self.blob_db(blob, name="w6.db")
        self.assertEqual(self.mod._agy_workspaces(db)[0], ["/w/aa", "/w/main"])

    def test_appended_while_reading_waits(self):
        self.write(steps()[:2])
        real_read = Path.read_text

        def read_and_append(path, *a, **k):
            text = real_read(path, *a, **k)
            if path == self.log:
                with open(path, "a", encoding="utf-8") as fh:
                    fh.write(json.dumps(steps()[2], ensure_ascii=False) + "\n")
            return text

        with mock.patch.object(Path, "read_text", read_and_append):
            self.assertEqual(self.run_scan(), [])
        self.assertFalse((self.mod.SPOOL / "agy-sent.jsonl").exists())

    def test_added_dirs_not_sent_nor_reread(self):
        root = self.home / ".gemini" / "antigravity-cli"
        db = root / "conversations" / f"{CONV}.db"
        db.unlink()
        other = self.home / "other"
        other.mkdir()
        uris = sorted([("file://" + str(other)).encode(),
                       ("file://" + str(self.workspace).replace(" ", "%20")).encode()])
        con = sqlite3.connect(db)
        con.execute("CREATE TABLE trajectory_metadata_blob (id text, data blob)")
        con.execute("INSERT INTO trajectory_metadata_blob VALUES ('main', ?)",
                    (b"".join(nest(u) for u in uris),))
        con.commit()
        con.close()
        self.write(steps())
        self.assertEqual(self.run_scan(), [])
        # 決まらないと確定したので、送らずに大きさと時刻だけ記録する(行数は 0 のまま)
        [rec] = [json.loads(x) for x in
                 (self.mod.SPOOL / "agy-sent.jsonl").read_text(encoding="utf-8").splitlines()]
        self.assertEqual(rec["lines"], 0)
        # 変わっていなければ次の回は会話記録を読みもしない
        with self.count_log_reads() as reads:
            self.assertEqual(self.run_scan(), [])
        self.assertEqual(reads, [])

    def test_unresolved_transcript_not_read(self):
        # フォルダが決まらない会話は、会話記録を読む前に止める
        self.write(steps())
        for ret in ((None, False, None), ([], True, None)):
            with mock.patch.object(self.mod, "_agy_workspaces", return_value=ret), \
                 self.count_log_reads() as reads:
                self.assertEqual(self.run_scan(), [])
            self.assertEqual(reads, [])

    def test_locked_db_retried_next_time(self):
        self.write(steps())
        with mock.patch.object(self.mod, "_agy_workspaces", return_value=(None, False, None)):
            self.assertEqual(self.run_scan(), [])
        self.assertFalse((self.mod.SPOOL / "agy-sent.jsonl").exists())
        [p] = self.run_scan()   # 次の回に読めれば送る
        self.assertEqual(p["project_dir"], str(self.workspace))

    def test_real_locked_db_retried(self):
        # 実際に書き込みロックを掛けた DB でも、一時的な失敗として扱う
        self.write(steps())
        db = self.home / ".gemini" / "antigravity-cli" / "conversations" / f"{CONV}.db"
        con = sqlite3.connect(db, isolation_level=None)
        con.execute("BEGIN EXCLUSIVE")
        try:
            real_connect = sqlite3.connect   # 同じモジュールなので差し替える前に取っておく
            with mock.patch.object(self.mod.sqlite3, "connect",
                                   lambda *a, **k: real_connect(*a, **{**k, "timeout": 0})):
                self.assertEqual(self.run_scan(), [])
        finally:
            con.execute("ROLLBACK")
            con.close()
        self.assertFalse((self.mod.SPOOL / "agy-sent.jsonl").exists())

    def test_unwritable_model_not_carried(self):
        # 単独のサロゲートのモデル名(JSON では \\ud800 と書ける)を次のチャンクに引き継がない
        rows = steps()[:2]
        rows[1]["model"] = "bad\ud800"
        text = "".join(json.dumps(r, ensure_ascii=True) + "\n" for r in rows)
        self.log.write_text(text, encoding="utf-8")
        os.utime(self.log, (1_000.0, 1_000.0))
        [p1] = self.run_scan()
        rows.append(steps()[2])
        self.log.write_text(text + json.dumps(rows[2], ensure_ascii=True) + "\n",
                            encoding="utf-8")
        os.utime(self.log, (2_000.0, 2_000.0))
        [p2] = self.run_scan()
        self.assertEqual(p2["line_offset"], 2)
        self.assertIsNone(p2["context_model"])

    def test_no_agy_does_nothing(self):
        shutil.rmtree(self.home / ".gemini")
        self.assertEqual(self.run_scan(), [])


class TestParseAgy(unittest.TestCase):
    def payload(self, rows, offset=0, model=None, originator="print"):
        return {"device": "dev", "agent": "agy", "session_id": CONV,
                "line_offset": offset, "context_model": model, "originator": originator,
                "project_dir": "/tmp/proj", "git_remote_url": None,
                "transcript": "\n".join(json.dumps(r, ensure_ascii=False) for r in rows)}

    def test_roles_and_ids(self):
        rows = parsers.parse_agy(self.payload(steps()), 7)
        self.assertEqual([r["role"] for r in rows],
                         ["user", "assistant", "tool", "tool", "assistant",
                          "tool", "system", "system"])
        self.assertEqual([r["message_uuid"] for r in rows],
                         [f"{CONV}:S{i}" for i in (0, 1, 2, 4, 5, 6, 7, 8)])
        self.assertEqual(rows[4]["content"], "答えです。\u2028続き")   # U+2028 で切らない
        # 裏の処理の結果は SYSTEM_MESSAGE で来る。道具の結果として残す
        self.assertTrue(rows[5]["content"].startswith("[tool_result] "))
        self.assertIn("fin", rows[5]["content"])
        # 親の会話からサブエージェントへの指示は、本人の発言にも agy の発言にもしない
        self.assertEqual(rows[6]["role"], "system")
        self.assertEqual(rows[0]["content"], "これはどういうことなの？")   # 包みは外す
        self.assertTrue(all(r["session_id"] == f"agy:{CONV}" for r in rows))
        self.assertTrue(all(r["agent"] == "agy" and r["payload_id"] == 7 for r in rows))
        self.assertIn("[tool_use:run_command]", rows[1]["content"])
        self.assertNotIn("考えている途中", rows[1]["content"])   # thinking は保存しない
        self.assertEqual(rows[3]["content"], "[tool_result] Created At: x\n[error] quota exceeded")
        self.assertEqual(rows[0]["ts"], "2026-12-06T14:38:40+00:00")
        self.assertEqual(rows[0]["cwd"], "/tmp/proj")

    def test_chunk_uses_context_model(self):
        rows = parsers.parse_agy(self.payload(steps()[2:3], offset=2,
                                              model="gemini-4-carbon-medium"), 1)
        self.assertEqual(rows[0]["message_uuid"], f"{CONV}:S2")
        self.assertEqual(rows[0]["model"], "gemini-4-carbon-medium")

    def test_non_string_values_do_not_stop_chunk(self):
        rows = [
            {"step_index": 0, "source": "USER_EXPLICIT", "type": "USER_INPUT",
             "content": [{"text": "a"}]},
            {"step_index": 1, "source": "MODEL", "type": "PLANNER_RESPONSE",
             "content": {"x": 1}, "tool_calls": [{"name": ["n"], "args": "raw"}]},
            {"step_index": 2, "source": "MODEL", "type": "GENERIC", "content": 0,
             "error": {"code": 1}},
            {"step_index": 3, "source": "MODEL", "type": "PLANNER_RESPONSE", "content": "ok"},
        ]
        out = parsers.parse_agy(self.payload(rows), 1)
        self.assertEqual([r["message_uuid"] for r in out], [f"{CONV}:S{i}" for i in range(4)])
        self.assertIn('[tool_use:["n"]] raw', out[1]["content"])

    def test_non_string_model_and_time_dropped(self):
        rows = [{"step_index": 0, "source": "MODEL", "type": "PLANNER_RESPONSE",
                 "content": "ok", "model": {"id": "m"}, "created_at": 123}]
        [r] = parsers.parse_agy(self.payload(rows, model={"x": 1}), 1)
        self.assertIsNone(r["model"])
        self.assertIsNone(r["ts"])

    def test_odd_values_do_not_stop_chunk(self):
        rows = [
            {"step_index": 0, "source": "MODEL", "type": "PLANNER_RESPONSE", "content": "a",
             "tool_calls": 1, "created_at": "unknown"},
            {"step_index": 1, "source": "SUBAGENT", "type": "USER_INPUT", "content": "b"},
            {"step_index": 2, "source": "SYSTEM", "type": "SYSTEM_MESSAGE",
             "content": "[Message] timestamp=t sender=scheduler priority=X content=c"},
        ]
        out = parsers.parse_agy(self.payload(rows), 1)
        self.assertEqual([r["role"] for r in out], ["assistant", "system", "system"])
        self.assertIsNone(out[0]["ts"])

    def test_originator_and_nul(self):
        rows = [{"step_index": 0, "source": "USER_EXPLICIT", "type": "USER_INPUT",
                 "content": "a\x00b"}]
        [r] = parsers.parse_agy(self.payload(rows), 1)
        self.assertEqual(r["originator"], "print")
        self.assertEqual(r["content"], "ab")
        self.assertEqual(r["role"], "user")   # Claude・Codex と同じく役割は変えない
        [r] = parsers.parse_agy(self.payload(rows, originator={"x": 1}), 1)
        self.assertIsNone(r["originator"])
        sur = [{"step_index": 0, "source": "MODEL", "type": "PLANNER_RESPONSE",
                "content": "a\ud83db"}]
        [r] = parsers.parse_agy(self.payload(sur), 1)
        self.assertEqual(r["content"], "a?b")
        r["content"].encode("utf-8")
        nul_only = [{"step_index": 0, "source": "MODEL", "type": "PLANNER_RESPONSE",
                     "content": "\x00"}]
        self.assertEqual(parsers.parse_agy(self.payload(nul_only), 1), [])

    def test_user_request_only(self):
        content = ("<USER_REQUEST>\n画像を1枚作って\n</USER_REQUEST>\n<ADDITIONAL_METADATA>\n"
                   "The current local time is: 2026-12-11T15:37:43Z.\n</ADDITIONAL_METADATA>\n"
                   "<USER_SETTINGS_CHANGE>\nThe user changed setting `Model Selection`.\n"
                   "</USER_SETTINGS_CHANGE>")
        rows = [{"step_index": 0, "source": "USER_EXPLICIT", "type": "USER_INPUT",
                 "content": content},
                {"step_index": 1, "source": "USER_EXPLICIT", "type": "USER_INPUT",
                 "content": "包みの無い入力"}]
        out = parsers.parse_agy(self.payload(rows), 1)
        self.assertEqual([r["content"] for r in out], ["画像を1枚作って", "包みの無い入力"])
        two = [{"step_index": 0, "source": "USER_EXPLICIT", "type": "USER_INPUT",
                "content": "<USER_REQUEST>\n一つ目\n</USER_REQUEST>\n<USER_REQUEST>\n二つ目\n"
                           "</USER_REQUEST>\n<ADDITIONAL_METADATA>\nx\n</ADDITIONAL_METADATA>"}]
        [r] = parsers.parse_agy(self.payload(two), 1)
        self.assertEqual(r["content"], "一つ目\n\n二つ目")

    def test_system_role_from_header_only(self):
        pre = ("The following is a <SYSTEM_MESSAGE> not actually sent by the user. "
               "It is provided by the system.\n\n<SYSTEM_MESSAGE>\n")
        task = (f"[Message] timestamp=2026-12-06T14:40:10Z sender={CONV}/task-2 "
                "priority=X content=done\n</SYSTEM_MESSAGE>")
        hook = ("Stop hook blocked termination: log follows\n"
                f"[Message] timestamp=t sender={CONV}/task-2 priority=X content=q\n"
                "</SYSTEM_MESSAGE>")
        rows = [{"step_index": 0, "source": "SYSTEM", "type": "SYSTEM_MESSAGE",
                 "content": pre + task},
                {"step_index": 1, "source": "SYSTEM", "type": "SYSTEM_MESSAGE",
                 "content": pre + hook}]
        out = parsers.parse_agy(self.payload(rows), 1)
        self.assertEqual([r["role"] for r in out], ["tool", "system"])

    def test_time_rewritten_for_postgres(self):
        rows = [{"step_index": 0, "source": "MODEL", "type": "PLANNER_RESPONSE",
                 "content": "a", "created_at": "2026-12-06X14:38:40Z"},
                {"step_index": 1, "source": "MODEL", "type": "PLANNER_RESPONSE",
                 "content": "b", "created_at": "2026-12-06T14:38:40.123456Z"}]
        out = parsers.parse_agy(self.payload(rows), 1)
        self.assertEqual([r["ts"] for r in out],
                         ["2026-12-06T14:38:40+00:00", "2026-12-06T14:38:40.123456+00:00"])

    def test_time_offset_to_utc(self):
        rows = [{"step_index": 0, "source": "MODEL", "type": "PLANNER_RESPONSE",
                 "content": "a", "created_at": "2026-12-06T14:38:40+16:00"},
                {"step_index": 1, "source": "MODEL", "type": "PLANNER_RESPONSE",
                 "content": "b", "created_at": "2026-12-06T14:38:40"}]
        out = parsers.parse_agy(self.payload(rows), 1)
        self.assertEqual([r["ts"] for r in out],
                         ["2026-12-05T22:38:40+00:00", "2026-12-06T14:38:40"])

    def test_model_with_nul_not_kept(self):
        rows = [{"step_index": 0, "source": "MODEL", "type": "PLANNER_RESPONSE",
                 "content": "a", "model": "good"},
                {"step_index": 1, "source": "MODEL", "type": "PLANNER_RESPONSE",
                 "content": "b", "model": "ba\x00d"}]
        out = parsers.parse_agy(self.payload(rows, model="x\x00"), 1)
        self.assertEqual([r["model"] for r in out], ["good", "good"])
        [r] = parsers.parse_agy(self.payload(rows[1:], model="x\x00"), 1)
        self.assertIsNone(r["model"])
        rows[1]["model"] = "bad\ud800"
        out = parsers.parse_agy(self.payload(rows), 1)
        self.assertEqual([r["model"] for r in out], ["good", "good"])

    def test_broken_line_skipped(self):
        p = self.payload(steps()[:1])
        p["transcript"] += "\n{broken"
        self.assertEqual(len(parsers.parse_agy(p, 1)), 1)
        # 桁の多すぎる数値(int への変換の上限)も、その行だけ飛ばす
        rows = steps()
        p = self.payload([rows[0]])
        p["transcript"] += '\n{"step_index": ' + "9" * 5000 + "}\n" + json.dumps(rows[5])
        self.assertEqual([r["message_uuid"] for r in parsers.parse_agy(p, 1)],
                         [f"{CONV}:S0", f"{CONV}:S5"])

    def test_deep_nesting_line_skipped(self):
        rows = steps()
        p = self.payload([rows[0]])
        p["transcript"] += "\n" + "[" * 100000 + "]" * 100000 + "\n" + json.dumps(rows[5])
        self.assertEqual([r["message_uuid"] for r in parsers.parse_agy(p, 1)],
                         [f"{CONV}:S0", f"{CONV}:S5"])

    def test_bool_step_index_uses_line_number(self):
        rows = [{"step_index": True, "source": "MODEL", "type": "PLANNER_RESPONSE", "content": "a"},
                {"step_index": True, "source": "MODEL", "type": "PLANNER_RESPONSE", "content": "b"}]
        out = parsers.parse_agy(self.payload(rows, offset=10), 1)
        self.assertEqual([r["message_uuid"] for r in out], [f"{CONV}:S10", f"{CONV}:S11"])


if __name__ == "__main__":
    unittest.main()
