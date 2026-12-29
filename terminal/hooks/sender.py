#!/usr/bin/env python3
"""sender — スプール内の未送信分をNAS ingest APIへPOSTする(設計書§3.2)

at-least-once。重複はDB側UNIQUE制約で吸収される。
NAS到達不能時は静かに諦める(スプールに残ることが記録)。
NASが受け付けないファイルは rejected/ へ移し、後ろの送信を続ける。
"""
import fcntl
import hashlib
import json
import os
import re
import signal
import socket
import sqlite3
import ssl
import stat
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

# import失敗(部分配布・古いcheckout等)でも本来の送信は止めない。
# 除外判定が使えない間はCodex走査を行わない(fail-closed: 新しい収集経路は
# 除外リストを適用できることが前提)
try:
    import agents_sync
except Exception:
    agents_sync = None
try:
    import exclude
except Exception:
    exclude = None
try:
    import sync_worker
except Exception:
    sync_worker = None

SPOOL = Path.home() / ".claude-spool"
CONFIG = SPOOL / "config.json"
CONFIG_DIR = Path(__file__).resolve().parent.parent  # ~/claude-config
SENT_KEEP_DAYS = 14   # 障害復旧用にsentを保持(設計書§10 P0)
CODEX_MIN_AGE = 300   # 書きかけrollout回避: mtimeが5分以上前のみ送る(Codex追補§2.1)
CODEX_CHUNK_BYTES = 8_000_000  # 1ペイロードに含める行データの上限(巨大rolloutを分割)
OPENCODE_MIN_AGE = 300  # 書きかけ応答回避: 最終更新が5分以上前のmessageのみ送る
OPENCODE_CHUNK_BYTES = 8_000_000  # 1ペイロードに含めるmessage行の上限(初回走査の分割)
AGY_MIN_AGE = 300  # 会話の途中回避: mtimeが5分以上前の会話記録のみ送る
AGY_CHUNK_BYTES = 8_000_000  # 1ペイロードに含めるstep行の上限
CLAUDE_CHUNK_BYTES = 8_000_000  # 1ペイロードに含める会話の行の上限(画像を除いた後)
CLAUDE_WAIT = 3600  # 書きかけの行と閉じていない秘密鍵の続きを待つ時間(最後の更新から)
CLAUDE_MARK_KEEP = 90 * 86400  # 会話ファイルの無い印を残す時間
MUSE_MIN_AGE = 60     # 転送の途中回避: mtimeが1分以上前のファイルのみ送る
MUSE_MAX_BYTES = 8_000_000   # これを超えるファイルは送らない(会話の抜粋は実測で最大 0.5MB)
MUSE_HOME = "/home/hatch"    # Muse の作業場所(project_key と file_path の基準)
# 会話1本を分けて送る大きさ。NASは1ペイロードをjsonbの1値に入れ、jsonbは全体で
# 268,435,455バイトまでしか持てない
TRANSCRIPT_CHUNK_BYTES = 100_000_000
REJECT_CODES = (400, 413, 422)  # 中身が原因の拒否。送り直しても通らない
# 5xxは、この回数に達し、最初の失敗からこの秒数が過ぎたら退避する
REJECT_AFTER = 5
REJECT_AFTER_SEC = 24 * 3600
MAX_FAILURES = 5       # 1回の実行で失敗がこれだけ出たら今回は終える
MIN_SEND_RATE = 1_000_000   # 制限時間を決める、見込む最低の速さ(バイト/秒)
_KEY_MARK = re.compile(r"-----(BEGIN|END) [A-Z ]*PRIVATE KEY-----")


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None  # 追従しない → HTTPErrorになり送信失敗として扱われる


def _timeout(size: int) -> int:
    """1ファイルの送信の制限時間(秒)。大きいものは遅い回線でも送り切れる長さにする。"""
    return 60 + size // MIN_SEND_RATE


def _post_curl(url: str, token: str, cert: str, path: Path):
    """urllibで送れない環境向けのcurl代替送信。_postと同じ (応答コード, 本文) を返す。

    macOS 15+のローカルネットワーク権限は非AppleバイナリのLAN接続を
    EHOSTUNREACHで無言拒否する(brew Pythonが該当。GUIで許可しても
    Python更新で失効しうる)。Apple製 /usr/bin/curl は権限免除のため通る。
    セキュリティ特性はurllib経路と同等を維持する:
    - --cacert でピン止め証明書を強制(検証失敗はcurlが非0で失敗)
    - リダイレクトは-L無しのcurlは追従せず、http_code!=200として失敗扱い
    - トークンはargvに出さず(psで見える)、`-H @-` でstdinから渡す
    """
    curl = "/usr/bin/curl" if Path("/usr/bin/curl").exists() else "curl"
    try:
        limit = _timeout(path.stat().st_size)
        r = subprocess.run(
            [curl, "--silent",
             "--write-out", "\\n%{http_code}", "--max-time", str(limit),
             "--cacert", cert,
             "--header", "Content-Type: application/json",
             "--header", "@-",
             "--data-binary", f"@{path}", url],
            input=f"Authorization: Bearer {token}",
            capture_output=True, text=True, timeout=limit + 30)
        body, _, code = r.stdout.rpartition("\n")
        return (int(code), body) if r.returncode == 0 else (0, "")
    except Exception:
        return 0, ""


def _split_transcript(f: Path) -> list:
    """大きすぎるClaude Codeの会話を、行の区切りで分けてpendingに置き直す。

    送るファイルを順に返す(分ける必要が無ければ元のファイル)。
    ingestは1行ずつ独立に読み、(session_id, message_uuid) で重複を除くので、
    分けても読み取る内容は変わらない。event_idは元の値と順番から決める
    (途中で止まってやり直しても、同じ部分が二重に入らない)。
    """
    payload = json.loads(f.read_bytes())
    text = payload.pop("transcript", None)
    event_id = payload.get("event_id")
    if payload.get("agent", "claude-code") != "claude-code" \
            or not isinstance(text, str) or not event_id:
        return [f]
    cuts, size, in_key = [0], 0, False
    # splitlines() は U+2028 等でも切るので、JSONLの区切りの \n だけで分ける
    for m in re.finditer(r"[^\n]*\n|[^\n]+", text):
        n = len(m.group().encode("utf-8", "surrogatepass"))
        # NASは1ペイロードごとに秘密鍵を消すので、BEGINとENDの間では切らない
        # (ENDの無いBEGINだけの文もあるため、待つのは2倍の大きさまで)
        if size and size + n > TRANSCRIPT_CHUNK_BYTES * (2 if in_key else 1):
            cuts.append(m.start())
            size = 0
        size += n
        marks = _KEY_MARK.findall(m.group())
        if marks:
            in_key = marks[-1] == "BEGIN"
    if len(cuts) == 1:
        return [f]
    cuts.append(len(text))
    tmps = []
    try:
        for i, (a, b) in enumerate(zip(cuts, cuts[1:]), 1):
            tmps.append(f.with_name(f"{f.stem}-p{i:03d}.json.tmp"))
            tmps[-1].write_text(json.dumps(
                {**payload, "event_id": f"{event_id}-p{i:03d}", "transcript": text[a:b],
                 "part": i, "parts": len(cuts) - 1}, ensure_ascii=False), encoding="utf-8")
    except BaseException:
        for tmp in tmps:          # 一部だけを送らない。元のファイルは残る
            tmp.unlink(missing_ok=True)
        raise
    parts = [tmp.rename(tmp.with_suffix("")) for tmp in tmps]
    f.unlink()
    return parts


def _needs_split(f: Path) -> bool:
    """分けて送る大きさか。codex・opencode・agy は作るときに分けてあるので対象外。"""
    # 分けたあとの部分(-p001 等)も対象外
    try:
        return (not re.match(r"claude-|codex-|opencode-|agy-|.+-p\d{3}\.json$", f.name)
                and f.stat().st_size > TRANSCRIPT_CHUNK_BYTES)
    except OSError:
        return False


def _reject(f: Path, reason: str) -> None:
    """NASが受け付けないファイルを rejected/ へ移し、理由を残す。移せなければpendingに残る。"""
    dest = SPOOL / "rejected"
    try:
        dest.mkdir(parents=True, exist_ok=True)
        f.rename(dest / f.name)
        with open(SPOOL / "rejected.log", "a", encoding="utf-8") as log:
            log.write(f"{time.strftime('%F %T')} {f.name} {reason}\n")
    except OSError:
        pass


