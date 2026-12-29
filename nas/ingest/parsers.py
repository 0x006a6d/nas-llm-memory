"""transcriptパーサ(設計書§4、Codex追補§2.3)

app.py から分離した純stdlib部分。DB・FastAPIに依存しないため、
NAS外でもそのままテストできる。

- parse_transcript      : Claude Code のセッションJSONL
- parse_codex_rollout   : Codex CLI の rollout JSONL(role正規化・決定的ID)
- parse_opencode        : opencode の SQLite を sender が JSONL 化したもの
- parse_agy             : agy (Antigravity CLI) の transcript_full.jsonl
- parse_muse            : Muse の conversation.md (裏の処理に渡される会話の抜粋)
- muse_mask_transcript  : Muse の抜粋に、引用を考えてマスクをかける
"""
import datetime
import hashlib
import json
import re

from exclude import normalize_project_key


# ---------------------------------------------------------------- Claude Code

def render_content(message: dict) -> str:
    """message.content(文字列 or ブロック配列)をテキストに落とす。"""
    content = message.get("content")
    if isinstance(content, str):
        return content
    if not isinstance(content, list):
        return json.dumps(content, ensure_ascii=False) if content is not None else ""
    parts: list[str] = []
    for block in content:
        if not isinstance(block, dict):
            parts.append(str(block))
            continue
        btype = block.get("type")
        if btype == "text":
            parts.append(block.get("text", ""))
        elif btype == "thinking":
            continue  # thinkingは保存しない
        elif btype == "tool_use":
            name = block.get("name", "?")
            inp = json.dumps(block.get("input", {}), ensure_ascii=False)
            parts.append(f"[tool_use:{name}] {inp}")
        elif btype == "tool_result":
            inner = block.get("content")
            if isinstance(inner, list):
                text = "\n".join(
                    b.get("text", "") for b in inner
                    if isinstance(b, dict) and b.get("type") == "text"
                )
            else:
                text = inner if isinstance(inner, str) else json.dumps(inner, ensure_ascii=False)
            parts.append(f"[tool_result] {text}")
        else:
            parts.append(json.dumps(block, ensure_ascii=False))
    return "\n".join(p for p in parts if p)


def parse_transcript(payload: dict, payload_id: int) -> list[dict]:
    """スプールペイロードのtranscript(JSONL文字列)をturns行のリストへ。"""
    device = payload.get("device", "unknown")
    session_id = payload.get("session_id") or "unknown"
    project_key = normalize_project_key(
        payload.get("git_remote_url"), payload.get("project_dir"), device
    )
    rows: list[dict] = []
    # splitlines() は、発言の中の U+2028 などでも切ってしまう
    for line in (payload.get("transcript") or "").split("\n"):
        line = line.strip()
        if not line:
            continue
        try:
            obj = json.loads(line)
        except json.JSONDecodeError:
            continue  # 壊れた行はスキップ(rawには残っている)
        if obj.get("type") not in ("user", "assistant"):
            continue  # summary / system / file-history等は対象外
        message = obj.get("message") or {}
        uuid = obj.get("uuid")
        if not uuid:
            continue
        content = render_content(message)
        if not content:
            continue
        rows.append({
            "device": device,
            "project_key": project_key,
            "session_id": obj.get("sessionId") or session_id,
            "message_uuid": uuid,
            "role": message.get("role") or obj.get("type"),
            "content": content,
            "ts": obj.get("timestamp"),
            "cwd": obj.get("cwd") or payload.get("project_dir"),
            "git_branch": obj.get("gitBranch") or payload.get("git_branch"),
            "model": message.get("model"),
            "payload_id": payload_id,
            "agent": "claude-code",
            "originator": None,  # originatorはCodex rollout固有(追補§2.3)
        })
    return rows


# ---------------------------------------------------------------- Codex CLI (追補§2.3)

def _render_codex_blocks(content) -> str:
    """Codexのcontent(文字列 or {type, text}ブロック配列)をテキストに落とす。"""
    if isinstance(content, str):
        return content
    if not isinstance(content, list):
        return json.dumps(content, ensure_ascii=False) if content is not None else ""
    parts = []
    for block in content:
        if not isinstance(block, dict):
            parts.append(str(block))
        elif block.get("type") in ("input_text", "output_text", "text"):
            parts.append(block.get("text", ""))
        elif block.get("type") == "input_image":
            parts.append("[image]")
        # encrypted_content等は落とす(復号できない)
    return "\n".join(p for p in parts if p)


