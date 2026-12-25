"""決まり(印の付いた事実)を文面のまま索引に載せる処理の試験。

DBとclaudeには繋がない。
"""
import contextlib
import io
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_nightly_config import load_nightly

RULES = [{"id": 1, "section": "作業の入口", "content": "**カード**を `- [ ]` で作る {name}"},
         {"id": 2, "section": "作業の入口", "content": "二つ目"},
         {"id": 3, "section": "決まり", "content": "長い" * 500}]


class TestIndexBody(unittest.TestCase):
    def build(self, facts, answer, rules=RULES, key="general", old=None):
        mod = load_nightly({"model": "claude-x"})
        path = Path(tempfile.mkdtemp()) / "index.md"
        self.addCleanup(shutil.rmtree, path.parent)
        if old:
            path.write_text(old, encoding="utf-8")
        with mock.patch.object(mod, "fetch_rules", return_value=rules), \
                mock.patch.object(mod, "index_path", return_value=path), \
                mock.patch.object(mod, "psql", return_value=str(len(facts))), \
                mock.patch.object(mod, "psql_json", return_value=facts), \
                mock.patch.object(mod, "ask_claude", return_value=answer) as ask, \
                contextlib.redirect_stdout(io.StringIO()):
            return mod, mod.build_index_body(key), ask

    FACT = {"id": 9, "status": "verified", "date": "2026-12-26", "content": "事実"}

    def test_rules_are_copied_verbatim_before_the_summary(self):
        _, (body, n), _ = self.build([self.FACT], "# General index\n## 環境\n- 事実")
        for r in RULES:
            self.assertIn(f"- {r['content']}\n", body)
        self.assertLess(body.index("## 作業の入口"), body.index("## 決まり"))
        self.assertLess(body.index("## 決まり"), body.index("## 環境"))
        self.assertEqual(body.count("## 作業の入口"), 1)
        self.assertEqual(n, len(body.splitlines()) - 1)

    def test_whole_index_stays_within_limit(self):
        mod, (body, _), ask = self.build([self.FACT], "# General index\n" + "- あいうえお\n" * 9000)
        self.assertLessEqual(len(body), mod.INDEX_GENERAL_MAX_CHARS)
        for r in RULES:
            self.assertIn(r["content"], body)
        self.assertNotIn("18000文字以内", ask.call_args_list[0].args[0])

    def test_newline_in_rule_stays_in_one_item(self):
        rules = [{"id": 1, "section": "決まり", "content": "一行目\n## 二行目"}]
        _, (body, _), _ = self.build([self.FACT], "# General index\n- 事実", rules=rules)
        self.assertIn("- 一行目 ## 二行目\n", body)

    def test_rules_only(self):
        _, (body, _), ask = self.build([], "")
        ask.assert_not_called()
        self.assertIn("二つ目", body)

    def test_without_rules_prompt_is_unchanged(self):
        _, (body, _), ask = self.build([self.FACT], "# Index: p\n- 事実", rules=[], key="p")
        self.assertNotIn("別に載せる決まり", ask.call_args.args[0])
        self.assertTrue(body.endswith("- 事実\n"))

    def test_missing_title_does_not_leak_into_rules(self):
        _, (body, _), _ = self.build([self.FACT], "## 環境\n- 事実")
        self.assertTrue(body.startswith("# General index\n"))
        self.assertLess(body.index("## 決まり"), body.index("## 環境"))

    def test_last_rule_retired_empties_existing_index(self):
        _, (body, _), ask = self.build([], "", rules=[], old="取り下げた決まり")
        ask.assert_not_called()
        self.assertTrue(body.startswith("# General index\n"))
        self.assertNotIn("取り下げた", body)

    def test_nothing_to_write(self):
        self.assertIsNone(self.build([], "", rules=[])[1])