def _post(opener, url: str, token: str, data: bytes):
    """送って、HTTPの (応答コード, 本文) を返す。届かなければ (0, "")。"""
    req = urllib.request.Request(url, data=data, headers={
        "Content-Type": "application/json",
        "Authorization": f"Bearer {token}",
    })
    try:
        with opener.open(req, timeout=_timeout(len(data))) as resp:
            return resp.status, resp.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as exc:
        try:
            return exc.code, exc.read(2000).decode("utf-8", "replace")
        except Exception:
            return exc.code, ""
    except Exception:
        return 0, ""


def _saved(body: str) -> bool:
    """200の応答が、NASが実際に保存したものか(除外・重複は何も書かずに200を返す)。"""
    try:
        res = json.loads(body)
    except ValueError:
        return False
    return isinstance(res, dict) and "payload_id" in res


def _healthy(opener, url: str, cert: str) -> bool:
    """ingestの /health (DBに問い合わせて返す)が200か。"""
    health = re.sub(r"/ingest/?$", "/health", url)
    try:
        with opener.open(health, timeout=10) as resp:
            return resp.status == 200
    except urllib.error.HTTPError:
        return False
    except Exception:
        pass
    curl = "/usr/bin/curl" if Path("/usr/bin/curl").exists() else "curl"
    try:
        r = subprocess.run(
            [curl, "--silent", "--output", "/dev/null", "--write-out", "%{http_code}",
             "--max-time", "10", "--cacert", cert, health],
            capture_output=True, text=True, timeout=20)
        return r.returncode == 0 and r.stdout.strip() == "200"
    except Exception:
        return False


def _group(name: str):
    """行の順に届ける必要がある組(分けたClaude Codeの会話・agyの会話)の名前。"""
    m = (re.match(r"(agy-.+)-\d{9}-", name) or re.match(r"(.+)-p\d{3}\.json$", name)
         or re.match(r"(claude-.+)-\d{12}-\d{12}-[0-9a-f]{12}\.json$", name))
    return m.group(1) if m else None


def _load_failures(path: Path) -> dict:
    """名前 → [数えた失敗の回数, 数え始めた時刻, 最後に試した時刻]。"""
    try:
        return {str(k): [int(v[0]), float(v[1]), float(v[2])] for k, v in
                json.loads(path.read_text(encoding="utf-8")).items()}
    except Exception:
        return {}


def _save_failures(path: Path, state: dict) -> None:
    state = {k: v for k, v in state.items() if (SPOOL / "pending" / k).exists()}
    if not state:
        path.unlink(missing_ok=True)
        return
    tmp = path.with_name(path.name + ".tmp")
    try:
        tmp.write_text(json.dumps(state), encoding="utf-8")
        tmp.rename(path)
    except OSError:
        pass                      # 端末の容量不足等。記録できなくても送信は続ける


def _send_pending(opener, url: str, token: str, cert: str) -> bool:
    """pendingを送る。NASが保存できている(か、送り残しが無い)ならTrueを返す。

    失敗したことの無いものを先に名前の順で送り、失敗したものはそのあと、
    最後に試した時刻の古い順に送る(失敗し続けるファイルで後ろを止めない)。

    - 200: sentへ移す
    - REJECT_CODES: 中身が原因なので、rejectedへ移す。同じ会話の続きは待たせずに送る
    - 5xx・応答なし: /health が正常ならファイル側の問題とみて次へ進み、異常なら終える。
      5xxが続くものはREJECT_AFTER回かつREJECT_AFTER_SEC秒でrejectedへ移す。
      応答なしは回線が遅いだけのこともあるので、pendingに残す
    - ingestが未対応の種類: pendingに残し、同じ種類の残りはその回は飛ばす
    - それ以外(401・3xx等): どのファイルでも同じ結果になるので、次回に送り直す

    NAS側の不具合や容量不足で全部が断られることもあるので、rejectedへ移すのは、
    同じ回にNASがほかのファイルを保存できたときだけにする。
    """
    pending, sent = SPOOL / "pending", SPOOL / "sent"
    state_path = SPOOL / "send-failures.json"

    state = _load_failures(state_path)
    tried = {}                    # 失敗したファイルとその組 → 最後に試した時刻
    for name, (_, _, last) in state.items():
        key = _group(name) or name
        tried[key] = max(last, tried.get(key, 0))
    # 大きい会話は分けるのにメモリを使うので、まだ試していないものの中で最後にする
    files = sorted(((tried.get(_group(f.name) or f.name, 0), _needs_split(f), f.name, f)
                    for f in pending.glob("*.json")))
    use_curl = saved = False
    done = True
    refused = {}                  # 中身が原因の拒否 → 応答コード
    failed = {}                   # /healthが正常なのに5xx → 応答コード
    failures = 0
    left = False                  # 送れずに残したものがある
    held = set()
    unknown = set()               # ingestが未対応の種類(ファイル名の先頭: codex・agy等)

    def note(f):
        """試した時刻を残し、次回は後ろに回す。途中で止められても覚えておく。"""
        now = time.time()
        n, first, _ = state.get(f.name, (0, now, now))
        state[f.name] = [n, first, now]
        _save_failures(state_path, state)

    def each():
        nonlocal left
        for _, large, _, f in files:
            try:
                yield from _split_transcript(f) if large else [f]
            except (OSError, MemoryError):
                left = True       # 端末側の容量不足等。大きいまま送らず、次回に分け直す
            except ValueError:
                yield f           # JSONとして読めない。NASの判断に任せる

    for f in each():
        key = _group(f.name) or f.name
        if key in held or f.name.split("-")[0] in unknown:
            continue
        code = 0
        try:
            if not os.access(f, os.R_OK):
                raise PermissionError(f)
            if not use_curl:
                code, body = _post(opener, url, token, f.read_bytes())
        except MemoryError:
            pass                  # curlはファイルから直接送る
        except OSError:
            held.add(key)         # 読めないファイルで後ろを止めない
            left = True
            continue
        if code == 0:
            # urllibが失敗してもcurlなら通る環境がある(_post_curl docstring)
            code, body = _post_curl(url, token, cert, f)
            use_curl = use_curl or code != 0
        # ingestが古くてまだ知らない種類の記録は、更新されれば通るのでpendingに残す
        if code == 200:
            f.rename(sent / f.name)
            saved = saved or _saved(body)
        elif code == 400 and re.search(r"unknown (agent|kind)", body):
            unknown.add(f.name.split("-")[0])
            left = True
        elif code in REJECT_CODES:
            refused[f] = code
            if not saved:         # 全部が断られているかもしれないので、数を限る
                failures += 1
                note(f)
        elif code == 0 or 500 <= code < 600:
            failures += 1
            left = True
            held.add(key)
            note(f)
            if not _healthy(opener, url, cert):
                done = False
                break
            if code >= 500:
                failed[f] = code
        else:
            done = False
            break
        if failures >= MAX_FAILURES:
            left = True
            break

    if saved:
        for f, code in refused.items():
            _reject(f, f"HTTP {code}")
        for f, code in failed.items():
            n, first, last = state[f.name]
            first = first if n else last      # NASが止まっていた間は日数に入れない
            state[f.name] = [n + 1, first, last]
            if n + 1 >= REJECT_AFTER and last - first >= REJECT_AFTER_SEC:
                _reject(f, f"HTTP {code} x{n + 1}")
    _save_failures(state_path, state)
    return done and (saved or not (left or refused))


def _iso(ts):
    t = time.localtime(ts)
    s = time.strftime("%Y-%m-%dT%H:%M:%S%z", t)
    return s[:-2] + ":" + s[-2:]


def _git_remote(cwd):
    try:
        r = subprocess.run(["git", "-C", cwd, "remote", "get-url", "origin"],
                           capture_output=True, text=True, timeout=5)
        out = r.stdout.strip()
        return out if r.returncode == 0 and out else None
    except Exception:
        return None


def _drop_images(value):
    """画像などの base64 を空にし、元が分かるようにハッシュだけ残す。

    形で見分ける: {"type": "base64", "data": …} と、ツールの結果の控えにある
    {"base64": …, "type": "image/…" など}。同じ名前でも、ほかの形の値には触れない。
    """
    if isinstance(value, list):
        return [_drop_images(v) for v in value]
    if not isinstance(value, dict):
        return value
    key = None
    if value.get("type") == "base64":
        key = "data"
    elif "/" in str(value.get("type") or value.get("media_type") or "") or "filePath" in value:
        key = "base64"
    out = {}
    for k, v in value.items():
        if k == key and isinstance(v, str):
            out[k] = ""
            out[k + "_sha256"] = hashlib.sha256(v.encode("utf-8", "replace")).hexdigest()
        else:
            out[k] = _drop_images(v)
    return out


