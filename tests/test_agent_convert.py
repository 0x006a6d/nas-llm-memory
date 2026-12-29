"""設定の変換(agent_convert)の検査。一時フォルダをホームに見立て、実物の設定には触れない。

実行: python3 -m unittest discover tests
"""
import contextlib
import io
import json
import os
import shutil
import struct
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "terminal" / "hooks"))
import agent_convert  # noqa: E402
import hermes_hook_bridge as bridge  # noqa: E402


needs_toml = unittest.skipUnless(agent_convert.tomllib, "TOML を読む部品が無い (Python 3.11 以降にある)")


class Case(unittest.TestCase):
    def setUp(self):
        self.home = Path(tempfile.mkdtemp()).resolve()
        self.addCleanup(shutil.rmtree, self.home, ignore_errors=True)
        env = mock.patch.dict(os.environ, {"HOME": str(self.home)})
        env.start()
        self.addCleanup(env.stop)
        for name in ("HERMES_HOME", "HOOKS_MANIFEST"):      # 実行した環境の物を見に行かない (stop で元に戻る)
            os.environ.pop(name, None)
        self.config = self.home / "claude-config" / "skills"
        self.config.mkdir(parents=True)
        (self.home / ".claude").mkdir()
        (self.home / ".claude" / "skills").symlink_to(self.config)
        (self.home / ".codex").mkdir()
        (self.home / ".gemini" / "config").mkdir(parents=True)
        self.codex = self.home / ".agents" / "skills"
        self.agy = self.home / ".gemini" / "config" / "skills"
        self.state = self.home / ".claude-spool" / "convert-state.json"
        self.skill(self.config, "one")

    def skill(self, base, name):
        (base / name).mkdir(parents=True)
        (base / name / "SKILL.md").write_text("---\nname: %s\n---\n" % name, encoding="utf-8")
        return base / name

    def plugin(self, name, enabled=True):
        path = self.home / "plugins" / name
        (path / "skills").mkdir(parents=True, exist_ok=True)
        s = self.home / ".claude" / "settings.json"
        i = self.home / ".claude" / "plugins" / "installed_plugins.json"
        i.parent.mkdir(exist_ok=True)
        conf = json.loads(s.read_text()) if s.exists() else {"enabledPlugins": {}}
        inst = json.loads(i.read_text()) if i.exists() else {"plugins": {}}
        conf["enabledPlugins"][name] = enabled
        inst["plugins"][name] = [{"scope": "user", "installPath": str(path)}]
        s.write_text(json.dumps(conf))
        i.write_text(json.dumps(inst))
        return path / "skills"

    def run_it(self, **kw):
        return agent_convert.convert(self.home, **kw)