def parse_codex_rollout(payload: dict, payload_id: int) -> list[dict]:
    """Codex rollout JSONL をturns行のリストへ(追補設計書§2.3)。

    - role正規化: message(user/assistant) / tool呼び出し=assistant / tool出力=tool。
      developerメッセージ(注入指示のボイラープレート)とreasoning(暗号化)は対象外
    - message_uuid: 行番号ベースで決定的に生成(再送しても同じID = 冪等)。
      同一セッションの複数rolloutファイル(resume)でも衝突しないよう
      ファイル名(session_idではなく)を含める
    - session_id: 'codex:' プレフィックス + session_metaのid(無ければファイル名)
    - 増分チャンク対応: senderは新しい行だけを line_offset(0始まりの先頭行番号)付きで
      送ってくる。行番号は常にファイル絶対番号にしてID規約を維持する。
      チャンクにsession_meta/turn_context行が含まれない場合に備え、
      senderが同梱する codex_session_id / context_model / context_cwd
      (チャンク開始時点の最新値)を初期状態として使う
    """
    device = payload.get("device", "unknown")
    file_stem = payload.get("session_id") or "unknown"  # senderはrolloutファイル名(拡張子なし)を入れる
    project_key = normalize_project_key(
        payload.get("git_remote_url"), payload.get("project_dir"), device
    )
    session_id = payload.get("codex_session_id")
    cwd = payload.get("context_cwd") or payload.get("project_dir")
    model = payload.get("context_model")
    # どの入口で使ったか(codex-tui / codex_exec / Codex Desktop / Claude Code)。
    # チャンクにmeta行が無い場合に備えsender同梱値を初期値にする(追補§2.3)
    originator = payload.get("originator")
    try:
        line_offset = int(payload.get("line_offset") or 0)
    except (TypeError, ValueError):
        line_offset = 0
    rows: list[dict] = []
    for lineno, line in enumerate((payload.get("transcript") or "").splitlines(),
                                  1 + line_offset):
        line = line.strip()
        if not line:
            continue
        try:
            obj = json.loads(line)
        except json.JSONDecodeError:
            continue  # 壊れた行はスキップ(rawには残っている)
        ltype = obj.get("type")
        p = obj.get("payload") or {}
        if ltype == "session_meta":
            session_id = session_id or p.get("id") or p.get("session_id")
            cwd = p.get("cwd") or cwd
            originator = p.get("originator") or originator
            continue
        if ltype == "turn_context":
            model = p.get("model") or model
            cwd = p.get("cwd") or cwd
            continue
        if ltype != "response_item":
            continue  # event_msg / world_state / compacted 等は対象外

        ptype = p.get("type")
        if ptype == "message":
            role = p.get("role")
            if role not in ("user", "assistant"):
                continue  # developer=注入指示のボイラープレート
            content = _render_codex_blocks(p.get("content"))
        elif ptype in ("function_call", "custom_tool_call", "local_shell_call"):
            role = "assistant"
            args = p.get("arguments") or p.get("input") or ""
            if not isinstance(args, str):
                args = json.dumps(args, ensure_ascii=False)
            content = f"[tool_use:{p.get('name', '?')}] {args}"
        elif ptype in ("function_call_output", "custom_tool_call_output"):
            role = "tool"
            out = p.get("output")
            if isinstance(out, str):
                # custom_tool_call_output はブロック配列のJSON文字列のことがある
                try:
                    out = _render_codex_blocks(json.loads(out))
                except (json.JSONDecodeError, TypeError):
                    pass
            else:
                out = _render_codex_blocks(out)
            content = f"[tool_result] {out}"
        else:
            continue  # reasoning(暗号化) / agent_message 等は対象外

        if not content or not content.strip():
            continue
        rows.append({
            "device": device,
            "project_key": project_key,
            "session_id": f"codex:{session_id or file_stem}",
            "message_uuid": f"{file_stem}:L{lineno}",
            "role": role,
            "content": content,
            "ts": obj.get("timestamp"),
            "cwd": cwd,
            "git_branch": payload.get("git_branch"),
            "model": model,
            "payload_id": payload_id,
            "agent": "codex",
            "originator": originator,
        })
    return rows


# ---------------------------------------------------------------- opencode

