"""Приёмочные тесты цикла агента (`local_agents.agent`) — тикет #13.

Цикл проверяется на подставной модели, без сети и без терминала: что получила модель в каждом
запросе, какие tools вызваны и в каком порядке, что пришло в `on_text`, `on_tool`, `on_notice`
и что вернул `ask`. Реестр собран из простых tools теста. Тексты для владельца и для модели
проверяются по фактам (кириллица, непустота, отличие от другого текста), а не по формулировкам.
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

# Маленькое окно для тестов вытеснения и то, сколько символов переписки в него помещается.
SMALL_WINDOW = 1024
DEFAULT_MAX_STEPS = 20

# Ответ модели в сценарии: события по порядку; исключение на месте события бросается, когда до
# него дошла очередь, а исключение вместо списка — сразу при вызове `stream`.
Reply = list[Any] | Exception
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
        if isinstance(reply, Exception):
            raise reply
        return _play(reply)


def _play(reply: list[Any]) -> Iterator[Any]:
    for event in reply:
        if isinstance(event, Exception):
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


def make_toolbox(probe: Probe) -> Toolbox:
    """Реестр теста: два tool с результатом, tool с большой выдачей и два неисправных."""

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
        ]
    )


def result_of(name: str, arguments: str) -> str:
    """Текст, которым `Toolbox` отвечает на такой вызов, — из отдельного такого же реестра."""
    return make_toolbox(Probe()).call(name, arguments).text


def make_agent(model: FakeModel, probe: Probe, **options: Any) -> Agent:
    return Agent(
        model,
        make_toolbox(probe),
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


def budget(window: int) -> int:
    """Сколько символов содержимого сообщений помещается в окно — формула из тикета."""
    return (window - window // 8) * 3


def size(messages: list[dict[str, Any]]) -> int:
    return sum(len(content(message)) for message in messages)


def assert_mark(text: str, original: str) -> None:
    """Пометка на месте вытесненного результата: не пуста, короче его и без его текста."""
    assert text.strip() != ""
    assert len(text) < len(original)
    for line in original.split("\n"):
        assert line not in text


def assert_fits(
    messages: list[dict[str, Any]], *, question: str, originals: dict[str, str], window: int
) -> dict[str, str]:
    """Проверяет запрос при маленьком окне по пунктам тикета.

    `originals` — исходные результаты всех вызовов: id -> текст. Возвращает, что стало с каждым
    результатом в запросе: `"intact"` или `"mark"`.
    """
    assert messages[0]["role"] == "system"
    assert messages[0]["content"] == SYSTEM
    # После системного сообщения переписка начинается с вопроса, а не с обрывка ответа.
    assert messages[1]["role"] == "user"
    assert contents(messages, "user")[-1] == question
    assert_paired(messages)
    assert size(messages) <= budget(window)

    with_calls = [message for message in messages if message.get("tool_calls")]
    last_ids = [requested["id"] for requested in with_calls[-1]["tool_calls"]] if with_calls else []
    state: dict[str, str] = {}
    for call_id, text in results_by_id(messages).items():
        if text == originals[call_id]:
            state[call_id] = "intact"
        else:
            assert call_id not in last_ids, "результат последнего ответа с вызовами тронут"
            assert_mark(text, originals[call_id])
            state[call_id] = "mark"
    return state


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


def failing_reply(moment: str) -> Reply:
    """Ответ, на котором модель отказывает: при вызове `stream` или посреди потока."""
    failure = ModelError("Модель не ответила: соединение разорвано.")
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


def test_model_error_after_a_tool_step_removes_the_whole_failed_question() -> None:
    probe = Probe()
    model = FakeModel(
        calling(call("call-1", "echo", text="привет")),
        failing_reply("at_the_call_of_stream"),
        answer("Никто."),
    )
    agent = make_agent(model, probe)

    with pytest.raises(ModelError):
        agent.ask(QUESTION)
    result = agent.ask(SECOND_QUESTION)

    assert result == "Никто."
    assert probe.runs == [("echo", {"text": "привет"})]
    request = model.requests[2]
    assert roles(request) == ["system", "user"]
    assert request[1]["content"] == SECOND_QUESTION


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


# --- вытеснение --------------------------------------------------------------------------------

# Строк в результате `fetch`: два таких результата в маленькое окно не помещаются.
BIG = 38
# Вдвое меньше: два помещаются, но вместе с большим — уже нет.
HALF = 20


def test_two_big_results_do_not_fit_the_small_window() -> None:
    """Предпосылка тестов вытеснения: размеры подобраны под формулу из тикета."""
    limit = budget(SMALL_WINDOW)
    overhead = len(SYSTEM) + len(QUESTION)

    assert limit == 2688
    assert overhead + len(big_text("альфа", BIG)) < limit
    assert 2 * len(big_text("альфа", BIG)) > limit
    assert overhead + 2 * len(big_text("альфа", HALF)) < limit
    assert len(big_text("альфа", BIG)) + 2 * len(big_text("альфа", HALF)) > limit


def test_old_results_are_replaced_with_marks_when_the_window_is_small() -> None:
    probe = Probe()
    tags = ["альфа", "бета", "гамма"]
    originals = {f"call-{number}": big_text(tag, BIG) for number, tag in enumerate(tags)}
    model = FakeModel(
        *(
            calling(call(f"call-{number}", "fetch", tag=tag, lines=BIG))
            for number, tag in enumerate(tags)
        ),
        answer("Готово."),
    )
    agent = make_agent(model, probe, context_window=SMALL_WINDOW)

    result = agent.ask(QUESTION)

    assert result == "Готово."
    assert len(probe.runs) == 3
    assert len(model.requests) == 4
    states = [
        assert_fits(request, question=QUESTION, originals=originals, window=SMALL_WINDOW)
        for request in model.requests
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
    originals = {
        "call-0": big_text("альфа", BIG),
        "call-1": big_text("бета", HALF),
        "call-2": big_text("гамма", HALF),
    }
    model = FakeModel(
        calling(call("call-0", "fetch", tag="альфа", lines=BIG)),
        calling(
            call("call-1", "fetch", tag="бета", lines=HALF),
            call("call-2", "fetch", tag="гамма", lines=HALF),
        ),
        answer("Готово."),
        answer("Никто."),
    )
    agent = make_agent(model, probe, context_window=SMALL_WINDOW)

    agent.ask(QUESTION)
    agent.ask(SECOND_QUESTION)

    assert len(model.requests) == 4
    expected = {"call-0": "mark", "call-1": "intact", "call-2": "intact"}
    states = [
        assert_fits(request, question=QUESTION, originals=originals, window=SMALL_WINDOW)
        for request in model.requests[:3]
    ]
    assert states == [{}, {"call-0": "intact"}, expected]
    # И на следующем вопросе последний ответ с вызовами — тот же: его результаты целы.
    state = assert_fits(
        model.requests[3], question=SECOND_QUESTION, originals=originals, window=SMALL_WINDOW
    )
    assert state == expected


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
    length = 22 * 40 - 1
    if excess is not None:
        # Переписка шире окна на несколько символов: убрать один только вопрос было бы «достаточно».
        length = (limit + excess - len(SYSTEM) - sum(map(len, questions))) // 3 + 1
    answers = [big_text(f"ответ{number}", 22)[:length] for number in range(3)]
    assert all(len(text) == length for text in answers)
    model = FakeModel(*(answer(text) for text in answers), answer("Конец."))
    agent = make_agent(model, Probe(), context_window=SMALL_WINDOW)
    # Три вопроса с двумя ответами помещаются, четыре с тремя — нет; последняя пара помещается.
    kept = len(SYSTEM) + sum(map(len, questions[:3])) + sum(map(len, answers[:2]))
    assert kept < limit - 500
    over = kept + len(answers[2]) + len(questions[3]) - limit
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
    assert_fits(request, question=questions[3], originals={}, window=SMALL_WINDOW)
    texts = [content(message) for message in request]
    # Самый старый вопрос убран целиком: ни его самого, ни ответа на него.
    assert questions[0] not in texts
    assert all(answers[0].split("\n")[0] not in text for text in texts)
    # Последний из прежних вопросов помещается и остаётся со своим ответом.
    assert texts[-3:] == [questions[2], answers[2], questions[3]]


def test_oldest_questions_are_removed_with_their_calls_when_marks_are_not_enough() -> None:
    probe = Probe()
    turns = 5
    questions = [f"Вопрос номер {number}?" for number in range(turns + 1)]
    answers = [big_text(f"ответ{number}", 9) for number in range(turns)]
    tags = ["альфа", "бета", "гамма", "дельта", "эпсилон"]
    lines = 25
    originals = {f"call-{number}": big_text(tag, lines) for number, tag in enumerate(tags)}
    replies: list[Reply] = []
    for number, tag in enumerate(tags):
        replies.append(calling(call(f"call-{number}", "fetch", tag=tag, lines=lines)))
        replies.append(answer(answers[number]))
    model = FakeModel(*replies, answer("Конец."))
    agent = make_agent(model, probe, context_window=SMALL_WINDOW)
    limit = budget(SMALL_WINDOW)
    result = len(originals["call-0"])
    assert all(len(text) == result for text in originals.values())
    # Третий вопрос: с двумя целыми результатами переписка не помещается, с одним — с запасом.
    third = len(SYSTEM) + sum(map(len, questions[:3])) + sum(map(len, answers[:2])) + 2 * result
    assert limit < third < limit + result - 700
    # Шестой вопрос: даже без единого символа старых результатов переписка не помещается —
    # результат последнего ответа с вызовами трогать нельзя.
    untouchable = len(SYSTEM) + sum(map(len, questions)) + sum(map(len, answers))
    assert untouchable + result > limit
    # А один пятый вопрос с вызовом и ответом помещается с запасом.
    fifth = len(SYSTEM) + len(questions[4]) + result + len(answers[4]) + len(questions[5])
    assert fifth < limit - 700

    for question in questions:
        agent.ask(question)

    assert len(model.requests) == 2 * turns + 1
    assert len(probe.runs) == turns
    states = [
        assert_fits(
            request, question=questions[number // 2], originals=originals, window=SMALL_WINDOW
        )
        for number, request in enumerate(model.requests)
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
