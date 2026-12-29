"""ingest API — 分散Claude Code環境 記憶統合システム (設計書§4)

受信 → マスク(§8.1) → raw_payloads保存 → パース → turns/auto_memory_snapshots へ冪等INSERT。
「生保存 → パース」の二段構成。パース失敗しても raw_payloads には残る。
"""
import json
import os
import re
import secrets
from datetime import datetime
from pathlib import Path
from typing import Any

import psycopg
from fastapi import Depends, FastAPI, HTTPException, Request
from psycopg.types.json import Json
from psycopg_pool import ConnectionPool

from exclude import is_excluded, load_entries, normalize_project_key
from parsers import (muse_mask_transcript, parse_agy, parse_codex_rollout, parse_muse,
                     parse_opencode,
                     parse_transcript)

# ---------------------------------------------------------------- 設定

def _read_secret(env_name: str) -> str:
    path = os.environ[env_name]
    return Path(path).read_text().strip()


# 非rootの保証: compose の user: ${INGEST_UID} に 0 を渡されても起動させない
if hasattr(os, "getuid") and os.getuid() == 0:
    raise SystemExit("ingest をrootで実行しない: nas/.env の INGEST_UID に非rootのuidを設定する")

DB_PASSWORD = _read_secret("DB_PASSWORD_FILE")
API_TOKEN = _read_secret("API_TOKEN_FILE")

CONNINFO = (
    f"host={os.environ.get('DB_HOST', 'db')} "
    f"port={os.environ.get('DB_PORT', '5432')} "
    f"dbname={os.environ.get('DB_NAME', 'claude_memory')} "
    f"user={os.environ.get('DB_USER', 'claude')} "
    f"password={DB_PASSWORD}"
)

pool = ConnectionPool(CONNINFO, min_size=1, max_size=4, open=False)

app = FastAPI(title="claude-memory ingest")


@app.on_event("startup")
def _startup() -> None:
    pool.open()


@app.on_event("shutdown")
def _shutdown() -> None:
    pool.close()


# ---------------------------------------------------------------- 認証

def require_token(request: Request) -> None:
    auth = request.headers.get("authorization", "")
    # compare_digest: 比較時間からトークンを推測されないように(タイミング攻撃対策)
    if not auth.startswith("Bearer ") or not secrets.compare_digest(auth[7:].strip(), API_TOKEN):
        raise HTTPException(status_code=401, detail="invalid token")


# ---------------------------------------------------------------- マスク (§8.1)

_PATTERNS: list[tuple[str, re.Pattern]] = [
    (p["name"], re.compile(p["pattern"]))
    for p in json.loads(Path(__file__).with_name("redact_patterns.json").read_text())
]


def mask_text(text: str) -> str:
    for name, rx in _PATTERNS:
        def _repl(m: re.Match, _name: str = name) -> str:
            # キャプチャグループがあるパターンは「プレフィックスを残して値だけ潰す」
            prefix = "".join(g for g in m.groups() if g) if m.groups() else ""
            return f"{prefix}[REDACTED:{_name}]"

        text = rx.sub(_repl, text)
    return _mask_half_key(text)


# 前半と後半が別々に届いた秘密鍵。改行は、文字のまま「\\n」と書かれていることもある
_KEY_HEAD = re.compile(
    r"(-----BEGIN [A-Z ]*PRIVATE KEY-----)(?:[A-Za-z0-9+/=\r\n]|\\+[nr]){40,}")
_KEY_END = re.compile(r"-----END [A-Z ]*PRIVATE KEY-----")
_KEY_BODY = re.compile(r"[A-Za-z0-9+/=\\\r\n]{40,}")      # 後ろから前へたどるときの形
_KEY_REACH = 20_000        # たどる長さの上限