def _epoch_ms_to_iso(ms) -> str | None:
    """opencode のエポックミリ秒をISO8601(UTC)へ。数値でなければNone。"""
    try:
        sec = int(ms) / 1000
    except (TypeError, ValueError):
        return None
    return datetime.datetime.fromtimestamp(sec, datetime.timezone.utc).isoformat()


def _render_opencode_parts(parts) -> str:
    """opencode の part 配列をテキストに落とす。

    text=本文、tool=呼び出しと結果、subtask=サブエージェント起動。
    reasoning(思考)は Claude Code の thinking と同じく保存しない。
    step-start / step-finish は区切りなので落とす。
    """
    out: list[str] = []
    for part in parts or []:
        if not isinstance(part, dict):
            continue
        ptype = part.get("type")
        if ptype == "text":
            out.append(part.get("text", ""))
        elif ptype == "tool":
            state = part.get("state") or {}
            name = part.get("tool", "?")
            args = state.get("input")
            if not isinstance(args, str):
                args = json.dumps(args, ensure_ascii=False) if args is not None else ""
            out.append(f"[tool_use:{name}] {args}")
            result = state.get("output")
            if result is not None:   # 0 や false も結果として残す
                if not isinstance(result, str):
                    result = json.dumps(result, ensure_ascii=False)
                out.append(f"[tool_result] {result}")
        elif ptype == "subtask":
            out.append(f"[subtask:{part.get('agent') or part.get('command') or '?'}] "
                       f"{part.get('description') or ''}")
        # reasoning / step-start / step-finish は対象外
    return "\n".join(p for p in out if p)


def _opencode_model(message: dict, payload: dict) -> str | None:
    """message から表示用のモデル名を組む(無ければセッションのモデル)。"""
    model = message.get("model")
    if isinstance(model, dict):
        name = model.get("modelID") or model.get("id")
        provider = model.get("providerID")
    else:
        name = message.get("modelID")
        provider = message.get("providerID")
    if not name:
        ctx = payload.get("context_model")
        if isinstance(ctx, str):
            try:
                ctx = json.loads(ctx)
            except json.JSONDecodeError:
                ctx = None
        if isinstance(ctx, dict):
            name = ctx.get("modelID") or ctx.get("id")
            provider = provider or ctx.get("providerID")
    if not name:
        return None
    return f"{provider}/{name}" if provider else name


def parse_opencode(payload: dict, payload_id: int) -> list[dict]:
    """opencode セッションをturns行のリストへ。

    sender が SQLite の message とその part を束ねて 1行1メッセージの JSONL
    ({id, time_created, message, parts})にしたものを受ける。

    - role: message.role をそのまま使う(user/assistant のみ)
    - message_uuid: opencode の message.id(DB全体で一意。再送しても同じ = 冪等)
    - session_id: 'opencode:' プレフィックス + セッションID
    - originator: エージェント種別(build/plan 等)。Codex の originator と同じ枠に入れる
    """
    device = payload.get("device", "unknown")
    session_id = payload.get("session_id") or "unknown"
    project_key = normalize_project_key(
        payload.get("git_remote_url"), payload.get("project_dir"), device
    )
    rows: list[dict] = []
    for line in (payload.get("transcript") or "").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            obj = json.loads(line)
        except json.JSONDecodeError:
            continue  # 壊れた行はスキップ(rawには残っている)
        message = obj.get("message") or {}
        uuid = obj.get("id")
        role = message.get("role")
        if not uuid or role not in ("user", "assistant"):
            continue
        content = _render_opencode_parts(obj.get("parts"))
        if not content.strip():
            continue
        ts = obj.get("time_created") or (message.get("time") or {}).get("created")
        rows.append({
            "device": device,
            "project_key": project_key,
            "session_id": f"opencode:{session_id}",
            "message_uuid": uuid,
            "role": role,
            "content": content,
            "ts": _epoch_ms_to_iso(ts),
            "cwd": (message.get("path") or {}).get("cwd") or payload.get("project_dir"),
            "git_branch": payload.get("git_branch"),
            "model": _opencode_model(message, payload),
            "payload_id": payload_id,
            "agent": "opencode",
            "originator": message.get("agent") or payload.get("originator"),
        })
    return rows


# ---------------------------------------------------------------- agy

