"""Приёмочные тесты OpenAI-совместимой модели (`local_agents.openai_model`) — тикет #13.

Сети нет, пакет `openai` тестам не нужен: клиент подставной — объект, у которого
`chat.completions.create(**kwargs)` записывает аргументы и возвращает последовательность кусков
потока. Проверяется, что ушло в `create` и какие события `TextDelta` / `ToolCall` / `Finish`
отдал `OpenAIModel.stream`. Текст `ModelError` проверяется по фактам (кириллица, адрес endpoint).

Рассуждения модели и потолок ответа в запросе — из тикета #25: `reasoning = "off"` отправляет
`reasoning_effort="none"`, `"on"` не добавляет в запрос ничего, `max_tokens` — потолок ответа
из настроек.
"""

from __future__ import annotations

import re
from collections.abc import Iterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from local_agents.agent import Finish, ModelError, TextDelta, ToolCall
from local_agents.openai_model import OpenAIModel
from local_agents.settings import Settings, load_settings

CYRILLIC = re.compile("[а-яё]", re.IGNORECASE)

# Порт, на котором никто не слушает: обращение к сети кончилось бы ошибкой, а не ожиданием.
ENDPOINT = "http://127.0.0.1:9/v1"
MODEL_NAME = "test-model"

MESSAGES: list[dict[str, Any]] = [
    {"role": "system", "content": "Ты помощник владельца Базы."},
    {"role": "user", "content": "Кто из знакомых работает юристом?"},
]
TOOLS: list[dict[str, Any]] = [
    {
        "type": "function",
        "function": {
            "name": "grep",
            "description": "Search file contents.",
            "parameters": {
                "type": "object",
                "properties": {"pattern": {"type": "string"}},
                "required": ["pattern"],
            },
        },
    }
]

SECRET = "тайное рассуждение"


# --- подставной клиент -------------------------------------------------------------------------


class ClientFailure(Exception):
    """Исключение подставного клиента — на месте ошибок пакета `openai`."""


class FakeClient:
    """Клиент с `chat.completions.create(**kwargs)`: записывает аргументы и отдаёт куски.

    Ответ на запрос — список кусков; исключение на месте куска бросается посреди потока,
    исключение вместо списка — прямо из `create`. Последний ответ повторяется.
    """

    def __init__(self, *responses: list[Any] | Exception) -> None:
        self._responses = responses
        self.requests: list[dict[str, Any]] = []
        self.chat = SimpleNamespace(completions=SimpleNamespace(create=self._create))

    def _create(self, **kwargs: Any) -> Any:
        response = self._responses[min(len(self.requests), len(self._responses) - 1)]
        self.requests.append(kwargs)
        if isinstance(response, Exception):
            raise response
        if any(isinstance(piece, Exception) for piece in response):
            return _flow(response)
        return list(response)


def _flow(response: list[Any]) -> Iterator[Any]:
    for piece in response:
        if isinstance(piece, Exception):
            raise piece
        yield piece


def chunk(
    content: str | None = None,
    *,
    reasoning: str | None = None,
    tool_calls: list[Any] | None = None,
    finish: str | None = None,
) -> Any:
    """Кусок потока: `choices[0].delta` и `choices[0].finish_reason`."""
    delta = SimpleNamespace(content=content, reasoning_content=reasoning, tool_calls=tool_calls)
    return SimpleNamespace(choices=[SimpleNamespace(index=0, delta=delta, finish_reason=finish)])


def part(
    index: int,
    *,
    call_id: str | None = None,
    name: str | None = None,
    arguments: str | None = None,
) -> Any:
    """Часть вызова tool внутри `delta.tool_calls`."""
    return SimpleNamespace(
        index=index,
        id=call_id,
        type="function" if name else None,
        function=SimpleNamespace(name=name, arguments=arguments),
    )


def statistics() -> Any:
    """Кусок без `choices`: так приходит статистика расхода токенов."""
    usage = SimpleNamespace(prompt_tokens=120, completion_tokens=30, total_tokens=150)
    return SimpleNamespace(choices=[], usage=usage)


