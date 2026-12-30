"""Инкрементальный разбор потокового JSON-ответа LLM №2 (`AgentResponse`).

LLM возвращает JSON вида:
    {"status": "success", "content": [{"type":"image","image_id":125},
                                      {"type":"text","content":"..."}, ...]}

Чтобы отправлять текст в Telegram по мере генерации, разбираем JSON по мере поступления
токенов: события `status` / `text_start` / `text_delta` / `text_end` / `image`.
Парсер идёт по JSON-структуре (ключи и строки), а не ищет слова регулярками по буферу,
поэтому текст документа со словами `status`, `type` или `content` его не ломает.
"""

from __future__ import annotations

import json

from agent.errors import AgentLLMError

_ESCAPES = {'"': '"', "\\": "\\", "/": "/", "n": "\n", "t": "\t", "r": "\r", "b": "\b", "f": "\f"}
_WS = " \n\r\t"


class StreamingResponseParser:
    """Потоковый парсер `AgentResponse`: принимает куски текста LLM, отдаёт события блоков."""

    def __init__(self) -> None:
        self.buf = ""
        self.pos = 0
        self.status: str | None = None
        self.arr_done = False
        self.state = "top_start"
        self.item_start: int | None = None
        self.item_type: str | None = None
        self.item_content_started = False
        self._skip_start = 0
        self._skip_return = "top_key"
        self.text_parts: list[str] = []

    # --- публичный интерфейс ---

    def feed(self, chunk: str) -> list[dict]:
        if chunk:
            self.buf += chunk
        events: list[dict] = []
        while self._step(events):
            pass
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

    # --- низкоуровневые помощники ---

    def _skip_ws(self) -> None:
        while self.pos < len(self.buf) and self.buf[self.pos] in _WS:
            self.pos += 1

    def _scan_string_end(self, start: int) -> int | None:
        """Вернуть индекс после закрывающей кавычки JSON-строки или None (ещё не вся)."""
        if start >= len(self.buf) or self.buf[start] != '"':
            return None
        index = start + 1
        while index < len(self.buf):
            char = self.buf[index]
            if char == "\\":
                if index + 1 >= len(self.buf):
                    return None
                index += 2
                continue
            if char == '"':
                return index + 1
            index += 1
        return None

    def _read_string(self, start: int) -> tuple[str, int] | None:
        end = self._scan_string_end(start)
        if end is None:
            return None
        try:
            value = json.loads(self.buf[start:end])
        except (ValueError, TypeError) as exc:
            raise AgentLLMError("Некорректная строка в JSON-ответе LLM") from exc
        if not isinstance(value, str):
            raise AgentLLMError("Ожидалась строка в JSON-ответе LLM")
        return value, end

    def _skip_value(self, start: int) -> int | None:
        """Пропустить JSON-значение с позиции start; вернуть индекс после него или None."""
        index = start
        while index < len(self.buf) and self.buf[index] in _WS:
            index += 1
        if index >= len(self.buf):
            return None
        char = self.buf[index]
        if char == '"':
            return self._scan_string_end(index)
        if char in "[{":
            stack = ["]" if char == "[" else "}"]
            index += 1
            while index < len(self.buf):
                ch = self.buf[index]
                if ch == '"':
                    end = self._scan_string_end(index)
                    if end is None:
                        return None
                    index = end
                    continue
                if ch in "[{":
                    stack.append("]" if ch == "[" else "}")
                elif ch in "]}":
                    if not stack or stack.pop() != ch:
                        raise AgentLLMError("Некорректный JSON ответа LLM: несогласованные скобки")
                    if not stack:
                        return index + 1
                index += 1
            return None
        # число / true / false / null — завершается разделителем
        while index < len(self.buf):
            ch = self.buf[index]
            if ch in _WS or ch in ",]}":
                return index
            index += 1
        return None

    def _parse_key(self) -> str | None:
        """Прочитать очередной ключ объекта (позиция на кавычке) и перейти после ':'."""
        read = self._read_string(self.pos)
        if read is None:
            return None
        key, self.pos = read
        self._skip_ws()
        if self.pos >= len(self.buf):
            # откатываемся к началу ключа, чтобы не потерять состояние при следующем чанке
            self.pos = self.buf.find(key)  # значение не используется, ниже восстановим
            raise _NeedMoreData
        if self.buf[self.pos] != ":":
            raise AgentLLMError("Некорректный JSON ответа LLM: ожидалось ':'")
        self.pos += 1
        return key

    # --- шаги разбора ---

    def _step(self, events: list[dict]) -> bool:
        if self.state == "top_start":
            self._skip_ws()
            if self.pos >= len(self.buf):
                return False
            if self.buf[self.pos] != "{":
                raise AgentLLMError("Ответ LLM должен быть JSON-объектом")
            self.pos += 1
            self.state = "top_key"
            return True
        if self.state == "top_key":
            return self._step_top_key(events)
        if self.state == "status_value":
            self._skip_ws()
            if self.pos >= len(self.buf):
                return False
            read = self._read_string(self.pos)
            if read is None:
                return False
            self.status, self.pos = read
            events.append({"type": "status", "status": self.status})
            self.state = "top_key"
            return True
        if self.state == "skip_value":
            end = self._skip_value(self._skip_start)
            if end is None:
                return False
            self.pos = end
            self.state = self._skip_return
            return True
        if self.state == "array_value":
            self._skip_ws()
            if self.pos >= len(self.buf):
                return False
            if self.buf[self.pos] != "[":
                raise AgentLLMError("Некорректный JSON ответа LLM: content должен быть массивом")
            self.pos += 1
            self.state = "array_between"
            return True
        if self.state == "array_between":
            return self._step_between(events)
        if self.state == "item_key":
            return self._step_item_key(events)
        if self.state == "item_type_value":
            self._skip_ws()
            if self.pos >= len(self.buf):
                return False
            read = self._read_string(self.pos)
            if read is None:
                return False
            self.item_type, self.pos = read
            self.state = "item_key"
            return True
        if self.state == "text":
            return self._step_text(events)
        return False

    def _step_top_key(self, events: list[dict]) -> bool:
        self._skip_ws()
        if self.pos >= len(self.buf):
            return False
        char = self.buf[self.pos]
        if char == "}":
            self.pos += 1
            self.state = "done"
            return True
        if char == ",":
            self.pos += 1
            return True
        if char != '"':
            raise AgentLLMError("Некорректный JSON ответа LLM: ожидался ключ объекта")
        key_start = self.pos
        read = self._read_string(key_start)
        if read is None:
            return False
        key, self.pos = read
        self._skip_ws()
        if self.pos >= len(self.buf):
            self.pos = key_start
            return False
        if self.buf[self.pos] != ":":
            raise AgentLLMError("Некорректный JSON ответа LLM: ожидалось ':'")
        self.pos += 1
        self._skip_ws()
        if self.pos >= len(self.buf):
            # значение ещё не пришло; ключ уже прочитан — ждём в соответствующем состоянии
            if key == "status":
                self.state = "status_value"
                return True
            if key == "content" and self.status is not None:
                self.state = "array_value"
                return True
            self._skip_start = self.pos
            self._skip_return = "top_key"
            self.state = "skip_value"
            return True
        if key == "status":
            self.state = "status_value"
            return True
        if key == "content" and self.status is not None:
            if self.buf[self.pos] != "[":
                raise AgentLLMError("Некорректный JSON ответа LLM: content должен быть массивом")
            self.pos += 1
            self.state = "array_between"
            return True
        self._skip_start = self.pos
        self._skip_return = "top_key"
        self.state = "skip_value"
        return True

    def _step_between(self, events: list[dict]) -> bool:
        self._skip_ws()
        if self.pos >= len(self.buf):
            return False
        char = self.buf[self.pos]
        if char == "]":
            self.pos += 1
            self.arr_done = True
            self.state = "top_key"
            return True
        if char == ",":
            self.pos += 1
            return True
        if char != "{":
            raise AgentLLMError("Некорректный JSON ответа LLM: ожидался объект блока")
        self.item_start = self.pos
        self.pos += 1
        self.item_type = None
        self.item_content_started = False
        self.text_parts = []
        self.state = "item_key"
        return True

    def _step_item_key(self, events: list[dict]) -> bool:
        assert self.item_start is not None
        self._skip_ws()
        if self.pos >= len(self.buf):
            return False
        char = self.buf[self.pos]
        if char == "}":
            end = self.pos
            self.pos += 1
            self._finish_item(end, events)
            self.item_start = None
            self.state = "array_between"
            return True
        if char == ",":
            self.pos += 1
            return True
        if char != '"':
            raise AgentLLMError("Некорректный JSON ответа LLM: ожидался ключ блока")
        key_start = self.pos
        read = self._read_string(key_start)
        if read is None:
            return False
        key, self.pos = read
        self._skip_ws()
        if self.pos >= len(self.buf):
            self.pos = key_start
            return False
        if self.buf[self.pos] != ":":
            raise AgentLLMError("Некорректный JSON ответа LLM: ожидалось ':'")
        self.pos += 1
        self._skip_ws()
        if self.pos >= len(self.buf):
            self.pos = key_start
            return False
        if key == "type":
            self.state = "item_type_value"
            return True
        if key == "content" and self.item_type == "text":
            if self.buf[self.pos] != '"':
                raise AgentLLMError("Некорректный JSON ответа LLM: content блока должен быть строкой")
            self.pos += 1
            self.text_parts = []
            self.item_content_started = True
            events.append({"type": "text_start"})
            self.state = "text"
            return True
        self._skip_start = self.pos
        self._skip_return = "item_key"
        self.state = "skip_value"
        return True

    def _finish_item(self, end: int, events: list[dict]) -> None:
        assert self.item_start is not None
        raw = self.buf[self.item_start : end + 1]
        try:
            payload = json.loads(raw)
        except json.JSONDecodeError as exc:
            raise AgentLLMError(f"Некорректный JSON блока ответа: {exc}") from exc
        if not isinstance(payload, dict):
            raise AgentLLMError("Блок ответа LLM должен быть объектом")
        item_type = payload.get("type")
        if item_type == "image":
            image_id = payload.get("image_id")
            if isinstance(image_id, bool) or not isinstance(image_id, int):
                events.append(
                    {"type": "block_error", "error": "У блока изображения нет целого image_id"}
                )
            else:
                events.append({"type": "image", "image_id": image_id})
            return
        if item_type == "text":
            if self.item_content_started:
                return
            content = payload.get("content")
            if not isinstance(content, str) or not content.strip():
                events.append({"type": "block_error", "error": "пустой текстовый блок"})
            else:
                events.append({"type": "text_start"})
                events.append({"type": "text_delta", "text": content})
                events.append({"type": "text_end", "text": content})
            return
        events.append({"type": "block_error", "error": f"неизвестный тип блока: {item_type}"})

    def _step_text(self, events: list[dict]) -> bool:
        out: list[str] = []
        closed = False
        while self.pos < len(self.buf):
            char = self.buf[self.pos]
            if char == "\\":
                if self.pos + 1 >= len(self.buf):
                    break
                escape = self.buf[self.pos + 1]
                if escape == "u":
                    if self.pos + 6 > len(self.buf):
                        break
                    try:
                        code = int(self.buf[self.pos + 2 : self.pos + 6], 16)
                    except ValueError as exc:
                        raise AgentLLMError("Некорректная escape-последовательность в ответе LLM") from exc
                    if 0xD800 <= code <= 0xDBFF:
                        # high surrogate: ждём следующую пару escape-последовательностей (эмодзи)
                        if self.pos + 12 > len(self.buf):
                            tail = self.buf[self.pos + 6 :]
                            if tail and not tail.startswith("\\"):
                                out.append("\ufffd")
                                self.pos += 6
                                continue
                            break
                        if self.buf[self.pos + 6 : self.pos + 8] == "\\u":
                            try:
                                low = int(self.buf[self.pos + 8 : self.pos + 12], 16)
                            except ValueError as exc:
                                raise AgentLLMError(
                                    "Некорректная escape-последовательность в ответе LLM"
                                ) from exc
                            if 0xDC00 <= low <= 0xDFFF:
                                out.append(chr(0x10000 + ((code - 0xD800) << 10) + (low - 0xDC00)))
                                self.pos += 12
                                continue
                        out.append("\ufffd")
                        self.pos += 6
                        continue
                    if 0xDC00 <= code <= 0xDFFF:
                        out.append("\ufffd")
                        self.pos += 6
                        continue
                    out.append(chr(code))
                    self.pos += 6
                    continue
                if escape not in _ESCAPES:
                    raise AgentLLMError("Некорректная escape-последовательность в ответе LLM")
                out.append(_ESCAPES[escape])
                self.pos += 2
                continue
            if char == '"':
                self.pos += 1
                if out:
                    text = "".join(out)
                    self.text_parts.append(text)
                    events.append({"type": "text_delta", "text": text})
                events.append({"type": "text_end", "text": "".join(self.text_parts)})
                self.state = "item_key"
                closed = True
                break
            out.append(char)
            self.pos += 1
        if closed:
            return True
        if out:
            text = "".join(out)
            self.text_parts.append(text)
            events.append({"type": "text_delta", "text": text})
        return False


class _NeedMoreData(Exception):
    """Внутренний сигнал незавершённого ввода (не используется во внешнем потоке)."""