class SkillsTest(Case):
    def test_links_to_codex_and_agy(self):
        self.run_it()
        for base in (self.codex, self.agy):
            self.assertEqual(os.readlink(base / "one"), str(self.config / "one"))
            self.assertTrue((base / "one" / "SKILL.md").is_file())

    def test_second_run_changes_nothing(self):
        self.run_it()
        before = self.state.read_text()
        r = self.run_it()
        self.assertEqual((r["added"], r["updated"], r["removed"], r["errors"]), ([], [], [], []))
        self.assertEqual(self.state.read_text(), before)

    def test_missing_tool_is_left_alone(self):
        shutil.rmtree(self.home / ".gemini")
        self.run_it()
        self.assertTrue((self.codex / "one").is_symlink())
        self.assertFalse((self.home / ".gemini").exists())

    def test_removed_from_source_is_unlinked(self):
        self.skill(self.config, "two")
        self.run_it()
        shutil.rmtree(self.config / "two")
        self.run_it()
        self.assertFalse(os.path.lexists(self.codex / "two"))
        self.assertFalse(os.path.lexists(self.agy / "two"))
        self.assertTrue((self.codex / "one").is_symlink())

    def test_hand_made_entries_are_kept(self):
        self.codex.mkdir(parents=True)
        mine = self.skill(self.codex, "one")
        dead = self.codex / "gone"
        dead.symlink_to(self.config / "gone")
        r = self.run_it()
        self.assertFalse(mine.is_symlink())
        self.assertTrue(dead.is_symlink())
        self.assertTrue(any("one" in x for x in r["kept"]))

    def test_same_link_made_by_hand_is_not_taken_over(self):
        self.codex.mkdir(parents=True)
        (self.codex / "one").symlink_to(self.config / "one")
        self.run_it()
        shutil.rmtree(self.config / "one")
        self.run_it()
        self.assertTrue((self.codex / "one").is_symlink())

    def test_changed_after_writing_is_kept(self):
        self.run_it()
        other = self.skill(self.home / "other", "one")
        (self.codex / "one").unlink()
        (self.codex / "one").symlink_to(other)
        shutil.rmtree(self.config / "one")
        self.run_it()
        self.assertEqual(os.readlink(self.codex / "one"), str(other))

    def test_link_update_that_stops_halfway_is_finished_next_time(self):
        """台帳を書いた直後、リンクを消した直後、張った直後のどこで止まっても、次の回に張り替わる。"""
        real_unlink, real_link = Path.unlink, Path.symlink_to

        def before_unlink(path, *a, **kw):
            if path.is_symlink():
                raise KeyboardInterrupt
            real_unlink(path, *a, **kw)

        def before_link(path, *a, **kw):
            raise KeyboardInterrupt

        def after_link(path, *a, **kw):
            real_link(path, *a, **kw)
            raise KeyboardInterrupt

        def refused(path, *a, **kw):
            raise OSError("書けない")
        self.skill(self.plugin("p@m"), "s")
        self.run_it()
        i = self.home / ".claude" / "plugins" / "installed_plugins.json"
        for n, (name, stop) in enumerate((("unlink", before_unlink), ("symlink_to", before_link),
                                          ("symlink_to", after_link), ("unlink", refused))):
            new = self.home / "plugins" / ("v%d" % n)
            self.skill(new / "skills", "s")
            i.write_text(json.dumps({"plugins": {"p@m": [{"scope": "user", "installPath": str(new)}]}}))
            with mock.patch.object(Path, name, stop):
                if stop is refused:
                    self.assertTrue(self.run_it()["errors"])
                else:
                    self.assertRaises(KeyboardInterrupt, self.run_it)
            r = self.run_it()
            self.assertEqual((r["errors"], [x for x in r["kept"] if "触れない" in x]), ([], []), n)
            for base in (self.codex, self.agy):
                self.assertEqual(os.readlink(base / "s"), str(new / "skills" / "s"), n)
        i.write_text('{"plugins": {}}')
        self.run_it()
        self.assertFalse(os.path.lexists(self.codex / "s"))

    def test_link_changed_just_before_the_write_is_kept(self):
        """見た後に利用者がリンクを変えたら、消すときも張り替えるときも残し、自分の物から外す。"""
        i = self.home / ".claude" / "plugins" / "installed_plugins.json"
        for n, gone in enumerate((True, False)):
            name, mine = "s%d" % n, self.home / "mine"
            self.skill(self.plugin("p%d@m" % n), name)
            self.run_it()
            new = self.home / "plugins" / ("new%d" % n)
            self.skill(new / "skills", name)
            i.write_text(json.dumps({"plugins": {} if gone else {
                "p%d@m" % n: [{"scope": "user", "installPath": str(new)}]}}))
            real = agent_convert.Convert.plan

            def plan(conv, label, item, *a, **kw):
                what = real(conv, label, item, *a, **kw)
                if label == "skills/codex: " + name:
                    (self.codex / name).unlink()
                    (self.codex / name).symlink_to(mine)
                return what
            with mock.patch.object(agent_convert.Convert, "plan", plan):
                r = self.run_it()
            self.assertEqual(len([x for x in r["kept"] if "直前に変えられた" in x]), 1, gone)
            self.assertFalse(any(x.startswith("skills/codex: " + name) for x in r["removed"] + r["updated"]))
            for _ in range(2):
                self.assertEqual(os.readlink(self.codex / name), str(mine))
                state = json.loads(self.state.read_text())
                self.assertNotIn(name, state["skills"]["codex"])
                self.assertNotIn(name, state["skills_todo"]["codex"])
                self.run_it()

    def test_enabled_plugin_skills_only(self):
        self.skill(self.plugin("on@m"), "from-on")
        self.skill(self.plugin("off@m", enabled=False), "from-off")
        self.run_it()
        self.assertTrue((self.codex / "from-on").is_symlink())
        self.assertFalse(os.path.lexists(self.codex / "from-off"))

    def test_plugins_that_call_the_other_tools_are_not_distributed(self):
        """名前の全体で見分ける。除いた分は、同じ名前のほかの skill を妨げず、フォルダが無くてもエラーにしない。"""
        for p in ("codex@openai-codex", "agy@agy-staff"):
            self.skill(self.plugin(p), "from-" + p.split("@")[0])
        self.skill(self.plugin("agy@agy-staff"), "ask")
        ask = self.skill(self.plugin("z@m"), "ask")
        self.skill(self.plugin("agy@other"), "from-other")
        r = self.run_it()
        self.assertEqual((r["errors"], [x for x in r["kept"] if "skills" in x]), ([], []))
        for base in (self.codex, self.agy):
            self.assertEqual(sorted(p.name for p in base.iterdir()), ["ask","from-other", "one"])
            self.assertEqual(os.readlink(base / "ask"), str(ask))
        shutil.rmtree(self.home / "plugins" / "agy@agy-staff")
        r = self.run_it()
        self.assertEqual((r["errors"], r["removed"]), ([], []))

    def test_plugin_whose_folder_is_missing_is_skipped_alone(self):
        """一覧にあるのにフォルダが無いプラグインは、その分だけを飛ばす。前に配った分は、戻るまで残す。"""
        self.skill(self.plugin("gone@m"), "g")
        self.skill(self.plugin("gone@m"), "both")
        self.skill(self.plugin("p@m"), "s")
        folder, moved = self.home / "plugins" / "gone@m", self.home / "moved"
        folder.rename(moved)
        r = self.run_it()
        self.assertEqual([x for x in r["errors"] if x.startswith("skills")], [])
        self.assertEqual([x for x in r["kept"] if "gone@m" in x],
                         [f"skills: プラグイン gone@m のフォルダが無いので、その分は配らない: {folder}"])
        for base in (self.codex, self.agy):
            self.assertEqual(sorted(p.name for p in base.iterdir()), ["one", "s"])
        moved.rename(folder)
        self.run_it()
        folder.rename(moved)
        self.skill(self.plugin("z@m"), "both")      # ほかのプラグインの同じ名前では置き換えない
        for _ in range(2):
            r = self.run_it()
            self.assertEqual((r["added"], r["updated"], r["removed"]), ([], [], []))
            for name in ("g", "both"):
                self.assertEqual(os.readlink(self.codex / name), str(folder / "skills" / name))
        own = self.skill(self.config, "both")       # 自作の skill は優先する
        self.assertEqual(sorted(self.run_it()["updated"]), ["skills/agy: both", "skills/codex: both"])
        self.assertEqual(os.readlink(self.codex / "both"), str(own))
        s = self.home / ".claude" / "settings.json"     # 無効にしたのなら、今までどおり外す
        conf = json.loads(s.read_text())
        conf["enabledPlugins"]["gone@m"] = False
        s.write_text(json.dumps(conf))
        self.assertEqual(sorted(self.run_it()["removed"]), ["skills/agy: g", "skills/codex: g"])

    def test_skills_of_the_former_version_stay_when_the_new_folder_is_missing(self):
        cache = self.home / ".claude" / "plugins" / "cache" / "m"
        self.plugin("p@m")
        self.skill(self.plugin("q@m"), "q")
        i = self.home / ".claude" / "plugins" / "installed_plugins.json"

        def at(version, name="p"):
            data = json.loads(i.read_text())
            data["plugins"]["p@m"][0]["installPath"] = str(cache / name / version)
            i.write_text(json.dumps(data))
        old = self.skill(cache / "p" / "1.0" / "skills", "s")
        at("1.0")
        self.run_it()
        at("unknown")
        r = self.run_it()
        self.assertEqual((r["removed"], os.readlink(self.codex / "s")), ([], str(old)))
        at("unknown", "p-other")        # 名前の先頭が同じだけの、別の置き場は残す理由にならない
        self.assertEqual(sorted(self.run_it()["removed"]), ["skills/agy: s", "skills/codex: s"])

    def test_missing_folder_is_told_once_even_when_quiet(self):
        """無くなったことを初めて見つけた回だけ、標準エラーに出す。戻ってからまた無くなれば、もう一度出す。"""
        self.skill(self.plugin("gone@m"), "g")
        folder, moved = self.home / "plugins" / "gone@m", self.home / "moved"

        def told():
            with mock.patch("sys.stdout", new_callable=io.StringIO) as out, mock.patch.object(sys, "argv", ["x", "--quiet"]), \
                    mock.patch("sys.stderr", new_callable=io.StringIO) as err, \
                    mock.patch.object(agent_convert.Path, "home", return_value=self.home):
                self.assertEqual(agent_convert.main(), 0)
            self.assertEqual(out.getvalue(), "")
            return [x for x in err.getvalue().splitlines() if "gone@m" in x]
        self.assertEqual(told(), [])
        for _ in range(2):
            folder.rename(moved)
            self.assertEqual(len(self.run_it(dry_run=True)["warnings"]), 1)      # 試しに動かした回は、控えない
            self.assertEqual(told(), [f"WARN: agent_convert: skills: プラグイン gone@m のフォルダが無いので、その分を配れない: {folder}"])
            self.assertEqual(told(), [])
            self.assertEqual(len([x for x in self.run_it()["kept"] if "gone@m" in x]), 1)
            moved.rename(folder)
            self.assertEqual(told(), [])
            self.assertNotIn("missing_plugins", json.loads(self.state.read_text()))

    def test_link_updated_just_before_a_stop_stays_when_the_new_folder_is_gone(self):
        """リンクを張り替えた直後に止まり、次の回の前に新しいフォルダが無くなった。台帳はまだ前のリンク先を指している。"""
        self.skill(self.plugin("p@m"), "s")
        self.run_it()
        new = self.home / "plugins" / "new"
        self.skill(new / "skills", "s")
        i = self.home / ".claude" / "plugins" / "installed_plugins.json"
        i.write_text(json.dumps({"plugins": {"p@m": [{"scope": "user", "installPath": str(new)}]}}))
        real = Path.symlink_to

        def stop(path, *a, **kw):
            real(path, *a, **kw)
            raise KeyboardInterrupt
        with mock.patch.object(Path, "symlink_to", stop):
            self.assertRaises(KeyboardInterrupt, self.run_it)
        shutil.rmtree(new)
        for _ in range(2):
            r = self.run_it()
            self.assertEqual((r["errors"], [x for x in r["removed"] if "codex" in x]), ([], []))
            self.assertEqual(os.readlink(self.codex / "s"), str(new / "skills" / "s"))
        back = self.skill(new / "skills", "s")      # 戻れば、自分の物として扱い続ける
        self.assertEqual(self.run_it()["errors"], [])
        self.assertEqual(os.readlink(self.codex / "s"), str(back))
        i.write_text('{"plugins": {}}')
        self.assertIn("skills/codex: s", self.run_it()["removed"])

    def test_usable_folder_of_the_same_plugin_takes_over(self):
        """同じプラグインの版が 2 つ並び、片方だけ無い。使える版にあれば付け替え、使える版から配った分は残さない。"""
        cache = self.home / ".claude" / "plugins" / "cache" / "m" / "p"
        self.plugin("p@m")
        i = self.home / ".claude" / "plugins" / "installed_plugins.json"
        for name in ("s", "only-old"):
            self.skill(cache / "1.0" / "skills", name)
        for name in ("s", "t"):
            self.skill(cache / "2.0" / "skills", name)
        i.write_text(json.dumps({"plugins": {"p@m": [
            {"scope": "user", "installPath": str(cache / v)} for v in ("1.0", "2.0")]}}))
        self.run_it()
        self.assertEqual(os.readlink(self.codex / "s"), str(cache / "1.0" / "skills" / "s"))
        shutil.rmtree(cache / "1.0")
        r = self.run_it()
        self.assertEqual((sorted(r["updated"]), r["removed"]), (["skills/agy: s", "skills/codex: s"], []))
        self.assertEqual(os.readlink(self.codex / "s"), str(cache / "2.0" / "skills" / "s"))
        self.assertTrue((self.codex / "only-old").is_symlink())
        shutil.rmtree(cache / "2.0" / "skills" / "t")
        self.assertEqual(sorted(self.run_it()["removed"]), ["skills/agy: t", "skills/codex: t"])
        self.assertTrue((self.codex / "only-old").is_symlink())

    def test_dead_link_to_the_source_removes_nothing(self):
        """正本のリンクか、途中のフォルダのリンクが切れているのは「置いていない」ではない。"""
        self.skill(self.plugin("p@m"), "s")
        self.run_it()
        plugins, moved = self.home / ".claude" / "plugins", self.home / "moved"
        for path in (plugins / "installed_plugins.json", self.home / ".claude" / "settings.json", plugins):
            path.rename(moved)
            path.symlink_to(self.home / "gone")
            r = self.run_it()
            self.assertTrue(any(x.startswith("skills: リンク先が無い") for x in r["errors"]), path)
            self.assertEqual(r["removed"], [], path)
            self.assertTrue((self.codex / "s").is_symlink() and (self.agy / "s").is_symlink(), path)
            path.unlink()
            moved.rename(path)
        (plugins / "installed_plugins.json").unlink()       # 本当に置いていなければ、正本から消えたとみなす
        self.assertEqual(sorted(self.run_it()["removed"]), ["skills/agy: s", "skills/codex: s"])

    def test_destination_inside_the_source_gets_nothing(self):
        """配る先が正本の skills フォルダか、その中を指していたら、正本の中に何も作らない。ほかのツールには配る。"""
        self.skill(self.plugin("p@m"), "s")
        self.codex.parent.mkdir()
        inner = self.config / "one" / "inner"
        inner.mkdir()
        listing = lambda: sorted(str(p) for p in self.config.rglob("*"))
        before = listing()
        for target in (self.config, self.home / ".claude" / "skills", inner):
            self.codex.symlink_to(target)
            for _ in range(3):
                r = self.run_it()
                self.assertEqual((r["errors"], [x for x in r["added"] + r["updated"] + r["removed"] if "codex" in x
                                                and x.startswith("skills")]), ([], []))
                self.assertEqual(len([x for x in r["kept"] if x.startswith("skills/codex: 配る先")]), 1)
                self.assertEqual(listing(), before)
            self.codex.unlink()
        self.assertTrue((self.agy / "s").is_symlink())
        self.codex.symlink_to(self.home / "elsewhere")       # 正本の外を指すリンクなら、今までどおり配る
        (self.home / "elsewhere").mkdir()
        self.run_it()
        self.assertTrue((self.home / "elsewhere" / "s").is_symlink())

    def test_source_of_the_wrong_type_removes_nothing(self):
        self.skill(self.plugin("p@m"), "s")
        self.run_it()
        listed = self.home / ".claude" / "plugins" / "installed_plugins.json"
        for path, key in ((listed, "plugins"), (self.home / ".claude" / "settings.json", "enabledPlugins")):
            good = path.read_text()
            for bad in ([], None, "", 0) + (({"p@m": {}},) if key == "plugins" else ()):
                path.write_text(json.dumps({key: bad}))
                r = self.run_it()
                self.assertEqual((len([x for x in r["errors"] if x.startswith("skills: ")]), r["removed"]), (1, []),
                                 (key, bad))
            path.write_text(good)
        self.assertTrue((self.codex / "s").is_symlink())

    def test_plugin_moved_to_new_version(self):
        self.skill(self.plugin("p@m"), "s")
        self.run_it()
        new = self.home / "plugins" / "p-2"
        self.skill(new / "skills", "s")
        i = self.home / ".claude" / "plugins" / "installed_plugins.json"
        i.write_text(json.dumps({"plugins": {"p@m": [{"scope": "user", "installPath": str(new)}]}}))
        r = self.run_it()
        self.assertEqual(os.readlink(self.codex / "s"), str(new / "skills" / "s"))
        self.assertEqual(len(r["updated"]), 2)

    def test_name_clash_prefers_own_skill(self):
        self.skill(self.plugin("p@m"), "one")
        r = self.run_it()
        self.assertEqual(os.readlink(self.codex / "one"), str(self.config / "one"))
        self.assertTrue(any("p@m" in x for x in r["kept"]))

    def test_unreadable_source_removes_nothing(self):
        self.skill(self.plugin("p@m"), "s")
        self.run_it()
        (self.home / ".claude" / "settings.json").write_text("{")
        self.assertTrue(self.run_it()["errors"])
        self.assertTrue((self.codex / "s").is_symlink())
        (self.home / ".claude" / "skills").unlink()
        self.assertTrue(self.run_it()["errors"])
        self.assertTrue((self.codex / "one").is_symlink())

    def test_broken_ledger_stops(self):
        self.run_it()
        self.state.write_text("{")
        self.skill(self.config, "two")
        self.assertTrue(self.run_it()["errors"])
        self.assertFalse(os.path.lexists(self.codex / "two"))
        self.assertEqual(self.state.read_text(), "{")

    def test_dry_run_writes_nothing(self):
        r = self.run_it(dry_run=True)
        self.assertEqual(len([x for x in r["added"] if x.startswith("skills")]), 2)
        self.assertFalse(self.codex.exists())
        self.assertFalse((self.home / ".codex" / "hooks.json").exists())
        self.assertFalse(self.state.exists())

    def test_body_over_the_limit_is_reported(self):
        (self.config / "one" / "SKILL.md").write_text("---\nname: one\n---\n" + "あ" * 9000, encoding="utf-8")
        r = self.run_it()
        self.assertEqual([x.split(":")[0] for x in r["kept"] if "上限" in x], ["skills/agy"])
        self.assertTrue((self.agy / "one").is_symlink())

    def test_body_that_is_not_utf8_does_not_stop_the_rest(self):
        text = b"---\nname: one\n---\n" + "あ".encode("cp932") * 13000
        (self.config / "one" / "SKILL.md").write_bytes(text)
        self.skill(self.config, "two")
        r = self.run_it()
        self.assertEqual(([x for x in r["errors"] if "skills" in x], len([x for x in r["kept"] if "26000 バイト" in x])),
                         ([], 1))
        with mock.patch.object(Path, "read_bytes", side_effect=PermissionError):    # 読めないとき
            self.skill(self.config, "three")
            self.assertEqual([x for x in self.run_it()["errors"] if "skills" in x], [])
        for base in (self.codex, self.agy):
            self.assertEqual(sorted(p.name for p in base.iterdir()), ["one", "three", "two"])


