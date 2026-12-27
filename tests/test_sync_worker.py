"""設定同期(sync_worker.py / session_start.sh)の検査。

Mac miniで /usr/bin/git と /usr/bin/python3 が壊れ(CommandLineTools不在)、
pull失敗を握りつぶしていたため設定同期が2週間止まっていた。
「動くものを探す」「失敗を必ず残す」の2点を固定する。
実行: python3 -m unittest discover tests
"""
import importlib.util
import json
import os
import shutil
import socket
import ssl
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
HOOKS = ROOT / "terminal" / "hooks"


sys.path.insert(0, str(HOOKS))
try:
    import agents_sync
finally:
    sys.path.remove(str(HOOKS))


def load_sync_worker(home: Path):
    with mock.patch.dict(os.environ, {"HOME": str(home)}):
        spec = importlib.util.spec_from_file_location("sync_worker_under_test",
                                                     HOOKS / "sync_worker.py")
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
    return mod


class SyncWorkerCase(unittest.TestCase):
    def setUp(self):
        self.home = Path(tempfile.mkdtemp(prefix="sw-home-"))
        self.addCleanup(shutil.rmtree, self.home, ignore_errors=True)
        self.spool = self.home / ".claude-spool"
        self.spool.mkdir()
        self.mod = load_sync_worker(self.home)
        self.mod.SPOOL = self.spool
        self.mod.SYNC_STATE = self.spool / "sync_state.json"

    def state(self):
        return json.loads((self.spool / "sync_state.json").read_text(encoding="utf-8"))

    def log(self):
        p = self.spool / "sync_worker.log"
        return p.read_text(encoding="utf-8") if p.is_file() else ""


class TestFindGit(SyncWorkerCase):
    def test_skips_broken_git_and_takes_working_one(self):
        """存在するだけでは採らない。--version が通るものを選ぶ。

        macOSの /usr/bin/git は CommandLineTools が壊れていると存在しても落ちる。
        """
        calls = []

        def fake_run(cmd, **kw):
            calls.append(cmd[0])
            rc = 0 if cmd[0] == "/usr/local/bin/git" else 1   # 他は壊れている
            return subprocess.CompletedProcess(cmd, rc)

        with mock.patch.object(self.mod.os.path, "exists", return_value=True), \
             mock.patch.object(self.mod.shutil, "which", side_effect=lambda c: c), \
             mock.patch.object(self.mod.subprocess, "run", side_effect=fake_run):
            self.assertEqual(self.mod.find_git(), "/usr/local/bin/git")
        self.assertEqual(calls[0], "/opt/homebrew/bin/git")   # 優先順に試す
        self.assertIn("/usr/local/bin/git", calls)

    def test_none_when_all_broken(self):
        with mock.patch.object(self.mod.os.path, "exists", return_value=True), \
             mock.patch.object(self.mod.shutil, "which", side_effect=lambda c: c), \
             mock.patch.object(self.mod.subprocess, "run",
                               return_value=subprocess.CompletedProcess([], 1)):
            self.assertIsNone(self.mod.find_git())

    def test_candidate_order_covers_each_platform(self):
        # Apple Silicon / Intel mac / PATH / Apple製 の順
        self.assertEqual(self.mod.GIT_CANDIDATES,
                         ("/opt/homebrew/bin/git", "/usr/local/bin/git", "git", "/usr/bin/git"))


class TestRecordSync(SyncWorkerCase):
    def test_success_resets_failures(self):
        self.mod.record_sync(False, "boom")
        self.mod.record_sync(False, "boom")
        self.assertEqual(self.state()["consecutive_failures"], 2)
        self.mod.record_sync(True)
        st = self.state()
        self.assertEqual(st["consecutive_failures"], 0)
        self.assertTrue(st["last_success_at"])
        self.assertEqual(st["last_error"], "")

    def test_failure_keeps_last_success(self):
        self.mod.record_sync(True)
        ok = self.state()["last_success_at"]
        self.mod.record_sync(False, "network unreachable")
        st = self.state()
        self.assertEqual(st["last_success_at"], ok)   # 成功時刻は残す
        self.assertIn("network", st["last_error"])

    def test_corrupt_state_is_replaced(self):
        (self.spool / "sync_state.json").write_text("{壊れたJSON", encoding="utf-8")
        self.mod.record_sync(True)
        self.assertEqual(self.state()["consecutive_failures"], 0)


