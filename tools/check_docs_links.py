"""check_docs_links · 文档互链检查（真实解析器）。

用法：
    python -X utf8 -B tools/check_docs_links.py [--root ROOT] [--json] [文件或目录 ...]

省略路径时检查仓库文档：根目录 *.md、docs/**/*.md、tools/**/*.md，
不扫描 config/、data/ 等配置与数据目录。显式给出文件时只检查这些文件；
给出目录时递归检查其中的 *.md。--root 决定默认范围、显示路径与 / 开头的根相对链接。
只读取 --root 范围内、且不属于 data/config/.git 的源和锚点目标；显式路径/目录、默认范围与符号链接
解析后的越界或受限源、目标会被拒绝并记入 skipped（带 reason），不读取越界内容，也不走 UNC。

退出码：0 = 未发现缺失；1 = 有缺失文件/锚点或无效目标；2 = 参数或输入错误。
只读：不修改文件、不访问网络、不执行文档内容、不打开配置或数据库。
解析范围与限制见 LIMITATIONS，并在每次文本/JSON 输出的 limitations/限制 中列出。
"""
from __future__ import annotations

import argparse
import bisect
import html
import json
import os
import re
import string
import sys
import unicodedata
import urllib.parse
from dataclasses import dataclass
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_PATTERNS = ("*.md", "docs/**/*.md", "tools/**/*.md")
DEFAULT_SCOPE_TEXT = (
    "默认仓库文档（根目录 *.md、docs/**/*.md、tools/**/*.md；"
    "不扫描 config/、data/ 等配置与数据目录）"
)
MARKDOWN_SUFFIXES = {".md", ".markdown"}
ANCHOR_DENIED_TOP_DIRS = {"config", "data", ".git"}

LIMITATIONS = (
    "只解析 CommonMark 风格的行内链接/图片与引用式链接/图片（完整、折叠、快捷引用及其顶层单行定义）；"
    "不解析原始 HTML（<a href>、<img src>、<area> 等）、HTML 块、自动链接 <...>、裸露 URL、"
    "Wiki 链接 [[...]]、脚注、MDX/模板语法。引用定义不跨行、不识别引用块或列表容器内的定义；"
    "未定义的引用标签按纯文本忽略。",
    "外部或非相对地址只计数跳过（external_skipped）：带 scheme 的 URI（http:、https:、mailto:、data:、"
    "file:、javascript: 等）、// 或混合斜杠/反斜杠开头的主机地址，以及百分号解码后为 UNC/带 scheme 形式的地址；"
    "不检查其可达性，不访问网络，解码后的 UNC 另在 skipped 标 unc-address。",
    "跳过围栏代码块、顶层缩进代码块、行内代码 span 与成对 HTML 注释中的内容；HTML 块及内嵌 HTML "
    "只按文本扫描，不解析属性。未定义的引用式标签是普通文本，不计为链接也不报缺失。",
    "锚点只校验同一文档或指向本地 Markdown 文件的 #fragment：有效锚点为 GitHub 风格标题 slug"
    "（Unicode 小写、去标点符号、空格转 -；重复标题追加 -1、-2；支持 ATX 与 Setext 标题）"
    "以及显式 HTML id 属性（<a name> 也计入）；片段按 UTF-8 百分号解码后精确匹配。",
    "不校验指向非 Markdown 文件、目录，或 data/、config/ 目标的片段（计入 anchors_skipped）；"
    "不识别非 GitHub slug 算法、{#custom-id}、由 JavaScript 生成的锚点，也不在文件缺失时再单独校验片段。",
    "只读取 --root 范围内的源文档与锚点目标：显式路径/目录及默认范围在解析符号链接后，越出 --root 或位于 "
    "data/、config/（及 .git）的源一律拒绝并记入 skipped（reason=outside-root/denied-directory）；显式扫描根目录"
    "不进入这些目录；越界目标（含符号链接解析后越界）不做 exists/读取，记 skipped 的 outside-root；"
    "data/、config/ 目标同样不读取，记 denied-directory；越界不会盲读，也不会误报缺失。",
    "本地目标按宿主文件系统 exists() 判断（Windows 不区分大小写）；只对已确认在 --root 内且不受限的目标调用；"
    "相对路径相对源文档目录，/ 开头相对 --root，忽略 ?query；请使用 / 作为可移植路径分隔符。"
    "被边界/锚点范围跳过的目标计入 targets_skipped，其片段计入 anchors_skipped；skipped 列表给出 type/path/line/reason。",
    "只读：不修改文档或数据，不加载配置或数据库，不访问网络，不执行文档内代码。"
    "未使用的引用定义也按定义行作为目标条目检查；同一标签重复定义时只采用第一个定义。",
)

_ASCII_PUNCT = frozenset(string.punctuation)
_WS = " \t\r\n"
_FENCE_OPEN_RE = re.compile(r"^[ \t]*(`{3,}|~{3,})(.*)$")
_COMMENT_RE = re.compile(r"<!--.*?-->", re.DOTALL)
_SCHEME_RE = re.compile(r"^[A-Za-z][A-Za-z0-9+.\-]*:")
_UNC_PREFIX_RE = re.compile(r"^[\\/]{2}")
_ATX_RE = re.compile(r"^ {0,3}(#{1,6})(?:[ \t]+(.*?))?[ \t]*$")
_SETEXT_RE = re.compile(r"^ {0,3}(=+|-+)[ \t]*$")
_THEMATIC_RE = re.compile(r"^ {0,3}(?:(?:\*[ \t]*){3,}|(?:-[ \t]*){3,}|(?:_[ \t]*){3,})$")
_LIST_MARKER_RE = re.compile(r"([-+*]|\d{1,9}[.)])( +|$)")
_TAG_RE = re.compile(r"<([A-Za-z][A-Za-z0-9:-]*)\b([^>]*)>")
_ATTR_RE = re.compile(
    r"(?<![A-Za-z0-9_-])(id|name)\s*=\s*(?:\"([^\"]*)\"|'([^']*)'|([^\s\"'=<>]+))",
    re.IGNORECASE,
)


class InputError(Exception):
    """调用参数、范围或文件读取错误（退出码 2，不伪装成通过）。"""


@dataclass
class Definition:
    label: str
    dest: str
    line: int
    column: int
    offset: int
    end: int


