"""ingest が Muse の抜粋にかけるマスクの検査(DB不要)。

抜粋は Markdown で、本文は引用(行頭 '>')、発言の区切りは行頭の '##'。マスクのパターンには
改行をまたぐものがあり、全体にそのままかけると、行頭の記号を潰して発言の区切りを読めなくし、
次の引用の行にある値は潰さない。引用を考えてかけた結果、区切りが残り、値も潰れることを確かめる。
app.py の依存が無い端末では skip する(test_ingest_flag.py と同じ)。
実行: python3 -m unittest discover tests
"""
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "nas" / "ingest"))

_SECRETS = tempfile.TemporaryDirectory(prefix="ingest-test-")  # プロセス終了時に片付く
(Path(_SECRETS.name) / "db_password").write_text("pw\n")
(Path(_SECRETS.name) / "api_token").write_text("test-token-0123456789\n")

app_mod = None
skip_reason = ""
with mock.patch.dict(os.environ, {
        "DB_PASSWORD_FILE": str(Path(_SECRETS.name) / "db_password"),
        "API_TOKEN_FILE": str(Path(_SECRETS.name) / "api_token")}):
    try:
        import app as app_mod  # noqa: E402
    except ModuleNotFoundError as e:  # fastapi/psycopg 未導入の端末だけ skip
        if e.name and e.name.split(".")[0] in (
                "fastapi", "starlette", "httpx", "psycopg", "psycopg_pool"):
            skip_reason = f"ingest依存が無い環境: {e}"
        else:  # app.py 自体の import 破損は隠さず失敗させる
            raise

CHAT = "11111111-2222-3333-4444-555555555555"
# user の発言が「Password:」で終わり、次の行が引用や見出しで始まる
TEXT = f"""# Main chat

Chat ID: {CHAT}

## [source:1] user

2026-12-27T05:18:31Z (UTC) · message_id: `u-1`

> ログインの欄
> Password:
> hunter2

## [source:2] user

2026-12-27T05:18:40Z (UTC) · message_id: `u-2`

> 表の見出しは Password:

## [source:3] assistant

2026-12-27T05:18:45Z (UTC) · message_id: `a-3`

> 答え
"""


class FakeCursor:
    rowcount = 1


class FakeConn:
    def __init__(self):
        self.turns = []
        self.others = []

    def execute(self, sql, params=None):
        if "INSERT INTO turns" in sql:
            self.turns.append(params)
        else:
            self.others.append((sql, params))
        return FakeCursor()


@unittest.skipIf(app_mod is None, skip_reason)
class MuseMask(unittest.TestCase):
    def payload(self, **kw):
        p = {"device": "muse", "kind": "transcript", "agent": "muse",
             "session_id": CHAT, "project_dir": "/home/hatch", "transcript": TEXT}
        p.update(kw)
        return p

    def test_turns_survive_and_values_are_masked(self):
        masked = app_mod._mask_payload(self.payload(), "transcript", "muse")
        self.assertNotIn("hunter2", masked["transcript"])
        conn = FakeConn()
        result = app_mod._parse_and_insert(conn, "transcript", masked, 7)
        self.assertEqual(result["parsed"], 3)
        self.assertEqual([t["message_uuid"] for t in conn.turns], ["u-1", "u-2", "a-3"])
        self.assertEqual([t["role"] for t in conn.turns], ["user", "user", "assistant"])
        self.assertEqual(conn.turns[0]["content"],
                         "ログインの欄\nPassword:\n[REDACTED:password-assign]")
        self.assertEqual(conn.turns[1]["content"], "表の見出しは Password:")
        self.assertEqual(conn.turns[2]["content"], "答え")

    def test_partly_unreadable_excerpt_keeps_the_rest_and_leaves_a_note(self):
        text = TEXT.replace("2026-12-27T05:18:40Z (UTC) · message_id: `u-2`", "形の違う時刻の行")
        conn = FakeConn()
        result = app_mod._parse_and_insert(
            conn, "transcript",
            app_mod._mask_payload(self.payload(transcript=text), "transcript", "muse"), 7)
        self.assertEqual([t["message_uuid"] for t in conn.turns], ["u-1", "a-3"])
        self.assertIn("1 件", result["parse_error"])
        self.assertTrue(any("parse_error" in sql for sql, _ in conn.others))

    def test_plain_masking_breaks_the_same_text(self):
        # 引用を考えずにかけると起きること(この検査が、上の検査の前提を確かめる)
        plain = app_mod.mask_value(self.payload())
        self.assertIn("hunter2", plain["transcript"])
        self.assertNotIn("## [source:3] assistant", plain["transcript"])

    def test_other_fields_and_other_agents_use_the_usual_mask(self):
        masked = app_mod._mask_payload(
            self.payload(password="x", note="token: sk-ant-api03-" + "a" * 90),
            "transcript", "muse")
        self.assertEqual(masked["password"], "[REDACTED:password-key]")
        self.assertEqual(masked["session_id"], CHAT)
        other = {"agent": "codex", "kind": "transcript", "transcript": "password: hunter2"}
        self.assertEqual(app_mod._mask_payload(other, "transcript", "codex"),
                         app_mod.mask_value(other))
        memory = self.payload(kind="auto_memory", content="password: hunter2")
        self.assertEqual(app_mod._mask_payload(memory, "auto_memory", "muse"),
                         app_mod.mask_value(memory))

    def test_pem_block_in_quote_is_masked_whole(self):
        mark = "OPENSSH PRIVATE " + "KEY"     # 作り物。公開前の検査のパターンに合う形で書かない
        pem = (f"> 鍵\n> -----BEGIN {mark}-----\n> AAAA\n> BBBB\n"
               f"> -----END {mark}-----\n> 後")
        text = TEXT.replace("> 答え", pem)
        masked = app_mod._mask_payload(self.payload(transcript=text), "transcript", "muse")
        self.assertNotIn("AAAA", masked["transcript"])
        rows = app_mod.parse_muse(masked, 1)
        self.assertEqual(rows[2]["content"], "鍵\n[REDACTED:private-key-pem]\n後")


if __name__ == "__main__":
    unittest.main()