def _mask_half_key(text: str) -> str:
    if "PRIVATE KEY-----" not in text:
        return text
    text = _KEY_HEAD.sub(r"\1[REDACTED:private-key-pem]", text)
    # 後半は、END から前へたどる。正規表現で前から探すと、長い base64 のたびに時間が
    # 長さの2乗で延びる
    out, done = [], 0
    for m in _KEY_END.finditer(text):
        body = _KEY_BODY.match(text[max(done, m.start() - _KEY_REACH):m.start()][::-1])
        if body:
            a = m.start() - body.end()
            # たどる長さの上限で止まったときは、行のJSONの「\\n」などの途中のことがある。
            # 途中で切ると、その行を読めなくなる。上限でなければ、手前は形に合わない文字
            # (引用符など)なので、そのまま残す
            if body.end() == _KEY_REACH and text[a - 1] != '"':
                back = text.rfind("\\", max(done, a - 5), a)
                a = back if back >= 0 else a
                esc = re.match(r"\\+(?:u[0-9a-fA-F]{4}|[bfnrt/])?", text[a:a + 20])
                a += esc.end() if esc else 0
            out += [text[done:a], "[REDACTED:private-key-pem]"]
            done = m.start()
    return "".join(out) + text[done:]


_SENSITIVE_KEYS = {"password", "passwd", "pwd"}


def mask_value(value: Any) -> Any:
    """JSON構造を再帰的に辿り、全文字列にマスクを適用する。

    正規表現(値の形式ベース)に加え、JSONキーが認証情報を示す場合は値を形式に関係なく潰す。
    """
    if isinstance(value, str):
        return mask_text(value)
    if isinstance(value, list):
        return [mask_value(v) for v in value]
    if isinstance(value, dict):
        return {
            k: "[REDACTED:password-key]"
            if isinstance(v, str) and k.lower() in _SENSITIVE_KEYS
            else mask_value(v)
            for k, v in value.items()
        }
    return value


def storable(value: Any) -> Any:
    """Postgres の text と jsonb に入らない文字(NUL と、対になっていないサロゲート)を除く。

    端末が書き込み中に止まると、会話ファイルに NUL が並ぶことがある。1文字でもあると
    ペイロードの保存が 500 になり、その会話が全部届かなくなる。
    """
    if isinstance(value, str):
        return value.replace("\x00", "").encode("utf-8", "replace").decode("utf-8")
    if isinstance(value, list):
        return [storable(v) for v in value]
    if isinstance(value, dict):
        return {storable(k): storable(v) for k, v in value.items()}
    return value


def storable_row(row: dict) -> dict:
    """turns に入れる1行から、DBに入らない文字を除く。

    行のJSONを読むと、\\u0000 と書かれていた文字が NUL に戻る。受信時のマスクはその前に
    かかっていて、NUL を挟んだ値を潰せていないので、除いたあとにもう一度かける。
    """
    clean = storable(row)
    return row if clean == row else mask_value(clean)


def _mask_payload(payload: dict, kind: str, agent: str) -> dict:
    """受信したペイロードにマスクをかける。

    Muse の抜粋は Markdown で、本文は引用(行頭 '>')、発言の区切りは行頭の '##' など。
    全体にそのままかけると、改行をまたぐパターンが行頭の記号を潰して区切りを読めなくし、
    次の引用の行にある値は記号に邪魔されて潰れない。抜粋だけは引用を考えてかける。
    """
    text = payload.get("transcript")
    if agent == "muse" and kind == "transcript" and isinstance(text, str):
        rest = mask_value({k: v for k, v in payload.items() if k != "transcript"})
        rest["transcript"] = muse_mask_transcript(text, mask_text)
        return rest
    return mask_value(payload)


# ---------------------------------------------------------------- 収集除外 (§8.3 第二防衛線)

_EXCLUDE_FILE = os.environ.get("SYNC_EXCLUDE_FILE")
_exclude_cache: tuple[float, list] = (0.0, [])


def exclude_entries() -> list:
    """sync-exclude.txt のエントリ(mtimeが変わったら再読込)。未設定なら除外なし。"""
    global _exclude_cache
    if not _EXCLUDE_FILE:
        return []
    try:
        mtime = os.stat(_EXCLUDE_FILE).st_mtime
    except OSError:
        return []  # 配布リポジトリ未マウント等: 第一防衛線(端末側)に任せる
    if mtime != _exclude_cache[0]:
        _exclude_cache = (mtime, load_entries(_EXCLUDE_FILE))
    return _exclude_cache[1]