@dataclass
class Occurrence:
    offset: int
    line: int
    column: int
    kind: str          # link | image | definition（未被引用的定义）
    syntax: str        # inline | reference_full | reference_collapsed | reference_shortcut | definition
    dest: str          # 解码 Markdown 转义/HTML 实体后的目标（百分号编码仍保留）
    definition_line: int | None = None


@dataclass
class _ParsedLink:
    kind: str
    syntax: str
    dest: str
    end: int
    label_start: int
    label_end: int
    label_norm: str | None
    definition_line: int | None


@dataclass
class DocumentAnalysis:
    line_starts: list[int]
    definitions: list[Definition]
    occurrences: list[Occurrence]
    anchors: frozenset[str]
    stats: dict[str, int]


# ---------------------------------------------------------------------------
# 基础工具：行号、遮罩
# ---------------------------------------------------------------------------

def _lines_keepends(text: str) -> list[str]:
    lines: list[str] = []
    start = 0
    while start < len(text):
        nl = text.find("\n", start)
        if nl < 0:
            lines.append(text[start:])
            break
        lines.append(text[start:nl + 1])
        start = nl + 1
    return lines


def _line_starts(text: str) -> list[int]:
    starts = [0]
    for m in re.finditer("\n", text):
        starts.append(m.end())
    return starts


def _position(starts: list[int], offset: int) -> tuple[int, int]:
    line = bisect.bisect_right(starts, offset)
    column = offset - starts[line - 1] + 1
    return line, column


def _mask_spans(text: str, spans: list[tuple[int, int]]) -> str:
    """把区间内的字符替成空格，保留换行，使后续偏移/行号不变。"""
    if not spans:
        return text
    chars = list(text)
    n = len(chars)
    for start, end in spans:
        for k in range(max(0, start), min(n, end)):
            if chars[k] not in "\r\n":
                chars[k] = " "
    return "".join(chars)


def _leading_width(line: str) -> int:
    width = 0
    for ch in line:
        if ch == " ":
            width += 1
        elif ch == "\t":
            width += 4 - (width % 4)
        else:
            break
    return width


def _is_nonparagraph_block(expanded: str) -> bool:
    stripped = expanded.lstrip(" ")
    if _ATX_RE.match(expanded) or _THEMATIC_RE.match(expanded):
        return True
    if stripped.startswith(">"):
        return True
    return False


def _mask_block_code(text: str) -> tuple[str, dict[str, int]]:
    lines = _lines_keepends(text)
    n = len(lines)
    fence_mask = [False] * n
    fenced_blocks = 0
    active_char: str | None = None
    active_len = 0
    close_re = None

    for idx, raw in enumerate(lines):
        line = raw.rstrip("\r\n")
        if active_char is not None:
            fence_mask[idx] = True
            if close_re is not None and close_re.match(line):
                active_char = None
                active_len = 0
                close_re = None
            continue
        m = _FENCE_OPEN_RE.match(line)
        if m and not (m.group(1)[0] == "`" and "`" in m.group(2)):
            active_char = m.group(1)[0]
            active_len = len(m.group(1))
            close_re = re.compile(
                r"^[ \t]*" + re.escape(active_char) + "{" + str(active_len) + r",}[ \t]*$"
            )
            fence_mask[idx] = True
            fenced_blocks += 1

    indented_mask = [False] * n
    indented_blocks = 0
    list_stack: list[tuple[int, int]] = []  # (marker 缩进, 内容起始列)
    prev_kind = "start"
    code_open = False

    for idx, raw in enumerate(lines):
        if fence_mask[idx]:
            prev_kind = "other"
            code_open = False
            continue
        line = raw.rstrip("\r\n")
        if line.strip() == "":
            prev_kind = "blank"
            continue
        expanded = line.expandtabs(4)
        indent = _leading_width(line)
        marker = None
        if not _THEMATIC_RE.match(expanded):
            mm = _LIST_MARKER_RE.match(expanded.lstrip(" "))
            if mm:
                gap = len(mm.group(2)) if mm.group(2) else 1
                marker = (indent, indent + len(mm.group(1)) + gap)

        in_list_content = bool(list_stack) and indent >= list_stack[-1][1]
        if marker is not None and (indent < 4 or in_list_content):
            mindent, content_col = marker
            while list_stack and list_stack[-1][0] >= mindent:
                list_stack.pop()
            list_stack.append((mindent, content_col))
            prev_kind = "list"
            code_open = False
            continue

        while list_stack and indent < list_stack[-1][1]:
            list_stack.pop()
        if list_stack and indent >= list_stack[-1][1]:
            prev_kind = "list"
            code_open = False
            continue

        if indent >= 4 and prev_kind in ("start", "blank", "code", "other"):
            indented_mask[idx] = True
            if not code_open:
                indented_blocks += 1
                code_open = True
            prev_kind = "code"
            continue

        code_open = False
        prev_kind = "other" if _is_nonparagraph_block(expanded) else "paragraph"

    spans: list[tuple[int, int]] = []
    offset = 0
    for idx, raw in enumerate(lines):
        if fence_mask[idx] or indented_mask[idx]:
            spans.append((offset, offset + len(raw)))
        offset += len(raw)
    masked = _mask_spans(text, spans)
    return masked, {
        "code_fenced_blocks": fenced_blocks,
        "code_indented_blocks": indented_blocks,
    }


def _mask_inline_code(text: str) -> tuple[str, int]:
    """把行内代码 span 替换为空格（保留换行），返回 (遮罩文本, span 数)。"""
    chars = list(text)
    n = len(text)
    i = 0
    spans = 0
    while i < n:
        c = text[i]
        if c == "\\" and i + 1 < n and text[i + 1] in _ASCII_PUNCT:
            i += 2
            continue
        if c == "`":
            j = i
            while j < n and text[j] == "`":
                j += 1
            run = j - i
            k = j
            close = -1
            while k < n:
                # 行内代码 span 不跨段落/块边界：未配对的反引号保持字面量。
                if text[k] == "\n" and not _inline_code_can_cross_newline(text, k):
                    break
                if text[k] == "`":
                    l = k
                    while l < n and text[l] == "`":
                        l += 1
                    if l - k == run:
                        close = l
                        break
                    k = l
                else:
                    k += 1
            if close >= 0:
                for p in range(i, close):
                    if chars[p] not in "\r\n":
                        chars[p] = " "
                spans += 1
                i = close
                continue
            i = j
            continue
        i += 1
    return "".join(chars), spans


