#!/usr/bin/env python3
"""AGENTS.md への index 配布(Codex追補設計書§3)

Codexには@import構文が無いため、マーカーで区切った管理セクションを直接書き換える。
管理セクション外の手書き本文には触れない。

- グローバル(§3.1): ~/.codex/AGENTS.md の管理セクションに memory/general/index.md を展開
- agy(Antigravity CLI): ~/.gemini/config/AGENTS.md と GEMINI.md の管理セクションに
  memory/general/index.md を2つに分けて展開する。agyは1ファイルを24,000バイトで
  切り捨てるため(1.5.25で実測)、`## `見出しの境目で分ける
- Hermes Agent: ~/.hermes/SOUL.md の管理セクションに memory/general/index.md を展開する。
  作業フォルダに関係なく毎回読まれるのはこのファイルだけ。長いと途中が省かれるので警告する
- 端末ごとの環境: memory/general/devices/<tag>.md のうち自分の端末の分だけを、上の3つには
  索引の中の案内の次に入れて、Claude Code には ~/.claude/CLAUDE.md の @import の行として渡す
- プロジェクト(§3.2): 登録済みプロジェクトの AGENTS.md の管理セクションに
  memory/<key>/index.md を展開する。Codex と Claude Code(2.1.281以降。CLAUDE.md が
  無いとき)が同じファイルを直接読む。記憶がコミットに混ざらないよう .git/info/exclude で
  追跡から外し、gitの管理下にある AGENTS.md には書かない。
  旧方式の生成物 AGENTS.override.md は、Codexが優先して読むので消す。

プロジェクトの登録(セットアップ手順):
    python3 agents_sync.py register <project-dir>
"""
import hashlib
import json
import os
import re
import socket
import subprocess
import sys
from pathlib import Path

import exclude

BEGIN = "<!-- nas-memory:begin (auto-generated, do not edit) -->"
END = "<!-- nas-memory:end -->"
# 旧方式の生成物(AGENTS.override.md)の先頭の署名。撤去の判定に使う
GEN_NOTE = "<!-- agents_sync生成(AGENTS.md + memory index)。編集はAGENTS.mdへ。このファイルはcommitしない -->"
REGISTRY = Path.home() / ".claude-spool" / "codex-projects.json"
# Codexのproject_doc_max_bytes既定(32KiB)。結合後の合計で打ち切られる(追補§3.3)
PROJECT_MAX_BYTES = 32 * 1024
# agyが1ファイルを切り捨てる大きさ(1.5.25で実測: 25,000B強のファイルは末尾が届かない)
AGY_MAX_BYTES = 24_000
# Hermesが1ファイルを省かずに読む文字数の下限(v1.0.8のCONTEXT_FILE_MAX_CHARS)
HERMES_MAX_CHARS = 20_000


def _section(text: str) -> str:
    """管理セクションを作る。本文の中の印は、区切りと取り違えないよう崩す。"""
    return f"{BEGIN}\n{text.strip().replace('<!-- nas-memory:', '<!-- nas-memory ')}\n{END}"


_HOSTS = re.compile(r"\A<!-- hosts:(.*)-->\n")


def _host(name: str) -> str:
    """hostname を比べる形にする。macOS は .local が付いたり消えたりする。"""
    return name.strip().split(".")[0].casefold()


def device_files(config_dir) -> list:
    """この端末が読む端末ごとのファイル。

    どれが自分の分か分からない端末では全部を返す(情報が欠けるより、長い方がよい)。
    """
    files = sorted((Path(config_dir) / "memory" / "general" / "devices").glob("*.md"))
    hosts = {f: m.group(1).split(",") for f in files if (m := _HOSTS.match(f.read_text(encoding="utf-8")))}
    # まず名前の全体で、無ければ最初の「.」までで照合する
    for form in (lambda h: h.strip().casefold(), _host):
        me = form(socket.gethostname())
        own = [f for f, names in hosts.items() if me and me in map(form, names)]
        if own:
            return own
    return files


