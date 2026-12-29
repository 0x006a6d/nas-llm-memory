"""ingest が、DBに入らない文字を取り除くことの検査(DB不要)。

app.py の依存が無い端末では skip する。
実行: python3 -m unittest discover tests
"""
import json
import unittest

from test_ingest_muse import app_mod, skip_reason


@unittest.skipIf(app_mod is None, skip_reason)
class TestStorable(unittest.TestCase):
    def test_nul_and_lone_surrogate_are_removed_everywhere(self):
        got = app_mod.storable({"a\0": ["x\0y", {"b": "\ud800z"}], "n": 1, "t": None})
        self.assertEqual(got, {"a": ["xy", {"b": "?z"}], "n": 1, "t": None})

    def test_normal_text_is_unchanged(self):
        for s in ("日本語😀", "\\u0000 と書いた文", "改行\nタブ\t"):
            self.assertEqual(app_mod.storable(s), s)

    def test_secret_split_by_nul_is_still_masked(self):
        payload = app_mod.storable({"transcript": "password=hun\0ter2"})
        got = app_mod._mask_payload(payload, "transcript", "claude-code")
        self.assertNotIn("ter2", got["transcript"])

    def test_secret_completed_by_decoding_is_masked(self):
        line = json.dumps({"type": "user", "uuid": "u-1", "message": {
            "role": "user", "content": "pass\0word=hunter2"}})
        payload = app_mod._mask_payload(app_mod.storable({"transcript": line}),
                                        "transcript", "claude-code")
        row = app_mod.storable_row(app_mod.parse_transcript(payload, 1)[0])
        self.assertNotIn("hunter2", row["content"])
        self.assertNotIn("\0", row["content"])

    def rows(self, *contents, ascii_only=False):
        lines = [json.dumps({"type": "user", "uuid": f"u{i}", "sessionId": "s",
                             "message": {"role": "user", "content": c}}, ensure_ascii=ascii_only)
                 for i, c in enumerate(contents)]
        p = app_mod._mask_payload(app_mod.storable({"transcript": "\n".join(lines)}),
                                  "transcript", "claude-code")
        self.assertEqual(p["transcript"].count("\n"), len(lines) - 1)
        return p["transcript"], [r["content"] for r in app_mod.parse_transcript(p, 1)]

    def test_marks_in_distant_messages_do_not_swallow_the_ones_between(self):
        head, tail = (f"-----{w} PRIVATE " + "KEY-----" for w in ("BEGIN", "END"))
        _, got = self.rows(f"見出しは {head}", "間の発言", f"終わりは {tail}", "後の発言")
        self.assertEqual(got, [f"見出しは {head}", "間の発言", f"終わりは {tail}", "後の発言"])
        raw, got = self.rows(f"{head}\nMIIabc\n{tail} 済み")
        self.assertEqual(got, ["[REDACTED:private-key-pem] 済み"])
        self.assertNotIn("MIIabc", raw)

    def test_key_split_over_strings_is_masked_but_talk_is_kept(self):
        head, tail = (f"-----{w} PRIVATE " + "KEY-----" for w in ("BEGIN", "END"))
        body, sha = "MIIEabc7+/" * 6, "0123456789abcdef" * 4
        blocks = [{"type": "text", "text": t} for t in (head, body, tail)]
        for contents in ((head, body, tail), (f"$ cat\n{head}\n{body}", body, f"{body}\n{tail}"),
                         ("前", blocks, "後"), (json.dumps([head, body, tail]),),
                         (f"{head}\nProc-Type: 4,ENCRYPTED\n\nMIIE", body, tail)):
            raw, _ = self.rows(*contents)
            self.assertNotIn("MIIEabc7", raw)
        import random
        rnd = random.Random(1)
        abc = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/"
        key = ["".join(rnd.choices(abc, k=64)) for _ in range(5)] + ["Qk3" + "x" * 20 + "=="]
        key[2] = "/a/b/c/" + key[2][7:]
        whole = [head, *key, tail]
        fence = "`" * 3
        shapes = {
            "差分": [{"lines": ["-" + x for x in whole]}],
            "字下げ": ["    " + x for x in whole],
            "行番号": [f"{i}\t{x}" for i, x in enumerate(whole, 1)],
            "見出しの行": ["\n".join([head, "Proc-Type: 4,ENCRYPTED", "", *key[:3]]), "\n".join([*key[3:], tail])],
            "JSONの中": [json.dumps({"out": "\n".join(x)}) for x in (whole[:3], whole[3:5], whole[5:])],
            "コードの差分": [{"lines": ['+"' + x + '\\n"' for x in whole]}],
            "囲い": ["\n".join([fence, head, *key[:3], fence]), "\n".join([*key[3:], tail])],
            "長い1行": [head, '-"' + "".join(key[:5]) + '",', *whole[-2:]],
            "1行ずつ": whole,
            "切れたJSON": ['["' + '",\n "'.join(whole[:4]), "\n".join(whole[4:])],
        }
        for name, contents in shapes.items():
            raw, _ = self.rows(*contents)
            self.assertEqual([k for k in key if k in raw], [], name)
        talk = [head, "間の発言", sha, "/home/user/projects/some/long/path/without/dots/x", body[:20]]
        self.assertEqual(self.rows(*talk)[1], talk)
        raw, _ = self.rows(head, f"{body}\nEndOfKey1w==", tail)
        self.assertNotIn("EndOfKey1w", raw)
        self.assertEqual(self.rows(head, *["発言"] * 250, body)[1][-1], body)      # END が無いまま続いた
        cwd = {"cwd": "/home/User1/Projects/Some/Long/Path/Without/Dots"}
        got = app_mod.mask_jsonl("\n".join(json.dumps(x) for x in ({"m": head}, {"m": body}, cwd)))
        self.assertEqual(json.loads(got.split("\n")[2]), cwd)
        built = "Build123" * 8                                    # 鍵が終わったあとは触れない
        self.assertEqual(self.rows(head, f"{head}\n{body}\n{tail}", built)[1][-1], built)
        line = json.dumps({"m": head})
        self.assertNotIn("MIIEabc7", app_mod.mask_jsonl(f"{line}\n{body}\n" + json.dumps({"m": tail})))
        keep = {"cwd": "/home/User1/Projects/Some/Long/Path/Without/Dots", "password を変えますか？": "はい",
                "Should we rotate the admin password?": "Yes",
                "args": '{"needs_password":false,"password":null}'}
        for hide in ({"DB password": "MIIabc"}, {"Enter the new admin DB password": "MIIabc"}, {"/prod/db/password": "MIIabc"}, {"DBのpassword": "MIIabc"},
                     {"x" * 200 + "_password": "MIIabc"}, {"c": 'curl -d "{\\"password\\":\\"MIIabc\\"}"'},
                     {"c": '"aws_secret_access_key": "' + "MIIabc7/" * 5 + '"'},
                     {"//registry.example/:_password": "MIIabc"},
                     {"c": 'h = {"Authorization": "Bearer MIIabcdef"}'}):
            self.assertNotIn("MIIabc", app_mod.mask_jsonl(json.dumps(hide)))
        self.assertEqual(json.loads(app_mod.mask_jsonl(f"{line}\n{json.dumps(keep)}").split("\n")[1]), keep)
        after = [f"{head} という見出しの話", body]
        self.assertEqual(self.rows(*after)[1], after)

    def test_time_does_not_blow_up(self):
        import time
        head = "-----BEGIN PRIVATE " + "KEY-----"
        for unit in ("\\n", "\\", '"', "+", "A", "+A", '\\"', " ", "1", "-", "password", "password\\", "A=",
                     head, "=", "password: ", "authorization: ", "'", "/", "\n+", "{", '{"a":'):
            for text in (unit * (100_000 // len(unit)), "A" * 50 + unit * 90 + "!"):
                for tail in ("", "!"):
                    with self.subTest(unit):
                        t0 = time.monotonic()
                        app_mod.mask_jsonl(json.dumps({"m": head}) + "\n" + json.dumps({"m": text + tail}))
                        self.assertLess(time.monotonic() - t0, 2)

    def test_masking_does_not_break_lines(self):
        for text in ('password="a b"', "password=\\", 'f"password={DB}"', '{"password": "x\\"y"}',
                     "password: 'a\nb'", "前\u2028後", "\ud800", "a\0b"):
            for ascii_only in (True, False):
                with self.subTest(text, ascii_only=ascii_only):
                    if text == "\ud800" and not ascii_only:
                        continue
                    self.assertEqual(len(self.rows("前", text, "後", ascii_only=ascii_only)[1]), 3)

    def test_values_are_masked_by_key_and_across_plain_lines(self):
        line = json.dumps({"input": {"db_password": "hunter2", "pwd": 12345, "n": 1.5}})
        got = app_mod.mask_jsonl(line)
        self.assertNotIn("hunter2", got)
        self.assertNotIn("12345", got)
        self.assertEqual(json.loads(got)["input"]["n"], 1.5)
        head, tail = (f"-----{w} PRIVATE " + "KEY-----" for w in ("BEGIN", "END"))
        for obj in ({"SecretAccessKey": "MIIabc"},
                    {"arguments": json.dumps({"cmd": 'export PASSWORD="MIIabc"'})},
                    {"arguments": json.dumps({"headers": {"Authorization": "Bearer MIIabc"}})}, {"password": ["MIIabc"]},
                    {"headers": {"Authorization": "Bearer MIIabc"}}, {"sk-" + "MIIabc" * 5: "x"},
                    {"env": {"AWS_SECRET_ACCESS_KEY": {"v": "MIIabc"}}}):
            with self.subTest(str(obj)[:40]):
                got = app_mod.mask_jsonl(json.dumps(obj))
                self.assertNotIn("MIIabc", got)
                json.loads(got)
        for n in (*range(100, 1100, 20), 3000, 20_000):
            deep = '{"password": "MIIabc", "x": ' + "[" * n + "]" * n + "}"
            self.assertNotIn("MIIabc", app_mod.mask_jsonl(deep))
        self.assertEqual(len(app_mod.mask_jsonl('{"a": "x\\u2028y"}').splitlines()), 1)
        self.assertNotIn("MIIabc", app_mod.mask_jsonl(f"{line}\n{head}\nMIIabc\n{tail}\n{line}"))

    def test_masked_lines_stay_readable_as_json(self):
        import random
        rnd = random.Random(385)
        end = "-----END PRIVATE " + "KEY-----"
        parts = ['"', "\\", "\n", "\r", "\t", "\u3042", "\x01", "/", " ", "-", ".", "\\n", '\\"', "ab"]
        for n in range(1500):
            lead = "".join(rnd.choices(parts, k=rnd.randrange(8)))
            size = rnd.randrange(19_960, 20_010) if n % 5 == 0 else rnd.randrange(40, 90)
            body = "Q" * rnd.randrange(3) + "".join(rnd.choices(["A", "\n", "\\n"], [30, 1, 1], k=size))
            for ascii_ in (True, False):
                line = json.dumps({"a": lead + body + end}, ensure_ascii=ascii_)
                out = app_mod.mask_text(line)
                self.assertIn("[REDACTED:private-key-pem]", out)
                if n % 5:                    # 上限より長い分の手前は残る(鍵はそこまで長くない)
                    self.assertNotIn("AAAA", out)
                json.loads(out)

    def test_private_key_sent_in_two_parts_is_masked(self):
        body = "\n".join("Ab3+/" * 12 for _ in range(6))
        head, tail = (f"-----{w} PRIVATE " + "KEY-----" for w in ("BEGIN", "END"))
        for text in (f"{head}\n{body}", f"{body}\n{tail}"):
            for sent in (text, json.dumps({"content": text})):
                with self.subTest(sent[:30]):
                    self.assertNotIn("Ab3+/Ab3", app_mod.mask_text(sent))
        flat = body.replace("\n", "")
        for text in (f'"{head}{flat}"', f"見出し\n{flat}{tail}", f"見出し\t{flat}{tail}",
                     f"é{flat}{tail}"):
            for ascii_only in (True, False):
                sent = json.dumps({"content": text}, ensure_ascii=ascii_only)
                with self.subTest(sent[:30]):
                    self.assertNotIn("Ab3+/Ab3", json.loads(app_mod.mask_text(sent))["content"])
        for n in range(70):          # たどる上限の境目が、エスケープの途中に来ても壊さない
            long = "é\n".join("A" * 60 for _ in range(400)) + "B" * n + "\n" + tail
            for ascii_only in (True, False):
                json.loads(app_mod.mask_text(json.dumps(long, ensure_ascii=ascii_only)))
        mention = f"{head} という見出しの話"
        self.assertEqual(app_mod.mask_text(mention), mention)


if __name__ == "__main__":
    unittest.main()
