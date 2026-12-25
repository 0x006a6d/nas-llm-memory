"""溜まった会話を後から処理するときの検査(DB・claude CLI・llama-server不要)。

事実の新旧を会話の日時で決めること、役割ごとのエンジンの振り分け、索引の材料が
途中で切れないこと、push無効時に索引を配布しないことを確かめる。
実行: python3 -m unittest discover tests
"""
import json
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from test_nightly_config import fake_claude_result, load_nightly


def cand(content, provenance=(1,)):
    return {"content": content, "status": "verified", "provenance": list(provenance),
            "confidence": 0.9, "scope": "general"}


class TestOlderCandidate(unittest.TestCase):
    def setUp(self):
        self.mod = load_nightly({"model": "claude-x"})
        self.mod._PGROONGA_OK = True

    def run_organize(self, decisions, allowed, older):
        inserted = []

        def insert(key, c, d, allow, run_id):
            inserted.append(c["content"])
            return 1, d.get("replaces") in allow, 0

        cands = [cand(f"c{i}") for i in range(len(decisions))]
        with mock.patch.object(self.mod, "_judge_with_shortlist",
                               return_value=(decisions, allowed, "s")), \
                mock.patch.object(self.mod, "is_older_than_fact", side_effect=older) as chk, \
                mock.patch.object(self.mod, "insert_fact", side_effect=insert):
            result = self.mod.organize_and_insert("p", cands, 1)
        return result, inserted, chk

    def test_older_candidate_does_not_replace_newer_fact(self):
        ds = [{"action": "insert", "replaces": 10}, {"action": "insert", "replaces": 11},
              {"action": "insert", "replaces": None}]
        result, inserted, _ = self.run_organize(
            ds, [{10}, {11}, set()], lambda c, fid: fid == 10)
        self.assertEqual(result, (2, 1))
        self.assertEqual(inserted, ["c1", "c2"])

    def test_replaces_outside_shortlist_is_not_checked(self):
        # 照合対象に無いidはinsert_factが無効にする。日付の照会もしない
        result, inserted, chk = self.run_organize(
            [{"action": "insert", "replaces": 99}], [{10}], lambda c, fid: True)
        self.assertEqual((result, inserted), ((1, 0), ["c0"]))
        chk.assert_not_called()

    def test_undated_candidate_is_treated_as_old(self):
        with mock.patch.object(self.mod, "psql") as db:
            for c in ({"undated": True, "observed": 5.0}, {"undated": False, "observed": None}, {}):
                self.assertTrue(self.mod.is_older_than_fact(c, 10))
        db.assert_not_called()

    def test_result_of_date_query(self):
        for out, want in (("1", True), ("0", False), ("", False)):
            with mock.patch.object(self.mod, "psql", return_value=out):
                self.assertEqual(self.mod.is_older_than_fact({"observed": 5.0}, 10), want)


class TestIndexInput(unittest.TestCase):
    def test_facts_are_not_cut_and_use_enrich_model(self):
        mod = load_nightly({"model": "claude-x", "roles": {"enrich": "claude-e"}})
        facts = [{"id": i, "status": "verified", "date": "2026-01-01", "content": "あ" * 900}
                 for i in range(500)]
        with mock.patch.object(mod, "psql", return_value="500"), \
                mock.patch.object(mod, "fetch_rules", return_value=[]), \
                mock.patch.object(mod, "psql_json", return_value=facts) as db, \
                mock.patch.object(mod, "ask_claude", return_value="# t") as ask:
            mod.build_index_body("general", model="claude-e")
        self.assertIn("[499][verified]", ask.call_args.args[0])
        self.assertEqual(ask.call_args.kwargs["model"], "claude-e")
        self.assertIn("ORDER BY (status='verified') DESC, obs DESC", db.call_args.args[0])