def grep_call(index: int = 0, call_id: str | None = "call_a") -> list[Any]:
    """Куски одного вызова `grep`: имя и id в первом куске, аргументы — двумя частями."""
    return [
        chunk(tool_calls=[part(index, call_id=call_id, name="grep", arguments="")]),
        chunk(tool_calls=[part(index, arguments='{"pattern": ')]),
        chunk(tool_calls=[part(index, arguments='"юрист"}')]),
    ]


GREP_ARGUMENTS = '{"pattern": "юрист"}'
READ_ARGUMENTS = '{"path": "Иванов Пётр.md"}'


# --- помощники ---------------------------------------------------------------------------------


@pytest.fixture
def settings(tmp_path: Path) -> Settings:
    return Settings(
        endpoint=ENDPOINT, model=MODEL_NAME, context_window=8192, base=tmp_path / "base"
    )


def events_of(settings: Settings, *chunks: Any) -> list[Any]:
    """Все события одного ответа модели на заданные куски потока."""
    return list(OpenAIModel(settings, client=FakeClient(list(chunks))).stream(MESSAGES, TOOLS))


def text_of(events: list[Any]) -> str:
    return "".join(event.text for event in events if isinstance(event, TextDelta))


def calls_of(events: list[Any]) -> list[Any]:
    return [event for event in events if isinstance(event, ToolCall)]


def assert_finish_is_last(events: list[Any]) -> None:
    """`Finish` в ответе один и идёт последним."""
    assert isinstance(events[-1], Finish)
    assert [event for event in events if isinstance(event, Finish)] == [events[-1]]