# ---------------------------------------------------------------------------
# 转义、目标解析与标签规范化
# ---------------------------------------------------------------------------

def _unescape_backslashes(s: str) -> str:
    out: list[str] = []
    i = 0
    n = len(s)
    while i < n:
        c = s[i]
        if c == "\\" and i + 1 < n and (s[i + 1] in _ASCII_PUNCT or s[i + 1] == " "):
            out.append(s[i + 1])
            i += 2
            continue
        out.append(c)
        i += 1
    return "".join(out)


def _decode_destination(raw: str) -> str:
    # CommonMark：先处理反斜杠转义，再解码 HTML 字符实体；百分号编码留到文件解析时解码。
    return html.unescape(_unescape_backslashes(raw))


def _normalize_label(raw: str) -> str:
    return re.sub(r"\s+", " ", _unescape_backslashes(raw)).strip().casefold()


def _skip_inline_ws(s: str, i: int) -> int:
    """跳过行内链接允许的空白；遇到空行（段落分隔）返回 -1 以中止解析。"""
    n = len(s)
    while i < n and s[i] in _WS:
        if s[i] == "\n":
            k = i + 1
            while k < n and s[k] in " \t\r":
                k += 1
            if k < n and s[k] == "\n":
                return -1
        i += 1
    return i


def _has_blank_line_after(s: str, nl_index: int) -> bool:
    k = nl_index + 1
    n = len(s)
    while k < n and s[k] in " \t\r":
        k += 1
    return k < n and s[k] == "\n"


def _inline_code_can_cross_newline(text: str, newline_index: int) -> bool:
    """行内代码 span 可跨同一段落内的软换行，但不能跨空行或相邻块。"""
    n = len(text)
    prev_start = text.rfind("\n", 0, newline_index) + 1
    prev = text[prev_start:newline_index].rstrip("\r")
    next_start = newline_index + 1
    next_end = text.find("\n", next_start)
    if next_end < 0:
        next_end = n
    nxt = text[next_start:next_end].rstrip("\r")
    if not nxt.strip():
        return False

    def dedent3(line: str) -> str:
        i = 0
        while i < len(line) and i < 3 and line[i] == " ":
            i += 1
        return line[i:]

    p = dedent3(prev)
    q = dedent3(nxt)
    if _ATX_RE.match(prev) or _ATX_RE.match(nxt):
        return False
    if _THEMATIC_RE.match(prev) or _THEMATIC_RE.match(nxt):
        return False
    if _SETEXT_RE.match(prev) or _SETEXT_RE.match(nxt):
        return False
    if q.startswith(">") or _LIST_MARKER_RE.match(q):
        return False
    if p.startswith("|") or q.startswith("|"):
        return False
    return True


def _find_closing_quote(s: str, quote_index: int, quote: str) -> int | None:
    n = len(s)
    k = quote_index + 1
    while k < n:
        c = s[k]
        if c == "\\" and k + 1 < n and (s[k + 1] in _ASCII_PUNCT or s[k + 1] == " "):
            k += 2
            continue
        if c == "\n" and _has_blank_line_after(s, k):
            return None
        if c == quote:
            return k + 1
        k += 1
    return None


def _parse_title(s: str, i: int) -> int | None:
    n = len(s)
    if i >= n or s[i] not in "\"'(":
        return None
    opener = s[i]
    closer = ")" if opener == "(" else opener
    j = i + 1
    while j < n:
        c = s[j]
        if c == "\\" and j + 1 < n and (s[j + 1] in _ASCII_PUNCT or s[j + 1] == " "):
            j += 2
            continue
        if c == "\n" and _has_blank_line_after(s, j):
            return None
        if opener == "(" and c == "(":
            return None
        if c == closer:
            return j + 1
        j += 1
    return None


def _parse_inline_destination(s: str, pos: int) -> tuple[str, int] | None:
    """从 '(' 处解析行内目标，返回 (解码后的目标, 右括号之后的位置)。

    支持 <尖括号 含空格/括号>、相对路径、反斜杠转义、平衡括号、%20，
    并宽容接受裸目标中的空格；可选单/双引号或括号标题。
    """
    n = len(s)
    i = _skip_inline_ws(s, pos + 1)
    if i < 0 or i >= n:
        return None
    if s[i] == ")":
        return "", i + 1

    if s[i] == "<":
        j = i + 1
        buf: list[str] = []
        while j < n:
            c = s[j]
            if c == "\\" and j + 1 < n and (s[j + 1] in _ASCII_PUNCT or s[j + 1] == " "):
                buf.append(s[j:j + 2])
                j += 2
                continue
            if c in "\r\n<":
                return None
            if c == ">":
                break
            buf.append(c)
            j += 1
        if j >= n:
            return None
        raw = "".join(buf)
        k = _skip_inline_ws(s, j + 1)
        if k < 0:
            return None
        if k < n and s[k] == ")":
            return _decode_destination(raw), k + 1
        title_end = _parse_title(s, k)
        if title_end is None:
            return None
        k = _skip_inline_ws(s, title_end)
        if k >= 0 and k < n and s[k] == ")":
            return _decode_destination(raw), k + 1
        return None

    start = i
    j = i
    depth = 0
    while j < n:
        c = s[j]
        if c == "\\" and j + 1 < n and (s[j + 1] in _ASCII_PUNCT or s[j + 1] in " \n"):
            j += 2
            continue
        if c == "\n":
            if _has_blank_line_after(s, j):
                return None
            j += 1
            continue
        if c == ")":
            if depth == 0:
                inner = s[start:j].rstrip(" \t\r\n")
                if not inner:
                    return "", j + 1
                return _decode_destination(inner), j + 1
            depth -= 1
            j += 1
            continue
        if c == "(":
            # 末尾的括号标题："(title)" 后必须紧跟链接的右括号。
            if depth == 0 and j > start and s[j - 1] in " \t":
                k = j + 1
                while k < n:
                    d = s[k]
                    if d == "\\" and k + 1 < n and (s[k + 1] in _ASCII_PUNCT or s[k + 1] == " "):
                        k += 2
                        continue
                    if d == "\n" and _has_blank_line_after(s, k):
                        break
                    if d == "(":
                        break
                    if d == ")":
                        after = _skip_inline_ws(s, k + 1)
                        if after >= 0 and after < n and s[after] == ")":
                            inner = s[start:j].rstrip(" \t\r\n")
                            if not inner:
                                return None
                            return _decode_destination(inner), after + 1
                        break
                    k += 1
            depth += 1
            j += 1
            continue
        if c in "\"'" and j > start and s[j - 1] in " \t":
            quote_end = _find_closing_quote(s, j, c)
            if quote_end is not None:
                after = _skip_inline_ws(s, quote_end)
                if after >= 0 and after < n and s[after] == ")":
                    inner = s[start:j].rstrip(" \t\r\n")
                    if not inner:
                        return None
                    return _decode_destination(inner), after + 1
            j += 1
            continue
        j += 1
    return None


