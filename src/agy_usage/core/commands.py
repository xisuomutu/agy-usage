"""命令主程序提取、包装器剥离与截断（纯 Python 3.12 标准库）。

同时支持 Unix Bash 与 Windows PowerShell 双语法的命令解析：
- 引号/转义/注释（# 与 <#...#>）/heredoc 与 PowerShell here-string（@'...'@ / @"..."@）
- 多段语句切分（; && || | \\n）
- 最多 32 步剥离重定向、cd / Set-Location / sl、环境变量赋值、Bash wrappers 与 PowerShell & / . 调用符
- 路径末段提取并去除 .exe / .cmd / .bat 后缀归一化
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Literal

from ..contracts import MAX_COMMAND_CHARS

CommandDialect = Literal["bash", "pwsh"]

PROGRAM_SCAN_CHARS = MAX_COMMAND_CHARS
_MAX_STRIP_STEPS = 32

BASH_WRAPPERS: frozenset[str] = frozenset(
    {
        "env",
        "sudo",
        "doas",
        "command",
        "exec",
        "time",
        "nohup",
        "nice",
        "stdbuf",
        "timeout",
        "caffeinate",
        "noglob",
        "nocorrect",
    }
)

WRAPPER_VALUE_FLAGS: dict[str, frozenset[str]] = {
    "env": frozenset({"-u", "--unset", "-C", "--chdir", "-S", "--split-string"}),
    "sudo": frozenset(
        {
            "-u",
            "--user",
            "-g",
            "--group",
            "-p",
            "--prompt",
            "-C",
            "--close-from",
            "-D",
            "--chdir",
            "-h",
            "--host",
            "-r",
            "--role",
            "-t",
            "--type",
            "-U",
            "--other-user",
            "-R",
            "--chroot",
        }
    ),
    "doas": frozenset({"-u", "-C"}),
    "nice": frozenset({"-n", "--adjustment"}),
    "time": frozenset({"-f", "--format", "-o", "--output"}),
    "timeout": frozenset({"-s", "--signal", "-k", "--kill-after"}),
    "stdbuf": frozenset({"-i", "--input", "-o", "--output", "-e", "--error"}),
    "caffeinate": frozenset({"-t", "-w"}),
    "exec": frozenset({"-a"}),
}

WRAPPER_VALUE_LETTERS: dict[str, frozenset[str]] = {
    "sudo": frozenset({"u", "g", "p", "C", "D", "h", "r", "t", "U", "R"}),
    "doas": frozenset({"u", "C"}),
    "env": frozenset({"u", "C", "S"}),
    "nice": frozenset({"n"}),
    "timeout": frozenset({"s", "k"}),
    "stdbuf": frozenset({"i", "o", "e"}),
    "caffeinate": frozenset({"t", "w"}),
    "exec": frozenset({"a"}),
}

BASH_HEADS: frozenset[str] = frozenset(
    {
        "[",
        "[[",
        "for",
        "if",
        "while",
        "until",
        "case",
        "do",
        "then",
        "else",
        "elif",
        "function",
        "select",
        "coproc",
        "done",
        "fi",
        "esac",
    }
)

BASH_DECLARATIONS: frozenset[str] = frozenset(
    {"export", "local", "declare", "readonly", "typeset"}
)

PWSH_HEADS: frozenset[str] = frozenset(
    {
        "if",
        "elseif",
        "else",
        "for",
        "foreach",
        "while",
        "do",
        "switch",
        "function",
        "filter",
        "param",
        "begin",
        "process",
        "end",
        "try",
        "catch",
        "finally",
        "trap",
        "return",
        "throw",
        "break",
        "continue",
        "using",
        "class",
        "enum",
    }
)

_RE_EXE_SUFFIX = re.compile(r"\.(?:exe|cmd|bat)$", re.IGNORECASE)
_RE_BASH_ESCAPED_IN_DQUOTE = re.compile(r'[\\$`"\n]')
_RE_ASSIGNMENT_HEAD = re.compile(r"^([A-Za-z_][A-Za-z0-9_]*)\+?=")
_RE_REDIRECTION = re.compile(r"^\s*(?:&>|[0-9]*[<>]+&?)\s*")
_RE_BASH_CD = re.compile(r"^cd[ \t]+")
_RE_BASH_CD_FLAG = re.compile(r"^(?:-[PL@e]+|--)[ \t]+")
_RE_BASH_CD_SEP = re.compile(r"^[ \t]*(?:&&|;|\r?\n)[ \t]*")
_RE_PWSH_CD = re.compile(r"^(?:cd|Set-Location|sl)\b[ \t]*", re.IGNORECASE)
_RE_PWSH_CD_FLAG = re.compile(r"^-(?:Path|LiteralPath)[ \t]+|^-[A-Z]+[ \t]*", re.IGNORECASE)
_RE_PWSH_CD_SEP = re.compile(r"^[ \t]*(?:;|&&|\r?\n)[ \t]*")
_RE_COMMAND_V = re.compile(r"^\s+-[A-Za-z]*[vV][A-Za-z]*\b")
_RE_WRAPPER_FLAG = re.compile(r"^(-{1,2}[A-Za-z0-9][A-Za-z0-9_-]*)(?:=[^\s]+)?")
_RE_BASH_SIMPLE_VAR = re.compile(r"^\$([A-Za-z_][A-Za-z0-9_]*)$")
_RE_BASH_BRACED_VAR = re.compile(r"^\$\{([A-Za-z_][A-Za-z0-9_]*)\}$")
_RE_BASH_PREFIX_VAR = re.compile(r"^\$([A-Za-z_][A-Za-z0-9_]*)")
_RE_BASH_PREFIX_BRACED = re.compile(r"^\$\{([A-Za-z_][A-Za-z0-9_]*)\}")
_RE_PWSH_ASSIGNMENT = re.compile(
    r"^\s*(?:\[[^\]]+\]\s*)?\$("
    r"[A-Za-z_][A-Za-z0-9_]*"
    r"(?:(?::[A-Za-z_][A-Za-z0-9_-]*)|(?:\[[^\]]*\])|(?:\.[A-Za-z_][A-Za-z0-9_]*))*"
    r")\s*(?:\+|-|\*|/|%|\?\?)?=\s*"
)
_RE_PWSH_STATIC_ASSIGN = re.compile(
    r"^\s*\[[^\]]+\]::[A-Za-z_][A-Za-z0-9_.]*\s*(?:\+|-|\*|/|%|\?\?)?="
)
_RE_PWSH_COMPOUND = re.compile(r"[-+*/%]=|\?\?=")
_RE_PWSH_SCOPED_VAR = re.compile(r"^\$([A-Za-z_][A-Za-z0-9_]*(?::[A-Za-z_][A-Za-z0-9_-]*)*)$")
_RE_PWSH_BRACED_VAR = re.compile(r"^\$\{([^}]+)\}$")
_RE_PWSH_PREFIX_VAR = re.compile(r"^\$([A-Za-z_][A-Za-z0-9_]*(?::[A-Za-z_][A-Za-z0-9_-]*)?)")
_RE_PWSH_PREFIX_BRACED = re.compile(r"^\$\{([^}]+)\}")
_RE_PWSH_NAV = re.compile(r"^(?:cd|Set-Location|sl)$", re.IGNORECASE)
_RE_BARE_NUMBER = re.compile(r"^\d+(?:\.\d+)?(?:\.\.\d+(?:\.\d+)?)?$")
_RE_PWSH_UNARY_OP = re.compile(r"^-(?:not|join|split)\b", re.IGNORECASE)
_RE_FUNC_HEAD = re.compile(r"^[A-Za-z_][A-Za-z0-9_-]*\($")
_RE_FUNC_PARENS = re.compile(r"^\s*\(\s*\)")

# 方言自动检测特征
_RE_PWSH_STRONG = re.compile(
    r"(?:<#|@['\"]\r?\n|^\s*(?:&\s+|\.\s+|\[[^\]]+\]::)|"
    r"^\s*(?:\[[^\]]+\]\s*)?\$[A-Za-z_][A-Za-z0-9_:]*\s*(?:\+|-|\*|/|%|\?\?)?=|"
    r"^\s*(?:Set-Location|sl)\b|"
    r"\b(?:Get|Set|New|Remove|Copy|Move|Test|Write|Invoke|Start|Stop|Select|Where|ForEach|Out|ConvertFrom|ConvertTo|Join|Split|Resolve|Measure|Import|Export|Format|Sort|Group|Clear|Add|Update|Restart|Wait|Read)-[A-Z][A-Za-z]+\b|"
    r"\s-(?:Path|LiteralPath|ErrorAction|Recurse|Force|ExpandProperty|NoNewline|Encoding|Depth)\b)",
    re.IGNORECASE | re.MULTILINE,
)
_RE_BASH_STRONG = re.compile(
    r"(?:^\s*(?:export|local|declare|readonly|typeset)\s+|"
    r"^\s*(?:env|sudo|doas|timeout|nohup|nice|stdbuf|caffeinate|noglob|nocorrect|command|exec|time)\s+|"
    r"^\s*[A-Za-z_][A-Za-z0-9_]*=|"
    r"<<-?\s*['\"]?\w|"
    r"&&|\|\||"
    r"^\s*\[\[)",
    re.MULTILINE,
)


@dataclass(frozen=True)
class _Word:
    word: str
    end: int


@dataclass(frozen=True)
class _CommandSegment:
    text: str
    separator: str


@dataclass(frozen=True)
class _Heredoc:
    delimiter: str
    strip_tabs: bool


def truncate_command(cmd: str, max_chars: int = MAX_COMMAND_CHARS) -> str:
    """将命令正文截断至上限字符数（默认 4096）。"""
    if not isinstance(cmd, str):
        return ""
    if len(cmd) <= max_chars:
        return cmd
    return cmd[:max_chars]


def normalize_program(word: str) -> str:
    """提取路径末段并去除 .exe/.cmd/.bat 后缀（大小写不敏感）。"""
    name = word.strip()
    cut = max(name.rfind("/"), name.rfind("\\"))
    if cut >= 0:
        name = name[cut + 1 :]
    dot = name.rfind(".")
    if dot > 0 and _RE_EXE_SUFFIX.search(name):
        name = name[:dot]
    return name.strip()


def detect_dialect(command_line: str) -> CommandDialect:
    """根据命令语法特征自动路由 PowerShell / Bash 方言。"""
    sample = command_line[:PROGRAM_SCAN_CHARS]
    if _RE_PWSH_STRONG.search(sample):
        return "pwsh"
    if _RE_BASH_STRONG.search(sample):
        return "bash"
    return "bash"


def _read_word(text: str) -> _Word | None:
    i = 0
    n = len(text)
    buf: list[str] = []
    while i < n:
        c = text[i]
        if c in ('"', "'"):
            quote = c
            i += 1
            while i < n and text[i] != quote:
                if (
                    quote == '"'
                    and text[i] == "\\"
                    and i + 1 < n
                    and _RE_BASH_ESCAPED_IN_DQUOTE.match(text[i + 1])
                ):
                    i += 1
                    buf.append(text[i])
                    i += 1
                    continue
                buf.append(text[i])
                i += 1
            if i < n:
                i += 1
            continue
        if c == "\\" and i + 1 < n and text[i + 1].isspace():
            buf.append(text[i + 1])
            i += 2
            continue
        if c.isspace() or c in (";", "&", "|", ")", "}"):
            break
        buf.append(c)
        i += 1
    word = "".join(buf)
    return None if word == "" else _Word(word=word, end=i)


def _scan_parens(text: str, open_idx: int) -> int:
    depth = 0
    i = open_idx
    n = len(text)
    while i < n:
        c = text[i]
        if c in ('"', "'"):
            close = text.find(c, i + 1)
            if close == -1:
                return n
            i = close + 1
            continue
        if c == "(":
            depth += 1
        elif c == ")":
            depth -= 1
            if depth == 0:
                return i + 1
        i += 1
    return n


def _read_assignment(text: str) -> tuple[str, str | None, int] | None:
    head = _RE_ASSIGNMENT_HEAD.match(text)
    if head is None:
        return None
    compound = "+" in head.group(0)
    i = head.end()
    n = len(text)
    first = text[i] if i < n else ""
    value: str | None = None
    if first in ('"', "'"):
        j = i + 1
        buf: list[str] = []
        while j < n and text[j] != first:
            if (
                first == '"'
                and text[j] == "\\"
                and j + 1 < n
                and _RE_BASH_ESCAPED_IN_DQUOTE.match(text[j + 1])
            ):
                j += 1
                buf.append(text[j])
                j += 1
                continue
            buf.append(text[j])
            j += 1
        i = j + 1 if j < n else n
        raw = "".join(buf)
        value = raw if (first == "'" or ("$" not in raw and "`" not in raw)) else None
    elif text.startswith("$(", i):
        i = _scan_parens(text, i + 1)
    elif first == "`":
        end = text.find("`", i + 1)
        i = n if end == -1 else end + 1
    elif first == "(":
        i = _scan_parens(text, i)
    else:
        start = i
        while i < n and not (text[i].isspace() or text[i] in (";", "&", "|")):
            i += 1
        raw = text[start:i]
        value = None if ("$" in raw or "`" in raw) else raw

    tail = i
    while tail < n and not (text[tail].isspace() or text[tail] in (";", "&", "|")):
        quote = text[tail]
        if quote in ('"', "'"):
            close = text.find(quote, tail + 1)
            if close == -1:
                tail = n
                break
            tail = close + 1
            continue
        tail += 1
    if tail > i:
        i = tail
        value = None
    return (head.group(1), None if compound else value, i)


def _read_declaration(text: str, vars_map: dict[str, str | None]) -> str | None:
    first = _read_word(text)
    if first is None or first.word not in BASH_DECLARATIONS:
        return None
    i = first.end
    for _ in range(16):
        m_ws = re.match(r"^[ \t]+", text[i:])
        if m_ws is None:
            break
        i += m_ws.end()
        tail = text[i:]
        if not tail or tail[0] in (";", "|", "&", "#"):
            break
        assigned = _read_assignment(tail)
        if assigned is not None:
            vars_map[assigned[0]] = assigned[1]
            i += assigned[2]
            continue
        w = _read_word(tail)
        if w is None:
            break
        i += w.end
    return text[i:]


def _trim_redirections(text: str) -> str:
    rest = text
    for _ in range(8):
        op = _RE_REDIRECTION.match(rest)
        if op is None:
            break
        rest = rest[op.end() :]
        target = _read_word(rest)
        if target is None:
            break
        rest = rest[target.end :]
    return rest


def _read_cd_prefix(text: str) -> str | None:
    head = _RE_BASH_CD.match(text)
    if head is None:
        return None
    rest = text[head.end() :]
    at = 0
    for _ in range(4):
        flag = _RE_BASH_CD_FLAG.match(rest[at:])
        if flag is None:
            break
        at += flag.end()
    d = _read_word(rest[at:])
    if d is None:
        return None
    tail = _trim_redirections(rest[at + d.end :])
    sep = _RE_BASH_CD_SEP.match(tail)
    if sep is None:
        return None
    nxt = tail[sep.end() :]
    return None if nxt.strip() == "" else nxt


def _read_pwsh_cd_prefix(text: str) -> str | None:
    head = _RE_PWSH_CD.match(text)
    if head is None:
        return None
    rest = text[head.end() :]
    at = 0
    for _ in range(8):
        flag = _RE_PWSH_CD_FLAG.match(rest[at:])
        if flag is None:
            break
        at += flag.end()
    d = _read_word(rest[at:])
    if d is None:
        return None
    tail = _trim_redirections(rest[at + d.end :])
    sep = _RE_PWSH_CD_SEP.match(tail)
    if sep is None:
        return None
    nxt = tail[sep.end() :]
    return None if nxt.strip() == "" else nxt


def _read_wrapper(text: str) -> str | None:
    first = _read_word(text)
    if first is None:
        return None
    name = normalize_program(first.word)
    if name not in BASH_WRAPPERS:
        return None
    if name == "command" and _RE_COMMAND_V.match(text[first.end :]):
        return None
    value_letters = WRAPPER_VALUE_LETTERS.get(name)
    value_flags = WRAPPER_VALUE_FLAGS.get(name)
    i = first.end
    duration_consumed = False
    n = len(text)
    for _ in range(24):
        m_ws = re.match(r"^\s+", text[i:])
        if m_ws is None:
            break
        i += m_ws.end()
        tail = text[i:]
        if not tail or tail[0] in (";", "|", "&", "#"):
            return None
        if re.match(r"^--(?:\s|$)", tail):
            i += 2
            continue
        if name in ("env", "sudo", "doas"):
            assigned = _read_assignment(tail)
            if assigned is not None:
                i += assigned[2]
                continue
        flag = _RE_WRAPPER_FLAG.match(tail)
        if flag is not None:
            i += flag.end()
            flag_token = flag.group(1)
            has_eq = "=" in flag.group(0)
            is_long = flag_token.startswith("--")
            is_single = len(flag_token) == 2
            takes_value = (not has_eq) and (value_flags is not None and flag_token in value_flags)
            if not is_long and not is_single and not has_eq and value_letters is not None:
                letters = flag_token[1:]
                for k, ch in enumerate(letters):
                    if ch in value_letters:
                        takes_value = k == len(letters) - 1
                        break
            if takes_value:
                space = 0
                while i + space < n and text[i + space] in (" ", "\t"):
                    space += 1
                val_word = _read_word(text[i + space :])
                if val_word is not None:
                    i += space + val_word.end
            continue
        if name == "timeout" and not duration_consumed:
            dur_word = _read_word(tail)
            if dur_word is not None:
                i += dur_word.end
                duration_consumed = True
                continue
        break
    nxt = _trim_redirections(text[i:]).lstrip()
    return None if (not nxt or nxt[0] in (";", "|", "&", "#")) else nxt


def _resolve_bash_word(word: str, vars_map: dict[str, str | None]) -> str | None:
    if not word or word.startswith("$(") or word.startswith("`") or "`" in word:
        return None
    simple = _RE_BASH_SIMPLE_VAR.match(word) or _RE_BASH_BRACED_VAR.match(word)
    if simple is not None:
        return vars_map.get(simple.group(1))
    prefixed = _RE_BASH_PREFIX_VAR.match(word) or _RE_BASH_PREFIX_BRACED.match(word)
    if prefixed is not None:
        val = vars_map.get(prefixed.group(1))
        suffix = word[prefixed.end() :]
        if "$" in suffix or "`" in suffix:
            return None
        if val is None:
            cut = max(suffix.rfind("/"), suffix.rfind("\\"))
            tail = suffix[cut + 1 :] if cut >= 0 else ""
            return tail or None
        return val + suffix
    return None if "$" in word else word


def _skip_pwsh_herestring(text: str, pos: int) -> int | None:
    """若 pos 处为 PowerShell here-string（@'\\n 或 @"\\n），返回结束位置；否则返回 None。"""
    n = len(text)
    if pos + 2 >= n or text[pos] != "@" or text[pos + 1] not in ("'", '"'):
        return None
    quote = text[pos + 1]
    after = text[pos + 2 :]
    if not re.match(r"^\r?\n", after):
        return None
    close_marker = f"\n{quote}@"
    end = text.find(close_marker, pos + 2)
    return n if end == -1 else end + len(close_marker)