def _agy_text(value) -> str:
    """文字列でない値で1チャンクごと解析が止まらないよう、文字列に直す。"""
    if value is None:
        return ""
    if isinstance(value, str):
        return value
    return json.dumps(value, ensure_ascii=False)


# 見出しの形: 前置きの文、空行、<SYSTEM_MESSAGE> だけの行、[Message] ... sender=... の行
_AGY_SENDER = re.compile(
    r"\[Message\] timestamp=\S+ sender=([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-"
    r"[0-9a-f]{12})(/task-\d+)?(?=\s)")


def _agy_system_role(content: str) -> str:
    """SYSTEM_MESSAGE の送り主から role を決める。形に合わなければ system。

    見るのは最初の <SYSTEM_MESSAGE> の行の直後の見出しだけ(本文に引用された
    [Message] の行では決めない)。
    """
    lines = content.split("\n")
    try:
        i = [x.strip() for x in lines].index("<SYSTEM_MESSAGE>")
    except ValueError:
        return "system"
    m = _AGY_SENDER.match(lines[i + 1]) if i + 1 < len(lines) else None
    # 裏で動かしたコマンドの結果(sender=<会話ID>/task-N)だけ tool。会話IDだけの送り主は
    # 親の会話からサブエージェントへの指示なので、本人の発言にも agy の発言にもしない
    return "tool" if m and m.group(2) else "system"


# agy は本人の入力を <USER_REQUEST> で包み、時刻(ADDITIONAL_METADATA)や設定の変更
# (USER_SETTINGS_CHANGE)を書き足す。agy_hook_bridge.py と同じ形で中身だけ取り出す
_AGY_USER_REQUEST = re.compile(r"<USER_REQUEST>\n?(.*?)\n?</USER_REQUEST>", re.S)


def _agy_ts(value):
    """ISO8601 として読める時刻を、Postgres が必ず読める形に書き直して返す。

    読めない値1つでチャンクの挿入が全部戻らないよう、読めなければ None。
    (fromisoformat は 'T' 以外の区切りも受けるので、元の文字列はそのまま渡さない)
    """
    if not isinstance(value, str):
        return None
    try:
        dt = datetime.datetime.fromisoformat(value.replace("Z", "+00:00"))
        if dt.tzinfo is not None:
            # 時差は UTC に直す(Postgres は ±15:59 を超える時差を受けない)
            dt = dt.astimezone(datetime.timezone.utc)
        return dt.isoformat()
    except (ValueError, OverflowError):
        return None


def _agy_model(value):
    """モデル名として保存できる値だけ返す(NUL や単独のサロゲートは Postgres に入らない)。"""
    if not isinstance(value, str) or not value or "\x00" in value:
        return None
    try:
        value.encode("utf-8")
    except UnicodeEncodeError:
        return None
    return value