def _find_label_end(s: str, start: int) -> int:
    """s[start] == '['，返回配对的 ']' 位置（允许嵌套与反斜杠转义）。"""
    n = len(s)
    depth = 1
    i = start + 1
    while i < n:
        c = s[i]
        if c == "\\" and i + 1 < n and s[i + 1] in _ASCII_PUNCT:
            i += 2
            continue
        if c == "[":
            depth += 1
        elif c == "]":
            depth -= 1
            if depth == 0:
                return i
        i += 1
    return -1


def _find_ref_label_end(s: str, start: int) -> int:
    """s[start] == '['，引用标签内不允许未转义的方括号。"""
    n = len(s)
    i = start + 1
    while i < n:
        c = s[i]
        if c == "\\" and i + 1 < n and s[i + 1] in _ASCII_PUNCT:
            i += 2
            continue
        if c == "[":
            return -1
        if c == "]":
            return i
        i += 1
    return -1


# ---------------------------------------------------------------------------
# 引用定义
# ---------------------------------------------------------------------------

def _parse_label_single_line(line: str, start: int) -> tuple[str, int] | None:
    """line[start] == '['，返回 (标签原文, ']' 之后的位置)。"""
    n = len(line)
    i = start + 1
    buf: list[str] = []
    while i < n:
        c = line[i]
        if c == "\\" and i + 1 < n and line[i + 1] in _ASCII_PUNCT:
            buf.append(line[i:i + 2])
            i += 2
            continue
        if c == "[":
            return None
        if c == "]":
            return "".join(buf), i + 1
        buf.append(c)
        i += 1
    return None


def _parse_title_only(remainder: str) -> bool:
    if not remainder or remainder[0] not in "\"'(":
        return False
    opener = remainder[0]
    closer = ")" if opener == "(" else opener
    k = 1
    while k < len(remainder):
        c = remainder[k]
        if c == "\\" and k + 1 < len(remainder) and (remainder[k + 1] in _ASCII_PUNCT or remainder[k + 1] == " "):
            k += 2
            continue
        if opener == "(" and c == "(":
            return False
        if c == closer:
            return remainder[k + 1:].strip() == ""
        k += 1
    return False


def _extract_definitions(block_text: str, starts: list[int]) -> list[Definition]:
    definitions: list[Definition] = []
    offset = 0
    for raw in _lines_keepends(block_text):
        line = raw.rstrip("\r\n")
        m = re.match(r"^( {0,3})\[", line)
        if m:
            start_col = len(m.group(1))
            parsed = _parse_label_single_line(line, start_col)
            if parsed is not None:
                label_raw, after_label = parsed
                norm = _normalize_label(label_raw)
                if norm and after_label < len(line) and line[after_label] == ":":
                    j = after_label + 1
                    while j < len(line) and line[j] in " \t":
                        j += 1
                    raw_dest = ""
                    ok = False
                    if j < len(line) and line[j] == "<":
                        k = j + 1
                        buf: list[str] = []
                        while k < len(line):
                            c = line[k]
                            if c == "\\" and k + 1 < len(line) and (line[k + 1] in _ASCII_PUNCT or line[k + 1] == " "):
                                buf.append(line[k:k + 2])
                                k += 2
                                continue
                            if c == "<":
                                break
                            if c == ">":
                                raw_dest = "".join(buf)
                                j = k + 1
                                ok = True
                                break
                            buf.append(c)
                            k += 1
                    elif j < len(line):
                        k = j
                        buf = []
                        depth = 0
                        while k < len(line):
                            c = line[k]
                            if c == "\\" and k + 1 < len(line) and (line[k + 1] in _ASCII_PUNCT or line[k + 1] == " "):
                                buf.append(line[k:k + 2])
                                k += 2
                                continue
                            if c in " \t":
                                break
                            if c == "(":
                                depth += 1
                                buf.append(c)
                                k += 1
                                continue
                            if c == ")":
                                if depth == 0:
                                    break
                                depth -= 1
                                buf.append(c)
                                k += 1
                                continue
                            buf.append(c)
                            k += 1
                        if depth == 0 and buf:
                            raw_dest = "".join(buf)
                            j = k
                            ok = True
                    if ok:
                        remainder = line[j:].strip()
                        if not remainder or _parse_title_only(remainder):
                            line_no, _column = _position(starts, offset + start_col)
                            definitions.append(Definition(
                                label=norm,
                                dest=_decode_destination(raw_dest),
                                line=line_no,
                                column=start_col + 1,
                                offset=offset + start_col,
                                end=offset + len(raw),
                            ))
        offset += len(raw)
    return definitions


# ---------------------------------------------------------------------------
# 链接/图片/引用式出现位置
# ---------------------------------------------------------------------------

def _parse_link_at(
    s: str,
    start: int,
    is_image: bool,
    defs_by_label: dict[str, Definition],
) -> _ParsedLink | None:
    close = _find_label_end(s, start)
    if close < 0:
        return None
    label_raw = s[start + 1:close]
    after = close + 1
    kind = "image" if is_image else "link"
    n = len(s)

    if after < n and s[after] == "(":
        parsed = _parse_inline_destination(s, after)
        if parsed is None:
            return None
        dest, end = parsed
        return _ParsedLink(kind, "inline", dest, end, start + 1, close, None, None)

    if after < n and s[after] == "[":
        ref_close = _find_ref_label_end(s, after)
        if ref_close < 0:
            return None
        ref_raw = s[after + 1:ref_close]
        collapsed = not ref_raw.strip()
        norm = _normalize_label(label_raw if collapsed else ref_raw)
        definition = defs_by_label.get(norm)
        if definition is None:
            return None
        syntax = "reference_collapsed" if collapsed else "reference_full"
        return _ParsedLink(kind, syntax, definition.dest, ref_close + 1, start + 1, close, norm, definition.line)

    norm = _normalize_label(label_raw)
    if norm:
        definition = defs_by_label.get(norm)
        if definition is not None:
            return _ParsedLink(kind, "reference_shortcut", definition.dest, close + 1, start + 1, close, norm, definition.line)
    return None