def _skip_pwsh_statement(text: str, start_idx: int) -> int:
    depth = 0
    i = start_idx
    n = len(text)
    while i < n:
        c = text[i]
        if c == "@":
            hs_end = _skip_pwsh_herestring(text, i)
            if hs_end is not None:
                i = hs_end
                continue
        if c == "<" and i + 1 < n and text[i + 1] == "#":
            end = text.find("#>", i + 2)
            i = n if end == -1 else end + 2
            continue
        if c in ('"', "'"):
            j = i + 1
            while j < n:
                if c == '"' and text[j] == "`" and j + 1 < n:
                    j += 2
                    continue
                if text[j] == c:
                    if j + 1 < n and text[j + 1] == c:
                        j += 2
                        continue
                    break
                j += 1
            i = j + 1
            continue
        if c == "#":
            nl = text.find("\n", i)
            if nl == -1:
                return n
            i = nl
            continue
        if c in ("(", "[", "{"):
            depth += 1
        elif c in (")", "]", "}"):
            if depth > 0:
                depth -= 1
        elif depth == 0 and c in (";", "\n"):
            return i
        i += 1
    return n


def _read_pwsh_assignment(text: str) -> tuple[str, str | None, int] | None:
    head = _RE_PWSH_ASSIGNMENT.match(text)
    if head is None:
        return None
    compound = _RE_PWSH_COMPOUND.search(head.group(0)) is not None
    i = head.end()
    n = len(text)
    first = text[i] if i < n else ""
    value: str | None = None
    if first == "@":
        hs_end = _skip_pwsh_herestring(text, i)
        if hs_end is not None:
            end = _skip_pwsh_statement(text, hs_end)
            return (head.group(1), None, end)
    if first in ('"', "'"):
        j = i + 1
        buf: list[str] = []
        while j < n and text[j] != first:
            if first == '"' and text[j] == "`" and j + 1 < n:
                j += 1
                buf.append(text[j])
                j += 1
                continue
            buf.append(text[j])
            j += 1
        end = j + 1 if j < n else n
        raw = "".join(buf)
        value = raw if (first == "'" or ("$" not in raw and "`" not in raw)) else None
        tail = text[end:]
        if not re.match(r"^[ \t]*(?:;|#|$)", tail) and not re.match(r"^[ \t]*\r?\n", tail):
            end = _skip_pwsh_statement(text, end)
            value = None
    else:
        end = _skip_pwsh_statement(text, i)
    return (head.group(1), None if compound else value, end)