def _claude_line(raw: bytes, excluded) -> str:
    """会話ファイルの1行を、送る形にする。送らない行は空文字。

    - 発言の行だけを送る(ほかの種類の行は、cwd が無いまま本文を持つことがある)。
      Claude の作業中に人が打った発言は、attachment の queued_command として残る
    - 書き込み中に端末が止まると、行の途中や行の全部が NUL になることがあるので除く
    - JSON として読めない行は、NAS でも読めないので送らない
    - 会話の途中で除外フォルダへ移ることがあるので、除外は行ごとの cwd でも見る
    """
    text = raw.replace(b"\0", b"").decode("utf-8", "replace").strip()
    if not text:
        return ""
    try:
        obj = json.loads(text)
        if not isinstance(obj, dict) or excluded(obj.get("cwd")):
            return ""
        queued = (obj.get("type") == "attachment" and isinstance(obj.get("attachment"), dict)
                  and obj["attachment"].get("type") == "queued_command")
        if obj.get("type") not in ("user", "assistant") and not queued:
            return ""
        return json.dumps(_drop_images(obj), ensure_ascii=False) if '"base64"' in text else text
    except (ValueError, RecursionError):
        return ""


def _claude_chunks(f: Path, start: int, end=None, excluded=lambda cwd: False, live=False):
    """会話ファイルの start から end バイト目までの行を (開始, 終了, 本文) で返す。

    ファイルは数GBになりうるので、全部は読み込まない。
    NASは1ペイロードごとに秘密鍵を消すので、BEGINとENDの間では切らない
    (ENDの無いBEGINだけの文もあるため、待つのは2倍の大きさまで)。
    live(まだ書かれている会話)では、続きを待つために手前で止める:
    - 改行の無い最後の行
    - 末尾で閉じていない秘密鍵の、BEGIN の行から後ろ
    """
    with open(f, "rb") as h:
        h.seek(start)
        pos, lines, size = start, [], 0
        key = None                # 閉じていない BEGIN の行の (位置, lines の中の番号)
        for raw in h:
            if end is not None and pos + len(raw) > end:
                break             # 大きさを測ったあとに書かれた行
            line = _claude_line(raw, excluded)
            if not raw.endswith(b"\n") and (live or not line):
                break             # 書きかけの行。次回に送る
            n = len(line.encode("utf-8", "replace")) + 1
            if lines and size + n > CLAUDE_CHUNK_BYTES * (2 if key else 1):
                yield start, pos, "\n".join(lines)
                start, lines, size, key = pos, [], 0, None
            if line:
                marks = _KEY_MARK.findall(line)
                if marks:
                    key = (pos, len(lines)) if marks[-1] == "BEGIN" else None
                lines.append(line)
                size += n
            pos += len(raw)
        if key and live:
            pos, lines = key[0], lines[:key[1]]
        if pos > start:
            yield start, pos, "\n".join(lines)


def _tail_hash(f: Path, pos: int) -> str:
    """送ったところの直前の中身のハッシュ。会話ファイルが書き直されたことに気づくため。"""
    with open(f, "rb") as h:
        h.seek(max(0, pos - 4096))
        return hashlib.sha256(h.read(min(pos, 4096))).hexdigest()


def spool_claude():
    """開いたままの会話も含め、Claude Code の会話の増えた分を pending に置く。

    終了時の hook だけに頼ると、会話を開いたまま端末が止まったときに丸ごと抜ける。
    対象は、開始時の hook (spool_write.py --start) が claude-live/ に印を置いた会話だけ。
    印の無い会話(夜間バッチのものなど)と、NAS_MEMORY_DISABLE=1 で一度でも動かした会話
    (<ID>.off がある)は送らない。

    会話ファイルは追記だけなので、送ったところまでのバイト数を claude-sent.json に残す。
    別のファイルになった・縮んだ・送ったところの中身が違うときは、先頭から送り直す
    (重複は DB の UNIQUE(session_id, message_uuid) が除く)。
    """
    if exclude is None:
        return  # 除外判定なしで新規収集経路を動かさない(fail-closed)
    live = SPOOL / "claude-live"
    if not live.is_dir():
        return
    state_path = SPOOL / "claude-sent.json"
    try:
        state = json.loads(state_path.read_text(encoding="utf-8"))
        state = state if isinstance(state, dict) else {}
    except Exception:
        state = {}
    (SPOOL / "pending").mkdir(parents=True, exist_ok=True)

    def save():
        tmp = state_path.with_name(state_path.name + ".tmp")
        tmp.write_text(json.dumps(state, sort_keys=True), encoding="utf-8")
        tmp.rename(state_path)

    for mark in sorted(live.glob("*.json")):
        try:
            _spool_claude_session(mark, state, save)
        except Exception as exc:  # 1つの会話の失敗で、後ろの会話を止めない
            try:
                with open(SPOOL / "hook_errors.log", "a", encoding="utf-8") as log:
                    log.write(f"{time.strftime('%F %T')} spool_claude {mark.stem}: "
                              f"{type(exc).__name__}: {exc}\n")
            except OSError:
                pass


def _spool_claude_session(mark: Path, state: dict, save) -> None:
    """印1つ分の会話の、増えた分を pending に置く。"""
    sid = mark.stem
    info = json.loads(mark.read_text(encoding="utf-8"))
    f = Path(info["transcript_path"])
    cwd = info.get("project_dir")
    remote = info.get("git_remote_url") or (_git_remote(cwd) if cwd else None)
    # 大きさは、送らない印(.off)を見るより先に測り、そこまでしか読まない。
    # 測ったあとに収集を止めて再開された会話の、止めたあとの分を送らないため
    try:
        st = f.stat()
    except FileNotFoundError:
        # 始めただけの会話はまだファイルが無い。古い印だけを片付ける
        if time.time() - mark.stat().st_mtime > CLAUDE_MARK_KEEP:
            mark.unlink()
            if state.pop(sid, None) is not None:
                save()
        return
    if mark.with_suffix(".off").exists():
        return
    sent = state.get(sid) or {}
    start = int(sent.get("pos") or 0)
    if sent.get("path") != str(f) or st.st_size < start or sent.get("tail") != _tail_hash(f, start):
        start = 0
    if st.st_size == start:
        return

    excludes = exclude.load_entries(CONFIG_DIR / "sync-exclude.txt")
    device = socket.gethostname()

    def judge(d, url):
        return exclude.is_excluded(
            excludes, project_key=exclude.normalize_project_key(url, d, device), project_dir=d)

    if judge(cwd, remote):
        return
    seen = {None: False, cwd: False}

    def excluded(d):
        if d not in seen:
            seen[d] = judge(d, _git_remote(d) if Path(d).is_dir() else None)
        return seen[d]

    pending = SPOOL / "pending"
    is_live = time.time() - st.st_mtime < CLAUDE_WAIT
    for a, b, text in _claude_chunks(f, start, st.st_size, excluded, is_live):
        if text:
            # 決定的event_id: 途中で止まってやり直しても、同じ中身は二重に入らない。
            # 中身のハッシュは、書き直されたファイルの同じ範囲を再送と間違えないため
            digest = hashlib.sha256(text.encode("utf-8", "replace")).hexdigest()[:12]
            event_id = f"claude-{sid}-{a:012d}-{b:012d}-{digest}"
            tmp = pending / (event_id + ".json.tmp")
            body = json.dumps({
                "device": device,
                "kind": "transcript",
                "event_id": event_id,
                "session_id": sid,
                "project_dir": cwd,
                "git_remote_url": remote,
                "git_branch": info.get("git_branch"),
                "transcript": text,
                "captured_at": _iso(time.time()),
            }, ensure_ascii=False)
            with open(tmp, "w", encoding="utf-8", errors="replace") as h:
                h.write(body)
                h.flush()
                os.fsync(h.fileno())  # 位置だけ進んで中身が空、を残さない(端末が急に止まったとき)
            tmp.rename(pending / (event_id + ".json"))
        state[sid] = {"path": str(f), "pos": b, "tail": _tail_hash(f, b)}
        save()


