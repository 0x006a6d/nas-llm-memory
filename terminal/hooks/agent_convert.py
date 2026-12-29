#!/usr/bin/env python3
"""Claude Code の設定を、ほかのエージェント (Codex・agy・Hermes) の置き場所と書式に直して配る。

ツールごとの違いは、下の TOOLS の表だけに書く。ツール側の仕様が変わったら、直すのはこの表とテスト。
処理はどの種類も「正本を読む → 表に従って直す → 自分が書いた分だけを書き換える」の 1 通り。

正本 (Claude Code 側):
  - skills  ~/.claude/skills、有効なプラグインの中の skills、claude.ai から同期されたプラグインの中の skills
            (同じ名前は、この順に優先)。codex プラグイン (codex@openai-codex) と agy プラグイン (agy@agy-staff) の
            skills は、どのツールにも配らない (SKIP_SKILL_PLUGINS)
  - mcp     設定リポジトリの mcp.json (~/.claude/skills のリンク先の隣)。書式は Claude Code の .mcp.json と同じ。
            $HOME は端末ごとに展開する。コマンドの実体が無い端末では書かない
  - agents  ~/.claude/agents/*.md
  - hooks   ~/.claude/settings.json。橋渡しが毎回読むので、ここでは Codex の橋渡しの登録だけを行う
            (agy と Hermes の橋渡しは sender.py が直接登録する)

決まり:
  - 自分が書いた分は台帳 (~/.claude-spool/convert-state.json) に記録し、正本から消えた物は次の実行で外す
  - 台帳に無い物 (手で書かれた物) と、書いた後に中身を変えられた物には触れない
  - 設定フォルダが無いツールの分は何もしない
  - 正本か台帳を読めないときは、消えたのと区別できないので、その種類は何も変えない。有効なプラグインのフォルダが
    無いだけなら、そのプラグインの skills だけを飛ばし (前に配った分は残す)、残りを配る。初めて見つけた回だけ、--quiet でも
    標準エラーに WARN を出す
  - 同期されたプラグインの置き場所の名前はアカウントの ID を含むので、台帳と出力では * に伏せる

対応の外:
  - Hermes のサブエージェント。名前と指示文を持つ定義ファイルが無い
  - 道具を絞った (tools・disallowedTools のある) サブエージェントの、Codex への配布。Codex には道具を絞る項目が無く、
    sandbox_mode を書いても親の設定のまま動く (0.177.4 の本体の定義と公式の文書)。配らずに kept に出す
  - permissionMode か専用の hooks のあるサブエージェント。どのツールでも再現できないので、配らずに kept に出す
  - cwd から見た相対パスで書いた MCP のコマンド。cwd からは探さず、この端末に無いものとして扱う
  - MCP の ${変数} (3 つとも展開の決まりが違う) と、Codex・agy の SSE

sender.py が実行のたびに呼ぶ。手動: python3 agent_convert.py [--dry-run] [--quiet]
"""
import contextlib
import hashlib
import json
import os
import re
import sys
import tempfile
from pathlib import Path

try:
    import fcntl
except ImportError:      # Windows の Python
    fcntl = None
try:
    import tomllib
except ImportError:      # Python 3.10 以前
    tomllib = None

from agy_hook_bridge import behind_link, find_command, item

# 行がツール、列が種類。パスはホームからの相対。None は変換が要らないか、受け皿が無いもの。
#   root    このフォルダがある端末でだけ、そのツールの分を行う (Hermes は、hermes のコマンドが使う置き場で見る)
#   command 設定を書くのに使うコマンド。見つからない端末では、そのツールの分を行わない
#   skills  dir: symlink を並べる場所 / body_limit: SKILL.md の本文の上限 (バイト)
#           plugins_only: プラグインの skills だけを配る / file・listed_in: dir を読ませるため、その場所を 1 件足す設定
#   mcp     file・format・table: 書く場所 / transports: Claude Code の type ごとの、項目名の対応 / fixed: 足す固定の項目
#   agents  dir・format / models: Claude Code のモデルの段階からの対応 / inherit: 親のモデルを使う指定 (None は書かない)
#           tools: 使える道具の名前の対応 (None は制限できないので、道具を絞ったものは配らない) / reserved: 組み込みと重なる名前
#   hooks   登録する橋渡し
TOOLS = {
    "codex": {      # 0.177.4 で確認
        "root": ".codex",
        "skills": {"dir": ".agents/skills"},
        "mcp": {"file": ".codex/config.toml", "format": "toml", "table": "mcp_servers", "transports": {
            "stdio": {"command": "command", "args": "args", "env": "env", "cwd": "cwd"},
            "http": {"url": "url", "headers": "http_headers"}}},
        "agents": {"dir": ".codex/agents", "format": "toml", "inherit": None, "tools": None, "reserved": (),
                   "models": {"fable": "gpt-6.3-astra", "opus": "gpt-6.3-astra", "sonnet": "gpt-6.2-sol",
                              "haiku": "gpt-6-luna"}},
        "hooks": "codex_hook_bridge",
    },
    "agy": {        # 1.6.4 で確認
        "root": ".gemini/config",
        "skills": {"dir": ".gemini/config/skills", "body_limit": 24 * 1024},
        "mcp": {"file": ".gemini/config/mcp_config.json", "format": "json", "table": "mcpServers", "transports": {
            "stdio": {"command": "command", "args": "args", "env": "env", "cwd": "cwd"},
            "http": {"url": "url", "headers": "headers"}}},     # serverUrl は旧い書き方
        "agents": {"dir": ".gemini/config/agents", "format": "markdown", "inherit": "inherit",
                   "reserved": ("self", "browser", "research"),
                   "models": {"fable": "pro", "opus": "pro", "sonnet": "pro", "haiku": "flash"},
                   "tools": {"Read": ["read_file"], "Glob": ["read_file"], "Grep": ["read_file"],
                             "Edit": ["edit_file"], "MultiEdit": ["edit_file"], "Write": ["write_file"],
                             "Bash": ["run_command", "manage_task"],
                             "WebSearch": ["search_web"], "WebFetch": ["search_web"]}},
        "hooks": None,
    },
    "hermes": {     # 1.0.8 で確認
        "root": ".hermes",
        "command": "hermes",
        # ~/.claude/skills は、手で書いた external_dirs で Hermes が直接読む。リンク置き場はこのプログラムの持ち物
        "skills": {"dir": ".claude-spool/convert-skills/hermes", "plugins_only": True,
                   "file": ".hermes/config.yaml", "listed_in": "skills.external_dirs"},
        "mcp": {"file": ".hermes/config.yaml", "format": "hermes", "table": "mcp_servers", "transports": {
            "stdio": {"command": "command", "args": "args", "env": "env", "cwd": "cwd"},
            "http": {"url": "url", "headers": "headers"},
            "sse": {"url": "url", "headers": "headers"}}, "fixed": {"sse": {"transport": "sse"}}},
        "agents": None,
        "hooks": None,
    },
}