def global_index_text(config_dir):
    """general の索引に、この端末の環境を足した本文。索引が無ければ None。

    分ける前と同じ場所(端末ごとの環境の案内の次)に入れる。末尾に足すと、agy 向けに2つへ
    分けるときの片方が長くなり、上限を超えやすい。
    """
    index = Path(config_dir) / "memory" / "general" / "index.md"
    if not index.exists():
        return None
    text = index.read_text(encoding="utf-8")
    parts = [_HOSTS.sub("", f.read_text(encoding="utf-8")).strip() for f in device_files(config_dir)]
    parts = [p for p in parts if p]
    if not parts:
        return text
    own = "\n\n".join(parts) + "\n"
    guide = re.search(r"(?m)^### 端末ごとの環境.*\n(?:- .*(?:\n|\Z))*", text)
    if not guide:
        return text.rstrip() + "\n\n## この端末の環境\n" + own
    return (text[:guide.end()].rstrip() + "\n\n" + own + "\n" + text[guide.end():].lstrip("\n")).rstrip() + "\n"


def update_claude_import(config_dir) -> bool:
    """~/.claude/CLAUDE.md の、general の索引を @import する行の次に、この端末のファイルの行を置く。

    書き換えたらTrue。索引か、索引を読む行が無ければ何もしない(索引を読ませるかは setup.sh と
    人が決める)。ほかの行と、コードの中の例には触れない。
    """
    target = (Path.home() / ".claude" / "CLAUDE.md").resolve()   # リンクなら、リンク先を書き換える
    if not target.is_file() or not (Path(config_dir) / "memory" / "general" / "index.md").is_file():
        return False
    current = target.read_text(encoding="utf-8")
    lines, at, base, fence = [], None, "", None
    for ln in current.splitlines(keepends=True):
        mark = re.match(r"\s*(?:(?:[-*+]|\d+[.)])\s+)?(`{3,}(?!.*`)|~{3,})", ln)
        if fence:
            if mark and mark.group(1).startswith(fence) and not ln[mark.end():].strip():
                fence = None
        elif mark:
            fence = mark.group(1)
        elif at is not None and len(lines) == at + 1 \
                and re.match(re.escape(base) + r"devices/[^/\s]+\.md\s*$", ln):
            continue                      # 前に置いた行(索引の行のすぐ次)。下で置き直す
        elif at is None:
            # setup.sh と同じ見分け方。行の後ろに注記があってもよい
            m = re.match(r"(@.*memory/general/)index\.md", ln)
            if m:
                at, base = len(lines), m.group(1)
        lines.append(ln)
    if at is None:
        return False
    if not lines[at].endswith("\n"):
        lines[at] += "\n"
    lines[at + 1:at + 1] = [f"{base}devices/{f.name}\n" for f in device_files(config_dir)]
    new = "".join(lines)
    if new.rstrip("\n") == current.rstrip("\n"):
        return False
    _replace(target, new, f".{os.getpid()}.tmp")   # sender の排他の前に動くので、一時ファイルを取り合わない
    return True


def update_global_agents(config_dir) -> bool:
    """memory/general/index.md を ~/.codex/AGENTS.md の管理セクションへ展開する。

    書き換えたらTrue。Codex未使用端末(~/.codexが無い)では何もしない。
    呼び出しタイミング: senderの各実行時(SessionStart + 定期実行)。
    indexはgit pull(SessionStartと毎時)で更新される。
    """
    codex_dir = Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex")
    if not codex_dir.is_dir():
        return False
    text = global_index_text(config_dir)
    if text is None:
        return False
    section = _section(text)

    return _write_section(codex_dir / "AGENTS.md", section)


def _compose(current: str, section: str) -> str:
    """currentの管理セクションをsectionに置き換えた全文を返す。"""
    # 最後のBEGINと対応するENDのペアだけを置き換える:
    # 手書き本文に孤立したBEGINが紛れていても、その後方の本文を巻き込まない
    b = current.rfind(BEGIN)
    e = current.find(END, b) if b != -1 else -1
    if b != -1 and e != -1:
        new = current[:b] + section + current[e + len(END):]
    else:
        # 管理セクションが無ければ手書き本文の末尾に追加(本文は保持)
        new = (current.rstrip() + "\n\n" if current.strip() else "") + section + "\n"
    return new


def _write_section(target: Path, section: str):
    """targetの管理セクションをsectionに置き換える。書き換えたらTrue、同じならFalse。"""
    current = target.read_text(encoding="utf-8") if target.exists() else ""
    new = _compose(current, section)
    if new == current:
        return False
    _replace(target, new)
    return True


