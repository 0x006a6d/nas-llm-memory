"""agy 向けの index 配布(agents_sync.update_global_agy)の検査(DB・NAS不要)。

HOME を一時ディレクトリに向け、~/.gemini/config の2ファイルへの書き込みを見る。
実行: python3 -m unittest discover tests
"""
import importlib.util
import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
HOOKS = ROOT / "terminal" / "hooks"


def load_agents_sync():
    sys.path.insert(0, str(HOOKS))
    try:
        spec = importlib.util.spec_from_file_location(
            "agents_sync_under_test", HOOKS / "agents_sync.py")
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        return mod
    finally:
        sys.path.remove(str(HOOKS))


def section(title: str, size: int) -> str:
    line = "- " + "x" * 78 + "\n"
    return f"## {title}\n" + line * (size // len(line))


class AgyDistributionTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.home = self.tmp / "home"
        self.config = self.tmp / "claude-config"
        (self.config / "memory" / "general").mkdir(parents=True)
        self.index = self.config / "memory" / "general" / "index.md"
        self.agy = self.home / ".gemini" / "config"
        patcher = mock.patch.dict(os.environ, {"HOME": str(self.home)})
        patcher.start()
        self.addCleanup(patcher.stop)
        self.mod = load_agents_sync()

    def body(self, name: str) -> str:
        text = (self.agy / name).read_text(encoding="utf-8")
        b = text.index(self.mod.BEGIN) + len(self.mod.BEGIN)
        return text[b:text.index(self.mod.END)].strip()

    def test_no_agy_dir_does_nothing(self):
        self.index.write_text("# idx\n" + section("a", 1000), encoding="utf-8")
        self.assertFalse(self.mod.update_global_agy(self.config))
        self.assertFalse((self.home / ".gemini").exists())

    def test_splits_at_heading_and_keeps_all_text(self):
        self.agy.mkdir(parents=True)
        text = ("# idx\n" + section("a", 12000) + section("b", 8000)
                + section("c", 9000)).strip()
        self.index.write_text(text + "\n", encoding="utf-8")
        self.assertTrue(self.mod.update_global_agy(self.config))
        head, tail = self.body("AGENTS.md"), self.body("GEMINI.md")
        self.assertTrue(tail.startswith("## c"))
        self.assertEqual(head + "\n" + tail, text)
        for name in ("AGENTS.md", "GEMINI.md"):
            self.assertLessEqual(len((self.agy / name).read_bytes()), self.mod.AGY_MAX_BYTES)
        # 2回目は書き換えない
        self.assertFalse(self.mod.update_global_agy(self.config))

    def test_handwritten_text_counts_toward_limit(self):
        self.agy.mkdir(parents=True)
        hand = "# 手書き\n" + "y" * 2000 + "\n"
        (self.agy / "AGENTS.md").write_text(hand, encoding="utf-8")
        text = ("# idx\n" + section("a", 20000) + section("b", 3000)
                + section("c", 2000)).strip()
        self.index.write_text(text + "\n", encoding="utf-8")
        self.mod.update_global_agy(self.config)
        agents = (self.agy / "AGENTS.md").read_text(encoding="utf-8")
        self.assertTrue(agents.startswith(hand.rstrip()))
        self.assertLessEqual(len(agents.encode("utf-8")), self.mod.AGY_MAX_BYTES)
        self.assertTrue(self.body("GEMINI.md").startswith("## b"))

    def test_small_index_clears_previous_tail(self):
        self.agy.mkdir(parents=True)
        big = ("# idx\n" + section("a", 20000) + section("b", 9000)).strip()
        self.index.write_text(big + "\n", encoding="utf-8")
        self.mod.update_global_agy(self.config)
        self.assertTrue((self.agy / "GEMINI.md").exists())
        hand = "    printf safe\n\n"
        (self.agy / "GEMINI.md").write_text(
            hand + (self.agy / "GEMINI.md").read_text(encoding="utf-8"),
            encoding="utf-8")
        small = ("# idx\n" + section("a", 3000) + section("b", 2000)).strip()
        self.index.write_text(small + "\n", encoding="utf-8")
        self.assertTrue(self.mod.update_global_agy(self.config))
        self.assertEqual(self.body("AGENTS.md"), small)
        gemini = (self.agy / "GEMINI.md").read_text(encoding="utf-8")
        self.assertTrue(gemini.startswith("    printf safe\n"))
        self.assertEqual(gemini.strip(), "printf safe")
        self.assertNotIn(self.mod.BEGIN, gemini)

    def test_whole_index_goes_to_tail_when_head_is_full(self):
        self.agy.mkdir(parents=True)
        (self.agy / "AGENTS.md").write_text("# 手書き\n" + "y" * 18000 + "\n",
                                            encoding="utf-8")
        text = section("a", 8000).strip()
        self.index.write_text(text + "\n", encoding="utf-8")
        self.mod.update_global_agy(self.config)
        agents = (self.agy / "AGENTS.md").read_text(encoding="utf-8")
        self.assertNotIn(self.mod.BEGIN, agents)
        self.assertLessEqual(len(agents.encode("utf-8")), self.mod.AGY_MAX_BYTES)
        self.assertEqual(self.body("GEMINI.md"), text)

    def test_resync_at_exact_limit_changes_nothing(self):
        self.agy.mkdir(parents=True)
        base = len(f"{self.mod.BEGIN}\n\n{self.mod.END}\n".encode("utf-8"))
        n = self.mod.AGY_MAX_BYTES - base
        text = "## a\n" + "x" * (n - len("## a\n"))
        self.assertEqual(len(text.encode("utf-8")), n)
        self.index.write_text(text + "\n", encoding="utf-8")
        self.assertTrue(self.mod.update_global_agy(self.config))
        self.assertEqual(len((self.agy / "AGENTS.md").read_bytes()), self.mod.AGY_MAX_BYTES)
        self.assertFalse((self.agy / "GEMINI.md").exists())
        self.assertFalse(self.mod.update_global_agy(self.config))
        self.assertEqual(self.body("AGENTS.md"), text)
        self.assertFalse((self.agy / "GEMINI.md").exists())

    def test_tail_file_removed_when_only_managed(self):
        self.agy.mkdir(parents=True)
        big = ("# idx\n" + section("a", 20000) + section("b", 9000)).strip()
        self.index.write_text(big + "\n", encoding="utf-8")
        self.mod.update_global_agy(self.config)
        self.index.write_text("# idx\n" + section("a", 3000), encoding="utf-8")
        self.mod.update_global_agy(self.config)
        self.assertFalse((self.agy / "GEMINI.md").exists())


if __name__ == "__main__":
    unittest.main()