class CodexBridgeTest(Case):
    def test_registered_only_when_the_manifest_has_no_codex_entries(self):
        hooks = self.home / ".codex" / "hooks.json"
        manifest = self.config.parent / "hooks" / "hooks-manifest.json"
        manifest.parent.mkdir()
        for text in ("", "{", "{}", '{"hooks": ["x"]}', '{"hooks": [{"targets": null}]}',
                     '{"hooks": [{"targets": ["claude"]}, {"targets": ["claude", "codex"]}]}'):
            manifest.write_text(text)
            r = self.run_it()
            self.assertEqual(len([x for x in r["kept"] if x.startswith("hooks/codex")]), 1, text)
            self.assertFalse(hooks.exists(), text)
        manifest.write_text('{"hooks": [{"targets": ["claude"]}]}')
        # hooks_apply.py が書いた項目が hooks.json に残っているか、消えたと確かめられない間も登録しない
        record = self.home / ".claude" / "hooks-manifest-state.json"
        entry = lambda command: json.dumps({"hooks": {"Stop": [{"hooks": [{"type": "command", "command": command}]}]}})
        wrote = '{"codex": [["Stop", "gate"]]}'
        for state, there in ((None, None), ("{", None), ("[]", None), ('{"claude": []}', None), ('{"codex": [1]}', None),
                             (wrote, entry("gate")), (wrote, "{"), (wrote, '{"hooks": {"Stop": [{}]}}'),
                             ('{"codex": []}', entry("python3 /h/.codex/hooks/manifest_wrap_0a.py"))):
            for path, text in ((record, state), (hooks, there)):
                path.unlink(missing_ok=True)
                if text is not None:
                    path.write_text(text)
            r = self.run_it()
            self.assertEqual([x for x in r["added"] if x.startswith("hooks/")], [], (state, there))
            self.assertEqual(hooks.read_text() if hooks.exists() else None, there)
        # codex 向けの項目が最初から無い端末で、hooks_apply.py が書く控えの形。hooks.json がまだ無くても登録できる
        record.write_text('{\n  "claude": [["Stop", "gate"]],\n  "codex": []\n}\n')
        hooks.unlink()
        self.assertTrue(any(x.startswith("hooks/codex") for x in self.run_it(dry_run=True)["added"]))
        # 控えにあっても hooks.json に無ければ、残っていない。手で書かれた項目は妨げない
        record.write_text(wrote)
        hooks.write_text(entry("mine"))
        lock = self.home / ".claude-spool" / ".hooks_apply.lock"
        self.assertTrue(any(x.startswith("hooks/codex") for x in self.run_it(dry_run=True)["added"]))
        self.assertFalse(lock.exists())
        self.assertEqual(hooks.read_text(), entry("mine"))
        self.assertTrue(any(x.startswith("hooks/codex") for x in self.run_it()["added"]))
        self.assertIn("codex_hook_bridge.py", hooks.read_text())
        # 登録した後に codex 向けの項目が戻ったら、橋渡しは外さずに、2 回動くことを知らせる
        before = hooks.read_text()
        manifest.write_text('{"hooks": [{"targets": ["codex"]}]}')
        for dry in (True, False):
            r = self.run_it(dry_run=dry)
            self.assertEqual(len([x for x in r["errors"] if x.startswith("hooks/codex") and "2 回動く" in x]), 1)
            self.assertEqual([x for x in r["kept"] if x.startswith("hooks/codex")], [])
        manifest.write_text("{")
        r = self.run_it()
        self.assertEqual((r["errors"], len([x for x in r["kept"] if "登録済みのまま" in x])), ([], 1))
        self.assertEqual(hooks.read_text(), before)
        manifest.write_text('{"hooks": [{"targets": ["codex"]}]}')
        hooks.write_text("{")
        self.assertTrue(any("分からない" in x for x in self.run_it()["errors"]))
        self.assertEqual(hooks.read_text(), "{")

    def registers(self):
        return any(x.startswith("hooks/codex") for x in self.run_it(dry_run=True)["added"])

    def test_registered_where_the_manifest_is_not_placed(self):
        """manifest を置いていなければ項目なしとして登録する。リンク切れと、hooks_apply.py の書いた物が残る間は登録しない。"""
        hooks, record = self.home / ".codex" / "hooks.json", self.home / ".claude" / "hooks-manifest-state.json"
        folder = self.config.parent / "hooks"
        self.assertTrue(self.registers())
        for link in (folder, folder / "hooks-manifest.json"):
            link.symlink_to(self.home / "gone")
            self.assertFalse(self.registers(), link)
            link.unlink()
            folder.mkdir(exist_ok=True)
        entry = {"hooks": {"Stop": [{"hooks": [{"type": "command", "command": "gate"}]}]}}
        hooks.write_text(json.dumps(entry))
        for text, want in (("{", False), ('{"codex": [["Stop", "gate"]]}', False), ('{"codex": []}', True)):
            record.write_text(text)
            self.assertEqual(self.registers(), want, text)
        record.unlink()
        self.assertTrue(any(x.startswith("hooks/codex") for x in self.run_it()["added"]))
        self.assertIn("codex_hook_bridge.py", hooks.read_text())
        self.assertIn("gate", hooks.read_text())

    def test_manifest_is_looked_for_where_hooks_apply_looks(self):
        """HOOKS_MANIFEST か、hooks_apply.py の実体の隣。"""
        text = '{"hooks": [{"targets": ["codex"]}]}'
        named, real = self.home / "named.json", self.home / "real"
        named.write_text(text)
        with mock.patch.dict(os.environ, {"HOOKS_MANIFEST": str(named)}):
            self.assertFalse(self.registers())
        self.assertTrue(self.registers())
        real.mkdir()
        (real / "hooks_apply.py").write_text("")
        (real / "hooks-manifest.json").write_text(text)
        (self.config.parent / "hooks").mkdir()
        (self.config.parent / "hooks" / "hooks_apply.py").symlink_to(real / "hooks_apply.py")
        self.assertFalse(self.registers())


class ReplaceTextTest(Case):
    def setUp(self):
        super().setUp()
        self.file = self.home / "d" / "f"
        self.file.parent.mkdir()
        self.file.write_text("前")

    def acl(self, path, name, uid=12345):
        """名前を挙げた利用者 1 人に読むことを許す ACL を付ける。付けられない置き場なら飛ばす。"""
        rows = ((1, 6, 0xffffffff), (2, 4, uid), (4, 4, 0xffffffff), (16, 4, 0xffffffff), (32, 0, 0xffffffff))
        try:
            os.setxattr(path, name, struct.pack("<I", 2) + b"".join(struct.pack("<HHI", *r) for r in rows))
        except (AttributeError, OSError):
            self.skipTest("ACL を付けられない置き場")

    def test_group_is_kept(self):
        other = [g for g in os.getgroups() if g != os.getgid()]
        if not other:
            self.skipTest("ほかのグループに入っていない")
        os.chown(self.file, -1, other[0])
        self.file.chmod(0o640)
        agent_convert.replace_text(self.file, "後")
        st = self.file.stat()
        self.assertEqual((self.file.read_text(), st.st_gid, st.st_mode & 0o777), ("後", other[0], 0o640))

    def test_owner_that_cannot_be_kept_stops_the_write(self):
        with mock.patch.object(agent_convert.os, "fchown", side_effect=PermissionError("x")), \
                mock.patch.object(agent_convert.os, "fstat", return_value=mock.Mock(st_uid=-5, st_gid=-5)):
            self.assertRaises(OSError, agent_convert.replace_text, self.file, "後")
        self.assertEqual((self.file.read_text(), len(list(self.file.parent.iterdir()))), ("前", 1))

    def test_inherited_acl_is_not_added(self):
        self.acl(self.file.parent, "system.posix_acl_default")
        self.assertNotIn("system.posix_acl_access", os.listxattr(self.file))
        for path in (self.file, self.file.parent / "new"):
            agent_convert.replace_text(path, "後")
            self.assertEqual((path.read_text(), "system.posix_acl_access" in os.listxattr(path)), ("後", False))

    def test_own_acl_is_kept(self):
        self.acl(self.file, "system.posix_acl_access")
        before = os.getxattr(self.file, "system.posix_acl_access")
        agent_convert.replace_text(self.file, "後")
        self.assertEqual((self.file.read_text(), os.getxattr(self.file, "system.posix_acl_access")), ("後", before))

    def test_change_made_meanwhile_is_kept(self):
        real = agent_convert.keep_access

        def edited(path, fd, tmp):
            real(path, fd, tmp)
            path.write_text("利用者")
        with mock.patch.object(agent_convert, "keep_access", edited):
            self.assertRaises(agent_convert.SourceError, agent_convert.replace_text, self.file, "後", "前")
        self.assertEqual(self.file.read_text(), "利用者")


# hermes config get / set / unset の代わり。中身は HERMES_HOME の config.yaml に JSON で置く
FAKE_HERMES = r"""#!/usr/bin/env python3
import json, os, sys
home = os.environ["HERMES_HOME"]
if sys.argv[1:3] == ["--profile", "default"]:
    del sys.argv[1:3]
elif os.path.basename(os.path.dirname(home)) != "profiles":     # 本物と同じく、選ばれているプロファイルへ移る
    active = os.path.join(home, "active_profile")
    if os.path.exists(active):
        home = os.path.join(home, "profiles", open(active).read().strip())
path = os.path.join(home, "config.yaml")
open(os.path.join(home, "calls"), "a").write(sys.argv[2] + "\n")
data = json.load(open(path))
verb, keys = sys.argv[2], sys.argv[3].split(".")
at = data
for k in keys[:-1]:
    at = at.setdefault(k, {}) if verb == "set" else at.get(k, {})
if verb == "get":
    if keys[-1] not in at:
        sys.exit("Config key not set: " + sys.argv[3])
    def shown(v, key=""):       # 本物と同じく、--raw が無ければ鍵らしい名前の値を伏せる
        if isinstance(v, dict):
            return {k: shown(x, k) for k, x in v.items()}
        if isinstance(v, list):
            return [shown(x) for x in v]
        secret = key.lower().endswith(("authorization", "_key", "_token"))
        return v[:4] + "..." + v[-4:] if secret and "--raw" not in sys.argv else v
    print(os.path.expandvars(json.dumps(shown(at[keys[-1]]))))     # 本物も、変数を展開した値を返す
else:
    if verb == "set":
        at[keys[-1]] = json.loads(sys.argv[4])
    else:
        del at[keys[-1]]
    json.dump(data, open(path, "w"))
"""


