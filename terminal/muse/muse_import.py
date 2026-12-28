#!/usr/bin/env python3
"""Muse のアプリの書き出し(zip)から、過去の会話を取り込める形にする。

Muse の VM に残る会話の抜粋(conversation.md)は1日ほどで消えるので、それより前の会話は
アプリの「あなたの情報をエクスポート」で書き出した zip から取る。zip の manifest.json の
turns(発言の一覧)を、抜粋と同じ形のファイルに日付(UTC)ごとに書き直す。書いたファイルを
中継の端末の ~/.claude-spool/muse/in/conversations/ に置けば、sender がほかの抜粋と同じに送る。

  python3 muse_import.py <書き出しの zip か manifest.json> --chat-id <Chat ID> --out <出力先>

- 送信が済んだら、NAS で nightly.py --extend-watermark を実行する(過去の発言を
  backfill-distill に回す。そのままだと定常の夜間バッチが新しい発言として扱う)
- 取り込むのは発言(役割・時刻・本文)だけ。zip の中の画像・文書・メールは読まない。zip は展開しない
- 書き出しには会話の ID が無いので --chat-id で渡す(抜粋 conversation.md の「Chat ID:」の値)。
  発言の ID(turn_id)は抜粋の message_id と同じなので、同じ会話の ID を付ければ、
  抜粋から入った発言と重なっても二重に入らない
- チャンネルが main でない発言は、どの会話か決められないので書かない(件数を表示する)
- 同じ zip をもう一度かけても、同じ中身のファイルは書き直さない
- 出力のファイル名は export-<会話の ID から作った印>-<日付>.md。同じ出力先に別の会話を
  取り込んでも、名前が重ならない
- sender は大きいファイルを送らないので、1日分が PART_MAX_BYTES を超えたら
  2つ目以降を別のファイルに分ける。1件でそれを超える発言は書かず、FAIL と表示する
"""
import argparse
import hashlib
import json
import os
import re
import sys
import zipfile
from datetime import datetime, timezone
from pathlib import Path

MANIFEST = "manifest.json"
MANIFEST_MAX_BYTES = 512_000_000
PART_MAX_BYTES = 4_000_000    # 1ファイルの上限。sender.py の MUSE_MAX_BYTES(8MB)より小さくする
_TS = re.compile(r"(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2})(\.\d+)?(Z|[+-]\d{2}:\d{2})")
_ID_OK = re.compile(r"[^\s`]+")     # fullmatch で使う($ は末尾の改行の前にも合うので使わない)


def utc_parts(value) -> tuple:
    """created_at を (UTC の日付, UTC の時刻(秒未満つき)) に直す。読めなければ None。"""
    m = _TS.fullmatch(str(value or ""))
    if not m:
        return None
    try:
        at = datetime.fromisoformat(m.group(1) + m.group(3).replace("Z", "+00:00"))
        at = at.astimezone(timezone.utc)
    except (ValueError, OverflowError):     # 0001 年や 9999 年の端は、UTC に直すとあふれる
        return None
    # 時差は分の単位なので、秒未満はそのまま付け直せる
    return at.strftime("%Y-%m-%d"), at.strftime("%H:%M:%S") + (m.group(2) or "")


def load_turns(src: Path) -> list:
    """zip の manifest.json(か manifest.json そのもの)の turns を返す。"""
    if zipfile.is_zipfile(src):
        with zipfile.ZipFile(src) as z:
            info = z.getinfo(MANIFEST)
            if info.file_size > MANIFEST_MAX_BYTES:
                raise ValueError(f"{MANIFEST} が大きすぎます({info.file_size} バイト)")
            raw = z.read(info)
    else:
        if src.stat().st_size > MANIFEST_MAX_BYTES:
            raise ValueError(f"{src} が大きすぎます")
        raw = src.read_bytes()
    doc = json.loads(raw.decode("utf-8"))
    turns = doc.get("turns") if isinstance(doc, dict) else None
    if not isinstance(turns, list):
        raise ValueError("turns がありません")
    return turns


