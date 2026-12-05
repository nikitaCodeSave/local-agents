"""Крайние случаи чата сверх приёмочных проверок тикета #13."""

from collections.abc import Iterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from local_agents.agent import Agent, Finish, ModelEvent, TextDelta, ToolCall
from local_agents.chat import run_chat
from local_agents.openai_model import OpenAIModel
from local_agents.settings import Settings
from local_agents.toolkit import Tool, Toolbox


class ScriptedModel:
    """Подставная модель: на каждый запрос — очередной заданный ответ или исключение."""

    def __init__(self, *replies: list[ModelEvent] | BaseException) -> None:
        self._replies = list(replies)
        self.requests: list[list[dict[str, Any]]] = []

    def stream(
        self, messages: list[dict[str, Any]], tools: list[dict[str, Any]]
    ) -> Iterator[ModelEvent]:
        self.requests.append([dict(message) for message in messages])
        reply = self._replies.pop(0)
        if isinstance(reply, BaseException):
            raise reply
        yield from reply


def chat_output(tmp_path: Path, model: ScriptedModel, *lines: str) -> str:
    """Весь вывод чата на заданных строках владельца; git в этих тестах не нужен."""
    settings = Settings(model="test-model", base=tmp_path / "base")
    asked = iter(lines)
    written: list[str] = []
    run_chat(settings, model, read_line=lambda: next(asked, None), write=written.append)
    return "".join(written)


def test_blank_lines_at_the_start_of_an_answer_are_not_written(tmp_path: Path) -> None:
    """Модели начинают ответ с пустых строк; между абзацами пустая строка остаётся."""
    model = ScriptedModel(
        [
            TextDelta("\n\n"),
            TextDelta("Первый абзац.\n"),
            TextDelta("\nВторой абзац."),
            Finish("stop"),
        ]
    )

    assert chat_output(tmp_path, model, "вопрос") == "Первый абзац.\n\nВторой абзац.\n"


def test_interrupted_answer_does_not_stop_the_chat(tmp_path: Path) -> None:
    """Ctrl+C посреди ответа: чат продолжается, прерванный вопрос модели больше не уходит."""
    model = ScriptedModel(KeyboardInterrupt(), [TextDelta("Никто."), Finish("stop")])

    output = chat_output(tmp_path, model, "первый вопрос", "второй вопрос")

    assert "Никто." in output
    assert "прерван" in output
    questions = [m["content"] for m in model.requests[1] if m["role"] == "user"]
    assert questions == ["второй вопрос"]


def test_text_that_came_before_a_cut_off_call_stays_in_the_conversation() -> None:
    echo = Tool("echo", "Echo.", {"type": "object", "properties": {}}, lambda: "ok")
    model = ScriptedModel(
        [TextDelta("Сейчас поищу."), ToolCall("call-1", "echo", '{"x": '), Finish("length")],
        [TextDelta("Готово."), Finish("stop")],
    )

    Agent(model, Toolbox([echo]), system="s").ask("вопрос")

    said = [m["content"] for m in model.requests[1] if m["role"] == "assistant"]
    assert said == ["Сейчас поищу."]


def model_events(*deltas: Any) -> list[ModelEvent]:
    """События `OpenAIModel` на поток из заданных `delta`."""
    chunks = [
        SimpleNamespace(choices=[SimpleNamespace(delta=delta, finish_reason=None)])
        for delta in deltas
    ]
    client = SimpleNamespace(
        chat=SimpleNamespace(completions=SimpleNamespace(create=lambda **_: chunks))
    )
    return list(OpenAIModel(Settings(model="m", base=Path("unused")), client=client).stream([], []))


def test_think_block_that_is_never_closed_shows_nothing() -> None:
    """Ответ кончился внутри рассуждений: показывать нечего."""
    events = model_events(
        SimpleNamespace(content="Ответ. <think>думаю"), SimpleNamespace(content=" дальше <")
    )

    assert events == [TextDelta("Ответ. "), Finish("stop")]


def test_tail_that_only_looked_like_a_mark_is_shown_at_the_end() -> None:
    events = model_events(SimpleNamespace(content="5 <"), SimpleNamespace(content="thi"))

    assert "".join(e.text for e in events if isinstance(e, TextDelta)) == "5 <thi"


def test_delta_without_optional_fields_is_read() -> None:
    """У серверов без рассуждений в `delta` нет ни `reasoning_content`, ни `tool_calls`."""
    assert model_events(SimpleNamespace(content="Привет")) == [TextDelta("Привет"), Finish("stop")]


@pytest.mark.parametrize("name", ["read", "no_such_tool"])
def test_tool_line_without_its_argument_is_still_one_line(tmp_path: Path, name: str) -> None:
    """Модель не прислала аргумент или вызвала незнакомый tool: строка о вызове всё равно одна."""
    model = ScriptedModel(
        [ToolCall("call-1", name, "{}"), Finish("tool_calls")],
        [TextDelta("Готово."), Finish("stop")],
    )

    lines = chat_output(tmp_path, model, "вопрос").split("\n")

    assert len([line for line in lines if line.startswith("· ")]) == 1
    assert "«»" not in "".join(lines)
