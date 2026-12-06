"""Приёмочные тесты цикла агента (`local_agents.agent`) — тикет #13; бюджет запроса — из #15.

Цикл проверяется на подставной модели, без сети и без терминала: что получила модель в каждом
запросе, какие tools вызваны и в каком порядке, что пришло в `on_text`, `on_tool`, `on_notice`
и что вернул `ask`. Реестр собран из простых tools теста. Тексты для владельца и для модели
проверяются по фактам (кириллица, непустота, отличие от другого текста), а не по формулировкам.

Потолок ответа (`max_output_tokens`) и число прошлых вопросов (`memory_questions`) — из
тикета #25.
"""

from __future__ import annotations

import copy
import json
import re
from collections.abc import Callable, Iterator
from datetime import date
from typing import Any

import pytest

from local_agents.agent import (
    Agent,
    Finish,
    ModelError,
    TextDelta,
    ToolCall,
    system_instructions,
)
from local_agents.contacts import BASE_INSTRUCTIONS
from local_agents.toolkit import Tool, Toolbox, ToolError

CYRILLIC = re.compile("[а-яё]", re.IGNORECASE)
LATIN = re.compile("[a-z]", re.IGNORECASE)

SYSTEM = "Ты помощник владельца Базы. Отвечай коротко."
QUESTION = "Кто из знакомых работает юристом?"
SECOND_QUESTION = "А кто из них живёт в Казани?"

# Тексты ошибок tools — для модели, поэтому английские.
FAIL_TEXT = "The record was not found. Call lookup with another key."
CRASH_TEXT = "disk is on fire"

# Сколько символов приходится на токен — замер тикета #15. Записано числом, а не взято из
# `local_agents.settings`: бюджет в тестах не зависит от того, что стоит в коде.
CHARS_PER_TOKEN = 2.3

# Маленькое окно для тестов вытеснения: в запрос помещается 5372 символа, из них около 900
# занимают схемы реестра теста. Окно не делится на 8, а произведение не целое —
# `(2669 - 333) * 2.3 == 5372.8`: бюджет с другим порядком действий или с округлением вместо
# отбрасывания дробной части от этого отличается.
SMALL_WINDOW = 2669
DEFAULT_MAX_STEPS = 20

# Ответ модели в сценарии: события по порядку; исключение на месте события бросается, когда до
# него дошла очередь, а исключение вместо списка — сразу при вызове `stream`. Прерывание
# владельцем (`KeyboardInterrupt`) задаётся так же.
Reply = list[Any] | BaseException
Script = Callable[[int], Reply]


# --- подставная модель -------------------------------------------------------------------------


class FakeModel:
    """Подставная модель: записывает запросы и отдаёт заранее заданные ответы.

    Ответы заданы списком (по одному на запрос) или функцией от номера запроса — для сценариев
    без конца. Сообщения записываются глубокой копией: цикл может менять их позже.
    """

    def __init__(self, *replies: Reply, script: Script | None = None) -> None:
        self._replies = list(replies)
        self._script = script
        self.requests: list[list[dict[str, Any]]] = []
        self.tools: list[list[dict[str, Any]]] = []

    def stream(self, messages: list[dict[str, Any]], tools: list[dict[str, Any]]) -> Iterator[Any]:
        number = len(self.requests)
        self.requests.append(copy.deepcopy(messages))
        self.tools.append(copy.deepcopy(tools))
        if self._script is not None:
            reply = self._script(number)
        else:
            assert number < len(self._replies), "модель получила запрос, которого сценарий не ждал"
            reply = self._replies[number]
        if isinstance(reply, BaseException):
            raise reply
        return _play(reply)


def _play(reply: list[Any]) -> Iterator[Any]:
    for event in reply:
        if isinstance(event, BaseException):
            raise event
        yield event


def answer(*chunks: str, reason: str = "stop") -> list[Any]:
    """Текстовый ответ модели кусками."""
    return [*(TextDelta(chunk) for chunk in chunks), Finish(reason)]


def call(call_id: str, name: str, /, **arguments: Any) -> Any:
    """Вызов tool с аргументами в JSON, как их присылает модель."""
    return ToolCall(call_id, name, json.dumps(arguments, ensure_ascii=False))


def calling(*calls: Any, text: str = "", reason: str = "tool_calls") -> list[Any]:
    """Ответ модели с вызовами tools; `text` — текст, пришедший вместе с ними."""
    return [*([TextDelta(text)] if text else []), *calls, Finish(reason)]


# --- tools теста и журнал происходящего --------------------------------------------------------


class Probe:
    """Один журнал на всё, что цикл сообщает наружу, и на вызовы tools — по порядку."""

    def __init__(self) -> None:
        self.events: list[tuple[Any, ...]] = []

    def on_text(self, text: str) -> None:
        self.events.append(("text", text))

    def on_tool(self, name: str, arguments: dict[str, Any]) -> None:
        self.events.append(("tool", name, copy.deepcopy(arguments)))

    def on_notice(self, text: str) -> None:
        self.events.append(("notice", text))

    def ran(self, name: str, **arguments: Any) -> None:
        self.events.append(("run", name, arguments))

    @property
    def texts(self) -> list[str]:
        return [event[1] for event in self.events if event[0] == "text"]

    @property
    def notices(self) -> list[str]:
        return [event[1] for event in self.events if event[0] == "notice"]

    @property
    def shown(self) -> list[tuple[str, dict[str, Any]]]:
        """Что пришло в `on_tool`: имя и аргументы."""
        return [(event[1], event[2]) for event in self.events if event[0] == "tool"]

    @property
    def runs(self) -> list[tuple[str, dict[str, Any]]]:
        """Какие tools на самом деле выполнены и с чем."""
        return [(event[1], event[2]) for event in self.events if event[0] == "run"]

    @property
    def calls(self) -> list[tuple[Any, ...]]:
        """Сообщения о вызовах и сами вызовы в общем порядке."""
        return [event for event in self.events if event[0] in ("tool", "run")]


def big_text(tag: str, lines: int) -> str:
    """Большой текст из строк по 40 символов; строки разных `tag` не совпадают."""
    return "\n".join(f"{tag}-{number:03d} ".ljust(39, "ж") for number in range(lines))


def make_toolbox(probe: Probe, *extra: Tool) -> Toolbox:
    """Реестр теста: два tool с результатом, tool с большой выдачей и два неисправных.

    `extra` — tools одного сценария; они идут после общих.
    """

    def echo(text: str) -> str:
        probe.ran("echo", text=text)
        return f"эхо: {text}"

    def shout(text: str) -> str:
        probe.ran("shout", text=text)
        return f"ЭХО: {text.upper()}!"

    def fetch(tag: str, lines: int) -> str:
        probe.ran("fetch", tag=tag, lines=lines)
        return big_text(tag, lines)

    def lookup(key: str = "") -> str:
        probe.ran("lookup", key=key)
        raise ToolError(FAIL_TEXT)

    def crash() -> str:
        probe.ran("crash")
        raise RuntimeError(CRASH_TEXT)

    text = {"type": "object", "properties": {"text": {"type": "string"}}, "required": ["text"]}
    return Toolbox(
        [
            Tool("echo", "Return the text.", text, echo),
            Tool("shout", "Return the text in capitals.", text, shout),
            Tool(
                "fetch",
                "Return many lines.",
                {
                    "type": "object",
                    "properties": {"tag": {"type": "string"}, "lines": {"type": "integer"}},
                    "required": ["tag", "lines"],
                },
                fetch,
            ),
            Tool(
                "lookup",
                "Find a record by key.",
                {"type": "object", "properties": {"key": {"type": "string"}}},
                lookup,
            ),
            Tool("crash", "Always breaks.", {"type": "object", "properties": {}}, crash),
            *extra,
        ]
    )


def result_of(name: str, arguments: str) -> str:
    """Текст, которым `Toolbox` отвечает на такой вызов, — из отдельного такого же реестра."""
    return make_toolbox(Probe()).call(name, arguments).text


def make_agent(model: FakeModel, probe: Probe, **options: Any) -> Agent:
    """Агент теста; `toolbox` можно задать свой, остальное уходит в `Agent` как есть."""
    return Agent(
        model,
        options.pop("toolbox", None) or make_toolbox(probe),
        system=SYSTEM,
        on_text=probe.on_text,
        on_tool=probe.on_tool,
        on_notice=probe.on_notice,
        **options,
    )


# --- чтение запросов ---------------------------------------------------------------------------


def roles(messages: list[dict[str, Any]]) -> list[str]:
    return [message["role"] for message in messages]


def content(message: dict[str, Any]) -> str:
    """Содержимое сообщения; у ответа с одними вызовами его может не быть."""
    return message.get("content") or ""


def contents(messages: list[dict[str, Any]], role: str) -> list[str]:
    return [content(message) for message in messages if message["role"] == role]


