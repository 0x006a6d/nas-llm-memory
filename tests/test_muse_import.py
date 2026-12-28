"""Muse の書き出し(zip)の取り込み: manifest.json の turns を抜粋の形に直す。

直した文は ingest の parse_muse がそのまま読めること(往復)を確かめる。
"""
import importlib.util
import json
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "nas" / "ingest"))
from parsers import parse_muse  # noqa: E402

_spec = importlib.util.spec_from_file_location(
    "muse_import", ROOT / "terminal" / "muse" / "muse_import.py")
mi = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(mi)

CHAT = "0a1b2c3d-0000-4000-8000-000000000001"


def turn(tid, role, content, at, channels=("main",)):
    return {"turn_id": tid, "role": role, "content": content, "source": "runtime",
            "created_at": at, "channels": list(channels), "resources": []}


def parse(text):
    return parse_muse({"device": "muse", "project_dir": "/home/hatch",
                       "session_id": "x", "transcript": text}, 1)


class Render(unittest.TestCase):
    def test_time_at_the_edge_of_the_range_is_unreadable(self):
        # UTC に直すとあふれる時刻は、止まらずに「読めない」として返す
        self.assertIsNone(mi.utc_parts("0001-01-01T00:00:00+05:00"))
        self.assertIsNone(mi.utc_parts("9999-12-31T23:59:59-05:00"))
        self.assertEqual(mi.utc_parts("2026-12-27T05:00:00+09:00"), ("2026-12-26", "20:00:00"))

    def test_roundtrip_through_parse_muse(self):
        turns = [
            turn("u-1", "user", "こんにちは", "2026-11-09T10:19:19.835+00:00"),
            turn("assistant-msg-a1", "assistant", "一行目\n\n## 見出しに見える行\n> 引用",
                 "2026-11-09T10:19:36.001+00:00"),
            turn("u-2", "user", "翌日", "2026-11-10T00:00:00+00:00"),
        ]
        days, stats = mi.render(turns, CHAT)
        self.assertEqual(sorted(days), ["2026-11-09", "2026-11-10"])
        self.assertEqual(stats["written"], 3)
        rows = parse(days["2026-11-09"]) + parse(days["2026-11-10"])
        self.assertEqual([r["message_uuid"] for r in rows], ["u-1", "assistant-msg-a1", "u-2"])
        self.assertEqual([r["role"] for r in rows], ["user", "assistant", "user"])
        self.assertEqual(rows[1]["content"], "一行目\n\n## 見出しに見える行\n> 引用")
        self.assertEqual(rows[0]["ts"], "2026-11-09T10:19:19.835Z")
        self.assertEqual(rows[2]["ts"], "2026-11-10T00:00:00Z")
        self.assertTrue(all(r["session_id"] == f"muse:{CHAT}" for r in rows))

    def test_skips_and_counts(self):
        turns = [
            turn("a", "user", "side", "2026-11-09T10:00:00Z", channels=("side",)),
            turn("b", "user", "   ", "2026-11-09T10:00:01Z"),
            turn("c", "system", "x", "2026-11-09T10:00:02Z"),
            turn("d", "user", "x", "2026-11-09 10:00:03"),
            turn("e", "user", "x", "2026-11-09T19:00:04+09:00"),
            "broken",
            turn("f", "user", "残る", "2026-11-09T10:00:05Z"),
        ]
        days, stats = mi.render(turns, CHAT)
        self.assertEqual(stats, {"written": 2, "not_main": 1, "empty": 1, "bad": 3, "too_big": 0})
        rows = parse(days["2026-11-09"])
        self.assertEqual([r["message_uuid"] for r in rows], ["e", "f"])
        self.assertEqual(rows[0]["ts"], "2026-11-09T10:00:04Z")    # 時差つきは UTC に直す

    def test_offset_moves_the_day(self):
        days, _ = mi.render([turn("a", "user", "x", "2026-11-10T08:30:00.250+09:00"),
                             turn("b", "user", "y", "2026-11-09T20:00:00-05:00")], CHAT)
        self.assertEqual(sorted(days), ["2026-11-09", "2026-11-10"])
        self.assertEqual(parse(days["2026-11-09"])[0]["ts"], "2026-11-09T23:30:00.250Z")
        self.assertEqual(parse(days["2026-11-10"])[0]["ts"], "2026-11-10T01:00:00Z")

    def test_value_ending_in_newline_is_rejected(self):
        days, stats = mi.render([turn("a\n", "user", "x", "2026-11-09T10:00:00Z"),
                                 turn("b", "user", "y", "2026-11-09T10:00:01Z\n")], CHAT)
        self.assertEqual((stats["written"], stats["bad"]), (1, 1))
        rows = parse(days["2026-11-09"])
        self.assertEqual(len(rows), 1)
        self.assertTrue(rows[0]["message_uuid"].startswith("h-"))   # 使えない ID は付けない
        with tempfile.TemporaryDirectory() as d:
            self.assertEqual(mi.main([str(Path(d) / "x.zip"), "--chat-id", CHAT + "\n",
                                      "--out", str(Path(d) / "o")]), 2)

    def test_unusable_turn_id_is_left_out(self):
        days, _ = mi.render([turn("a`b", "user", "x", "2026-11-09T10:00:00Z"),
                             turn(None, "user", "y", "2026-11-09T10:00:01Z")], CHAT)
        rows = parse(days["2026-11-09"])
        self.assertEqual(len(rows), 2)
        self.assertTrue(all(r["message_uuid"].startswith("h-") for r in rows))

    def test_large_day_is_split(self):
        turns = [turn(f"t-{i}", "user", "あ" * 100, f"2026-11-09T10:00:{i:02d}Z")
                 for i in range(10)]
        old = mi.PART_MAX_BYTES
        self.addCleanup(setattr, mi, "PART_MAX_BYTES", old)
        mi.PART_MAX_BYTES = 1200
        days, stats = mi.render(turns, CHAT)
        self.assertEqual(stats["written"], 10)
        self.assertGreater(len(days), 1)
        self.assertEqual(sorted(days)[:2], ["2026-11-09", "2026-11-09-2"])
        self.assertTrue(all(len(t.encode("utf-8")) <= 1200 for t in days.values()))
        rows = [r for name in sorted(days, key=lambda d: (len(d), d)) for r in parse(days[name])]
        self.assertEqual([r["message_uuid"] for r in rows], [f"t-{i}" for i in range(10)])
        self.assertEqual({r["session_id"] for r in rows}, {f"muse:{CHAT}"})

    def test_single_turn_over_limit_is_reported(self):
        old = mi.PART_MAX_BYTES
        self.addCleanup(setattr, mi, "PART_MAX_BYTES", old)
        mi.PART_MAX_BYTES = 400
        days, stats = mi.render([turn("big", "user", "あ" * 500, "2026-11-09T10:00:00Z"),
                                 turn("ok", "user", "x", "2026-11-09T10:00:01Z")], CHAT)
        self.assertEqual((stats["written"], stats["too_big"]), (1, 1))
        self.assertEqual([r["message_uuid"] for r in parse(days["2026-11-09"])], ["ok"])
        with tempfile.TemporaryDirectory() as d:
            src = Path(d) / "manifest.json"
            src.write_text(json.dumps({"turns": [
                turn("big", "user", "あ" * 500, "2026-11-09T10:00:00Z")]}), encoding="utf-8")
            self.assertEqual(mi.main([str(src), "--chat-id", CHAT, "--out", str(Path(d) / "o")]), 1)

    def test_crlf_body(self):
        days, _ = mi.render([turn("a", "user", "一\r\n二\r三", "2026-11-09T10:00:00Z")], CHAT)
        self.assertEqual(parse(days["2026-11-09"])[0]["content"], "一\n二\n三")