def parse_agy(payload: dict, payload_id: int) -> list[dict]:
    """agy (Antigravity CLI) の transcript_full.jsonl をturns行のリストへ。

    1行 = 1 step。sender は新しい行だけを line_offset 付きで送る。
    - USER_INPUT → user (source が USER_EXPLICIT のときだけ。それ以外は system)、
      PLANNER_RESPONSE → assistant (本文と道具の呼び出し。
      thinking は Claude Code と同じく保存しない)、GENERIC (道具の結果) → tool
    - USER_INPUT は <USER_REQUEST> の中身だけ (agy が書き足す時刻や設定の変更は捨てる)
    - SYSTEM_MESSAGE は送り主で分ける。本人の発言ではないので user にはしない
      (夜間の蒸留は user の行を本人の発言として根拠にする):
      裏で動かしたコマンドの結果 (sender=<会話ID>/task-N) → tool、
      それ以外 (親の会話からサブエージェントへの指示、フックの差し戻し等) → system
    - ERROR_MESSAGE (モデル出力のエラー) は対象外
    - message_uuid: <会話ID>:S<step_index> (再送しても同じ = 冪等)
    - session_id: 'agy:' プレフィックス + 会話ID
    - originator: 起動のしかた(interactive = 対話 / print = -p。Codex の codex-tui /
      codex_exec に当たる)。sender が会話DBから読んで同梱する
    - 本文の NUL は Postgres の text に入らずチャンクごと保存できないので取り除く
    """
    device = payload.get("device", "unknown")
    conv_id = payload.get("session_id") or "unknown"
    project_key = normalize_project_key(
        payload.get("git_remote_url"), payload.get("project_dir"), device
    )
    model = _agy_model(payload.get("context_model"))
    originator = payload.get("originator")
    if not isinstance(originator, str) or not originator:
        originator = None
    try:
        line_offset = int(payload.get("line_offset") or 0)
    except (TypeError, ValueError):
        line_offset = 0
    rows: list[dict] = []
    # 改行だけで分ける(splitlines は本文中の U+2028 でも切る)
    for lineno, line in enumerate((payload.get("transcript") or "").split("\n"),
                                  line_offset):
        line = line.strip()
        if not line:
            continue
        try:
            obj = json.loads(line)
        except (ValueError, RecursionError):   # 壊れた行、桁の多すぎる数値、深すぎる入れ子
            continue  # 壊れた行はスキップ(rawには残っている)
        if not isinstance(obj, dict):
            continue
        model = _agy_model(obj.get("model")) or model
        stype = obj.get("type")
        if stype == "USER_INPUT":
            # 本人の入力(USER_EXPLICIT)だけ user。それ以外の出所は本人の発言にしない
            role = "user" if obj.get("source") == "USER_EXPLICIT" else "system"
            content = _agy_text(obj.get("content"))
            # 書き足された部分は捨てる(時刻は ts に残る)。処理中に続けて打つと
            # 1つの入力に複数入るので全部つなぐ
            found = _AGY_USER_REQUEST.findall(content)
            if found:
                content = "\n\n".join(found)
        elif stype == "SYSTEM_MESSAGE":
            content = _agy_text(obj.get("content"))
            role = _agy_system_role(content)
            if role == "tool" and content:
                content = f"[tool_result] {content}"
        elif stype == "PLANNER_RESPONSE":
            role = "assistant"
            out = [_agy_text(obj.get("content"))]
            calls = obj.get("tool_calls")
            for call in calls if isinstance(calls, list) else []:
                if not isinstance(call, dict):
                    continue
                args = _agy_text(call.get("args"))
                out.append(f"[tool_use:{_agy_text(call.get('name')) or '?'}] {args}")
            content = "\n".join(p for p in out if p)
        elif stype == "GENERIC":
            role = "tool"
            # 失敗した step は content(時刻など)と error(失敗の理由)の両方を持つ
            result = "\n[error] ".join(
                x for x in (_agy_text(obj.get("content")), _agy_text(obj.get("error"))) if x)
            content = f"[tool_result] {result}" if result else ""
        else:
            continue
        # NUL と単独のサロゲートは Postgres に入らず、チャンクの turns が全部戻るので除く
        content = content.replace("\x00", "").encode("utf-8", "replace").decode("utf-8")
        if not content.strip():
            continue
        step = obj.get("step_index")
        rows.append({
            "device": device,
            "project_key": project_key,
            "session_id": f"agy:{conv_id}",
            "message_uuid": f"{conv_id}:S{step if type(step) is int else lineno}",
            "role": role,
            "content": content,
            "ts": _agy_ts(obj.get("created_at")),
            "cwd": payload.get("project_dir"),
            "git_branch": payload.get("git_branch"),
            "model": model,
            "payload_id": payload_id,
            "agent": "agy",
            "originator": originator,
        })
    return rows


# ---------------------------------------------------------------- Muse

_MUSE_CHAT = re.compile(r"^Chat ID:\s*(\S+)\s*$")
# \d を ASCII の数字だけにする(全角などの数字は Postgres が時刻として受け付けない)
_MUSE_HEAD = re.compile(r"^## \[source:([0-9]+)\]\s+(\S+)")
_MUSE_META = re.compile(
    r"^([0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}(?:\.[0-9]+)?Z) \(UTC\)"
    r"(?: · message_id: `([^`]+)`)?\s*$")


def _muse_body(lines: list) -> str:
    """1つの発言の本文。引用の行(行頭 '>')の中身をつなぐ。"""
    return "\n".join(ln[2:] if ln.startswith("> ") else ln[1:] for ln in lines).strip("\n")


def _muse_ts_ok(ts: str) -> bool:
    """形の合った時刻が、日付として成り立つか(13月などは Postgres が拒否し、
    同じ抜粋の発言が全部戻る)。"""
    try:
        datetime.datetime(int(ts[0:4]), int(ts[5:7]), int(ts[8:10]),
                          int(ts[11:13]), int(ts[14:16]), int(ts[17:19]))
    except ValueError:
        return False
    return True