def _replace(target: Path, text: str, suffix: str = ".tmp"):
    """targetを一時ファイル経由で置き換える。権限は緩めず、書いている途中もほかの利用者に見せない。"""
    tmp = target.with_name(target.name + suffix)
    try:
        tmp.unlink(missing_ok=True)     # 残っていた一時ファイルやリンクの先へ書かない
        if target.exists():
            tmp.touch(mode=0o600)
        tmp.write_text(text, encoding="utf-8")
        if target.exists():
            tmp.chmod(target.stat().st_mode & 0o777)
        tmp.rename(target)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise


def _remove_section(target: Path) -> bool:
    """targetの管理セクションを取り除く(手書き本文は保持)。書き換えたらTrue。

    手書き本文が無ければファイルごと消す。
    """
    if not target.exists():
        return False
    current = target.read_text(encoding="utf-8")
    b = current.rfind(BEGIN)
    e = current.find(END, b) if b != -1 else -1
    if b == -1 or e == -1:
        return False
    # 手書き本文は字下げや空行も含めてそのまま残す
    rest = current[:b] + current[e + len(END):]
    if not rest.strip():
        target.unlink()
        return True
    _replace(target, rest)
    return True


def _split_for_agy(text: str, cap_head: int, cap_tail: int):
    """indexを`## `見出しの境目で前半・後半に分ける。

    前半がcap_head、後半がcap_tailバイトに収まる境目のうち、前半が最も大きく
    なるものを選ぶ。全体がcap_headに収まるなら分けない。
    境目には先頭(全体を後半へ)と末尾(全体を前半へ)も含める。
    収まる境目が無ければ、はみ出しが最も小さくなる境目にする(呼び出し側が警告する)。
    """
    size = lambda t: len(t.encode("utf-8"))
    if size(text) <= cap_head:
        return text, ""
    cuts = [0] + [m.start() + 1 for m in re.finditer(r"\n## ", text)] + [len(text)]
    fits = [c for c in cuts if size(text[:c]) <= cap_head and size(text[c:]) <= cap_tail]
    if fits:
        c = max(fits)
    else:
        c = min(cuts, key=lambda c: max(size(text[:c]) - cap_head, size(text[c:]) - cap_tail))
    return text[:c], text[c:]


def update_global_agy(config_dir) -> bool:
    """memory/general/index.md を agy のグローバル指示ファイル2つへ分けて展開する。

    書き換えたらTrue。agy未使用端末(~/.gemini/configが無い)では何もしない。
    agy 1.5.25 がグローバルで読むのは ~/.gemini/config/AGENTS.md と GEMINI.md で、
    ~/.gemini 直下の同名ファイルは読まない(実測)。
    """
    agy_dir = Path.home() / ".gemini" / "config"
    if not agy_dir.is_dir():
        return False
    text = global_index_text(config_dir)
    if text is None:
        return False
    targets = (agy_dir / "AGENTS.md", agy_dir / "GEMINI.md")
    # 各ファイルに書ける大きさ: 上限から、中身が空の管理セクションを実際に書いたときの
    # 全文の大きさ(手書き本文+区切り行+改行)を引く。書く前と後で同じ値になる
    caps = []
    for t in targets:
        current = t.read_text(encoding="utf-8") if t.exists() else ""
        caps.append(AGY_MAX_BYTES - len(_compose(current, f"{BEGIN}\n\n{END}").encode("utf-8")))
    head, tail = _split_for_agy(text.strip(), *caps)
    changed = False
    for target, part in zip(targets, (head, tail)):
        if not part.strip():
            # 配る中身が無くなった側は、前回の管理セクションを残さない
            if _remove_section(target):
                changed = True
            continue
        if _write_section(target, _section(part)):
            changed = True
        n = len(target.read_bytes())
        if n > AGY_MAX_BYTES:
            print(f"agents_sync: WARN {target} が{AGY_MAX_BYTES}Bを超過({n}B)。"
                  "agy側で末尾が切り捨てられる", file=sys.stderr)
    return changed


