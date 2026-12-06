"""Программа `contacts`: команды владельца в терминале.

`chat` — разговор с агентом, `import` — перенос контактов с телефона, `undo` — Отмена
последнего Изменения агента, `mcp` — сервер для внешних агентов. Сообщения адресованы
владельцу и написаны по-русски.
"""

from __future__ import annotations

import argparse
import contextlib
import sys
from collections.abc import Sequence
from typing import NoReturn

from local_agents.chat import run_chat
from local_agents.history import History, HistoryError
from local_agents.importer import ImportFailure, import_vcards
from local_agents.openai_model import OpenAIModel
from local_agents.settings import (
    SETTINGS_SAMPLE,
    Settings,
    SettingsError,
    load_settings,
    settings_path,
)

_PROGRAM = "contacts"
# Коды завершения: команда не начата (неверный вызов или настройки) и команда не удалась.
NOT_STARTED = 2
_FAILED = 1
_PROMPT = "> "


def main(argv: Sequence[str] | None = None) -> int:
    """Разбирает аргументы и выполняет команду; возвращает код завершения."""
    try:
        arguments = _parser().parse_args(argv)
    except SystemExit as stop:
        # Так argparse кончает работу после справки (код 0) и после неверного вызова.
        return stop.code if isinstance(stop.code, int) else NOT_STARTED
    try:
        settings = load_settings()
        if arguments.base is not None:
            # Каталог Базы из командной строки важнее каталога из файла настроек.
            settings = settings.with_base(arguments.base)
    except SettingsError as failure:
        _warn(f"{failure} Команда не выполнена.")
        return NOT_STARTED
    return _COMMANDS[arguments.command](arguments, settings)


# --- команды --------------------------------------------------------------------------------


def _chat(_: argparse.Namespace, settings: Settings) -> int:
    if not settings.model:
        _warn(
            f"В настройках не задана модель, чат не запущен. Запишите ключ model в файл "
            f"{settings_path()}. Образец файла:\n{SETTINGS_SAMPLE}"
        )
        return NOT_STARTED
    print("Спрашивайте. Выход — Ctrl+D.")
    run_chat(settings, OpenAIModel(settings), read_line=_read_line, write=_write)
    return 0


def _import(arguments: argparse.Namespace, settings: Settings) -> int:
    history = History(settings.base, warn=_warn)
    try:
        report = import_vcards(arguments.files, settings.base, history=history)
    except ImportFailure as failure:
        _warn(str(failure))
        return _FAILED
    print(report.summary())
    return 0


def _undo(_: argparse.Namespace, settings: Settings) -> int:
    try:
        undone = History(settings.base, warn=_warn).undo()
    except HistoryError as failure:
        _warn(str(failure))
        return _FAILED
    print(f"Отменено: {undone}")
    return 0


def _mcp(_: argparse.Namespace, settings: Settings) -> int:
    # Пакет mcp подключается здесь, а не в начале модуля: его загрузка заметна, а остальным
    # командам он не нужен.
    from local_agents.mcp_server import serve

    with contextlib.suppress(KeyboardInterrupt):  # владелец остановил сервер
        serve(settings)
    return 0


_COMMANDS = {"chat": _chat, "import": _import, "undo": _undo, "mcp": _mcp}


# --- разбор аргументов ----------------------------------------------------------------------


class OwnerParser(argparse.ArgumentParser):
    """Разбор аргументов, который о неверном вызове говорит по-русски."""

    def error(self, message: str) -> NoReturn:
        _warn(f"Команда вызвана неверно ({message}).")
        print(self.format_usage().replace("usage:", "Вызов:", 1), end="", file=sys.stderr)
        print(f"Справка: {self.prog} --help", file=sys.stderr)
        raise SystemExit(NOT_STARTED)


def _parser() -> argparse.ArgumentParser:
    parser = OwnerParser(
        prog=_PROGRAM,
        description="Персональная база Контактов для локальных агентов.",
        add_help=False,
    )
    add_help(parser)
    commands = parser.add_subparsers(dest="command", required=True, title="команды")

    def command(name: str, summary: str, description: str) -> argparse.ArgumentParser:
        added = commands.add_parser(name, help=summary, description=description, add_help=False)
        add_help(added)
        added.add_argument(
            "--base", metavar="КАТАЛОГ", help="каталог Базы (по умолчанию — из настроек)"
        )
        return added

    command(
        "chat",
        "поговорить с агентом, который работает с Базой",
        "Запускает чат с локальной моделью. Агент находит Контакты, заводит и правит их, "
        f"добавляет Записи журнала. Адрес и имя модели — в файле {settings_path()}.",
    )
    command(
        "import",
        "перенести контакты из выгрузок телефона (.vcf) в Базу",
        "Создаёт в Базе Контакты из выгрузок vCard. Контакты, которые уже есть в Базе, "
        "не меняются, поэтому команду можно запускать повторно. Импорт отменяется "
        f"командой {_PROGRAM} undo.",
    ).add_argument("files", nargs="+", metavar="ФАЙЛ", help="файл выгрузки .vcf")
    command(
        "undo",
        "отменить последнее изменение, которое сделал агент или импорт",
        "Возвращает Базу к виду до последнего Изменения агента, которое ещё не отменено. "
        "Ручные правки не трогает. Повторный вызов отменяет предыдущее изменение.",
    )
    command(
        "mcp",
        "запустить MCP-сервер Базы для внешних агентов (Claude Code, Coddy)",
        "Запускает MCP-сервер на stdin/stdout: внешний агент получает те же tools для работы "
        "с Базой, что и чат. Обычно эту команду запускает сам агент — как её подключить, "
        "написано в README.",
    )
    return parser


def add_help(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("-h", "--help", action="help", help="показать эту справку и выйти")


# --- терминал -------------------------------------------------------------------------------


def _read_line() -> str | None:
    """Строка владельца; `None` — ввод кончился (Ctrl+D) или владелец прервал чат (Ctrl+C)."""
    try:
        return input(_PROMPT)
    except (EOFError, KeyboardInterrupt):
        print()
        return None


def _write(text: str) -> None:
    sys.stdout.write(text)
    sys.stdout.flush()


def _warn(text: str) -> None:
    print(f"{_PROGRAM}: {text}", file=sys.stderr)