def spool_codex():
    """Codex rolloutの走査(Codex追補§2.1)。

    ~/.codex/sessions/YYYY/MM/DD/rollout-*.jsonl のうち未送信/更新分を
    スプール形式に包んでpendingへ置く(送信は通常の送信ループに任せる)。

    増分送信: rolloutはappend-onlyなので、送信済み行数を codex-sent.jsonl に
    記録し、新しい完全行(改行で終わった行)だけを line_offset 付きで送る。
    常駐セッションの巨大rolloutを成長のたびに全量再送しないための仕組み。
    行番号は常にファイル先頭からの絶対番号で、ingest側のID規約
    (<ファイル名>:L<行番号>)と一致する。1ペイロードはCODEX_CHUNK_BYTESで分割。
    ファイルが縮んだ場合(ローテーション等)は行0から送り直し、
    重複はDB側UNIQUEが吸収する。
    """
    if exclude is None:
        return  # 除外判定なしで新規収集経路を動かさない(fail-closed)
    codex_home = Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex")
    sessions = codex_home / "sessions"
    if not sessions.is_dir():
        return  # Codex未使用端末
    state_path = SPOOL / "codex-sent.jsonl"
    state = {}
    if state_path.exists():
        for line in state_path.read_text(encoding="utf-8").splitlines():
            try:
                r = json.loads(line)
                # 旧形式(lines無し)は0扱い: 次に変化したとき一度だけ全量再送になる
                state[r["path"]] = (r["size"], r["mtime"], r.get("lines", 0))
            except Exception:
                pass

    excludes = exclude.load_entries(CONFIG_DIR / "sync-exclude.txt")
    device = socket.gethostname()
    pending = SPOOL / "pending"
    pending.mkdir(parents=True, exist_ok=True)
    now = time.time()
    changed = False
    for f in sorted(sessions.glob("*/*/*/rollout-*.jsonl")):
        try:
            st = f.stat()
        except OSError:
            continue
        if now - st.st_mtime < CODEX_MIN_AGE:
            continue  # 書きかけの可能性: 次回以降に回す
        sig = (st.st_size, int(st.st_mtime))
        prev = state.get(str(f))
        if prev and (prev[0], prev[1]) == sig:
            continue
        # 縮んだ(ローテーション/書き直し)場合は先頭から送り直す
        sent_lines = prev[2] if prev and st.st_size >= prev[0] else 0
        try:
            text = f.read_text(errors="replace")
        except Exception:
            continue
        all_lines = text.splitlines()
        # 末尾の改行未達の行は書きかけの可能性があるため次回に回す
        full_lines = all_lines if text.endswith("\n") else all_lines[:-1]

        # rollout冒頭のsession_meta(通常1行目)からcwd・セッションID・originatorを読む。
        # cwdは除外判定(§8.3)、IDとoriginatorは増分チャンク(meta行を含まない)の帰属に使う
        cwd = meta_id = originator = None
        for line in full_lines[:200]:
            try:
                obj = json.loads(line)
            except Exception:
                continue
            if obj.get("type") == "session_meta" and not meta_id:
                p = obj.get("payload") or {}
                meta_id = p.get("id") or p.get("session_id")
                originator = p.get("originator")
            if obj.get("type") in ("session_meta", "turn_context") and not cwd:
                cwd = (obj.get("payload") or {}).get("cwd")
            if cwd and meta_id:
                break
        remote = _git_remote(cwd) if cwd and Path(cwd).is_dir() else None
        if not exclude.is_excluded(
                excludes,
                project_key=exclude.normalize_project_key(remote, cwd, device),
                project_dir=cwd):
            # チャンクはturn_context/session_meta行を含まないことがあるため、
            # 「チャンク開始時点の最新model/cwd」を同梱してparserに引き継ぐ。
            # json.loadsは該当typeの行だけに限定する(巨大ファイルの全行parse回避)
            ctx_model = None
            ctx_cwd = cwd

            def _track_context(lines_range):
                nonlocal ctx_model, ctx_cwd
                for ln in lines_range:
                    if '"turn_context"' not in ln and '"session_meta"' not in ln:
                        continue
                    try:
                        o = json.loads(ln)
                    except Exception:
                        continue
                    p = o.get("payload") or {}
                    if o.get("type") == "turn_context":
                        ctx_model = p.get("model") or ctx_model
                        ctx_cwd = p.get("cwd") or ctx_cwd
                    elif o.get("type") == "session_meta":
                        ctx_cwd = p.get("cwd") or ctx_cwd

            _track_context(full_lines[:sent_lines])  # 送信済み範囲の文脈を復元
            start = sent_lines
            while start < len(full_lines):
                i = start
                acc = 0
                while i < len(full_lines):
                    # UTF-8バイト数で追加前に判定(超過は1行単独送信の場合のみ)
                    b = len(full_lines[i].encode("utf-8")) + 1
                    if i > start and acc + b > CODEX_CHUNK_BYTES:
                        break
                    acc += b
                    i += 1
                # 決定的event_id: 同じ(ファイル, 開始行, サイズ, mtime)は
                # 再実行しても二重投入されない
                event_id = "codex-" + hashlib.sha1(
                    f"{device}:{f}:{start}:{sig[0]}:{sig[1]}".encode()).hexdigest()
                payload = json.dumps({
                    "device": device,
                    "kind": "transcript",
                    "agent": "codex",
                    "event_id": event_id,
                    "session_id": f.stem,   # ingest側パーサがsession_metaのidを優先する
                    "codex_session_id": meta_id,  # チャンクにmeta行が無いときの帰属先
                    "originator": originator,  # どの入口か(codex-tui / codex_exec / Codex Desktop / Claude Code)
                    "line_offset": start,   # このチャンクの先頭行番号(0始まり)
                    "context_model": ctx_model,  # チャンク開始時点の最新turn_context
                    "context_cwd": ctx_cwd,
                    "project_dir": cwd,
                    "git_remote_url": remote,
                    "git_branch": None,
                    "transcript": "\n".join(full_lines[start:i]),
                    "client_version": None,
                    "captured_at": _iso(now),
                }, ensure_ascii=False)
                tmp = pending / (event_id + ".json.tmp")
                tmp.write_text(payload, encoding="utf-8")
                tmp.rename(pending / (event_id + ".json"))
                _track_context(full_lines[start:i])  # 次チャンク用に文脈を進める
                start = i
        # 除外分も走査済みとして記録(毎回読み直さない)
        state[str(f)] = (sig[0], sig[1], len(full_lines))
        changed = True

    if changed:
        tmp = state_path.with_name(state_path.name + ".tmp")
        tmp.write_text("\n".join(
            json.dumps({"path": p, "size": s, "mtime": m, "lines": n}, ensure_ascii=False)
            for p, (s, m, n) in sorted(state.items())) + "\n", encoding="utf-8")
        tmp.rename(state_path)


def _opencode_db() -> Path:
    """opencode のセッションDB。XDG_DATA_HOME を尊重する。"""
    env = os.environ.get("OPENCODE_DB")
    if env:
        return Path(env)
    base = os.environ.get("XDG_DATA_HOME")
    root = Path(base) if base else Path.home() / ".local" / "share"
    return root / "opencode" / "opencode.db"


def _opencode_parts(con, session_id, message_ids):
    """今回送る message の part だけを取る(セッション全体を読み込まない)。"""
    parts = {}
    ids = list(message_ids)
    for i in range(0, len(ids), 500):   # SQLiteのバインド変数上限に収める
        batch = ids[i:i + 500]
        holes = ",".join("?" * len(batch))
        for p in con.execute(
                f"SELECT message_id, data FROM part WHERE session_id = ? "
                f"AND message_id IN ({holes}) ORDER BY time_created, id",
                [session_id, *batch]):
            parts.setdefault(p["message_id"], []).append(p["data"])
    return parts