def _extract_occurrences(
    scan_text: str,
    defs_by_label: dict[str, Definition],
    starts: list[int],
) -> tuple[list[Occurrence], set[str]]:
    occurrences: list[Occurrence] = []
    used_labels: set[str] = set()
    n = len(scan_text)

    def add(parsed: _ParsedLink, marker: int) -> None:
        line, column = _position(starts, marker)
        occurrences.append(Occurrence(
            offset=marker, line=line, column=column, kind=parsed.kind,
            syntax=parsed.syntax, dest=parsed.dest, definition_line=parsed.definition_line,
        ))
        if parsed.label_norm is not None:
            used_labels.add(parsed.label_norm)

    def scan_range(begin: int, end: int, allow_links: bool) -> None:
        i = begin
        while i < end:
            c = scan_text[i]
            if c == "\\" and i + 1 < end and scan_text[i + 1] in _ASCII_PUNCT:
                i += 2
                continue
            if c == "!" and i + 1 < end and scan_text[i + 1] == "[":
                parsed = _parse_link_at(scan_text, i + 1, True, defs_by_label)
                if parsed is not None and parsed.end <= end:
                    add(parsed, i)
                    i = parsed.end
                    continue
                i += 1
                continue
            if c == "[" and allow_links:
                parsed = _parse_link_at(scan_text, i, False, defs_by_label)
                if parsed is not None and parsed.end <= end:
                    add(parsed, i)
                    # 链接文字里的图片仍会渲染（如徽章）；嵌套链接不渲染，不递归。
                    scan_range(parsed.label_start, parsed.label_end, False)
                    i = parsed.end
                    continue
                i += 1
                continue
            i += 1

    scan_range(0, n, True)

    for definition in defs_by_label.values():
        if definition.label not in used_labels:
            occurrences.append(Occurrence(
                offset=definition.offset, line=definition.line, column=definition.column,
                kind="definition", syntax="definition", dest=definition.dest,
            ))
    occurrences.sort(key=lambda occ: (occ.offset, occ.syntax))
    return occurrences, used_labels


# ---------------------------------------------------------------------------
# 锚点：GitHub 风格标题 slug + 显式 HTML id/name
# ---------------------------------------------------------------------------

def _replace_code_spans_with_content(s: str) -> str:
    out: list[str] = []
    n = len(s)
    i = 0
    while i < n:
        c = s[i]
        if c == "\\" and i + 1 < n and s[i + 1] in _ASCII_PUNCT:
            out.append(s[i:i + 2])
            i += 2
            continue
        if c == "`":
            j = i
            while j < n and s[j] == "`":
                j += 1
            run = j - i
            k = j
            close = -1
            while k < n:
                if s[k] == "\n" and not _inline_code_can_cross_newline(s, k):
                    break
                if s[k] == "`":
                    l = k
                    while l < n and s[l] == "`":
                        l += 1
                    if l - k == run:
                        close = l
                        break
                    k = l
                else:
                    k += 1
            if close >= 0:
                inner = s[j:close - run].strip() if close - run >= j else ""
                out.append(inner)
                i = close
                continue
            out.append(s[i:j])
            i = j
            continue
        out.append(c)
        i += 1
    return "".join(out)


def _heading_plain_text(content: str) -> str:
    text = _replace_code_spans_with_content(content)
    # 链接/图片只保留文字，重复两轮处理简单嵌套。
    for _ in range(2):
        text = re.sub(r"!?\[([^\]]*)\]\([^)]*\)", r"\1", text)
        text = re.sub(r"!?\[([^\]]*)\]\[[^\]]*\]", r"\1", text)
    text = re.sub(r"<[^>]+>", "", text)
    text = html.unescape(text)
    text = re.sub(r"\\([!\"#$%&'()*+,\-./:;<=>?@\[\\\]^_`{|}~])", r"\1", text)
    # 成对的下划线是强调标记；词内下划线保留（GitHub slug 保留 _）。
    text = re.sub(r"(?<![0-9A-Za-z])_+(?=\S)(.+?)(?<=\S)_+(?![0-9A-Za-z])", r"\1", text)
    return text


def _github_slug(content: str) -> str:
    text = _heading_plain_text(content)
    text = re.sub(r"\s+", " ", text).strip().lower()
    kept: list[str] = []
    for ch in text:
        if ch in " -_":
            kept.append(ch)
            continue
        cat = unicodedata.category(ch)
        if cat[0] in ("L", "N", "M") or cat == "Pc":
            kept.append(ch)
    return "".join(kept).replace(" ", "-")


def _collect_anchors(block_text: str, masked_text: str) -> frozenset[str]:
    anchors: set[str] = set()
    seen_counts: dict[str, int] = {}

    def add_heading(content: str) -> None:
        base = _github_slug(content)
        if not base:
            return
        count = seen_counts.get(base, 0)
        candidate = base if count == 0 else base + "-" + str(count)
        count += 1
        while candidate in anchors:
            candidate = base + "-" + str(count)
            count += 1
        seen_counts[base] = count
        anchors.add(candidate)

    lines = [raw.rstrip("\r\n") for raw in _lines_keepends(block_text)]
    n = len(lines)
    for idx, line in enumerate(lines):
        m = _ATX_RE.match(line)
        if m:
            content = m.group(2) or ""
            content = re.sub(r"[ \t]+#+[ \t]*$", "", content)
            add_heading(content)
            continue
        sm = _SETEXT_RE.match(line)
        if sm and idx > 0:
            prev = lines[idx - 1]
            if not prev.strip() or _ATX_RE.match(prev) or _THEMATIC_RE.match(prev):
                continue
            stripped = prev.lstrip(" ")
            if stripped.startswith(">") or _LIST_MARKER_RE.match(stripped):
                continue
            add_heading(prev.strip())

    for tag in _TAG_RE.finditer(masked_text):
        tag_name = tag.group(1).lower()
        attrs = tag.group(2)
        for attr in _ATTR_RE.finditer(attrs):
            name = attr.group(1).lower()
            if name == "name" and tag_name != "a":
                continue
            value = next((g for g in attr.groups()[1:] if g is not None), "")
            value = html.unescape(value)
            if value:
                anchors.add(value)
    return frozenset(anchors)