class HermesSkillsTest(Case):
    MINE = "~/.claude-spool/convert-skills/hermes"

    def setUp(self):
        super().setUp()
        self.hermes = self.home / ".hermes"
        self.hermes.mkdir()
        self.conf = self.hermes / "config.yaml"
        self.links = self.home / ".claude-spool" / "convert-skills" / "hermes"
        exe = self.home / ".local" / "bin" / "hermes"
        exe.parent.mkdir(parents=True)
        exe.write_text(FAKE_HERMES)
        exe.chmod(0o755)
        self.external("~/.claude/skills")
        self.s = self.skill(self.plugin("p@m"), "s")

    def external(self, *dirs):
        self.conf.write_text(json.dumps({"model": "m", "skills": {"external_dirs": list(dirs), "x": 1}}))

    def dirs(self):
        data = json.loads(self.conf.read_text())
        self.assertEqual((data["model"], data["skills"]["x"]), ("m", 1))
        return data["skills"]["external_dirs"]

    def disable(self):
        (self.home / ".claude" / "settings.json").write_text('{"enabledPlugins": {}}')

    def test_own_skill_wins_while_the_plugin_folder_is_missing(self):
        """古い版だけが残る間に、同じ名前の skill を自作した。Hermes は自作を直接読むので、リンクを外す。"""
        i = self.home / ".claude" / "plugins" / "installed_plugins.json"
        cache = self.home / ".claude" / "plugins" / "cache" / "m" / "p"

        def at(version):
            i.write_text(json.dumps({"plugins": {"p@m": [{"scope": "user", "installPath": str(cache / version)}]}}))
        old = [self.skill(cache / "1.0" / "skills", n) for n in ("s", "t")]
        at("1.0")
        self.run_it()
        at("2.0")       # 一覧だけが新しい版を指し、フォルダはまだ無い
        self.assertEqual(self.run_it()["removed"], [])
        self.assertEqual([os.readlink(self.links / d.name) for d in old], [str(d) for d in old])
        own = self.skill(self.config, "s")
        for removed in (["skills/hermes: s"], []):
            r = self.run_it()
            self.assertEqual((r["errors"], r["removed"]), ([], removed))
            self.assertFalse(os.path.lexists(self.links / "s"))
            self.assertEqual(os.readlink(self.links / "t"), str(old[1]))        # 自作の無い名前は残す
            for base in (self.codex, self.agy):
                self.assertEqual(os.readlink(base / "s"), str(own))
        self.assertTrue((old[0] / "SKILL.md").is_file())

    def test_listed_folder_stays_while_the_only_plugin_is_missing(self):
        self.run_it()
        shutil.rmtree(self.home / "plugins" / "p@m")
        r = self.run_it()
        self.assertEqual((r["removed"], self.dirs()), ([], ["~/.claude/skills", self.MINE]))
        self.assertTrue((self.links / "s").is_symlink())

    def test_missing_hermes_command_means_no_hermes(self):
        """コマンドが PATH にも決まった場所にも無ければ、エラーにせず飛ばす。どちらかにあれば行う。"""
        master = self.home / "claude-config" / "mcp.json"
        master.write_text('{"mcpServers": {"a": {"type": "http", "url": "http://127.0.0.1:1/"}}}')
        exe, other = self.home / ".local" / "bin" / "hermes", self.home / "opt" / "hermes"
        other.parent.mkdir()
        exe.rename(other)
        self.conf.write_text(json.dumps(dict(json.loads(self.conf.read_text()), hooks={})))
        before = self.conf.read_text()
        # にせの hermes を動かす python3 だけを置いた PATH。実行した環境に入っている hermes は見えない
        tools = self.home / "tools"
        tools.mkdir()
        (tools / "python3").symlink_to(sys.executable)
        dirs, state = ("~/.local/bin",), None
        with mock.patch.dict(os.environ, {"PATH": str(tools)}), mock.patch.object(bridge.base, "COMMAND_DIRS", dirs):
            self.assertIsNone(bridge.hermes_binary())
            self.assertEqual(bridge.register(), "none")
            r = self.run_it()
            state = self.state.read_text()
        self.assertEqual([x for x in r["errors"] + r["added"] if "hermes" in x], [])
        self.assertEqual((self.conf.read_text(), self.links.exists()), (before, False))
        self.assertTrue((self.codex / "s").is_symlink())        # ほかのツールの分は行う
        for path, places in ((f"{tools}:{other.parent}", dirs), (str(tools), dirs + (str(other.parent),))):
            self.conf.write_text(before)        # 登録も配布もしていない所から始める
            for mark in ("claude-hook-bridge.registered", "shell-hooks-allowlist.json"):
                (self.hermes / mark).unlink(missing_ok=True)
            self.state.write_text(state)
            shutil.rmtree(self.links, ignore_errors=True)
            with mock.patch.dict(os.environ, {"PATH": path}), mock.patch.object(bridge.base, "COMMAND_DIRS", places):
                self.assertEqual(bridge.hermes_binary(), str(other))
                self.assertEqual([x for x in self.run_it()["errors"] if "hermes" in x], [])
                self.assertEqual(self.dirs(), ["~/.claude/skills", self.MINE])
                self.assertEqual(bridge.register(), "written")

    def test_hermes_command_is_looked_for_in_order(self):
        """~/.local/bin、PATH、残りの決まった場所の順。実行できない物は飛ばす。MCP のコマンドは PATH を見ない。"""
        local, path, fixed = (self.home / d / "hermes" for d in (".local/bin", "on-path", "fixed"))
        for p in (path, fixed):
            p.parent.mkdir()
            shutil.copy2(local, p)
        with mock.patch.dict(os.environ, {"PATH": str(path.parent)}), \
                mock.patch.object(bridge.base, "COMMAND_DIRS", ("~/.local/bin", str(fixed.parent))):
            self.assertEqual(bridge.hermes_binary(), str(local))
            local.chmod(0o644)
            self.assertEqual(bridge.hermes_binary(), str(path))
            self.assertEqual(agent_convert.find_command("hermes", self.home), str(fixed))
            path.unlink()
            self.assertEqual(bridge.hermes_binary(), str(fixed))
            fixed.unlink()
            self.assertIsNone(bridge.hermes_binary())

    def test_only_plugin_skills_are_linked_and_the_folder_is_listed_last(self):
        self.assertEqual(self.run_it()["errors"], [])
        self.assertEqual([p.name for p in self.links.iterdir()], ["s"])
        self.assertEqual(os.readlink(self.links / "s"), str(self.s))
        self.assertEqual(self.dirs(), ["~/.claude/skills", self.MINE])
        self.assertEqual(json.loads(self.state.read_text())["skill_dirs"]["hermes"],
                         {"skills.external_dirs": self.MINE})

    def test_links_of_skipped_plugins_are_removed_from_every_tool(self):
        """除く決まりができる前に配った分は、正本から消えた物と同じに外す。後で変えられたリンクには触れない。"""
        names = {"codex@openai-codex": ["codex-cli-runtime", "codex-result-handling", "gpt-5-4-prompting"],
                 "agy@agy-staff": ["ask", "brain", "implementer", "jobs", "lead", "researcher", "reviewer", "staffer"]}
        for plugin, skills in names.items():
            for name in skills:
                self.skill(self.plugin(plugin), name)
        gone = sorted(sum(names.values(), []))
        places = {"codex": (self.codex, ["one", "s"]), "agy": (self.agy, ["one", "s"]), "hermes": (self.links, ["s"])}
        listed = lambda base: sorted(p.name for p in base.iterdir())
        with mock.patch.object(agent_convert, "SKIP_SKILL_PLUGINS", ()):
            self.assertEqual(self.run_it()["errors"], [])
        for base, rest in places.values():
            self.assertEqual(listed(base), sorted(gone + rest))
        mine = self.skill(self.home / "other", "ask")
        for base, _ in places.values():
            (base / "ask").unlink()
            (base / "ask").symlink_to(mine)
        self.assertEqual(len(self.run_it(dry_run=True)["removed"]), 30)
        r = self.run_it()
        self.assertEqual((r["errors"], sorted(r["removed"])),
                         ([], sorted(f"skills/{t}: {n}" for t in places for n in gone if n != "ask")))
        state = json.loads(self.state.read_text())
        for tool, (base, rest) in places.items():
            self.assertEqual(listed(base), sorted(["ask"] + rest))
            self.assertEqual(os.readlink(base / "ask"), str(mine))
            self.assertEqual(sorted(state["skills"][tool]), rest)
        self.assertEqual(self.dirs(), ["~/.claude/skills", self.MINE])
        r = self.run_it()
        self.assertEqual((r["added"], r["updated"], r["removed"], r["errors"]), ([], [], [], []))

    def test_second_run_changes_nothing_and_does_not_start_hermes(self):
        self.run_it()
        before = self.conf.read_text(), (self.hermes / "calls").read_text(), self.state.read_text()
        r = self.run_it()
        self.assertEqual((r["added"], r["updated"], r["removed"], r["errors"]), ([], [], [], []))
        self.assertEqual((self.conf.read_text(), (self.hermes / "calls").read_text(), self.state.read_text()), before)

    def test_only_our_entry_is_removed(self):
        self.run_it()
        self.external("~/.claude/skills", self.MINE, "~/later")
        self.disable()
        self.assertEqual(self.run_it()["errors"], [])
        self.assertEqual(self.dirs(), ["~/.claude/skills", "~/later"])
        self.assertEqual(list(self.links.iterdir()), [])
        self.assertEqual(json.loads(self.state.read_text())["skill_dirs"]["hermes"], {})

    def test_same_entry_written_by_hand_is_not_taken_over(self):
        self.external(self.MINE, "~/.claude/skills")
        self.run_it()
        self.disable()
        self.run_it()
        self.assertEqual(self.dirs(), [self.MINE, "~/.claude/skills"])

    def test_no_plugin_skills_leaves_hermes_alone(self):
        self.disable()
        before = self.conf.read_text()
        self.assertEqual(self.run_it()["errors"], [])
        self.assertEqual(self.conf.read_text(), before)
        self.assertFalse((self.hermes / "calls").exists())
        self.assertFalse(self.links.exists())

    def test_list_that_does_not_exist_yet(self):
        self.conf.write_text('{"model": "m", "skills": {"x": 1}}')
        self.run_it()
        self.assertEqual(self.dirs(), [self.MINE])

    def test_list_with_variables_is_not_written_back(self):
        """hermes config は変数を展開した値を返す。並びごと書き戻すと、利用者の書いた変数が消える。"""
        with mock.patch.dict(os.environ, {"WORK_ROOT": "/srv/work"}):
            self.external("${WORK_ROOT}/skills")
            for dry in (True, False, False):
                r = self.run_it(dry_run=dry)
                self.assertEqual((len(r["errors"]), "手で足す" in r["errors"][0]), (1, True))
                self.assertFalse([x for x in r["added"] if "external_dirs" in x])
                self.assertEqual(self.dirs(), ["${WORK_ROOT}/skills"])
            self.external("${WORK_ROOT}/skills", self.MINE)         # 手で足せば、エラーは出なくなる
            self.assertEqual(self.run_it()["errors"], [])
            self.external("~/a")
            self.run_it()
            self.external("${WORK_ROOT}/skills", self.MINE)         # 自分で足した後に、変数が増えた
            self.disable()
            for _ in range(2):
                self.assertTrue(any("手で外す" in x for x in self.run_it()["errors"]))
            self.assertEqual(self.dirs(), ["${WORK_ROOT}/skills", self.MINE])
            self.external("${WORK_ROOT}/skills")
            self.assertEqual(self.run_it()["errors"], [])
            self.external(self.MINE)

    def test_unexpected_form_is_not_overwritten(self):
        self.conf.write_text('{"skills": {"external_dirs": "~/one"}}')
        before = self.conf.read_text()
        self.assertTrue(any("external_dirs" in x for x in self.run_it()["errors"]))
        self.assertEqual(self.conf.read_text(), before)

    def test_unreadable_source_keeps_the_entry(self):
        self.run_it()
        (self.home / ".claude" / "settings.json").write_text("{")
        self.assertTrue(self.run_it()["errors"])
        self.assertEqual(self.dirs(), ["~/.claude/skills", self.MINE])
        self.assertTrue((self.links / "s").is_symlink())

    def test_failed_write_is_retried(self):
        with mock.patch.object(agent_convert.HermesConfig, "put", side_effect=agent_convert.SourceError("x")):
            self.assertTrue(self.run_it()["errors"])
        self.assertEqual(self.dirs(), ["~/.claude/skills"])
        self.assertEqual(self.run_it()["errors"], [])
        self.assertEqual(self.dirs(), ["~/.claude/skills", self.MINE])

    def test_dry_run_writes_nothing(self):
        before = self.conf.read_text()
        r = self.run_it(dry_run=True)
        self.assertEqual(len([x for x in r["added"] if x.startswith("skills/hermes")]), 2)
        self.assertEqual(self.conf.read_text(), before)
        self.assertFalse(self.links.exists())
        self.assertFalse(self.state.exists())


