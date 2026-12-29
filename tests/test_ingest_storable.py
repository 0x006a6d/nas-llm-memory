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