# ---------------------------------------------------------------- エンドポイント

@app.get("/health")
def health() -> dict:
    with pool.connection() as conn:
        conn.execute("SELECT 1")
    return {"status": "ok"}


@app.post("/ingest", dependencies=[Depends(require_token)])
async def ingest(request: Request) -> dict:
    try:
        payload = await request.json()
    except json.JSONDecodeError:
        raise HTTPException(status_code=400, detail="invalid json")
    if not isinstance(payload, dict):
        raise HTTPException(status_code=400, detail="payload must be an object")
    # 除外の判定とマスクより先: 値の途中に NUL があると、どちらにも合わなくなる
    payload = storable(payload)

    kind = payload.get("kind", "transcript")
    if kind not in ("transcript", "auto_memory"):
        raise HTTPException(status_code=400, detail=f"unknown kind: {kind}")
    agent = payload.get("agent", "claude-code")
    if agent not in ("claude-code", "codex", "opencode", "agy", "muse"):
        raise HTTPException(status_code=400, detail=f"unknown agent: {agent}")

    # 収集除外(§8.3 第二防衛線)。200で応えて何も保存しない:
    # エラーにすると古い除外リストの端末のスプールが詰まり、後続の送信まで止まるため
    entries = exclude_entries()
    project_dir = payload.get("project_dir") or ""
    # device欠落時はparser側(parse_transcript等)と同じ "unknown" に揃える:
    # 除外判定キーと保存キーがズレると除外が素通りするため
    device = payload.get("device", "unknown")
    # 旧仕様のauto_memoryはproject_dirがmunged名(絶対パスでない)。その場合のみ
    # mungedフォールバック判定を使う(新仕様は実cwdが入り、通常判定が効く)
    munged = project_dir if kind == "auto_memory" and not project_dir.startswith("/") else None
    if entries and is_excluded(
        entries,
        project_key=normalize_project_key(payload.get("git_remote_url"), project_dir,
                                          device),
        project_dir=project_dir if project_dir.startswith("/") else None,
        munged_dir=munged,
    ):
        return {"excluded": True}

    # 1. マスクを適用してから生保存(生JSONにも秘密は残さない — §8.1)
    payload = _mask_payload(payload, kind, agent)
    event_id = payload.get("event_id")
    event_id = str(event_id)[:100] if event_id else None

    with pool.connection() as conn:
        # 端末生成のevent_idで再送(at-least-once)を重複排除。event_id無しの旧形式は素通し
        row = conn.execute(
            "INSERT INTO raw_payloads (device, kind, payload, event_id, agent) "
            "VALUES (%s, %s, %s, %s, %s) "
            "ON CONFLICT (event_id) DO NOTHING RETURNING id",
            (device, kind, Json(payload), event_id, agent),
        ).fetchone()
        if row is None:
            return {"duplicate": True, "event_id": event_id}
        payload_id = row[0]

        # 2. パース → 冪等INSERT。セーブポイントで分離し、
        #    内側のDBエラーが raw_payloads の保存と parse_error 記録を巻き込まないようにする
        try:
            with conn.transaction():
                result = _parse_and_insert(conn, kind, payload, payload_id)
        except Exception as exc:  # パース失敗はrawに記録して200(データは失われていない)
            conn.execute(
                "UPDATE raw_payloads SET parse_error = %s WHERE id = %s",
                (str(exc)[:2000], payload_id),
            )
            result = {"payload_id": payload_id, "parse_error": str(exc)[:200]}

    return result


# agent別のtranscriptパーサ(未知のagentは受け口で弾くのでここには来ない)
TRANSCRIPT_PARSERS = {
    "claude-code": parse_transcript,
    "codex": parse_codex_rollout,
    "opencode": parse_opencode,
    "agy": parse_agy,
    "muse": parse_muse,
}


