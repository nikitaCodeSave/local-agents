"""Крайние случаи параметров запроса сверх приёмочных проверок тикета #25."""

import re
from collections.abc import Iterator
from datetime import date
from pathlib import Path
from typing import Any

import pytest

import local_agents.live_check as live_check
from local_agents.agent import ModelEvent, system_instructions
from local_agents.base import open_base
from local_agents.chat import check_chat_window, run_chat
from local_agents.cli import main
from local_agents.contacts import contact_tools
from local_agents.live_check import ScenarioResult
from local_agents.settings import Settings, SettingsError, check_window, load_settings
from local_agents.toolkit import Toolbox

TOO_SMALL = "context_window = 1024\n"


class UnusedModel:
    """Модель, до которой дело дойти не должно."""

    def stream(
        self, messages: list[dict[str, Any]], tools: list[dict[str, Any]]
    ) -> Iterator[ModelEvent]:
        raise AssertionError("к модели обращаться не должны")


def configure(project: Path, text: str) -> Path:
    file = project / "config.toml"
    file.write_text('model = "test-model"\n' + text, encoding="utf-8")
    return file


def refusal(settings: Settings, system: str, tools: list[dict[str, Any]]) -> str:
    with pytest.raises(SettingsError) as caught:
        check_window(settings, system, tools)
    return str(caught.value)


def window_named_in(text: str) -> int:
    """Размер окна, которого по словам отказа хватит чату."""
    named = re.search(r"не меньше (\d+)", text)
    assert named is not None, text
    return int(named.group(1))


def assert_smallest_window(
    window: int, output: int, result: int, system: str, tools: list[dict[str, Any]]
) -> None:
    """С этим окном и этими потолками запрос помещается, а с окном на токен меньше — нет."""
    check_window(
        Settings(context_window=window, max_output_tokens=output, max_result_tokens=result),
        system,
        tools,
    )
    one_less = Settings(
        context_window=window - 1, max_output_tokens=output, max_result_tokens=result
    )
    # Отказ окну на токен меньше называет то же окно: достаточное — следующее же.
    assert window_named_in(refusal(one_less, system, tools)) == window


@pytest.mark.parametrize(
    "options",
    [
        {"max_output_tokens": 32000, "max_result_tokens": 9000},
        {"max_output_tokens": 5000, "max_result_tokens": 30000},
        {"context_window": 10000, "max_output_tokens": 3000, "max_result_tokens": 3500},
        {"context_window": 2000, "max_output_tokens": 1900, "max_result_tokens": 1},
    ],
)
def test_refusal_names_the_smallest_window_that_is_enough_for_the_limits_given(
    tmp_path: Path, options: dict[str, Any]
) -> None:
    """Оба потолка заданы владельцем: названное окно — наименьшее при этих потолках."""
    settings = Settings(**options)
    system = "я" * 3000
    tools = Toolbox(contact_tools(tmp_path)).schemas()

    enough = window_named_in(refusal(settings, system, tools))

    output, result = settings.max_output_tokens, settings.max_result_tokens
    assert_smallest_window(enough, output, result, system, tools)


def test_refused_chat_leaves_no_base_and_reads_nothing(tmp_path: Path) -> None:
    base = tmp_path / "base"
    settings = Settings(model="test-model", base=base, context_window=1024)

    with pytest.raises(SettingsError):
        run_chat(settings, UnusedModel(), read_line=lambda: None, write=lambda _: None)

    assert not base.exists()


def test_window_check_of_the_chat_does_not_create_the_base(tmp_path: Path) -> None:
    base = tmp_path / "base"

    check_chat_window(Settings(model="test-model", base=base))

    assert not base.exists()


