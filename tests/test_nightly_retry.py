"""やり直し・日付・索引の大きさ・退避した索引の配布・定期実行の列の検査(DB・claude CLI不要)。

実行: python3 -m unittest discover tests
"""
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from test_nightly_config import load_nightly

BATCH = Path(__file__).resolve().parent.parent / "nas" / "batch"


class TestObserved(unittest.TestCase):
    def setUp(self):
        self.mod = load_nightly({"model": "claude-x"})

    def test_date_of_candidate(self):
        turns = [{"id": 1, "ts": 10.0}, {"id": 2, "ts": 30.0}, {"id": 3, "ts": None}]
        of = self.mod.observed_of
        self.assertEqual(of([1, 2], turns, []), (30.0, False))
        self.assertEqual(of([], turns, []), (10.0, True))       # 根拠なし: 範囲の最も古い時刻
        self.assertEqual(of([3], turns, []), (10.0, True))      # 時刻の無いターン
        self.assertEqual(of([], [], [{"ts": 7.0}, {"ts": 5.0}]), (5.0, False))
        self.assertEqual(of([], [], []), (None, True))

    def test_turns_and_memories_are_not_mixed(self):
        chunks = self.mod.make_chunks([{"id": 1, "content": "a"}],
                                      [{"file_path": "f", "content": "b"}] * 2)
        self.assertEqual([(len(t), len(m)) for t, m in chunks], [(1, 0), (0, 1), (0, 1)])

    def test_insert_stores_date(self):
        c = {"content": "x", "status": "verified", "provenance": [], "confidence": None,
             "observed": 5.0}
        self.mod._EDGES_OK = False
        with mock.patch.object(self.mod, "psql", return_value="1") as db:
            self.mod.insert_fact("p", c, {"replaces": None}, set(), 1)
            self.assertIn("to_timestamp(5.0)", db.call_args.args[0])


class TestShorten(unittest.TestCase):
    def setUp(self):
        self.mod = load_nightly({"model": "claude-x"})

    def test_within_limit_is_untouched(self):
        with mock.patch.object(self.mod, "ask_claude") as ask:
            self.assertEqual(self.mod.shorten_index("abc", 10, None), "abc")
        ask.assert_not_called()

    def test_rewrite_is_used_when_it_fits(self):
        with mock.patch.object(self.mod, "ask_claude", return_value="b" * 90) as ask:
            self.assertEqual(self.mod.shorten_index("a" * 200, 100, None), "b" * 90)
        ask.assert_called_once()

    def test_bad_rewrites_fall_back_to_dropping_last_lines(self):
        md = "\n".join(f"{i:02d}" + "x" * 8 for i in range(20))
        with mock.patch.object(self.mod, "ask_claude", return_value="短い") as ask:
            out = self.mod.shorten_index(md, 100, None)
        self.assertEqual(ask.call_count, 2)
        self.assertLessEqual(len(out), 100)
        self.assertTrue(md.startswith(out))

    def test_failed_rewrite_keeps_index(self):
        with mock.patch.object(self.mod, "ask_claude", side_effect=RuntimeError("limit")):
            self.assertEqual(self.mod.shorten_index("a" * 200, 100, None), "a" * 100)


