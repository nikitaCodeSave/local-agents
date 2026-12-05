"""Цикл агента: вопрос владельца, запросы к модели, вызовы tools, ответ.

О терминале и об HTTP цикл не знает: модель приходит как `Model`, а о тексте ответа, вызовах
tools и сообщениях владельцу он сообщает тремя функциями. Переписка хранится в формате
OpenAI chat completions — общем для локальных серверов. Решения о порядке вызовов, пределах и
вытеснении — в issue #4 и #13. Тексты для модели — на английском, для владельца — на русском.
"""

from __future__ import annotations

import json
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from datetime import date
from typing import Any, Protocol

from local_agents.contacts import BASE_INSTRUCTIONS
from local_agents.settings import CHARS_PER_TOKEN
from local_agents.toolkit import Toolbox

# Третий подряд одинаковый вызов не выполняется, пятый останавливает ответ.
_REPEATS_TO_REFUSE = 3
_REPEATS_TO_STOP = 5
# Доля окна, оставленная на ответ модели.
_OUTPUT_SHARE = 8

_REPEATED_CALL = (
    "This exact call was already made twice in a row and its result will not change. "
    "It was not run again. Use the result you already have, or call a tool with other arguments."
)
_CUT_OFF = (
    "[note] Your previous reply was cut off by the output length limit before the tool call "
    "was complete, so no tool was run. Make the call again and keep the arguments short."
)
_EVICTED = "[this result was removed to save space; call the tool again if you need it]"

_WEEKDAYS = ("понедельник", "вторник", "среда", "четверг", "пятница", "суббота", "воскресенье")


@dataclass(frozen=True)
class TextDelta:
    text: str


@dataclass(frozen=True)
class ToolCall:
    id: str
    name: str
    arguments: str


@dataclass(frozen=True)
class Finish:
    reason: str


ModelEvent = TextDelta | ToolCall | Finish


class ModelError(Exception):
    """Модель не ответила; текст адресован владельцу."""


class Model(Protocol):
    def stream(
        self, messages: list[dict[str, Any]], tools: list[dict[str, Any]]
    ) -> Iterator[ModelEvent]: ...


def system_instructions(today: date) -> str:
    """Системные инструкции чата: роль, сегодняшняя дата, формат Базы и правила работы с ней."""
    return f"""\
Ты — помощник владельца персональной базы Контактов. С Базой ты работаешь только через tools. \
Отвечай по-русски, коротко и по делу.

Сегодня {today.isoformat()}, {_WEEKDAYS[today.weekday()]}.

{BASE_INSTRUCTIONS}
Правила работы:
- Сведения о людях бери только из Базы: сначала найди и прочитай, потом отвечай. Если в Базе \
этого нет — так и скажи, не выдумывай.
- После изменения коротко скажи, что именно изменено и в каком Контакте.
- Если под просьбу подходит несколько Контактов и неясно, о ком речь, — спроси, а не выбирай сам.
- Удаляй Контакт или запись, только когда владелец прямо об этом попросил.
- Если tool вернул ошибку, прочитай её текст и исправь вызов сам; владельцу об этом не пиши.
"""


