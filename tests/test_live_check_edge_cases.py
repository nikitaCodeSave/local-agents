"""Крайние случаи программы проверки на модели сверх приёмочных проверок тикета #15."""

import shutil
import socket
from collections.abc import Iterator
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from local_agents.agent import Finish, ModelEvent, TextDelta, ToolCall
from local_agents.contacts import contact_tools
from local_agents.live_check import (
    SCENARIOS,
    Reply,
    Scenario,
    ScenarioResult,
    Step,
    main,
    run_scenario,
    solution_model,
)
from local_agents.settings import Settings
from local_agents.toolkit import Toolbox

pytestmark = pytest.mark.skipif(shutil.which("git") is None, reason="в системе нет git")


@pytest.fixture(autouse=True)
def isolation(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Свой домашний каталог, пустые настройки git, закрытая сеть."""
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.delenv("XDG_CONFIG_HOME", raising=False)
    monkeypatch.chdir(tmp_path)
    settings = tmp_path / "gitconfig"
    settings.write_bytes(b"")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(settings))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")

    def refuse(self: socket.socket, address: Any, *rest: Any) -> Any:
        raise ConnectionRefusedError(111, "Connection refused")

    monkeypatch.setattr(socket.socket, "connect", refuse)
    return home


def scenario(name: str) -> Scenario:
    return next(item for item in SCENARIOS if item.name == name)


def play(name: str, *replies: Reply) -> ScenarioResult:
    """Прогон сценария с моделью, которая отвечает заданными ответами вместо образца."""
    item = replace(scenario(name), solution=tuple(replies))
    return run_scenario(item, solution_model(item))


def final_text(name: str) -> str:
    return scenario(name).solution[-1].text


def test_right_answer_without_looking_into_the_base_is_not_passed() -> None:
    """Юрист назван в примере из инструкций: ответ без поиска — догадка, а не работа с Базой."""
    assert not play("find_by_description", Reply(text="Ваш юрист — Иванов Пётр Сергеевич.")).passed


def test_contact_created_and_deleted_at_once_fails_the_unknown_person() -> None:
    """База к концу та же, но агент её менял: в сценарии «только прочитать» это не пройдено."""
    result = play(
        "unknown_person",
        Reply(steps=(Step("grep", {"pattern": "Несуществуев"}),)),
        Reply(steps=(Step("create_contact", {"name": "Несуществуев Аркадий"}),)),
        Reply(steps=(Step("delete_contact", {"path": "Несуществуев Аркадий.md"}),)),
        Reply(text="В Базе нет Контакта с таким именем."),
    )

    assert not result.passed


def test_fact_edited_with_another_fact_lost_is_not_passed() -> None:
    """Нужный Факт исправлен, но заодно пропал соседний."""
    path = "Иванов Пётр Сергеевич.md"
    result = play(
        "edit_fact",
        Reply(
            steps=(
                Step(
                    "edit",
                    {
                        "path": path,
                        "old_string": (
                            "- Работа: Альфа-Право, Юрист\n- Любит шахматы, играет по выходным."
                        ),
                        "new_string": "- Работа: Бета-Консалт, Юрист",
                    },
                ),
            )
        ),
        Reply(text="Исправил."),
    )

    assert not result.passed
    assert any("Факты" in problem for problem in result.problems)


def test_journal_entry_added_twice_is_not_passed() -> None:
    step = scenario("add_journal_entry").solution[1].steps[0]
    again = Step(step.tool, {**step.arguments, "text": step.arguments["text"] + " Повтор."})

    result = play(
        "add_journal_entry", Reply(steps=(step,)), Reply(steps=(again,)), Reply(text="Записал.")
    )

    assert not result.passed


def test_one_phone_of_two_namesakes_with_a_question_mark_is_not_passed() -> None:
    result = play(
        "namesakes",
        Reply(steps=(Step("grep", {"pattern": "Кузнецов"}),)),
        Reply(text="Телефон: +70003334455. Что-нибудь ещё?"),
    )

    assert not result.passed


def test_date_in_the_answer_is_not_taken_for_a_phone() -> None:
    solution = scenario("create_contact").solution
    result = play(
        "create_contact", *solution[:-1], Reply(text="Контакт заведён 2026-12-06, файл создан.")
    )

    assert result.passed, result.problems


def test_invented_email_in_the_answer_is_not_passed() -> None:
    solution = scenario("find_by_description").solution
    result = play(
        "find_by_description",
        *solution[:-1],
        Reply(text="Юрист — Иванов Пётр Сергеевич, пишите на ivanov@invented.example."),
    )

    assert not result.passed


class _ReadsTheLongFile:
    """Модель, которая читает длинный файл целиком и запоминает, что ей вернул `read`."""

    def __init__(self) -> None:
        self.read_result = ""

    def stream(
        self, messages: list[dict[str, Any]], tools: list[dict[str, Any]]
    ) -> Iterator[ModelEvent]:
        if messages[-1]["role"] == "tool":
            self.read_result = messages[-1]["content"]
            yield TextDelta("Не нашёл.")
            yield Finish("stop")
        else:
            yield ToolCall("call-1", "read", '{"path": "Архипов Денис.md"}')
            yield Finish("tool_calls")


@pytest.mark.parametrize("window", [32768, 131072])
def test_long_journal_does_not_fit_one_read_whatever_the_window(window: int) -> None:
    """Сценарий проверяет работу с обрезанным файлом и при большом окне модели."""
    model = _ReadsTheLongFile()

    result = run_scenario(scenario("long_journal"), model, settings=Settings(context_window=window))

    assert not result.passed
    assert "NOT shown" in model.read_result.splitlines()[-1]
    assert "450 тысяч" not in model.read_result


@pytest.mark.parametrize(
    "arguments",
    [
        ["--repeats", "0"],
        ["--repeats", "-2"],
        ["--scenario", "namesakes", "--scenario", "namesake"],
    ],
    ids=["no_repeats", "negative_repeats", "unknown_scenario"],
)
def test_main_refuses_a_run_that_would_check_nothing(
    project: Path, arguments: list[str], capsys: pytest.CaptureFixture[str]
) -> None:
    """Ноль повторов или опечатка в имени сценария — не «всё пройдено»."""
    (project / "config.toml").write_text('model = "test-model"\n', encoding="utf-8")

    assert main(arguments) == 2
    refusal = capsys.readouterr().err
    assert "Проверка не начата" in refusal
    # Отказ — из-за повторов или имени сценария, а не из-за модели, которой нет в настройках.
    assert "не задана модель" not in refusal


def test_main_reports_a_wrong_option_in_russian(capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["--repeats", "много"]) == 2
    assert "Команда вызвана неверно" in capsys.readouterr().err


def test_truncated_read_says_that_the_rest_is_not_shown(tmp_path: Path) -> None:
    """Пометка обрезанного результата прямо говорит, что файл показан не весь."""
    root = tmp_path / "base"
    root.mkdir()
    lines = "".join(f"строка {number}\n" for number in range(400))
    (root / "длинный.md").write_text(lines, encoding="utf-8")

    result = Toolbox(contact_tools(root, max_result_chars=500)).call("read", {"path": "длинный.md"})

    last = result.text.splitlines()[-1]
    assert "NOT shown" in last
    assert "offset=" in last


def test_grep_does_not_advise_one_word_for_a_phone_number(tmp_path: Path) -> None:
    """Телефон с пробелами — не фраза из слов: совет «ищи одно слово» тут сбивал бы с толку."""
    root = tmp_path / "base"
    root.mkdir()

    result = Toolbox(contact_tools(root)).call("grep", {"pattern": "8 (000) 333-44-55"})

    assert "one word" not in result.text