class TestMainRecordsPullResult(SyncWorkerCase):
    def _run_main(self, git=None, pull_rc=0, stderr=""):
        def fake_run(cmd, **kw):
            if git and cmd[0] == git and "pull" in cmd:
                return subprocess.CompletedProcess(cmd, pull_rc, stdout="", stderr=stderr)
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

        with mock.patch.object(self.mod, "find_git", return_value=git), \
             mock.patch.object(self.mod.subprocess, "run", side_effect=fake_run), \
             mock.patch.object(sys, "argv", ["sync_worker.py", str(self.home / "cfg")]):
            self.mod.main()

    def test_pull_success_recorded(self):
        self._run_main(git="/usr/local/bin/git", pull_rc=0)
        self.assertEqual(self.state()["consecutive_failures"], 0)
        self.assertTrue(self.state()["last_success_at"])

    def test_pull_failure_is_logged_not_swallowed(self):
        """握りつぶさない: これが無いと2週間気づけなかった。"""
        self._run_main(git="/usr/local/bin/git", pull_rc=1, stderr="fatal: unable to access")
        self.assertIn("pull rc=1", self.log())
        st = self.state()
        self.assertEqual(st["consecutive_failures"], 1)
        self.assertIn("unable to access", st["last_error"])

    def test_missing_git_is_logged(self):
        self._run_main(git=None)
        self.assertIn("no working git", self.log())
        self.assertEqual(self.state()["consecutive_failures"], 1)