def update_global_hermes(config_dir) -> bool:
    """memory/general/index.md を Hermes の SOUL.md の管理セクションへ展開する。

    書き換えたらTrue。SOUL.mdが無い端末(Hermes未使用か初回起動前)では何もしない。
    先に作ると、Hermesが初回に置く既定の本文が入らなくなるため。
    """
    from hermes_hook_bridge import hermes_home      # ここで読む。橋渡しの不具合を、ほかの配布に広げない
    target = (Path(hermes_home(for_command=True)) / "SOUL.md").resolve()     # リンクなら、リンク先を書き換える
    text = global_index_text(config_dir)
    if not target.is_file() or text is None:
        return False
    changed = _write_section(target, _section(text))
    n = len(target.read_text(encoding="utf-8"))
    if n > HERMES_MAX_CHARS:
        print(f"agents_sync: WARN {target} が{HERMES_MAX_CHARS}文字を超過({n}文字)。"
              "コンテキストの小さいモデルでは途中が省かれる", file=sys.stderr)
    return changed


# ---------------------------------------------------------------- プロジェクト(§3.2)

def _project_dir_name(project_key: str) -> str:
    """project_key → memory/配下のディレクトリ名。nightly.pyと同じ規約(変更時は揃えること)"""
    safe = re.sub(r"[^A-Za-z0-9._-]", "-", project_key).strip("-")
    if safe in ("", ".", ".."):
        return f"unknown-{hashlib.sha1(project_key.encode()).hexdigest()[:8]}"
    if safe == project_key:
        return safe
    return f"{safe}-{hashlib.sha1(project_key.encode()).hexdigest()[:8]}"


def _load_registry(strict: bool = False) -> list:
    """登録済みプロジェクト一覧。ファイルが無ければ空。

    読めない/形式不正の場合、strict=True(register経路)は例外にする:
    黙って空扱いにすると、直後の保存で既存の登録が空で上書きされるため。
    strict=False(同期経路)は警告して空を返す(同期は読み取りのみで安全)。
    """
    if not REGISTRY.exists():
        return []
    try:
        reg = json.loads(REGISTRY.read_text(encoding="utf-8"))
        if not isinstance(reg, list):
            raise ValueError(f"list以外の形式: {type(reg).__name__}")
        return [p for p in reg if isinstance(p, str)]
    except Exception as e:
        if strict:
            raise RuntimeError(f"レジストリ({REGISTRY})を読めません: {e}") from e
        print(f"agents_sync: WARN レジストリ({REGISTRY})を読めません: {e}", file=sys.stderr)
        return []


