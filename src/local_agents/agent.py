"""Цикл агента: вопрос владельца, запросы к модели, вызовы tools, ответ.

О терминале и об HTTP цикл не знает: модель приходит как `Model`, а о тексте ответа, вызовах
tools и сообщениях владельцу он сообщает тремя функциями. Переписка хранится в формате
OpenAI chat completions — общем для локальных серверов — и при любом исходе остаётся годной
для следующего запроса: у каждого вызова есть результат, пустых сообщений нет. Решения
о порядке вызовов, пределах и вытеснении — в issue #4 и #13, о потолке ответа и числе прошлых
вопросов — в issue #25. Тексты для модели — на английском, для владельца — на русском.
"""

from __future__ import annotations

import json
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from datetime import date
from typing import Any, Protocol

from local_agents.contacts import BASE_INSTRUCTIONS
from local_agents.settings import DEFAULT_CONTEXT_WINDOW, limit_from_window, request_chars
from local_agents.toolkit import Toolbox, ToolError, parse_arguments

# Третий подряд одинаковый вызов не выполняется, пятый останавливает ответ.
_REPEATS_TO_REFUSE = 3
_REPEATS_TO_STOP = 5

_REPEATED_CALL = (
    "This exact call was already made twice in a row and its result will not change. "
    "It was not run again. Use the result you already have, or call a tool with other arguments."
)
_CUT_OFF_REPLY = "[the reply was cut off]"
_CUT_OFF = (
    "[note] Your previous reply was cut off by the output length limit before the tool call "
    "was complete, so no tool was run. Make the call again and keep the arguments short."
)
_EMPTY_REPLY = "[empty reply]"
# Пустой ответ бывает, когда сервер принял конец ответа модели за рассуждения или когда весь
# предел длины ушёл на рассуждения: переспрашиваем.
_EMPTY_RETRIES = 2
_EMPTY_NUDGE = (
    "[note] Your last reply was empty. If the task is not finished, make the next tool call "
    "now; if it is finished, write the answer for the user."
)
_NOT_RUN = "[this call was interrupted; it is unknown whether it was completed]"
_INTERRUPTED = (
    "[the reply was interrupted before it was finished; the tool calls above were already made]"
)
_EVICTED = "[result removed to save space; call the tool again if you need it]"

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
    reason: str  # "stop", "tool_calls" или "length" — ответ оборван по пределу длины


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
- Телефоны, даты и имена из Базы передавай владельцу ровно так, как они записаны в файле, \
ничего не исправляя.
- После изменения коротко скажи, что именно изменено и в каком Контакте.
- Если под просьбу подходит несколько Контактов и неясно, о ком речь, — спроси, а не выбирай сам.
- Удаляй Контакт, Факт или Запись журнала, только когда владелец прямо об этом попросил.
- Если tool вернул ошибку, прочитай её текст и исправь вызов сам; владельцу об этом не пиши.
"""


class Agent:
    """Ведёт переписку с моделью и выполняет вызовы tools, которые она запрашивает."""

    def __init__(
        self,
        model: Model,
        toolbox: Toolbox,
        *,
        system: str | Callable[[], str],
        context_window: int = DEFAULT_CONTEXT_WINDOW,
        max_output_tokens: int | None = None,
        memory_questions: int | None = None,
        max_steps: int = 20,
        on_text: Callable[[str], None] | None = None,
        on_tool: Callable[[str, dict[str, Any]], None] | None = None,
        on_notice: Callable[[str], None] | None = None,
    ) -> None:
        self._model = model
        self._toolbox = toolbox
        self._tools = toolbox.schemas()
        self._system = system
        self._max_steps = max_steps
        self._on_text = on_text or _ignore
        self._on_tool = on_tool or _ignore
        self._on_notice = on_notice or _ignore
        # Сколько символов запроса помещается в окно, если оставить место на ответ модели.
        if max_output_tokens is None:
            max_output_tokens = limit_from_window(context_window)
        self._budget = request_chars(context_window, max_output_tokens)
        # Сколько прошлых вопросов помнить; `None` — сколько помещается.
        self._memory_questions = memory_questions
        # Переписка по вопросам: каждый список начинается с вопроса владельца.
        self._turns: list[list[dict[str, Any]]] = []

    def ask(self, question: str) -> str:
        """Отвечает на вопрос владельца; возвращает текст последнего ответа модели."""
        if self._memory_questions is not None:
            # Прошлые вопросы сверх заданного числа уходят из Переписки насовсем, с ответами.
            del self._turns[: max(0, len(self._turns) - self._memory_questions)]
        turn: list[dict[str, Any]] = [{"role": "user", "content": question}]
        self._turns.append(turn)
        try:
            return self._answer(turn)
        except BaseException:
            # Сбой модели или прерывание владельцем: переписка должна остаться годной.
            self._settle(turn)
            raise

    def _answer(self, turn: list[dict[str, Any]]) -> str:
        last_call: tuple[str, str] | None = None
        repeats = 0
        empty_replies = 0
        text = ""
        for _ in range(self._max_steps):
            text, calls, reason = self._request()
            if not text and not calls and empty_replies < _EMPTY_RETRIES:
                empty_replies += 1
                turn.append({"role": "assistant", "content": _EMPTY_REPLY})
                turn.append({"role": "user", "content": _EMPTY_NUDGE})
                continue
            if reason == "length" and calls:
                # Аргументы оборванного вызова могут быть обрезаны: вызовы не выполняются.
                turn.append({"role": "assistant", "content": text or _CUT_OFF_REPLY})
                turn.append({"role": "user", "content": _CUT_OFF})
                continue
            if not calls:
                turn.append({"role": "assistant", "content": text or _EMPTY_REPLY})
                if reason == "length":
                    self._on_notice(
                        "Ответ оборван: модель достигла предела длины ответа. "
                        "Попросите её продолжить или задайте более узкий вопрос."
                    )
                elif not text and any(message["role"] == "tool" for message in turn):
                    # Просить повторить вопрос нельзя: действие было бы сделано второй раз.
                    self._on_notice(
                        "Модель не написала ответ, но действия, показанные выше, выполнены."
                    )
                elif not text:
                    self._on_notice(
                        "Модель ничего не ответила. Повторите вопрос или задайте его иначе."
                    )
                return text

            turn.append(_assistant_message(text, calls))
            stuck = False
            for call in calls:
                key = (call.name, self._canonical(call.arguments))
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
        system = self._system_message()
        self._fit(system)
        parts: list[str] = []
        calls: list[ToolCall] = []
        reason = "stop"
        for event in self._model.stream([system, *self._conversation()], self._tools):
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
        self._on_tool(call.name, self._arguments(call))
        return self._toolbox.call(call.name, call.arguments).text

    def _arguments(self, call: ToolCall) -> dict[str, Any]:
        """Аргументы для показа владельцу; у вызова, который не разобрать, показывать нечего."""
        if call.name not in self._toolbox.names():
            return {}
        try:
            return parse_arguments(call.arguments)
        except ToolError:
            return {}

    @staticmethod
    def _canonical(arguments: str) -> str:
        """Аргументы в одной записи: пробелы и порядок ключей не делают вызов другим."""
        try:
            return json.dumps(parse_arguments(arguments), sort_keys=True, ensure_ascii=False)
        except ToolError:
            return arguments

    def _settle(self, turn: list[dict[str, Any]]) -> None:
        """Приводит в порядок вопрос, ответ на который не получен.

        Вопрос без единого вызова tool убирается. Вопрос, по которому вызовы уже шли, остаётся:
        иначе модель забыла бы о сделанном и на повторный вопрос сделала бы это снова.
        """
        requested = [call["id"] for message in turn for call in message.get("tool_calls") or []]
        if not requested:
            self._turns = [kept for kept in self._turns if kept is not turn]
            return
        answered = {message["tool_call_id"] for message in turn if message["role"] == "tool"}
        for call_id in requested:
            if call_id not in answered:
                turn.append({"role": "tool", "tool_call_id": call_id, "content": _NOT_RUN})
        turn.append({"role": "assistant", "content": _INTERRUPTED})

    # --- запрос и вытеснение -----------------------------------------------------------

    def _system_message(self) -> dict[str, Any]:
        system = self._system if isinstance(self._system, str) else self._system()
        return {"role": "system", "content": system}

    def _conversation(self) -> list[dict[str, Any]]:
        return [message for turn in self._turns for message in turn]

    def _fit(self, system: dict[str, Any]) -> None:
        """Умещает запрос в окно; что вытеснять раньше — решено в issue #13."""

        def fits() -> bool:
            return self._size(system) <= self._budget

        if fits():
            return
        results = [message for message in self._conversation() if message["role"] == "tool"]
        latest = self._results_of_latest_answer()
        # 1. Пометки вместо старых результатов: сами вызовы и их пары остаются.
        for message in results:
            if not any(message is kept for kept in latest) and _mark(message) and fits():
                return
        # 2. Самые старые вопросы целиком, кроме текущего.
        while len(self._turns) > 1:
            del self._turns[0]
            if fits():
                return
        # 3. Результаты последнего ответа с вызовами, со старших; самый последний остаётся.
        for message in self._results_of_latest_answer()[:-1]:
            if _mark(message) and fits():
                return

    def _results_of_latest_answer(self) -> list[dict[str, Any]]:
        """Результаты последнего ответа модели с вызовами: они нужны ей прямо сейчас."""
        conversation = self._conversation()
        for message in reversed(conversation):
            if message.get("tool_calls"):
                ids = {call["id"] for call in message["tool_calls"]}
                return [
                    result
                    for result in conversation
                    if result["role"] == "tool" and result["tool_call_id"] in ids
                ]
        return []

    def _size(self, system: dict[str, Any]) -> int:
        """Размер запроса в символах: схемы tools, системные инструкции и вся переписка."""
        size = len(json.dumps(self._tools, ensure_ascii=False))
        for message in [system, *self._conversation()]:
            size += len(message.get("content") or "")
            for call in message.get("tool_calls") or []:
                size += len(call["function"]["name"]) + len(call["function"]["arguments"])
        return size


def _mark(result: dict[str, Any]) -> bool:
    """Заменяет результат пометкой, если это освобождает место; `True` — заменён."""
    if len(result["content"]) <= len(_EVICTED):
        return False
    result["content"] = _EVICTED
    return True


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
