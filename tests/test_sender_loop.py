"""sender.py の送信ループ: 断られたファイルの退避と、大きい会話の分割のテスト。"""
import http.server
import importlib.util
import io
import json
import os
import sys
import tempfile
import threading
import time
import unittest
import urllib.request
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "nas" / "ingest"))
from parsers import parse_transcript  # noqa: E402


def load_sender(spool: Path):
    path = [str(ROOT / "terminal" / "hooks"), *sys.path]
    with mock.patch.object(sys, "path", path):
        spec = importlib.util.spec_from_file_location(
            "sender_under_test", ROOT / "terminal" / "hooks" / "sender.py")
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
    mod.SPOOL = spool
    return mod


class LoopCase(unittest.TestCase):
    def setUp(self):
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        self.spool = Path(d.name)
        for name in ("pending", "sent"):
            (self.spool / name).mkdir()
        self.mod = load_sender(self.spool)
        self.codes, self.got = {}, []
        self.body = '{"payload_id": 1}'
        self.healthy, self.now = True, 1_800_000_000.0

    def put(self, name, body="{}"):
        (self.spool / "pending" / name).write_text(body, encoding="utf-8")

    def names(self, where):
        d = self.spool / where
        return sorted(p.name for p in d.glob("*")) if d.exists() else []

    def run_loop(self, curl=None):
        """codesは名前ごとの応答。curl=Noneならcurlの結果はurllibと同じ。"""
        order = []

        def read(path):
            order.append(path.name)
            if self.codes.get(path.name) == "memory":
                raise MemoryError
            if self.codes.get(path.name) == "ioerror":
                raise OSError(5, "I/O error")
            return b"{}"

        def access(path, mode):
            return self.codes.get(path.name) != "unreadable"

        def post(opener, url, token, data):
            self.got.append(order[-1])
            return self.codes.get(order[-1], 200), self.body

        def post_curl(url, token, cert, f):
            return (self.codes.get(f.name, 200) if curl is None else curl), self.body
        with mock.patch.object(self.mod, "_post", side_effect=post), \
                mock.patch.object(Path, "read_bytes", autospec=True, side_effect=read), \
                mock.patch.object(self.mod.os, "access", side_effect=access), \
                mock.patch.object(self.mod.time, "time", return_value=self.now), \
                mock.patch.object(self.mod, "_healthy", return_value=self.healthy), \
                mock.patch.object(self.mod, "_post_curl", side_effect=post_curl) as c:
            self.done = self.mod._send_pending(None, "u", "t", "c")
        return c