def render(turns: list, chat_id: str) -> tuple:
    """turns を日付(UTC)ごとの抜粋の文に直す。({日付: 文}, 件数の内訳) を返す。

    1日分が PART_MAX_BYTES を超えるときは、2つ目以降を「日付-2」「日付-3」の名前で分ける。
    """
    head = f"# Main chat\nChat ID: {chat_id}\n\n"
    limit = PART_MAX_BYTES - len(head.encode("utf-8"))
    days: dict = {}     # 日付 -> その日の部分のリスト(部分 = 発言の文のリスト)
    sizes: dict = {}    # 日付 -> 最後の部分の大きさ
    counts: dict = {}   # 日付 -> その日の発言の数
    stats = {"written": 0, "not_main": 0, "empty": 0, "bad": 0, "too_big": 0}
    for t in turns:
        if not isinstance(t, dict):
            stats["bad"] += 1
            continue
        role, content = t.get("role"), t.get("content")
        at = utc_parts(t.get("created_at"))
        if role not in ("user", "assistant") or not isinstance(content, str) or not at:
            stats["bad"] += 1
            continue
        channels = t.get("channels")
        if not isinstance(channels, list) or "main" not in channels:
            stats["not_main"] += 1
            continue
        if not content.strip():
            stats["empty"] += 1
            continue
        day, ts = at[0], f"{at[0]}T{at[1]}Z"
        meta = f"{ts} (UTC)"
        tid = t.get("turn_id")
        if isinstance(tid, str) and _ID_OK.fullmatch(tid):
            meta += f" · message_id: `{tid}`"
        body = "\n".join("> " + ln if ln else ">"
                         for ln in content.replace("\r\n", "\n").replace("\r", "\n").split("\n"))
        block = f"## [source:{counts.get(day, 0) + 1}] {role}\n{meta}\n{body}\n"
        size = len(block.encode("utf-8", "replace")) + 1
        if size > limit:
            stats["too_big"] += 1
            continue
        parts = days.setdefault(day, [[]])
        if parts[-1] and sizes[day] + size > limit:
            parts.append([])
            sizes[day] = 0
        parts[-1].append(block)
        sizes[day] = sizes.get(day, 0) + size
        counts[day] = counts.get(day, 0) + 1
        stats["written"] += 1
    out = {}
    for day, parts in days.items():
        for n, blocks in enumerate(parts, 1):
            out[day if n == 1 else f"{day}-{n}"] = head + "\n".join(blocks)
    return out, stats


def write_days(days: dict, out: Path, chat_id: str) -> int:
    """日付ごとのファイルを書く。中身が同じなら書き直さない。書いた数を返す。"""
    out.mkdir(parents=True, exist_ok=True)
    # 会話の ID はファイル名に使えない字を含みうるので、ID から作った印を名前に入れる
    tag = hashlib.sha1(chat_id.encode("utf-8")).hexdigest()[:12]
    n = 0
    for day, text in sorted(days.items()):
        dest = out / f"export-{tag}-{day}.md"
        data = text.encode("utf-8", "replace")
        try:
            if dest.is_file() and dest.read_bytes() == data:
                continue
        except OSError:
            pass    # 比べている間に sender が持っていった。書き直す
        tmp = out / f".export-{tag}-{day}.md.tmp"
        tmp.write_bytes(data)
        os.replace(tmp, dest)
        n += 1
    return n


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="Muse の書き出しの zip から会話を取り込める形にする")
    ap.add_argument("source", type=Path, help="書き出しの zip か manifest.json")
    ap.add_argument("--chat-id", required=True, help="main の会話の ID(抜粋の Chat ID: の値)")
    ap.add_argument("--out", required=True, type=Path, help="出力先のフォルダ")
    a = ap.parse_args(argv)
    if not _ID_OK.fullmatch(a.chat_id) or a.chat_id.startswith("-"):
        print("FAIL --chat-id の値が不正です", file=sys.stderr)
        return 2
    try:
        turns = load_turns(a.source)
    except (OSError, KeyError, ValueError, zipfile.BadZipFile) as e:
        print(f"FAIL 読めません: {e}", file=sys.stderr)
        return 1
    days, stats = render(turns, a.chat_id)
    wrote = write_days(days, a.out, a.chat_id)
    print(f"OK 発言 {stats['written']} 件を {len(days)} ファイルに直した(書いたファイル {wrote} 件)")
    for key, label in (("not_main", "main でない発言"), ("empty", "本文が空の発言"),
                       ("bad", "形が違う項目")):
        if stats[key]:
            print(f"SKIP {label}: {stats[key]} 件")
    if stats["too_big"]:
        print(f"FAIL 1件で {PART_MAX_BYTES} バイトを超える発言は書いていません: "
              f"{stats['too_big']} 件", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