# ---------------------------------------------------------------------------
# 单文档分析
# ---------------------------------------------------------------------------

def analyze_document(text: str) -> DocumentAnalysis:
    starts = _line_starts(text)
    block_text, stats = _mask_block_code(text)

    probe, _ = _mask_inline_code(block_text)
    comment_spans = [(m.start(), m.end()) for m in _COMMENT_RE.finditer(probe)]
    if comment_spans:
        block_text = _mask_spans(block_text, comment_spans)
    stats["html_comments"] = len(comment_spans)

    masked_text, inline_spans = _mask_inline_code(block_text)
    stats["code_inline_spans"] = inline_spans

    definitions = _extract_definitions(block_text, starts)
    stats["definitions"] = len(definitions)
    # 引用定义本身不是渲染出的链接；从扫描文本中遮掉，未使用的定义稍后单独检查。
    scan_text = _mask_spans(masked_text, [(d.offset, d.end) for d in definitions])

    defs_by_label: dict[str, Definition] = {}
    for d in definitions:
        defs_by_label.setdefault(d.label, d)

    occurrences, _used = _extract_occurrences(scan_text, defs_by_label, starts)
    anchors = _collect_anchors(block_text, masked_text)
    return DocumentAnalysis(starts, definitions, occurrences, anchors, stats)


# ---------------------------------------------------------------------------
# 范围、目标检查、报告
# ---------------------------------------------------------------------------

def _display_path(path: Path, root: Path) -> str:
    try:
        return path.resolve().relative_to(root.resolve()).as_posix()
    except ValueError:
        pass
    try:
        return path.resolve().relative_to(Path.cwd().resolve()).as_posix()
    except ValueError:
        return path.resolve().as_posix()


def _has_unc_prefix(value: str) -> bool:
    return bool(_UNC_PREFIX_RE.match(value))


def _path_hint(candidate: Path, root: Path) -> str:
    try:
        return candidate.relative_to(root).as_posix()
    except ValueError:
        return candidate.as_posix()


def _resolved_source_reason(resolved: Path, root: Path) -> str | None:
    try:
        rel = resolved.relative_to(root)
    except ValueError:
        return "outside-root"
    if rel.parts and rel.parts[0].lower() in ANCHOR_DENIED_TOP_DIRS:
        return "denied-directory"
    return None


def _classify_source(candidate: Path, root: Path) -> tuple[Path | None, str | None]:
    if _has_unc_prefix(str(candidate)):
        return None, "unc-address"
    try:
        resolved = candidate.resolve(strict=False)
    except (OSError, RuntimeError):
        return None, "unresolvable-path"
    return resolved, _resolved_source_reason(resolved, root)


def _source_skip_entry(path: str, reason: str, resolved: Path | None = None, argument: str | None = None) -> dict:
    entry = {"type": "source", "path": path, "reason": reason}
    if resolved is not None:
        entry["resolved"] = resolved.as_posix()
    if argument is not None:
        entry["argument"] = argument
    return entry


def _walk_allowed_markdown(directory: Path, root_path: Path, source_skips: list[dict]) -> list[Path]:
    """显式目录递归：不进入 data/config/.git，不跟随符号链接目录。"""
    found: list[Path] = []
    for dirpath, dirnames, filenames in os.walk(directory, topdown=True, followlinks=False):
        current = Path(dirpath)
        kept: list[str] = []
        for name in sorted(dirnames):
            child = current / name
            if child.is_symlink():
                resolved, reason = _classify_source(child, root_path)
                if reason:
                    source_skips.append(_source_skip_entry(_path_hint(child, root_path), reason, resolved))
                continue
            reason = _resolved_source_reason(child, root_path)
            if reason:
                source_skips.append(_source_skip_entry(_path_hint(child, root_path), reason, child))
                continue
            kept.append(name)
        dirnames[:] = kept
        for name in sorted(filenames):
            if name.endswith(".md"):
                found.append(current / name)
    return found


def _collect_documents(paths, root_path: Path) -> tuple[list[Path], dict, list[dict]]:
    raw_args = list(paths or [])
    source_skips: list[dict] = []
    if not raw_args:
        if not root_path.is_dir():
            raise InputError(f"根目录不存在或不是目录: {root_path}")
        files: list[Path] = []
        seen: set[str] = set()
        for pattern in DEFAULT_PATTERNS:
            for candidate in sorted(root_path.glob(pattern)):
                resolved, reason = _classify_source(candidate, root_path)
                if reason:
                    source_skips.append(_source_skip_entry(_path_hint(candidate, root_path), reason, resolved))
                    continue
                if resolved is not None and resolved.is_file():
                    key = os.path.normcase(str(resolved))
                    if key not in seen:
                        seen.add(key)
                        files.append(resolved)
        files.sort(key=lambda p: _display_path(p, root_path))
        if not files:
            details = "; ".join(
                f"{entry.get('path')} ({entry.get('reason')})" for entry in source_skips[:8]
            )
            suffix = f"（已跳过: {details}）" if details else ""
            raise InputError(f"默认范围内没有找到允许的 Markdown 文档: {root_path}{suffix}")
        scope = {
            "mode": "default",
            "description": DEFAULT_SCOPE_TEXT,
            "patterns": list(DEFAULT_PATTERNS),
            "files": [_display_path(p, root_path) for p in files],
            "file_count": len(files),
        }
        return files, scope, source_skips

    cwd = Path.cwd()
    files = []
    seen = set()
    for raw in raw_args:
        candidate = Path(raw)
        if not candidate.is_absolute():
            candidate = cwd / candidate
        candidate = Path(os.path.abspath(str(candidate)))
        if _has_unc_prefix(str(candidate)):
            source_skips.append(_source_skip_entry(str(raw), "unc-address", None, str(raw)))
            continue
        resolved, reason = _classify_source(candidate, root_path)
        if reason:
            source_skips.append(_source_skip_entry(str(raw), reason, resolved, str(raw)))
            continue
        if not resolved.exists():
            raise InputError(f"指定的文档或目录不存在: {raw}")
        if resolved.is_dir():
            found = _walk_allowed_markdown(resolved, root_path, source_skips)
            if not found:
                raise InputError(f"目录中没有 Markdown 文档: {raw}")
            candidates = sorted(found)
        elif resolved.is_file():
            candidates = [resolved]
        else:
            raise InputError(f"既不是文件也不是目录: {raw}")
        for item in candidates:
            item_resolved, item_reason = _classify_source(item, root_path)
            if item_reason:
                source_skips.append(_source_skip_entry(_path_hint(item, root_path), item_reason, item_resolved))
                continue
            if item_resolved is None or not item_resolved.is_file():
                continue
            key = os.path.normcase(str(item_resolved))
            if key not in seen:
                seen.add(key)
                files.append(item_resolved)
    if not files:
        details = "; ".join(
            f"{entry.get('path')} ({entry.get('reason')})" for entry in source_skips[:8]
        )
        raise InputError(f"没有可检查的允许 Markdown 文档（已跳过: {details or '无'}）")
    files.sort(key=lambda p: _display_path(p, root_path))
    scope = {
        "mode": "explicit",
        "description": f"显式指定的文档/目录（{len(raw_args)} 个参数；目录递归 *.md）",
        "patterns": [],
        "arguments": [str(a) for a in raw_args],
        "files": [_display_path(p, root_path) for p in files],
        "file_count": len(files),
    }
    return files, scope, source_skips


