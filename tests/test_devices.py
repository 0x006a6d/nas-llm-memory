"""general の索引を端末ごとのファイルに分ける処理(nightly.py)と、読ませる処理(agents_sync.py)の試験。

DB・NAS・claude には繋がない。
"""
import contextlib
import io
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from test_agents_sync_agy import HOOKS, load_agents_sync
from test_nightly_config import load_nightly
from test_ringi_flow import Harness

DEVICES = [{"tag": "box", "name": "箱", "hosts": ["box1", "Box-Old"], "access": "ssh box"},
           {"tag": "lap", "name": "Laptop", "hosts": ["lap.local"], "access": ""}]
BODY = ("# General index\n<!-- h -->\n## 決まり\n- 守る\n\n## 環境・ビルド等の恒常事実\n"
        "### 箱\n- 箱の事実\n#### 細目\n- 細かい事実\n\n### Laptop(持ち歩き)\n- 机の事実\n\n"
        "### 共通\n- 共通の事実\n\n## 未検証(注意付き)\n- 未確認\n")


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)


class TestSplit(Base):
    def load(self, devices=DEVICES, **cfg):
        mod = load_nightly({"model": "claude-x", "devices": devices, **cfg})
        mod.REPO_DIR = self.tmp / "repo"
        return mod

    def write(self, mod, body, key="general"):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            mod.write_index(key, body)
        return out.getvalue()

    def test_split_keeps_every_line_and_reads_back(self):
        mod = self.load()
        self.write(mod, BODY)
        common = mod.index_path("general").read_text(encoding="utf-8")
        box = (mod.device_dir("general") / "box.md").read_text(encoding="utf-8")
        lap = (mod.device_dir("general") / "lap.md").read_text(encoding="utf-8")
        self.assertEqual(box, "<!-- hosts: box1, Box-Old -->\n### 箱\n- 箱の事実\n#### 細目\n- 細かい事実\n")
        self.assertIn("- 机の事実", lap)
        for gone in ("箱の事実", "細かい事実", "机の事実"):
            self.assertNotIn(gone, common)
        for kept in ("- 守る", "### 共通\n- 共通の事実", "- 未確認",
                     "- 箱(#box): ssh box、~/claude-config/memory/general/devices/box.md\n",
                     "- Laptop(#lap): ~/claude-config/memory/general/devices/lap.md\n"):
            self.assertIn(kept, common)
        self.assertEqual(mod.read_index("general"), BODY)

    def test_known_index_includes_device_sections(self):
        mod = self.load()
        self.write(mod, BODY)
        self.assertIn("箱の事実", mod.known_index())
        self.assertIn("devices/box.md", mod.known_index())

    def test_unknown_heading_stays_common(self):
        mod = self.load()
        out = self.write(mod, BODY.replace("### 箱\n", "### 箱型PC\n"))
        self.assertIn("箱の事実", mod.index_path("general").read_text(encoding="utf-8"))
        self.assertNotIn("箱の事実", (mod.device_dir("general") / "box.md").read_text(encoding="utf-8"))
        self.assertIn("端末の節が無い: 箱", out)

    def test_removed_device_file_is_deleted(self):
        mod = self.load()
        self.write(mod, BODY)
        mod.DEVICES = mod.DEVICES[:1]
        self.write(mod, BODY)
        self.assertEqual([p.name for p in mod.device_dir("general").iterdir()], ["box.md"])

    def test_longer_name_wins(self):
        mod = self.load(devices=[{"tag": "mac", "name": "Mac", "hosts": ["a"]},
                                 {"tag": "mini", "name": "Mac mini", "hosts": ["b"]}])
        _, found = mod.split_devices("## 環境\n### Mac mini\n- 小\n### Mac\n- 大\n")
        self.assertEqual(found, {"mini": "### Mac mini\n- 小\n", "mac": "### Mac\n- 大\n"})

    def test_newlines_in_config_do_not_break_the_guide(self):
        mod = self.load(devices=[{"tag": "box", "name": "箱", "hosts": ["box1\n"], "access": "ssh\nbox"}])
        self.write(mod, BODY)
        self.assertEqual(mod.read_index("general"), BODY)

    def test_hash_lines_in_code_do_not_cut_a_section(self):
        code = "```text\n```sh\n# build\n## 環境ではない\nmake\n```\n"
        body = BODY.replace("- 箱の事実\n", "- 箱の事実\n" + code)
        common, found = self.load().split_devices(body)
        self.assertIn(code, found["box"])
        self.assertIn("lap", found)
        self.assertNotIn("make", common)

    def test_guide_copied_by_the_model_is_not_doubled(self):
        mod = self.load()
        guide = mod.device_guide(["box", "lap"]) + "\n"
        common, found = mod.split_devices(BODY.replace("### 箱\n", guide + "### 箱\n"))
        self.assertEqual(common.count(mod.DEVICE_GUIDE), 1)
        self.assertEqual(mod.merge_devices(common, found), BODY)

    def test_writer_sees_whole_current_index_without_rules(self):
        mod = self.load()
        self.assertEqual(mod.current_index_note(), "")
        self.write(mod, BODY)
        note = mod.current_index_note()
        for text in ("机の事実", "箱の事実", "共通の事実", "未確認"):
            self.assertIn(text, note)
        for text in ("hosts:", "守る", "devices/box.md"):
            self.assertNotIn(text, note)

    def test_fact_under_a_copied_guide_heading_is_kept(self):
        mod = self.load()
        common, found = mod.split_devices(BODY.replace("### 箱\n", mod.DEVICE_GUIDE + "\n- 実在の事実\n### 箱\n"))
        self.assertIn("- 実在の事実", common + "".join(found.values()))

    def test_code_in_list_items(self):
        code = "- ```sh\n  # build\n  ```\n"
        body = BODY.replace("- 箱の事実\n", "- 箱の事実\n" + code).replace("- 机の事実\n", "- 机の事実\n" + code)
        common, found = self.load().split_devices(body)
        self.assertEqual(sorted(found), ["box", "lap"])
        self.assertIn("### 共通\n- 共通の事実", common)
        self.assertNotIn("机の事実", found["box"])

    def test_unclosed_code_keeps_one_file(self):
        mod = self.load()
        body = BODY.replace("- 箱の事実\n", "- 箱の事実\n```sh\nmake\n")
        out = self.write(mod, body)
        self.assertEqual(mod.index_path("general").read_text(encoding="utf-8"), body)
        self.assertIn("閉じていない", out)

    def test_heading_about_a_device_is_not_its_section(self):
        _, found = self.load().split_devices("## 環境\n### 箱 の使い方\n- 全員\n### 箱 (旧型)\n- 一\n")
        self.assertEqual(found, {"box": "### 箱 (旧型)\n- 一\n"})

    def test_only_environment_section_is_split(self):
        mod = self.load()
        body = BODY + "### 箱\n- 箱の未確認\n"
        common, found = mod.split_devices(body)
        self.assertIn("箱の未確認", common)
        self.assertNotIn("箱の未確認", found["box"])
        self.assertEqual(mod.merge_devices(common, found), body)

    def test_vanished_section_leaves_empty_file(self):
        mod = self.load()
        self.write(mod, BODY)
        self.write(mod, "# General index\n## 環境\n### 箱\n- 残る\n")
        self.assertEqual((mod.device_dir("general") / "lap.md").read_text(encoding="utf-8"),
                         "<!-- hosts: lap.local -->\n")      # 全端末分を読ませないため、空でも残す
        self.assertIn("devices/lap.md", mod.index_path("general").read_text(encoding="utf-8"))   # 接続先は残す
        text = mod.read_index("general")
        self.assertEqual(mod.merge_devices(*mod.split_devices(text)), text)         # 毎晩「変更あり」にならない

    def test_without_devices_or_other_key_writes_one_file(self):
        for mod, key in ((self.load(devices=[]), "general"), (self.load(), "proj")):
            self.write(mod, BODY, key)
            self.assertEqual(mod.index_path(key).read_text(encoding="utf-8"), BODY)
            self.assertFalse(mod.device_dir(key).exists())

    def test_repeated_heading_is_joined(self):
        _, found = self.load().split_devices("# t\n## 環境\n### 箱\n- 一\n### 共通\n- 二\n### 箱\n- 三\n")
        self.assertIn("- 一", found["box"])
        self.assertIn("- 三", found["box"])

    def test_bad_config_items_are_dropped(self):
        with contextlib.redirect_stderr(io.StringIO()) as err:
            mod = self.load(devices=[DEVICES[0], {"tag": "../x", "name": "a", "hosts": []}, {"tag": 123, "name": "a", "hosts": []}, {"tag": "c", "name": "共通", "hosts": []},
                                      {"tag": "box2", "name": "箱", "hosts": []}, "x", DEVICES[0]])
        self.assertEqual([d["tag"] for d in mod.DEVICES], ["box"])
        self.assertEqual(err.getvalue().count("WARN"), 6)

    def test_prompt_and_limit(self):
        mod = self.load()
        fact = {"id": 1, "status": "verified", "date": "2026-12-29", "content": "事実"}
        for key, want in (("general", True), ("proj", False)):
            with mock.patch.object(mod, "fetch_rules", return_value=[]), \
                    mock.patch.object(mod, "psql", return_value="1"), \
                    mock.patch.object(mod, "psql_json", return_value=[fact]), \
                    mock.patch.object(mod, "ask_claude", return_value="# t\n## 環境\n### 箱\n" + "- あいうえお\n" * 9000) as ask, \
                    contextlib.redirect_stdout(io.StringIO()):
                body, _ = mod.build_index_body(key)
            self.assertEqual("### 箱\n### Laptop\n### 共通" in ask.call_args_list[0].args[0], want)
            if want:
                common, found = mod.split_devices(body)
                self.assertLessEqual(len(common) + sum(map(len, found.values())), mod.INDEX_GENERAL_MAX_CHARS)

    def publish(self, mod, fail):
        """配布済みの状態から publish を1回流す。返り値は (repo, git status, 退避先)。"""
        repo, un = mod.REPO_DIR, self.tmp / "un"
        git = ["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@example.com"]
        subprocess.run(["git", "init", "-q", str(repo)], check=True)
        self.write(mod, BODY)
        subprocess.run(git + ["add", "."], check=True)
        subprocess.run(git + ["commit", "-q", "-m", "x"], check=True)

        def enrich(key):
            mod.write_index(key, "# General index\n## 環境\n### 箱\n- 新しい\n")     # lap.md は空になる
            if fail:
                raise RuntimeError("limit")
            return 1
        with mock.patch.object(mod, "UNPUBLISHED_DIR", un), \
                mock.patch.object(mod, "enrich", side_effect=enrich), \
                mock.patch.object(mod, "withheld_keys", return_value=[]), \
                contextlib.redirect_stdout(io.StringIO()):
            mod.publish({"general"}, 1, "nightly", failed=[])
        return subprocess.check_output(git + ["status", "--porcelain"]), un

    def test_push_disabled_restores_device_files(self):
        mod = self.load(push=False)
        status, un = self.publish(mod, fail=False)
        self.assertEqual(status, b"")
        self.assertEqual(mod.read_index("general"), BODY)
        self.assertIn("新しい", (un / "general/devices/box.md").read_text(encoding="utf-8"))
        self.assertNotIn("机の事実", (un / "general/devices/lap.md").read_text(encoding="utf-8"))

    def test_first_split_with_push_disabled(self):
        mod = self.load(push=False)
        real, mod.DEVICES = mod.DEVICES, []         # まだ分けていない索引が配布済み
        with mock.patch.object(mod, "log"):
            def switch(key, body, orig=mod.write_index):
                orig(key, body)
                mod.DEVICES = real
            with mock.patch.object(mod, "write_index", side_effect=switch):
                status, un = self.publish(mod, fail=False)
        self.assertEqual(status, b"")
        self.assertEqual(mod.index_path("general").read_text(encoding="utf-8"), BODY)
        self.assertTrue((un / "general/devices/box.md").is_file())

    def test_failure_restores_device_files(self):
        mod = self.load()
        status, _ = self.publish(mod, fail=True)
        self.assertEqual(status, b"")
        self.assertEqual(mod.read_index("general"), BODY)


