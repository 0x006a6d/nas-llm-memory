"""プロジェクト別の index 配布(agents_sync._sync_project / clear_project)の検査(DB・NAS不要)。

一時フォルダに本物の git リポジトリを作り、AGENTS.md への書き込みを見る。
実行: python3 -m unittest discover tests
"""
import contextlib
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

HOOKS = Path(__file__).resolve().parent.parent / "terminal" / "hooks"
sys.path.insert(0, str(HOOKS))
try:
    import agents_sync as A
    import routing_apply as R
finally:
    sys.path.remove(str(HOOKS))


class ProjectDistributionTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        env = mock.patch.dict(os.environ, {
            "HOME": str(self.tmp), "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_SYSTEM": os.devnull})
        env.start()
        self.addCleanup(env.stop)
        for name in ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_COMMON_DIR", "GIT_PREFIX"):
            os.environ.pop(name, None)      # env.stop で元に戻る
        self.config = self.tmp / "claude-config"
        self.d = self.tmp / "proj"
        self.d.mkdir()
        self.git("init", "-q")
        self.git("remote", "add", "origin", "https://example.com/me/proj.git")
        key = A.exclude.normalize_project_key("https://example.com/me/proj.git", str(self.d))
        self.index = self.config / "memory" / A._project_dir_name(key) / "index.md"
        self.index.parent.mkdir(parents=True)
        self.index.write_text("# idx\n- fact\n", encoding="utf-8")
        self.agents = self.d / "AGENTS.md"
        self.legacy = self.d / "AGENTS.override.md"
        self.err = io.StringIO()

    def git(self, *args):
        return subprocess.run(["git", "-C", str(self.d), *args], check=True,
                              capture_output=True, text=True).stdout

    def sync(self):
        with contextlib.redirect_stderr(self.err):
            return A._sync_project(self.config, str(self.d))

    def test_creates_file_outside_git(self):
        self.assertTrue(self.sync())
        self.assertIn("- fact", self.agents.read_text(encoding="utf-8"))
        self.assertEqual(self.git("status", "--porcelain"), "")
        self.assertFalse(self.sync())

    def ignore(self):
        (self.d / ".gitignore").write_text("AGENTS.md\n", encoding="utf-8")

    def test_keeps_handwritten_and_updates_section(self):
        self.ignore()
        self.agents.write_text("# 手書き\n\n- 規則\n", encoding="utf-8")
        self.assertTrue(self.sync())
        self.index.write_text("# idx\n- fact2\n", encoding="utf-8")
        self.assertTrue(self.sync())
        text = self.agents.read_text(encoding="utf-8")
        self.assertTrue(text.startswith("# 手書き\n\n- 規則\n"))
        self.assertIn("- fact2", text)
        self.assertEqual(text.count(A.BEGIN), 1)
        self.assertNotIn("- fact\n", text)

    def test_tracked_file_is_not_touched(self):
        for name in ("AGENTS.md", "agents.md"):
            with self.subTest(name):
                (self.d / name).write_text("公開の規則\n", encoding="utf-8")
                self.git("add", name)
                self.assertFalse(self.sync())
                self.assertEqual((self.d / name).read_text(encoding="utf-8"), "公開の規則\n")
                self.git("rm", "-qf", name)
        self.assertIn("管理下", self.err.getvalue())

    def test_unignorable_file_is_not_written(self):
        (self.d / ".gitignore").write_text("!AGENTS.md\n", encoding="utf-8")
        self.assertFalse(self.sync())
        self.assertFalse(self.agents.exists())

    def test_unignorable_temporary_file_blocks_writing(self):
        (self.d / ".gitignore").write_text("!AGENTS.md.tmp\n", encoding="utf-8")
        self.assertFalse(self.sync())
        self.assertFalse(self.agents.exists())

    def test_git_environment_is_not_inherited(self):
        other = self.tmp / "other"
        subprocess.run(["git", "init", "-q", str(other)], check=True)
        self.agents.write_text("公開の規則\n", encoding="utf-8")
        self.git("add", "AGENTS.md")
        with mock.patch.dict(os.environ, {"GIT_DIR": str(other / ".git")}):
            self.assertFalse(self.sync())
        self.assertEqual(self.agents.read_text(encoding="utf-8"), "公開の規則\n")

    def test_name_in_distributed_memory_is_not_an_import(self):
        (self.d / "CLAUDE.md").write_text("@AGENTS.md\n", encoding="utf-8")
        self.index.write_text("- 旧方式は @AGENTS.override.md を使う\n", encoding="utf-8")
        self.assertTrue(self.sync())
        self.index.write_text("- new\n", encoding="utf-8")
        self.assertTrue(self.sync())

    def test_handwritten_legacy_mentioning_marker_is_kept(self):
        self.legacy.write_text(f"手書き {A.BEGIN}\n", encoding="utf-8")
        self.sync()
        self.assertTrue(self.legacy.exists())

    def test_unreadable_git_state_is_not_written(self):
        (self.d / ".git" / "HEAD").unlink()
        with self.assertRaises(RuntimeError):
            self.sync()
        self.assertFalse(self.agents.exists())

    def test_symlink_is_not_written(self):
        (self.d / "other.md").write_text("x\n", encoding="utf-8")
        self.agents.symlink_to("other.md")
        self.assertFalse(self.sync())
        self.assertEqual((self.d / "other.md").read_text(encoding="utf-8"), "x\n")

    def test_subdirectory_of_repo(self):
        sub = self.d / "sub"
        sub.mkdir()
        self.assertTrue(A._sync_project(self.config, str(sub)))
        self.assertEqual(self.git("status", "--porcelain"), "")

    def test_plain_directory(self):
        shutil.rmtree(self.d / ".git")
        key = A.exclude.normalize_project_key(None, str(self.d))
        index = self.config / "memory" / A._project_dir_name(key) / "index.md"
        index.parent.mkdir(parents=True, exist_ok=True)
        index.write_text("- plain\n", encoding="utf-8")
        self.assertTrue(self.sync())
        self.assertIn("- plain", self.agents.read_text(encoding="utf-8"))

    def test_legacy_file_is_removed_only_with_signature(self):
        self.legacy.write_text(A.GEN_NOTE + "\n\n古い\n", encoding="utf-8")
        self.assertTrue(self.sync())
        self.assertFalse(self.legacy.exists())
        self.legacy.write_text("自分で書いた\n", encoding="utf-8")
        self.assertFalse(self.sync())
        self.assertTrue(self.legacy.exists())

    def test_uncommitted_handwritten_is_not_hidden(self):
        self.agents.write_text("これからコミットする\n", encoding="utf-8")
        self.assertFalse(self.sync())
        self.assertEqual(self.agents.read_text(encoding="utf-8"), "これからコミットする\n")
        self.assertIn("AGENTS.md", self.git("status", "--porcelain"))

    def test_blocked_project_drops_stale_legacy(self):
        self.agents.write_text("公開の規則\n", encoding="utf-8")
        self.git("add", "AGENTS.md")
        self.legacy.write_text(A.GEN_NOTE + "\n\n公開の規則\n", encoding="utf-8")
        self.assertTrue(self.sync())
        self.assertFalse(self.legacy.exists())

    def test_marker_in_index_does_not_grow_file(self):
        self.index.write_text(f"- a {A.END} b {A.BEGIN} c\n", encoding="utf-8")
        self.assertTrue(self.sync())
        self.assertFalse(self.sync())

    def test_failed_write_leaves_no_temporary_file(self):
        with mock.patch.object(Path, "rename", side_effect=OSError("x")):
            with self.assertRaises(OSError):
                self.sync()
        self.assertEqual(sorted(p.name for p in self.d.iterdir()), [".git"])

    def test_glob_characters_in_subdirectory(self):
        sub = self.d / "a[1]*"
        sub.mkdir()
        self.assertTrue(A._sync_project(self.config, str(sub)))
        self.assertEqual(self.git("status", "--porcelain"), "")

    def test_import_detection(self):
        claude = self.d / "CLAUDE.md"
        for text in ("`@AGENTS.override.md` は使わない\n", "```\n@AGENTS.override.md\n```\n"):
            claude.write_text(text, encoding="utf-8")
            self.assertEqual(A._imports(claude), set())
        nested = self.d / ".claude" / "CLAUDE.md"
        nested.parent.mkdir()
        self.assertEqual(A._import_line(nested, self.d), "@../AGENTS.md")
        nested.write_text("@../AGENTS.md\n", encoding="utf-8")
        self.assertEqual(A._imports(nested), {self.agents.resolve()})
        claude.write_text("@" + "x" * 5000 + " @~nobody-here/x\n", encoding="utf-8")
        self.assertFalse(A._reaches(claude, self.legacy))

    def test_import_path_with_space(self):
        sub = self.d / "My Project"
        sub.mkdir()
        claude = self.d / "CLAUDE.md"
        self.assertEqual(A._import_line(claude, sub), "@My\\ Project/AGENTS.md")
        claude.write_text("@My\\ Project/AGENTS.md\n", encoding="utf-8")
        self.assertEqual(A._imports(claude), {(sub / "AGENTS.md").resolve()})

    def test_claude_md_linked_to_legacy(self):
        self.legacy.write_text(A.GEN_NOTE + "\n", encoding="utf-8")
        (self.d / "CLAUDE.md").symlink_to("AGENTS.override.md")
        self.assertFalse(self.sync())
        self.assertTrue(self.legacy.exists())

    def test_handwritten_in_another_worktree_is_not_hidden(self):
        self.git("-c", "user.name=t", "-c", "user.email=t@example.com",
                 "commit", "-q", "--allow-empty", "-m", "x")
        other = self.tmp / "other tree"
        self.git("worktree", "add", "-q", str(other), "-b", "b")
        (other / "AGENTS.md").write_text("手書き\n", encoding="utf-8")
        self.assertFalse(self.sync())
        self.assertFalse(self.agents.exists())
        (other / "AGENTS.md").unlink()
        self.assertTrue(self.sync())
        # 配布後に除外が外れ、別のworktreeに手書きがあっても、露出した記憶は取り除く
        (other / "AGENTS.md").write_text("手書き\n", encoding="utf-8")
        for d in (self.d, other):
            (d / ".gitignore").write_text("!AGENTS.md\n", encoding="utf-8")
        self.assertTrue(self.sync())
        self.assertFalse(self.agents.exists())
        self.assertEqual((other / "AGENTS.md").read_text(encoding="utf-8"), "手書き\n")

    def test_force_added_memory_is_reported(self):
        self.sync()
        self.git("add", "-f", "AGENTS.md")
        self.assertFalse(self.sync())
        self.assertIn("git rm --cached", self.err.getvalue())

    def test_leftover_temporary_link_is_not_followed(self):
        other = self.tmp / "other.txt"
        other.write_text("x\n", encoding="utf-8")
        (self.d / "AGENTS.md.tmp").symlink_to(other)
        self.assertTrue(self.sync())
        self.assertEqual(other.read_text(encoding="utf-8"), "x\n")

    def test_unregister_reports_memory_it_cannot_remove(self):
        self.sync()
        head = self.d / ".git" / "HEAD"
        saved = head.read_text(encoding="utf-8")
        head.unlink()
        with contextlib.redirect_stderr(self.err):
            self.assertFalse(R.remove_distribution(str(self.d), quiet=True))
        head.write_text(saved, encoding="utf-8")
        self.assertTrue(R.remove_distribution(str(self.d), quiet=True))
        self.assertFalse(self.agents.exists())

    def test_memory_is_removed_when_exclusion_is_cancelled(self):
        self.sync()
        (self.d / ".gitignore").write_text("!AGENTS.md\n", encoding="utf-8")
        self.sync()
        self.assertFalse(self.agents.exists())

    def test_broken_git_index_stops_everything(self):
        self.sync()
        (self.d / ".git" / "index").write_bytes(b"broken")
        before = self.agents.read_text(encoding="utf-8")
        self.index.write_text("- new\n", encoding="utf-8")
        with self.assertRaises(RuntimeError):
            self.sync()
        self.assertEqual(self.agents.read_text(encoding="utf-8"), before)

    def test_remote_timeout_keeps_memory(self):
        self.sync()
        real = A._git

        def slow(d, *args):
            if args[0] in ("remote", "config"):
                raise subprocess.TimeoutExpired("git", 5)
            return real(d, *args)
        with mock.patch.object(A, "_git", slow), self.assertRaises(subprocess.TimeoutExpired):
            self.sync()
        self.assertTrue(A._has_section(self.agents))

    def test_unregister_with_missing_end_marker_is_reported(self):
        self.sync()
        text = self.agents.read_text(encoding="utf-8").replace(A.END, "")
        self.agents.write_text(text, encoding="utf-8")
        with contextlib.redirect_stderr(self.err):
            self.assertFalse(R.remove_distribution(str(self.d), quiet=True))
        with self.assertRaises(RuntimeError):
            self.sync()
        self.assertEqual(self.agents.read_text(encoding="utf-8"), text)

    def test_indirect_and_ancestor_imports_of_legacy(self):
        self.legacy.write_text(A.GEN_NOTE + "\n", encoding="utf-8")
        (self.d / "sub.md").write_text("@AGENTS.override.md\n", encoding="utf-8")
        for path, text in ((self.d / "CLAUDE.md", "```make```\n@sub.md\n```\nx\n```\n"),
                           (self.tmp / "CLAUDE.md", "@proj/AGENTS.override.md\n")):
            with self.subTest(path.parent.name):
                path.write_text(text, encoding="utf-8")
                self.assertFalse(self.sync())
                self.assertTrue(self.legacy.exists())
                path.unlink()

    def test_routing_keeps_only_failed_project(self):
        reg = self.tmp / "registry.json"
        reg.write_text('["/a", "/b"]', encoding="utf-8")
        (self.config / "routing.json").write_text(
            '{"host": {"projects": ["/c"]}}', encoding="utf-8")
        with mock.patch.object(A, "REGISTRY", reg), \
                mock.patch.object(R.socket, "gethostname", return_value="host"), \
                mock.patch.object(R, "remove_distribution", side_effect=lambda p, q: p != "/a"), \
                mock.patch.object(sys, "argv", ["x", str(self.config), "--quiet"]):
            R.main()
        self.assertEqual(json.loads(reg.read_text(encoding="utf-8")), ["/a", "/c"])

    def test_waits_while_claude_md_imports_legacy(self):
        self.ignore()
        self.agents.write_text("手書き\n", encoding="utf-8")
        self.legacy.write_text(A.GEN_NOTE + "\n\n手書き\n", encoding="utf-8")
        claude = self.d / "CLAUDE.md"
        claude.write_text("@AGENTS.override.md\n", encoding="utf-8")
        self.assertFalse(self.sync())
        self.assertTrue(self.legacy.exists())
        self.assertEqual(self.agents.read_text(encoding="utf-8"), "手書き\n")
        claude.unlink()
        self.assertTrue(self.sync())
        self.assertFalse(self.legacy.exists())

    def test_missing_index_removes_section(self):
        self.ignore()
        self.agents.write_text("手書き\n", encoding="utf-8")
        self.sync()
        self.index.unlink()
        self.assertTrue(self.sync())
        self.assertEqual(self.agents.read_text(encoding="utf-8").strip(), "手書き")

    def test_unregister_clears_project(self):
        self.sync()
        self.legacy.write_text(A.GEN_NOTE + "\n", encoding="utf-8")
        self.assertTrue(R.remove_distribution(str(self.d), quiet=True))
        self.assertFalse(self.agents.exists())
        self.assertFalse(self.legacy.exists())
        self.assertTrue(R.remove_distribution(str(self.tmp / "gone"), quiet=True))


if __name__ == "__main__":
    unittest.main()