def _is_external(dest: str) -> bool:
    return _has_unc_prefix(dest) or bool(_SCHEME_RE.match(dest))


def _anchor_read_allowed(target: Path, root: Path) -> bool:
    if _has_unc_prefix(str(target)):
        return False
    try:
        resolved = target.resolve(strict=False)
    except (OSError, RuntimeError):
        return False
    try:
        rel = resolved.relative_to(root.resolve())
    except ValueError:
        return False
    if rel.parts and rel.parts[0].lower() in ANCHOR_DENIED_TOP_DIRS:
        return False
    if resolved.suffix.lower() not in MARKDOWN_SUFFIXES:
        return False
    try:
        return resolved.is_file()
    except OSError:
        return False


def _issue(display: str, occ: Occurrence, reason: str, resolved: str | None = None, anchor: str | None = None) -> dict:
    return {
        "path": display,
        "line": occ.line,
        "column": occ.column,
        "kind": occ.kind,
        "syntax": occ.syntax,
        "target": occ.dest,
        "reason": reason,
        "resolved": resolved,
        "anchor": anchor,
        "definition_line": occ.definition_line,
    }


def _skipped_issue(display: str, occ: Occurrence, reason: str, resolved: str | None = None, anchor: str | None = None) -> dict:
    entry = _issue(display, occ, reason, resolved, anchor)
    entry["type"] = "target"
    return entry


_COUNT_KEYS = (
    "documents", "links_total", "local_checked", "external_skipped", "empty_skipped",
    "sources_skipped", "targets_skipped",
    "images", "references", "definitions", "anchors_checked", "anchors_skipped", "missing",
    "code_fenced_blocks", "code_indented_blocks", "code_inline_spans", "html_comments",
)