# skill をどのツールにも配らないプラグイン (「プラグイン@マーケットプレイス」の名前)。Claude Code から Codex や agy を呼ぶための
# 物で、呼ばれる側に配ると、自分自身を起動する指示になる。フックを動かさないプラグイン (agy_hook_bridge.py の SKIP_PLUGINS) は、
# 別の理由で決めた別の並び。片方に足しても、もう片方は変わらない。同期されたプラグインは、manifest の name と marketplaceName で照合する
SKIP_SKILL_PLUGINS = ("codex@openai-codex", "agy@agy-staff")
LOCK_WAIT = 60     # Hermes の設定のロックを待つ時間 (秒)。sender の時間切れ (300 秒) より十分短くする
NAME = re.compile(r"[A-Za-z0-9_-]+")


def mask(text):
    """同期されたプラグインの置き場所の名前 (アカウントの ID を含む) を伏せる。"""
    return re.sub(r"(plugins/synced/)[^/]+", r"\1*", text)


def digest(text):
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def sign(path):
    """台帳に書くパス。伏せた所の違いも分かるよう、伏せたときはハッシュを添える。"""
    return path if path is None or mask(path) == path else f"{mask(path)} {digest(path)}"


class SourceError(Exception):
    """正本か、書き換える先を読めない。"""


# ---------------------------------------------------------------- 読み書きの部品

def read_text(path, default):
    """ファイルを置いていなければ default。リンクが切れているときや、有るのに読めないときは SourceError。"""
    try:
        return Path(path).read_text(encoding="utf-8-sig")
    except FileNotFoundError:
        if behind_link(path):
            raise SourceError(f"リンク先が無い: {path}")
        return default
    except (OSError, ValueError) as e:
        raise SourceError(f"読めない: {path} ({e})")


def read_json(path, default):
    """ファイルが無いか空なら default。有るのに読めなければ SourceError。"""
    text = read_text(path, "")
    if not text.strip():
        return default
    try:
        data = json.loads(text)
    except ValueError as e:
        raise SourceError(f"JSON として読めない: {path} ({e})")
    if not isinstance(data, type(default)):
        raise SourceError(f"形が違う: {path}")
    return data


def keep_access(path, fd, tmp):
    """一時ファイルを、置き換える前のファイルと同じ相手だけが読めるようにする。できなければ OSError。

    持ち主・グループ・ACL を写す。前のファイルに ACL が無ければ (新しく作るときも)、フォルダから受け継いだ ACL を外す。
    """
    from agy_hook_bridge import has_acl
    old, new, name, acl = path.stat() if path.exists() else None, os.fstat(fd), "system.posix_acl_access", None
    if old and (old.st_uid, old.st_gid) != (new.st_uid, new.st_gid):
        os.fchown(fd, old.st_uid if old.st_uid != new.st_uid else -1, old.st_gid if old.st_gid != new.st_gid else -1)
    if hasattr(os, "listxattr"):
        if old and name in os.listxattr(path):
            acl = os.getxattr(path, name)
            os.setxattr(tmp, name, acl)
        elif name in os.listxattr(tmp):
            os.removexattr(tmp, name)
    wanted = has_acl(path) if old else False
    if wanted is None or (wanted and acl is None) or has_acl(tmp) is not wanted:
        raise OSError(f"ACL を保てないか、確かめられないので書かない: {path}")
    os.fchmod(fd, old.st_mode & 0o777 if old else 0o600)


def replace_text(path, text, before=None):
    """path の中身を一度に置き換える。リンクはリンク先を書き、読める相手を変えない。

    before (読んだときの中身。無かったなら空文字) と、置き換える直前の中身が違えば書かない。
    """
    path = Path(os.path.realpath(path))
    fd, tmp = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            keep_access(path, fd, tmp)
            fh.write(text)
        if before is not None and read_text(path, "") != before:
            raise SourceError(f"書き換えが重なったので次の回に行う: {path}")
        os.replace(tmp, path)
    except BaseException:
        os.unlink(tmp)
        raise


def toml_value(v):
    """文字列・真偽・整数・並び・表を TOML の 1 行の値にする (JSON の文字列は TOML の文字列としても読める)。"""
    if isinstance(v, dict):
        return "{ " + ", ".join(f"{json.dumps(k, ensure_ascii=False)} = {toml_value(x)}" for k, x in v.items()) + " }"
    if isinstance(v, list):
        return "[" + ", ".join(toml_value(x) for x in v) + "]"
    return json.dumps(v, ensure_ascii=False).replace("\x7f", "\\u007f")


def front_matter(text):
    """Markdown の先頭の YAML から、値を文字列か文字列の並びで返す。(項目, 本文)。読めない書き方は SourceError。

    読むのは「項目: 値」、引用符、> と | の複数行、[a, b] と「- a」の並び。値が別の項目の集まりのものは None。
    """
    m = re.match(r"---[ \t]*\r?\n(.*?)\r?\n---[ \t]*(?:\r?\n|$)(.*)", text, re.S)
    if not m:
        raise SourceError("先頭に --- で囲んだ項目が無い")

    def scalar(s):
        s = s.strip()
        if s[:1] == '"':
            q = re.match(r'("(?:[^"\\]|\\.)*")\s*(?:#.*)?$', s)
            try:
                return json.loads(q.group(1))
            except (AttributeError, ValueError):
                raise SourceError(f"読めない値: {s[:40]}")
        if s[:1] == "'":
            q = re.match(r"'((?:[^']|'')*)'\s*(?:#.*)?$", s)
            if not q:
                raise SourceError(f"読めない値: {s[:40]}")
            return q.group(1).replace("''", "'")
        return re.sub(r"\s+#.*$", "", s)

    out, lines, i = {}, m.group(1).splitlines(), 0
    while i < len(lines):
        line = lines[i]
        i += 1
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        k = re.match(r"([A-Za-z_][\w-]*):(?:[ \t]+(.*))?$", line)
        if not k:
            raise SourceError(f"読めない行: {line[:40]}")
        value, block = (k.group(2) or "").strip(), []
        while i < len(lines) and (not lines[i].strip() or lines[i][:1] in " \t" or
                                  (not value and re.match(r"-\s", lines[i]))):
            block.append(lines[i])
            i += 1
        fold = re.fullmatch(r"([|>])([+-]?)(?:\s+#.*)?", value)
        if fold:
            pad = min((len(b) - len(b.lstrip()) for b in block if b.strip()), default=0)
            body = "\n".join(b[pad:].rstrip() for b in block).strip("\n")
            if fold.group(1) == ">":
                body = re.sub(r"(?<!\n)\n(?!\n)", " ", body).replace("\n\n", "\n")
            out[k.group(1)] = body
        elif value.startswith("["):
            if not value.endswith("]"):
                raise SourceError(f"読めない値: {value[:40]}")
            out[k.group(1)] = [scalar(x) for x in value[1:-1].split(",") if x.strip()]
        elif value:
            # 字下げした続きの行は、空白でつないだ 1 つの値になる
            out[k.group(1)] = scalar(" ".join([value] + [b.strip() for b in block if b.strip()]))
        else:
            items = [b.strip() for b in block if b.strip()]
            listed = items and all(re.match(r"-\s+\S", x) and not re.match(r"-\s+[\w-]+:\s", x) for x in items)
            out[k.group(1)] = [scalar(x[1:]) for x in items] if listed else None if items else ""
    return out, m.group(2)