def _resolve_pwsh_word(word: str, vars_map: dict[str, str | None]) -> str | None:
    if not word or word.startswith("$("):
        return None
    scoped = _RE_PWSH_SCOPED_VAR.match(word) or _RE_PWSH_BRACED_VAR.match(word)
    if scoped is not None:
        return vars_map.get(scoped.group(1).lstrip("$"))
    prefixed = _RE_PWSH_PREFIX_VAR.match(word) or _RE_PWSH_PREFIX_BRACED.match(word)
    if prefixed is not None:
        name = prefixed.group(1).lstrip("$")
        suffix = word[prefixed.end() :]
        if "$" in suffix or "`" in suffix:
            return None
        val = vars_map.get(name)
        if val is not None:
            return val + suffix
        cut = max(suffix.rfind("/"), suffix.rfind("\\"))
        tail = suffix[cut + 1 :] if cut >= 0 else ""
        return tail or None
    return None if ("$" in word or "`" in word) else word


def _skip_heredocs(text: str, start_idx: int, pending: list[_Heredoc]) -> int:
    at = start_idx
    n = len(text)
    for hd in pending:
        closed = False
        while at < n:
            nl = text.find("\n", at)
            end = n if nl == -1 else nl
            line = text[at:end]
            if line.endswith("\r"):
                line = line[:-1]
            if hd.strip_tabs:
                line = line.lstrip("\t")
            at = n if nl == -1 else nl + 1
            if line == hd.delimiter:
                closed = True
                break
        if not closed:
            return n
    return at