class SyncedPluginTest(Case):
    ID = "SECRET-ACCOUNT"       # 置き場所の名前の代わり。台帳と出力に出てはいけない

    def setUp(self):
        super().setUp()
        self.synced = self.home / ".claude" / "plugins" / "synced"
        self.base = self.synced / self.ID
        self.s = self.skill(self.base / "pm" / "skills", "s")
        self.manifest()

    def manifest(self, base=None, applied=("id-pm",), names=("pm",)):
        (base or self.base).joinpath("manifest.json").write_text(json.dumps({
            "plugins": [{"pluginId": "id-" + n, "name": n} for n in names], "appliedListIds": list(applied)}))

    def run_it(self, **kw):
        """どの場面でも、置き場所の名前が台帳と出力に出ないことを一緒に確かめる。"""
        r = super().run_it(**kw)
        self.assertNotIn(self.ID, json.dumps(r))
        if self.state.exists():
            self.assertNotIn(self.ID, self.state.read_text())
        return r

    def test_linked_by_skill_name(self):
        self.assertEqual(self.run_it()["errors"], [])
        for base in (self.codex, self.agy):
            self.assertEqual(sorted(p.name for p in base.iterdir()), ["one", "s"])
            self.assertEqual(os.readlink(base / "s"), str(self.s))
        before = self.state.read_text()
        r = self.run_it()
        self.assertEqual((r["added"], r["updated"], r["removed"], r["errors"]), ([], [], [], []))
        self.assertEqual(self.state.read_text(), before)

    def test_plugins_that_call_the_other_tools_are_not_distributed(self):
        """同期されたプラグインも、名前とマーケットプレイスの両方で見分けて除く。前に配った分は外す。"""
        self.skill(self.base / "agy" / "skills", "ask")
        self.skill(self.base / "codex" / "skills", "codex-cli-runtime")

        def manifest(**markets):
            self.base.joinpath("manifest.json").write_text(json.dumps({
                "plugins": [dict({"pluginId": n, "name": n}, **({"marketplaceName": m} if m else {}))
                            for n, m in markets.items()], "appliedListIds": list(markets)}))
        both = ["ask", "codex-cli-runtime"]
        for markets, want in ((("other", "other"), both), (("agy-staff", "openai-codex"), []), ((None, None), both),
                              (("openai-codex", "agy-staff"), both), (("agy-staff", "openai-codex"), [])):
            manifest(pm="m", agy=markets[0], codex=markets[1])
            self.assertEqual(self.run_it()["errors"], [])
            for base in (self.codex, self.agy):
                self.assertEqual(sorted(p.name for p in base.iterdir()), sorted(want + ["one", "s"]), markets)

    def test_hermes_gets_it_like_other_plugins(self):
        hermes = self.home / ".hermes"
        hermes.mkdir()
        (hermes / "config.yaml").write_text('{"skills": {"external_dirs": ["~/.claude/skills"]}}')
        exe = self.home / ".local" / "bin" / "hermes"
        exe.parent.mkdir(parents=True)
        exe.write_text(FAKE_HERMES)
        exe.chmod(0o755)
        self.assertEqual(self.run_it()["errors"], [])
        links = self.home / ".claude-spool" / "convert-skills" / "hermes"
        self.assertEqual([p.name for p in links.iterdir()], ["s"])
        self.assertEqual(json.loads((hermes / "config.yaml").read_text())["skills"]["external_dirs"],
                         ["~/.claude/skills", "~/.claude-spool/convert-skills/hermes"])

    def test_missing_plugin_folder_removes_nothing(self):
        self.run_it()
        shutil.rmtree(self.base / "pm")
        r = self.run_it()
        self.assertEqual((r["errors"], r["removed"]), ([], []))
        self.assertEqual(len([x for x in r["kept"] if "pm のフォルダが無い" in x]), 1)
        self.assertEqual(os.readlink(self.codex / "s"), str(self.s))

    def test_one_of_two_synced_folders_is_missing(self):
        """置き場所の名前を伏せた台帳でも、消えたフォルダの分だけを見分ける。"""
        other = self.synced / ("Z-" + self.ID)
        for name in ("s", "t"):
            self.skill(other / "pm" / "skills", name)
        self.skill(self.base / "pm" / "skills", "only-gone")
        self.manifest(other)
        self.run_it()
        self.assertEqual(os.readlink(self.codex / "s"), str(self.s))
        shutil.rmtree(self.base / "pm")
        r = self.run_it()
        self.assertEqual((sorted(r["updated"]), r["removed"]), (["skills/agy: s", "skills/codex: s"], []))
        self.assertEqual(os.readlink(self.codex / "s"), str(other / "pm" / "skills" / "s"))
        shutil.rmtree(other / "pm" / "skills" / "t")
        self.assertEqual(sorted(self.run_it()["removed"]), ["skills/agy: t", "skills/codex: t"])
        self.assertTrue((self.codex / "only-gone").is_symlink())

    def test_synced_folder_comes_before_another_plugin(self):
        """端末の p@m が無くなったら、間にある q@m ではなく、同期された p@m に付け替える。次の回も変わらない。"""
        mine = self.skill(self.plugin("p@m"), "x")
        other = self.skill(self.plugin("q@m"), "x")
        synced = self.skill(self.base / "p" / "skills", "x")
        (self.base / "manifest.json").write_text(json.dumps({"plugins": [
            {"pluginId": "i", "name": "p", "marketplaceName": "m"}], "appliedListIds": ["i"]}))
        self.run_it()
        self.assertEqual(os.readlink(self.codex / "x"), str(mine))
        shutil.rmtree(self.home / "plugins" / "p@m")
        self.assertEqual(sorted(self.run_it()["updated"]), ["skills/agy: x", "skills/codex: x"])
        r = self.run_it()
        self.assertEqual((r["updated"], os.readlink(self.codex / "x")), ([], str(synced)))
        shutil.rmtree(self.base / "p" / "skills" / "x")     # 同じプラグインから取れなければ、優先の順に選ぶ
        self.run_it()
        self.assertEqual(os.readlink(self.codex / "x"), str(other))
        own = self.skill(self.config, "x")
        self.run_it()
        self.assertEqual(os.readlink(self.codex / "x"), str(own))

    def test_same_name_from_another_marketplace_does_not_take_over(self):
        def manifest(base, market):
            (base / "manifest.json").write_text(json.dumps({"plugins": [
                {"pluginId": "i", "name": "pm", "marketplaceName": market}], "appliedListIds": ["i"]}))
        other = self.synced / ("Z-" + self.ID)
        self.skill(other / "pm" / "skills", "s")
        manifest(self.base, "a")
        manifest(other, "b")
        self.run_it()
        shutil.rmtree(self.base / "pm")
        r = self.run_it()
        self.assertEqual((r["updated"], r["removed"]), ([], []))
        self.assertEqual(os.readlink(self.codex / "s"), str(self.s))

    def test_not_applied_is_not_linked(self):
        self.skill(self.base / "other" / "skills", "x")
        self.manifest(names=("pm", "other"))
        self.run_it()
        self.assertTrue((self.codex / "s").is_symlink())
        self.assertFalse(os.path.lexists(self.codex / "x"))

    def test_removed_when_no_longer_applied_or_gone(self):
        for gone in (lambda: self.manifest(applied=()), (self.base / "manifest.json").unlink,
                     lambda: shutil.rmtree(self.synced)):
            self.manifest()
            self.run_it()
            self.assertTrue((self.codex / "s").is_symlink())
            gone()
            self.assertEqual(len(self.run_it()["removed"]), 2)
            self.assertFalse(os.path.lexists(self.codex / "s"))
            self.assertTrue((self.codex / "one").is_symlink())

    def test_unreadable_manifest_adds_and_removes_nothing(self):
        for text in ("{", "", "{}", '{"plugins": {}, "appliedListIds": []}'):
            (self.base / "manifest.json").write_text(text)
            self.assertTrue(self.run_it()["errors"], text)
            self.assertFalse(os.path.lexists(self.codex / "s"))
        self.manifest()
        self.run_it()
        (self.base / "manifest.json").write_text("{")
        self.assertTrue(self.run_it()["errors"])
        self.assertTrue((self.codex / "s").is_symlink())

    def test_name_that_leaves_the_folder_is_refused(self):
        self.manifest(applied=("id-../x",), names=("../x",))
        self.assertTrue(self.run_it()["errors"])

    def test_priority(self):
        self.skill(self.base / "pm" / "skills", "one")
        installed = self.skill(self.plugin("p@m"), "s")
        r = self.run_it()
        self.assertEqual(os.readlink(self.codex / "one"), str(self.config / "one"))
        self.assertEqual(os.readlink(self.codex / "s"), str(installed))
        self.assertEqual(len([x for x in r["kept"] if "同じ名前" in x]), 2)

    def test_folder_renamed(self):
        self.run_it()
        new = self.synced / (self.ID + "-2")
        self.base.rename(new)
        self.assertEqual(len(self.run_it()["updated"]), 2)
        self.assertEqual(os.readlink(self.codex / "s"), str(new / "pm" / "skills" / "s"))

    def test_same_link_made_by_hand_is_not_taken_over(self):
        self.codex.mkdir(parents=True)
        (self.codex / "s").symlink_to(self.synced / "old" / "pm" / "skills" / "s")
        self.run_it()
        self.assertEqual(os.readlink(self.codex / "s"), str(self.synced / "old" / "pm" / "skills" / "s"))
        self.manifest(applied=())
        self.run_it()
        self.assertTrue((self.codex / "s").is_symlink())

    def test_link_moved_to_another_folder_by_hand_is_kept(self):
        self.run_it()
        other = str(self.synced / "other" / "pm" / "skills" / "s")
        (self.codex / "s").unlink()
        (self.codex / "s").symlink_to(other)
        self.assertTrue(any("skills/codex: s" in x for x in self.run_it()["kept"]))
        self.assertEqual(os.readlink(self.codex / "s"), other)
        self.run_it()
        self.assertEqual(os.readlink(self.codex / "s"), other)
        self.manifest(applied=())
        self.run_it()
        self.assertEqual(os.readlink(self.codex / "s"), other)
        self.assertFalse(os.path.lexists(self.agy / "s"))

    def test_failed_link_does_not_show_the_folder(self):
        def fail(link, target, **_):
            raise OSError(1, "x", str(target), None, str(link))
        with mock.patch.object(Path, "symlink_to", fail):
            self.assertTrue(self.run_it()["errors"])