# ---------------------------------------------------------------- MCP の書き込み先

class JsonServers:
    """JSON のファイルの 1 つの項目に、サーバーが名前ごとに並ぶ形。"""

    def __init__(self, path, table):
        self.path, self.table = path, table

    def read(self):
        self.text = read_text(self.path, "")
        self.data = read_json(self.path, {})
        servers = self.data.get(self.table, {})
        if not isinstance(servers, dict):
            raise SourceError(f"{self.table} の形が違う: {self.path}")
        return dict(servers)

    def write(self, servers, _changed):
        data = dict(self.data, **{self.table: servers})
        replace_text(self.path, json.dumps(data, ensure_ascii=False, indent=2) + "\n", self.text)


class TomlServers:
    """TOML のファイルの [table.名前]。ほかの行 (コメントと並び) を変えないよう、文字のまま足し引きする。"""

    def __init__(self, path, table):
        self.path, self.table = path, table

    def read(self):
        if tomllib is None:
            raise SourceError("TOML を読むには Python 3.11 以上が要る")
        self.text = read_text(self.path, "")
        try:
            self.data = tomllib.loads(self.text)
        except ValueError as e:
            raise SourceError(f"TOML として読めない: {self.path} ({e})")
        return dict(self.data.get(self.table, {}))

    def write(self, servers, changed):
        lines = self.text.splitlines(keepends=True)
        for name in changed:
            own = re.compile(r"\s*\[\s*%s\s*\.\s*([\"']?)%s\1\s*[.\]]" % (re.escape(self.table), re.escape(name)))
            out, inside, tail = [], False, []
            for line in lines:
                if re.match(r"\s*\[", line):
                    if inside:
                        out += tail             # 次の見出しの前にあるコメントは、次の項目のもの
                    inside, tail = bool(own.match(line)), []
                if not inside:
                    out.append(line)
                elif line.strip() and not line.lstrip().startswith("#"):
                    tail = []
                else:
                    tail.append(line)
            lines = out + (tail if inside else [])
        text = "".join(lines)
        for name in changed:
            if name in servers:
                text = text.rstrip("\n") + "\n\n" if text.strip() else ""
                text += f"[{self.table}.{name}]\n"
                text += "".join(f"{k} = {toml_value(v)}\n" for k, v in servers[name].items())
        want = {k: v for k, v in self.data.items() if k != self.table}
        got = tomllib.loads(text)
        if {k: v for k, v in got.items() if k != self.table} != want or got.get(self.table, {}) != servers:
            raise SourceError(f"ほかの項目を変えずに書き換えられない: {self.path}")
        replace_text(self.path, text, self.text)


class HermesConfig:
    """Hermes の config.yaml。YAML を読む部品が標準の Python に無いので、hermes config で読み書きする。

    値は伏せない形 (--raw) で読む。付けないと鍵らしい値が「Bear...-000」のように伏せて返り、書いた値と照合できない。
    読んだ値と渡した値が画面やログに出ないよう、hermes の出力と例外の中身は、エラー文に入れない。
    """

    def __init__(self, path, table):
        import hermes_hook_bridge as bridge
        self.table, self.bridge = table, bridge
        self.exe, self.home = bridge.hermes_binary(), str(path.parent)
        if not self.exe:
            raise SourceError("hermes のコマンドが無い")

    def run(self, verb, key, *args):
        """(終了コード, 標準出力, 標準エラー)。後ろの 2 つは伏せていない値を含みうるので、どこにも書かない。"""
        try:
            p = self.bridge.run_hermes(self.exe, self.home, "config", verb, key, *args)
        except Exception as e:      # 時間切れなどの例外の文には、渡した値が入る。種類の名前だけを伝える
            raise SourceError(f"hermes config {verb} を動かせない: {key} ({type(e).__name__})") from None
        return p.returncode, p.stdout, p.stderr

    def get(self, key, default):
        code, out, err = self.run("get", key, "--json", "--raw")
        try:
            value = json.loads(out) if code == 0 else None
        except ValueError:
            code = code or "JSON でない答え"
        if code != 0:
            if "not set" in (err.strip() or out):
                return default
            # hermes config get は、--raw を付けなければ鍵らしい値を伏せる
            raise SourceError(f"Hermes の設定を読めない: {key} (終了コード {code}。"
                              f"hermes config get {key} で確かめる)")
        if value is None:
            return default
        if not isinstance(value, type(default)):
            raise SourceError(f"Hermes の設定の形が違う: {key}")
        return value

    def put(self, key, value, before):
        """before (前に読んだ値。無かったなら空) から変わっていなければ書き、読み直して確かめる。

        hermes config には、ロックや、前の値と比べてから書く手段が無い (1.0.8)。書く直前に読み直して、違えば書かない。
        書いた後に確かめるのは、設定を書けない入れ方の Hermes が、断っても終了コード 0 を返すため。
        """
        if self.get(key, type(before)()) != before:
            raise SourceError(f"書き換えが重なったので次の回に行う: Hermes の {key}")
        args = ("unset", key) if value is None else ("set", key, json.dumps(value, ensure_ascii=False))
        code = self.run(*args)[0]
        if code != 0:
            raise SourceError(f"Hermes の設定に書けない: {key} (終了コード {code})")
        got = self.get(key, type(value)() if value is not None else {})
        if got != (value if value is not None else {}):
            raise SourceError(f"Hermes の設定に書いた値が、読み直すと違う: {key}")

    def read(self):
        self.before = self.get(self.table, {})
        return dict(self.before)

    def write(self, servers, changed):
        for name in changed:
            self.put(f"{self.table}.{name}", servers.get(name), self.before.get(name, {}))


