"""llm.streaming · SSE（Server-Sent Events）增量解析。

只做协议解析，不发网络、不判断模型能力、不保存正文。输入可按任意字节边界切分：
- 用 UTF-8 增量解码器处理跨包的多字节字符；
- 跨包的 ``data:`` 字段、CRLF/LF/CR 行结束、多行 ``data:`` 合并、注释心跳与空事件；
- 只有空行才派发事件；文件结束时没有终止空行的半截事件不派发（``pending`` 为 True）。

事件数据的 JSON 语义、``[DONE]``、finish_reason 与用量由调用方（providers）解释。
"""
from __future__ import annotations

import codecs
from dataclasses import dataclass


@dataclass(frozen=True)
class SSEEvent:
    """一个完整 SSE 事件。``data`` 是多行 data 字段用换行拼接后的文本。"""

    event: str
    data: str
    id: str | None = None
    retry_ms: int | None = None


class SSEParser:
    """增量 SSE 行解析器；每次 ``feed`` 只返回已经由空行结束的事件。"""

    def __init__(self) -> None:
        self._decoder = codecs.getincrementaldecoder("utf-8")("strict")
        self._buffer = ""
        self._data: list[str] = []
        self._event = ""
        self._last_id: str | None = None
        self._retry_ms: int | None = None
        self._first_text = True
        self._saw_bytes = False
        self._saw_text = False
        self.comment_lines = 0
        self.blank_lines = 0
        self.pending = False

    def feed(self, chunk: bytes | bytearray | memoryview | str) -> list[SSEEvent]:
        """喂入网络字节片段或已解码文本，返回本片段结束的全部事件。"""
        if isinstance(chunk, str):
            if self._saw_bytes:
                raise TypeError("SSE 输入不能混用字节与文本")
            self._saw_text = True
            text = chunk
        else:
            if self._saw_text:
                raise TypeError("SSE 输入不能混用字节与文本")
            self._saw_bytes = True
            # final=False：多字节 UTF-8 字符被切在两个网络包之间时保留未完成字节。
            text = self._decoder.decode(bytes(chunk), final=False)
        if self._first_text and text:
            self._first_text = False
            if text.startswith("\ufeff"):  # SSE 规范允许开头 UTF-8 BOM
                text = text[1:]
        self._buffer += text
        return self._drain_lines()

    def finish(self) -> list[SSEEvent]:
        """输入结束：冲刷解码器并处理完整行；半截事件不派发。

        UTF-8 末尾仍有未完成的字节时抛出 ``UnicodeDecodeError``，由调用方转成协议错误。
        """
        self._buffer += self._decoder.decode(b"", final=True)
        events = self._drain_lines()
        trailing = self._buffer
        if trailing:
            # 结束前最后一个没有换行符（或只有行结束符）的行按字段处理，但不派发。
            if trailing.endswith("\r"):
                trailing = trailing[:-1]
            if trailing:
                self._process_line(trailing, events)
            self._buffer = ""
        self.pending = bool(self._data)
        # 结束时不派发未闭合事件；清空以免后续误用。
        self._data = []
        self._event = ""
        self._retry_ms = None
        return events

    # ---------------------------------------------------------------- 内部

    def _drain_lines(self) -> list[SSEEvent]:
        events: list[SSEEvent] = []
        while True:
            found = self._next_line_break()
            if found is None:
                break
            pos, width = found
            line = self._buffer[:pos]
            self._buffer = self._buffer[pos + width:]
            self._process_line(line, events)
        return events

    def _next_line_break(self) -> tuple[int, int] | None:
        """返回最早行结束符的位置与宽度；末尾孤立 CR 可能是被切开的 CRLF，先等下一包。"""
        buf = self._buffer
        for pos, ch in enumerate(buf):
            if ch == "\n":
                return pos, 1
            if ch == "\r":
                if pos + 1 >= len(buf):
                    return None
                return pos, 2 if buf[pos + 1] == "\n" else 1
        return None

    def _process_line(self, line: str, events: list[SSEEvent]) -> None:
        if line == "":
            self.blank_lines += 1
            if self._data:
                events.append(
                    SSEEvent(
                        event=self._event or "message",
                        data="\n".join(self._data),
                        id=self._last_id,
                        retry_ms=self._retry_ms,
                    )
                )
            self._data = []
            self._event = ""
            self._retry_ms = None
            return
        if line.startswith(":"):
            # 注释行（含服务端心跳）不产生事件，也不改变 data/event。
            self.comment_lines += 1
            return
        if ":" in line:
            field, value = line.split(":", 1)
            if value.startswith(" "):
                value = value[1:]
        else:
            field, value = line, ""
        if field == "data":
            self._data.append(value)
        elif field == "event":
            self._event = value
        elif field == "id":
            if "\x00" not in value:
                self._last_id = value
        elif field == "retry":
            if value.isascii() and value.isdigit():
                self._retry_ms = int(value)
        # 其它字段按 SSE 规范忽略