class McpTest(Case):
    def setUp(self):
        super().setUp()
        self.master = self.home / "claude-config" / "mcp.json"
        self.toml = self.home / ".codex" / "config.toml"
        self.json = self.home / ".gemini" / "config" / "mcp_config.json"
        self.json.write_text("")            # agy が最初に置く空のファイル
        self.uvx = self.home / ".local" / "bin" / "uvx"
        self.uvx.parent.mkdir(parents=True)
        self.command(self.uvx, "#!/bin/sh\n")
        self.servers(blender={"command": "$HOME/.local/bin/uvx", "args": ["blender-mcp"], "env": {"PORT": "9877"}})

    def command(self, path, text):
        path.write_text(text)
        path.chmod(0o755)

    def servers(self, **kw):
        self.master.write_text(json.dumps({"mcpServers": kw}))

    def codex_servers(self):
        return agent_convert.tomllib.loads(self.toml.read_text())["mcp_servers"]

    @needs_toml
    def test_written_to_codex_and_agy(self):
        self.assertEqual(self.run_it()["errors"], [])
        want = {"command": str(self.uvx), "args": ["blender-mcp"], "env": {"PORT": "9877"}}
        self.assertEqual(self.codex_servers(), {"blender": want})
        self.assertEqual(json.loads(self.json.read_text()), {"mcpServers": {"blender": want}})
        before = self.toml.read_text(), self.json.read_text(), self.state.read_text()
        r = self.run_it()
        self.assertEqual((r["added"], r["updated"], r["removed"]), ([], [], []))
        self.assertEqual((self.toml.read_text(), self.json.read_text(), self.state.read_text()), before)

    @needs_toml
    def test_url_and_headers_use_each_tools_names(self):
        self.servers(web={"type": "http", "url": "https://example.com/mcp", "headers": {"X-A": "b"}},
                     old={"type": "sse", "url": "https://example.com/sse"})
        r = self.run_it()
        self.assertEqual(self.codex_servers(),
                         {"web": {"url": "https://example.com/mcp", "http_headers": {"X-A": "b"}}})
        self.assertEqual(json.loads(self.json.read_text())["mcpServers"],
                         {"web": {"url": "https://example.com/mcp", "headers": {"X-A": "b"}}})
        self.assertEqual(len([x for x in r["kept"] if "sse" in x]), 2)

    @needs_toml
    def test_hand_written_server_and_the_rest_of_the_file_are_kept(self):
        hand = ('# 先頭のメモ\nmodel = "x"\n\n[mcp_servers.blender]\ncommand = "/hand"  # 手書き\n\n'
                '[mcp_servers.blender.env]\nA = "1"\n\n# features のメモ\n[features]\nhooks = true\n')
        self.toml.write_text(hand)
        self.toml.chmod(0o640)
        self.json.write_text('{"other": 1, "mcpServers": {"blender": {"command": "/hand"}}}')
        r = self.run_it()
        self.assertEqual(self.toml.read_text(), hand)
        self.assertEqual(json.loads(self.json.read_text())["mcpServers"], {"blender": {"command": "/hand"}})
        self.assertEqual(len([x for x in r["kept"] if "blender" in x]), 2)
        # 別の名前を足して、変えて、消しても、手書きの行は 1 文字も変わらない
        self.servers(mine={"command": "uvx", "args": ["a"]})
        self.run_it()
        self.assertTrue(self.toml.read_text().startswith(hand))
        self.servers(mine={"command": "uvx", "args": ["b"], "env": {"K": 'q"\\ あ'}})
        self.assertEqual(len(self.run_it()["updated"]), 2)
        self.assertEqual(self.codex_servers()["mine"]["env"], {"K": 'q"\\ あ'})
        self.assertTrue(self.toml.read_text().startswith(hand))
        self.servers()
        self.assertEqual(len(self.run_it()["removed"]), 2)
        self.assertEqual(self.toml.read_text().rstrip("\n"), hand.rstrip("\n"))
        self.assertEqual(self.toml.stat().st_mode & 0o777, 0o640)
        self.assertEqual(json.loads(self.json.read_text()),
                         {"other": 1, "mcpServers": {"blender": {"command": "/hand"}}})

    @needs_toml
    def test_changed_after_writing_is_kept(self):
        self.run_it()
        self.toml.write_text(self.toml.read_text().replace("9877", "1"))
        self.servers()
        self.run_it()
        self.assertEqual(self.codex_servers()["blender"]["env"], {"PORT": "1"})
        self.assertEqual(json.loads(self.json.read_text())["mcpServers"], {})

    def test_missing_command_and_other_variables_are_not_written(self):
        self.servers(gone={"command": "$HOME/none"}, var={"command": "uvx", "env": {"K": "${SECRET}"}})
        r = self.run_it()
        self.assertFalse(self.toml.exists())
        self.assertEqual(self.json.read_text(), "")
        self.assertEqual(len([x for x in r["kept"] if x.startswith("mcp")]), 2)

    @needs_toml
    def test_missing_or_broken_master_changes_nothing(self):
        self.run_it()
        before = self.toml.read_text()
        self.master.write_text("{")
        self.assertTrue(self.run_it()["errors"])
        self.master.unlink()
        self.assertEqual(self.run_it()["errors"], [])
        self.assertEqual(self.toml.read_text(), before)

    def test_unreadable_target_is_not_overwritten(self):
        self.toml.write_text("[broken")
        self.json.write_text("{")
        self.assertEqual(len([x for x in self.run_it()["errors"] if x.startswith("mcp")]), 2)
        self.assertEqual((self.toml.read_text(), self.json.read_text()), ("[broken", "{"))

    @needs_toml
    def test_dry_run_writes_nothing(self):
        self.assertEqual(len([x for x in self.run_it(dry_run=True)["added"] if x.startswith("mcp")]), 2)
        self.assertFalse(self.toml.exists())
        self.assertEqual(self.json.read_text(), "")

    def hermes_only(self):
        """Hermes だけがある端末にする。返すのは config.yaml。"""
        shutil.rmtree(self.home / ".codex")
        shutil.rmtree(self.home / ".gemini")
        home = self.home / ".hermes"
        home.mkdir()
        (home / "config.yaml").write_text('{"model": "m"}')
        self.command(self.home / ".local" / "bin" / "hermes", FAKE_HERMES)
        return home / "config.yaml"

    def test_hermes_write_that_stops_halfway_is_finished_next_time(self):
        conf = self.hermes_only()
        put = agent_convert.HermesConfig.put

        def fail_on_b(store, key, value, before):
            if key.endswith(".b"):
                raise agent_convert.SourceError("x")
            put(store, key, value, before)
        for args in (["1"], ["2"]):         # 初めて足すときと、書き換えるとき
            self.servers(a={"command": "uvx", "args": args}, b={"command": "uvx", "args": args})
            with mock.patch.object(agent_convert.HermesConfig, "put", fail_on_b):
                self.assertTrue(self.run_it()["errors"])
            r = self.run_it()
            self.assertEqual((r["errors"], r["kept"]), ([], []))
            got = json.loads(conf.read_text())["mcp_servers"]
            self.assertEqual([got[n]["args"] for n in ("a", "b")], [args, args])
        self.servers()
        self.run_it()
        self.assertEqual(json.loads(conf.read_text())["mcp_servers"], {})
        self.assertEqual(json.loads(self.state.read_text())["mcp_todo"], {"hermes": {}})

    SECRET = "dummy-secret-0123456789"

    def secret_server(self, **extra):
        self.servers(a={"command": "uvx", "env": {"FAKE_API_KEY": self.SECRET}, **extra},
                     b={"type": "http", "url": "https://example.com/mcp",
                        "headers": {"Authorization": "Bearer " + self.SECRET}})

    def test_hermes_masked_values_are_compared_unmasked(self):
        conf = self.hermes_only()
        for args in (["1"], ["2"]):         # 初めて足すときと、書き換えるとき
            self.secret_server(args=args)
            r = self.run_it()
            self.assertEqual((r["errors"], r["kept"]), ([], []))
            got = json.loads(conf.read_text())["mcp_servers"]
            self.assertEqual((got["a"]["args"], got["a"]["env"]["FAKE_API_KEY"], got["b"]["headers"]["Authorization"]),
                             (args, self.SECRET, "Bearer " + self.SECRET))
        conf.write_text(conf.read_text() + "\n")        # 設定が変わったので読み直すが、自分の物のまま
        r = self.run_it()
        self.assertEqual([r[k] for k in ("added", "updated", "kept", "errors")], [[]] * 4)
        self.servers()
        self.assertEqual(self.run_it()["errors"], [])
        self.assertEqual(json.loads(conf.read_text())["mcp_servers"], {})

    def test_hermes_values_are_not_shown_in_errors(self):
        conf = self.hermes_only()
        fail = "#!/bin/sh\necho \"出力 $* %s\"\necho \"診断 $* %s\" >&2\n" % (self.SECRET, self.SECRET)
        only = lambda verb, body: FAKE_HERMES.replace("data = json", "if sys.argv[2] == %r:\n    %s\ndata = json"
                                                      % (verb, body), 1)
        show = "print(sys.argv, %r); print(sys.argv, %r, file=sys.stderr); " % (self.SECRET, self.SECRET)
        timeout = subprocess.TimeoutExpired(["hermes", self.SECRET], 60, self.SECRET)
        broken = UnicodeDecodeError("utf-8", self.SECRET.encode(), 0, 1, "x")
        for name, fake, error in (
                ("読めない", fail + "exit 1\n", None), ("JSON でない", fail, None),
                ("書けない", only("set", show + "sys.exit(1)"), None),
                ("書いたふり", only("set", show + "sys.exit(0)"), None),
                ("形が違う", only("get", "print(json.dumps(%r)); sys.exit(0)" % self.SECRET), None),
                ("時間切れ", None, timeout), ("文字コード", None, broken)):
            conf.write_text("{}")
            self.state.unlink(missing_ok=True)
            self.secret_server()
            if fake:
                self.command(self.home / ".local" / "bin" / "hermes", fake)
            run = mock.patch("hermes_hook_bridge.run_hermes", side_effect=error) if error else contextlib.nullcontext()
            with run, mock.patch("sys.stdout", new_callable=io.StringIO) as out, \
                    mock.patch("sys.stderr", new_callable=io.StringIO) as err, mock.patch.object(sys, "argv", ["x"]):
                self.assertEqual(agent_convert.main(), 1, name)
            text = out.getvalue() + err.getvalue()
            self.assertIn("mcp/hermes: ", text, name)
            self.assertNotIn(self.SECRET, text, name)

    def test_hermes_profiles_are_kept_apart(self):
        conf = self.hermes_only()
        work = conf.parent / "profiles" / "work" / "config.yaml"
        work.parent.mkdir(parents=True)
        work.write_text("{}")
        self.skill(self.plugin("p@m"), "s")
        self.servers(blender={"command": "uvx"})
        self.assertEqual(self.run_it()["errors"], [])
        self.assertEqual(json.loads(work.read_text()), {})
        (conf.parent / "active_profile").write_text("work\n")
        before = conf.read_text()
        self.assertEqual(self.run_it()["errors"], [])
        got = json.loads(work.read_text())
        self.assertEqual((list(got["mcp_servers"]), got["skills"]["external_dirs"]),
                         (["blender"], ["~/.claude-spool/convert-skills/hermes"]))
        self.assertEqual(conf.read_text(), before)
        work.write_text("{}")               # プロファイルの設定だけが変わっても気づく
        self.run_it()
        self.assertEqual(list(json.loads(work.read_text())["mcp_servers"]), ["blender"])
        self.servers()
        self.run_it()
        self.assertEqual(json.loads(work.read_text())["mcp_servers"], {})
        (conf.parent / "active_profile").unlink()
        self.run_it()
        self.assertEqual(json.loads(conf.read_text())["mcp_servers"], {})

    def test_profile_switched_while_waiting_for_the_lock(self):
        """ロックを取るまでにプロファイルが切り替わっても、ロックした側の設定だけを書く。"""
        conf = self.hermes_only()
        active, work = conf.parent / "active_profile", conf.parent / "profiles" / "work" / "config.yaml"
        work.parent.mkdir(parents=True)
        work.write_text("{}")
        self.skill(self.plugin("p@m"), "s")
        self.servers(blender={"command": "uvx"})
        real, locked = bridge.config_lock, []

        def switched(home, wait=None):      # skills では既定から work へ、mcp では work から既定へ切り替わる
            locked.append(home)
            active.unlink() if active.exists() else active.write_text("work")
            return real(home, wait)
        with mock.patch.object(bridge, "config_lock", switched):
            self.assertEqual(self.run_it()["errors"], [])
        self.assertEqual(locked, [str(conf.parent), str(work.parent)])
        self.assertEqual((sorted(json.loads(conf.read_text())), sorted(json.loads(work.read_text()))),
                         (["model", "skills"], ["mcp_servers"]))
        state = json.loads(self.state.read_text())
        self.assertEqual((list(state["skill_dirs"]), list(state["mcp"])), (["hermes"], [f"hermes:{work.parent}"]))

    def test_hermes_home_outside_the_default_place(self):
        """~/.hermes が無くても、HERMES_HOME の置き場があれば配る。その置き場も無ければ何もしない。"""
        conf = self.hermes_only()
        moved = self.home / "srv" / "hermes"
        moved.parent.mkdir()
        conf.parent.rename(moved)
        self.skill(self.plugin("p@m"), "s")
        self.servers(blender={"command": "uvx"})
        for home, want in ((self.home / "none", ["model"]), (moved, ["mcp_servers", "model", "skills"])):
            with mock.patch.dict(os.environ, {"HERMES_HOME": str(home)}):
                self.assertEqual(self.run_it()["errors"], [])
            self.assertEqual(sorted(json.loads((moved / "config.yaml").read_text())), want)
        self.assertFalse(conf.parent.exists())

    @needs_toml
    def test_null_is_the_same_as_not_written(self):
        self.servers(n={"command": "uvx", "args": ["x"], "cwd": None, "env": {"A": None, "B": "1"}})
        self.assertEqual(self.run_it()["errors"], [])
        self.assertEqual(self.codex_servers(), {"n": {"command": str(self.uvx), "args": ["x"], "env": {"B": "1"}}})

    def test_malformed_servers_are_not_written(self):
        bad = {"a": {"type": "stdio"}, "b": {}, "c": {"command": ""}, "d": {"command": "uvx", "args": "x"},
               "e": {"command": "uvx", "args": [1]}, "f": {"command": "uvx", "env": {"A": 1}}, "g": {"url": 1},
               "h": {"type": "http", "command": "uvx"}, "i": {"type": 1, "url": "https://example.com"},
               "j": {"url": "https://example.com", "headers": ["x"]}, "k": {"command": "uvx", "cwd": 1}}
        self.servers(good={"command": "uvx"}, **bad)
        r = self.run_it()
        self.assertEqual(sorted(x.split()[1] for x in r["kept"] if x.startswith("mcp: ")), sorted(bad))
        self.assertEqual(list(json.loads(self.json.read_text())["mcpServers"]), ["good"])

    def test_server_that_became_malformed_is_kept(self):
        """配った後で正本を書き間違えても、配布先からは消さない。正本から消した物は消す。"""
        shutil.rmtree(self.home / ".codex")
        names = lambda: sorted(json.loads(self.json.read_text())["mcpServers"])
        self.servers(a={"command": "uvx", "args": ["1"]}, b={"command": "uvx"})
        self.run_it()
        before = json.loads(self.json.read_text())["mcpServers"]["a"]
        self.servers(a={"command": "uvx", "args": "1"})
        for _ in range(2):
            r = self.run_it()
            self.assertEqual((names(), r["errors"]), (["a"], []))
            self.assertEqual(json.loads(self.json.read_text())["mcpServers"]["a"], before)
        self.servers(a={"command": "uvx", "args": ["2"]})       # 直せば、自分の物として書き換える
        self.assertEqual(self.run_it()["updated"], ["mcp/agy: a"])
        self.assertEqual(json.loads(self.json.read_text())["mcpServers"]["a"]["args"], ["2"])
        self.servers()
        self.run_it()
        self.assertEqual(names(), [])

    def test_hermes_server_removed_after_it_became_malformed(self):
        """書き間違えている間は残し、その後で正本から消したら、Hermes の設定からも消す。"""
        conf = self.hermes_only()
        names = lambda: sorted(json.loads(conf.read_text())["mcp_servers"])
        self.servers(a={"command": "uvx"}, b={"command": "uvx"})
        self.run_it()
        self.servers(a={"command": "uvx", "args": "1"}, b={"command": "uvx"})
        for _ in range(2):
            self.run_it()
            self.assertEqual(names(), ["a", "b"])
        calls = (conf.parent / "calls").read_text()
        self.run_it()                       # 何も変わっていなければ、hermes を起こさない
        self.assertEqual((conf.parent / "calls").read_text(), calls)
        self.servers(b={"command": "uvx"})
        self.assertEqual(self.run_it()["removed"], ["mcp/hermes: a"])
        self.assertEqual(names(), ["b"])

    @unittest.skipUnless(bridge.base.fcntl, "ロックの無い環境")
    def test_hermes_part_waits_for_the_registration(self):
        """登録が待ちを打ち切られた後も続いている間は、変換は Hermes の設定を書かない。両方の項目が残る。"""
        conf = self.hermes_only()
        conf.write_text('{"hooks": {}}')
        # 読んでから書くまでに時間のかかる hermes。同時に動くと、後から書いたほうが相手の項目を消す
        slow = FAKE_HERMES.replace("data = json.load(open(path))",
                                   "data = json.load(open(path))\nimport time; time.sleep(0.3)")
        self.command(self.home / ".local" / "bin" / "hermes", slow)
        self.skill(self.plugin("p@m"), "s")
        self.servers(a={"command": "uvx"})
        self.assertEqual(bridge.register_within(0.1), "skipped")
        with mock.patch.object(agent_convert, "LOCK_WAIT", 0.1):        # 待っても取れなければ、次の回に回す
            r = self.run_it()
        self.assertEqual([x.split(":")[0] for x in r["errors"] if "ロック" in x], ["skills/hermes", "mcp/hermes"])
        self.assertEqual(self.run_it()["errors"], [])
        got = json.loads(conf.read_text())
        self.assertEqual((sorted(got["hooks"]), sorted(got["mcp_servers"]), got["skills"]["external_dirs"]),
                         (sorted(bridge.EVENTS), ["a"], ["~/.claude-spool/convert-skills/hermes"]))
        # 変換が書いている間は、登録が待つ
        put, seen = agent_convert.HermesConfig.put, []

        def held(*a):
            with self.assertRaises(TimeoutError), bridge.config_lock(str(conf.parent), 0):
                pass
            seen.append(1)
            put(*a)
        self.servers()
        with mock.patch.object(agent_convert.HermesConfig, "put", held):
            self.assertEqual(self.run_it()["errors"], [])
        self.assertEqual(seen, [1])

    def test_hermes_change_made_after_reading_is_kept(self):
        """読んだ後、書くまでに利用者が変えたら、書かずに次の回へ回す。"""
        conf = self.hermes_only()
        self.skill(self.plugin("p@m"), "s")
        self.servers(a={"command": "uvx"})
        put, mine = agent_convert.HermesConfig.put, {"skills": {"external_dirs": ["~/mine"]}, "mcp_servers": {"a": {"url": "u"}}}

        def edited(store, key, *a):
            part = key.split(".")[0]
            conf.write_text(json.dumps(dict(json.loads(conf.read_text()), **{part: mine[part]})))
            put(store, key, *a)
        with mock.patch.object(agent_convert.HermesConfig, "put", edited):
            r = self.run_it()
        self.assertEqual(len([x for x in r["errors"] if "書き換えが重なった" in x]), 2)
        self.assertEqual(json.loads(conf.read_text()), dict(mine, model="m"))
        r = self.run_it()
        self.assertEqual(r["errors"], [])
        got = json.loads(conf.read_text())
        self.assertEqual(got["skills"]["external_dirs"], ["~/mine", "~/.claude-spool/convert-skills/hermes"])
        self.assertEqual(got["mcp_servers"], mine["mcp_servers"])       # 利用者が書いた同じ名前の物には触れない

    def test_malformed_source_does_not_stop_the_others(self):
        (self.home / ".claude" / "settings.json").write_text('{"enabledPlugins": ["x"]}')
        i = self.home / ".claude" / "plugins" / "installed_plugins.json"
        i.parent.mkdir()
        i.write_text('{"plugins": ["x"]}')
        self.servers(bad={"command": ["npx"]}, good={"command": "uvx"})
        r = self.run_it()
        self.assertTrue(any(x.startswith("skills") for x in r["errors"]))
        self.assertTrue(any("bad" in x for x in r["kept"]))
        self.assertEqual(list(json.loads(self.json.read_text())["mcpServers"]), ["good"])

    def test_hermes_goes_through_its_own_command(self):
        conf = self.hermes_only()
        home = conf.parent
        self.servers(blender={"command": "uvx"}, old={"type": "sse", "url": "https://example.com/sse"})
        self.assertEqual(self.run_it()["errors"], [])
        self.assertEqual(json.loads(conf.read_text()), {"model": "m", "mcp_servers": {
            "blender": {"command": str(self.uvx)}, "old": {"url": "https://example.com/sse", "transport": "sse"}}})
        calls = (home / "calls").read_text()
        self.run_it()
        self.assertEqual((home / "calls").read_text(), calls)       # 何も変わっていなければ起こさない
        self.servers(blender={"command": "uvx"})
        self.run_it()
        self.assertEqual(list(json.loads(conf.read_text())["mcp_servers"]), ["blender"])