class TestMainRetry(unittest.TestCase):
    """main() を、DBと取り出しを差し替えて1回流す。"""

    def run_main(self, projects, retries, broken, bad_index=(), alive=True):
        mod = load_nightly({"model": "claude-x"})
        sqls, fetched, failed = [], [], []

        def psql(sql):
            sqls.append(sql)
            if "watermark_turn_id),0)" in sql:
                return "100|5"
            if "INSERT INTO batch_runs" in sql:
                return "9"
            if "count(*)" in sql:
                return "3"
            if "string_agg(DISTINCT project_key" in sql:
                return ""
            return "200"

        def psql_json(sql):
            if "FROM batch_retry" in sql:
                return retries
            if "FROM facts WHERE created_by" in sql:
                return [{"k": k} for k in getattr(self, "registered", [])]
            if "SELECT DISTINCT project_key" in sql:
                return [{"k": p} for p in projects]
            return []

        def fetch(project, lo, hi):
            fetched.append((project, lo, hi))
            if project in broken:
                raise RuntimeError("it's broken")
            return []

        def publish(keys, run_id, label, ringi_on=False, failed=None):
            self.touched = set(keys)
            failed += [k for k in bad_index if k in keys]
            return 0

        with mock.patch.object(mod, "acquire_lock", return_value=object()), \
                mock.patch.object(mod, "pull_repo"), mock.patch.object(mod, "require_schema"), \
                mock.patch.object(mod, "models_respond", return_value=alive), \
                mock.patch.object(mod, "seiri"), mock.patch.object(mod, "check_manryou"), \
                mock.patch.object(mod, "tenken"), mock.patch.object(mod, "publish", side_effect=publish), \
                mock.patch.object(mod, "psql", side_effect=psql), \
                mock.patch.object(mod, "psql_json", side_effect=psql_json), \
                mock.patch.object(mod, "drafts_ok", return_value=False), \
                mock.patch.object(mod, "fetch_turns", side_effect=fetch), \
                mock.patch.object(mod, "fetch_memories", return_value=[]), \
                mock.patch.object(mod, "fail", side_effect=lambda r, m: failed.append(m)):
            mod.main()
        return sqls, fetched, failed

    def test_failed_project_is_recorded_and_position_advances(self):
        sqls, _, failed = self.run_main(["a", "b"], [], {"b"})
        self.assertEqual(failed, [])
        last = sqls[-1]
        self.assertTrue(last.startswith("BEGIN;") and last.endswith("COMMIT;"))
        self.assertIn("INSERT INTO batch_retry", last)
        self.assertIn("('b', 100, 200, 5, 200, 1,", last)
        self.assertIn("status='partial'", last)
        self.assertIn("watermark_turn_id=200", last)

    def test_retry_runs_first_and_is_cleared(self):
        old = {"id": 7, "k": "b", "tl": 10, "th": 50, "sl": 0, "sh": 1, "n": 4000}
        sqls, fetched, _ = self.run_main(["a", "b"], [old], set())
        self.assertEqual(fetched, [("b", 10, 50), ("a", 100, 200), ("b", 100, 200)])
        self.assertIn("DELETE FROM batch_retry WHERE id=7;", sqls[-1])
        self.assertIn("status='success'", sqls[-1])
        self.assertTrue(any("LIMIT 6000)" in s for s in sqls))   # やり直しの分だけ新しい量を減らす

    def test_retry_failing_again_keeps_one_row(self):
        old = {"id": 7, "k": "b", "tl": 10, "th": 50, "sl": 0, "sh": 1, "n": 99_999}
        sqls, _, _ = self.run_main(["a"], [old], {"b"})
        self.assertIn("UPDATE batch_retry SET attempts=attempts+1", sqls[-1])
        self.assertNotIn("INSERT INTO batch_retry", sqls[-1])
        self.assertTrue(any("LIMIT 1000)" in s for s in sqls))

    def test_retries_are_capped_per_run(self):
        rows = [{"id": i, "k": f"r{i}", "tl": i, "th": i + 1, "sl": 0, "sh": 0, "n": 6000} for i in (1, 2)]
        sqls, fetched, _ = self.run_main(["a"], rows, set())
        self.assertEqual([f[0] for f in fetched], ["r1", "a"])
        self.assertNotIn("id=2;", sqls[-1])

    def test_index_only_rows_survive_the_cap(self):
        rows = [{"id": 1, "k": "a", "tl": 1, "th": 2, "sl": 0, "sh": 0, "n": 9000},
                {"id": 2, "k": "b", "tl": 2, "th": 3, "sl": 0, "sh": 0, "n": 9000},
                {"id": 3, "k": "general", "tl": 0, "th": 0, "sl": 0, "sh": 0, "n": 0}]
        _, fetched, _ = self.run_main([], rows, set())
        self.assertEqual([f[0] for f in fetched], ["a"])
        self.assertIn("general", self.touched)

    def test_all_failed_does_not_advance(self):
        sqls, _, failed = self.run_main(["a", "b"], [], {"a", "b"}, alive=False)
        self.assertEqual(failed, [])            # 補償(事実の削除)は走らせない
        self.assertFalse(any("batch_retry (" in s for s in sqls))
        self.assertIn("status='failed'", sqls[-1])
        self.assertNotIn("watermark_turn_id=", sqls[-1])

    def test_outage_is_not_counted(self):
        old = {"id": 7, "k": "b", "tl": 10, "th": 50, "sl": 0, "sh": 1, "n": 4}
        row = {"id": 8, "k": "x", "tl": 0, "th": 0, "sl": 0, "sh": 0, "n": 0}
        sqls, _, _ = self.run_main(["a", "c"], [old, row], {"b", "c"}, bad_index=("x",), alive=False)
        last = sqls[-1]
        self.assertNotIn("attempts=attempts+1", last)
        self.assertIn("UPDATE batch_retry SET attempts=attempts+0", last)
        self.assertIn("('c', 100, 200, 5, 200, 0,", last)
        self.assertIn("watermark_turn_id=200", last)       # 成功した分があるので先へ進む

    def test_partly_registered_project_gets_index(self):
        self.registered = ["b", "general"]
        self.run_main(["a", "b"], [], {"b"})
        self.assertEqual(self.touched, {"b", "general"})

    def test_rebuilt_index_clears_row(self):
        row = {"id": 8, "k": "x", "tl": 0, "th": 0, "sl": 0, "sh": 0, "n": 0}
        sqls, _, _ = self.run_main(["a"], [row], set())
        self.assertIn("DELETE FROM batch_retry WHERE project_key='x'", sqls[-1])
        self.assertIn("status='success'", sqls[-1])

    def test_broken_data_does_not_block(self):
        sqls, _, _ = self.run_main(["a"], [], {"a"})
        self.assertIn("INSERT INTO batch_retry", sqls[-1])
        self.assertIn("watermark_turn_id=200", sqls[-1])

    def test_failed_index_is_rebuilt_next_time(self):
        row = {"id": 8, "k": "x", "tl": 0, "th": 0, "sl": 0, "sh": 0, "n": 0}
        sqls, fetched, _ = self.run_main(["a"], [row], set(), bad_index=("x",))
        self.assertEqual(self.touched, {"x"})
        self.assertEqual([f[0] for f in fetched], ["a"])
        self.assertIn("UPDATE batch_retry SET attempts=attempts+1, run_id=9 WHERE project_key='x'", sqls[-1])
        self.assertNotIn("INSERT INTO batch_retry", sqls[-1])
        self.assertIn("status='partial'", sqls[-1])


