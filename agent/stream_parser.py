"""Инкрементальный разбор потокового JSON-ответа LLM №2 (`AgentResponse`).

LLM возвращает JSON вида:
    {"status": "success", "content": [{"type":"image","image_id":125},
                                      {"type":"text","content":"..."}, ...]}

Чтобы отправлять текст в Telegram по мере генерации, разбираем JSON по мере поступления
токенов: события `status` / `text_start` / `text_delta` / `text_end` / `image`.
"""

from __future__ import annotations

import json
import re

from agent.errors import AgentLLMError

STATUS_RE = re.compile(r'"status"\s*:\s*"([a-z_]+)"')
CONTENT_RE = re.compile(r'"content"\s*:\s*\[')
TYPE_RE = re.compile(r'"type"\s*:\s*"([a-z_]+)"')
CONTENT_STR_RE = re.compile(r'"content"\s*:\s*"')

_ESCAPES = {'"': '"', "\\": "\\", "/": "/", "n": "\n", "t": "\t", "r": "\r", "b": "\b", "f": "\f"}


class StreamingResponseParser:
    """Потоковый парсер `AgentResponse`: принимает куски текста LLM, отдаёт события блоков."""

    def __init__(self) -> None:
        self.buf = ""
        self.cursor = 0
        self.status: str | None = None
        self.arr_done = False
        self.state = "seek_array"
        self.item_start: int | None = None
        self.item_type: str | None = None
        self.type_end: int = 0
        self.content_pos: int = 0
        self.text_parts: list[str] = []

    # --- публичный интерфейс ---

    def feed(self, chunk: str) -> list[dict]:
        if chunk:
            self.buf += chunk
        events: list[dict] = []
        while True:
            progressed = self._step(events)
            if not progressed:
                break
        return events

    def finalize(self) -> None:
        if self.status is None:
            raise AgentLLMError("LLM не вернула поле status в ответе")
        if not self.arr_done:
            raise AgentLLMError("LLM вернула неполный JSON-ответ")

    def final_options(self) -> list[str]:
        """Варианты-кнопки из поля options (читается после finalize)."""
        try:
            payload = json.loads(self.buf)
        except (ValueError, TypeError):
            return []
        raw = payload.get("options") if isinstance(payload, dict) else None
        if not isinstance(raw, list):
            return []
        return [item for item in raw if isinstance(item, str)]

    # --- шаги разбора ---

    def _step(self, events: list[dict]) -> bool:
        if self.state == "seek_array":
            return self._step_seek(events)
        if self.state == "between":
            return self._step_between(events)
        if self.state == "item":
            return self._step_item(events)
        if self.state == "text":
            return self._step_text(events)
        if self.state == "text_tail":
            return self._step_text_tail()
        return False

    def _step_seek(self, events: list[dict]) -> bool:
        if self.status is None:
            match = STATUS_RE.search(self.buf)
            if not match:
                return False
            self.status = match.group(1)
            events.append({"type": "status", "status": self.status})
            return True
        match = CONTENT_RE.search(self.buf)
        if not match:
            return False
        self.cursor = match.end()
        self.state = "between"
        return True

    def _step_between(self, events: list[dict]) -> bool:
        while self.cursor < len(self.buf) and self.buf[self.cursor] in " \n\r\t,":
            self.cursor += 1
        if self.cursor >= len(self.buf):
            return False
        char = self.buf[self.cursor]
        if char == "]":
            self.arr_done = True
            self.cursor += 1
            self.state = "done"
            return False
        if char != "{":
            raise AgentLLMError("Некорректный JSON ответа LLM: ожидался объект блока")
        self.item_start = self.cursor
        self.item_type = None
        self.type_end = self.cursor
        self.content_pos = 0
        self.text_parts = []
        self.state = "item"
        return True

    def _step_item(self, events: list[dict]) -> bool:
        assert self.item_start is not None
        if self.item_type is None:
            match = TYPE_RE.search(self.buf, self.item_start)
            if not match:
                return False
            self.item_type = match.group(1)
            self.type_end = match.end()

        if self.item_type == "image":
            end = self._find_item_end(self.item_start)
            if end is None:
                return False
            raw = self.buf[self.item_start : end + 1]
            try:
                payload = json.loads(raw)
            except json.JSONDecodeError as exc:
                raise AgentLLMError(f"Некорректный JSON блока изображения: {exc}") from exc
            image_id = payload.get("image_id") if isinstance(payload, dict) else None
            if isinstance(image_id, bool) or not isinstance(image_id, int):
                events.append({"type": "block_error", "error": "У блока изображения нет целого image_id"})
            else:
                events.append({"type": "image", "image_id": image_id})
            self.cursor = end + 1
            self.item_start = None
            self.state = "between"
            return True

        if self.item_type != "text":
            end = self._find_item_end(self.item_start)
            if end is None:
                return False
            events.append({"type": "block_error", "error": f"неизвестный тип блока: {self.item_type}"})
            self.cursor = end + 1
            self.item_start = None
            self.state = "between"
            return True

        # текстовый блок: ищем начало строки "content"
        match = CONTENT_STR_RE.search(self.buf, max(self.item_start, self.type_end))
        if not match:
            end = self._find_item_end(self.item_start)
            if end is None:
                return False
            self._emit_whole_text_item(end, events)
            return True
        self.content_pos = match.end()
        self.text_parts = []
        events.append({"type": "text_start"})
        self.state = "text"
        return True

    def _emit_whole_text_item(self, end: int, events: list[dict]) -> None:
        assert self.item_start is not None
        raw = self.buf[self.item_start : end + 1]
        try:
            payload = json.loads(raw)
        except json.JSONDecodeError as exc:
            raise AgentLLMError(f"Некорректный JSON текстового блока: {exc}") from exc
        content = payload.get("content") if isinstance(payload, dict) else None
        if not isinstance(content, str) or not content.strip():
            events.append({"type": "block_error", "error": "пустой текстовый блок"})
        else:
            events.append({"type": "text_start"})
            events.append({"type": "text_delta", "text": content})
            events.append({"type": "text_end", "text": content})
        self.cursor = end + 1
        self.item_start = None
        self.state = "between"

    def _step_text(self, events: list[dict]) -> bool:
        pos = self.content_pos
        out: list[str] = []
        closed = False
        while pos < len(self.buf):
            char = self.buf[pos]
            if char == "\\":
                if pos + 1 >= len(self.buf):
                    break
                escape = self.buf[pos + 1]
                if escape == "u":
                    if pos + 6 > len(self.buf):
                        break
                    try:
                        code = int(self.buf[pos + 2 : pos + 6], 16)
                    except ValueError as exc:
                        raise AgentLLMError("Некорректная escape-последовательность в ответе LLM") from exc
                    if 0xD800 <= code <= 0xDBFF:
                        # high surrogate: ждём следующую пару escape-последовательностей (эмодзи)
                        if pos + 12 > len(self.buf):
                            tail = self.buf[pos + 6 :]
                            if tail and not tail.startswith("\\"):
                                out.append("\ufffd")
                                pos += 6
                                continue
                            break
                        if self.buf[pos + 6 : pos + 8] == "\\u":
                            try:
                                low = int(self.buf[pos + 8 : pos + 12], 16)
                            except ValueError as exc:
                                raise AgentLLMError("Некорректная escape-последовательность в ответе LLM") from exc
                            if 0xDC00 <= low <= 0xDFFF:
                                out.append(chr(0x10000 + ((code - 0xD800) << 10) + (low - 0xDC00)))
                                pos += 12
                                continue
                        out.append("\ufffd")
                        pos += 6
                        continue
                    if 0xDC00 <= code <= 0xDFFF:
                        out.append("\ufffd")
                        pos += 6
                        continue
                    out.append(chr(code))
                    pos += 6
                    continue
                if escape not in _ESCAPES:
                    raise AgentLLMError("Некорректная escape-последовательность в ответе LLM")
                out.append(_ESCAPES[escape])
                pos += 2
                continue
            if char == '"':
                if out:
                    text = "".join(out)
                    self.text_parts.append(text)
                    events.append({"type": "text_delta", "text": text})
                events.append({"type": "text_end", "text": "".join(self.text_parts)})
                self.content_pos = pos + 1
                self.state = "text_tail"
                closed = True
                break
            out.append(char)
            pos += 1
        if closed:
            return True
        if out:
            text = "".join(out)
            self.text_parts.append(text)
            events.append({"type": "text_delta", "text": text})
            self.content_pos = pos
        elif pos != self.content_pos:
            self.content_pos = pos
        return False

    def _step_text_tail(self) -> bool:
        index = self.buf.find("}", self.content_pos)
        if index == -1:
            return False
        self.cursor = index + 1
        self.item_start = None
        self.state = "between"
        return True

    def _find_item_end(self, start: int) -> int | None:
        """Индекс закрывающей `}` объекта блока (с учётом строк и вложенности) или None."""
        depth = 0
        in_string = False
        escaped = False
        for index in range(start, len(self.buf)):
            char = self.buf[index]
            if in_string:
                if escaped:
                    escaped = False
                elif char == "\\":
                    escaped = True
                elif char == '"':
                    in_string = False
                continue
            if char == '"':
                in_string = True
            elif char == "{":
                depth += 1
            elif char == "}":
                depth -= 1
                if depth == 0:
                    return index
        return None