class ParsedRows(list):
    """パーサの戻り値。取り込めなかったものがあるとき、warning に理由を入れる。"""
    warning = None


def muse_mask_transcript(text: str, mask) -> str:
    """Muse の抜粋に、引用を考えてマスク(mask: 文字列 -> 文字列)をかける。

    '#' 始まりの行(見出し)から次の '#' 始まりの行までを1つの節として扱う。
    parse_muse は1つの節の引用の行を全部つないで本文にするので、マスクも同じ単位でかける。
    - 節の中の引用の行(行頭 '>')は、間に引用でない行があっても全部つなぎ、'>' を外して
      まとめてかけ、'>' を付け直す。値が次の行にあっても潰れる
    - 節の中の残りの行も、まとめてかける(引用になっていない複数行の秘密鍵も潰れる)
    - 見出しは1行だけでかける。前の行から続くパターンに行頭の記号を潰されて、
      区切りを読めなくなることが無い
    - Chat ID の行と時刻の行は、マスクのパターンに合わなければそのまま残す。合うときは、
      ID を元の ID から決まる別の名前(redacted-…)に替える。パターンの置き換えのままにすると、
      別の発言が同じ ID になって保存されなくなる
    """
    out: list = []
    section: list = []   # (種類, 行)。種類: True = 引用、False = それ以外、None = そのまま残す行

    def close():
        lines = [ln for _, ln in section]
        for quoted in (True, False):
            idx = [i for i, (q, _) in enumerate(section) if q is quoted]
            if not idx:
                continue
            if quoted:
                before = [ln[2:] if ln.startswith("> ") else ln[1:]
                          for q, ln in section if q is True]
            else:
                before = [lines[i] for i in idx]
            after = mask("\n".join(before)).split("\n")
            if after == before:
                continue             # 変わらなければ、元の行をそのまま残す
            if quoted:
                # 空の行は '>' だけで書く(CRLF のときは行末の CR が残っている)
                after = ["> " + ln if ln.strip("\r") else ">" + ln for ln in after]
            if len(after) == len(idx):
                for i, ln in zip(idx, after):
                    lines[i] = ln
            else:
                # 行の数が変わった(複数行がひとつに潰れた)。最初の位置にまとめて置く
                lines[idx[0]] = "\n".join(after)
                for i in idx[1:]:
                    lines[i] = None
        out.extend(ln for ln in lines if ln is not None)
        section.clear()

    for line in text.split("\n"):
        if line.startswith(">"):
            section.append((True, line))
            continue
        bare = line.rstrip("\r")
        m = _MUSE_CHAT.match(bare) or _MUSE_META.match(bare)
        if m:
            ident = m.group(m.lastindex) if m.lastindex else None
            if ident and mask(line) != line:
                alias = "redacted-" + hashlib.sha256(ident.encode("utf-8")).hexdigest()[:16]
                at = m.start(m.lastindex)
                line = line[:at] + alias + line[at + len(ident):]
            section.append((None, line))
        elif bare.startswith("#"):
            close()
            out.append(mask(line))
        else:
            section.append((False, line))
    close()
    return "\n".join(out)