class TestRelease(unittest.TestCase):
    def publish(self, push, ringi_on=False, broken=()):
        mod = load_nightly({"model": "claude-x", "push": push})
        d = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, d)
        remote, repo, un = d / "remote.git", d / "repo", d / "un"
        subprocess.run(["git", "init", "-q", "--bare", str(remote)], check=True)
        subprocess.run(["git", "clone", "-q", str(remote), str(repo)], check=True,
                       capture_output=True)
        git = ["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@example.com"]
        subprocess.run(git + ["commit", "-q", "--allow-empty", "-m", "x"], check=True)
        subprocess.run(git + ["push", "-q", "-u", "origin", "HEAD"], check=True, capture_output=True)
        for key, body in (("general", "g" * 19_000), ("old", "old draft\n"), ("gone", "x\n")):
            (un / key).mkdir(parents=True)
            (un / key / "index.md").write_text(body, encoding="utf-8")

        def enrich(key, *_):
            p = mod.index_path(key)
            p.parent.mkdir(parents=True, exist_ok=True)
            if key in broken:
                p.write_text("書きかけ", encoding="utf-8")
                raise RuntimeError("limit")
            p.write_text(f"new {key}\n", encoding="utf-8")
            return 1

        with mock.patch.object(mod, "REPO_DIR", repo), mock.patch.object(mod, "UNPUBLISHED_DIR", un), \
                mock.patch.object(mod, "psql_json", return_value=[{"k": "general"}, {"k": "old"}, {"k": "new"}]), \
                mock.patch.object(mod, "enrich", side_effect=enrich), \
                mock.patch.object(mod, "enrich_ringi", side_effect=enrich) as ringi:
            mod.publish({"new"}, 1, "nightly", ringi_on=ringi_on)
        shown = subprocess.run(["git", "-C", str(remote), "ls-tree", "-r", "--name-only", "HEAD"],
                               capture_output=True, text=True, check=True).stdout.split()
        left = sorted(p.name for p in un.iterdir())
        return repo, shown, left, ringi

    def test_resume_publishes_withheld(self):
        repo, shown, left, _ = self.publish(True)
        self.assertEqual(shown, ["memory/general/index.md", "memory/new/index.md", "memory/old/index.md"])
        self.assertEqual((repo / "memory/general/index.md").read_text(), "new general\n")
        self.assertEqual((repo / "memory/old/index.md").read_text(), "new old\n")
        self.assertEqual(left, ["gone"])                 # 事実の無いkeyは配らない

    def test_failure_of_withheld_does_not_stop_others(self):
        _, shown, left, _ = self.publish(True, broken=("general",))
        self.assertEqual(shown, ["memory/new/index.md", "memory/old/index.md"])
        self.assertEqual(left, ["general", "gone"])

    def test_push_disabled_files_no_ringi_document(self):
        _, shown, left, ringi = self.publish(False, ringi_on=True)
        ringi.assert_not_called()
        self.assertEqual(shown, [])
        self.assertEqual(left, ["general", "gone", "new", "old"])