def spool_opencode():
    """opencode セッションの走査。

    opencode は JSONL ではなく SQLite(~/.local/share/opencode/opencode.db)に
    session / message / part の3表で持つ。message 1件 = turns 1行になるよう
    part を束ねて JSONL 1行へ組み直し、Codex 経路と同じスプール形式で送る。

    増分送信: セッションごとに「送信済みの最大 message.time_created」を
    opencode-sent.jsonl に記録し、それより新しい message だけを送る
    (message は追記のみで書き換わらない)。書きかけの応答を取り込まないよう、
    最終更新が OPENCODE_MIN_AGE 秒以内の message は次回に回し、透かしも
    その手前で止める(飛び越すと保留した message が永久に送られない)。
    message.id は DB 全体で一意なので message_uuid にそのまま使える。
    初回走査の大きなセッションは OPENCODE_CHUNK_BYTES で分割する。
    """
    if exclude is None:
        return  # 除外判定なしで新規収集経路を動かさない(fail-closed)
    db = _opencode_db()
    if not db.is_file():
        return  # opencode未使用端末
    state_path = SPOOL / "opencode-sent.jsonl"
    state = {}
    if state_path.exists():
        for line in state_path.read_text(encoding="utf-8").splitlines():
            try:
                r = json.loads(line)
                state[r["session"]] = int(r["watermark"])
            except Exception:
                pass

    # パスに ? や # を含んでもURIとして壊れないようエスケープする
    uri = "file:" + urllib.parse.quote(str(db)) + "?mode=ro"
    con = sqlite3.connect(uri, uri=True, timeout=5)
    con.row_factory = sqlite3.Row
    try:
        sessions = list(con.execute(
            "SELECT id, directory, title, agent, model, time_updated FROM session"))
        excludes = exclude.load_entries(CONFIG_DIR / "sync-exclude.txt")
        device = socket.gethostname()
        pending = SPOOL / "pending"
        pending.mkdir(parents=True, exist_ok=True)
        now = time.time()
        cutoff_ms = int((now - OPENCODE_MIN_AGE) * 1000)
        changed = False
        for s in sessions:
            sid = s["id"]
            wm = state.get(sid, 0)
            # 書きかけ判定は message と part の両方の最終更新を見る。長いターンの間、
            # opencode は part だけを更新して message 行を据え置くことがあり、
            # message.time_updated だけで見ると「本文がまだ書かれていない応答」を
            # 空のまま送って透かしだけ進めてしまう(実測: 1時間半のターンを取りこぼした)。
            # time_updated が NULL の行は time_created で代用する(恒久除外を作らない)
            rows = list(con.execute(
                "SELECT m.id, m.time_created, m.data, "
                "max(coalesce(m.time_updated, m.time_created), "
                "    coalesce((SELECT max(p.time_updated) FROM part p "
                "              WHERE p.message_id = m.id), 0)) AS last_activity "
                "FROM message m WHERE m.session_id = ? AND m.time_created > ? "
                "ORDER BY m.time_created, m.id", (sid, wm)))
            # 書きかけの最古の作成時刻。透かしはここを越えない(越えると保留分が永久に残る)
            pending_ms = min((r["time_created"] for r in rows
                              if r["last_activity"] > cutoff_ms), default=None)
            msgs = [r for r in rows if r["last_activity"] <= cutoff_ms
                    and (pending_ms is None or r["time_created"] < pending_ms)]
            if not msgs:
                continue
            cwd = s["directory"] or None
            remote = _git_remote(cwd) if cwd and Path(cwd).is_dir() else None
            if not exclude.is_excluded(
                    excludes,
                    project_key=exclude.normalize_project_key(remote, cwd, device),
                    project_dir=cwd):
                parts_by_msg = _opencode_parts(con, sid, [m["id"] for m in msgs])
                lines = []          # (message.time_created, JSON1行)
                for m in msgs:
                    try:
                        data = json.loads(m["data"])
                    except Exception:
                        continue
                    parts = []
                    for raw in parts_by_msg.get(m["id"], []):
                        try:
                            parts.append(json.loads(raw))
                        except Exception:
                            pass
                    lines.append((int(m["time_created"]), json.dumps({
                        "id": m["id"],
                        "time_created": m["time_created"],
                        "message": data,
                        "parts": parts,
                    }, ensure_ascii=False)))
                # 大きなセッション(初回走査・長期滞留)は1ペイロードに詰め込まない
                start = 0
                chunk_from = wm
                while start < len(lines):
                    i, acc = start, 0
                    while i < len(lines):
                        b = len(lines[i][1].encode("utf-8")) + 1
                        if i > start and acc + b > OPENCODE_CHUNK_BYTES:
                            break
                        acc += b
                        i += 1
                    chunk_to = lines[i - 1][0]
                    # 決定的event_id: 同じ(セッション, 送信範囲)は再実行しても二重投入されない
                    event_id = "opencode-" + hashlib.sha1(
                        f"{device}:{sid}:{chunk_from}:{chunk_to}".encode()).hexdigest()
                    payload = json.dumps({
                        "device": device,
                        "kind": "transcript",
                        "agent": "opencode",
                        "event_id": event_id,
                        "session_id": sid,
                        "originator": s["agent"],   # opencodeのエージェント種別(build/plan等)
                        "context_model": s["model"],  # {"id","providerID",...} のJSON文字列
                        "project_dir": cwd,
                        "git_remote_url": remote,
                        "git_branch": None,
                        "transcript": "\n".join(x[1] for x in lines[start:i]),
                        "client_version": None,
                        "captured_at": _iso(now),
                    }, ensure_ascii=False)
                    tmp = pending / (event_id + ".json.tmp")
                    tmp.write_text(payload, encoding="utf-8")
                    tmp.rename(pending / (event_id + ".json"))
                    chunk_from = chunk_to
                    start = i
            # 除外分も走査済みとして記録(毎回読み直さない)
            state[sid] = max(int(m["time_created"]) for m in msgs)
            changed = True
    finally:
        con.close()

    if changed:
        tmp = state_path.with_name(state_path.name + ".tmp")
        tmp.write_text("\n".join(
            json.dumps({"session": k, "watermark": v}, ensure_ascii=False)
            for k, v in sorted(state.items())) + "\n", encoding="utf-8")
        tmp.rename(state_path)


def _varint(buf: bytes, pos: int):
    """protobuf の varint を読む。(値, 次の位置) を返す。"""
    value = shift = 0
    while True:
        b = buf[pos]
        pos += 1
        value |= (b & 0x7F) << shift
        if not b & 0x80:
            return value, pos
        shift += 7
        if shift > 63:
            raise ValueError("varint too long")


# 会話DBの外側のフィールド25(起動のしかた)。Codex の originator(codex-tui / codex_exec)に当たる
_AGY_LAUNCH = {1: "interactive", 2: "print"}
# % の後ろが16進の2桁でない(unquote はそのまま残す)
_AGY_BAD_PERCENT = re.compile(rb"%(?![0-9A-Fa-f]{2})")


def _agy_workspaces(db: Path):
    """agy の会話DB(conversations/<id>.db)に登録された作業フォルダを全部読む。

    trajectory_metadata_blob(protobuf)の先頭に「外側のフィールド1 → 内側のフィールド1 →
    file:/// の文字列」が作業フォルダの数だけ並ぶ(--add-dir で足すと名前順に並び、
    どれが起動したフォルダかの印は無い)。外側のフィールド25は起動のしかたで、
    1 = 対話、2 = -p (ほかのエージェントからの呼び出しを含む)。
    (重複を除いた一覧, 確定したか, 起動のしかた) を返す。起動のしかたは
    "interactive" / "print"、印が無いか知らない値なら None。
    DB が無い・行が無い・ロック中・壊れて見えるときは、後で読めるかもしれないので
    (None, False, None)。会話記録を読む前に呼ぶので、次の回に試しても DB を開くだけで済む。
    file:/// 以外の作業フォルダがある・読めない形のときは ([], True, None)(何度読んでも同じ)。
    フォルダは . や .. を畳んだ書き方にする(除外の照合は文字列の前方一致のため)。
    """
    if not db.is_file():
        return None, False, None
    try:
        uri = "file:" + urllib.parse.quote(str(db)) + "?mode=ro"
        # ロック待ちは短くする(この走査が終わるまで他の pending も送られない)
        con = sqlite3.connect(uri, uri=True, timeout=1)
        try:
            row = con.execute("SELECT data FROM trajectory_metadata_blob").fetchone()
        finally:
            con.close()
    except sqlite3.Error:
        return None, False, None   # ロック中・書き込み途中・壊れて見える: 次の回に試す
    if not row or not row[0]:
        return None, False, None   # まだ書かれていない: 次の回に試す
    blob = row[0]
    if not isinstance(blob, bytes):
        return [], True, None
    paths = []
    launch = None
    pos = 0
    try:
        # 外側を全部 protobuf として読む(作業フォルダの間に別のフィールドが入っても拾う)
        while pos < len(blob):
            tag, pos = _varint(blob, pos)
            field, wire = tag >> 3, tag & 7
            if field == 1 and wire != 2:
                return [], True, None   # 作業フォルダの位置に別の形の値: 全部は読めない
            if wire == 0:
                value, pos = _varint(blob, pos)
                if field == 25:
                    launch = _AGY_LAUNCH.get(value)
            elif wire == 1:
                pos += 8
            elif wire == 5:
                pos += 4
            elif wire == 2:
                size, pos = _varint(blob, pos)
                end = pos + size
                if end > len(blob):
                    return [], True, None
                if field == 1:
                    uri = _agy_field1_string(blob[pos:end])
                    if uri is None or not uri.startswith(b"file:///") \
                            or _AGY_BAD_PERCENT.search(uri):
                        return [], True, None   # %ZZ のような書き方は URI として成り立たない
                    path = urllib.parse.unquote(uri[len(b"file://"):].decode("utf-8"),
                                                errors="strict")
                    if "\x00" in path:
                        return [], True, None   # %00: フォルダの名前として成り立たない
                    path = os.path.normpath(path)
                    if path.startswith("//"):
                        path = "/" + path.lstrip("/")   # normpath は先頭の // を残す
                    if path not in paths:
                        paths.append(path)
                pos = end
            else:
                return [], True, None
            if pos > len(blob):
                return [], True, None
    except (IndexError, ValueError, UnicodeDecodeError):
        return [], True, None
    return paths, True, launch