class TestSend(LoopCase):
    def test_rejected_file_does_not_stop_the_rest(self):
        for n in ("a.json", "b.json", "c.json"):
            self.put(n)
        self.codes = {"a.json": 400}
        self.run_loop()
        self.assertEqual(self.names("rejected"), ["a.json"])
        self.assertEqual(self.names("sent"), ["b.json", "c.json"])
        self.assertIn("a.json HTTP 400", (self.spool / "rejected.log").read_text("utf-8"))

    def test_unreachable_and_auth_errors_keep_everything(self):
        self.healthy = False
        for code in (0, 500, 503, 401, 302, 429):
            self.put("a.json")
            self.put("b.json")
            (self.spool / "send-failures.json").unlink(missing_ok=True)
            self.codes, self.got = {"a.json": code}, []
            self.run_loop()
            self.assertEqual(self.names("pending"), ["a.json", "b.json"], code)
            self.assertEqual(self.got, ["a.json"], code)
        self.assertEqual(self.names("rejected"), [])

    def test_bad_file_is_rejected_after_repeats_and_a_day(self):
        self.put("a.json")
        self.codes = {"a.json": 500}
        for i in range(self.mod.REJECT_AFTER + 2):
            self.put(f"b{i}.json")
            self.run_loop()
            self.now += 3600
        self.assertEqual(self.names("pending"), ["a.json"])   # まだ1日たっていない
        self.assertIn("b0.json", self.names("sent"))
        self.now += self.mod.REJECT_AFTER_SEC
        self.healthy = False      # NASが途中で止まった回は数えない
        self.put("c.json")
        self.run_loop()
        self.assertEqual(self.names("pending"), ["a.json"])
        self.healthy = True
        self.put("d.json")
        self.run_loop()
        self.assertEqual(self.names("pending"), [])
        self.assertEqual(self.names("rejected"), ["a.json"])
        self.assertFalse((self.spool / "send-failures.json").exists())

    def test_no_response_is_never_rejected(self):
        self.put("a.json")
        self.codes = {"a.json": 0}
        for i in range(self.mod.REJECT_AFTER + 2):
            self.put(f"b{i}.json")
            self.run_loop()
            self.now += self.mod.REJECT_AFTER_SEC
        self.assertEqual(self.names("pending"), ["a.json"])

    def test_refusing_everything_rejects_nothing(self):
        for n in ("a.json", "b.json"):
            self.put(n)
        self.codes = {"a.json": 400, "b.json": 400}
        self.run_loop()
        self.assertEqual(self.names("pending"), ["a.json", "b.json"])
        self.assertFalse(self.done)

    def test_failure_to_move_aside_keeps_the_file(self):
        for n in ("a.json", "b.json", "c.json"):
            self.put(n)
        (self.spool / "rejected").write_text("", encoding="utf-8")    # フォルダを作れない
        self.codes = {"a.json": 400, "c.json": 500}
        self.run_loop()
        self.assertEqual(self.names("pending"), ["a.json", "c.json"])
        self.assertIn("c.json", (self.spool / "send-failures.json").read_text("utf-8"))

    def test_refusals_are_limited_until_something_is_saved(self):
        bad = [f"a{i:02d}.json" for i in range(12)]
        for n in bad + ["b.json"]:
            self.put(n)
        self.codes = dict.fromkeys(bad, 400)
        for _ in range(2):
            self.got = []
            self.run_loop()
            self.assertEqual(len(self.got), self.mod.MAX_FAILURES)
            self.assertFalse(self.done)
            self.now += 3600
        self.run_loop()
        self.assertEqual(self.names("sent"), ["b.json"])
        self.assertTrue(self.names("rejected"))

    def test_saving_with_many_stuck_files_still_counts_as_working(self):
        names = [f"{i}.json" for i in range(self.mod.MAX_FAILURES + 2)]
        for n in names:
            self.put(n)
        self.codes = dict.fromkeys(names, 0)
        self.run_loop()
        self.run_loop()
        self.put("new.json")
        self.run_loop()
        self.assertEqual(self.names("sent"), ["new.json"])
        self.assertTrue(self.done)

    def test_result_tells_whether_the_server_is_saving(self):
        self.run_loop()
        self.assertTrue(self.done)                  # 送るものが無い
        self.put("a.json")
        self.codes = {"a.json": 500}
        self.run_loop()
        self.assertFalse(self.done)                 # /healthは正常でも保存できていない
        self.put("b.json")
        self.run_loop()
        self.assertTrue(self.done)
        self.put("c.json")
        self.healthy = False                        # 途中でNASが止まった
        self.run_loop()
        self.assertFalse(self.done)

    def test_kind_unknown_to_old_server_waits(self):
        old = [f"codex-{c}.json" for c in "abcdefgh"]
        for n in old:
            self.put(n)
        self.codes = dict.fromkeys(old, 400)
        self.body = '{"payload_id": 1, "detail": "unknown agent: codex"}'
        for i in range(self.mod.REJECT_AFTER + 2):
            self.put(f"d{i}.json")
            self.got = []
            self.run_loop()
            self.assertEqual(self.got, ["codex-a.json", f"d{i}.json"])
            self.now += self.mod.REJECT_AFTER_SEC
        self.assertEqual(self.names("pending"), old)
        self.assertIn("d0.json", self.names("sent"))
        self.codes = {}
        self.run_loop()
        self.assertEqual(self.names("pending"), [])

    def test_file_too_large_for_memory_goes_through_curl(self):
        self.put("a.json")
        self.codes = {"a.json": "memory"}
        self.assertEqual(self.run_loop(curl=200).call_count, 1)
        self.assertEqual(self.names("sent"), ["a.json"])

    def test_full_disk_does_not_stop_sending(self):
        for n in ("a.json", "b.json"):
            self.put(n)
        self.codes = {"a.json": 500}
        with mock.patch.object(Path, "write_text", side_effect=OSError(28, "full")):
            self.run_loop()
        self.assertEqual(self.names("sent"), ["b.json"])

    def test_outage_does_not_count_toward_the_waiting_time(self):
        self.put("a.json")
        self.codes, self.healthy = {"a.json": 500}, False
        self.run_loop()
        self.now += 2 * self.mod.REJECT_AFTER_SEC
        self.healthy = True
        for i in range(self.mod.REJECT_AFTER + 1):
            self.put(f"b{i}.json")
            self.run_loop()
            self.now += 60
        self.assertEqual(self.names("pending"), ["a.json"])

    def test_failed_files_take_turns(self):
        names = [f"{i}.json" for i in range(self.mod.MAX_FAILURES + 1)]
        for n in names:
            self.put(n)
        self.codes = dict.fromkeys(names, 0)
        for i in range(2):
            self.run_loop()
            self.assertFalse(self.done)
            self.now += 3600
        self.assertEqual(set(self.got), set(names))
        self.codes = {n: 0 for n in names[:-1]}
        self.run_loop()
        self.now += 3600
        self.run_loop()
        self.assertEqual(self.names("sent"), names[-1:])

    def test_nothing_saved_means_nothing_is_rejected(self):
        """/healthに出ない障害(容量不足等): 除外・重複の200は、保存できた証拠にしない。"""
        self.body = '{"excluded": true}'
        self.codes = {"b.json": 500}
        for _ in range(self.mod.REJECT_AFTER + 2):
            self.put("a.json")
            self.put("b.json")
            self.run_loop()
            self.now += self.mod.REJECT_AFTER_SEC
        self.assertEqual(self.names("pending"), ["b.json"])
        self.assertEqual(self.names("rejected"), [])

    def test_many_bad_files_do_not_block_the_rest(self):
        for code in (500, 0):
            bad = [f"a{i:02d}.json" for i in range(12)]
            for n in bad + [f"b{code}.json"]:
                self.put(n)
            self.codes = dict.fromkeys(bad, code)
            for _ in range(3):
                self.got = []
                self.run_loop()
                self.assertLessEqual(len(self.got), self.mod.MAX_FAILURES + 1)
            self.assertIn(f"b{code}.json", self.names("sent"))
            for n in bad:
                (self.spool / "pending" / n).unlink()

    def test_failed_file_goes_last_and_is_remembered_when_unhealthy(self):
        self.put("a.json")
        self.put("b.json")
        self.codes, self.healthy = {"a.json": 0}, False
        self.run_loop()
        self.assertEqual(self.got, ["a.json"])
        self.run_loop()
        self.assertEqual(self.got, ["a.json", "b.json", "a.json"])
        self.assertEqual(self.names("sent"), ["b.json"])

    def test_unreadable_file_is_skipped(self):
        self.put("a.json")
        self.put("b.json")
        self.codes = {"a.json": "unreadable"}
        self.run_loop()
        self.assertTrue(self.done)
        self.run_loop()
        self.assertFalse(self.done)
        self.assertEqual((self.names("pending"), self.names("sent")), (["a.json"], ["b.json"]))
        self.put("a0.json")
        self.put("c.json")
        self.codes["a0.json"] = "ioerror"
        self.run_loop()
        self.assertEqual(self.names("sent"), ["b.json", "c.json"])
        (self.spool / "pending" / "a0.json").unlink()
        agy = [f"agy-c-{i:09d}-agy-x.json" for i in (0, 10)]
        for n in agy:
            self.put(n)
        self.codes[agy[0]] = "unreadable"
        self.run_loop()
        self.assertEqual(self.names("pending"), ["a.json"] + agy)

    def test_split_parts_stay_in_order(self):
        parts = [f"transcript-e1-p{i:03d}.json" for i in (1, 2)]
        for n in parts + ["transcript-e2.json"]:
            self.put(n)
        self.codes = {parts[0]: 500}
        self.run_loop()
        self.assertEqual(self.names("pending"), parts)
        self.run_loop()                             # 2回目も p002 を先に送らない
        self.assertEqual(self.names("pending"), parts)
        self.assertEqual(self.names("sent"), ["transcript-e2.json"])

    def test_agy_chunks_stay_in_order(self):
        a = [f"agy-conv1-{i:09d}-agy-x.json" for i in (0, 10)]
        for n in a + ["agy-conv2-000000000-agy-y.json"]:
            self.put(n)
        self.codes = {a[0]: 500}
        self.run_loop()
        self.assertEqual(self.names("pending"), a)
        self.assertEqual(self.names("sent"), ["agy-conv2-000000000-agy-y.json"])

    def test_curl_is_used_after_urllib_cannot_connect(self):
        self.put("a.json")
        self.put("b.json")
        self.codes = {"a.json": 0}
        c = self.run_loop(curl=200)
        self.assertEqual((c.call_count, self.got), (2, ["a.json"]))
        self.assertEqual(self.names("sent"), ["a.json", "b.json"])

    def test_real_http_status(self):
        class H(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                self.send_response(200 if self.path == "/health" else 404)
                self.end_headers()

            def do_POST(self):
                self.rfile.read(int(self.headers["Content-Length"]))
                self.send_response(int(self.path[1:]))
                self.end_headers()
                self.wfile.write(b'{"payload_id": 1}')

            def log_message(self, *a):
                pass

        srv = http.server.HTTPServer(("127.0.0.1", 0), H)
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.put("a.json")
        f = self.spool / "pending" / "a.json"
        op = urllib.request.build_opener(self.mod._NoRedirect())
        for code in (200, 400, 500, 302):
            url = f"http://127.0.0.1:{srv.server_port}/{code}"
            health = f"http://127.0.0.1:{srv.server_port}/ingest"
            self.assertEqual(self.mod._post(op, url, "t", b"{}")[0], code)
            c, body = self.mod._post_curl(url, "t", "/dev/null", f)
            self.assertEqual((c, self.mod._saved(body)), (code, True))
            if code != 302:
                self.assertTrue(self.mod._saved(self.mod._post(op, url, "t", b"{}")[1]), code)
        body = self.mod._post(op, url.replace("/302", "/200"), "t", b"{}")[1]
        self.assertTrue(self.mod._saved(body))
        self.assertTrue(self.mod._healthy(op, health, "/dev/null"))
        srv.shutdown()
        srv.server_close()
        self.assertEqual(self.mod._post(op, url, "t", b"{}"), (0, ""))
        self.assertFalse(self.mod._healthy(op, health, "/dev/null"))


class TestMain(LoopCase):
    def test_sent_copies_are_kept_while_sending_fails(self):
        old = self.spool / "sent" / "old.json"
        cert = self.spool / "cert.pem"
        cert.write_text("x", encoding="utf-8")
        (self.spool / "config.json").write_text(json.dumps({
            "ingest_url": "https://127.0.0.1:1/ingest", "api_token": "t",
            "tls_cert": str(cert)}), encoding="utf-8")
        self.mod.CONFIG = self.spool / "config.json"
        self.mod.agents_sync = None
        for done in (False, True):
            old.write_text("{}", encoding="utf-8")
            os.utime(old, (0, 0))
            with mock.patch.multiple(
                    self.mod, spool_codex=mock.Mock(), spool_opencode=mock.Mock(),
                    spool_agy=mock.Mock(), register_agy_bridge=mock.Mock(),
                    register_hermes_bridge=mock.Mock(),
                    convert_agent_settings=mock.Mock(), _send_pending=mock.Mock(return_value=done)), \
                    mock.patch.object(self.mod.ssl, "create_default_context"), \
                    mock.patch.object(self.mod.urllib.request, "build_opener"):
                self.mod.main()
                self.mod._send_pending.assert_called_once()
            self.assertEqual(old.exists(), not done)

    def test_timed_out_conversion_leaves_no_process(self):
        """時間切れでは、変換が起こしたプログラムも終わらせる。残すと、後から古い設定を書き戻しうる。"""
        late, pids = self.spool / "late", self.spool / "pids"
        (self.spool / "agent_convert.py").write_text(
            "import os, subprocess\n"
            "p = subprocess.Popen(['sh', '-c', 'sleep 3; echo x > \"$0\"', %r])\n"
            "open(%r, 'w').write('%%d %%d' %% (os.getpid(), p.pid))\n"
            "p.wait()\n" % (str(late), str(pids)), encoding="utf-8")
        with mock.patch.object(self.mod, "__file__", str(self.spool / "sender.py")), \
                mock.patch("sys.stderr", new_callable=io.StringIO) as err:
            self.mod.convert_agent_settings(timeout=1.5)
        self.assertIn("動かせなかった", err.getvalue())
        self.assertEqual(len(pids.read_text().split()), 2)
        time.sleep(2.5)
        self.assertFalse(late.exists())

    def test_conversion_errors_are_passed_on(self):
        (self.spool / "agent_convert.py").write_text(
            "import sys\nsys.stderr.write('困った')\nsys.exit(1)\n", encoding="utf-8")
        with mock.patch.object(self.mod, "__file__", str(self.spool / "sender.py")), \
                mock.patch("sys.stderr", new_callable=io.StringIO) as err:
            self.mod.convert_agent_settings()
        self.assertEqual(err.getvalue(), "困った")

    def test_timeout_grows_with_size(self):
        self.assertEqual(self.mod._timeout(1000), 60)
        self.assertGreaterEqual(self.mod._timeout(self.mod.TRANSCRIPT_CHUNK_BYTES), 150)


class TestSplit(LoopCase):
    def run_loop(self):
        def post(opener, url, token, data):
            try:
                json.loads(data)
                return 200, '{"payload_id": 1}'
            except ValueError:
                return 400, ""
        with mock.patch.object(self.mod, "_post", side_effect=post):
            self.mod._send_pending(None, "u", "t", "c")

    def payload(self, n=40):
        lines = [json.dumps({
            "type": "user" if i % 2 else "assistant", "uuid": f"u{i}", "sessionId": "s",
            "timestamp": "2026-01-01T00:00:00Z",
            "message": {"role": "user", "content": f"発言{i} \u2028 " + "x" * 50},
        }, ensure_ascii=bool(i % 3)) for i in range(n)]
        return {"device": "d", "kind": "transcript", "event_id": "e1", "session_id": "s",
                "project_dir": "/p", "git_remote_url": None, "transcript": "\n".join(lines)}

    def test_large_transcript_is_split_without_loss(self):
        src = self.payload()
        self.put("transcript-e1.json", json.dumps(src, ensure_ascii=False))
        self.mod.TRANSCRIPT_CHUNK_BYTES = 1500
        self.run_loop()
        self.assertEqual(self.names("pending"), [])
        parts = [json.loads((self.spool / "sent" / n).read_text("utf-8"))
                 for n in self.names("sent")]
        self.assertGreater(len(parts), 2)
        self.assertEqual("".join(p["transcript"] for p in parts), src["transcript"])
        self.assertEqual([p["event_id"] for p in parts],
                         [f"e1-p{i:03d}" for i in range(1, len(parts) + 1)])
        for p in parts:
            self.assertLessEqual(len(p["transcript"].encode()), 1500)
            self.assertEqual((p["session_id"], p["project_dir"]), ("s", "/p"))
        strip = [{k: v for k, v in r.items() if k != "payload_id"}
                 for p in parts for r in parse_transcript(p, 1)]
        whole = [{k: v for k, v in r.items() if k != "payload_id"}
                 for r in parse_transcript(src, 1)]
        self.assertEqual(strip, whole)
        self.assertTrue(whole)

    def test_large_one_waits_for_the_others(self):
        self.put("transcript-e1.json", json.dumps(self.payload()))
        self.put("z.json")
        self.mod.TRANSCRIPT_CHUNK_BYTES = 1500
        with mock.patch.object(self.mod, "_split_transcript", side_effect=KeyboardInterrupt):
            with self.assertRaises(KeyboardInterrupt):
                self.run_loop()
        self.assertEqual(self.names("sent"), ["z.json"])

    def test_part_slightly_over_the_limit_is_sent(self):
        name = "transcript-e1-p001.json"
        self.put(name, json.dumps(self.payload()))
        self.mod.TRANSCRIPT_CHUNK_BYTES = 1500
        self.run_loop()
        self.assertEqual(self.names("sent"), [name])

    def test_small_or_other_agent_is_untouched(self):
        body = json.dumps(self.payload(2))
        self.put("transcript-e1.json", body)
        self.put("codex-1.json", json.dumps({**self.payload(), "agent": "codex"}))
        self.mod.TRANSCRIPT_CHUNK_BYTES = 1500
        self.run_loop()
        self.assertEqual(self.names("sent"), ["codex-1.json", "transcript-e1.json"])
        self.assertEqual((self.spool / "sent/transcript-e1.json").read_text("utf-8"), body)

    def test_split_is_all_or_nothing(self):
        self.put("transcript-e1.json", json.dumps(self.payload()))
        self.mod.TRANSCRIPT_CHUNK_BYTES = 1500
        real = Path.write_text

        def write(path, *a, **k):
            if "-p003" in path.name:
                raise OSError(28, "full")
            return real(path, *a, **k)
        with mock.patch.object(Path, "write_text", autospec=True, side_effect=write):
            with self.assertRaises(OSError):
                self.mod._split_transcript(self.spool / "pending" / "transcript-e1.json")
        self.assertEqual(self.names("pending"), ["transcript-e1.json"])
        self.put("ok.json")
        with mock.patch.object(Path, "write_text", autospec=True, side_effect=write):
            self.run_loop()                         # 大きいままでは送らない
        self.assertEqual(self.names("pending"), ["transcript-e1.json"])
        self.assertEqual(self.names("sent"), ["ok.json"])

    def test_private_key_is_not_cut(self):
        key = ["-----BEGIN RSA PRIVATE KEY-----"] + ["k" * 100] * 12 + ["-----END RSA PRIVATE KEY-----"]
        lines = ["x" * 100] * 9 + key + ["y" * 100] * 30 + [key[0]] + ["z" * 100] * 60
        src = {**self.payload(1), "transcript": "\n".join(lines)}
        self.put("transcript-e1.json", json.dumps(src))
        self.mod.TRANSCRIPT_CHUNK_BYTES = 1500
        self.run_loop()
        parts = [json.loads((self.spool / "sent" / n).read_text("utf-8"))["transcript"]
                 for n in self.names("sent")]
        self.assertEqual("".join(parts), src["transcript"])
        self.assertTrue(any(key[0] in p and key[-1] in p for p in parts))
        self.assertLessEqual(max(map(len, parts)), 3000)

    def test_broken_large_file_is_left_for_the_server(self):
        self.put("transcript-x.json", '{"transcript": "' + "x" * 3000)
        self.mod.TRANSCRIPT_CHUNK_BYTES = 1500
        self.put("ok.json")
        self.run_loop()
        self.assertEqual(self.names("rejected"), ["transcript-x.json"])


if __name__ == "__main__":
    unittest.main()