class TestRingi(Base):
    """改定伺いの経路。本文が同じでも、端末の一覧の変更はファイルに反映する。"""

    def run_ringi(self, h, body=BODY):
        with h.ctx(), mock.patch.object(h.mod, "build_index_body", return_value=(body, 9)):
            return h.mod.enrich_ringi("general", run_id=9)

    def test_device_list_change_is_written_without_draft(self):
        h = Harness()
        h.mod.REPO_DIR = self.tmp / "repo"
        path = h.mod.index_path("general")
        path.parent.mkdir(parents=True)
        path.write_text(BODY, encoding="utf-8")           # 分ける前に配布済み
        h.mod.DEVICES = h.mod.parse_devices(DEVICES)
        self.assertEqual(self.run_ringi(h), 9)
        self.assertIn("箱の事実", (path.parent / "devices/box.md").read_text(encoding="utf-8"))
        h.mod.DEVICES[0]["hosts"] = ["box9"]
        self.run_ringi(h)
        self.assertIn("hosts: box9", (path.parent / "devices/box.md").read_text(encoding="utf-8"))
        self.assertEqual(h.sqls_like("INSERT INTO drafts"), [])

    def test_rejected_change_still_updates_device_list(self):
        h = Harness()
        h.mod.REPO_DIR = self.tmp / "repo"
        path = h.mod.index_path("general")
        path.parent.mkdir(parents=True)
        path.write_text(BODY, encoding="utf-8")
        h.mod.DEVICES = h.mod.parse_devices(DEVICES)
        h.scripts["kessai-index"] = [{"action": "reject", "memo": "消しすぎ"}]
        self.assertEqual(self.run_ringi(h, "# General index\n"), 0)
        self.assertEqual(h.mod.read_index("general"), BODY)
        self.assertTrue((path.parent / "devices/box.md").is_file())

    def test_changed_body_is_drafted_once_and_split(self):
        h = Harness()
        h.mod.REPO_DIR = self.tmp / "repo"
        h.mod.DEVICES = h.mod.parse_devices(DEVICES)
        self.run_ringi(h)
        self.run_ringi(h, BODY.replace("箱の事実", "箱の新事実"))
        self.run_ringi(h, BODY.replace("箱の事実", "箱の新事実"))
        self.assertEqual(len(h.sqls_like("INSERT INTO drafts")), 2)
        self.assertIn("箱の新事実", (h.mod.device_dir("general") / "box.md").read_text(encoding="utf-8"))