class TestProtection(unittest.TestCase):
    CAND = {"content": "新", "status": "verified", "provenance": [5], "confidence": 0.9, "observed": 1e9}

    def insert(self, marked):
        mod = load_nightly({"model": "claude-x"})
        sent = []

        def psql(sql):
            sent.append(sql)
            return ("rule" if marked else "") if sql.startswith("SELECT 'rule'") else "77"
        with mock.patch.object(mod, "psql", side_effect=psql), \
                mock.patch.object(mod, "edges_ok", return_value=False), \
                contextlib.redirect_stdout(io.StringIO()):
            return mod.insert_fact("general", self.CAND, {"replaces": 3}, {3}, 1), sent[-1]

    def test_batch_does_not_replace_a_rule(self):
        (_, replaced, _), sql = self.insert(True)
        self.assertFalse(replaced)
        self.assertIn("0.9, NULL,", sql)

    def test_ordinary_fact_is_replaced(self):
        (_, replaced, _), sql = self.insert(False)
        self.assertTrue(replaced)
        self.assertIn("0.9, 3,", sql)


class TestTool(unittest.TestCase):
    def run_tool(self, argv, stdin="", out="5", rules=(), lock=object()):
        mod = load_nightly({"model": "claude-x"})
        with mock.patch.dict(sys.modules, {"nightly": mod}):
            sys.modules.pop("rule", None)
            import rule
        sys.modules.pop("rule", None)
        d = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, d)
        (d / "batch").mkdir()
        with mock.patch.object(rule, "psql", return_value=out) as db, \
                mock.patch.object(rule, "SYSTEM_DIR", d), \
                mock.patch.object(rule, "fetch_rules", return_value=[dict(r) for r in rules]), \
                mock.patch.object(rule, "acquire_lock", return_value=lock), \
                mock.patch.object(sys, "argv", ["rule.py"] + argv), \
                mock.patch.object(sys, "stdin", io.StringIO(stdin)), \
                contextlib.redirect_stdout(io.StringIO()):
            try:
                rule.main()
                code = None
            except SystemExit as exc:
                code = exc.code
        return code, [c.args[0] for c in db.call_args_list]

    def test_add_keeps_text_and_requests_rebuild(self):
        code, sqls = self.run_tool(["add"], "- it's `x`\n二行目\n")
        self.assertIsNone(code)
        self.assertEqual(len(sqls), 1)
        self.assertIn("'it''s `x` 二行目'", sqls[0])
        self.assertIn("INSERT INTO batch_retry", sqls[0])

    def test_empty_text_is_refused(self):
        code, sqls = self.run_tool(["add"], " \n")
        self.assertIn("FAILED", code)
        self.assertEqual(sqls, [])

    def test_missing_target_is_reported(self):
        for argv in (["retire", "3"], ["mark", "3"], ["replace", "3"]):
            code, _ = self.run_tool(argv, "文", out="")
            self.assertIn("FAILED", code)

    def test_mark_is_refused_while_batch_runs(self):
        code, sqls = self.run_tool(["mark", "3"], lock=None)
        self.assertIn("実行中", code)
        self.assertEqual(sqls, [])

    def test_mark_checks_the_new_section(self):
        near = [{"id": 1, "section": "決まり", "content": "あ" * 11_990}]
        code, _ = self.run_tool(["mark", "1", "--section", "見" * 30], out="あ" * 11_990, rules=near)
        self.assertIn("上限", code)

    def test_oversized_rules_are_refused(self):
        big = [{"id": 1, "section": "決まり", "content": "あ" * 11_000}]
        code, sqls = self.run_tool(["add"], "い" * 1_500, rules=big)
        self.assertIn("上限", code)
        self.assertEqual(sqls, [])
        code, _ = self.run_tool(["add"], "い" * 8_000)    # 文字数は収まるがバイトで超える
        self.assertIn("別の見出し", code)
        code, _ = self.run_tool(["replace", "1"], "い" * 1_500, rules=big)   # 短くする訂正は通る
        self.assertIsNone(code)


class TestDashboard(unittest.TestCase):
    def test_rules_cannot_be_changed(self):
        sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "terminal/dashboard"))
        import server
        for op in ("replace", "retire"):
            with mock.patch.object(server, "run_sql", return_value="1") as db:
                with self.assertRaises(ValueError):
                    server.fact_op(op, "general", "文", 3)
            self.assertEqual(db.call_count, 1)
            with mock.patch.object(server, "run_sql", side_effect=["", "9"]):
                self.assertEqual(server.fact_op(op, "general", "文", 3), "9")


if __name__ == "__main__":
    unittest.main()