def request_of(settings: Settings, tools: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    """Аргументы, с которыми модель на этих настройках вызвала `chat.completions.create`."""
    client = FakeClient([chunk("Никто."), chunk(finish="stop")])
    list(OpenAIModel(settings, client=client).stream(MESSAGES, TOOLS if tools is None else tools))
    assert len(client.requests) == 1
    return client.requests[0]


# --- запрос ------------------------------------------------------------------------------------


@pytest.mark.parametrize(("window", "max_tokens"), [(8192, 1024), (32768, 4096), (1030, 128)])
def test_request_carries_model_messages_tools_stream_and_max_tokens(
    tmp_path: Path, window: int, max_tokens: int
) -> None:
    settings = Settings(
        endpoint=ENDPOINT, model=MODEL_NAME, context_window=window, base=tmp_path / "base"
    )
    client = FakeClient([chunk("Никто."), chunk(finish="stop")])

    list(OpenAIModel(settings, client=client).stream(MESSAGES, TOOLS))

    assert len(client.requests) == 1
    request = client.requests[0]
    assert request["model"] == MODEL_NAME
    assert request["messages"] == MESSAGES
    assert request["tools"] == TOOLS
    assert request["stream"] is True
    assert request["max_tokens"] == settings.max_output_tokens == max_tokens


# Потолок ответа задан настройкам явно: поля настроек -> ожидаемый `max_tokens`.
GIVEN_OUTPUT_LIMITS: dict[str, tuple[dict[str, Any], int]] = {
    "below_the_eighth_of_the_window": ({"context_window": 8192, "max_output_tokens": 300}, 300),
    "above_the_eighth_of_the_window": ({"context_window": 8192, "max_output_tokens": 3000}, 3000),
    "with_the_default_window": ({"max_output_tokens": 8192}, 8192),
    # Потолок результата tool на потолок ответа не влияет.
    "result_limit_given_instead": ({"context_window": 8192, "max_result_tokens": 100}, 1024),
    "both_limits_given": ({"max_output_tokens": 2000, "max_result_tokens": 100}, 2000),
}


@pytest.mark.parametrize("case", list(GIVEN_OUTPUT_LIMITS))
def test_max_tokens_is_the_output_limit_of_the_settings(tmp_path: Path, case: str) -> None:
    options, max_tokens = GIVEN_OUTPUT_LIMITS[case]
    settings = Settings(endpoint=ENDPOINT, model=MODEL_NAME, base=tmp_path / "base", **options)

    request = request_of(settings)

    assert request["max_tokens"] == settings.max_output_tokens == max_tokens


@pytest.mark.parametrize("tools", [TOOLS, []], ids=["with_tools", "without_tools"])
def test_reasoning_off_sends_reasoning_effort_none(
    tmp_path: Path, tools: list[dict[str, Any]]
) -> None:
    settings = Settings(
        endpoint=ENDPOINT, model=MODEL_NAME, base=tmp_path / "base", reasoning="off"
    )

    request = request_of(settings, tools)

    assert request.get("reasoning_effort") == "none"
    assert "extra_body" not in request


@pytest.mark.parametrize("given", [False, True], ids=["by_default", "on"])
@pytest.mark.parametrize("tools", [TOOLS, []], ids=["with_tools", "without_tools"])
def test_reasoning_on_adds_nothing_to_the_request(
    tmp_path: Path, tools: list[dict[str, Any]], given: bool
) -> None:
    options: dict[str, Any] = {"reasoning": "on"} if given else {}
    on = Settings(endpoint=ENDPOINT, model=MODEL_NAME, base=tmp_path / "base", **options)
    off = Settings(endpoint=ENDPOINT, model=MODEL_NAME, base=tmp_path / "base", reasoning="off")

    request = request_of(on, tools)

    assert "reasoning_effort" not in request
    assert "extra_body" not in request
    # От запроса без рассуждений он отличается одним ключом.
    without = request_of(off, tools)
    assert request == {key: value for key, value in without.items() if key != "reasoning_effort"}
    assert set(without) - set(request) == {"reasoning_effort"}


@pytest.mark.parametrize(
    ("line", "sent"),
    [('reasoning = "off"\n', "none"), ('reasoning = "on"\n', None), ("", None)],
    ids=["off", "on", "key_left_out"],
)
def test_reasoning_and_output_limit_from_the_settings_file_reach_the_request(
    project: Path, line: str, sent: str | None
) -> None:
    text = f'endpoint = "{ENDPOINT}"\nmodel = "{MODEL_NAME}"\nmax_output_tokens = 2000\n{line}'
    (project / "config.toml").write_bytes(text.encode("utf-8"))

    request = request_of(load_settings())

    assert request.get("reasoning_effort") == sent
    assert ("reasoning_effort" in request) is (sent is not None)
    assert "extra_body" not in request
    assert request["max_tokens"] == 2000
    assert request["model"] == MODEL_NAME


def test_empty_list_of_tools_is_not_passed(settings: Settings) -> None:
    client = FakeClient([chunk("Никто."), chunk(finish="stop")])

    events = list(OpenAIModel(settings, client=client).stream(MESSAGES, []))

    assert len(client.requests) == 1
    assert "tools" not in client.requests[0]
    assert client.requests[0]["messages"] == MESSAGES
    assert text_of(events) == "Никто."


def test_each_call_of_stream_is_one_request(settings: Settings) -> None:
    client = FakeClient([chunk("Никто."), chunk(finish="stop")])
    model = OpenAIModel(settings, client=client)
    longer = [
        *MESSAGES,
        {"role": "assistant", "content": "Никто."},
        {"role": "user", "content": "?"},
    ]

    list(model.stream(MESSAGES, TOOLS))
    list(model.stream(longer, TOOLS))

    assert [request["messages"] for request in client.requests] == [MESSAGES, longer]


# --- текст -------------------------------------------------------------------------------------


def test_content_chunks_become_text_deltas_in_order_and_finish_is_last(settings: Settings) -> None:
    events = events_of(
        settings, chunk("Юристом "), chunk("работает "), chunk("Иванов."), chunk(finish="stop")
    )

    assert events == [
        TextDelta("Юристом "),
        TextDelta("работает "),
        TextDelta("Иванов."),
        Finish("stop"),
    ]


def test_chunks_without_text_add_nothing_to_the_text(settings: Settings) -> None:
    # Первый кусок настоящего потока несёт только роль: `content` пуст или отсутствует.
    events = events_of(
        settings, chunk(""), chunk(None), chunk("Никто."), chunk(None), chunk(finish="stop")
    )

    assert text_of(events) == "Никто."
    assert calls_of(events) == []
    assert_finish_is_last(events)


@pytest.mark.parametrize(
    "chunks",
    [
        ["2 < 3, а 5 > 4"],
        ["цена <", " 100 рублей"],
        ["тег <thin", "g> — не рассуждение"],
        ["в конце знак <"],
        ["в конце начало метки <thi"],
    ],
    ids=["inside_one_chunk", "split_after_bracket", "looks_like_a_tag", "at_the_end", "half_a_tag"],
)
def test_angle_brackets_that_are_not_think_tags_stay_in_the_text(
    settings: Settings, chunks: list[str]
) -> None:
    events = events_of(settings, *(chunk(text) for text in chunks), chunk(finish="stop"))

    assert text_of(events) == "".join(chunks)
    assert_finish_is_last(events)


# --- рассуждения -------------------------------------------------------------------------------


def test_reasoning_content_does_not_reach_the_events(settings: Settings) -> None:
    events = events_of(
        settings,
        chunk(reasoning="тайное "),
        chunk(reasoning="рассуждение"),
        chunk("Никто.", reasoning=SECRET),
        chunk(finish="stop"),
    )

    assert text_of(events) == "Никто."
    assert "тайное" not in repr(events)
    assert "рассуждение" not in repr(events)
    assert_finish_is_last(events)


THINK_CHUNKS: dict[str, tuple[list[str], str]] = {
    "one_chunk": ([f"До<think>{SECRET}</think>После"], "ДоПосле"),
    "tags_torn_apart": (["До<th", "ink>тайное ", "рассуждение</th", "ink>После"], "ДоПосле"),
    "each_part_in_its_chunk": (["До", "<think>", SECRET, "</think>", "После"], "ДоПосле"),
    "by_one_character": (list(f"До<think>{SECRET}</think>После"), "ДоПосле"),
    "answer_starts_with_think": ([f"<think>{SECRET}</think>", "Ответ"], "Ответ"),
    "answer_ends_with_think": (["Ответ", f"<think>{SECRET}</th", "ink>"], "Ответ"),
    "two_blocks": ([f"А<think>{SECRET}</think>Б<think>ещё ", "тайное</think>В"], "АБВ"),
}


@pytest.mark.parametrize("case", list(THINK_CHUNKS))
def test_text_inside_think_tags_does_not_reach_the_events(settings: Settings, case: str) -> None:
    chunks, expected = THINK_CHUNKS[case]

    events = events_of(settings, *(chunk(text) for text in chunks), chunk(finish="stop"))

    assert text_of(events) == expected
    assert "тайное" not in repr(events)
    assert "think" not in repr(events)
    assert events[-1] == Finish("stop")
    assert_finish_is_last(events)


# --- вызовы tools ------------------------------------------------------------------------------


def test_tool_call_that_comes_in_pieces_becomes_one_tool_call(settings: Settings) -> None:
    events = events_of(settings, *grep_call(), chunk(finish="tool_calls"))

    assert calls_of(events) == [ToolCall("call_a", "grep", GREP_ARGUMENTS)]
    assert text_of(events) == ""
    assert events[-1] == Finish("tool_calls")
    assert_finish_is_last(events)


def two_calls(order: str) -> list[Any]:
    """Куски двух вызовов с индексами 0 и 1 в разном порядке прихода."""
    grep_start = chunk(tool_calls=[part(0, call_id="call_a", name="grep", arguments="")])
    grep_rest = [
        chunk(tool_calls=[part(0, arguments='{"pattern": ')]),
        chunk(tool_calls=[part(0, arguments='"юрист"}')]),
    ]
    read_start = chunk(tool_calls=[part(1, call_id="call_b", name="read", arguments=None)])
    read_rest = [
        chunk(tool_calls=[part(1, arguments='{"path": "Иванов ')]),
        chunk(tool_calls=[part(1, arguments='Пётр.md"}')]),
    ]
    orders: dict[str, list[Any]] = {
        "one_after_another": [grep_start, *grep_rest, read_start, *read_rest],
        "pieces_interleaved": [
            grep_start,
            read_start,
            grep_rest[0],
            read_rest[0],
            read_rest[1],
            grep_rest[1],
        ],
        "both_in_one_chunk": [
            chunk(
                tool_calls=[
                    part(0, call_id="call_a", name="grep", arguments=GREP_ARGUMENTS),
                    part(1, call_id="call_b", name="read", arguments=READ_ARGUMENTS),
                ]
            )
        ],
        "index_one_comes_first": [read_start, *read_rest, grep_start, *grep_rest],
    }
    return orders[order]


@pytest.mark.parametrize(
    "order",
    ["one_after_another", "pieces_interleaved", "both_in_one_chunk", "index_one_comes_first"],
)
def test_two_calls_become_two_tool_calls_in_the_order_of_indexes(
    settings: Settings, order: str
) -> None:
    events = events_of(settings, *two_calls(order), chunk(finish="tool_calls"))

    assert calls_of(events) == [
        ToolCall("call_a", "grep", GREP_ARGUMENTS),
        ToolCall("call_b", "read", READ_ARGUMENTS),
    ]
    assert events[-1] == Finish("tool_calls")
    assert_finish_is_last(events)


def test_text_next_to_a_call_is_kept(settings: Settings) -> None:
    events = events_of(settings, chunk("Сейчас поищу."), *grep_call(), chunk(finish="tool_calls"))

    assert text_of(events) == "Сейчас поищу."
    assert calls_of(events) == [ToolCall("call_a", "grep", GREP_ARGUMENTS)]
    assert events[-1] == Finish("tool_calls")


@pytest.mark.parametrize("missing", [None, ""], ids=["none", "empty_string"])
def test_calls_without_id_get_different_ids(settings: Settings, missing: str | None) -> None:
    events = events_of(
        settings,
        *grep_call(0, call_id=missing),
        *grep_call(1, call_id=missing),
        chunk(finish="tool_calls"),
    )

    calls = calls_of(events)
    assert [(found.name, found.arguments) for found in calls] == [("grep", GREP_ARGUMENTS)] * 2
    ids = [found.id for found in calls]
    assert all(isinstance(call_id, str) and call_id.strip() != "" for call_id in ids)
    assert len(set(ids)) == 2


def test_ids_made_for_calls_differ_between_answers(settings: Settings) -> None:
    client = FakeClient([*grep_call(0, call_id=None), chunk(finish="tool_calls")])
    model = OpenAIModel(settings, client=client)

    first = calls_of(list(model.stream(MESSAGES, TOOLS)))
    second = calls_of(list(model.stream(MESSAGES, TOOLS)))

    assert len(first) == len(second) == 1
    assert first[0].id.strip() != ""
    assert second[0].id.strip() != ""
    assert first[0].id != second[0].id


def test_id_sent_by_the_model_is_kept_next_to_a_made_one(settings: Settings) -> None:
    events = events_of(
        settings,
        *grep_call(0, call_id="call_a"),
        *grep_call(1, call_id=None),
        chunk(finish="tool_calls"),
    )

    ids = [found.id for found in calls_of(events)]
    assert ids[0] == "call_a"
    assert ids[1].strip() != ""
    assert ids[1] != "call_a"


# --- причина окончания -------------------------------------------------------------------------


def finished(case: str) -> list[Any]:
    """Куски ответа для таблицы причин окончания."""
    flows: dict[str, list[Any]] = {
        "stop": [chunk("Никто."), chunk(finish="stop")],
        "stop_in_the_chunk_with_text": [chunk("Никто.", finish="stop")],
        "tool_calls": [*grep_call(), chunk(finish="tool_calls")],
        "length": [chunk("Юристом работает Ива"), chunk(finish="length")],
        "length_with_calls": [*grep_call()[:2], chunk(finish="length")],
        "calls_but_stop": [*grep_call(), chunk(finish="stop")],
        "calls_but_no_reason": [*grep_call()],
    }
    return flows[case]


@pytest.mark.parametrize(
    ("case", "reason", "calls"),
    [
        ("stop", "stop", 0),
        ("stop_in_the_chunk_with_text", "stop", 0),
        ("tool_calls", "tool_calls", 1),
        ("length", "length", 0),
        # Отдаёт ли модель оборванный вызов событием, тикет не говорит: число не проверяется.
        ("length_with_calls", "length", None),
        ("calls_but_stop", "tool_calls", 1),
        ("calls_but_no_reason", "tool_calls", 1),
    ],
)
def test_finish_reason(settings: Settings, case: str, reason: str, calls: int | None) -> None:
    events = events_of(settings, *finished(case))

    assert events[-1] == Finish(reason)
    assert_finish_is_last(events)
    if calls is not None:
        assert len(calls_of(events)) == calls


def test_answer_without_a_reason_still_ends_with_finish(settings: Settings) -> None:
    events = events_of(settings, chunk("Никто."))

    assert text_of(events) == "Никто."
    assert_finish_is_last(events)


# --- куски без choices -------------------------------------------------------------------------


@pytest.mark.parametrize("place", ["first", "middle", "last"])
def test_chunk_without_choices_is_skipped(settings: Settings, place: str) -> None:
    flow = [chunk("Юристом "), chunk("работает Иванов."), chunk(finish="stop")]
    flow.insert({"first": 0, "middle": 1, "last": 3}[place], statistics())

    events = events_of(settings, *flow)

    assert events == [TextDelta("Юристом "), TextDelta("работает Иванов."), Finish("stop")]


def test_chunk_without_choices_after_calls_is_skipped(settings: Settings) -> None:
    events = events_of(settings, *grep_call(), chunk(finish="tool_calls"), statistics())

    assert calls_of(events) == [ToolCall("call_a", "grep", GREP_ARGUMENTS)]
    assert events[-1] == Finish("tool_calls")
    assert_finish_is_last(events)


# --- сбой клиента ------------------------------------------------------------------------------


def failing(moment: str) -> list[Any] | Exception:
    """Ответ клиента, который кончается его исключением."""
    failure = ClientFailure("Connection refused")
    responses: dict[str, list[Any] | Exception] = {
        "at_the_request": failure,
        "before_the_first_chunk": [failure],
        "in_the_middle_of_the_stream": [chunk("Юристом "), failure],
        "in_the_middle_of_a_call": [*grep_call()[:2], failure],
    }
    return responses[moment]


@pytest.mark.parametrize("endpoint", [ENDPOINT, "http://192.0.2.7:1234/v1"], ids=["local", "lan"])
@pytest.mark.parametrize(
    "moment",
    [
        "at_the_request",
        "before_the_first_chunk",
        "in_the_middle_of_the_stream",
        "in_the_middle_of_a_call",
    ],
)
def test_client_exception_becomes_model_error_with_the_endpoint(
    tmp_path: Path, moment: str, endpoint: str
) -> None:
    settings = Settings(endpoint=endpoint, model=MODEL_NAME, base=tmp_path / "base")
    client = FakeClient(failing(moment))
    model = OpenAIModel(settings, client=client)

    with pytest.raises(ModelError) as caught:
        list(model.stream(MESSAGES, TOOLS))

    text = str(caught.value)
    assert endpoint in text
    assert CYRILLIC.search(text) is not None, text
    assert len(client.requests) == 1


def test_model_answers_again_after_a_failure(settings: Settings) -> None:
    client = FakeClient(
        ClientFailure("Connection refused"), [chunk("Никто."), chunk(finish="stop")]
    )
    model = OpenAIModel(settings, client=client)

    with pytest.raises(ModelError):
        list(model.stream(MESSAGES, TOOLS))
    events = list(model.stream(MESSAGES, TOOLS))

    assert events == [TextDelta("Никто."), Finish("stop")]