def _agy_field1_string(msg: bytes):
    """protobuf のメッセージから、フィールド1の文字列を取り出す。

    メッセージの終わりまで読み、途中で切れたフィールドやフィールド1に文字列でない値が
    あれば None(フィールド1が無くても None)。
    """
    found = None
    pos = 0
    while pos < len(msg):
        tag, pos = _varint(msg, pos)
        field, wire = tag >> 3, tag & 7
        if field == 1 and wire != 2:
            return None   # 文字列の位置に別の形の値
        if wire == 0:
            _, pos = _varint(msg, pos)
        elif wire == 1:
            pos += 8
        elif wire == 5:
            pos += 4
        elif wire == 2:
            size, pos = _varint(msg, pos)
            if pos + size > len(msg):
                return None
            if field == 1 and found is None:
                found = msg[pos:pos + size]
            pos += size
        else:
            return None
        if pos > len(msg):
            return None
    return found


def _agy_resolve_workspace(db: Path):
    """会話のプロジェクトにするフォルダを (フォルダ, 確定したか, 起動のしかた) で返す。

    作業フォルダ(会話DB。作ったときに決まり、再開しても、会話の中で cd しても
    変わらない)が1つならそれ。Claude Code の cwd、Codex の開始時の cwd に当たる。
    --add-dir で登録済みのフォルダに別のフォルダを足した会話は、どれが起動した
    フォルダか分からず除外判定ができないので送らない (None, True, …)。
    次の回に決まるかもしれないときは (None, False, None)。
    """
    paths, settled, launch = _agy_workspaces(db)
    if not settled:
        return None, False, None
    return (paths[0] if len(paths) == 1 else None), True, launch


def spool_agy():
    """agy (Antigravity CLI) の会話の走査。

    会話ごとに ~/.gemini/antigravity-cli/brain/<会話ID>/.system_generated/logs/
    transcript_full.jsonl があり、1行 = 1 step (step_index は 0 からの行番号と一致)。
    Codex と同じく、送信済み行数を agy-sent.jsonl に記録し、mtime が5分以上前の
    ファイルの新しい完全行だけを line_offset 付きで送る。既存の行は書き換わらない
    (裏で動かしたコマンドの step は RUNNING のまま残り、結果は後の SYSTEM_MESSAGE の
    step として追記される)ので、status では待たない。プロジェクトと除外は会話DBの作業フォルダ
    (Claude Code の cwd に当たる)で決め、それが1つに決まらない会話は送らない(fail-closed)。
    """
    if exclude is None:
        return  # 除外判定なしで新規収集経路を動かさない(fail-closed)
    root = Path.home() / ".gemini" / "antigravity-cli"
    brain = root / "brain"
    if not brain.is_dir():
        return  # agy未使用端末
    state_path = SPOOL / "agy-sent.jsonl"
    state = {}
    if state_path.exists():
        for line in state_path.read_text(encoding="utf-8").splitlines():
            try:
                r = json.loads(line)
                state[r["path"]] = (r["size"], r["mtime"], r["lines"])
            except Exception:
                pass

    excludes = exclude.load_entries(CONFIG_DIR / "sync-exclude.txt")
    device = socket.gethostname()
    pending = SPOOL / "pending"
    pending.mkdir(parents=True, exist_ok=True)
    now = time.time()
    changed = False

    for f in sorted(brain.glob("*/.system_generated/logs/transcript_full.jsonl")):
        conv_id = f.parents[2].name
        try:
            st = f.stat()
        except OSError:
            continue
        if now - st.st_mtime < AGY_MIN_AGE:
            continue  # 会話の途中の可能性: 次回以降に回す
        sig = (st.st_size, int(st.st_mtime))
        prev = state.get(str(f))
        if prev and (prev[0], prev[1]) == sig:
            continue
        sent_lines = prev[2] if prev and st.st_size >= prev[0] else 0
        # 会話記録を読む前にフォルダを決める(決まらない会話を毎回全部読まない)
        cwd, settled, launch = _agy_resolve_workspace(
            root / "conversations" / f"{conv_id}.db")
        if not cwd:
            # フォルダが決まらないと除外判定ができない: 送らない。決まらないと
            # 確定したときだけ、送信済み行数は据え置いたまま大きさと時刻を記録し、
            # ファイルが変わるまで読み直さない。一時的な失敗なら記録せず次の回に試す
            if settled:
                state[str(f)] = (sig[0], sig[1], sent_lines)
                changed = True
            continue
        try:
            text = f.read_text(encoding="utf-8", errors="replace")
            st2 = f.stat()
        except Exception:
            continue
        if (st2.st_size, st2.st_mtime_ns) != (st.st_size, st.st_mtime_ns):
            continue  # 読んでいる間に書き足された: 次の回に回す
        # 改行だけで分ける(splitlines は本文中の U+2028 でも切る)。最後の要素は
        # 改行で終わっていれば空。終わっていない行は、5分以上止まったファイルで
        # JSON として読めるなら書き終わった行として送る(落とすと二度と送られない)
        parts = text.split("\n")
        full_lines = parts[:-1]
        if parts[-1].strip():
            try:
                json.loads(parts[-1])
                full_lines.append(parts[-1])
            except (ValueError, RecursionError):   # 入れ子が深すぎる行も読めない行とみる
                pass  # 書きかけ: 送らない。サイズが変われば次回読み直す
        remote = _git_remote(cwd) if cwd and Path(cwd).is_dir() else None
        if not exclude.is_excluded(
                excludes,
                project_key=exclude.normalize_project_key(remote, cwd, device),
                project_dir=cwd):
            # チャンクに PLANNER_RESPONSE が無いときのため、送信済み範囲の最新モデルを同梱する
            ctx_model = None

            def _track_model(lines_range):
                nonlocal ctx_model
                for ln in lines_range:
                    if '"model"' not in ln:
                        continue
                    try:
                        m = json.loads(ln).get("model")
                    except Exception:
                        continue
                    # parser と同じく、NUL を含まず UTF-8 で書ける文字列だけ引き継ぐ
                    # (NUL は jsonb に入らず、書けない値は後のチャンクの書き込みを止める)
                    if isinstance(m, str) and m and "\x00" not in m:
                        try:
                            m.encode("utf-8")   # 単独のサロゲートは書けない
                        except UnicodeEncodeError:
                            continue
                        ctx_model = m

            _track_model(full_lines[:sent_lines])
            start = sent_lines
            while start < len(full_lines):
                i, acc = start, 0
                while i < len(full_lines):
                    b = len(full_lines[i].encode("utf-8")) + 1
                    if i > start and acc + b > AGY_CHUNK_BYTES:
                        break
                    acc += b
                    i += 1
                event_id = "agy-" + hashlib.sha1(
                    f"{device}:{f}:{start}:{sig[0]}:{sig[1]}".encode()).hexdigest()
                payload = json.dumps({
                    "device": device,
                    "kind": "transcript",
                    "agent": "agy",
                    "event_id": event_id,
                    "session_id": conv_id,
                    "line_offset": start,
                    "context_model": ctx_model,
                    "project_dir": cwd,
                    "git_remote_url": remote,
                    "git_branch": None,
                    "transcript": "\n".join(full_lines[start:i]),
                    "client_version": None,
                    "captured_at": _iso(now),
                    # 起動のしかた(interactive / print)。-p は他のエージェントからの呼び出しを含む
                    "originator": launch,
                }, ensure_ascii=False)
                # 送信ループはファイル名の順に送るので、同じ会話のチャンクが
                # 行の順に届くよう、名前に会話IDと開始行を入れる(event_id は変えない)
                name = f"agy-{conv_id}-{start:09d}-{event_id}"
                tmp = pending / (name + ".json.tmp")
                tmp.write_text(payload, encoding="utf-8")
                tmp.rename(pending / (name + ".json"))
                _track_model(full_lines[start:i])
                start = i
        # 除外分も走査済みとして記録(毎回読み直さない)
        state[str(f)] = (sig[0], sig[1], len(full_lines))
        changed = True

    if changed:
        tmp = state_path.with_name(state_path.name + ".tmp")
        tmp.write_text("\n".join(
            json.dumps({"path": p, "size": s, "mtime": m, "lines": n}, ensure_ascii=False)
            for p, (s, m, n) in sorted(state.items())) + "\n", encoding="utf-8")
        tmp.rename(state_path)


def _muse_inside(root: Path, p: Path) -> bool:
    """p の実体が root の中にあるか。途中のどこかがリンクで外を指していれば False。

    受け渡しのフォルダには Muse の鍵で書けるので、リンクを置かれても、その先を
    読まない・消さない・書かないようにする。
    """
    try:
        p.resolve().relative_to(root.resolve())
    except (OSError, ValueError):
        return False
    return True