def _command_segments(cmd: str, dialect: CommandDialect) -> list[_CommandSegment]:
    out: list[_CommandSegment] = []
    heredocs: list[_Heredoc] = []
    start = 0
    i = 0
    n = len(cmd)
    round_d = 0
    curly_d = 0

    def push(end: int, sep: str, nxt: int) -> None:
        nonlocal start
        seg_text = cmd[start:end]
        if seg_text.strip():
            out.append(_CommandSegment(text=seg_text, separator=sep))
        start = nxt

    while i < n:
        c = cmd[i]
        if dialect == "bash" and c == "\\":
            i += 2
            continue
        if dialect == "pwsh" and c == "`":
            i += 2
            continue
        if dialect == "pwsh" and c == "<" and i + 1 < n and cmd[i + 1] == "#":
            end = cmd.find("#>", i + 2)
            i = n if end == -1 else end + 2
            continue
        if dialect == "pwsh" and c == "@":
            hs_end = _skip_pwsh_herestring(cmd, i)
            if hs_end is not None:
                i = hs_end
                continue
        if c in ('"', "'"):
            quote = c
            j = i + 1
            while j < n:
                cur = cmd[j]
                if quote == '"' and j + 1 < n and (
                    (dialect == "bash" and cur == "\\" and _RE_BASH_ESCAPED_IN_DQUOTE.match(cmd[j + 1]))
                    or (dialect == "pwsh" and cur == "`")
                ):
                    j += 2
                    continue
                if cur == quote:
                    if dialect == "pwsh" and j + 1 < n and cmd[j + 1] == quote:
                        j += 2
                        continue
                    break
                j += 1
            i = j + 1
            continue
        if c == "#" and (i == 0 or cmd[i - 1].isspace() or cmd[i - 1] in (";", "&", "|")):
            nl = cmd.find("\n", i)
            i = n if nl == -1 else nl
            continue
        if dialect == "bash" and c == "<" and i + 1 < n and cmd[i + 1] == "<" and (i + 2 >= n or cmd[i + 2] != "<"):
            at = i + 2
            strip_tabs = at < n and cmd[at] == "-"
            if strip_tabs:
                at += 1
            while at < n and cmd[at] in (" ", "\t"):
                at += 1
            delim = _read_word(cmd[at:])
            if delim is not None:
                heredocs.append(_Heredoc(delimiter=delim.word, strip_tabs=strip_tabs))
                i = at + delim.end
                continue
        if c == "(":
            round_d += 1
        elif c == ")" and round_d > 0:
            round_d -= 1
        elif c == "{":
            curly_d += 1
        elif c == "}" and curly_d > 0:
            curly_d -= 1

        if c == "\n":
            if heredocs:
                nxt = _skip_heredocs(cmd, i + 1, heredocs)
                if round_d == 0 and curly_d == 0:
                    push(i, "\n", nxt)
                heredocs.clear()
                i = nxt
                continue
            if round_d == 0 and curly_d == 0:
                push(i, "\n", i + 1)
                i += 1
                continue
        elif round_d == 0 and curly_d == 0:
            sep = ""
            width = 1
            if c == ";":
                sep = ";"
            elif c == "|":
                if i + 1 < n and cmd[i + 1] == "|":
                    sep = "||"
                    width = 2
                else:
                    sep = "|"
                    width = 2 if (i + 1 < n and cmd[i + 1] == "&") else 1
            elif c == "&" and i + 1 < n and cmd[i + 1] == "&":
                sep = "&&"
                width = 2
            elif (
                dialect == "bash"
                and c == "&"
                and (i == 0 or cmd[i - 1] != ">")
                and (i + 1 >= n or cmd[i + 1] != ">")
            ):
                sep = "&"
            if sep:
                push(i, sep, i + width)
                i += width
                continue
        i += 1
    push(n, "", n)
    return out