class TestTerminal(Base):
    def setUp(self):
        super().setUp()
        self.config = self.tmp / "claude-config"
        folder = self.config / "memory" / "general" / "devices"
        folder.mkdir(parents=True)
        (folder.parent / "index.md").write_text("# idx\n## 決まり\n- 守る\n", encoding="utf-8")
        (folder / "box.md").write_text("<!-- hosts: box1, Box-Old -->\n### 箱\n- 箱の事実\n", encoding="utf-8")
        (folder / "lap.md").write_text("<!-- hosts: lap.local -->\n### Laptop\n- 机の事実\n", encoding="utf-8")
        self.home = self.tmp / "home"
        (self.home / ".claude").mkdir(parents=True)
        self.md = self.home / ".claude" / "CLAUDE.md"
        patcher = mock.patch.dict(os.environ, {"HOME": str(self.home), "HERMES_HOME": str(self.home / ".hermes")})
        patcher.start()
        self.addCleanup(patcher.stop)
        os.environ.pop("CODEX_HOME", None)
        self.mod = load_agents_sync()
        path = mock.patch.object(sys, "path", [str(HOOKS)] + sys.path)     # hermes_hook_bridge を読めるように
        path.start()
        self.addCleanup(path.stop)

    def on(self, host):
        return mock.patch.object(self.mod.socket, "gethostname", return_value=host)

    def test_picks_own_file_by_hostname(self):
        for host, want in (("box1", ["box.md"]), ("BOX-OLD.lan", ["box.md"]), ("lap", ["lap.md"]),
                           ("unknown", ["box.md", "lap.md"]), ("", ["box.md", "lap.md"])):
            with self.on(host):
                self.assertEqual([f.name for f in self.mod.device_files(self.config)], want, host)

    def test_full_hostname_wins_over_short_name(self):
        folder = self.config / "memory/general/devices"
        (folder / "box.md").write_text("<!-- hosts: box.office -->\n", encoding="utf-8")
        (folder / "lap.md").write_text("<!-- hosts: box.home -->\n", encoding="utf-8")
        with self.on("box.home"):
            self.assertEqual([f.name for f in self.mod.device_files(self.config)], ["lap.md"])

    def test_all_tools_get_common_and_own(self):
        for d in (".codex", ".gemini/config", ".hermes"):
            (self.home / d).mkdir(parents=True)
        (self.home / ".hermes/SOUL.md").write_text("soul\n", encoding="utf-8")
        with self.on("lap"):
            self.mod.update_global_agents(self.config)
            self.mod.update_global_agy(self.config)
            self.mod.update_global_hermes(self.config)
        for f in (".codex/AGENTS.md", ".gemini/config/AGENTS.md", ".hermes/SOUL.md"):
            text = (self.home / f).read_text(encoding="utf-8")
            self.assertIn("- 守る", text)
            self.assertIn("- 机の事実", text)
            self.assertNotIn("箱の事実", text)
            self.assertNotIn("hosts:", text)

    def test_own_section_goes_back_to_its_place(self):
        """分けて配っても、本文の並びは分ける前と同じ(ほかの端末の分が案内に変わるだけ)。"""
        n = load_nightly({"model": "claude-x", "devices": DEVICES})
        n.REPO_DIR = self.config
        n.write_index("general", BODY)
        with self.on("lap"):
            text = self.mod.global_index_text(self.config)
        order = [text.index(x) for x in ("- 守る", "devices/lap.md", "- 机の事実", "- 共通の事実", "- 未確認")]
        self.assertEqual(order, sorted(order))
        self.assertIn("devices/lap.md\n\n### Laptop(持ち歩き)\n- 机の事実\n\n### 共通\n", text)

    def test_index_without_device_files_is_unchanged(self):
        shutil.rmtree(self.config / "memory/general/devices")
        self.assertEqual(self.mod.global_index_text(self.config), "# idx\n## 決まり\n- 守る\n")

    def test_claude_import_line(self):
        self.md.write_text("手書き\n@~/claude-config/memory/general/index.md\n最後\n", encoding="utf-8")
        with self.on("lap"):
            self.assertTrue(self.mod.update_claude_import(self.config))
            self.assertEqual(self.md.read_text(encoding="utf-8"),
                             "手書き\n@~/claude-config/memory/general/index.md\n"
                             "@~/claude-config/memory/general/devices/lap.md\n最後\n")
            self.assertFalse(self.mod.update_claude_import(self.config))
        with self.on("box1"):                                        # 端末の対応が変われば差し替える
            self.assertTrue(self.mod.update_claude_import(self.config))
        self.assertNotIn("lap.md", self.md.read_text(encoding="utf-8"))

    def test_own_file_without_section_does_not_pull_in_others(self):
        (self.config / "memory/general/devices/lap.md").write_text("<!-- hosts: lap.local -->\n", encoding="utf-8")
        with self.on("lap"):
            self.assertEqual(self.mod.global_index_text(self.config), "# idx\n## 決まり\n- 守る\n")

    def test_claude_import_skips_code_examples_and_allows_note(self):
        example = "```x``` は1行のコード\n```text\n```md\n@/ex/memory/general/index.md\n@/ex/memory/general/devices/box.md\n```\n"
        self.md.write_text(example + "@/x/memory/general/index.md (索引)\n", encoding="utf-8")
        with self.on("lap"):
            self.assertTrue(self.mod.update_claude_import(self.config))
        self.assertEqual(self.md.read_text(encoding="utf-8"),
                         example + "@/x/memory/general/index.md (索引)\n@/x/memory/general/devices/lap.md\n")

    def test_claude_import_keeps_hand_added_device_lines(self):
        by_hand = "@/x/memory/general/devices/box.md\n"
        other = "@/y/memory/general/devices/z.md\n"         # 索引のすぐ次でも、別の場所を指す行
        self.md.write_text("@/x/memory/general/index.md\n" + other + "手書き\n" + by_hand, encoding="utf-8")
        with self.on("lap"):
            self.mod.update_claude_import(self.config)
        self.assertEqual(self.md.read_text(encoding="utf-8"), "@/x/memory/general/index.md\n"
                         "@/x/memory/general/devices/lap.md\n" + other + "手書き\n" + by_hand)

    def test_claude_import_without_index_keeps_lines(self):
        text = "@/x/memory/general/index.md\n@/x/memory/general/devices/lap.md\n"
        self.md.write_text(text, encoding="utf-8")
        self.assertFalse(self.mod.update_claude_import(self.tmp / "none"))
        self.assertEqual(self.md.read_text(encoding="utf-8"), text)

    def test_sender_updates_import_without_send_settings(self):
        sys.modules.pop("sender", None)
        import sender
        self.addCleanup(sys.modules.pop, "sender", None)
        with mock.patch.object(sender, "CONFIG", self.tmp / "none.json"), \
                mock.patch.object(sender, "agents_sync") as sync, \
                mock.patch.multiple(sender, register_agy_bridge=mock.DEFAULT,
                                    register_hermes_bridge=mock.DEFAULT, convert_agent_settings=mock.DEFAULT):
            sender.main()
        sync.update_claude_import.assert_called_once_with(sender.CONFIG_DIR)

    def test_claude_import_without_final_newline(self):
        self.md.write_text("\n@/x/memory/general/index.md", encoding="utf-8")
        with self.on("lap"):
            self.mod.update_claude_import(self.config)
        self.assertEqual(self.md.read_text(encoding="utf-8"),
                         "\n@/x/memory/general/index.md\n@/x/memory/general/devices/lap.md\n")

    def test_claude_import_leaves_other_files_alone(self):
        self.assertFalse(self.mod.update_claude_import(self.config))         # CLAUDE.md が無い
        self.assertFalse(self.md.exists())
        self.md.write_text("手書きだけ\n", encoding="utf-8")
        self.assertFalse(self.mod.update_claude_import(self.config))
        self.assertEqual(self.md.read_text(encoding="utf-8"), "手書きだけ\n")

    def test_claude_import_before_split_changes_nothing(self):
        shutil.rmtree(self.config / "memory/general/devices")
        text = "@~/claude-config/memory/general/index.md"
        self.md.write_text(text, encoding="utf-8")
        self.assertFalse(self.mod.update_claude_import(self.config))
        self.assertEqual(self.md.read_text(encoding="utf-8"), text)


if __name__ == "__main__":
    unittest.main()