class Agent:
    """Ведёт переписку с моделью и выполняет вызовы tools, которые она запрашивает."""

    def __init__(
        self,
        model: Model,
        toolbox: Toolbox,
        *,
        system: str,
        context_window: int = 32768,
        max_steps: int = 20,
        on_text: Callable[[str], None] | None = None,
        on_tool: Callable[[str, dict[str, Any]], None] | None = None,
        on_notice: Callable[[str], None] | None = None,
    ) -> None:
        self._model = model
        self._toolbox = toolbox
        self._tools = toolbox.schemas()
        self._tool_names = {schema["function"]["name"] for schema in self._tools}
        self._system = {"role": "system", "content": system}
        self._max_steps = max_steps
        self._on_text = on_text or _ignore
        self._on_tool = on_tool or _ignore
        self._on_notice = on_notice or _ignore
        # Сколько символов переписки помещается в окно вместе с системными инструкциями.
        self._budget = (context_window - context_window // _OUTPUT_SHARE) * CHARS_PER_TOKEN
        # Переписка по вопросам: каждый список начинается с вопроса владельца.
        self._turns: list[list[dict[str, Any]]] = []

    def ask(self, question: str) -> str:
        """Отвечает на вопрос владельца; возвращает текст последнего ответа модели."""
        turn: list[dict[str, Any]] = [{"role": "user", "content": question}]
        self._turns.append(turn)
        try:
            return self._answer(turn)
        except BaseException:
            # Вопрос, на котором модель не ответила, в переписке не остаётся.
            self._turns = [kept for kept in self._turns if kept is not turn]
            raise

    def _answer(self, turn: list[dict[str, Any]]) -> str:
        last_call: tuple[str, str] | None = None
        repeats = 0
        text = ""
        for _ in range(self._max_steps):
            text, calls, reason = self._request()
            if reason == "length":
                if not calls:
                    turn.append({"role": "assistant", "content": text})
                    self._on_notice("Ответ оборван: модель достигла предела длины ответа.")
                    return text
                # Аргументы оборванного вызова могут быть обрезаны: вызовы не выполняются.
                if text:
                    turn.append({"role": "assistant", "content": text})
                turn.append({"role": "user", "content": _CUT_OFF})
                continue
            if not calls:
                turn.append({"role": "assistant", "content": text})
                return text

            turn.append(_assistant_message(text, calls))
            stuck = False
            for call in calls:
                key = (call.name, call.arguments)
                repeats = repeats + 1 if key == last_call else 1
                last_call = key
                stuck = stuck or repeats >= _REPEATS_TO_STOP
                result = _REPEATED_CALL if repeats >= _REPEATS_TO_REFUSE else self._run(call)
                turn.append({"role": "tool", "tool_call_id": call.id, "content": result})
            if stuck:
                self._on_notice(
                    "Остановился: модель повторяет один и тот же вызов и не продвигается. "
                    "Попробуйте задать вопрос иначе."
                )
                return text
        self._on_notice(
            f"Остановился: сделано {self._max_steps} шагов, а ответа нет. "
            "Попробуйте разбить просьбу на части."
        )
        return text

    def _request(self) -> tuple[str, list[ToolCall], str]:
        """Один запрос к модели: текст ответа, запрошенные вызовы и причина окончания."""
        self._fit()
        messages = [self._system, *(message for turn in self._turns for message in turn)]
        parts: list[str] = []
        calls: list[ToolCall] = []
        reason = "stop"
        for event in self._model.stream(messages, self._tools):
            if isinstance(event, TextDelta):
                parts.append(event.text)
                self._on_text(event.text)
            elif isinstance(event, ToolCall):
                calls.append(event)
            else:
                reason = event.reason
        return "".join(parts), calls, reason

    def _run(self, call: ToolCall) -> str:
        """Выполняет вызов; ошибка tool возвращается текстом — она адресована модели."""
        self._on_tool(call.name, self._shown_arguments(call))
        return self._toolbox.call(call.name, call.arguments).text

    def _shown_arguments(self, call: ToolCall) -> dict[str, Any]:
        """Аргументы для показа владельцу; у вызова, который не разобрать, показывать нечего."""
        if call.name not in self._tool_names:
            return {}
        try:
            arguments = json.loads(call.arguments)
        except json.JSONDecodeError:
            return {}
        return arguments if isinstance(arguments, dict) else {}

    # --- вытеснение --------------------------------------------------------------------

    def _fit(self) -> None:
        """Умещает переписку в окно: сначала пометки вместо старых результатов, потом вопросы."""
        if self._size() <= self._budget:
            return
        results = [message for turn in self._turns for message in turn if message["role"] == "tool"]
        for message in results:
            if message["tool_call_id"] in self._latest_call_ids():
                continue
            message["content"] = _EVICTED
            if self._size() <= self._budget:
                return
        while len(self._turns) > 1 and self._size() > self._budget:
            del self._turns[0]

    def _latest_call_ids(self) -> set[str]:
        """Вызовы последнего ответа модели: их результаты ей нужны прямо сейчас."""
        for turn in reversed(self._turns):
            for message in reversed(turn):
                if message.get("tool_calls"):
                    return {call["id"] for call in message["tool_calls"]}
        return set()

    def _size(self) -> int:
        """Размер переписки в символах: содержимое всех сообщений вместе с системным.

        Схемы tools и аргументы вызовов сюда не входят: место под них — в запасе, который
        оставлен на ответ модели. Числа уточняются на живой модели (issue #15).
        """
        messages = [self._system, *(message for turn in self._turns for message in turn)]
        return sum(len(message.get("content") or "") for message in messages)


def _assistant_message(text: str, calls: list[ToolCall]) -> dict[str, Any]:
    return {
        "role": "assistant",
        "content": text,
        "tool_calls": [
            {
                "id": call.id,
                "type": "function",
                "function": {"name": call.name, "arguments": call.arguments},
            }
            for call in calls
        ],
    }


def _ignore(*_: Any) -> None:
    """Владельцу никто не показывает: функция обратной связи не задана."""