def _bash_program(cmd: str, vars_map: dict[str, str | None] | None = None) -> str:
    if not cmd.strip():
        return ""
    if vars_map is None:
        vars_map = {}
    rest = cmd.lstrip()
    for _ in range(_MAX_STRIP_STEPS):
        if not rest:
            break
        rest = re.sub(r"^[\s;&|]+", "", rest)
        if not rest:
            break
        if rest.startswith("#"):
            nl = rest.find("\n")
            if nl == -1:
                rest = ""
                break
            rest = rest[nl + 1 :]
            continue
        if re.match(r"^\\\r?\n", rest):
            rest = re.sub(r"^\\\r?\n[ \t]*", "", rest)
            continue
        if re.match(r"^!\s", rest):
            rest = rest[1:].lstrip()
            continue
        unred = _trim_redirections(rest)
        if unred != rest:
            rest = unred.lstrip()
            if not rest:
                break
            continue
        cd_next = _read_cd_prefix(rest)
        if cd_next is not None:
            rest = cd_next
            continue
        decl_next = _read_declaration(rest, vars_map)
        if decl_next is not None:
            rest = decl_next
            continue
        assigned = _read_assignment(rest)
        if assigned is not None:
            vars_map[assigned[0]] = assigned[1]
            rest = rest[assigned[2] :].lstrip()
            continue
        wrapped = _read_wrapper(rest)
        if wrapped is not None:
            rest = wrapped
            continue
        break

    if not rest or rest.startswith("#") or rest[0] in ("(", "{"):
        return "shell"
    head = _read_word(rest)
    if head is None:
        return "shell"
    after = rest[head.end :]
    if _RE_FUNC_HEAD.match(head.word) and after.startswith(")"):
        return "shell"
    if _RE_FUNC_PARENS.match(after):
        return "shell"
    word = _resolve_bash_word(head.word, vars_map)
    if not word:
        return "shell"
    base = word.split("(", 1)[0]
    if word in BASH_HEADS or base in BASH_HEADS:
        return "shell"
    return normalize_program(word)