class TestScheduledPull(SyncWorkerCase):
    """定期実行のsenderは、実物のgitで設定リポジトリを取り込む。"""

    def git(self, *args):
        env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
        env.update({"HOME": str(self.home), "GIT_CONFIG_NOSYSTEM": "1"})
        return subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid",
                               "-c", "init.defaultBranch=main", *map(str, args)],
                              check=True, capture_output=True, text=True, env=env).stdout

    def setUp(self):
        super().setUp()
        self.bare = self.home / "origin.git"
        self.author = self.home / "author"
        self.clone = self.home / "claude-config"
        self.git("init", "-q", "--bare", self.bare)
        self.git("clone", "-q", self.bare, self.author)
        shutil.copytree(HOOKS, self.author / "hooks",
                        ignore=shutil.ignore_patterns("__pycache__"))
        self.commit("old")
        self.git("clone", "-q", self.bare, self.clone)
        self.commit("new")

    def commit(self, text):
        index = self.author / "memory" / "general" / "index.md"
        index.parent.mkdir(parents=True, exist_ok=True)
        index.write_text(text + "\n", encoding="utf-8")
        self.git("-C", self.author, "add", "-A")
        self.git("-C", self.author, "commit", "-qm", text)
        self.git("-C", self.author, "push", "-q", "origin", "HEAD:main")

    def index(self):
        return (self.clone / "memory/general/index.md").read_text(encoding="utf-8").strip()

    def test_pulls_when_origin_is_remote(self):
        with mock.patch.object(self.mod, "_origin_is_local", return_value=False):
            self.assertTrue(self.mod.pull_scheduled(self.clone))
        self.assertEqual(self.index(), "new")
        self.assertTrue(self.state()["last_success_at"])

    def test_nas_is_skipped(self):
        self.assertFalse(self.mod.pull_scheduled(self.clone))
        self.assertEqual(self.index(), "old")
        self.assertFalse((self.spool / "sync_state.json").exists())

    def test_origin_kind(self):
        for url, local in (("/volume2/repos/c.git", True), ("file:///srv/c.git", True),
                           ("../origin.git", True),
                           ("ssh://u@nas.invalid/c.git", False), ("u@nas.invalid:c.git", False)):
            self.git("-C", self.clone, "remote", "set-url", "origin", url)
            self.assertEqual(self.mod._origin_is_local("git", self.clone), local, url)

    def test_skips_while_session_sync_holds_the_lock(self):
        with open(self.spool / ".sync_worker.lock", "w") as lock, \
             mock.patch.object(self.mod, "_origin_is_local", return_value=False), \
             mock.patch.object(self.mod, "pull") as pull:
            self.mod.fcntl.flock(lock, self.mod.fcntl.LOCK_EX)
            self.assertFalse(self.mod.pull_scheduled(self.clone))
        pull.assert_not_called()

    def test_session_sync_waits_for_the_scheduled_pull(self):
        """毎時のpull中に始まったセッションの同期を飛ばさない。"""
        with open(self.spool / ".sync_worker.lock", "w") as lock:
            self.mod.fcntl.flock(lock, self.mod.fcntl.LOCK_EX)
            release = lambda _sec: self.mod.fcntl.flock(lock, self.mod.fcntl.LOCK_UN)
            with mock.patch.object(self.mod.time, "sleep", side_effect=release), \
                 mock.patch.object(self.mod, "pull") as pull, \
                 mock.patch.object(self.mod.subprocess, "run",
                                   return_value=subprocess.CompletedProcess([], 0, "", "")), \
                 mock.patch.object(sys, "argv", ["sync_worker.py", str(self.clone)]):
                self.mod.main()
        pull.assert_called_once()

    def test_unreadable_origin_is_not_pulled_but_recorded(self):
        with mock.patch.object(self.mod, "find_git", return_value="git"), \
             mock.patch.object(self.mod, "pull") as pull, \
             mock.patch.object(self.mod.subprocess, "run",
                               side_effect=subprocess.TimeoutExpired("git", 10)):
            self.assertFalse(self.mod.pull_scheduled(self.clone))
        pull.assert_not_called()
        self.assertEqual(self.state()["consecutive_failures"], 1)

    def test_skips_outside_a_clone_root(self):
        with mock.patch.object(self.mod, "pull") as pull:
            self.assertFalse(self.mod.pull_scheduled(self.clone / "hooks"))
        pull.assert_not_called()

    def test_failure_is_recorded(self):
        self.git("-C", self.clone, "remote", "set-url", "origin", self.home / "missing.git")
        with mock.patch.object(self.mod, "_origin_is_local", return_value=False):
            self.mod.pull_scheduled(self.clone)
        self.assertEqual(self.state()["consecutive_failures"], 1)

    def test_sender_script_pulls_then_distributes(self):
        """cronと同じくsender.pyを直接動かすと、取り込んだ直後のindexがCodexに届く。"""
        url = "https://example.invalid/o/proj.git"
        project = self.home / "proj"
        self.git("init", "-q", project)
        self.git("-C", project, "remote", "add", "origin", url)
        key = agents_sync.exclude.normalize_project_key(url, str(project))
        index = self.author / "memory" / agents_sync._project_dir_name(key) / "index.md"
        index.parent.mkdir(parents=True)
        index.write_text("project memory\n", encoding="utf-8")
        (self.author / "hooks/hooks-manifest.json").write_text(json.dumps({"hooks": [
            {"name": "n", "event": "Stop", "command": "/new-hook.sh", "targets": ["codex"]}]}),
            encoding="utf-8")
        (self.author / "routing.json").write_text(json.dumps(
            {socket.gethostname(): {"projects": [str(project)]}}), encoding="utf-8")
        self.commit("new")
        ssh = self.home / "ssh"      # sshの代わりに、手元のbareリポジトリで受ける
        ssh.write_text(f"#!/bin/sh\nexec git-upload-pack '{self.bare}'\n", encoding="utf-8")
        ssh.chmod(0o755)
        self.git("-C", self.clone, "remote", "set-url", "origin", "ssh://nas.invalid/repo.git")
        (self.home / ".codex").mkdir()
        (self.home / ".claude").mkdir()   # 実機ではsetup.shが作る
        cert = self.home / "cert.pem"
        shutil.copy(self._cert(), cert)
        (self.spool / "config.json").write_text(json.dumps(
            {"ingest_url": "https://127.0.0.1:9", "api_token": "x", "tls_cert": str(cert)}),
            encoding="utf-8")
        env = {"HOME": str(self.home), "PATH": os.environ["PATH"], "GIT_SSH": str(ssh),
               "GIT_CONFIG_NOSYSTEM": "1"}
        subprocess.run([sys.executable, str(self.clone / "hooks" / "sender.py")],
                       env=env, check=True, capture_output=True, timeout=60)
        self.assertEqual(self.index(), "new", self.log())
        self.assertIn("new", (self.home / ".codex/AGENTS.md").read_text(encoding="utf-8"))
        self.assertNotIn("_apply", self.log())
        # フックの設定と、プロジェクトの登録・配布も同じ回で済む
        self.assertIn("/new-hook.sh",
                      (self.home / ".codex/hooks.json").read_text(encoding="utf-8"))
        self.assertIn("project memory", (project / "AGENTS.md").read_text(encoding="utf-8"))

    def _cert(self):
        paths = ssl.get_default_verify_paths()
        for c in (paths.cafile, paths.openssl_cafile, "/etc/ssl/cert.pem",
                  "/etc/ssl/certs/ca-certificates.crt"):
            if c and os.path.isfile(c):
                return c
        self.skipTest("CA証明書のファイルが無い")