class Files(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        self.addCleanup(self.tmp.cleanup)

    def make_zip(self, manifest):
        p = self.dir / "export.zip"
        with zipfile.ZipFile(p, "w") as z:
            z.writestr("manifest.json", json.dumps(manifest, ensure_ascii=False))
            z.writestr("workspace/user/files/photo.png", b"\x89PNG")
        return p

    def test_zip_to_files_and_rerun_writes_nothing(self):
        z = self.make_zip({"turns": [turn("a", "user", "x", "2026-11-09T10:00:00Z"),
                                     turn("b", "assistant", "y", "2026-11-10T10:00:00Z")]})
        out = self.dir / "out"
        self.assertEqual(mi.main([str(z), "--chat-id", CHAT, "--out", str(out)]), 0)
        names = sorted(p.name for p in out.iterdir())
        self.assertEqual(len(names), 2)
        self.assertRegex(names[0], r"^export-[0-9a-f]{12}-2026-11-09\.md$")
        self.assertRegex(names[1], r"^export-[0-9a-f]{12}-2026-11-10\.md$")
        before = {p.name: p.stat().st_mtime_ns for p in out.iterdir()}
        self.assertEqual(mi.write_days(mi.render(mi.load_turns(z), CHAT)[0], out, CHAT), 0)
        self.assertEqual(before, {p.name: p.stat().st_mtime_ns for p in out.iterdir()})
        # 比べている間に sender がファイルを持っていっても、止まらずに書き直す
        real = Path.read_bytes

        def vanish(path):
            if path.parent == out:
                path.unlink()
                raise FileNotFoundError(str(path))
            return real(path)

        with mock.patch.object(Path, "read_bytes", vanish):
            self.assertEqual(mi.write_days(mi.render(mi.load_turns(z), CHAT)[0], out, CHAT), 2)
        self.assertEqual(sorted(p.name for p in out.iterdir()), names)
        before = {p.name: p.stat().st_mtime_ns for p in out.iterdir()}
        # 別の会話を同じ出力先に取り込んでも、先の会話のファイルを上書きしない
        self.assertEqual(mi.main([str(z), "--chat-id", "other/chat", "--out", str(out)]), 0)
        self.assertEqual(len(list(out.iterdir())), 4)
        self.assertEqual(before, {n: (out / n).stat().st_mtime_ns for n in names})

    def test_plain_manifest_json(self):
        p = self.dir / "manifest.json"
        p.write_text(json.dumps({"turns": [turn("a", "user", "x", "2026-11-09T10:00:00Z")]}),
                     encoding="utf-8")
        self.assertEqual(len(mi.load_turns(p)), 1)

    def test_failures(self):
        out = self.dir / "out"
        self.assertEqual(mi.main([str(self.make_zip({"other": 1})),
                                  "--chat-id", CHAT, "--out", str(out)]), 1)
        self.assertEqual(mi.main([str(self.dir / "none.zip"),
                                  "--chat-id", CHAT, "--out", str(out)]), 1)
        self.assertEqual(mi.main([str(self.make_zip({"turns": []})),
                                  "--chat-id", "a b", "--out", str(out)]), 2)
        self.assertFalse(out.exists())


if __name__ == "__main__":
    unittest.main()