def _pwsh_program(cmd: str, vars_map: dict[str, str | None] | None = None) -> str:
    if not cmd.strip():
        return ""
    if vars_map is None:
        vars_map = {}
    rest = cmd.lstrip()
    for _ in range(_MAX_STRIP_STEPS):
        if not rest:
            break
        rest = re.sub(r"^[\s;]+", "", rest)
        if not rest:
            break
        if rest.startswith("#"):
            nl = rest.find("\n")
            if nl == -1:
                rest = ""
                break
            rest = rest[nl + 1 :]
            continue
        if rest.startswith("<#"):
            end = rest.find("#>", 2)
            rest = "" if end == -1 else rest[end + 2 :].lstrip()
            continue
        unred = _trim_redirections(rest)
        if unred != rest:
            rest = unred.lstrip()
            if not rest:
                break
            continue
        cd_next = _read_pwsh_cd_prefix(rest)
        if cd_next is not None:
            rest = cd_next
            continue
        if _RE_PWSH_STATIC_ASSIGN.match(rest):
            rest = rest[_skip_pwsh_statement(rest, 0) :].lstrip()
            continue
        assigned = _read_pwsh_assignment(rest)
        if assigned is not None:
            vars_map[assigned[0]] = assigned[1]
            rest = rest[assigned[2] :].lstrip()
            continue
        break

    if not rest or rest.startswith("#"):
        return "pwsh"
    invoked = False
    m_call = re.match(r"^&\s*", rest)
    if m_call is not None:
        invoked = True
        rest = rest[m_call.end() :]
    else:
        m_dot = re.match(r"^\.\s+", rest)
        if m_dot is not None:
            invoked = True
            rest = rest[m_dot.end() :]
    if not rest:
        return "pwsh"
    quoted = rest[0] in ('"', "'")
    head = _read_word(rest)
    if head is None:
        return "pwsh"
    if head.word[0] in ("(", "[", "{", "@"):
        return "pwsh"
    if not invoked and (
        quoted
        or head.word.startswith("$")
        or head.word.startswith("!")
        or _RE_BARE_NUMBER.match(head.word) is not None
        or _RE_PWSH_UNARY_OP.match(head.word) is not None
    ):
        return "pwsh"
    word = _resolve_pwsh_word(head.word, vars_map)
    if not word:
        return "pwsh"
    low = word.lower()
    base = low.split("(", 1)[0]
    if low in PWSH_HEADS or base in PWSH_HEADS:
        return "pwsh"
    return normalize_program(word)


