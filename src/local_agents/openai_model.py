"""Модель за OpenAI-совместимым API: LiteLLM, vLLM, ollama, llama.cpp.

Превращает поток ответа в события цикла агента: текст — кусками, как пришёл; вызовы tools —
собранными из частей; рассуждения модели отбрасываются, а по Настройкам и выключаются. Тексты
ошибок адресованы владельцу.
"""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass
from typing import Any

from local_agents.agent import Finish, ModelError, ModelEvent, TextDelta, ToolCall
from local_agents.settings import REASONING_OFF, Settings

_THINK_OPEN = "<think>"
_THINK_CLOSE = "</think>"
# Локальному серверу ключ обычно не нужен, а клиент без ключа не создаётся.
_NO_API_KEY = "local"


class OpenAIModel:
    """`Model` для цикла агента поверх `chat.completions` с потоковым ответом."""

    def __init__(self, settings: Settings, *, client: Any | None = None) -> None:
        self._settings = settings
        self._client = client if client is not None else _new_client(settings)
        self._calls_without_id = 0

    def stream(
        self, messages: list[dict[str, Any]], tools: list[dict[str, Any]]
    ) -> Iterator[ModelEvent]:
        request: dict[str, Any] = {
            "model": self._settings.model,
            "messages": messages,
            "stream": True,
            "max_tokens": self._settings.max_output_tokens,
        }
        if tools:
            request["tools"] = tools
        if self._settings.reasoning == REASONING_OFF:
            # Поле стандартного API; с включёнными рассуждениями запрос идёт без него — сервер
            # рассуждает сам (issue #25).
            request["reasoning_effort"] = "none"
        calls = _Calls()
        reason: str | None = None
        visible = _VisibleText()
        try:
            for chunk in self._client.chat.completions.create(**request):
                choices = getattr(chunk, "choices", None)
                if not choices:
                    continue  # кусок со статистикой расхода токенов
                delta = getattr(choices[0], "delta", None)
                text = visible.feed(getattr(delta, "content", None) or "")
                if text:
                    yield TextDelta(text)
                for part in getattr(delta, "tool_calls", None) or []:
                    calls.add(part)
                reason = getattr(choices[0], "finish_reason", None) or reason
        except Exception as error:
            # Граница с чужим сервером: сеть, отказ сервера, неверное имя модели — всё, что
            # здесь случается, владелец должен увидеть сообщением, а не трассировкой.
            raise ModelError(
                f"Модель {self._settings.model} по адресу {self._settings.endpoint} не ответила: "
                f"{error}. Проверьте, что сервер запущен и что имя модели в настройках верное."
            ) from None

        rest = visible.rest()
        if rest:
            yield TextDelta(rest)
        finished = calls.in_order()
        for call in finished:
            yield ToolCall(call.id or self._new_id(), call.name, call.arguments)
        if reason == "length":
            yield Finish("length")
        else:
            yield Finish("tool_calls" if finished else "stop")

    def _new_id(self) -> str:
        """Id для вызова, которому сервер его не дал: без id результат не привязать к вызову."""
        self._calls_without_id += 1
        return f"call_{self._calls_without_id}"


class _Calls:
    """Вызовы tools одного ответа, которые приходят вперемешку и по частям."""

    def __init__(self) -> None:
        self._by_number: dict[int, _CallParts] = {}
        self._current = 0

    def add(self, part: Any) -> None:
        number = getattr(part, "index", None)
        number = self._current if number is None else number
        known = self._by_number.get(number)
        new_id = getattr(part, "id", None)
        if known is not None and known.id and new_id and new_id != known.id:
            # Сервер не нумерует вызовы или даёт им один номер: новый id — новый вызов.
            number = max(self._by_number) + 1
        self._current = number
        self._by_number.setdefault(number, _CallParts()).add(part)

    def in_order(self) -> list[_CallParts]:
        return [self._by_number[number] for number in sorted(self._by_number)]


@dataclass
class _CallParts:
    """Вызов tool, который приходит частями: имя и id — в первой, аргументы — по кускам."""

    id: str = ""
    name: str = ""
    arguments: str = ""

    def add(self, part: Any) -> None:
        self.id = getattr(part, "id", None) or self.id
        function = getattr(part, "function", None)
        self.name = getattr(function, "name", None) or self.name
        self.arguments += getattr(function, "arguments", None) or ""


class _VisibleText:
    """Текст ответа без рассуждений модели, которые она пишет между `<think>` и `</think>`.

    Метки приходят разорванными по кускам, поэтому хвост куска, похожий на начало метки,
    придерживается до следующего куска.
    """

    def __init__(self) -> None:
        self._thinking = False
        self._held = ""

    def feed(self, text: str) -> str:
        """Видимая часть очередного куска."""
        pending = self._held + text
        shown: list[str] = []
        while pending:
            mark = _THINK_CLOSE if self._thinking else _THINK_OPEN
            before, found, after = pending.partition(mark)
            if not found:
                held = _unfinished_mark(pending, mark)
                if not self._thinking:
                    shown.append(pending[: len(pending) - held])
                pending = pending[len(pending) - held :]
                break
            if not self._thinking:
                shown.append(before)
            self._thinking = not self._thinking
            pending = after
        self._held = pending
        return "".join(shown)

    def rest(self) -> str:
        """Придержанный хвост в конце ответа: меткой он так и не стал."""
        held, self._held = self._held, ""
        return "" if self._thinking else held


def _unfinished_mark(text: str, mark: str) -> int:
    """Сколько символов в конце текста могут оказаться началом метки."""
    for length in range(min(len(mark) - 1, len(text)), 0, -1):
        if text.endswith(mark[:length]):
            return length
    return 0


def _new_client(settings: Settings) -> Any:
    # Пакет подключается здесь, а не в начале модуля: его загрузка заметна, а командам
    # `import` и `undo` он не нужен.
    from openai import OpenAI

    return OpenAI(base_url=settings.endpoint, api_key=settings.api_key or _NO_API_KEY)