def _muse_read(f: Path, st) -> bytes:
    """確かめたときと同じファイルを、リンクをたどらずに開いて読む。違えば OSError。

    確かめてから開くまでの間に、同じ名前をリンクや別のファイルに差し替えられても読まない。
    """
    # O_NONBLOCK: 名前付きパイプに差し替えられても、開くところで待ち続けない
    fd = os.open(f, os.O_RDONLY | os.O_NONBLOCK | getattr(os, "O_NOFOLLOW", 0))
    with os.fdopen(fd, "rb") as fh:
        cur = os.fstat(fh.fileno())
        if (cur.st_ino, cur.st_dev) != (st.st_ino, st.st_dev) or not stat.S_ISREG(cur.st_mode):
            raise OSError("file changed")
        data = fh.read(MUSE_MAX_BYTES + 1)
    if len(data) > MUSE_MAX_BYTES:
        raise OSError("file grew")    # 確かめた後に伸びた。次の回に大きさから見直す
    return data


def _muse_return(claim: Path, back, conv) -> None:
    """名前を付け替えて預かった会話を、受け取りフォルダへ戻す(消さずに次の回で読む)。

    元の名前(back)に新しい物が届いていれば、預かった物のほうを捨てる(新しいほうを読む)。
    元の名前へ戻せないときは、受け取りフォルダの直下に別の名前で置く
    (conv が None のときは置かず、預かったまま残す)。
    リンクなど、通常のファイルでない物は戻さずに消す(読まない物。os.link は環境によって
    リンクの先の実体に別名を付けるので、戻すと次の回に通常のファイルとして読まれる)。
    """
    try:
        if not stat.S_ISREG(os.lstat(claim).st_mode):
            os.unlink(claim)
            return
        if back is not None:
            try:
                os.link(claim, back)        # 上書きしない
                os.unlink(claim)
                return
            except FileExistsError:
                os.unlink(claim)
                return
            except OSError:
                pass
        if conv is not None:
            os.rename(claim, conv / f"returned-{os.lstat(claim).st_ino}.md")
    except OSError:
        pass


def _muse_md_files(base: Path) -> list:
    """base 以下の .md を名前の順に返す。リンクになったフォルダはたどらない。"""
    found = []
    for cur, dirs, files in os.walk(base, followlinks=False):
        dirs.sort()
        found.extend(Path(cur) / n for n in files if n.endswith(".md"))
    return sorted(found)


def _muse_stage_index(root: Path) -> None:
    """general の索引を Muse が持っていく場所(root/out)へ写す。中身が同じなら書かない。"""
    src = CONFIG_DIR / "memory" / "general" / "index.md"
    if not src.is_file():
        return
    out = root / "out"
    if out.is_symlink():
        return
    data = src.read_bytes()
    dst = out / "index.md"
    try:
        # 大きさが同じ通常のファイルのときだけ、リンクをたどらずに開いて比べる
        st = os.stat(dst, follow_symlinks=False)
        if (stat.S_ISREG(st.st_mode) and st.st_size == len(data)
                and _muse_read(dst, st) == data):
            return
    except OSError:
        pass
    out.mkdir(parents=True, exist_ok=True)
    if not _muse_inside(root, out):
        return
    tmp = out / ".index.md.tmp"
    try:
        tmp.unlink()
    except FileNotFoundError:
        pass
    # 新しく作れたときだけ書く(同じ名前のリンクを置かれても、その先には書かない)
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0), 0o644)
    with os.fdopen(fd, "wb") as fh:
        fh.write(data)
    tmp.rename(dst)


def spool_muse():
    """Muse から届いたファイルの走査。

    Muse は外からつなげないクラウドの VM で動くので、会話と記憶は Muse 側の同期の処理が
    この端末の ~/.claude-spool/muse/in/ へ置き、~/.claude-spool/muse/out/ から持っていく
    (terminal/muse/muse_sync.sh)。Muse の鍵を rrsync で ~/.claude-spool/muse だけに
    絞れるよう、受け渡しはこの1つのフォルダの中で済ませる。
      in/conversations/**/*.md  裏の処理に渡された会話の抜粋(conversation.md)
      in/memory/**/*.md         Muse の記憶(MEMORY.md と memory/ 以下)
      out/index.md              配る索引(general)。この関数が毎回写す
    - 会話: 中身の sha256 を muse-sent.jsonl に記録し、同じ中身は二度送らない。
      Muse 側に抜粋が残っている間は毎回同じファイルが届くので、名前ではなく中身で見分ける。
      スプールに包んだファイルは受け取りフォルダから消す
    - 記憶: (相対パス, 大きさ, mtime) が前回と違うファイルだけを auto_memory として送る。
      ファイルは残す(Muse 側の rsync が差分だけを送れるように)
    - device は 'muse'、project_dir は Muse の作業場所。project_key は home-muse になり、
      止めるには sync-exclude.txt に home-muse と書く(索引を out/ に写すのも止まる)
    """
    if exclude is None:
        return  # 除外判定なしで新規収集経路を動かさない(fail-closed)
    root = SPOOL / "muse"
    if not root.is_dir():
        return  # Muse を中継しない端末
    inbox = root / "in"
    device = "muse"
    excludes = exclude.load_entries(CONFIG_DIR / "sync-exclude.txt")
    if exclude.is_excluded(
            excludes,
            project_key=exclude.normalize_project_key(None, MUSE_HOME, device),
            project_dir=MUSE_HOME):
        return  # 除外したら、集めるのも配るのも止める(置いてある索引は消さない)
    try:
        _muse_stage_index(root)
    except Exception:
        pass    # 配る側の失敗で、集める側を止めない
    if not inbox.is_dir() or not _muse_inside(root, inbox):
        return
    state_path = SPOOL / "muse-sent.jsonl"
    seen = set()     # 送った会話の sha256
    mem = {}         # 記憶: 相対パス -> (大きさ, mtime)
    if state_path.exists():
        for line in state_path.read_text(encoding="utf-8").splitlines():
            try:
                r = json.loads(line)
                if "sha256" in r:
                    seen.add(r["sha256"])
                else:
                    mem[r["path"]] = (r["size"], r["mtime"])
            except Exception:
                pass
    pending = SPOOL / "pending"
    pending.mkdir(parents=True, exist_ok=True)
    now = time.time()
    changed = False

    def put(obj, event_id):
        tmp = pending / (event_id + ".json.tmp")
        tmp.write_text(json.dumps(obj, ensure_ascii=False), encoding="utf-8")
        tmp.rename(pending / (event_id + ".json"))

    def ready(f):
        """送ってよいファイルなら stat、まだ・対象外なら None。"""
        # rsync の書きかけ(.名前.XXXXXX)と、リンク、実体が受け取りフォルダの外にあるものは読まない
        if f.is_symlink() or not f.is_file() or not _muse_inside(inbox, f):
            return None
        if any(part.startswith(".") for part in f.relative_to(inbox).parts):
            return None
        try:
            str(f).encode("utf-8")      # UTF-8 に直せない名前は、記録にも送信にも書けない
        except UnicodeError:
            return None
        try:
            st = os.stat(f, follow_symlinks=False)
        except OSError:
            return None
        # 中身(mtime)か名前・属性(ctime)が変わってから間もないものは、次の回に回す
        if now - st.st_mtime < MUSE_MIN_AGE or now - st.st_ctime < MUSE_MIN_AGE:
            return None
        return st if st.st_size > 0 else None

    conv = inbox / "conversations"
    claim = SPOOL / "muse-claim.md"
    # 預かった物を戻す先。リンクに差し替えられていたら、その先には書かない
    conv_back = conv if not conv.is_symlink() and _muse_inside(inbox, conv) else None
    if conv.is_dir() and os.path.lexists(claim):
        _muse_return(claim, None, conv_back)    # 前の回が途中で止まって残った物。読み直す
    for f in _muse_md_files(conv) if conv.is_dir() else []:
        st = ready(f)
        if st is None:
            continue
        if st.st_size > MUSE_MAX_BYTES:
            # 送れない大きさ。黙って残さず、rejected/ へ移して理由を残す
            # (Muse 側に抜粋が残っている間は、次の同期でまた届いて同じ名前に上書きされる)
            name = "muse-" + f.relative_to(inbox).as_posix().replace("/", "_")
            try:
                (SPOOL / "rejected").mkdir(parents=True, exist_ok=True)
                # 確かめた後に差し替わっていたら動かさない(受け取りフォルダの外の物を移さない)
                again = os.stat(f, follow_symlinks=False)
                if (not _muse_inside(inbox, f)
                        or (again.st_ino, again.st_dev) != (st.st_ino, st.st_dev)):
                    continue
                f.rename(SPOOL / "rejected" / name)
                with open(SPOOL / "rejected.log", "a", encoding="utf-8") as log:
                    log.write(f"{time.strftime('%F %T')} {name} "
                              f"too large ({st.st_size} bytes)\n")
            except OSError:
                pass
            continue
        try:
            data = _muse_read(f, st)
        except OSError:
            continue
        digest = hashlib.sha256(data).hexdigest()
        if digest not in seen:
            # NUL は ingest の生データの保存(jsonb)に入らないので除く
            text = data.decode("utf-8", "replace").replace("\x00", "")
            # 1つ目の会話の ID だけを探す(後の会話の ID を1つ目に付けない)
            heads = [h.start() for h in re.finditer(r"^# ", text, re.M)]
            if heads and re.search(r"^## \[source:", text[:heads[0]], re.M):
                first = text[:heads[0]]     # 最初の見出しの前に発言がある。そこが1つ目の会話
            else:
                first = text[:heads[1]] if len(heads) > 1 else text
            m = re.search(r"^Chat ID:[ \t]*(\S+)[ \t]*$", first, re.M)
            event_id = "muse-" + digest[:40]
            put({
                "device": device,
                "kind": "transcript",
                "agent": "muse",
                "event_id": event_id,
                # 1ファイルに複数の会話が入るときは、ingest 側のパーサが見出しごとに分ける
                "session_id": m.group(1) if m else None,
                "project_dir": MUSE_HOME,
                "git_remote_url": None,
                "git_branch": None,
                "transcript": text,
                "source_path": str(f.relative_to(inbox)),
                "client_version": None,
                "captured_at": _iso(now),
            }, event_id)
            seen.add(digest)
            changed = True
        # スプールに包んだ(か、送った中身と同じ)ので受け取りフォルダから消す。
        # 確かめてから消すと、その間に同じ名前で置かれた新しい物を消しうるので、
        # 先に sender の側へ名前を付け替えてから確かめる。読んだ物と違えば元の名前に戻す
        try:
            os.rename(f, claim)
            cur = os.stat(claim, follow_symlinks=False)
            if (cur.st_ino, cur.st_size, cur.st_mtime_ns) == (
                    st.st_ino, st.st_size, st.st_mtime_ns):
                os.unlink(claim)
            else:
                _muse_return(claim, f, conv_back)
        except OSError:
            pass

    memdir = inbox / "memory"
    for f in _muse_md_files(memdir) if memdir.is_dir() else []:
        st = ready(f)
        if st is None or st.st_size > MUSE_MAX_BYTES:
            continue
        rel = f.relative_to(memdir).as_posix()
        sig = (st.st_size, int(st.st_mtime))
        if mem.get(rel) == sig:
            continue
        try:
            content = _muse_read(f, st).decode("utf-8", "replace").replace("\x00", "")
        except OSError:
            continue
        event_id = "muse-mem-" + hashlib.sha1(
            f"{rel}:{sig[0]}:{sig[1]}".encode("utf-8")).hexdigest()
        put({
            "device": device,
            "kind": "auto_memory",
            "agent": "muse",
            "event_id": event_id,
            "project_dir": MUSE_HOME,
            "git_remote_url": None,
            "file_path": f"{MUSE_HOME}/{rel}",
            "content": content,
            "file_mtime": _iso(st.st_mtime),
            "captured_at": _iso(now),
        }, event_id)
        mem[rel] = sig
        changed = True

    if changed:
        lines = [json.dumps({"sha256": d}) for d in sorted(seen)]
        lines += [json.dumps({"path": p, "size": s, "mtime": m}, ensure_ascii=False)
                  for p, (s, m) in sorted(mem.items())]
        tmp = state_path.with_name(state_path.name + ".tmp")
        tmp.write_text("\n".join(lines) + "\n", encoding="utf-8")
        tmp.rename(state_path)