def extract_program(command_line: str, dialect: CommandDialect | None = None) -> str:
    """提取命令行的主程序名（自动支持 Bash 与 Windows PowerShell 双语法）。"""
    if not isinstance(command_line, str):
        return ""
    sample = truncate_command(command_line, PROGRAM_SCAN_CHARS)
    if not sample.strip():
        return ""
    resolved_dialect = dialect or detect_dialect(sample)
    if resolved_dialect == "pwsh":
        return _pwsh_program(sample)
    return _bash_program(sample)


def extract_programs(command_line: str, dialect: CommandDialect | None = None) -> list[str]:
    """按多段语句切分提取命令行涉及的全部主程序列表（首项为主程序）。"""
    if not isinstance(command_line, str):
        return []
    sample = truncate_command(command_line, PROGRAM_SCAN_CHARS)
    if not sample.strip():
        return []
    resolved_dialect = dialect or detect_dialect(sample)
    fallback = "pwsh" if resolved_dialect == "pwsh" else "shell"
    head = extract_program(sample, resolved_dialect)
    vars_map: dict[str, str | None] = {}
    parsed: list[str] = []
    for seg in _command_segments(sample, resolved_dialect):
        prog = (
            _pwsh_program(seg.text, vars_map)
            if resolved_dialect == "pwsh"
            else _bash_program(seg.text, vars_map)
        )
        is_nav = (
            prog == "cd"
            if resolved_dialect == "bash"
            else _RE_PWSH_NAV.match(prog) is not None
        )
        if is_nav and seg.separator in ("&&", ";", "\n"):
            continue
        if prog and prog != fallback:
            parsed.append(prog)
    out = [head] if head else []
    if head and head != fallback and head in parsed:
        parsed.remove(head)
    out.extend(parsed)
    return out
