"""purge.py が、配布前に退避したindexの写しも消すことのテスト。"""
import importlib.util
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
BATCH = ROOT / "nas" / "batch"


class TestPurgeWithheld(unittest.TestCase):
    def test_removes_withheld_copy(self):
        with tempfile.TemporaryDirectory() as d, \
                mock.patch.dict(os.environ, {"CLAUDE_SYSTEM_DIR": d}), \
                mock.patch.dict(sys.modules), \
                mock.patch.object(sys, "path", [str(BATCH), str(ROOT / "nas/ingest"), *sys.path]):
            sys.modules.pop("nightly", None)
            spec = importlib.util.spec_from_file_location("purge_under_test", BATCH / "purge.py")
            purge = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(purge)
            root = Path(d)
            (root / "batch").mkdir(exist_ok=True)
            repo, un = root / "repo", root / "un"
            (repo / "memory").mkdir(parents=True)
            for name in ("proj", "other"):
                (un / name).mkdir(parents=True)
                (un / name / "index.md").write_text("x", encoding="utf-8")
            with mock.patch.multiple(
                    purge, SYSTEM_DIR=root, REPO_DIR=repo, UNPUBLISHED_DIR=un,
                    acquire_lock=mock.Mock(return_value=object()), pull_repo=mock.Mock(),
                    psql=mock.Mock(return_value="0"), psql_json=mock.Mock(return_value=[]),
                    collect_raw_ids=mock.Mock(return_value=[])), \
                    mock.patch.object(sys, "argv", ["purge.py", "--project", "proj", "--yes"]):
                purge.main()
            self.assertFalse((un / "proj").exists())
            self.assertTrue((un / "other" / "index.md").is_file())


if __name__ == "__main__":
    unittest.main()