def check_documents(paths=None, *, root=None) -> dict:
    """检查显式文档/目录，或默认仓库文档；返回可 JSON 序列化的报告。"""
    if root is not None and _has_unc_prefix(str(root)):
        raise InputError(f"根目录不能是 UNC 地址: {root}")
    root_path = Path(root).expanduser().resolve() if root is not None else ROOT
    if root is not None and not root_path.is_dir():
        raise InputError(f"根目录不存在或不是目录: {root}")
    files, scope, source_skips = _collect_documents(paths, root_path)

    counts = {key: 0 for key in _COUNT_KEYS}
    counts["sources_skipped"] = len(source_skips)
    skipped: list[dict] = list(source_skips)
    missing: list[dict] = []
    anchor_cache: dict[Path, frozenset[str]] = {}

    for src in files:
        display = _display_path(src, root_path)
        try:
            text = src.read_text(encoding="utf-8-sig")
        except (OSError, UnicodeDecodeError) as exc:
            raise InputError(f"无法读取文档 {display}: {exc}") from exc
        analysis = analyze_document(text)
        anchor_cache[src] = analysis.anchors
        counts["documents"] += 1
        for key in ("code_fenced_blocks", "code_indented_blocks", "code_inline_spans", "html_comments", "definitions"):
            counts[key] += analysis.stats.get(key, 0)

        for occ in analysis.occurrences:
            counts["links_total"] += 1
            if occ.kind == "image":
                counts["images"] += 1
            if occ.syntax.startswith("reference"):
                counts["references"] += 1

            if occ.dest == "":
                counts["empty_skipped"] += 1
                continue
            if _is_external(occ.dest):
                counts["external_skipped"] += 1
                if "\\" in occ.dest[:2]:
                    counts["targets_skipped"] += 1
                    skipped.append(_skipped_issue(display, occ, "unc-address"))
                continue

            path_and_query, _, raw_fragment = occ.dest.partition("#")
            raw_path, _, _query = path_and_query.partition("?")
            try:
                decoded_path = urllib.parse.unquote(raw_path, encoding="utf-8", errors="strict") if raw_path else ""
                fragment = urllib.parse.unquote(raw_fragment, encoding="utf-8", errors="strict") if raw_fragment else ""
            except UnicodeDecodeError:
                counts["local_checked"] += 1
                missing.append(_issue(display, occ, "invalid-target"))
                continue

            if _has_unc_prefix(decoded_path):
                counts["external_skipped"] += 1
                counts["targets_skipped"] += 1
                skipped.append(_skipped_issue(display, occ, "unc-address"))
                continue
            if _SCHEME_RE.match(decoded_path):
                counts["external_skipped"] += 1
                continue

            counts["local_checked"] += 1
            if not decoded_path:
                target = src
            elif decoded_path.startswith("/"):
                target = Path(os.path.normpath(str(root_path / decoded_path.lstrip("/"))))
            else:
                target = Path(os.path.normpath(str(src.parent / decoded_path)))
            target = Path(os.path.abspath(str(target)))

            # 路径边界：先在词法归一化路径上判断，越界时不 resolve/exists/读取。
            if not target.is_relative_to(root_path):
                counts["targets_skipped"] += 1
                if fragment:
                    counts["anchors_skipped"] += 1
                skipped.append(_skipped_issue(display, occ, "outside-root", target.as_posix(), fragment or None))
                continue
            try:
                resolved_target = target.resolve(strict=False)
            except (OSError, RuntimeError):
                counts["targets_skipped"] += 1
                if fragment:
                    counts["anchors_skipped"] += 1
                skipped.append(_skipped_issue(display, occ, "unresolvable-path", None, fragment or None))
                continue
            if not resolved_target.is_relative_to(root_path):
                counts["targets_skipped"] += 1
                if fragment:
                    counts["anchors_skipped"] += 1
                skipped.append(_skipped_issue(display, occ, "outside-root", resolved_target.as_posix(), fragment or None))
                continue
            try:
                rel_target = resolved_target.relative_to(root_path)
            except ValueError:
                counts["targets_skipped"] += 1
                if fragment:
                    counts["anchors_skipped"] += 1
                skipped.append(_skipped_issue(display, occ, "outside-root", resolved_target.as_posix(), fragment or None))
                continue
            if rel_target.parts and rel_target.parts[0].lower() in ANCHOR_DENIED_TOP_DIRS:
                counts["targets_skipped"] += 1
                if fragment:
                    counts["anchors_skipped"] += 1
                skipped.append(_skipped_issue(display, occ, "denied-directory", _display_path(resolved_target, root_path), fragment or None))
                continue

            target = resolved_target
            resolved_display = _display_path(target, root_path)
            try:
                exists = target.exists()
            except OSError:
                missing.append(_issue(display, occ, "invalid-target", resolved_display))
                continue
            if not exists:
                missing.append(_issue(display, occ, "file-not-found", resolved_display))
                continue

            if fragment:
                if target.is_file() and target.suffix.lower() in MARKDOWN_SUFFIXES and _anchor_read_allowed(target, root_path):
                    counts["anchors_checked"] += 1
                    anchors = anchor_cache.get(target)
                    if anchors is None:
                        try:
                            target_text = target.read_text(encoding="utf-8-sig")
                        except (OSError, UnicodeDecodeError):
                            missing.append(_issue(display, occ, "unreadable-target", resolved_display, fragment))
                            continue
                        anchors = analyze_document(target_text).anchors
                        anchor_cache[target] = anchors
                    if fragment not in anchors:
                        missing.append(_issue(display, occ, "anchor-not-found", resolved_display, fragment))
                else:
                    counts["anchors_skipped"] += 1
                    counts["targets_skipped"] += 1
                    skipped.append(_skipped_issue(display, occ, "anchor-not-validated", resolved_display, fragment))

    missing.sort(key=lambda item: (item["path"], item["line"], item["column"], item["reason"], item["target"]))
    skipped.sort(key=lambda item: (
        str(item.get("type", "")), str(item.get("path", "")), int(item.get("line", 0) or 0),
        int(item.get("column", 0) or 0), str(item.get("reason", "")), str(item.get("target", "")),
    ))
    counts["missing"] = len(missing)
    return {
        "ok": not missing,
        "root": str(root_path),
        "scope": scope,
        "counts": counts,
        "missing": missing,
        "skipped": skipped,
        "limitations": list(LIMITATIONS),
    }


def _format_issue(item: dict) -> str:
    extra = ""
    if item.get("definition_line"):
        extra = f", 定义行 {item['definition_line']}"
    anchor = f", anchor={item['anchor']!r}" if item.get("anchor") else ""
    return (
        f"  {item['path']}:{item['line']}:{item['column']}: {item['reason']}: "
        f"{item['target']} [{item['kind']}/{item['syntax']}{extra}{anchor}]"
    )


def format_report(report: dict) -> str:
    c = report["counts"]
    scope = report["scope"]
    lines = [
        "check_docs_links: " + ("OK" if report["ok"] else "FAIL"),
        f"范围: {scope['description']}（{scope['file_count']} 个文档）",
        (
            f"数量: 文档 {c['documents']}；链接/目标条目 {c['links_total']}"
            f"（本地检查 {c['local_checked']}，外部跳过 {c['external_skipped']}，空目标跳过 {c['empty_skipped']}）；"
            f"图片 {c['images']}；引用式 {c['references']}；引用定义 {c['definitions']}；"
            f"锚点 已校验 {c['anchors_checked']}，未校验 {c['anchors_skipped']}；缺失 {c['missing']}；"
            f"源跳过 {c['sources_skipped']}，越界/受限目标跳过 {c['targets_skipped']}"
        ),
        (
            f"忽略: 围栏代码块 {c['code_fenced_blocks']}；缩进代码块 {c['code_indented_blocks']}；"
            f"行内代码 {c['code_inline_spans']}；HTML 注释 {c['html_comments']}"
        ),
        f"缺失: {c['missing']}",
    ]
    for item in report["missing"]:
        lines.append(_format_issue(item))
    lines.append(f"跳过: {len(report['skipped'])}")
    for item in report["skipped"]:
        if item.get("type") == "source":
            resolved = f" -> {item['resolved']}" if item.get("resolved") else ""
            lines.append(f"  source: {item['path']} [{item['reason']}]{resolved}")
        else:
            lines.append(_format_issue(item))
    lines.append("限制:")
    for limitation in report["limitations"]:
        lines.append("  - " + limitation)
    return "\n".join(lines)


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(
        prog="check_docs_links.py",
        description="真实解析 Markdown 本地链接/图片/引用式引用并检查缺失；只读，不扫配置或数据。",
    )
    parser.add_argument("paths", nargs="*", help="只检查这些 Markdown 文件或目录（目录递归 *.md）；省略则检查仓库文档")
    parser.add_argument("--root", default=None, help=f"仓库根（默认 {ROOT}）；用于默认范围、显示路径与 / 根相对链接")
    parser.add_argument("--json", action="store_true", help="输出 JSON 报告（计数、范围、缺失、限制）")
    args = parser.parse_args(argv)
    try:
        report = check_documents(args.paths, root=args.root)
    except InputError as exc:
        print(f"check_docs_links: 输入错误: {exc}", file=sys.stderr)
        return 2
    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        print(format_report(report))
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
