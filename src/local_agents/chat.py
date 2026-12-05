"""Терминальный чат владельца с агентом.

Ответ модели выводится по мере прихода, на каждый вызов tool — одна строка, ошибки tools
владельцу не показываются (issue #9). Переписка живёт, пока идёт чат: память агента — это База.
"""

from __future__ import annotations

from collections.abc import Callable
from datetime import date
from typing import Any

from local_agents.agent import Agent, Model, ModelError, system_instructions
from local_agents.contacts import contact_tools
from local_agents.history import History, tracked
from local_agents.settings import Settings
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
    """Ведёт чат, пока `read_line` не вернёт `None`."""
    screen = _Screen(write)
    history = History(settings.base, warn=screen.line)
    # Ручные правки, сделанные между запусками, — отдельно от Изменений агента.
    history.commit_manual_edits()
    tools = contact_tools(settings.base, max_result_chars=settings.max_result_chars, today=today)
    agent = Agent(
        model,
        Toolbox(tracked(tools, history)),
        # Функция, а не текст: чат, который идёт через полночь, получает новую дату.
        system=lambda: system_instructions(today()),
        context_window=settings.context_window,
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