def _parse_and_insert(conn, kind: str, payload: dict, payload_id: int) -> dict:
    device = payload.get("device", "unknown")
    if kind == "transcript":
        parse = TRANSCRIPT_PARSERS.get(payload.get("agent"), parse_transcript)
        rows = parse(payload, payload_id)
        inserted = 0
        for r in rows:
            r = storable_row(r)
            cur = conn.execute(
                """
                INSERT INTO turns (device, project_key, session_id, message_uuid,
                                   role, content, ts, cwd, git_branch, model, payload_id,
                                   agent, originator)
                VALUES (%(device)s, %(project_key)s, %(session_id)s, %(message_uuid)s,
                        %(role)s, %(content)s, %(ts)s, %(cwd)s, %(git_branch)s,
                        %(model)s, %(payload_id)s, %(agent)s, %(originator)s)
                ON CONFLICT (session_id, message_uuid) DO NOTHING
                """,
                r,
            )
            inserted += cur.rowcount
        result = {"payload_id": payload_id, "parsed": len(rows), "inserted": inserted}
        # 一部を取り込めなかったとき(パーサが warning を付けたとき)は、読めた分は保存し、
        # 理由を parse_error に残す
        warning = getattr(rows, "warning", None)
        if warning:
            conn.execute("UPDATE raw_payloads SET parse_error = %s WHERE id = %s",
                         (str(warning)[:2000], payload_id))
            result["parse_error"] = str(warning)[:200]
    else:  # auto_memory
        cur = conn.execute(
            """
            INSERT INTO auto_memory_snapshots (device, project_key, file_path, content, file_mtime)
            VALUES (%s, %s, %s, %s, %s)
            ON CONFLICT (device, file_path, file_mtime) DO NOTHING
            """,
            (
                device,
                normalize_project_key(payload.get("git_remote_url"),
                                      payload.get("project_dir"), device),
                payload.get("file_path", "unknown"),
                payload.get("content", ""),
                payload.get("file_mtime"),
            ),
        )
        result = {"payload_id": payload_id, "inserted": cur.rowcount}
    conn.execute("UPDATE raw_payloads SET parsed_at = now() WHERE id = %s", (payload_id,))
    return result


# ---------------------------------------------------------------- 申し送り(messages)

MESSAGE_BODY_MAX = 4000


@app.post("/message", dependencies=[Depends(require_token)])
async def message(request: Request) -> dict:
    """端末間の申し送りを登録する。宛先は受信側の照合条件(NULL=不問)。"""
    try:
        payload = await request.json()
    except json.JSONDecodeError:
        raise HTTPException(status_code=400, detail="invalid json")
    if not isinstance(payload, dict):
        raise HTTPException(status_code=400, detail="payload must be an object")
    raw_body = payload.get("body")
    if not isinstance(raw_body, str):
        raise HTTPException(status_code=400, detail="body must be a string")
    body = raw_body.strip()
    if not body:
        raise HTTPException(status_code=400, detail="body required")
    # 切り詰めではなく拒否: 切り詰めると境界をまたぐ秘密情報がマスクを逃れる
    if len(body) > MESSAGE_BODY_MAX:
        raise HTTPException(status_code=400, detail="body too long")
    with pool.connection() as conn:
        row = conn.execute(
            "INSERT INTO messages (from_device, to_device, to_project, body) "
            "VALUES (%s, %s, %s, %s) RETURNING id",
            (
                str(payload.get("from_device") or "unknown"),
                str(payload.get("to_device")) if payload.get("to_device") else None,
                str(payload.get("to_project")) if payload.get("to_project") else None,
                mask_text(body),
            ),
        ).fetchone()
    return {"id": row[0]}


# ---------------------------------------------------------------- 会話フラグ(flags)

FLAG_NOTE_MAX = 1000
_SESSION_ID_RE = re.compile(r"[A-Za-z0-9._:-]{1,120}")