def register_agy_bridge(wait=10):
    """agy にフックの橋渡しを登録する (agy の設定フォルダがある端末だけ)。

    失敗しても、設定の置き場が応答しなくても (wait 秒で待つのをやめる)、送信は続ける。
    """
    try:
        import agy_hook_bridge
        return agy_hook_bridge.register_within(wait)
    except Exception:
        return "skipped"


def register_hermes_bridge(wait=10):
    """Hermes Agent にフックの橋渡しを登録する (Hermes の設定がある端末だけ)。失敗しても送信は続ける。"""
    try:
        import hermes_hook_bridge
        return hermes_hook_bridge.register_within(wait)
    except Exception:
        return "skipped"


def convert_agent_settings(timeout=300):
    """Claude Code の設定を Codex・agy・Hermes へ配る。失敗しても送信は続ける。

    時間切れでは、変換が起こした hermes なども一緒に終わらせる。残すと、次の変換の後に古い設定を書き戻しうる。
    """
    try:
        with subprocess.Popen([sys.executable, str(Path(__file__).resolve().parent / "agent_convert.py"), "--quiet"],
                              stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True,
                              start_new_session=True) as p:
            try:
                sys.stderr.write(p.communicate(timeout=timeout)[1])
            except BaseException:
                # 変換をまだ回収していないので、番号がほかのプログラムに使い回されていることは無い
                if p.returncode is None:
                    os.killpg(p.pid, signal.SIGKILL)
                raise
    except Exception as e:
        sys.stderr.write(f"WARN: 設定の変換を動かせなかった: {e!r}\n")


def main():
    # 取り込んだ索引から端末の節が分かれていたら、間を置かずに読む行を足す
    try:
        if agents_sync is not None:
            agents_sync.update_claude_import(CONFIG_DIR)
    except Exception:
        pass
    # この端末だけで済む登録。送信の設定や証明書が揃っていなくても行う
    register_agy_bridge()
    register_hermes_bridge()
    convert_agent_settings()
    if not CONFIG.exists():
        return
    cfg = json.loads(CONFIG.read_text())
    url = cfg["ingest_url"].rstrip("/") + "/ingest"
    token = cfg["api_token"]

    # ingestは自己署名TLS: https + setup.shがピン止めした証明書(tls_cert)を必須にする。
    # httpや証明書未取得のまま送るとBearerトークンと全ペイロードが平文/検証なしで流れるため、
    # 条件が揃わない間は送信しない(スプールに残り、証明書取得後に再送される)
    if not url.startswith("https"):
        return
    cert = cfg.get("tls_cert")
    if not cert or not Path(cert).exists():
        return
    ctx = ssl.create_default_context(cafile=cert)
    # リダイレクト追従を拒否: urllibは3xxでAuthorizationヘッダごと転送先へ再送するため、
    # http/別ホストへ誘導されるとBearerトークンが漏れる。3xxはHTTPError=失敗として扱う
    opener = urllib.request.build_opener(
        _NoRedirect(), urllib.request.HTTPSHandler(context=ctx))

    pending = SPOOL / "pending"
    sent = SPOOL / "sent"
    pending.mkdir(parents=True, exist_ok=True)
    sent.mkdir(parents=True, exist_ok=True)

    # 多重起動防止
    lock = open(SPOOL / ".sender.lock", "w")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        return  # 既に別のsenderが動いている

    # Claude Code の会話・Codex rollout・opencode DB・agy 会話記録・Muse から届いたファイルの走査
    # (失敗しても通常送信は続ける)
    try:
        spool_claude()
    except Exception:
        pass
    try:
        spool_codex()
    except Exception:
        pass
    try:
        spool_opencode()
    except Exception:
        pass
    try:
        spool_agy()
    except Exception:
        pass
    try:
        spool_muse()
    except Exception:
        pass
    # indexの配布(Codex追補§3): general→~/.codex/AGENTS.md、
    # 登録済みプロジェクト→<project>/AGENTS.md
    try:
        if agents_sync is not None:
            agents_sync.update_global_agents(CONFIG_DIR)
            # agy向けの失敗は、後ろのプロジェクト同期を止めない
            try:
                agents_sync.update_global_agy(CONFIG_DIR)
            except Exception:
                pass
            try:
                agents_sync.update_global_hermes(CONFIG_DIR)
            except Exception:
                pass
            agents_sync.update_project_agents(CONFIG_DIR)
    except Exception:
        pass

    if not _send_pending(opener, url, token, cert):
        return                    # NASが保存できない間は、復旧に使うsentの控えを消さない

    # sentの世代整理
    cutoff = time.time() - SENT_KEEP_DAYS * 86400
    for f in sent.glob("*.json"):
        try:
            if f.stat().st_mtime < cutoff:
                f.unlink()
        except Exception:
            pass


if __name__ == "__main__":
    # 定期実行(cron/launchd)では、indexを配る前に設定リポジトリを取り込む
    try:
        if sync_worker is not None:
            sync_worker.pull_scheduled(CONFIG_DIR)
    except Exception:
        pass
    try:
        main()
    except Exception:
        pass
    sys.exit(0)