def _git(project_dir: Path, *args):
    # GIT_DIR等を引き継ぐと、gitのフックから呼ばれたときに別のリポジトリを調べてしまう
    env = {k: v for k, v in os.environ.items()
           if k not in ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_COMMON_DIR", "GIT_PREFIX")}
    return subprocess.run(["git", "-C", str(project_dir), *args], env=env,
                          capture_output=True, text=True, timeout=5)


def _git_ok(project_dir: Path, *args, codes=(0,)):
    """gitを実行する。codes以外で終わったらRuntimeError(状態が分からないまま書かないため)。"""
    r = _git(project_dir, *args)
    if r.returncode not in codes:
        raise RuntimeError(f"gitの状態を読めない(git {args[0]}: {r.stderr.strip()[:200]})")
    return r


def _in_git(project_dir: Path) -> bool:
    if _git(project_dir, "rev-parse", "--is-inside-work-tree").returncode == 0:
        return True
    if any((p / ".git").exists() for p in (project_dir, *project_dir.resolve().parents)):
        raise RuntimeError("gitの状態を読めない")
    return False


def _origin(project_dir: Path):
    """originのURL。設定が無ければNone。読めないときは例外(別のプロジェクトと取り違えないため)。"""
    if not _in_git(project_dir) \
            or _git_ok(project_dir, "config", "--get", "remote.origin.url", codes=(0, 1)).returncode:
        return None
    return _git_ok(project_dir, "remote", "get-url", "origin").stdout.strip() or None


def _ensure_excluded(project_dir: Path) -> None:
    """AGENTS.md と書き込み途中の一時ファイルを .git/info/exclude に足す。

    登録を外しても行は消さない。このファイルは全worktreeで共有されるので、
    消すと、別のworktreeにある記憶入りの AGENTS.md がgitの対象に戻る。
    """
    p = Path(_git_ok(project_dir, "rev-parse", "--git-path", "info/exclude").stdout.rstrip("\n"))
    if not p.is_absolute():
        p = project_dir / p
    # 登録したのがリポジトリの途中のフォルダでも当たるよう、リポジトリの直下からのパスで書く
    prefix = _git_ok(project_dir, "rev-parse", "--show-prefix").stdout.rstrip("\n")
    prefix = re.sub(r"([\\*?\[])", r"\\\1", prefix)
    current = p.read_text(encoding="utf-8") if p.exists() else ""
    have = {ln.strip() for ln in current.splitlines()}
    add = [ln for ln in (f"/{prefix}AGENTS.md", f"/{prefix}AGENTS.md.tmp") if ln not in have]
    if not add:
        return
    p.parent.mkdir(parents=True, exist_ok=True)
    with open(p, "a", encoding="utf-8") as f:
        # 既存最終行に改行が無い場合に行が融合しないよう補完する
        if current and not current.endswith("\n"):
            f.write("\n")
        f.write("\n".join(add) + "\n")


def _has_section(path: Path) -> bool:
    return path.exists() and BEGIN in path.read_text(encoding="utf-8")


def _worktree_copies(project_dir: Path) -> list:
    """同じリポジトリの全worktreeで、project_dir に当たるフォルダ。

    除外の設定は全worktreeで共有されるので、手書きの有無は全部を見る。
    """
    prefix = _git_ok(project_dir, "rev-parse", "--show-prefix").stdout.rstrip("\n")
    out = _git_ok(project_dir, "worktree", "list", "--porcelain", "-z").stdout
    dirs = [Path(ln[len("worktree "):]) / prefix
            for ln in out.split("\0") if ln.startswith("worktree ")]
    return [project_dir] + [d for d in dirs if d.is_dir() and d.resolve() != project_dir.resolve()]


def _ignored(project_dir: Path, name: str = "AGENTS.md") -> bool:
    return _git_ok(project_dir, "check-ignore", "-q", name, codes=(0, 1)).returncode == 0


def _tracked(project_dir: Path) -> bool:
    return bool(_git_ok(project_dir, "ls-files", "--", ":(icase)AGENTS.md").stdout.strip())


def _blocked_reason(project_dir: Path, writing: bool = True):
    """AGENTS.md を書き換えてはいけない理由。書き換えてよければNone。

    writing=False(記憶を取り除くだけ)なら、除外の設定を変えないので手書きの有無は見ない。

    記憶がコミットに混ざるとリポジトリの外へ漏れるため、gitの管理外と
    確かめられたときだけ書く。gitの状態を読めないときは例外。
    """
    target = project_dir / "AGENTS.md"
    if target.is_symlink():
        return "AGENTS.md がリンク"
    if not _in_git(project_dir):
        return None
    if _tracked(project_dir):
        return ("記憶の入った AGENTS.md がgitに追加されている(コミットすると記憶が漏れる。"
                "git rm --cached で外す)" if _has_section(target) else "AGENTS.md がgitの管理下にある")
    for d in _worktree_copies(project_dir) if writing else ():
        f = d / "AGENTS.md"
        if f.exists() and not _has_section(f) and not _tracked(d) and not _ignored(d):
            # これからコミットする手書きかもしれない。黙って除外すると、git statusから消え、
            # ブランチの切り替えで警告なしに上書きされる
            return f"手書きの {f} がgitに未登録(コミットしないなら .gitignore に入れる)"
    return None


def _imports(path: Path) -> set:
    """Claude Code用のファイルが @ で直接取り込むファイル。コードの中の例は数えない。"""
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:         # 無い、フォルダ、長すぎる名前など
        return set()
    # 配った記憶の本文に出てくる名前は、取り込みではない
    text = re.sub(f"(?s){re.escape(BEGIN)}.*?{re.escape(END)}", "", text)
    text = re.sub(r"(?ms)^\s*(`{3,}|~{3,})[^`\n]*\n.*?^\s*\1", "", text)
    text = re.sub(r"(`+)[^`\n]+\1", "", text)
    # パスの空白は `\ ` と書かれる
    return {Path(os.path.realpath(path.parent / os.path.expanduser(m.replace("\\ ", " "))))
            for m in re.findall(r"(?<!\S)@((?:\\ |\S)+)", text)}


def _reaches(path: Path, goal: Path, depth: int = 5) -> bool:
    """path から @ の取り込みをたどって goal に届くか(Claude Codeがたどる深さまで)。"""
    found = _imports(path)
    return goal.resolve() in (found | {Path(os.path.realpath(path))}) or (
        depth > 1 and any(_reaches(p, goal, depth - 1) for p in found))


def _claude_files(project_dir: Path) -> list:
    """プロジェクトで読まれるCLAUDE.mdの類。上位のフォルダの分も含む(ユーザー全体の分は除く)。"""
    user = Path.home() / ".claude" / "CLAUDE.md"
    return [p for d in (project_dir, *project_dir.parents)
            for p in (d / "CLAUDE.md", d / ".claude" / "CLAUDE.md", d / "CLAUDE.local.md")
            if p != user and p.is_file()]


def _import_line(path: Path, project_dir: Path) -> str:
    """path に書くと project_dir/AGENTS.md を指す取り込みの行。"""
    return "@" + Path(os.path.relpath(project_dir / "AGENTS.md", path.parent)).as_posix().replace(" ", "\\ ")


def _remove_legacy(project_dir: Path) -> bool:
    """旧方式の生成物 AGENTS.override.md を消す(署名の無いファイルには触れない)。

    残すとCodexがAGENTS.mdより優先して読み、古い記憶が届き続ける。
    """
    legacy = project_dir / "AGENTS.override.md"
    if not legacy.exists():
        return False
    cur = legacy.read_text(encoding="utf-8")
    if cur.startswith(GEN_NOTE):
        legacy.unlink()
        return True
    print(f"agents_sync: WARN {legacy} は生成物の署名が無いため残置。"
          "CodexはAGENTS.mdよりこちらを優先して読む", file=sys.stderr)
    return False


def clear_project(project_dir) -> bool:
    """プロジェクトに配った記憶を取り除く(手書き本文は保持)。書き換えたらTrue。

    取り除けない記憶が残るときはRuntimeError(「変更なし」と区別するため)。
    """
    d = Path(project_dir)
    if not d.is_dir():
        return False
    changed = _remove_legacy(d)
    target = d / "AGENTS.md"
    if _has_section(target):
        reason = _blocked_reason(d, writing=False)
        if not reason:
            changed = _remove_section(target) or changed
            if _has_section(target):
                reason = "管理セクションの終わりの印が無い"
        if reason:
            raise RuntimeError(f"{reason}ため、AGENTS.md の記憶を取り除けない")
    return changed


def _sync_project(config_dir, project_dir: str) -> bool:
    """1プロジェクトの AGENTS.md の管理セクションを更新する。書き換えたらTrue。"""
    d = Path(project_dir)
    if not d.is_dir():
        return False
    for p in _claude_files(d):
        if _reaches(p, d / "AGENTS.override.md"):
            # 先にAGENTS.override.mdを消すと、Claude Codeに手書きも記憶も届かなくなる
            print(f"agents_sync: WARN {p} が AGENTS.override.md を取り込んでいるため更新を中止。"
                  "手書きをAGENTS.mdへ移してこのファイルを消すか、"
                  f"取り込み先を {_import_line(p, d)} に変える", file=sys.stderr)
            return False
    key = exclude.normalize_project_key(_origin(d), str(d))
    index = Path(config_dir) / "memory" / _project_dir_name(key) / "index.md"
    if not index.exists():
        return clear_project(d)
    reason = _blocked_reason(d)
    if not reason and _in_git(d):
        _ensure_excluded(d)
        # .gitignoreの打ち消し(!AGENTS.md)は info/exclude より強いので、効いたかを確かめる
        if not _ignored(d) or not _ignored(d, "AGENTS.md.tmp"):
            reason = "AGENTS.md と書き込み用の AGENTS.md.tmp をgitの対象から外せない"
    if reason:
        print(f"agents_sync: WARN {d}: {reason}ため、記憶を書き込まない", file=sys.stderr)
        if _has_section(d / "AGENTS.md") and not _blocked_reason(d, writing=False) and not _ignored(d):
            # 前に配った記憶がコミットの対象に戻っているので、取り除く
            return clear_project(d)
        return _remove_legacy(d)
    target = d / "AGENTS.md"
    if _has_section(target) and END not in target.read_text(encoding="utf-8").rpartition(BEGIN)[2]:
        raise RuntimeError(f"{target} の管理セクションの終わりの印が無い。手で直すまで書き込まない")
    changed = _write_section(target, _section(index.read_text(encoding="utf-8")))
    n = len(target.read_bytes())
    if n > PROJECT_MAX_BYTES:
        print(f"agents_sync: WARN {target} が{PROJECT_MAX_BYTES}Bを超過({n}B)。"
              "Codex側で切り詰められる可能性", file=sys.stderr)
    return _remove_legacy(d) or changed


def update_project_agents(config_dir) -> int:
    """登録済み全プロジェクトを同期する。書き換えた件数を返す。

    1プロジェクトの失敗(消えたディレクトリ等)は他へ波及させない。
    """
    changed = 0
    for p in _load_registry():
        try:
            if _sync_project(config_dir, p):
                changed += 1
        except Exception as e:
            print(f"agents_sync: WARN {p}: {e}", file=sys.stderr)
    return changed


def register(config_dir, project_dir: str) -> None:
    d = Path(project_dir).expanduser().resolve()
    if not d.is_dir():
        sys.exit(f"agents_sync: {d} はディレクトリではありません")
    try:
        reg = _load_registry(strict=True)
    except RuntimeError as e:
        sys.exit(f"agents_sync: {e}(修復するまでregisterを中止します)")
    if str(d) not in reg:
        reg.append(str(d))
        REGISTRY.parent.mkdir(parents=True, exist_ok=True)
        tmp = REGISTRY.with_name(REGISTRY.name + ".tmp")
        tmp.write_text(json.dumps(sorted(reg), ensure_ascii=False, indent=1) + "\n",
                       encoding="utf-8")
        tmp.rename(REGISTRY)
        print(f"登録: {d}")
    else:
        print(f"登録済み: {d}")
    try:
        changed = _sync_project(config_dir, str(d))
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as e:
        sys.exit(f"agents_sync: 登録はしたが、記憶を配れない: {e}")
    target = d / "AGENTS.md"
    if _has_section(target):
        print(f"AGENTS.md の記憶を{'更新しました' if changed else '確認しました(変更なし)'}")
    else:
        print("記憶は未配布(memory index が未生成なら、夜間バッチが生成した後の同期で書き込む)")
    for p in _claude_files(d):
        if not _reaches(p, target):
            print(f"注意: {p} があると、Claude Code は既定で AGENTS.md を読まない。"
                  f"手書きをAGENTS.mdへ移してこのファイルを消すか、{_import_line(p, d)} の行を足す")


def _usage():
    sys.exit("usage: agents_sync.py [sync | claude-import | register <project-dir> | list]")


if __name__ == "__main__":
    config_dir = Path(__file__).resolve().parent.parent
    cmd = sys.argv[1] if len(sys.argv) > 1 else "sync"
    if cmd == "sync" and len(sys.argv) <= 2:
        update_global_agents(config_dir)
        try:
            update_global_agy(config_dir)
        except Exception as e:
            print(f"agents_sync: WARN agy向けの配布に失敗: {e}", file=sys.stderr)
        try:
            update_global_hermes(config_dir)
        except Exception as e:
            print(f"agents_sync: WARN Hermes向けの配布に失敗: {e}", file=sys.stderr)
        try:
            update_claude_import(config_dir)
        except Exception as e:
            print(f"agents_sync: WARN CLAUDE.md の更新に失敗: {e}", file=sys.stderr)
        n = update_project_agents(config_dir)
        print(f"同期完了(プロジェクト更新: {n}件)")
    elif cmd == "claude-import" and len(sys.argv) <= 2:
        update_claude_import(config_dir)
    elif cmd == "register" and len(sys.argv) == 3:
        register(config_dir, sys.argv[2])
    elif cmd == "list" and len(sys.argv) <= 2:
        for p in _load_registry():
            print(p)
    else:
        _usage()