class TestSessionStartScript(unittest.TestCase):
    """session_start.sh も動くpython3を探す(hookは最小PATHで呼ばれる)。"""

    SCRIPT = (HOOKS / "session_start.sh").read_text(encoding="utf-8")

    def test_syntax(self):
        self.assertEqual(subprocess.run(["sh", "-n", str(HOOKS / "session_start.sh")],
                                        capture_output=True).returncode, 0)

    def test_probes_candidates_in_order(self):
        resolver = (HOOKS / "find_python.sh").read_text(encoding="utf-8")
        self.assertIn("/opt/homebrew/bin/python3 /usr/local/bin/python3 python3 /usr/bin/python3",
                      resolver)
        self.assertIn("--version >/dev/null 2>&1", resolver)   # 存在確認だけにしない
        self.assertIn("find_python.sh", self.SCRIPT)           # hookはそれを使う

    def test_records_when_no_python(self):
        self.assertIn("no working python3", self.SCRIPT)
        self.assertIn("sync_worker.log", self.SCRIPT)

    def test_uses_resolved_python_everywhere(self):
        # 生の python3 呼び出しが残っていないこと(候補リストの行は除く)
        for line in self.SCRIPT.splitlines():
            if line.strip().startswith("for c in"):
                continue
            self.assertNotIn(' python3 "$CONFIG_DIR', line)

    def test_runs_with_minimal_path(self):
        """PATH=/usr/bin:/bin だけでも python3 を見つけて sync_worker を起動できる。"""
        home = Path(tempfile.mkdtemp(prefix="ss-home-"))
        self.addCleanup(shutil.rmtree, home, ignore_errors=True)
        fake_hooks = home / "cfg" / "hooks"
        fake_hooks.mkdir(parents=True)
        marker = home / "ran.txt"
        for name in ("sync_worker.py", "inbox_check.py"):
            (fake_hooks / name).write_text(
                f"open({str(marker)!r}, 'a').write({name!r} + chr(10))\n", encoding="utf-8")
        shutil.copy(HOOKS / "session_start.sh", fake_hooks / "session_start.sh")
        shutil.copy(HOOKS / "find_python.sh", fake_hooks / "find_python.sh")
        env = {"HOME": str(home), "PATH": "/usr/bin:/bin"}
        # 実機の /usr/bin/python3 が壊れていても候補探索で拾えることを見る
        subprocess.run(["/bin/sh", str(fake_hooks / "session_start.sh")], env=env,
                       capture_output=True, timeout=60)
        self.assertIn("inbox_check.py", marker.read_text(encoding="utf-8"))


class TestSharedPythonResolver(unittest.TestCase):
    """python3の解決は1か所(find_python.sh)に集約し、各スクリプトはそれを使う。"""

    def test_resolver_picks_working_interpreter(self):
        out = subprocess.run(
            ["/bin/sh", "-c", f'. "{HOOKS}/find_python.sh"; find_python'],
            capture_output=True, text=True, timeout=60,
            env={"PATH": "/usr/bin:/bin", "HOME": os.environ.get("HOME", "/tmp")})
        self.assertEqual(out.returncode, 0, out.stderr)
        py = out.stdout.strip()
        self.assertTrue(py)
        # 返ってきたものが実際に動くこと(存在確認だけで済ませていない)
        self.assertEqual(subprocess.run([py, "--version"], capture_output=True,
                                        timeout=30).returncode, 0)

    def test_broken_interpreter_on_path_is_skipped(self):
        """PATH上に「存在するが動かない python3」があっても掴まない。

        Mac miniの /usr/bin/python3 がこれ(CommandLineTools不在でxcrunエラー)。
        候補が1つも動かない場合の分岐は find_git 側のテストでモック検査している。
        """
        d = Path(tempfile.mkdtemp(prefix="brokenpy-"))
        self.addCleanup(shutil.rmtree, d, ignore_errors=True)
        broken = d / "python3"
        broken.write_text("#!/bin/sh\necho 'xcrun: error' >&2\nexit 1\n", encoding="utf-8")
        broken.chmod(0o755)
        out = subprocess.run(
            ["/bin/sh", "-c", f'. "{HOOKS}/find_python.sh"; find_python'],
            capture_output=True, text=True, timeout=60,
            env={"PATH": f"{d}:/usr/bin:/bin", "HOME": os.environ.get("HOME", "/tmp")})
        self.assertEqual(out.returncode, 0, out.stderr)
        py = out.stdout.strip()
        self.assertNotEqual(py, str(broken))
        self.assertEqual(subprocess.run([py, "--version"], capture_output=True,
                                        timeout=30).returncode, 0)

    def test_scripts_use_the_resolver(self):
        for rel in ("hooks/session_start.sh", "setup/backfill-claude.sh", "setup/setup.sh"):
            text = (ROOT / "terminal" / rel).read_text(encoding="utf-8")
            self.assertIn("find_python.sh", text, f"{rel} が共通処理を使っていない")
            self.assertIn("find_python)", text, f"{rel} が解決結果を使っていない")

    def test_setup_records_absolute_interpreter(self):
        """launchd/cron に登録するのは「動く」python3の絶対パス。"""
        text = (ROOT / "terminal" / "setup" / "setup.sh").read_text(encoding="utf-8")
        self.assertIn("<string>$PY</string>", text)
        self.assertIn('CRON_LINE="17 * * * * $PY', text)
        self.assertNotIn("$(command -v python3)", text)


if __name__ == "__main__":
    unittest.main()