@app.post("/flag", dependencies=[Depends(require_token)])
async def flag(request: Request) -> dict:
    """重要な会話のフラグ付与/解除。session_id 単位(turns 本体は変更しない)。"""
    try:
        payload = await request.json()
    except json.JSONDecodeError:
        raise HTTPException(status_code=400, detail="invalid json")
    if not isinstance(payload, dict):
        raise HTTPException(status_code=400, detail="payload must be an object")
    op = payload.get("op") or "add"
    if op not in ("add", "remove"):
        raise HTTPException(status_code=400, detail="unknown op")
    session_id = payload.get("session_id")
    if not isinstance(session_id, str) or not _SESSION_ID_RE.fullmatch(session_id):
        raise HTTPException(status_code=400, detail="invalid session_id")
    note = payload.get("note")
    if note is None:
        note = ""
    if not isinstance(note, str):
        raise HTTPException(status_code=400, detail="note must be a string")
    # 切り詰めではなく拒否(/message と同じ理由)
    if len(note) > FLAG_NOTE_MAX:
        raise HTTPException(status_code=400, detail="note too long")
    # dashboard の 'dashboard-YYYYMMDD' と接頭辞で出所を区別する
    device = re.sub(r"[^A-Za-z0-9._-]", "", str(payload.get("device") or ""))[:60] or "unknown"
    created_by = f"session-{device}-{datetime.now().strftime('%Y%m%d')}"
    with pool.connection() as conn:
        if op == "add":
            row = conn.execute(
                "INSERT INTO flags (session_id, note, created_by) VALUES (%s, %s, %s) "
                # 再フラグでもcreated_byは初回の出所を残す(noteのみ更新)
                "ON CONFLICT (session_id) DO UPDATE SET note = excluded.note "
                "RETURNING session_id",
                (session_id, mask_text(note), created_by),
            ).fetchone()
            return {"session_id": row[0], "op": "add"}
        row = conn.execute(
            "DELETE FROM flags WHERE session_id = %s RETURNING session_id",
            (session_id,),
        ).fetchone()
        return {"op": "remove", "deleted": row is not None}


@app.post("/inbox", dependencies=[Depends(require_token)])
async def inbox(request: Request) -> dict:
    """自分(device×project)宛ての未読を取り出し、既読化して返す。

    取り出しと既読化は1文で原子的に行う(SKIP LOCKEDで同時起動セッションの
    二重注入を防ぐ)。project_keyの解決は収集経路と同じ正規化を使う。
    """
    try:
        payload = await request.json()
    except json.JSONDecodeError:
        raise HTTPException(status_code=400, detail="invalid json")
    if not isinstance(payload, dict):
        raise HTTPException(status_code=400, detail="payload must be an object")
    device = str(payload.get("device") or "unknown")
    project_key = normalize_project_key(payload.get("git_remote_url"),
                                        payload.get("project_dir"), device)
    with pool.connection() as conn:
        rows = conn.execute(
            # UPDATE ... RETURNINGの行順は不定のためCTEで包み、外側でid順に確定させる
            "WITH claimed AS ("
            "UPDATE messages SET read_at = now() WHERE id IN ("
            "SELECT id FROM messages WHERE read_at IS NULL "
            "AND (to_device IS NULL OR to_device = %s) "
            "AND (to_project IS NULL OR to_project = %s) "
            "ORDER BY id LIMIT 20 FOR UPDATE SKIP LOCKED) "
            "RETURNING id, from_device, created_at, body) "
            "SELECT id, from_device, to_char(created_at, 'MM-DD HH24:MI'), body "
            "FROM claimed ORDER BY id",
            (device, project_key),
        ).fetchall()
    if rows:
        # 借覧簿への記帳(供覧。docs/bunsho-kanri.md 第11章): どの端末がいつ申し送りを
        # 受け取ったかの証跡。配信のトランザクションとは分ける(記帳の失敗が
        # 既読化を巻き戻して二重配信にならないように)。記帳失敗は配信を妨げない
        try:
            with pool.connection() as conn:
                conn.execute(
                    "INSERT INTO lending_log "
                    "(actor, channel, action, object_kind, object_ref) "
                    "VALUES (%s, 'inbox', 'kouran', 'message', %s)",
                    (device, Json({"message_ids": [r[0] for r in rows],
                                   "project_key": project_key})),
                )
        except Exception:
            pass
    return {"messages": [
        {"id": r[0], "from": r[1], "at": r[2], "body": r[3]} for r in rows
    ]}