class TestEngineRouting(unittest.TestCase):
    CFG = {"model": "claude-x", "engine": "llama-server", "endpoint": "http://127.0.0.1:1/v1",
           "roles": {"verify": "local-m"}}

    def test_only_non_claude_models_go_to_llama(self):
        mod = load_nightly(self.CFG)
        with mock.patch.object(mod, "_ask_llama", return_value="L") as llama, \
                mock.patch.object(mod.subprocess, "run", return_value=fake_claude_result()):
            self.assertEqual(mod.ask_claude("p", "l", model="local-m", local_system="s"), "L")
            self.assertEqual(mod.ask_claude("p", "l"), "ok")
        llama.assert_called_once_with("p", "l", "s")

    def test_default_engine_never_uses_llama(self):
        mod = load_nightly({"model": "local-m"})
        with mock.patch.object(mod, "_ask_llama") as llama, \
                mock.patch.object(mod.subprocess, "run", return_value=fake_claude_result()):
            mod.ask_claude("p", "l")
        llama.assert_not_called()

    def test_verify_uses_role_and_index(self):
        mod = load_nightly(self.CFG)
        with mock.patch.object(mod, "known_index", return_value="IDX"), \
                mock.patch.object(mod, "ask_claude_json", return_value=[]) as ask:
            mod.verify_project("p", [{"id": 1, "role": "user", "content": "x"}], [], 1)
        self.assertEqual(ask.call_args.kwargs,
                         {"model": "local-m", "local_system": "IDX", "check": mock.ANY})

    def test_llama_retries_empty_and_ignores_cut_reasoning(self):
        mod = load_nightly(self.CFG)

        def res(content, finish, reasoning=""):
            r = mock.MagicMock()
            r.__enter__.return_value.read.return_value = json.dumps({"choices": [{
                "finish_reason": finish,
                "message": {"content": content, "reasoning_content": reasoning}}]}).encode()
            return r

        with mock.patch("urllib.request.urlopen",
                        side_effect=[res("", "length", "書きかけ"), res("[]", "stop")]) as op:
            self.assertEqual(mod._ask_llama("p", "l", "sys"), "[]")
        self.assertEqual(op.call_count, 2)
        sent = json.loads(op.call_args.args[0].data)
        self.assertEqual([m["role"] for m in sent["messages"]], ["system", "user"])


    def test_llama_does_not_use_cut_answer(self):
        mod = load_nightly({**self.CFG, "llm_retries": 1})
        r = mock.MagicMock()
        r.__enter__.return_value.read.return_value = json.dumps({"choices": [{
            "finish_reason": "length", "message": {"content": "[1] 書きかけ"}}]}).encode()
        with mock.patch("urllib.request.urlopen", return_value=r):
            with self.assertRaises(RuntimeError):
                mod._ask_llama("p", "l")

    def test_verify_rejects_non_candidate_json(self):
        mod = load_nightly(self.CFG)
        with mock.patch.object(mod, "known_index", return_value=""):
            for bad in ([123], {"a": 1}):
                with mock.patch.object(mod, "ask_claude", return_value=json.dumps(bad)) as ask:
                    with self.assertRaises(RuntimeError):
                        mod.verify_project("p", [], [], 1)
                self.assertEqual(ask.call_count, mod.JSON_RETRIES)
            with mock.patch.object(mod, "ask_claude", side_effect=["[123]", "[]"]):
                self.assertEqual(mod.verify_project("p", [], [], 1), [])

    def test_reasoning_is_used_only_when_whole_json(self):
        mod = load_nightly({**self.CFG, "llm_retries": 1})

        def ask(reasoning):
            r = mock.MagicMock()
            r.__enter__.return_value.read.return_value = json.dumps({"choices": [{
                "finish_reason": "stop",
                "message": {"content": "", "reasoning_content": reasoning}}]}).encode()
            with mock.patch("urllib.request.urlopen", return_value=r):
                return mod._ask_llama("p", "l")

        self.assertEqual(ask('[{"a": 1}]'), '[{"a": 1}]')
        self.assertEqual(ask('```json\n[]\n```'), '```json\n[]\n```')
        with self.assertRaises(RuntimeError):
            ask("候補が無ければ [] を返す。ターン[123]を見る")

    def test_timeout_is_not_retried_twice(self):
        mod = load_nightly(self.CFG)
        with mock.patch("urllib.request.urlopen", side_effect=TimeoutError("t")) as op:
            with self.assertRaises(mod.LlamaTimeout):
                mod.ask_claude_json("p", "l", model="local-x")
        self.assertEqual(op.call_count, mod.LLM_RETRIES)

    def test_empty_model_means_cli_default(self):
        mod = load_nightly(self.CFG)
        with mock.patch.object(mod, "_ask_llama") as llama, \
                mock.patch.object(mod.subprocess, "run", return_value=fake_claude_result()):
            mod.ask_claude("p", "l", model="")
        llama.assert_not_called()