def tool_messages(messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [message for message in messages if message["role"] == "tool"]


def requested_calls(messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Все вызовы из ответов модели, по порядку."""
    return [
        requested
        for message in messages
        if message["role"] == "assistant"
        for requested in message.get("tool_calls") or []
    ]


def results_by_id(messages: list[dict[str, Any]]) -> dict[str, str]:
    """Результаты вызовов в запросе: id вызова -> содержимое сообщения `tool`."""
    return {message["tool_call_id"]: content(message) for message in tool_messages(messages)}


def assert_text_for_owner(text: str) -> None:
    """Текст для владельца: непустой и с кириллицей."""
    assert text.strip() != ""
    assert CYRILLIC.search(text) is not None, text


def assert_paired(messages: list[dict[str, Any]]) -> None:
    """У каждого сообщения `tool` есть вызов с тем же id в ответе модели выше, и наоборот."""
    open_ids: list[str] = []
    for message in messages:
        if message["role"] == "assistant":
            # Новый ответ модели: на вызовы прежнего результаты уже должны были прийти.
            assert open_ids == [], f"вызовы без результата: {open_ids}"
            open_ids = [requested["id"] for requested in message.get("tool_calls") or []]
        elif message["role"] == "tool":
            assert message["tool_call_id"] in open_ids, "результат без вызова"
            open_ids.remove(message["tool_call_id"])
        else:
            assert open_ids == [], f"вызовы без результата: {open_ids}"
    assert open_ids == [], f"вызовы без результата: {open_ids}"


# Сценарии вытеснения рассчитаны на пометку не длиннее этого: её текст тикетом не задан, задано
# только, что она короткая. С тем же запасом сценарий «помещается», когда трогать ничего нельзя.
MARK_ROOM = 300
SLACK = 300


def budget(window: int, max_output_tokens: int | None = None) -> int:
    """Сколько символов запроса помещается в окно — формула из тикета #15.

    Место под ответ модели — `max_output_tokens`; не задан — восьмая часть окна (тикет #25).
    """
    reserved = window // 8 if max_output_tokens is None else max_output_tokens
    return int((window - reserved) * CHARS_PER_TOKEN)


def size(messages: list[dict[str, Any]], tools: list[dict[str, Any]]) -> int:
    """Размер запроса по тикету: содержимое сообщений, имена и аргументы вызовов, JSON схем."""
    total = len(json.dumps(tools, ensure_ascii=False))
    for message in messages:
        total += len(content(message))
        for requested in message.get("tool_calls") or []:
            total += len(requested["function"]["name"]) + len(requested["function"]["arguments"])
    return total


def planned(*parts: Any, toolbox: Toolbox | None = None) -> int:
    """Размер запроса из системного сообщения и названных частей — по тому же определению.

    Часть — текст сообщения (вопрос, ответ, результат) или вызов (`ToolCall`: имя и аргументы).
    Схемы — реестра теста или заданного `toolbox`.
    """
    schemas = (toolbox or make_toolbox(Probe())).schemas()
    total = len(json.dumps(schemas, ensure_ascii=False)) + len(SYSTEM)
    for part in parts:
        total += len(part) if isinstance(part, str) else len(part.name) + len(part.arguments)
    return total


def assert_mark(text: str, original: str) -> None:
    """Пометка на месте вытесненного результата: не пуста, не длиннее его и без его текста."""
    assert text.strip() != ""
    # Результат короче пометки пометкой не заменяется.
    assert len(text) <= len(original), "пометка длиннее результата, который она заменила"
    assert len(text) <= MARK_ROOM, "сценарии рассчитаны на пометку не длиннее MARK_ROOM"
    for line in original.split("\n"):
        assert line not in text


def assert_fits(
    messages: list[dict[str, Any]],
    tools: list[dict[str, Any]],
    *,
    question: str,
    originals: dict[str, str],
    window: int,
    max_output_tokens: int | None = None,
    within_budget: bool = True,
) -> dict[str, str]:
    """Проверяет запрос при маленьком окне по пунктам тикета.

    `originals` — исходные результаты всех вызовов: id -> текст. `within_budget=False` — для
    запроса, который уместить нельзя. `max_output_tokens` — потолок ответа, заданный агенту.
    Возвращает, что стало с каждым результатом в запросе: `"intact"` или `"mark"`.
    """
    assert messages[0]["role"] == "system"
    assert messages[0]["content"] == SYSTEM
    # После системного сообщения переписка начинается с вопроса, а не с обрывка ответа.
    assert messages[1]["role"] == "user"
    assert contents(messages, "user")[-1] == question
    assert_paired(messages)
    if within_budget:
        assert size(messages, tools) <= budget(window, max_output_tokens)

    state: dict[str, str] = {}
    for call_id, text in results_by_id(messages).items():
        if text == originals[call_id]:
            state[call_id] = "intact"
        else:
            assert_mark(text, originals[call_id])
            state[call_id] = "mark"
    if state:
        assert state[tool_messages(messages)[-1]["tool_call_id"]] == "intact", (
            "самый последний результат тронут"
        )
        # В последнем ответе с вызовами пометки начинаются со старших: после целого их нет.
        last_answer = [message for message in messages if message.get("tool_calls")][-1]
        last = [state[requested["id"]] for requested in last_answer["tool_calls"]]
        assert last == sorted(last, key=["mark", "intact"].index)
    return state


def assert_request_fits(model: FakeModel, number: int, **expected: Any) -> dict[str, str]:
    """`assert_fits` для запроса с этим номером и схем, которые пришли вместе с ним."""
    return assert_fits(model.requests[number], model.tools[number], window=SMALL_WINDOW, **expected)


# --- запрос к модели ---------------------------------------------------------------------------


def test_request_is_the_system_message_and_then_the_question() -> None:
    model = FakeModel(answer("Никто."))
    agent = make_agent(model, Probe())

    agent.ask(QUESTION)

    assert len(model.requests) == 1
    request = model.requests[0]
    assert roles(request) == ["system", "user"]
    assert request[0]["content"] == SYSTEM
    assert request[1]["content"] == QUESTION


def test_every_request_starts_with_the_system_message() -> None:
    model = FakeModel(
        calling(call("call-1", "echo", text="привет")),
        answer("Готово."),
        answer("И ещё раз."),
    )
    agent = make_agent(model, Probe())

    agent.ask(QUESTION)
    agent.ask(SECOND_QUESTION)

    assert len(model.requests) == 3
    for request in model.requests:
        assert request[0]["role"] == "system"
        assert request[0]["content"] == SYSTEM
        assert request[1]["role"] == "user"
        assert request[1]["content"] == QUESTION
        assert roles(request).count("system") == 1


def test_system_as_a_function_is_called_before_every_request() -> None:
    model = FakeModel(
        calling(call("call-1", "echo", text="привет")),
        answer("Готово."),
        answer("И ещё раз."),
    )

    def system() -> str:
        # Текст меняется с каждым запросом: в нём номер запроса, который сейчас уйдёт модели.
        return f"Инструкции перед запросом номер {len(model.requests)}."

    # `Agent` собран напрямую: так тип `system` из тикета проверяет и pyright.
    agent = Agent(model, make_toolbox(Probe()), system=system)

    agent.ask(QUESTION)
    agent.ask(SECOND_QUESTION)

    assert len(model.requests) == 3
    for number, request in enumerate(model.requests):
        assert request[0]["role"] == "system"
        assert request[0]["content"] == f"Инструкции перед запросом номер {number}."
        assert roles(request).count("system") == 1
        assert (request[1]["role"], request[1]["content"]) == ("user", QUESTION)


def test_model_gets_the_schemas_of_the_toolbox() -> None:
    model = FakeModel(calling(call("call-1", "echo", text="привет")), answer("Готово."))
    agent = make_agent(model, Probe())
    schemas = make_toolbox(Probe()).schemas()
    assert [schema["function"]["name"] for schema in schemas] == [
        "echo",
        "shout",
        "fetch",
        "lookup",
        "crash",
    ]

    agent.ask(QUESTION)

    assert model.tools == [schemas, schemas]


# --- ответ без вызовов -------------------------------------------------------------------------


def test_text_answer_is_returned_and_streamed_in_order() -> None:
    probe = Probe()
    model = FakeModel(answer("Юристом ", "работает ", "Иванов."))
    agent = make_agent(model, probe)

    result = agent.ask(QUESTION)

    assert result == "Юристом работает Иванов."
    assert "".join(probe.texts) == "Юристом работает Иванов."
    assert len(model.requests) == 1
    assert probe.shown == []
    assert probe.runs == []
    assert probe.notices == []


# --- ответ с вызовом tool ----------------------------------------------------------------------


def test_tool_call_is_executed_and_its_result_goes_back_to_the_model() -> None:
    probe = Probe()
    model = FakeModel(calling(call("call-1", "echo", text="привет")), answer("Готово."))
    agent = make_agent(model, probe)

    result = agent.ask(QUESTION)

    assert result == "Готово."
    assert probe.runs == [("echo", {"text": "привет"})]
    assert len(model.requests) == 2
    second = model.requests[1]
    assert roles(second) == ["system", "user", "assistant", "tool"]
    requested = second[2]["tool_calls"]
    assert len(requested) == 1
    assert requested[0]["id"] == "call-1"
    assert requested[0]["type"] == "function"
    assert requested[0]["function"]["name"] == "echo"
    assert json.loads(requested[0]["function"]["arguments"]) == {"text": "привет"}
    assert second[3]["tool_call_id"] == "call-1"
    assert second[3]["content"] == "эхо: привет"


def test_on_tool_gets_the_name_and_parsed_arguments_before_the_tool_runs() -> None:
    probe = Probe()
    model = FakeModel(calling(call("call-1", "fetch", tag="альфа", lines=2)), answer("Готово."))
    agent = make_agent(model, probe)

    agent.ask(QUESTION)

    assert probe.calls == [
        ("tool", "fetch", {"tag": "альфа", "lines": 2}),
        ("run", "fetch", {"tag": "альфа", "lines": 2}),
    ]


def test_several_calls_of_one_answer_run_one_by_one_in_the_order_of_the_model() -> None:
    probe = Probe()
    model = FakeModel(
        calling(
            call("call-a", "echo", text="первый"),
            call("call-b", "shout", text="второй"),
            call("call-c", "echo", text="третий"),
        ),
        answer("Готово."),
    )
    agent = make_agent(model, probe)

    result = agent.ask(QUESTION)

    assert result == "Готово."
    assert probe.calls == [
        ("tool", "echo", {"text": "первый"}),
        ("run", "echo", {"text": "первый"}),
        ("tool", "shout", {"text": "второй"}),
        ("run", "shout", {"text": "второй"}),
        ("tool", "echo", {"text": "третий"}),
        ("run", "echo", {"text": "третий"}),
    ]
    second = model.requests[1]
    assert roles(second) == ["system", "user", "assistant", "tool", "tool", "tool"]
    assert [requested["id"] for requested in second[2]["tool_calls"]] == [
        "call-a",
        "call-b",
        "call-c",
    ]
    assert [(message["tool_call_id"], message["content"]) for message in second[3:]] == [
        ("call-a", "эхо: первый"),
        ("call-b", "ЭХО: ВТОРОЙ!"),
        ("call-c", "эхо: третий"),
    ]


def test_text_that_comes_with_a_call_reaches_on_text() -> None:
    probe = Probe()
    model = FakeModel(
        calling(call("call-1", "echo", text="привет"), text="Сейчас посмотрю."),
        answer("Готово."),
    )
    agent = make_agent(model, probe)

    result = agent.ask(QUESTION)

    # `ask` возвращает текст последнего ответа, а не всё сказанное по дороге.
    assert result == "Готово."
    shown = "".join(probe.texts)
    assert "Сейчас посмотрю." in shown
    assert "Готово." in shown
    assert shown.index("Сейчас посмотрю.") < shown.index("Готово.")
    # Текст пришёл раньше, чем выполнен вызов из того же ответа.
    kinds = [event[0] for event in probe.events]
    assert kinds.index("text") < kinds.index("run")


# --- ошибки tools ------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("name", "arguments", "error"),
    [("lookup", '{"key": "нет такого"}', FAIL_TEXT), ("crash", "{}", CRASH_TEXT)],
    ids=["tool_error", "unexpected_exception"],
)
def test_tool_error_goes_to_the_model_and_not_to_the_owner(
    name: str, arguments: str, error: str
) -> None:
    probe = Probe()
    expected = result_of(name, arguments)
    assert error in expected
    model = FakeModel(calling(ToolCall("call-1", name, arguments)), answer("Не нашёл."))
    agent = make_agent(model, probe)

    result = agent.ask(QUESTION)

    assert result == "Не нашёл."
    assert [ran[0] for ran in probe.runs] == [name]
    assert len(model.requests) == 2
    assert results_by_id(model.requests[1]) == {"call-1": expected}
    assert all(error not in text for text in probe.notices)
    assert all(error not in text for text in probe.texts)
    assert "".join(probe.texts) == "Не нашёл."


@pytest.mark.parametrize(
    ("name", "arguments"),
    [
        ("echo", '{"text": "прив'),
        ("echo", "это не JSON"),
        # Буквально по тикету: и у неизвестного tool в `on_tool` приходят имя и `{}`.
        ("no_such_tool", '{"text": "привет"}'),
    ],
    ids=["json_cut_short", "not_json_at_all", "unknown_tool"],
)
def test_broken_call_gets_the_error_of_the_toolbox_and_ask_goes_on(
    name: str, arguments: str
) -> None:
    probe = Probe()
    twin = make_toolbox(Probe()).call(name, arguments)
    assert twin.is_error
    model = FakeModel(calling(ToolCall("call-1", name, arguments)), answer("Попробую иначе."))
    agent = make_agent(model, probe)

    result = agent.ask(QUESTION)

    assert result == "Попробую иначе."
    assert probe.shown == [(name, {})]
    assert probe.runs == []
    assert len(model.requests) == 2
    assert results_by_id(model.requests[1]) == {"call-1": twin.text}
    assert_paired(model.requests[1])
    assert all(twin.text not in text for text in probe.notices + probe.texts)


# --- переписка между вопросами -----------------------------------------------------------------


def test_conversation_is_kept_between_questions() -> None:
    model = FakeModel(answer("Иванов ", "Пётр."), answer("Никто."))
    agent = make_agent(model, Probe())

    first = agent.ask(QUESTION)
    second = agent.ask(SECOND_QUESTION)

    assert (first, second) == ("Иванов Пётр.", "Никто.")
    request = model.requests[1]
    assert roles(request) == ["system", "user", "assistant", "user"]
    assert [content(message) for message in request] == [
        SYSTEM,
        QUESTION,
        "Иванов Пётр.",
        SECOND_QUESTION,
    ]


def test_calls_of_an_earlier_question_stay_in_the_conversation() -> None:
    model = FakeModel(
        calling(call("call-1", "echo", text="привет")),
        answer("Готово."),
        answer("Никто."),
    )
    agent = make_agent(model, Probe())

    agent.ask(QUESTION)
    agent.ask(SECOND_QUESTION)

    request = model.requests[2]
    assert roles(request) == ["system", "user", "assistant", "tool", "assistant", "user"]
    assert results_by_id(request) == {"call-1": "эхо: привет"}
    assert content(request[4]) == "Готово."
    assert content(request[5]) == SECOND_QUESTION
    assert_paired(request)


# --- предел шагов ------------------------------------------------------------------------------


@pytest.mark.parametrize("max_steps", [1, 3, None], ids=["one", "three", "default_twenty"])
def test_step_limit_stops_a_model_that_keeps_calling_tools(max_steps: int | None) -> None:
    probe = Probe()
    notices_at_request: list[int] = []

    def script(number: int) -> Reply:
        notices_at_request.append(len(probe.notices))
        return calling(call(f"step-{number}", "echo", text=f"шаг {number}"))

    model = FakeModel(script=script)
    options = {} if max_steps is None else {"max_steps": max_steps}
    agent = make_agent(model, probe, **options)

    result = agent.ask(QUESTION)

    assert isinstance(result, str)
    assert len(model.requests) == (max_steps or DEFAULT_MAX_STEPS)
    # Сообщение владельцу приходит после последнего запроса, а не раньше.
    assert set(notices_at_request) == {0}
    assert probe.notices != []
    for notice in probe.notices:
        assert_text_for_owner(notice)


# --- зацикливание ------------------------------------------------------------------------------


def test_loop_of_identical_calls_is_refused_on_the_third_and_stopped_on_the_fifth() -> None:
    probe = Probe()
    notices_at_request: list[int] = []

    def script(number: int) -> Reply:
        notices_at_request.append(len(probe.notices))
        return calling(call(f"call-{number}", "echo", text="одно и то же"))

    model = FakeModel(script=script)
    agent = make_agent(model, probe)

    result = agent.ask(QUESTION)

    assert isinstance(result, str)
    assert len(model.requests) == 5
    # Выполнены только первые два вызова.
    assert probe.runs == [("echo", {"text": "одно и то же"})] * 2
    last = model.requests[4]
    results = [(message["tool_call_id"], message["content"]) for message in tool_messages(last)]
    assert [call_id for call_id, _ in results] == ["call-0", "call-1", "call-2", "call-3"]
    assert results[0][1] == results[1][1] == "эхо: одно и то же"
    for _, refusal in results[2:]:
        assert refusal != "эхо: одно и то же"
        assert refusal.strip() != ""
    assert_paired(last)
    assert set(notices_at_request) == {0}
    assert probe.notices != []
    for notice in probe.notices:
        assert_text_for_owner(notice)


LOOKALIKES: dict[str, Callable[[int], Any]] = {
    "different_arguments": lambda number: call(f"call-{number}", "echo", text=f"текст {number}"),
    "different_tools_same_arguments": lambda number: call(
        f"call-{number}", ("echo", "shout")[number % 2], text="одно и то же"
    ),
    "two_calls_in_turn": lambda number: call(
        f"call-{number}", "echo", text=("чёт", "нечет")[number % 2]
    ),
}


@pytest.mark.parametrize("case", list(LOOKALIKES))
def test_calls_that_differ_are_not_a_loop(case: str) -> None:
    probe = Probe()
    steps = 8
    model = FakeModel(
        *(calling(LOOKALIKES[case](number)) for number in range(steps)),
        answer("Готово."),
    )
    agent = make_agent(model, probe)

    result = agent.ask(QUESTION)

    assert result == "Готово."
    assert len(model.requests) == steps + 1
    assert len(probe.runs) == steps
    assert probe.notices == []
    # Каждый вызов выполнен: модель получила результат самого tool.
    results = contents(model.requests[steps], "tool")
    assert len(results) == steps
    assert all(text.lower().startswith("эхо: ") for text in results)


# Один и тот же вызов в разной записи JSON: имя tool и записи аргументов по очереди.
SAME_CALL_WRITTEN_DIFFERENTLY: dict[str, tuple[str, list[str]]] = {
    "whitespace": (
        "echo",
        [
            '{"text": "одно и то же"}',
            '{"text":"одно и то же"}',
            '{ "text" : "одно и то же" }',
            '{\n  "text": "одно и то же"\n}',
            '{"text":\t"одно и то же"}',
        ],
    ),
    "key_order": (
        "fetch",
        ['{"tag": "альфа", "lines": 2}', '{"lines": 2, "tag": "альфа"}'],
    ),
    "whitespace_and_key_order": (
        "fetch",
        [
            '{"tag": "альфа", "lines": 2}',
            '{"lines":2,"tag":"альфа"}',
            '{ "tag": "альфа",\n  "lines": 2 }',
            '{"lines": 2,  "tag": "альфа"}',
            '{"tag":"альфа","lines":2}',
        ],
    ),
}


@pytest.mark.parametrize("case", list(SAME_CALL_WRITTEN_DIFFERENTLY))
def test_same_arguments_written_as_another_json_text_are_the_same_call(case: str) -> None:
    probe = Probe()
    name, variants = SAME_CALL_WRITTEN_DIFFERENTLY[case]
    arguments = json.loads(variants[0])
    assert all(json.loads(variant) == arguments for variant in variants)
    # Подряд идут разные записи: сравнение аргументов как текста повтора бы не заметило.
    written = [variants[number % len(variants)] for number in range(DEFAULT_MAX_STEPS)]
    assert all(one != other for one, other in zip(written, written[1:], strict=False))
    executed = result_of(name, variants[0])
    model = FakeModel(
        script=lambda number: calling(ToolCall(f"call-{number}", name, written[number]))
    )
    agent = make_agent(model, probe)

    result = agent.ask(QUESTION)

    assert isinstance(result, str)
    assert len(model.requests) == 5
    assert probe.runs == [(name, arguments)] * 2
    results = [
        (message["tool_call_id"], message["content"])
        for message in tool_messages(model.requests[4])
    ]
    assert [call_id for call_id, _ in results] == ["call-0", "call-1", "call-2", "call-3"]
    assert results[0][1] == results[1][1] == executed
    for _, refusal in results[2:]:
        assert refusal != executed
        assert refusal.strip() != ""
    assert_paired(model.requests[4])
    assert probe.notices != []
    for notice in probe.notices:
        assert_text_for_owner(notice)


# --- обрыв по пределу длины --------------------------------------------------------------------


def cut_off_reply(case: str) -> list[Any]:
    """Ответ с вызовами, оборванный по пределу длины."""
    events: dict[str, list[Any]] = {
        "arguments_cut_short": [ToolCall("cut-1", "echo", '{"text": "обрез')],
        "arguments_look_complete": [call("cut-1", "echo", text="целый")],
        "text_and_call": [TextDelta("Сейчас посмотрю. "), call("cut-1", "echo", text="целый")],
        "second_call_cut_short": [
            call("cut-1", "echo", text="целый"),
            ToolCall("cut-2", "echo", '{"te'),
        ],
    }
    return [*events[case], Finish("length")]


@pytest.mark.parametrize(
    "case",
    ["arguments_cut_short", "arguments_look_complete", "text_and_call", "second_call_cut_short"],
)
def test_calls_of_a_cut_off_answer_are_not_executed_and_the_model_tries_again(case: str) -> None:
    probe = Probe()
    model = FakeModel(cut_off_reply(case), answer("Готово."))
    agent = make_agent(model, probe)

    result = agent.ask(QUESTION)

    assert result == "Готово."
    assert probe.runs == []
    assert probe.shown == []
    assert len(model.requests) == 2
    second = model.requests[1]
    assert second[0]["content"] == SYSTEM
    assert (second[1]["role"], second[1]["content"]) == ("user", QUESTION)
    # Ни вызовов оборванного ответа, ни результата без пары.
    assert requested_calls(second) == []
    assert tool_messages(second) == []
    # Модель узнаёт об обрыве: второй запрос — не повтор первого.
    assert len(second) > len(model.requests[0])


def test_cut_off_text_answer_is_returned_as_is_with_a_notice() -> None:
    probe = Probe()
    model = FakeModel(answer("Юристом работает Ива", reason="length"))
    agent = make_agent(model, probe)

    result = agent.ask(QUESTION)

    assert result == "Юристом работает Ива"
    assert "".join(probe.texts) == "Юристом работает Ива"
    assert len(model.requests) == 1
    assert probe.notices != []
    for notice in probe.notices:
        assert_text_for_owner(notice)


# --- сбой модели -------------------------------------------------------------------------------


# Отчего ответ не получен: сбой модели или прерывание ответа владельцем.
FAILURES: dict[str, type[BaseException]] = {
    "model_error": ModelError,
    "keyboard_interrupt": KeyboardInterrupt,
}


def failing_reply(moment: str, kind: str = "model_error") -> Reply:
    """Ответ, на котором модель отказывает: при вызове `stream` или посреди потока."""
    failure = FAILURES[kind]("Модель не ответила: соединение разорвано.")
    replies: dict[str, Reply] = {
        "at_the_call_of_stream": failure,
        "before_the_first_event": [failure],
        "in_the_middle_of_the_text": [TextDelta("Юристом раб"), failure],
        "after_a_call_in_the_same_answer": [call("call-x", "echo", text="привет"), failure],
    }
    return replies[moment]


MOMENTS = [
    "at_the_call_of_stream",
    "before_the_first_event",
    "in_the_middle_of_the_text",
    "after_a_call_in_the_same_answer",
]
# Моменты, в которые от несостоявшегося ответа не пришло ничего.
NOTHING_CAME = ["at_the_call_of_stream", "before_the_first_event"]


def assert_no_answer_note(message: dict[str, Any]) -> None:
    """Сообщение на месте неполученного ответа: `assistant` с непустым текстом и без вызовов."""
    assert message["role"] == "assistant"
    assert content(message).strip() != ""
    assert not message.get("tool_calls")


@pytest.mark.parametrize("moment", MOMENTS)
def test_model_error_leaves_ask_and_the_question_leaves_the_conversation(moment: str) -> None:
    model = FakeModel(failing_reply(moment), answer("Никто."))
    agent = make_agent(model, Probe())

    with pytest.raises(ModelError):
        agent.ask(QUESTION)
    result = agent.ask(SECOND_QUESTION)

    assert result == "Никто."
    request = model.requests[1]
    assert roles(request) == ["system", "user"]
    assert request[1]["content"] == SECOND_QUESTION
    assert all(QUESTION not in content(message) for message in request)


@pytest.mark.parametrize("moment", MOMENTS)
def test_keyboard_interrupt_from_stream_removes_a_question_without_executed_calls(
    moment: str,
) -> None:
    probe = Probe()
    model = FakeModel(failing_reply(moment, "keyboard_interrupt"), answer("Никто."))
    agent = make_agent(model, probe)

    with pytest.raises(KeyboardInterrupt):
        agent.ask(QUESTION)
    result = agent.ask(SECOND_QUESTION)

    assert result == "Никто."
    assert probe.runs == []
    request = model.requests[1]
    assert roles(request) == ["system", "user"]
    assert request[1]["content"] == SECOND_QUESTION
    assert all(QUESTION not in content(message) for message in request)


@pytest.mark.parametrize("moment", MOMENTS)
@pytest.mark.parametrize("kind", list(FAILURES))
def test_failure_after_executed_calls_keeps_the_question_with_what_was_done(
    kind: str, moment: str
) -> None:
    probe = Probe()
    model = FakeModel(
        calling(call("call-1", "echo", text="привет")),
        failing_reply(moment, kind),
        answer("Никто."),
    )
    agent = make_agent(model, probe)

    with pytest.raises(FAILURES[kind]):
        agent.ask(QUESTION)
    result = agent.ask(SECOND_QUESTION)

    assert result == "Никто."
    # Вызов из несостоявшегося ответа не выполнен, выполненный — не повторён.
    assert probe.runs == [("echo", {"text": "привет"})]
    request = model.requests[2]
    # Вопрос, ответ модели с вызовом и результат вызова — на месте.
    assert roles(request)[:4] == ["system", "user", "assistant", "tool"]
    assert request[1]["content"] == QUESTION
    assert [requested["id"] for requested in request[2]["tool_calls"]] == ["call-1"]
    assert (request[3]["tool_call_id"], request[3]["content"]) == ("call-1", "эхо: привет")
    # После результатов — сообщение `assistant` с непустым текстом, затем новый вопрос.
    assert_no_answer_note(request[-2])
    assert (request[-1]["role"], request[-1]["content"]) == ("user", SECOND_QUESTION)
    assert contents(request, "user") == [QUESTION, SECOND_QUESTION]
    assert_paired(request)
    if moment in NOTHING_CAME:
        assert roles(request) == ["system", "user", "assistant", "tool", "assistant", "user"]


@pytest.mark.parametrize("kind", list(FAILURES))
def test_failure_after_several_steps_keeps_every_executed_call(kind: str) -> None:
    probe = Probe()
    model = FakeModel(
        calling(call("call-1", "echo", text="первый")),
        calling(call("call-2", "shout", text="второй"), call("call-3", "echo", text="третий")),
        failing_reply("at_the_call_of_stream", kind),
        answer("Никто."),
    )
    agent = make_agent(model, probe)

    with pytest.raises(FAILURES[kind]):
        agent.ask(QUESTION)
    agent.ask(SECOND_QUESTION)

    assert len(probe.runs) == 3
    request = model.requests[3]
    assert roles(request) == [
        "system",
        "user",
        "assistant",
        "tool",
        "assistant",
        "tool",
        "tool",
        "assistant",
        "user",
    ]
    assert [requested["id"] for requested in requested_calls(request)] == [
        "call-1",
        "call-2",
        "call-3",
    ]
    assert results_by_id(request) == {
        "call-1": "эхо: первый",
        "call-2": "ЭХО: ВТОРОЙ!",
        "call-3": "эхо: третий",
    }
    assert_no_answer_note(request[-2])
    assert contents(request, "user") == [QUESTION, SECOND_QUESTION]
    assert_paired(request)


@pytest.mark.parametrize("moment", MOMENTS)
def test_model_error_keeps_the_questions_answered_before(moment: str) -> None:
    model = FakeModel(answer("Иванов Пётр."), failing_reply(moment), answer("Никто."))
    agent = make_agent(model, Probe())
    failed_question = "Вопрос, на котором модель откажет"

    agent.ask(QUESTION)
    with pytest.raises(ModelError):
        agent.ask(failed_question)
    agent.ask(SECOND_QUESTION)

    request = model.requests[2]
    assert roles(request) == ["system", "user", "assistant", "user"]
    assert [content(message) for message in request] == [
        SYSTEM,
        QUESTION,
        "Иванов Пётр.",
        SECOND_QUESTION,
    ]


@pytest.mark.parametrize("kind", list(FAILURES))
def test_failure_after_executed_calls_keeps_the_questions_answered_before(kind: str) -> None:
    model = FakeModel(
        answer("Иванов Пётр."),
        calling(call("call-1", "echo", text="привет")),
        failing_reply("at_the_call_of_stream", kind),
        answer("Никто."),
    )
    agent = make_agent(model, Probe())
    failed_question = "Вопрос, на котором модель откажет"

    agent.ask(QUESTION)
    with pytest.raises(FAILURES[kind]):
        agent.ask(failed_question)
    agent.ask(SECOND_QUESTION)

    request = model.requests[3]
    assert roles(request) == [
        "system",
        "user",
        "assistant",
        "user",
        "assistant",
        "tool",
        "assistant",
        "user",
    ]
    assert [content(message) for message in request[:4]] == [
        SYSTEM,
        QUESTION,
        "Иванов Пётр.",
        failed_question,
    ]
    assert results_by_id(request) == {"call-1": "эхо: привет"}
    assert_no_answer_note(request[-2])
    assert content(request[-1]) == SECOND_QUESTION
    assert_paired(request)


def test_keyboard_interrupt_from_a_tool_leaves_a_result_for_every_call_of_the_answer() -> None:
    probe = Probe()

    def wait() -> str:
        probe.ran("wait")
        raise KeyboardInterrupt

    interrupted = Tool("wait", "Wait for the owner.", {"type": "object", "properties": {}}, wait)
    model = FakeModel(
        calling(
            call("call-a", "echo", text="первый"),
            ToolCall("call-b", "wait", "{}"),
            call("call-c", "echo", text="третий"),
        ),
        answer("Никто."),
    )
    agent = make_agent(model, probe, toolbox=make_toolbox(probe, interrupted))

    with pytest.raises(KeyboardInterrupt):
        agent.ask(QUESTION)
    # Прерывание уходит дальше сразу: вызов после прерванного не выполняется.
    assert probe.runs == [("echo", {"text": "первый"}), ("wait", {})]
    result = agent.ask(SECOND_QUESTION)

    assert result == "Никто."
    assert len(probe.runs) == 2
    request = model.requests[1]
    assert contents(request, "user") == [QUESTION, SECOND_QUESTION]
    assert (request[-1]["role"], request[-1]["content"]) == ("user", SECOND_QUESTION)
    assert [requested["id"] for requested in requested_calls(request)] == [
        "call-a",
        "call-b",
        "call-c",
    ]
    # У каждого вызова прерванного ответа есть сообщение `tool`; выполненный — со своим результатом.
    assert [message["tool_call_id"] for message in tool_messages(request)] == [
        "call-a",
        "call-b",
        "call-c",
    ]
    assert results_by_id(request)["call-a"] == "эхо: первый"
    assert_paired(request)


# --- вытеснение --------------------------------------------------------------------------------

# Строк в результате `fetch`: один такой результат помещается в маленькое окно, два — нет.
BIG = 60
# Вдвое меньше: два помещаются, но вместе с большим — уже нет.
HALF = 30
# Один такой результат больше всего, что помещается в маленькое окно.
HUGE = 150


def fetching(call_id: str, tag: str, lines: int) -> Any:
    """Вызов `fetch`, результат которого — `big_text(tag, lines)`."""
    return call(call_id, "fetch", tag=tag, lines=lines)


def test_two_big_results_do_not_fit_the_small_window() -> None:
    """Предпосылка тестов вытеснения: размеры подобраны под формулу и размер запроса из тикета."""
    limit = budget(SMALL_WINDOW)
    big, half = big_text("альфа", BIG), big_text("альфа", HALF)
    one = fetching("call-0", "альфа", BIG)

    assert limit == 5372
    assert budget(32768) == 65945
    # В размер запроса входят схемы реестра и вызовы, а не только содержимое сообщений.
    schemas = len(json.dumps(make_toolbox(Probe()).schemas(), ensure_ascii=False))
    assert planned() == schemas + len(SYSTEM)
    assert planned(QUESTION, one) == planned() + len(QUESTION) + len("fetch") + len(one.arguments)
    assert planned(QUESTION, one, big) <= limit - SLACK
    assert planned(QUESTION, one, big, one, big) > limit
    assert planned(QUESTION, one, one, one, half, half) <= limit - SLACK
    assert planned(QUESTION, one, big, one, one, half, half) > limit
    assert len(big_text("альфа", HUGE)) > limit


def test_size_of_a_request_counts_contents_calls_and_schemas() -> None:
    """Помощник `size` считает ровно то, что названо в тикете."""
    schemas = make_toolbox(Probe()).schemas()
    one = fetching("call-0", "альфа", 2)
    request = [
        {"role": "system", "content": SYSTEM},
        {"role": "user", "content": QUESTION},
        {
            "role": "assistant",
            "content": None,
            "tool_calls": [
                {
                    "id": "call-0",
                    "type": "function",
                    "function": {"name": "fetch", "arguments": one.arguments},
                }
            ],
        },
        {"role": "tool", "tool_call_id": "call-0", "content": "ответ tool"},
    ]

    assert size(request, schemas) == (
        len(SYSTEM)
        + len(QUESTION)
        + len("fetch")
        + len(one.arguments)
        + len("ответ tool")
        + len(json.dumps(schemas, ensure_ascii=False))
    )
    assert size(request, schemas) == planned(QUESTION, one, "ответ tool")
    assert (
        size(request, [])
        == size(request, schemas) - len(json.dumps(schemas, ensure_ascii=False)) + 2
    )


def test_old_results_are_replaced_with_marks_when_the_window_is_small() -> None:
    probe = Probe()
    tags = ["альфа", "бета", "гамма"]
    calls = [fetching(f"call-{number}", tag, BIG) for number, tag in enumerate(tags)]
    originals = {f"call-{number}": big_text(tag, BIG) for number, tag in enumerate(tags)}
    model = FakeModel(*(calling(one) for one in calls), answer("Готово."))
    agent = make_agent(model, probe, context_window=SMALL_WINDOW)
    limit = budget(SMALL_WINDOW)
    big = originals["call-0"]
    # Один целый результат помещается с запасом, два — нет; один целый и две пометки помещаются.
    assert planned(QUESTION, calls[0], big) <= limit - SLACK
    assert planned(QUESTION, *calls[:2], big, big) > limit
    assert planned(QUESTION, *calls, big) + 2 * MARK_ROOM <= limit

    result = agent.ask(QUESTION)

    assert result == "Готово."
    assert len(probe.runs) == 3
    assert len(model.requests) == 4
    states = [
        assert_request_fits(model, number, question=QUESTION, originals=originals)
        for number in range(4)
    ]
    assert states == [
        {},
        {"call-0": "intact"},
        {"call-0": "mark", "call-1": "intact"},
        {"call-0": "mark", "call-1": "mark", "call-2": "intact"},
    ]
    # Вызовы на месте: вытеснен только текст результата.
    assert [requested["id"] for requested in requested_calls(model.requests[3])] == [
        "call-0",
        "call-1",
        "call-2",
    ]


def test_all_results_of_the_last_answer_with_calls_stay_intact() -> None:
    probe = Probe()
    calls = [
        fetching("call-0", "альфа", BIG),
        fetching("call-1", "бета", HALF),
        fetching("call-2", "гамма", HALF),
    ]
    originals = {
        "call-0": big_text("альфа", BIG),
        "call-1": big_text("бета", HALF),
        "call-2": big_text("гамма", HALF),
    }
    model = FakeModel(
        calling(calls[0]),
        calling(calls[1], calls[2]),
        answer("Готово."),
        answer("Никто."),
    )
    agent = make_agent(model, probe, context_window=SMALL_WINDOW)
    limit = budget(SMALL_WINDOW)
    # Все три результата целыми не помещаются; с пометкой на месте старого — с запасом, и на
    # втором вопросе тоже.
    assert planned(QUESTION, *calls, *originals.values()) > limit
    kept = [QUESTION, *calls, originals["call-1"], originals["call-2"], "Готово.", SECOND_QUESTION]
    assert planned(*kept) + MARK_ROOM <= limit - SLACK

    agent.ask(QUESTION)
    agent.ask(SECOND_QUESTION)

    assert len(model.requests) == 4
    expected = {"call-0": "mark", "call-1": "intact", "call-2": "intact"}
    states = [
        assert_request_fits(model, number, question=QUESTION, originals=originals)
        for number in range(3)
    ]
    assert states == [{}, {"call-0": "intact"}, expected]
    # И на следующем вопросе последний ответ с вызовами — тот же: его результаты целы.
    state = assert_request_fits(model, 3, question=SECOND_QUESTION, originals=originals)
    assert state == expected
    assert contents(model.requests[3], "user") == [QUESTION, SECOND_QUESTION]


@pytest.mark.parametrize(
    ("lines", "expected"),
    [
        (HALF, ["intact", "intact", "intact"]),
        (40, ["mark", "intact", "intact"]),
        (BIG, ["mark", "mark", "intact"]),
    ],
    ids=["three_fit", "two_fit", "one_fits"],
)
def test_results_of_one_answer_are_marked_from_the_oldest_only_as_far_as_needed(
    lines: int, expected: list[str]
) -> None:
    probe = Probe()
    tags = ["альфа", "бета", "гамма"]
    calls = [fetching(f"call-{number}", tag, lines) for number, tag in enumerate(tags)]
    originals = {f"call-{number}": big_text(tag, lines) for number, tag in enumerate(tags)}
    model = FakeModel(calling(*calls), answer("Готово."))
    agent = make_agent(model, probe, context_window=SMALL_WINDOW)
    limit = budget(SMALL_WINDOW)
    whole = [originals[f"call-{number}"] for number in range(3) if expected[number] == "intact"]
    marks = expected.count("mark")
    # Столько целых результатов помещается с запасом — вместе с пометками на месте остальных.
    assert planned(QUESTION, *calls, *whole) + marks * MARK_ROOM <= limit - SLACK
    # А на один больше — уже нет, даже без единого символа на месте остальных.
    if marks:
        assert planned(QUESTION, *calls, *whole, originals["call-0"]) > limit

    result = agent.ask(QUESTION)

    assert result == "Готово."
    assert len(probe.runs) == 3
    state = assert_request_fits(model, 1, question=QUESTION, originals=originals)
    assert [state[f"call-{number}"] for number in range(3)] == expected


def test_older_questions_are_removed_before_results_of_the_last_answer_are_touched() -> None:
    probe = Probe()
    earlier = "Вопрос, заданный раньше?"
    said = big_text("сказано", 45)
    calls = [fetching("call-0", "альфа", 40), fetching("call-1", "бета", 40)]
    originals = {"call-0": big_text("альфа", 40), "call-1": big_text("бета", 40)}
    model = FakeModel(answer(said), calling(*calls), answer("Готово."))
    agent = make_agent(model, probe, context_window=SMALL_WINDOW)
    limit = budget(SMALL_WINDOW)
    # Прежний вопрос с ответом и оба результата вместе не помещаются; без прежнего вопроса оба
    # результата помещаются с запасом. Пометка на месте старшего результата тоже уместила бы
    # запрос — но результаты последнего ответа трогаются, только когда иначе не уместить.
    assert planned(earlier, said, QUESTION) <= limit - SLACK
    assert planned(earlier, said, QUESTION, *calls, *originals.values()) > limit
    assert planned(QUESTION, *calls, *originals.values()) <= limit - SLACK
    assert planned(earlier, said, QUESTION, *calls, originals["call-1"]) + MARK_ROOM <= limit

    agent.ask(earlier)
    agent.ask(QUESTION)

    assert len(model.requests) == 3
    # Пока переписка помещается, прежний вопрос на месте.
    assert [content(message) for message in model.requests[1]] == [SYSTEM, earlier, said, QUESTION]
    state = assert_request_fits(model, 2, question=QUESTION, originals=originals)
    assert state == {"call-0": "intact", "call-1": "intact"}
    texts = [content(message) for message in model.requests[2]]
    assert earlier not in texts
    assert all(said.split("\n")[0] not in text for text in texts)
    assert roles(model.requests[2]) == ["system", "user", "assistant", "tool", "tool"]


def test_the_very_last_result_stays_intact_when_the_request_cannot_fit() -> None:
    probe = Probe()
    calls = [fetching("call-0", "альфа", BIG), fetching("call-1", "бета", HUGE)]
    originals = {"call-0": big_text("альфа", BIG), "call-1": big_text("бета", HUGE)}
    model = FakeModel(calling(*calls), answer("Готово."))
    agent = make_agent(model, probe, context_window=SMALL_WINDOW)
    # Последний результат один больше всего, что помещается в окно: запрос уместить нельзя.
    assert len(originals["call-1"]) > budget(SMALL_WINDOW)

    result = agent.ask(QUESTION)

    assert result == "Готово."
    assert len(probe.runs) == 2
    state = assert_request_fits(
        model, 1, question=QUESTION, originals=originals, within_budget=False
    )
    assert state == {"call-0": "mark", "call-1": "intact"}


def test_result_shorter_than_the_mark_is_left_as_it_was() -> None:
    probe = Probe()
    calls = [
        # Пустой результат короче любой пометки: она не пуста.
        fetching("call-0", "пусто", 0),
        call("call-1", "echo", text="а"),
        fetching("call-2", "альфа", BIG),
        fetching("call-3", "бета", BIG),
        fetching("call-4", "гамма", BIG),
    ]
    originals = {
        "call-0": "",
        "call-1": "эхо: а",
        "call-2": big_text("альфа", BIG),
        "call-3": big_text("бета", BIG),
        "call-4": big_text("гамма", BIG),
    }
    model = FakeModel(*(calling(one) for one in calls), answer("Готово."))
    agent = make_agent(model, probe, context_window=SMALL_WINDOW)
    limit = budget(SMALL_WINDOW)
    big = originals["call-4"]
    assert planned(QUESTION, *calls, big, big) > limit
    assert planned(QUESTION, *calls, big) + 4 * MARK_ROOM <= limit

    result = agent.ask(QUESTION)

    assert result == "Готово."
    assert len(model.requests) == 6
    # Короткий результат либо цел, либо заменён пометкой не длиннее его: это проверяет
    # `assert_mark`.
    states = [
        assert_request_fits(model, number, question=QUESTION, originals=originals)
        for number in range(6)
    ]
    last = states[5]
    assert (last["call-2"], last["call-3"], last["call-4"]) == ("mark", "mark", "intact")
    assert last["call-0"] == "intact"
    assert results_by_id(model.requests[5])["call-0"] == ""


def test_nothing_is_replaced_while_the_conversation_fits_the_window() -> None:
    tags = ["альфа", "бета", "гамма"]
    originals = {f"call-{number}": big_text(tag, BIG) for number, tag in enumerate(tags)}
    model = FakeModel(
        *(
            calling(call(f"call-{number}", "fetch", tag=tag, lines=BIG))
            for number, tag in enumerate(tags)
        ),
        answer("Готово."),
    )
    # Окно по умолчанию: три больших результата занимают малую его часть.
    agent = make_agent(model, Probe())

    agent.ask(QUESTION)

    assert results_by_id(model.requests[3]) == originals


@pytest.mark.parametrize("excess", [None, 5], ids=["far_over_the_window", "five_chars_over"])
def test_oldest_questions_are_removed_with_their_answers_when_there_is_nothing_to_mark(
    excess: int | None,
) -> None:
    questions = [f"Вопрос номер {number}?" for number in range(4)]
    limit = budget(SMALL_WINDOW)
    length = 45 * 40 - 1
    if excess is not None:
        # Запрос шире окна на несколько символов: убрать один только вопрос было бы «достаточно».
        length = (limit + excess - planned(*questions)) // 3 + 1
    answers = [big_text(f"ответ{number}", 50)[:length] for number in range(3)]
    assert all(len(text) == length for text in answers)
    model = FakeModel(*(answer(text) for text in answers), answer("Конец."))
    agent = make_agent(model, Probe(), context_window=SMALL_WINDOW)
    # Три вопроса с двумя ответами помещаются, четыре с тремя — нет; последняя пара помещается.
    kept = planned(*questions[:3], *answers[:2])
    assert kept < limit - 500
    over = planned(*questions, *answers) - limit
    assert over > 0
    if excess is not None:
        assert over < len(questions[0])

    for question in questions:
        agent.ask(question)

    # Пока переписка помещается, она вся на месте.
    assert [content(message) for message in model.requests[2]] == [
        SYSTEM,
        questions[0],
        answers[0],
        questions[1],
        answers[1],
        questions[2],
    ]
    request = model.requests[3]
    assert_request_fits(model, 3, question=questions[3], originals={})
    texts = [content(message) for message in request]
    # Самый старый вопрос убран целиком: ни его самого, ни ответа на него.
    assert questions[0] not in texts
    assert all(answers[0].split("\n")[0] not in text for text in texts)
    # Последний из прежних вопросов помещается и остаётся со своим ответом.
    assert texts[-3:] == [questions[2], answers[2], questions[3]]


@pytest.mark.parametrize("excess", [0, 1], ids=["exactly_the_budget", "one_char_over"])
def test_request_of_exactly_the_budget_is_whole_and_one_char_more_is_not(excess: int) -> None:
    """Граница бюджета: запрос ровно в бюджет не тронут, на символ больше — уже не помещается."""
    earlier = "Вопрос, заданный раньше?"
    limit = budget(SMALL_WINDOW)
    length = limit + excess - planned(earlier, QUESTION)
    said = big_text("сказано", length // 40 + 1)[:length]
    assert len(said) == length
    model = FakeModel(answer(said), answer("Готово."))
    agent = make_agent(model, Probe(), context_window=SMALL_WINDOW)
    assert planned(earlier, said, QUESTION) == limit + excess

    agent.ask(earlier)
    agent.ask(QUESTION)

    assert len(model.requests) == 2
    request = model.requests[1]
    assert model.tools[1] == make_toolbox(Probe()).schemas()
    texts = [content(message) for message in request]
    if excess == 0:
        assert size(request, model.tools[1]) == limit
        assert texts == [SYSTEM, earlier, said, QUESTION]
    else:
        # Пометить нечего: прежний вопрос убран вместе с ответом, текущий остался.
        assert_request_fits(model, 1, question=QUESTION, originals={})
        assert texts == [SYSTEM, QUESTION]


def test_oldest_questions_are_removed_with_their_calls_when_marks_are_not_enough() -> None:
    probe = Probe()
    turns = 5
    questions = [f"Вопрос номер {number}?" for number in range(turns + 1)]
    answers = [big_text(f"ответ{number}", 12) for number in range(turns)]
    tags = ["альфа", "бета", "гамма", "дельта", "эпсилон"]
    lines = 50
    calls = [fetching(f"call-{number}", tag, lines) for number, tag in enumerate(tags)]
    originals = {f"call-{number}": big_text(tag, lines) for number, tag in enumerate(tags)}
    replies: list[Reply] = []
    for number in range(turns):
        replies.append(calling(calls[number]))
        replies.append(answer(answers[number]))
    model = FakeModel(*replies, answer("Конец."))
    agent = make_agent(model, probe, context_window=SMALL_WINDOW)
    limit = budget(SMALL_WINDOW)
    result = originals["call-0"]
    assert all(len(text) == len(result) for text in originals.values())
    # Второй вопрос: первый с вызовом, результатом и ответом помещается с запасом.
    assert planned(questions[0], calls[0], result, answers[0], questions[1]) <= limit - SLACK
    # Третий вопрос: с двумя целыми результатами запрос не помещается, с одним целым и пометкой
    # на месте другого — помещается.
    third = planned(*questions[:3], *calls[:2], *answers[:2])
    assert third + 2 * len(result) > limit
    assert third + len(result) + MARK_ROOM <= limit
    # Шестой вопрос: даже без единого символа старых результатов запрос не помещается —
    # а результат последнего ответа с вызовами остаётся, пока запрос можно уместить без него.
    assert planned(*questions, *calls, *answers, result) > limit
    # А один пятый вопрос с вызовом и ответом помещается с запасом.
    fifth = planned(questions[4], calls[4], result, answers[4], questions[5])
    assert fifth <= limit - SLACK

    for question in questions:
        agent.ask(question)

    assert len(model.requests) == 2 * turns + 1
    assert len(probe.runs) == turns
    states = [
        assert_request_fits(model, number, question=questions[number // 2], originals=originals)
        for number in range(len(model.requests))
    ]
    # Первый вопрос ещё помещается целиком, когда задан второй.
    assert [content(message) for message in model.requests[2]] == [
        SYSTEM,
        questions[0],
        "",
        originals["call-0"],
        answers[0],
        questions[1],
    ]
    # Третий вопрос: сначала пометки — старый результат вытеснен, а сам вопрос остался.
    assert states[4] == {"call-0": "mark", "call-1": "intact"}
    assert [content(message) for message in model.requests[4]][1:3] == [questions[0], ""]
    assert answers[0] in [content(message) for message in model.requests[4]]
    # Шестой вопрос: пометок уже недостаточно — первый вопрос убран целиком.
    request = model.requests[2 * turns]
    texts = [content(message) for message in request]
    assert questions[0] not in texts
    assert all(answers[0].split("\n")[0] not in text for text in texts)
    assert "call-0" not in results_by_id(request)
    assert "call-0" not in [requested["id"] for requested in requested_calls(request)]
    # Последний из прежних вопросов остаётся целиком: вызов, его результат и ответ.
    assert texts[-5:] == [questions[4], "", originals["call-4"], answers[4], questions[5]]


def test_long_arguments_are_evicted_with_the_oldest_questions() -> None:
    probe = Probe()

    def save(text: str) -> str:
        probe.ran("save", text=text)
        return "Сохранено."

    parameters = {
        "type": "object",
        "properties": {"text": {"type": "string"}},
        "required": ["text"],
    }
    toolbox = make_toolbox(probe, Tool("save", "Store the text.", parameters, save))
    turns = 4
    questions = [f"Вопрос номер {number}?" for number in range(turns)]
    notes = [big_text(f"заметка{number}", 28) for number in range(turns)]
    calls = [call(f"call-{number}", "save", text=notes[number]) for number in range(turns)]
    answers = [f"Записал заметку {number}." for number in range(turns)]
    originals = {f"call-{number}": "Сохранено." for number in range(turns)}
    replies: list[Reply] = []
    for number in range(turns):
        replies.append(calling(calls[number]))
        replies.append(answer(answers[number]))
    model = FakeModel(*replies)
    agent = make_agent(model, probe, toolbox=toolbox, context_window=SMALL_WINDOW)
    limit = budget(SMALL_WINDOW)
    saved = "Сохранено."
    # Место занимают аргументы вызовов, а не результаты.
    assert all(len(one.arguments) > 100 * len(saved) for one in calls)
    # Три вопроса с вызовами и ответами и четвёртый вопрос помещаются с запасом.
    three = [*questions[:3], *calls[:3], *[saved] * 3, *answers[:3]]
    assert planned(*three, questions[3], toolbox=toolbox) <= limit - SLACK
    # С четвёртым вызовом запрос не помещается, даже если бы от результатов не осталось ничего:
    # пометки тут не помогут.
    assert planned(*questions, *calls, *answers[:3], toolbox=toolbox) > limit

    for question in questions:
        agent.ask(question)

    assert len(model.requests) == 2 * turns
    assert len(probe.runs) == turns
    for number in range(len(model.requests)):
        assert_request_fits(model, number, question=questions[number // 2], originals=originals)
    # Пока запрос помещается, вся переписка на месте.
    assert contents(model.requests[6], "user") == questions
    assert [
        json.loads(requested["function"]["arguments"])
        for requested in requested_calls(model.requests[6])
    ] == [{"text": note} for note in notes[:3]]
    # После четвёртого вызова самый старый вопрос убран вместе с вызовом и его аргументами.
    request = model.requests[7]
    assert questions[0] not in contents(request, "user")
    kept_calls = requested_calls(request)
    assert "call-0" not in [requested["id"] for requested in kept_calls]
    assert "call-0" not in results_by_id(request)
    assert all("заметка0" not in requested["function"]["arguments"] for requested in kept_calls)
    assert all("заметка0" not in content(message) for message in request)
    # Последний из прежних вопросов и текущий — целиком, с аргументами вызовов.
    assert contents(request, "user")[-2:] == [questions[2], questions[3]]
    assert [requested["id"] for requested in kept_calls][-2:] == ["call-2", "call-3"]
    assert [json.loads(requested["function"]["arguments"]) for requested in kept_calls[-2:]] == [
        {"text": notes[2]},
        {"text": notes[3]},
    ]
    assert roles(request)[-7:] == [
        "user",
        "assistant",
        "tool",
        "assistant",
        "user",
        "assistant",
        "tool",
    ]
    assert content(request[-4]) == answers[2]


# --- потолок ответа (тикет #25) ----------------------------------------------------------------

# Потолки ответа для маленького окна. Числа подобраны так, что место под запрос —
# `int((окно - потолок) * 2.3)` — на символ меньше, чем разность `int(окно * 2.3)` и
# `int(потолок * 2.3)`: формула с другим порядком действий от этого отличается.
SMALL_OUTPUT_LIMIT = 103
BIG_OUTPUT_LIMIT = 1203

# Как агенту задан потолок ответа: случай -> (аргументы `Agent`, потолок для расчёта места).
OUTPUT_LIMITS: dict[str, tuple[dict[str, Any], int | None]] = {
    "not_given": ({}, None),
    "none": ({"max_output_tokens": None}, None),
    "small": ({"max_output_tokens": SMALL_OUTPUT_LIMIT}, SMALL_OUTPUT_LIMIT),
    "big": ({"max_output_tokens": BIG_OUTPUT_LIMIT}, BIG_OUTPUT_LIMIT),
}


def test_room_for_the_request_is_the_window_without_the_output_limit() -> None:
    """Предпосылка тестов потолка ответа: числа — по формуле тикета #25."""
    assert budget(SMALL_WINDOW) == budget(SMALL_WINDOW, SMALL_WINDOW // 8) == 5372
    assert budget(SMALL_WINDOW, SMALL_OUTPUT_LIMIT) == 5901
    assert budget(SMALL_WINDOW, BIG_OUTPUT_LIMIT) == 3371
    assert budget(32768, 8192) == 56524
    whole = int(SMALL_WINDOW * CHARS_PER_TOKEN)
    for limit in (SMALL_OUTPUT_LIMIT, BIG_OUTPUT_LIMIT):
        assert budget(SMALL_WINDOW, limit) == whole - int(limit * CHARS_PER_TOKEN) - 1


@pytest.mark.parametrize("excess", [0, 1], ids=["exactly_the_room", "one_char_over"])
@pytest.mark.parametrize("case", list(OUTPUT_LIMITS))
def test_request_of_exactly_the_room_left_by_the_output_limit_is_whole(
    case: str, excess: int
) -> None:
    """Граница места под запрос: `token_chars(окно - потолок ответа)`, без потолка — как раньше."""
    options, max_output_tokens = OUTPUT_LIMITS[case]
    earlier = "Вопрос, заданный раньше?"
    limit = budget(SMALL_WINDOW, max_output_tokens)
    length = limit + excess - planned(earlier, QUESTION)
    said = big_text("сказано", length // 40 + 1)[:length]
    assert len(said) == length
    model = FakeModel(answer(said), answer("Готово."))
    agent = make_agent(model, Probe(), context_window=SMALL_WINDOW, **options)
    assert planned(earlier, said, QUESTION) == limit + excess

    agent.ask(earlier)
    agent.ask(QUESTION)

    assert len(model.requests) == 2
    request = model.requests[1]
    texts = [content(message) for message in request]
    if excess == 0:
        assert size(request, model.tools[1]) == limit
        assert texts == [SYSTEM, earlier, said, QUESTION]
    else:
        # Пометить нечего: прежний вопрос убран вместе с ответом, текущий остался.
        assert size(request, model.tools[1]) <= limit
        assert texts == [SYSTEM, QUESTION]


@pytest.mark.parametrize(
    ("max_output_tokens", "expected"),
    [
        (SMALL_OUTPUT_LIMIT, {"call-0": "intact", "call-1": "intact"}),
        (BIG_OUTPUT_LIMIT, {"call-0": "mark", "call-1": "intact"}),
    ],
    ids=["small_limit_fits", "big_limit_evicts"],
)
def test_conversation_that_fits_with_a_small_output_limit_is_evicted_with_a_big_one(
    max_output_tokens: int, expected: dict[str, str]
) -> None:
    probe = Probe()
    lines = 40
    calls = [fetching("call-0", "альфа", lines), fetching("call-1", "бета", lines)]
    originals = {"call-0": big_text("альфа", lines), "call-1": big_text("бета", lines)}
    model = FakeModel(calling(calls[0]), calling(calls[1]), answer("Готово."))
    agent = make_agent(
        model, probe, context_window=SMALL_WINDOW, max_output_tokens=max_output_tokens
    )
    small = budget(SMALL_WINDOW, SMALL_OUTPUT_LIMIT)
    big = budget(SMALL_WINDOW, BIG_OUTPUT_LIMIT)
    # Оба результата целыми помещаются при малом потолке ответа и не помещаются при большом;
    # с пометкой на месте старшего запрос помещается и при большом.
    assert planned(QUESTION, *calls, *originals.values()) <= small - SLACK
    assert planned(QUESTION, *calls, *originals.values()) > big
    assert planned(QUESTION, *calls, originals["call-1"]) + MARK_ROOM <= big

    result = agent.ask(QUESTION)

    assert result == "Готово."
    assert len(probe.runs) == 2
    states = [
        assert_request_fits(
            model,
            number,
            question=QUESTION,
            originals=originals,
            max_output_tokens=max_output_tokens,
        )
        for number in range(3)
    ]
    assert states == [{}, {"call-0": "intact"}, expected]


# --- число прошлых вопросов (тикет #25) --------------------------------------------------------


def transcript(request: list[dict[str, Any]]) -> list[tuple[str, str]]:
    """Сообщения запроса по порядку: роль и содержимое."""
    return [(message["role"], content(message)) for message in request]


@pytest.mark.parametrize("memory", [1, 2, 3])
def test_memory_questions_keeps_the_last_questions_with_their_calls_results_and_answers(
    memory: int,
) -> None:
    probe = Probe()
    turns = 5
    questions = [f"Вопрос номер {number}?" for number in range(turns)]
    replies: list[Reply] = []
    for number in range(turns):
        replies.append(calling(call(f"call-{number}", "echo", text=f"слово {number}")))
        replies.append(answer(f"Ответ номер {number}."))
    model = FakeModel(*replies)
    # Окно по умолчанию: место не ограничивает.
    agent = make_agent(model, probe, memory_questions=memory)

    for question in questions:
        agent.ask(question)

    assert len(model.requests) == 2 * turns
    assert len(probe.runs) == turns
    for number in range(turns):
        remembered = range(max(0, number - memory), number)
        past: list[tuple[str, str]] = []
        for earlier in remembered:
            past += [
                ("user", questions[earlier]),
                ("assistant", ""),
                ("tool", f"эхо: слово {earlier}"),
                ("assistant", f"Ответ номер {earlier}."),
            ]
        # Запрос на новый вопрос: системное сообщение, последние прошлые вопросы целиком —
        # с вызовами, результатами и ответами — и сам вопрос, в исходном порядке.
        asked = model.requests[2 * number]
        assert transcript(asked) == [("system", SYSTEM), *past, ("user", questions[number])]
        assert [requested["id"] for requested in requested_calls(asked)] == [
            f"call-{earlier}" for earlier in remembered
        ]
        assert_paired(asked)
        # Запрос после вызова tool: то же и все сообщения текущего вопроса.
        after = model.requests[2 * number + 1]
        assert transcript(after) == [
            ("system", SYSTEM),
            *past,
            ("user", questions[number]),
            ("assistant", ""),
            ("tool", f"эхо: слово {number}"),
        ]
        assert_paired(after)


def test_memory_questions_of_zero_leaves_only_the_messages_of_the_current_question() -> None:
    probe = Probe()
    questions = [QUESTION, SECOND_QUESTION, "А кто из них старше?"]
    model = FakeModel(
        calling(call("call-0", "echo", text="первый")),
        calling(call("call-1", "shout", text="второй"), call("call-2", "echo", text="третий")),
        answer("Иванов Пётр."),
        answer("Никто."),
        calling(call("call-3", "echo", text="четвёртый")),
        answer("Иванов."),
    )
    agent = make_agent(model, probe, memory_questions=0)

    answers = [agent.ask(question) for question in questions]

    assert answers == ["Иванов Пётр.", "Никто.", "Иванов."]
    assert len(probe.runs) == 4
    # Запрос на новый вопрос — системное сообщение и этот вопрос; запросы внутри вопроса
    # содержат все его сообщения.
    assert [roles(request) for request in model.requests] == [
        ["system", "user"],
        ["system", "user", "assistant", "tool"],
        ["system", "user", "assistant", "tool", "assistant", "tool", "tool"],
        ["system", "user"],
        ["system", "user"],
        ["system", "user", "assistant", "tool"],
    ]
    asked = [contents(request, "user") for request in model.requests]
    assert asked == [[questions[0]]] * 3 + [[questions[1]]] + [[questions[2]]] * 2
    assert all(request[0]["content"] == SYSTEM for request in model.requests)
    assert results_by_id(model.requests[2]) == {
        "call-0": "эхо: первый",
        "call-1": "ЭХО: ВТОРОЙ!",
        "call-2": "эхо: третий",
    }
    assert results_by_id(model.requests[5]) == {"call-3": "эхо: четвёртый"}
    for request in model.requests:
        assert_paired(request)


@pytest.mark.parametrize("given", [False, True], ids=["not_given", "none"])
def test_without_memory_questions_the_conversation_grows_while_it_fits(given: bool) -> None:
    turns = 40
    questions = [f"Вопрос номер {number}?" for number in range(turns)]
    answers = [f"Ответ номер {number}." for number in range(turns)]
    model = FakeModel(*(answer(text) for text in answers))
    options = {"memory_questions": None} if given else {}
    agent = make_agent(model, Probe(), **options)

    for question in questions:
        agent.ask(question)

    for number, request in enumerate(model.requests):
        assert contents(request, "user") == questions[: number + 1]
        assert contents(request, "assistant") == answers[:number]


def test_memory_questions_and_a_small_window_limit_the_request_together() -> None:
    memory = 5
    turns = 12
    questions = [f"Вопрос номер {number}?" for number in range(turns)]
    # Восемь коротких ответов, затем длинные: сначала Переписку ограничивает число вопросов,
    # потом — место под запрос.
    answers = [f"Ответ номер {number}." for number in range(8)]
    answers += [big_text(f"ответ{number}", 38) for number in range(8, turns)]
    model = FakeModel(*(answer(text) for text in answers))
    agent = make_agent(model, Probe(), context_window=SMALL_WINDOW, memory_questions=memory)
    limit = budget(SMALL_WINDOW)
    # Восьмой вопрос: все семь прошлых поместились бы с запасом — ограничивает только число.
    assert planned(*questions[:8], *answers[:7]) <= limit - SLACK
    # Последний вопрос: пять прошлых уже не помещаются.
    assert planned(*questions[6:], *answers[6:11]) > limit
    kept = memory
    while planned(*questions[11 - kept :], *answers[11 - kept : 11]) > limit:
        kept -= 1
    assert 0 < kept < memory

    for question in questions:
        agent.ask(question)

    assert len(model.requests) == turns
    remembered: list[int] = []
    for number, request in enumerate(model.requests):
        asked = contents(request, "user")
        assert asked[-1] == questions[number]
        past = len(asked) - 1
        remembered.append(past)
        # Оба ограничения выполнены: запрос помещается, прошлых вопросов не больше пяти.
        assert size(request, model.tools[number]) <= limit
        assert past <= memory
        # Остались последние прошлые вопросы, подряд и вместе со своими ответами.
        assert asked[:-1] == questions[number - past : number]
        assert contents(request, "assistant") == answers[number - past : number]
        assert request[0] == {"role": "system", "content": SYSTEM}
    # Пока помещается всё, прошлых вопросов ровно столько, сколько разрешено помнить.
    assert remembered[:11] == [0, 1, 2, 3, 4, 5, 5, 5, 5, 5, 5]
    # Когда пять не помещаются, место убирает ещё и самые старые из них.
    assert remembered[11] == kept


@pytest.mark.parametrize("kind", list(FAILURES))
def test_question_kept_after_a_failure_is_one_of_the_earlier_questions(kind: str) -> None:
    probe = Probe()
    model = FakeModel(
        answer("Иванов Пётр."),
        calling(call("call-1", "echo", text="привет")),
        failing_reply("at_the_call_of_stream", kind),
        answer("Никто."),
        answer("Иванов."),
    )
    agent = make_agent(model, probe, memory_questions=1)
    failed_question = "Вопрос, на котором модель откажет"
    last_question = "А кто из них старше?"

    agent.ask(QUESTION)
    with pytest.raises(FAILURES[kind]):
        agent.ask(failed_question)
    agent.ask(SECOND_QUESTION)
    agent.ask(last_question)

    assert probe.runs == [("echo", {"text": "привет"})]
    # Единственный прошлый вопрос — тот, после которого был сбой: он остался в Переписке
    # с вызовом и результатом, а вопрос до него убран.
    request = model.requests[3]
    assert roles(request) == ["system", "user", "assistant", "tool", "assistant", "user"]
    assert contents(request, "user") == [failed_question, SECOND_QUESTION]
    assert results_by_id(request) == {"call-1": "эхо: привет"}
    assert_no_answer_note(request[-2])
    assert_paired(request)
    assert all(QUESTION not in content(message) for message in request)
    assert all("Иванов Пётр." not in content(message) for message in request)
    # На следующем вопросе он убран, как любой другой.
    assert transcript(model.requests[4]) == [
        ("system", SYSTEM),
        ("user", SECOND_QUESTION),
        ("assistant", "Никто."),
        ("user", last_question),
    ]


@pytest.mark.parametrize("kind", list(FAILURES))
def test_question_kept_after_a_failure_takes_one_place_of_two(kind: str) -> None:
    model = FakeModel(
        answer("Иванов Пётр."),
        calling(call("call-1", "echo", text="привет")),
        failing_reply("at_the_call_of_stream", kind),
        answer("Никто."),
        answer("Иванов."),
    )
    agent = make_agent(model, Probe(), memory_questions=2)
    failed_question = "Вопрос, на котором модель откажет"
    last_question = "А кто из них старше?"

    agent.ask(QUESTION)
    with pytest.raises(FAILURES[kind]):
        agent.ask(failed_question)
    agent.ask(SECOND_QUESTION)
    agent.ask(last_question)

    # Сначала прошлых вопросов два: отвеченный и тот, после которого был сбой.
    assert contents(model.requests[3], "user") == [QUESTION, failed_question, SECOND_QUESTION]
    # Затем два последних — вопрос со сбоем и вопрос после него; самый первый убран.
    request = model.requests[4]
    assert contents(request, "user") == [failed_question, SECOND_QUESTION, last_question]
    assert roles(request) == [
        "system",
        "user",
        "assistant",
        "tool",
        "assistant",
        "user",
        "assistant",
        "user",
    ]
    assert results_by_id(request) == {"call-1": "эхо: привет"}
    assert_paired(request)


@pytest.mark.parametrize("kind", list(FAILURES))
def test_question_removed_after_a_failure_takes_no_place_among_the_earlier_ones(
    kind: str,
) -> None:
    """Вопрос без выполненных вызовов после сбоя в Переписке не остаётся — и не считается."""
    model = FakeModel(
        answer("Иванов Пётр."),
        failing_reply("at_the_call_of_stream", kind),
        answer("Никто."),
    )
    agent = make_agent(model, Probe(), memory_questions=1)

    agent.ask(QUESTION)
    with pytest.raises(FAILURES[kind]):
        agent.ask("Вопрос, на котором модель откажет")
    agent.ask(SECOND_QUESTION)

    assert transcript(model.requests[2]) == [
        ("system", SYSTEM),
        ("user", QUESTION),
        ("assistant", "Иванов Пётр."),
        ("user", SECOND_QUESTION),
    ]


# --- без функций обратной связи ----------------------------------------------------------------


def silent_scenario(case: str) -> tuple[FakeModel, str | None]:
    """Сценарий и ожидаемый ответ `ask`; `None` — текст ответа тикетом не задан."""
    if case == "text":
        return FakeModel(answer("Никто.")), "Никто."
    if case == "call_and_tool_error":
        return (
            FakeModel(
                calling(call("call-1", "echo", text="привет"), text="Сейчас."),
                calling(call("call-2", "lookup", key="нет")),
                calling(ToolCall("call-3", "no_such_tool", "не JSON")),
                answer("Готово."),
            ),
            "Готово.",
        )
    if case == "cut_off_text":
        return FakeModel(answer("Юристом работает Ива", reason="length")), "Юристом работает Ива"
    if case == "loop":
        return (
            FakeModel(script=lambda number: calling(call(f"call-{number}", "echo", text="то же"))),
            None,
        )
    assert case == "step_limit"
    return (
        FakeModel(
            script=lambda number: calling(call(f"call-{number}", "echo", text=f"шаг {number}"))
        ),
        None,
    )


@pytest.mark.parametrize(
    ("case", "requests"),
    [("text", 1), ("call_and_tool_error", 4), ("cut_off_text", 1), ("loop", 5), ("step_limit", 20)],
)
def test_agent_works_without_callbacks(case: str, requests: int) -> None:
    model, expected = silent_scenario(case)
    agent = Agent(model, make_toolbox(Probe()), system=SYSTEM)

    result = agent.ask(QUESTION)

    assert isinstance(result, str)
    if expected is not None:
        assert result == expected
    assert len(model.requests) == requests


# --- системные инструкции ----------------------------------------------------------------------

# Даты, которых нет в примере файла Контакта внутри `BASE_INSTRUCTIONS`.
DAYS = [(date(2027, 2, 3), "2027-02-03"), (date(1999, 11, 30), "1999-11-30")]


@pytest.mark.parametrize(("today", "written"), DAYS, ids=[written for _, written in DAYS])
def test_system_instructions_have_base_instructions_and_the_date(today: date, written: str) -> None:
    assert written not in BASE_INSTRUCTIONS

    text = system_instructions(today)

    assert BASE_INSTRUCTIONS in text
    assert written in text
    for _, other in DAYS:
        if other != written:
            assert other not in text


@pytest.mark.parametrize(("today", "written"), DAYS, ids=[written for _, written in DAYS])
def test_system_instructions_are_russian_and_short(today: date, written: str) -> None:
    text = system_instructions(today)

    assert len(text) <= 4000
    assert CYRILLIC.search(text) is not None
    # То, что добавлено к `BASE_INSTRUCTIONS`, тоже написано по-русски.
    added = text.replace(BASE_INSTRUCTIONS, "")
    assert len(CYRILLIC.findall(added)) > len(LATIN.findall(added))