class AgentsTest(Case):
    def setUp(self):
        super().setUp()
        self.src = self.home / ".claude" / "agents"
        self.src.mkdir()
        self.toml = self.home / ".codex" / "agents"
        self.md = self.home / ".gemini" / "config" / "agents"

    def agent(self, name, head, body="指示の文\n"):
        (self.src / (name + ".md")).write_text("---\n%s\n---\n\n%s" % (head, body), encoding="utf-8")

    def out(self, name):
        path = self.toml / (name + ".toml")
        codex = agent_convert.tomllib.loads(path.read_text(encoding="utf-8")) \
            if agent_convert.tomllib and path.exists() else None
        meta, body = agent_convert.front_matter((self.md / (name + ".md")).read_text(encoding="utf-8"))
        return codex, meta, body

    @needs_toml
    def test_formats_and_tools(self):
        self.agent("rev", 'name: rev\ndescription: "見る: 係"\ntools: Read, Grep, Bash, NotebookEdit\nmodel: sonnet',
                   '一行目 "q" \\ \n二行目\n')
        r = self.run_it()
        codex, meta, body = self.out("rev")
        self.assertIsNone(codex)
        self.agent("all", 'name: all\ndescription: "見る: 係"\ntools: "*"\nmodel: sonnet', '一行目 "q" \\ \n二行目\n')
        self.run_it()
        self.assertEqual(self.out("all")[0], {"name": "all","description": "見る: 係", "model": "gpt-6.2-sol",
                                 "developer_instructions": '一行目 "q" \\ \n二行目\n'})
        self.assertEqual((meta["name"], meta["description"], meta["model"], meta["subagent"], meta["mainAgent"]),
                         ("rev", "見る: 係", "pro", "true", "false"))
        self.assertEqual(meta["tools"], ["read_file", "run_command", "manage_task"])
        self.assertEqual(body.strip(), '一行目 "q" \\ \n二行目')
        self.assertTrue(any("NotebookEdit" in x for x in r["kept"]))
        self.assertTrue(any("agents/codex: rev は使える道具を絞ってあり" in x for x in r["kept"]))

    def test_agent_with_limits_that_cannot_be_kept_is_not_distributed(self):
        """permissionMode か専用の hooks があれば、どのツールにも配らない。前に配った分は外し、無くなればまた配る。"""
        hooks = ("hooks:\n  PreToolUse:\n    - matcher: Bash\n      hooks:\n        - type: command\n"
                 "          command: ./check.sh")
        paths = (self.toml / "a.toml", self.md / "a.md")
        self.agent("b", "name: b\ndescription: d")
        for head, shown in (("permissionMode: plan", "permissionMode"), (hooks, "hooks"),
                            ("tools: Bash\n" + hooks, "hooks"), ("tools:\npermissionMode: plan", "permissionMode"),
                            ("permissionMode: dontAsk\n" + hooks, "permissionMode・hooks")):
            self.agent("a", "name: a\ndescription: d")
            self.run_it()
            self.assertTrue(all(p.exists() for p in paths), head)
            self.agent("a", "name: a\ndescription: d\n" + head)
            for removed in (["agents/codex: a", "agents/agy: a"], []):
                r = self.run_it()
                self.assertEqual((r["errors"], r["removed"]), ([], removed), head)
                self.assertEqual([x for x in r["kept"] if x.startswith("agents/")], [
                    f"agents/{t}: a の {shown} は、このツールでは再現できないので配らない" for t in ("codex", "agy")])
                self.assertFalse(any(p.exists() for p in paths), head)
            self.assertTrue((self.toml / "b.toml").exists() and (self.md / "b.md").exists())
        self.agent("a", "name: a\ndescription: d")
        self.run_it()
        paths[0].write_text("# 手で直した\n")          # 後で変えられた物には触れない
        self.agent("a", "name: a\ndescription: d\npermissionMode: plan")
        self.assertEqual(self.run_it()["removed"], ["agents/agy: a"])
        self.assertEqual(paths[0].read_text(), "# 手で直した\n")

    def test_agent_with_limited_tools_is_not_given_to_codex(self):
        """Codex では道具を絞れない。前に配った分も外し、絞っていない物は配る。"""
        for head in ("tools: Read, Grep", "tools: Bash", "disallowedTools: Write", 'tools: "*"\ndisallowedTools: [Bash]'):
            self.agent("a", "name: a\ndescription: d")
            self.run_it()
            self.assertTrue((self.toml / "a.toml").exists())
            self.agent("a", "name: a\ndescription: d\n" + head)
            r = self.run_it()
            self.assertEqual((r["errors"], r["removed"]), ([], ["agents/codex: a"]), head)
            self.assertEqual(len([x for x in r["kept"] if "agents/codex: a" in x]), 1, head)
            self.assertFalse((self.toml / "a.toml").exists(), head)
            self.assertTrue((self.md / "a.md").exists(), head)
        for head in ('tools: "*"', "disallowedTools: []"):
            self.agent("a", "name: a\ndescription: d\n" + head)
            self.run_it()
            self.assertTrue((self.toml / "a.toml").exists(), head)

    def test_unreadable_file_at_the_destination_does_not_stop_the_rest(self):
        self.toml.mkdir()
        (self.toml / "a.toml").write_bytes("手書き".encode("cp932"))
        (self.toml / "b.toml").mkdir()
        for name in ("a", "b", "c"):
            self.agent(name, f"name: {name}\ndescription: d")
        for _ in range(2):
            r = self.run_it()
            self.assertEqual([x.split(": ")[:2] for x in r["errors"]], [["agents/codex", "a"], ["agents/codex", "b"]])
        self.assertEqual((self.toml / "a.toml").read_bytes(), "手書き".encode("cp932"))
        self.assertTrue((self.toml / "c.toml").exists())
        (self.src / "c.md").unlink()                # 外すほうも止まらない
        self.assertIn("agents/codex: c", self.run_it()["removed"])

    def test_dead_link_above_the_source_removes_nothing(self):
        self.agent("a", "name: a\ndescription: d")
        self.run_it()
        claude = self.home / ".claude"
        claude.rename(self.home / "moved")
        claude.symlink_to(self.home / "gone")
        r = self.run_it()
        self.assertTrue(any(x.startswith("agents: フォルダとして読めない") for x in r["errors"]))
        self.assertEqual(r["removed"], [])
        self.assertTrue((self.toml / "a.toml").exists() and (self.md / "a.md").exists())

    def test_dead_link_at_the_destination_is_kept_and_does_not_stop_the_rest(self):
        self.toml.mkdir()
        (self.toml / "a.toml").symlink_to(self.home / "gone")
        for name in ("a", "b"):
            self.agent(name, f"name: {name}\ndescription: d")
        r = self.run_it()
        self.assertEqual((r["errors"], len([x for x in r["kept"] if "agents/codex: a" in x])), ([], 1))
        self.assertTrue((self.toml / "a.toml").is_symlink())
        self.assertFalse((self.home / "gone").exists())
        self.assertTrue((self.toml / "b.toml").exists())

    @needs_toml
    def test_model_tiers(self):
        for model, codex, agy in (("opus", "gpt-6.3-astra", "pro"), ("claude-fable-5-2", "gpt-6.3-astra", "pro"),
                                  ("sonnet", "gpt-6.2-sol", "pro"), ("haiku", "gpt-6-luna", "flash"),
                                  ("inherit", None, "inherit"), ("other", None, "inherit")):
            self.agent("a", "name: a\ndescription: d\nmodel: " + model)
            self.run_it()
            got = self.out("a")
            self.assertEqual((got[0].get("model"), got[1]["model"]), (codex, agy), model)

    def test_no_tools_means_all_tools(self):
        self.agent("a", "name: a\ndescription: d\ndisallowedTools: [Bash, Write]")
        self.run_it()
        self.assertEqual(self.out("a")[1]["tools"], ["read_file", "edit_file", "search_web"])

    def test_denied_tools_are_removed_by_what_they_map_to(self):
        every = ["read_file", "edit_file", "write_file", "run_command", "manage_task", "search_web"]
        for head, gone in (("disallowedTools: Read", ["read_file"]), ("disallowedTools: WebFetch", ["search_web"]),
                           ("disallowedTools: Edit, Grep", ["edit_file", "read_file"]),
                           ("disallowedTools: Bash(rm *), Bash(git push, x)", ["run_command", "manage_task"]),
                           ("disallowedTools: NotebookEdit", []), ('disallowedTools: "*"', every),
                           ("tools: Read, Glob, Bash\ndisallowedTools: Grep", [x for x in every if x[-4:] not in
                                                                               ("mand", "task")])):
            self.agent("a", "name: a\ndescription: d\n" + head)
            self.assertEqual(self.run_it()["errors"], [])
            self.assertEqual(self.out("a")[1]["tools"], [x for x in every if x not in gone], head)

    def test_agent_whose_tools_cannot_be_read_is_left_as_it_was(self):
        """tools を読めない回は、その名前だけ何も変えない。まだ配っていなければ配らず、読めるようになれば続きを行う。"""
        nested = "\n  - name: Read\n  - name: Grep"
        paths = {"agy": self.md / "a.md", "codex": self.toml / "a.toml"}
        for head in ("tools:" + nested, "tools:", "tools: []", 'tools: ""', "disallowedTools:" + nested):
            for placed in (False, True):
                if placed:
                    self.agent("a", "name: a\ndescription: d")
                    self.run_it()
                before = {t: p.read_text() if p.exists() else None for t, p in paths.items()}
                self.assertEqual(all(before.values()), placed, head)
                self.agent("a", "name: a\ndescription: e\n" + head)
                self.agent("b", "name: b\ndescription: d%d" % placed)
                r = self.run_it()
                for tool, path in paths.items():
                    self.assertEqual(len([x for x in r["errors"] if x.startswith(f"agents/{tool}: a")]), 1, head)
                    self.assertEqual(path.read_text() if path.exists() else None, before[tool], head)
                self.assertEqual(r["removed"], [], head)
                self.assertIn("d%d" % placed, (self.md / "b.md").read_text())       # ほかの名前の分は行う
            self.agent("a", "name: a\ndescription: d\ntools: Read")     # 自分の物のままなので、更新も取り外しもできる
            r = self.run_it()
            self.assertEqual((r["errors"], r["updated"], r["removed"]), ([], ["agents/agy: a"], ["agents/codex: a"]))
            (self.src / "a.md").unlink()
            self.run_it()
            self.assertFalse(paths["agy"].exists())

    def test_edit_made_just_before_removal_is_kept(self):
        self.agent("a", "name: a\ndescription: d")
        self.run_it()
        (self.src / "a.md").unlink()
        real, target = agent_convert.Convert.plan, self.toml / "a.toml"

        def edited(this, label, *a, **kw):
            what = real(this, label, *a, **kw)
            if label == "agents/codex: a":
                target.write_text("利用者")
            return what
        with mock.patch.object(agent_convert.Convert, "plan", edited):
            r = self.run_it()
        self.assertTrue(any("agents/codex: a" in x for x in r["kept"]))
        self.assertEqual([x for x in r["removed"] if "codex" in x], [])
        self.run_it()
        self.assertEqual(target.read_text(), "利用者")
        self.assertFalse((self.md / "a.md").exists())

    def test_removed_and_changed(self):
        self.agent("a", "name: a\ndescription: d")
        self.agent("b", "name: b\ndescription: d")
        self.run_it()
        (self.toml / "b.toml").write_text("# 手で直した\n")
        (self.src / "a.md").unlink()
        (self.src / "b.md").unlink()
        self.run_it()
        self.assertEqual([p.name for p in self.toml.iterdir()], ["b.toml"])
        self.assertEqual(list(self.md.iterdir()), [])

    def test_unreadable_file_keeps_what_was_written(self):
        self.agent("a", "name: a\ndescription: d")
        self.run_it()
        (self.src / "a.md").write_text("見出しなし")
        self.assertTrue(self.run_it()["errors"])
        self.assertTrue((self.toml / "a.toml").exists())

    def test_unreadable_file_with_another_name_keeps_what_was_written(self):
        self.agent("a", "name: b\ndescription: d")
        self.agent("c", "name: c\ndescription: d")
        self.run_it()
        (self.src / "a.md").write_text("見出しなし")
        (self.src / "c.md").unlink()
        self.assertTrue(self.run_it()["errors"])
        self.assertTrue((self.toml / "b.toml").exists())
        (self.src / "a.md").unlink()            # 読めないファイルが無くなれば、止めていた分も外れる
        self.run_it()
        self.assertEqual(list(self.toml.iterdir()), [])

    def test_folder_that_cannot_be_reached_keeps_what_was_written(self):
        self.agent("a", "name: a\ndescription: d")
        self.run_it()
        moved = self.home / "moved"
        self.src.rename(moved)
        self.src.symlink_to(self.home / "gone")
        self.assertTrue(any(x.startswith("agents") for x in self.run_it()["errors"]))
        self.assertTrue((self.toml / "a.toml").exists())
        self.src.unlink()                       # 本当に無ければ、正本から消えたとみなす
        self.run_it()
        self.assertFalse((self.toml / "a.toml").exists())

    def test_edit_made_while_writing_is_kept(self):
        self.agent("a", "name: a\ndescription: d")
        self.run_it()
        self.agent("a", "name: a\ndescription: e")
        real, target = agent_convert.keep_access, self.toml / "a.toml"

        def edited(path, fd, tmp):
            real(path, fd, tmp)
            if path == target:
                target.write_text("利用者")
        with mock.patch.object(agent_convert, "keep_access", edited):
            self.assertTrue(self.run_it()["errors"])
        self.run_it()
        self.assertEqual(target.read_text(), "利用者")

    def test_stopped_right_after_writing(self):
        self.agent("a", "name: a\ndescription: d")
        self.run_it()
        self.agent("a", "name: a\ndescription: e")
        real = agent_convert.replace_text

        def stop(path, text, before=None):
            real(path, text, before)
            if Path(path).suffix == ".toml":
                raise OSError("容量不足")
        with mock.patch.object(agent_convert, "replace_text", stop):
            self.assertTrue(self.run_it()["errors"])
        r = self.run_it()
        self.assertEqual((r["errors"], [x for x in r["kept"] if "触れない" in x]), ([], []))
        self.agent("a", "name: a\ndescription: f")
        self.run_it()
        self.assertIn('"f"', (self.toml / "a.toml").read_text())

    def test_front_matter_forms(self):
        meta, body = agent_convert.front_matter(
            "---\na: 'it''s'\nb: >-\n  一\n  二\nc: |\n  x\n    y\nd:\n  - p\n  - \"q\"\ne: [m, 'n']\nf: v # 注\ng:\n  h: 1\n---\n本文")
        self.assertEqual(meta, {"a": "it's", "b": "一 二", "c": "x\n  y", "d": ["p", "q"], "e": ["m", "n"],
                                "f": "v", "g": None})
        self.assertEqual(body, "本文")


if __name__ == "__main__":
    unittest.main()