class TestIndexDraft(unittest.TestCase):
    def test_unfinished_draft_is_rejected_not_deleted(self):
        mod = load_nightly({"model": "claude-x"})
        rows = [{"id": 1, "state": "pending_review"}, {"id": 2, "state": "approved"}]
        with mock.patch.object(mod, "psql_json", return_value=rows), \
                mock.patch.object(mod, "psql", return_value="1") as db:
            mod.drop_index_drafts("p", 9)
        sent = " ".join(c.args[0] for c in db.call_args_list)
        self.assertEqual(sent.count("UPDATE drafts"), 2)
        self.assertNotIn("DELETE", sent)

    def test_probe_uses_models_of_the_run(self):
        mod = load_nightly({"model": "m", "roles": {"verify": "v", "kian": "k", "enrich": "e"}})
        for on, want in ((False, {"m", "v", "e"}), (True, {"m", "k", "e"})):
            with mock.patch.object(mod, "ask_claude", return_value="はい") as ask:
                self.assertTrue(mod.models_respond(on))
            self.assertEqual({c.kwargs["model"] for c in ask.call_args_list}, want)
        for bad in ({"side_effect": RuntimeError("limit")}, {"return_value": " "}):
            with mock.patch.object(mod, "ask_claude", **bad):
                self.assertFalse(mod.models_respond(False))


class TestChain(unittest.TestCase):
    def run_chain(self, weekday, hold=False):
        with tempfile.TemporaryDirectory() as t:
            d = Path(t)
            shutil.copy(BATCH / "nightly_chain.sh", d)
            for name in ("nightly.sh", "run_batch.sh"):
                (d / name).write_text(f'#!/bin/bash\necho "{name} $*" >> "{d}/calls"\nexit 1\n')
                (d / name).chmod(0o755)
            (d / "date").write_text(f'#!/bin/bash\n[ "$1" = +%u ] && echo {weekday} || echo now\n')
            (d / "date").chmod(0o755)
            env = {**os.environ, "PATH": f"{d}:{os.environ['PATH']}"}
            cmd = ["bash", str(d / "nightly_chain.sh")]
            if hold:
                cmd = ["flock", str(d / ".nightly_chain.lock")] + cmd
            subprocess.run(cmd, env=env, check=True, timeout=20)
            calls = d / "calls"
            return calls.read_text().splitlines() if calls.exists() else []

    def test_order_continues_after_failure(self):
        want = ["nightly.sh ", "nightly.sh --backfill-distill 2", "run_batch.sh edges_backfill --yes",
                "run_batch.sh skill_scout"]
        self.assertEqual(self.run_chain(3), want)
        self.assertEqual(self.run_chain(7), want + ["run_batch.sh compact --yes"])

    def test_second_chain_is_skipped(self):
        self.assertEqual(self.run_chain(3, hold=True), [])


if __name__ == "__main__":
    unittest.main()