def test_chat_command_refused_for_the_window_does_not_invite_and_leaves_no_base(
    project: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    file = configure(project, TOO_SMALL)

    code = main(["chat"])

    assert code == 2
    printed = capsys.readouterr()
    # Приглашения к разговору нет: чат не начат.
    assert printed.out == ""
    assert "Чат не запущен" in printed.err
    assert str(file) in printed.err
    assert not (project / "data").exists()


def test_limit_not_below_the_window_names_the_limit_and_the_window(project: Path) -> None:
    configure(project, "context_window = 8192\nmax_result_tokens = 9000\n")

    with pytest.raises(SettingsError) as caught:
        load_settings()

    text = str(caught.value)
    assert "max_result_tokens" in text
    assert "9000" in text
    assert "8192" in text
    assert "context_window" in text


def test_limit_left_out_is_never_refused_for_the_window(project: Path) -> None:
    """Выведенный потолок — восьмая часть окна — всегда меньше окна, даже наименьшего."""
    configure(project, TOO_SMALL)

    settings = load_settings()

    assert (settings.max_output_tokens, settings.max_result_tokens) == (128, 128)


@pytest.mark.parametrize(
    ("in_the_file", "arguments", "said"),
    [
        ("", [], "рассуждения включены"),
        ("", ["--reasoning", "off"], "рассуждения выключены"),
        ('reasoning = "off"\n', [], "рассуждения выключены"),
        ('reasoning = "off"\n', ["--reasoning", "on"], "рассуждения включены"),
    ],
)
def test_live_check_report_says_how_the_runs_were_made(
    project: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    in_the_file: str,
    arguments: list[str],
    said: str,
) -> None:
    configure(project, in_the_file + "max_output_tokens = 2000\nmemory_questions = 3\n")
    seen: list[Settings] = []

    def passed(scenario: Any, model: Any, *, settings: Settings) -> ScenarioResult:
        seen.append(settings)
        return ScenarioResult(scenario.name, True, (), (), ("Ответ.",), (), 0.0)

    monkeypatch.setattr(live_check, "run_scenario", passed)

    code = live_check.main([*arguments, "--scenario", "namesakes", "--repeats", "2"])

    assert code == 0
    header = capsys.readouterr().out.splitlines()[0]
    assert said in header
    assert "потолок ответа — 2000 токенов" in header
    assert "потолок результата tool — 4096 токенов" in header
    assert "прошлых вопросов в памяти — 3" in header
    # Прогоны шли на тех же Настройках, что названы в заголовке.
    assert len(seen) == 2
    assert all(settings.max_output_tokens == 2000 for settings in seen)
    assert all(settings.memory_questions == 3 for settings in seen)


def test_live_check_refused_for_the_window_names_the_settings_file(
    project: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    file = configure(project, TOO_SMALL)

    code = live_check.main(["--scenario", "namesakes"])

    assert code == 2
    printed = capsys.readouterr()
    assert str(file) in printed.err
    assert "Проверка не начата" in printed.err
    assert printed.out == ""


def test_instructions_of_any_weekday_fit_the_smallest_window_named_in_readme() -> None:
    """README обещает, что с потолками по умолчанию чату хватает окна около 5300 токенов."""
    tools = Toolbox(contact_tools(Path("unused"))).schemas()
    for day in range(1, 8):
        check_window(Settings(context_window=5300), system_instructions(date(2026, 12, day)), tools)


@pytest.mark.parametrize("needed", [69, 138, 207, 391, 1000])
def test_window_named_in_the_refusal_is_exact_where_division_by_chars_per_token_is_not(
    needed: int,
) -> None:
    """Деление на 2,3 в числах с плавающей точкой ошибается на токен в обе стороны."""
    output, result = 1, 1
    small = Settings(context_window=2, max_output_tokens=output, max_result_tokens=result)
    system = "я" * (needed - len("[]") - small.max_result_chars)

    enough = window_named_in(refusal(small, system, []))

    assert_smallest_window(enough, output, result, system, [])


@pytest.mark.parametrize("window", [1024, 2048, 4096, 5000])
def test_window_named_for_limits_left_out_is_enough_with_the_limits_of_that_window(
    project: Path, tmp_path: Path, window: int
) -> None:
    """Потолки без ключей растут вместе с окном: названного окна должно хватить с первого раза."""
    system = system_instructions(date(2026, 12, 6))
    tools = Toolbox(contact_tools(tmp_path)).schemas()
    configure(project, f"context_window = {window}\n")

    enough = window_named_in(refusal(load_settings(), system, tools))

    configure(project, f"context_window = {enough}\n")
    check_window(load_settings(), system, tools)
    configure(project, f"context_window = {enough - 1}\n")
    # Отказ окну на токен меньше называет то же окно: достаточное — следующее же.
    assert window_named_in(refusal(load_settings(), system, tools)) == enough


def test_window_named_with_one_limit_given_keeps_that_limit_and_grows_the_other(
    project: Path, tmp_path: Path
) -> None:
    system = system_instructions(date(2026, 12, 6))
    tools = Toolbox(contact_tools(tmp_path)).schemas()
    keys = "max_output_tokens = 3000\n"
    configure(project, "context_window = 4096\n" + keys)

    text = refusal(load_settings(), system, tools)

    # Заданный потолок назван в отказе: уменьшить можно его, а не тот, что выведен из окна.
    assert "max_output_tokens = 3000" in text
    assert "max_result_tokens" not in text
    enough = window_named_in(text)
    configure(project, f"context_window = {enough}\n" + keys)
    check_window(load_settings(), system, tools)
    configure(project, f"context_window = {enough - 1}\n" + keys)
    with pytest.raises(SettingsError):
        check_window(load_settings(), system, tools)


def test_refusal_with_limits_left_out_does_not_advise_to_lower_them(project: Path) -> None:
    configure(project, TOO_SMALL)

    text = refusal(load_settings(), "я" * 3000, [])

    assert "max_output_tokens" not in text
    assert "max_result_tokens" not in text


def test_tools_checked_for_the_window_are_the_tools_the_agent_gets(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Проверка окна считает те же схемы, что уходят модели в запросе чата."""
    settings = Settings(model="test-model", base=tmp_path / "base")
    checked: list[list[dict[str, Any]]] = []
    monkeypatch.setattr(
        "local_agents.chat.check_window", lambda _, __, tools: checked.append(tools)
    )

    check_chat_window(settings)

    assert checked == [open_base(settings, warn=lambda _: None).schemas()]