SERVERS = {"json": JsonServers, "toml": TomlServers, "hermes": HermesConfig}


# ---------------------------------------------------------------- 変換

class Convert:
    def __init__(self, home=None, dry_run=False):
        self.home = Path(home) if home else Path.home()
        self.dry_run = dry_run
        self.spool = self.home / ".claude-spool"
        self.state_path = self.spool / "convert-state.json"
        self.state = {}
        self.report = {"added": [], "updated": [], "removed": [], "kept": [], "warnings": [], "errors": []}
        self.missing_plugins = []       # 一覧にあるのにフォルダが無いプラグイン (名前, 置き場, 版の親フォルダか None)
        self.usable_plugins = {}        # フォルダのあるプラグイン {名前: ([置き場], {skill の名前})}

    def note(self, kind, line):
        line = mask(line)
        if line not in self.report[kind]:
            self.report[kind].append(line)

    # ---- 台帳 ----
    def save_state(self):
        if not self.dry_run:
            self.spool.mkdir(parents=True, exist_ok=True)
            replace_text(self.state_path, json.dumps(self.state, ensure_ascii=False, indent=2, sort_keys=True) + "\n")

    def ledger(self, kind, tool):
        return self.state.setdefault(kind, {}).setdefault(tool, {})

    @contextlib.contextmanager
    def lock(self):
        """SessionStart と定期実行の sender が重なっても、台帳を同時に書かない。"""
        if self.dry_run or not fcntl:
            yield
            return
        self.spool.mkdir(parents=True, exist_ok=True)
        with open(self.spool / ".agent_convert.lock", "w") as fh:
            fcntl.flock(fh, fcntl.LOCK_EX)
            yield

    def config_lock(self, tool):
        """Hermes の設定を読んでから書いて印を付けるまで、橋渡しの登録を待たせる。登録が続いていれば待つ。

        LOCK_WAIT 秒待っても終わらなければ OSError になり、その分は次の回に行う。ほかのツールはロックが要らない。
        """
        if tool != "hermes" or self.dry_run:
            return contextlib.nullcontext()
        import hermes_hook_bridge as bridge
        return bridge.config_lock(str(self.hermes[0].parent), LOCK_WAIT)

    def run(self):
        with self.lock():
            try:
                self.state = read_json(self.state_path, {})
            except SourceError as e:
                # 台帳が無いまま進めると、自分が書いた物を手で書かれた物と取り違える
                self.note("errors", f"台帳: {e}")
                return self.report
            before = json.dumps(self.state, sort_keys=True)
            for kind, source, apply in (("skills", self.skills_source, self.apply_skills),
                                        ("mcp", self.mcp_source, self.apply_mcp),
                                        ("agents", self.agents_source, self.apply_agents),
                                        ("hooks", dict, self.apply_hooks)):
                try:
                    items = source()
                except Exception as e:          # 1 つの種類の正本が思わぬ形でも、ほかの種類を止めない
                    self.note("errors", f"{kind}: {e}" if isinstance(e, (SourceError, OSError))
                              else f"{kind}: 正本の形が違う ({e!r})")
                    continue
                if items is None:
                    continue
                for tool, spec in TOOLS.items():
                    if not spec[kind]:
                        continue
                    try:
                        root = self.home / spec["root"]
                        if tool == "hermes":
                            # ロックを待つ間にプロファイルが切り替わっても、ロックした所に書くよう、ここで 1 回だけ決める
                            self.hermes = self.hermes_place(tool, spec[kind])
                            root = self.hermes[0].parent
                        if not root.is_dir() or "command" in spec and \
                                not find_command(spec["command"], self.home, use_path=True):
                            continue
                        with self.config_lock(tool):
                            apply(tool, spec[kind], items)
                    except Exception as e:      # 1 つのツールの失敗で、ほかのツールの分を止めない
                        self.note("errors", f"{kind}/{tool}: {e}" if isinstance(e, (SourceError, OSError))
                                  else f"{kind}/{tool}: {e!r}")
            if json.dumps(self.state, sort_keys=True) != before:
                try:
                    self.save_state()
                except (SourceError, OSError) as e:
                    self.note("errors", f"台帳: {e}")
        return self.report

    def plan(self, label, name, mine, have, want, todo=None):
        """1 つの物をどうするか: "added" / "updated" / "removed" / None (そのまま)。

        have はいまある物、want は置きたい物 (無ければ None)、mine は台帳。todo は、書く前に控えた書く予定の物。
        前の回に書いた直後に止まっていれば、いまある物が todo と同じになるので、自分の物として台帳に入れる。
        """
        planned = (todo or {}).pop(name, None)
        if have is not None and have == planned:
            mine[name] = have
        if have is not None and have != mine.get(name):
            mine.pop(name, None)
            if want is not None and have != want:
                self.note("kept", f"{label} は手で書かれた物か、後で変えられた物なので触れない")
            return None
        if want is None:
            if have is None:
                mine.pop(name, None)
                return None
            return "removed"
        return None if have == want else "updated" if have is not None else "added"

    def stamp(self, path, want):
        """設定ファイルと置きたい物の印。前の回と同じなら、読むのにコマンドを起こすツールを起こさずに済む。"""
        if not path.exists():
            return None
        st = path.stat()
        return hashlib.sha256(json.dumps([st.st_mtime_ns, st.st_size, want], sort_keys=True).encode()).hexdigest()

    def hermes_place(self, tool, spec):
        """hermes のコマンドがいま使う config.yaml と、台帳の見出し。見出しは選ばれているプロファイルごとに分ける。"""
        import hermes_hook_bridge as bridge
        home = Path(bridge.hermes_home(for_command=True))
        default = self.home / spec["file"]
        return home / default.name, tool if home == default.parent else f"{tool}:{home}"

    # ---- skills ----
    def skill_dirs(self, root):
        return {d.name: d for d in sorted(root.iterdir())
                if not d.name.startswith(".") and (d / "SKILL.md").is_file()}

    def plugin_roots(self):
        """有効なプラグインの置き場所を (プラグイン名, フォルダ) で返す。"""
        settings = read_json(self.home / ".claude" / "settings.json", {})
        enabled = item(settings, "enabledPlugins", dict)    # 形が違うのを空とみなすと、配った物を外してしまう
        installed = read_json(self.home / ".claude" / "plugins" / "installed_plugins.json", {})
        plugins = item(installed, "plugins", dict)
        for name in sorted(plugins):
            if enabled.get(name) is not True:
                continue
            for entry in item(plugins, name, list):
                if entry.get("scope") == "user" and entry.get("installPath"):
                    yield name, Path(entry["installPath"])

    def synced_plugin_roots(self):
        """claude.ai から同期され、適用されているプラグインの置き場所を (プラグイン名, フォルダ) で返す。"""
        root = self.home / ".claude" / "plugins" / "synced"
        if not root.is_dir() and (os.path.lexists(root) or behind_link(root)):
            raise SourceError(f"フォルダとして読めない: {root}")
        for base in sorted(root.iterdir()) if root.is_dir() else ():
            path = base / "manifest.json"
            if base.name.startswith(".") or not os.path.lexists(path):
                continue
            data = read_json(path, {})
            applied, plugins = data.get("appliedListIds"), data.get("plugins")
            if not isinstance(applied, list) or not isinstance(plugins, list) or \
                    not all(isinstance(p, dict) for p in plugins):
                raise SourceError(f"形が違う: {path}")
            for p in plugins:
                if p.get("pluginId") not in applied:
                    continue
                name = p.get("name")
                if not isinstance(name, str) or not NAME.fullmatch(name):
                    raise SourceError(f"プラグインの名前を読めない: {path}")
                # 端末で入れたプラグインと同じ形の名前にする (同じプラグインかどうかを、この名前で比べる)
                market = p.get("marketplaceName")
                yield f"{name}@{market}" if market else name, base / name

    def skills_source(self):
        """配る skill を {名前: フォルダ} で返す。同じ名前は ~/.claude/skills、先に読んだプラグインの順に優先。

        SKIP_SKILL_PLUGINS の分は、同じ名前の優先にも加えない。決まって起きることなので kept には出さない。
        """
        root = self.home / ".claude" / "skills"
        if not root.is_dir():
            raise SourceError(f"フォルダが無い: {root}")
        items = self.skill_dirs(root.resolve())
        cache = self.home / ".claude" / "plugins" / "cache"
        roots = [r for r in (*self.plugin_roots(), *self.synced_plugin_roots()) if r[0] not in SKIP_SKILL_PLUGINS]
        there = {path: path.is_dir() for _, path in roots}
        order = []
        for plugin, path in roots:
            if there[path]:
                order.append((plugin, path))
                continue
            # 一時的に無いだけかもしれないので、前に配った分は残す (apply_skills)
            self.note("kept", f"skills: プラグイン {plugin} のフォルダが無いので、その分は配らない: {path}")
            # 置き場は cache/マーケットプレイス/プラグイン/版。版だけが変わって無くなったときも、前の版の分を残す
            versioned = cache in path.parents and len(path.relative_to(cache).parts) == 3
            self.missing_plugins.append((plugin, path, path.parent if versioned else None))
            # 同じプラグインの使えるフォルダを、無くなったフォルダの順番で読む。後の順番のままだと、間にある別のプラグインの
            # 同じ名前の skill に付け替わる
            order += [r for r in roots if r[0] == plugin and there[r[1]]]
        for plugin, path in dict.fromkeys(order):
            folders, names = self.usable_plugins.setdefault(plugin, ([], set()))
            folders.append(path)
            if not (path / "skills").is_dir():
                continue
            for name, d in self.skill_dirs(path / "skills").items():
                names.add(name)
                if name in items:
                    self.note("kept", f"skills: {plugin} の {name} は同じ名前があるので配らない")
                else:
                    items[name] = d
        self.warn_missing()
        return items

    def warn_missing(self):
        """フォルダの無いプラグインを、初めて見つけた回だけ知らせる。台帳に控え、フォルダが戻ったら控えを消す。"""
        told, now = self.state.get("missing_plugins", {}), {}
        for plugin, path, _ in self.missing_plugins:
            now[sign(str(path))] = plugin
            if sign(str(path)) not in told:
                self.note("warnings", f"skills: プラグイン {plugin} のフォルダが無いので、その分を配れない: {path}")
        if now:
            self.state["missing_plugins"] = now
        else:
            self.state.pop("missing_plugins", None)

    def apply_skills(self, tool, spec, items):
        base, mine, todo = self.home / spec["dir"], self.ledger("skills", tool), self.ledger("skills_todo", tool)
        source, there = (self.home / ".claude" / "skills").resolve(), base.resolve()
        if there == source or source in there.parents:      # 正本の中にリンクを作り、次の回にそれを正本として読んでしまう
            self.note("kept", f"skills/{tool}: 配る先の ~/{spec['dir']} が正本の ~/.claude/skills の中を指すので配らない")
            return
        # 台帳に書くのも比べるのも、伏せた形 (sign) で行う
        own = {n for n, d in items.items() if d.parent == source}       # 自作の skill。下で絞る前に控える
        if spec.get("plugins_only"):
            items = {n: d for n, d in items.items() if n not in own}

        def from_missing(name):
            """フォルダの無いプラグインから前に配り、いまは同じプラグインのほかのフォルダからも取れない skill か。"""
            # 前の回が書いた直後に止まっていると、いまのリンクは mine でなく todo と同じになる。どちらでもなければ両方を見る
            link, known = base / name, [x for x in (mine.get(name), todo.get(name)) if x]
            now = sign(os.readlink(link)) if link.is_symlink() else None
            for was in [now] if now in known else known:
                for plugin, path, versions in self.missing_plugins:
                    folders, names = self.usable_plugins.get(plugin, ((), ()))
                    if name in names:
                        continue
                    if was == sign(str(path / "skills" / name)):    # 伏せた台帳とも、ハッシュまで比べる
                        return True
                    if versions and was.startswith(str(versions) + os.sep) and \
                            not any(was.startswith(str(f) + os.sep) for f in folders):
                        return True
            return False

        # 消さずに残す分。ほかのプラグインの同じ名前では置き換えない (自作の skill だけが優先。自作を直接読む Hermes では、
        # リンクを残すと同じ名前が 2 つになり、どちらも読み込めないので外す)
        held = {n for n in set(mine) | set(todo) if from_missing(n) and n not in own}
        for name in sorted((set(mine) | set(items) | set(todo)) - held):
            link, label = base / name, f"skills/{tool}: {name}"
            target = str(items[name]) if name in items else None
            want = sign(target)
            look = lambda: sign(os.readlink(link) if link.is_symlink() else "") if os.path.lexists(link) else None
            have = look()
            if want and "body_limit" in spec:
                try:        # 知らせるだけの検査。読めなくても、UTF-8 でなくても、配るのは止めない
                    size = len(re.sub(rb"\A(?:\xef\xbb\xbf)?---\r?\n.*?\n---\r?\n", b"",
                                      (items[name] / "SKILL.md").read_bytes(), flags=re.S))
                except OSError:
                    size = 0
                if size > spec["body_limit"]:
                    self.note("kept", f"{label} の本文は {size} バイトで、{tool} の上限 {spec['body_limit']} を超える")
            what = self.plan(label, name, mine, have, want, todo)
            if not what:
                continue
            if self.dry_run:
                self.note(what, label)
                continue
            if want is not None:
                base.mkdir(parents=True, exist_ok=True)
                todo[name] = want       # 途中で止まっても自分の物と分かるよう、作る前に控える
                self.save_state()
            if look() != have:          # 見た後に利用者が変えた。もう自分の物ではない
                mine.pop(name, None)
                todo.pop(name, None)
                self.note("kept", f"{label} は書き換える直前に変えられたので触れない")
                continue
            if have is not None:
                link.unlink()
            if want is None:
                del mine[name]
            else:
                link.symlink_to(target, target_is_directory=True)
                mine[name] = todo.pop(name)
            self.note(what, label)
        if "listed_in" in spec:
            self.list_skill_dir(tool, spec, bool(items or held))

    def list_skill_dir(self, tool, spec, wanted):
        """skill の置き場所を、ツールの設定の並びの末尾に 1 件足す。配る skill が無くなれば、足した 1 件だけを外す。"""
        path, place = self.hermes
        key, entry, mine = spec["listed_in"], "~/" + spec["dir"], self.ledger("skill_dirs", place)
        if not wanted and not mine:
            return
        want = entry if wanted else None
        seen, stamp = self.state.setdefault("skill_dirs_seen", {}), self.stamp(path, want)
        if stamp and seen.get(place) == stamp:
            return
        store = HermesConfig(path, None)
        listed, label = store.get(key, []), f"skills/{tool}: {key} の {entry}"
        what = self.plan(label, key, mine, entry if entry in listed else None, want)
        if what and any(x != entry for x in listed) and any(
                "${" in x for x in read_text(path, "").splitlines() if not x.lstrip().startswith("#")):
            # hermes config は変数を展開した値を返す。並びごと書き戻すと、利用者の書いた変数が消える
            self.note("errors", f"{label}: Hermes の設定に ${{変数}} があるので、自動では書き換えない。"
                                f"手で{'足す' if want else '外す'}")
            return
        if what:
            self.note(what, label)
        if self.dry_run:
            return
        if what == "added":
            mine[key] = entry
            self.save_state()           # 途中で止まっても自分の物と分かるよう、書く前に台帳へ書く
            store.put(key, listed + [entry], listed)
        elif what == "removed":
            store.put(key, [x for x in listed if x != entry], listed)
            del mine[key]
        seen[place] =self.stamp(path, want)

    # ---- MCP ----
    def mcp_source(self):
        """正本のサーバーを {名前: 項目} で返す。ファイルが無い (まだ配られていない) ときは None。"""
        path = (self.home / ".claude" / "skills").resolve().parent / "mcp.json"
        if not path.is_file():
            return None
        servers = read_json(path, {}).get("mcpServers")
        if not isinstance(servers, dict) or not all(isinstance(x, dict) for x in servers.values()):
            raise SourceError(f"mcpServers の形が違う: {path}")
        out, self.mcp_broken = {}, set()
        for name, entry in servers.items():
            entry = self.expand_home(entry)
            if not NAME.fullmatch(name):
                self.note("kept", f"mcp: {name} は名前に使えない文字があるので配らない")
            elif self.server_problem(entry):
                self.mcp_broken.add(name)       # 書き間違いで、正本から消したのではない。配った物は残す
                self.note("kept", f"mcp: {name} の {self.server_problem(entry)} が無いか形が違うので配らない")
            elif "${" in json.dumps(entry):
                self.note("kept", f"mcp: {name} は ${{変数}} を使っているので配らない")
            elif entry.get("command") and not find_command(entry["command"], self.home):
                self.note("kept", f"mcp: {name} のコマンドがこの端末に無いので書かない: {entry['command']}")
            else:
                if entry.get("command"):
                    entry["command"] = find_command(entry["command"], self.home)
                out[name] = entry
        return out

    def server_problem(self, entry):
        """正本の 1 項目の、形が違う項目の名前。壊れた項目を配ると、ツールが設定の全体を読めなくなることがある。"""
        def table(v):
            return isinstance(v, dict) and all(isinstance(x, str) for x in v.values())
        kind = entry.get("type", "stdio" if "command" in entry else "http")
        need = "command" if kind == "stdio" else "url"
        args = entry.get("args", [])
        checks = {"type": isinstance(kind, str), need: isinstance(entry.get(need), str) and entry[need].strip(),
                  "args": isinstance(args, list) and all(isinstance(x, str) for x in args),
                  "env": table(entry.get("env", {})), "headers": table(entry.get("headers", {})),
                  "cwd": isinstance(entry.get("cwd", ""), str)}
        return "・".join(k for k, ok in checks.items() if not ok)

    def expand_home(self, v):
        """$HOME を展開する。null の項目は「書いていない」のと同じなので除く (TOML には null が無い)。"""
        if isinstance(v, str):
            return re.sub(r"\$\{HOME\}|\$HOME(?![A-Za-z0-9_])", lambda m: str(self.home), v)
        if isinstance(v, list):
            return [self.expand_home(x) for x in v if x is not None]
        if isinstance(v, dict):
            return {k: self.expand_home(x) for k, x in v.items() if x is not None}
        return v

    def server_for(self, label, spec, entry):
        """正本の 1 項目を、そのツールの項目名に直す。直せなければ None。"""
        kind = entry.get("type") or ("stdio" if entry.get("command") else "http")
        keys = spec["transports"].get("http" if kind == "streamable-http" else kind)
        if keys is None:
            self.note("kept", f"{label} は {kind} の接続を使えないので配らない")
            return None
        left = [k for k in entry if k != "type" and k not in keys]
        if left:
            self.note("kept", f"{label} の {'・'.join(left)} は対応する項目が無いので書かない")
        out = {keys[k]: v for k, v in entry.items() if k in keys and v not in ({}, [])}
        return {**out, **spec.get("fixed", {}).get(kind, {})}

    def apply_mcp(self, tool, spec, items):
        hermes = spec["format"] == "hermes"
        path, place = self.hermes if hermes else (self.home / spec["file"], tool)
        mine, todo = self.ledger("mcp", place), self.ledger("mcp_todo", place)
        want = {n: self.server_for(f"mcp/{tool}: {n}", spec, e) for n, e in items.items()}
        want = {n: e for n, e in want.items() if e is not None}
        if not want and not mine and not todo:
            return
        # 読むのにコマンドを起こすツールは、前の回から正本も設定も変わっていなければ読まない。
        # 形の壊れた項目は want に無いので、正本から消した項目と見分けられるよう、名前を印に入れる
        seen, sign = self.state.setdefault("mcp_seen", {}), [want, sorted(self.mcp_broken)]
        stamp = self.stamp(path, sign) if hermes else None
        if stamp and seen.get(place) == stamp:
            return
        store = SERVERS[spec["format"]](path, spec["table"])
        servers, changed = store.read(), []
        for name in sorted((set(mine) | set(want) | set(todo)) - self.mcp_broken):
            what = self.plan(f"mcp/{tool}: {name}", name, mine, servers.get(name), want.get(name), todo)
            if not what:
                continue
            self.note(what, f"mcp/{tool}: {name}")
            changed.append(name)
            if want.get(name) is None:
                servers.pop(name, None)
            else:
                servers[name] = want[name]
        if self.dry_run:
            return
        if changed:
            # 書く前に、書く予定を控える。一部だけ書けて止まっても、次の回にどれが書けたかを照合できる
            todo.update({name: servers[name] for name in changed if name in servers})
            self.save_state()
            store.write(servers, changed)
            for name in changed:
                if name in servers:
                    mine[name] = todo.pop(name)
                else:
                    mine.pop(name, None)
        if hermes:
            seen[place] = self.stamp(path, sign)

    # ---- サブエージェント ----
    def agents_source(self):
        """サブエージェントを {名前: (項目, 本文)} で返す。

        読めないファイルがあれば agents_unread を立てる。どの名前の分か決められない (名前はファイルの中に書いてある) ので、
        その回は前に書いた物を外さない。
        """
        root, out = self.home / ".claude" / "agents", {}
        self.agents_unread = False
        if not root.is_dir() and (os.path.lexists(root) or behind_link(root)):
            raise SourceError(f"フォルダとして読めない: {root}")        # リンク先が無いなど。空とは区別する
        for path in sorted(p for p in root.iterdir() if p.suffix == ".md") if root.is_dir() else ():
            try:
                meta, body = front_matter(read_text(path, ""))
            except SourceError as e:
                self.note("errors", f"agents: {path.name}: {e}")
                self.agents_unread = True
                continue
            name = meta.get("name") or path.stem
            if not isinstance(name, str) or not NAME.fullmatch(name) or not isinstance(meta.get("description"), str):
                self.note("errors", f"agents: {path.name}: name か description を読めない")
                self.agents_unread = True
            else:
                out[name] = (meta, body.strip() + "\n")
        return out

    def agent_text(self, label, spec, name, meta, body):
        """1 つのサブエージェントを、そのツールの書式の文字列にする。配らない物は None (前に配った分も外す)。

        使ってよい道具を読めなければ SourceError (その回は何も変えない)。
        """
        limits = [k for k in ("permissionMode", "hooks") if k in meta]
        if limits:      # 外して配ると、計画だけの係が書き込めたり、専用のフックで止めていたことが通ったりする
            self.note("kept", f"{label} の {'・'.join(limits)} は、このツールでは再現できないので配らない")
            return None
        model = str(meta.get("model") or "inherit")
        tier = next((t for t in spec["models"] if t in model.lower()), None)
        if tier is None and model != "inherit":
            self.note("kept", f"{label} のモデル {model} は対応が無いので、親のモデルを使う")
        value = spec["models"][tier] if tier else spec["inherit"]
        out = {"name": name, "description": meta["description"]}
        if value:
            out["model"] = value
        handled = {"name", "description", "model", "color", "tools", "disallowedTools"}
        tools = self.agent_tools(label, spec["tools"], meta)
        if tools is None:
            return None
        if spec["tools"] is not None:
            out.update(subagent=True, mainAgent=False, tools=tools)
        left = [k for k in meta if k not in handled]
        if left:
            self.note("kept", f"{label} の {'・'.join(left)} は対応する項目が無いので書かない")
        if spec["format"] == "toml":
            out["developer_instructions"] = body
            return "".join(f"{k} = {toml_value(v)}\n" for k, v in out.items())
        # JSON の値は、そのまま YAML の値として読める
        return "---\n" + "".join(f"{k}: {json.dumps(v, ensure_ascii=False)}\n" for k, v in out.items()) + "---\n\n" + body

    def agent_tools(self, label, table, meta):
        def names(key):
            v = meta.get(key)
            return [x.strip() for x in (v.split(",") if isinstance(v, str) else v or []) if x.strip()]
        allowed = names("tools")
        unread = [k for k in ("tools", "disallowedTools") if k in meta and meta[k] is None]
        if "tools" in meta and not allowed and not unread:
            unread = ["tools"]          # 書いてあるのに空。全部を渡す意味とは限らない
        if unread:      # 書きかけなど。絞らないつもりとも限らないので、配らず、前に配った物も変えない
            raise SourceError(f"{'・'.join(unread)} を読めないので、この回は何も変えない")
        if table is None:       # 道具を絞れないツール。絞ったものを配ると、読むだけの係が書き込みも実行もできてしまう
            if (allowed and "*" not in allowed) or names("disallowedTools"):
                self.note("kept", f"{label} は使える道具を絞ってあり、このツールでは絞れないので配らない")
                return None
            return []
        # tools が無いのは「全部使える」の意味。省くと agy は読むだけの道具しか渡さないので、全部を書く
        wanted = list(table) if not allowed or "*" in allowed else allowed
        # 違う名前が同じ道具に対応する (Read と Grep など) ので、禁止は対応先で引く。「Bash(rm *)」のような一部だけの
        # 禁止は表せないので、その道具ごと渡さない
        names_denied = {t.split("(")[0].strip() for t in names("disallowedTools")}
        denied = {x for t in (table if "*" in names_denied else names_denied) for x in table.get(t, ())}
        missing = [t for t in allowed if t != "*" and t not in table]
        if missing:
            self.note("kept", f"{label} の道具 {'・'.join(missing)} は対応する道具が無いので渡さない")
        return list(dict.fromkeys(x for t in wanted if t in table for x in table[t] if x not in denied))

    def apply_agents(self, tool, spec, items):
        mine, todo = self.ledger("agents", tool), self.ledger("agents_todo", tool)
        for name in sorted(set(mine) | set(items) | set(todo)):
            if name not in items and self.agents_unread:
                continue
            label = f"agents/{tool}: {name}"
            try:
                self.apply_agent(tool, spec, label, name, items.get(name), mine, todo)
            except Exception as e:      # 1 つを読めなくても・書けなくても、ほかの名前の分を止めない
                self.note("errors", f"{label}: {e}" if isinstance(e, (SourceError, OSError)) else f"{label}: {e!r}")

    def apply_agent(self, tool, spec, label, name, source, mine, todo):
        base = self.home / spec["dir"]
        path, text = base / (name + (".toml" if spec["format"] == "toml" else ".md")), None
        if source and name in spec["reserved"]:
            self.note("kept", f"{label} は組み込みと同じ名前なので配らない")
        elif source:
            text = self.agent_text(label, spec, name, *source)
        # 切れたリンクは自分の書いた物ではない。空の物として扱えば、触れずに残る
        before = "" if path.is_symlink() and not path.exists() else read_text(path, "")
        have = digest(before) if os.path.lexists(path) else None
        want = digest(text) if text is not None else None
        what = self.plan(label, name, mine, have, want, todo)
        if not what:
            return
        if want is None and not self.dry_run:
            if read_text(path, "") != before:       # 読んだ後に利用者が書き換えた。もう自分の物ではない
                del mine[name]
                self.note("kept", f"{label} は消す直前に変えられたので触れない")
                return
            path.unlink()
            del mine[name]
        self.note(what, label)
        if self.dry_run or want is None:
            return
        base.mkdir(parents=True, exist_ok=True)
        todo[name] = want           # 書いた直後に止まっても自分の物と分かるよう、書く前に控える
        self.save_state()
        replace_text(path, text, before)
        mine[name] = todo.pop(name)
        self.save_state()

    # ---- フック ----
    def manifest_blocks(self, tool):
        """設定リポジトリの hooks-manifest.json と hooks_apply.py のために橋渡しを登録しない理由。登録してよければ空。

        このツール向けの項目が、manifest か、hooks_apply.py が書いた先の hooks.json に残っている間に登録すると、
        同じフックが 2 回動く。manifest から外しても、hooks_apply.py が次に動くまでは hooks.json に残る。
        manifest を置いていない端末では、hooks_apply.py は何も書かないので、項目が無いのと同じに扱う。
        """
        skills = self.home / ".claude" / "skills"
        script = skills.resolve().parent / "hooks" / "hooks_apply.py"
        # hooks_apply.py と同じ決め方: 環境変数か、hooks_apply.py の実体の隣
        path = Path(os.environ.get("HOOKS_MANIFEST") or script.resolve().parent / "hooks-manifest.json")
        # そこへ至るリンクが切れていれば、置いていないとは言えない。読めない物として扱う
        placed = os.path.lexists(path) or any(not p.exists() and behind_link(p) for p in (path, script, skills))
        try:
            hooks = read_json(path, {}).get("hooks") if placed else []
            if not isinstance(hooks, list):
                return "hooks-manifest.json を読めない"
            left = any(tool in h.get("targets", []) for h in hooks)
        except (SourceError, AttributeError, TypeError):
            return "hooks-manifest.json を読めない"
        if left:
            return f"hooks-manifest.json に {tool} 向けの項目が残っている"
        try:        # hooks_apply.py の控え。書いた項目の [イベント, コマンド] がツールごとに並ぶ
            state = self.home / ".claude" / "hooks-manifest-state.json"
            never = not placed and not os.path.lexists(state)       # hooks_apply.py が一度も書いていない端末
            record = [] if never else read_json(state, {})[tool]
            wrote = {(event, command) for event, command in record}
            now = read_json(self.home / TOOLS[tool]["root"] / "hooks.json", {}).get("hooks") or {}
            there = {(event, h.get("command")) for event, groups in now.items() for g in groups for h in g["hooks"]}
        except (SourceError, AttributeError, KeyError, TypeError, ValueError):
            return "hooks_apply.py の書いた項目が hooks.json から消えたことを確かめられない"
        # 控えが作り直されていても分かるよう、hooks_apply.py が作るスクリプトの名前も見る
        if wrote & there or any("/manifest_wrap_" in str(command) for _, command in there):
            return "hooks_apply.py の書いた項目が hooks.json に残っている"
        return ""

    def apply_hooks(self, tool, module, _items):
        bridge, root = __import__(module), str(self.home / TOOLS[tool]["root"])
        reason = self.manifest_blocks(tool)
        if reason:
            there = bridge.is_registered(root)
            if there is None:
                self.note("errors", f"hooks/{tool}: {reason}。hooks.json を読めず、橋渡しが登録済みかは分からない")
            elif there and "残っている" in reason:
                # 橋渡しを外すと、並びが変わって Codex で信頼し直しになる。外さずに知らせる
                self.note("errors", f"hooks/{tool}: 橋渡しが登録済みなのに {reason}。同じフックが 2 回動く。" + (
                    f"manifest から {tool} 向けの項目を外す" if reason.startswith("hooks-manifest.json")
                    else "次に hooks_apply.py が動くと消える"))
            else:
                self.note("kept", f"hooks/{tool}: {reason}ので、橋渡しを{'登録済みのまま変えない' if there else '登録しない'}")
            return
        got = bridge.register(root, dry_run=self.dry_run, wait=10)
        if got == "written":
            self.note("added", f"hooks/{tool}: 橋渡し (Codex の /hooks で信頼するまで動かない)")
        elif got == "skipped":
            self.note("errors", f"hooks/{tool}: 橋渡しを登録できない")


def convert(home=None, dry_run=False):
    return Convert(home, dry_run).run()


def main():
    dry = "--dry-run" in sys.argv
    report = convert(dry_run=dry)
    if "--quiet" not in sys.argv:
        print("agent_convert%s: 追加 %d・更新 %d・削除 %d" % (
            "(dry-run)" if dry else "", *(len(report[k]) for k in ("added", "updated", "removed"))))
        for k in ("added", "updated", "removed", "kept"):
            for line in report[k]:
                print(f"  {k}: {line}")
    for line in report["warnings"]:     # 失敗ではないので、終了コードは変えない
        print(f"WARN: agent_convert: {line}", file=sys.stderr)
    for line in report["errors"]:
        print(f"agent_convert: {line}", file=sys.stderr)
    return 1 if report["errors"] else 0


if __name__ == "__main__":
    sys.exit(main())