def parse_muse(payload: dict, payload_id: int) -> list[dict]:
    """Muse の conversation.md をturns行のリストへ。

    Muse は会話の全文をファイルに持たず、裏の処理(記憶の整理など)に渡す抜粋を
    実行のたびに conversation.md として残す。1ファイルに複数の会話が入りうる:
      # <会話の名前> / Chat ID: <ID> / ## [source:N] <役割> [NEW] /
      <時刻> (UTC) · message_id: `<ID>` / > 本文(引用)
    - 役割は user / assistant をそのまま使い、それ以外は system
      (夜間の蒸留は user の行を本人の発言として根拠にする)
    - message_uuid: Muse の message_id(再送しても、別の抜粋に同じ発言が入っても同じ = 冪等)。
      無い発言は会話ID・時刻・役割・本文から決定的に作る
    - session_id: 'muse:' プレフィックス + Chat ID(無ければペイロードの session_id)。
      2つ目以降の会話に Chat ID の行が無いときは、前の会話の ID を引き継がず 'unknown' にする
    - 本文は引用の行(行頭 '>')だけ。Muse は本文を必ず引用にするので、引用でない行は
      見出し・ID・時刻のどれかとして読み、どれでもなければ読み飛ばす
    - 発言の見出しでない '#' 始まりの行(会話の見出し、「## Summary of the earlier part」
      など)で発言は終わる。その下の引用は発言ではないので取り込まない
    - 時刻の行を読めない発言は、どの発言か決められないので取り込まない。読めた発言は返し、
      読めなかった件数を戻り値の warning に入れる(ingest が parse_error に残す)。
      引用の行があるのに発言を1件も読めなかったとき、発言の中に引用でない行があったときも
      warning を付ける。
      Muse 側の形が変わったときに、黙って落とさないため
    """
    device = payload.get("device", "unknown")
    project_key = normalize_project_key(
        payload.get("git_remote_url"), payload.get("project_dir"), device
    )
    chat_id = payload.get("session_id") or "unknown"
    started = False   # 会話がもう始まっているか(見出し・Chat ID・発言のどれかを読んだ)
    rows: list[dict] = []
    cur = None   # 組み立て中の発言: [役割, 時刻, message_id, 本文の行]
    untimed = 0  # 時刻の行を読めなかった発言の数
    quoted = 0   # 引用の行の数(発言の外のものも含む)
    stray = 0    # 発言の中にあった、引用でも時刻でもない行の数

    def flush():
        nonlocal untimed
        if cur is None:
            return
        if cur[1] is None:
            if _muse_body(cur[3]).strip():
                untimed += 1
            return
        role = cur[0] if cur[0] in ("user", "assistant") else "system"
        # NUL と単独のサロゲートは Postgres に入らず、チャンクの turns が全部戻るので除く
        content = _muse_body(cur[3]).replace("\x00", "") \
            .encode("utf-8", "replace").decode("utf-8")
        if not content.strip():
            return
        mid = cur[2] or "h-" + hashlib.sha1(
            f"{chat_id}\n{cur[1]}\n{cur[0]}\n{content}".encode("utf-8")).hexdigest()
        rows.append({
            "device": device,
            "project_key": project_key,
            "session_id": f"muse:{chat_id}",
            "message_uuid": mid,
            "role": role,
            "content": content,
            "ts": cur[1],
            "cwd": payload.get("project_dir"),
            "git_branch": None,
            "model": None,
            "payload_id": payload_id,
            "agent": "muse",
            "originator": None,
        })

    # 改行だけで分ける(splitlines は本文中の U+2028 でも切る)
    for line in (payload.get("transcript") or "").split("\n"):
        line = line.rstrip("\r")
        if line.startswith(">"):          # 引用の中は本文。見出しに見える行もここで止まる
            quoted += 1
            if cur is not None:
                cur[3].append(line)
            continue
        m = _MUSE_HEAD.match(line)
        if m:
            flush()
            cur = [m.group(2), None, None, []]
            started = True
            continue
        if line.startswith("# "):         # 次の会話
            flush()
            cur = None
            if started:                   # 前の会話の ID を引き継がない(見出しの無い会話の後も)
                chat_id = "unknown"
            started = True
            continue
        if line.startswith("#"):          # 発言ではない節。下の引用を前の発言に足さない
            flush()
            cur = None
            continue
        m = _MUSE_CHAT.match(line)
        if m and cur is None:
            chat_id = m.group(1)
            started = True
            continue
        if cur is None:
            continue
        m = _MUSE_META.match(line)
        if m and cur[1] is None and not cur[3] and _muse_ts_ok(m.group(1)):
            cur[1], cur[2] = m.group(1), m.group(2)
        elif cur[1] is not None and line.strip():
            stray += 1     # 本文は引用のはず。Muse 側の形が変わったかもしれない
    flush()
    out = ParsedRows(rows)
    notes = []
    if untimed:
        notes.append(f"時刻の行を読めない発言を {untimed} 件、取り込んでいません")
    elif not rows and quoted:
        notes.append(f"引用が {quoted} 行ありますが、発言を1件も読めませんでした")
    if stray:
        notes.append(f"発言の中の引用でない行を {stray} 行、取り込んでいません")
    nameless = sum(r["session_id"] == "muse:unknown" for r in rows)
    if nameless:
        # 別の会話の発言が同じ muse:unknown に混ざるので、画面に出す
        notes.append(f"Chat ID の分からない発言が {nameless} 件あります")
    if notes:
        out.warning = "muse: " + " / ".join(notes)
    return out
