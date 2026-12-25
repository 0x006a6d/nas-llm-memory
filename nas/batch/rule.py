#!/usr/bin/env python3
"""決まり(ユーザーの指示)の登録と訂正。NASで実行する。

決まりは facts に印(rule_section)を付けて持ち、夜間バッチが索引の先頭に文面のまま写す。
index.md は直接書かない。文面は標準入力から渡す(改行は空白にする)。

  rule.py list                                  いまの決まり
  rule.py add [--section 見出し]   < 文面        新しい決まりを、その見出しの末尾に足す
  rule.py replace ID               < 文面        文面を直す(元の行は履歴に残る)
  rule.py mark ID [--section 見出し]             登録済みの事実を決まりにする
  rule.py retire ID                             決まりを取り下げる

索引は次の夜間バッチで作り直す。mark だけは夜間バッチの実行中に使えない(バッチが同じ
事実を置き換えたり、失敗した回の事実として消したりするため)。急ぐときは add を使う。
"""
import argparse
import fcntl
import sys

from nightly import RULES_MAX_CHARS, SYSTEM_DIR, acquire_lock, fetch_rules, psql, q, rules_markdown

DEFAULT_SECTION = "決まり"
SECTION_MAX_BYTES = 23_000      # agy は1ファイルを24,000バイトで切り、見出しの途中では分けられない
NEXT_ORDER = "(SELECT coalesce(max(rule_order), 0) + 1 FROM facts)"
ACTOR = "'manual-rule'"


def read_content() -> str:
    text = " ".join(sys.stdin.read().split("\n")).strip()
    if text.startswith("- "):
        text = text[2:].strip()
    if not text:
        sys.exit("FAILED: 文面が空です")
    return text


def change(key: str, sql: str) -> int:
    """1件を変更し、次の夜間バッチに索引だけを作り直させる(空の範囲のやり直し)。

    変更と予約は1文で行い、対象が無ければ予約もしない。
    """
    out = psql(f"WITH c AS ({sql}), r AS (INSERT INTO batch_retry (project_key, turn_lo, turn_hi, "
               f"snap_lo, snap_hi, attempts, last_error) "
               f"SELECT {q(key)}, 0, 0, 0, 0, 0, 'rule' FROM c) SELECT id FROM c;")
    if not out:
        sys.exit("FAILED: 対象の行がありません(取り下げ済みか、IDかプロジェクトの違い)")
    return int(out)


def check_size(key: str, content: str, section: str | None = None, fact_id: int | None = None):
    """登録した後の大きさを確かめる。決まりは削らずに載せるので、入りきらない登録を断る。"""
    rules = fetch_rules(key)
    old = next((r for r in rules if r["id"] == fact_id), None)
    if old:
        old["content"] = content
        old["section"] = section or old["section"]
    else:
        rules.append({"id": None, "section": section, "content": content})
    total = len(rules_markdown(sorted(rules, key=lambda r: r["section"] or "")))
    if total > RULES_MAX_CHARS:
        sys.exit(f"FAILED: 決まりの合計が{total}文字になり、上限の{RULES_MAX_CHARS}文字を超えます。"
                 "ほかの決まりを短くするか取り下げてください")
    sec = old["section"] if old else section
    size = sum(len(f"- {r['content']}\n".encode()) for r in rules if r["section"] == sec)
    if size > SECTION_MAX_BYTES:
        sys.exit(f"FAILED: 見出し「{sec}」が{size}バイトになり、agy では途中で切れます"
                 f"(上限{SECTION_MAX_BYTES})。別の見出しにしてください")


def add_sql(key: str, section: str, content: str) -> str:
    return (f"INSERT INTO facts (project_key, content, status, provenance, created_by, observed_at, "
            f"rule_section, rule_order) VALUES ({q(key)}, {q(content)}, 'verified', "
            f"ARRAY[]::bigint[], {ACTOR}, now(), {q(section)}, {NEXT_ORDER}) RETURNING id")


def replace_sql(key: str, fact_id: int, content: str) -> str:
    return (f"INSERT INTO facts (project_key, content, status, provenance, replaces, created_by, "
            f"observed_at, rule_section, rule_order) SELECT project_key, {q(content)}, 'verified', "
            f"provenance, id, {ACTOR}, now(), rule_section, rule_order FROM current_facts "
            f"WHERE id={fact_id} AND project_key={q(key)} AND rule_section IS NOT NULL RETURNING id")


def mark_sql(key: str, fact_id: int, section: str) -> str:
    return (f"UPDATE facts SET rule_section={q(section)}, rule_order={NEXT_ORDER} "
            f"WHERE id={fact_id} AND id IN (SELECT id FROM current_facts "
            f"WHERE project_key={q(key)}) RETURNING id")


def retire_sql(key: str, fact_id: int) -> str:
    return (f"UPDATE facts SET retired_by=id WHERE id={fact_id} AND id IN "
            f"(SELECT id FROM current_facts WHERE project_key={q(key)} "
            f"AND rule_section IS NOT NULL) RETURNING id")


def show(key: str):
    rules = fetch_rules(key)
    section = None
    for r in rules:
        if r["section"] != section:
            section = r["section"]
            print(f"## {section}")
        print(f"[{r['id']}] {r['content']}")
    total = sum(len(r["content"]) for r in rules)
    print(f"-- {len(rules)}件 {total}文字(上限{RULES_MAX_CHARS})")


def main():
    ap = argparse.ArgumentParser(description="決まりの登録と訂正")
    ap.add_argument("--key", default="general", help="project_key(既定 general)")
    sub = ap.add_subparsers(dest="op", required=True)
    sub.add_parser("list")
    sub.add_parser("add").add_argument("--section", default=DEFAULT_SECTION)
    sub.add_parser("replace").add_argument("id", type=int)
    p = sub.add_parser("mark")
    p.add_argument("id", type=int)
    p.add_argument("--section", default=DEFAULT_SECTION)
    sub.add_parser("retire").add_argument("id", type=int)
    a = ap.parse_args()
    if a.op == "list":
        show(a.key)
        return
    # 大きさの確認と登録の間に、別の端末からの登録が入らないようにする。終わるまで持つ
    serial = open(SYSTEM_DIR / "batch" / ".rule.lock", "w")
    fcntl.flock(serial, fcntl.LOCK_EX)
    if a.op == "add":
        content = read_content()
        check_size(a.key, content, section=a.section)
        sql = add_sql(a.key, a.section, content)
    elif a.op == "replace":
        content = read_content()
        check_size(a.key, content, fact_id=a.id)
        sql = replace_sql(a.key, a.id, content)
    elif a.op == "mark":
        lock = acquire_lock()       # 終わるまで持つ
        if lock is None:
            sys.exit("FAILED: 夜間バッチの実行中は mark を使えません。add を使うか、終わってから実行してください")
        content = psql(f"SELECT content FROM current_facts WHERE id={a.id};")
        check_size(a.key, content, section=a.section, fact_id=a.id)
        sql = mark_sql(a.key, a.id, a.section)
    else:
        sql = retire_sql(a.key, a.id)
    print(f"{a.op}: [{change(a.key, sql)}] 索引には次の夜間バッチで反映する")


if __name__ == "__main__":
    main()