class TestWindow(unittest.TestCase):
    def test_start_ignores_skill_scout_and_counts_rows(self):
        mod = load_nightly({"model": "claude-x"})
        sqls = []

        def psql(sql):
            sqls.append(sql)
            if "watermark_turn_id" in sql:
                return "100|5"
            if "FROM batch_retry" in sql:
                return ""
            raise RuntimeError("stop")

        with mock.patch.object(mod, "acquire_lock", return_value=object()), \
                mock.patch.object(mod, "pull_repo"), \
                mock.patch.object(mod, "require_schema"), \
                mock.patch.object(mod, "psql", side_effect=psql), \
                mock.patch.object(mod, "fail"):
            mod.main()
        self.assertIn("NOT LIKE 'skill-scout%'", sqls[0])
        self.assertTrue(any(f"WHERE id > 100 ORDER BY id LIMIT {mod.MAX_TURNS_PER_RUN}" in s for s in sqls))

    def test_push_must_be_exactly_true(self):
        for value, want in ((True, True), (False, False), ("false", False)):
            self.assertIs(load_nightly({"push": value}).PUBLISH_PUSH, want)
        self.assertIs(load_nightly({}).PUBLISH_PUSH, True)


class TestWithhold(unittest.TestCase):
    def test_push_disabled_keeps_index_out_of_repo(self):
        mod = load_nightly({"model": "claude-x", "push": False})
        with tempfile.TemporaryDirectory() as d:
            repo = Path(d) / "repo"
            git = ["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@example.com"]
            subprocess.run(["git", "init", "-q", str(repo)], check=True)
            idx = repo / "memory" / "general" / "index.md"
            idx.parent.mkdir(parents=True)
            idx.write_text("old\n", encoding="utf-8")
            old = repo / "memory" / "skipped" / "index.md"
            old.parent.mkdir()
            old.write_text("old\n", encoding="utf-8")
            subprocess.run(git + ["add", "."], check=True)
            subprocess.run(git + ["commit", "-q", "-m", "x"], check=True)
            head = subprocess.check_output(git + ["rev-parse", "HEAD"])

            skipped = Path(d) / "un/skipped/index.md"      # 前の回に退避した案
            skipped.parent.mkdir(parents=True)
            skipped.write_text("draft\n", encoding="utf-8")

            def enrich(key):
                if key == "skipped":
                    return 0
                p = mod.index_path(key)
                p.parent.mkdir(parents=True, exist_ok=True)
                p.write_text(f"new {key}\n", encoding="utf-8")
                return 1

            with mock.patch.object(mod, "REPO_DIR", repo), \
                    mock.patch.object(mod, "UNPUBLISHED_DIR", Path(d) / "un"), \
                    mock.patch.object(mod, "enrich", side_effect=enrich):
                self.assertEqual(mod.publish({"general", "proj", "skipped"}, 1, "nightly"), 2)
            self.assertEqual(idx.read_text(encoding="utf-8"), "old\n")
            self.assertFalse((repo / "memory" / "proj").exists())
            self.assertEqual(subprocess.check_output(git + ["status", "--porcelain"]), b"")
            self.assertEqual(subprocess.check_output(git + ["rev-parse", "HEAD"]), head)
            self.assertEqual((Path(d) / "un/general/index.md").read_text(encoding="utf-8"),
                             "new general\n")
            self.assertTrue((Path(d) / "un/proj/index.md").is_file())
            self.assertEqual(skipped.read_text(encoding="utf-8"), "draft\n")


if __name__ == "__main__":
    unittest.main()
