"""Терминальный чат владельца с агентом.

Ответ модели выводится по мере прихода, на каждый вызов tool — одна строка, ошибки tools
владельцу не показываются (issue #9). Переписка живёт, пока идёт чат: память агента — это База.
Сколько Переписки помнит модель, задают Настройки (issue #25).
"""

from __future__ import annotations

from collections.abc import Callable
from datetime import date
from typing import Any

from local_agents.agent import Agent, Model, ModelError, system_instructions
from local_agents.base import open_base
from local_agents.contacts import contact_tools
from local_agents.settings import Settings, check_window
from local_agents.toolkit import Toolbox

TOOL_LINE_PREFIX = "· "

# Что агент делает, когда вызывает tool: глагол и аргумент, по которому владелец поймёт вызов.
_TOOL_ACTIONS = {
    "read": ("читаю", "path"),
    "grep": ("ищу", "pattern"),
    "glob": ("смотрю файлы", "pattern"),
    "edit": ("правлю", "path"),
    "create_contact": ("завожу Контакт", "name"),
    "add_journal_entry": ("добавляю Запись журнала в", "path"),
    "delete_contact": ("удаляю", "path"),
}


def run_chat(
    settings: Settings,
    model: Model,
    *,
    read_line: Callable[[], str | None],
    write: Callable[[str], None],
    today: Callable[[], date] = date.today,
) -> None:
    """Ведёт чат, пока `read_line` не вернёт `None`.

    `SettingsError` — в окно из Настроек запрос чата не помещается; чат не начат.
    """
    check_chat_window(settings, today=today)
    screen = _Screen(write)
    agent = chat_agent(
        settings,
        model,
        today=today,
        on_text=screen.text,
        on_tool=screen.tool,
        on_notice=screen.line,
    )
    while (line := read_line()) is not None:
        question = line.strip()
        if not question:
            continue
        try:
            agent.ask(question)
        except ModelError as failure:
            screen.line(str(failure))
        except KeyboardInterrupt:
            screen.line(
                "Ответ прерван. Изменения, которые агент успел сделать, остались в Базе; "
                "последнее из них отменяет команда contacts undo."
            )
        screen.end_line()


def check_chat_window(settings: Settings, *, today: Callable[[], date] = date.today) -> None:
    """Отказывает Настройкам, с которыми агент чата не прочитал бы ни одного файла Базы.

    `SettingsError` — в запрос не помещаются инструкции чата, схемы tools Базы и один результат
    tool. Базу проверка не открывает и не создаёт.
    """
    schemas = Toolbox(contact_tools(settings.base)).schemas()
    check_window(settings, system_instructions(today()), schemas)


def chat_agent(
    settings: Settings,
    model: Model,
    *,
    today: Callable[[], date],
    on_notice: Callable[[str], None],
    on_text: Callable[[str], None] | None = None,
    on_tool: Callable[[str, dict[str, Any]], None] | None = None,
) -> Agent:
    """Агент чата на Настройках владельца: tools Базы, инструкции, окно и память.

    Тот же агент работает в проверке на модели. `on_notice` получает и сообщения цикла,
    и предупреждения Истории.
    """
    return Agent(
        model,
        open_base(settings, warn=on_notice, today=today),
        # Функция, а не текст: чат, который идёт через полночь, получает новую дату.
        system=lambda: system_instructions(today()),
        context_window=settings.context_window,
        max_output_tokens=settings.max_output_tokens,
        memory_questions=settings.memory_questions,
        on_text=on_text,
        on_tool=on_tool,
        on_notice=on_notice,
    )


class _Screen:
    """Вывод чата: текст ответа кусками и отдельные строки, которые с ним не склеиваются."""

    def __init__(self, write: Callable[[str], None]) -> None:
        self._write = write
        self._at_line_start = True
        self._answer_started = False

    def text(self, piece: str) -> None:
        if not self._answer_started:
            # Модели начинают ответ с пустых строк: на экране они ни к чему.
            piece = piece.lstrip("\n")
        if piece:
            self._write(piece)
            self._at_line_start = piece.endswith("\n")
            self._answer_started = True

    def line(self, text: str) -> None:
        self.end_line()
        self._write(text + "\n")

    def tool(self, name: str, arguments: dict[str, Any]) -> None:
        action, key = _TOOL_ACTIONS.get(name, (f"вызываю {name}", ""))
        subject = " ".join(str(arguments.get(key, "")).split())
        self.line(
            f"{TOOL_LINE_PREFIX}{action} «{subject}»…"
            if subject
            else f"{TOOL_LINE_PREFIX}{action}…"
        )

    def end_line(self) -> None:
        if not self._at_line_start:
            self._write("\n")
            self._at_line_start = True
        self._answer_started = False
