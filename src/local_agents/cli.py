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
from pathlib import Path
from typing import NoReturn

from local_agents.chat import check_chat_window, run_chat
from local_agents.history import History, HistoryError
from local_agents.importer import ImportFailure, import_vcards
from local_agents.openai_model import OpenAIModel
from local_agents.settings import (
    Settings,
    SettingsError,
    imports_dir,
    load_settings,
    sample_hint,
    settings_path,
)

_PROGRAM = "contacts"
# Коды завершения: команда не начата (неверный вызов или настройки) и команда не удалась.
NOT_STARTED = 2
_FAILED = 1
_PROMPT = "> "
_EXPORT_SUFFIX = ".vcf"


def main(argv: Sequence[str] | None = None) -> int:
    """Разбирает аргументы и выполняет команду; возвращает код завершения."""
    try:
        # Справка называет файл настроек и каталог Выгрузок, поэтому Каталог проекта нужен
        # уже разбору аргументов.
        arguments = _parser().parse_args(argv)
        settings = load_settings()
        if arguments.base is not None:
            # Каталог Базы из командной строки важнее каталога из файла настроек.
            settings = settings.with_base(arguments.base)
    except SystemExit as stop:
        # Так argparse кончает работу после справки (код 0) и после неверного вызова.
        return stop.code if isinstance(stop.code, int) else NOT_STARTED
    except SettingsError as failure:
        _warn(f"{failure} Команда не выполнена.")
        return NOT_STARTED
    return _COMMANDS[arguments.command](arguments, settings)


# --- команды --------------------------------------------------------------------------------


def _chat(_: argparse.Namespace, settings: Settings) -> int:
    if not settings.model:
        _warn(
            f"В настройках не задана модель, чат не запущен. Запишите ключ model в файл "
            f"{settings_path()}. {sample_hint()}"
        )
        return NOT_STARTED
    try:
        check_chat_window(settings)
    except SettingsError as failure:
        _warn(f"{failure} Файл настроек — {settings_path()}. Чат не запущен.")
        return NOT_STARTED
    print("Спрашивайте. Выход — Ctrl+D.")
    run_chat(settings, OpenAIModel(settings), read_line=_read_line, write=_write)
    return 0


def _import(arguments: argparse.Namespace, settings: Settings) -> int:
    try:
        files = arguments.files or _exports_from_imports_dir()
    except OSError as error:
        _warn(
            f"Каталог Выгрузок {imports_dir()} не читается: {error}. Импорт не начат. "
            "Проверьте, что это каталог и что к нему есть доступ, или назовите файлы в команде."
        )
        return NOT_STARTED
    if not files:
        _warn(
            f"Выгрузок нет, импорт не начат. Положите файлы {_EXPORT_SUFFIX} с телефона "
            f"в каталог {imports_dir()} или назовите их в команде."
        )
        return NOT_STARTED
    history = History(settings.base, warn=_warn)
    try:
        report = import_vcards(files, settings.base, history=history)
    except ImportFailure as failure:
        _warn(str(failure))
        return _FAILED
    print(report.summary())
    return 0


def _exports_from_imports_dir() -> list[Path]:
    """Выгрузки из Каталога проекта, по именам; каталог создаётся, чтобы было куда их класть."""
    directory = imports_dir()
    directory.mkdir(parents=True, exist_ok=True)
    return sorted(
        entry
        for entry in directory.iterdir()
        if entry.suffix.lower() == _EXPORT_SUFFIX and entry.is_file()
    )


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
        description="Персональная база Контактов для локальных агентов. "
        f"Настройки — в файле {_in_help(settings_path())}. "
        "Справка по команде: %(prog)s КОМАНДА --help.",
        add_help=False,
    )
    add_help(parser)
    commands = parser.add_subparsers(dest="command", required=True, title="команды")

    def command(name: str, summary: str, description: str) -> argparse.ArgumentParser:
        added = commands.add_parser(name, help=summary, description=description, add_help=False)
        add_help(added)
        added.add_argument(
            "--base",
            metavar="КАТАЛОГ",
            help=f"каталог Базы (по умолчанию — из файла настроек {_in_help(settings_path())})",
        )
        return added

    command(
        "chat",
        "поговорить с агентом, который работает с Базой",
        "Запускает чат с локальной моделью. Агент находит Контакты, заводит и правит их, "
        "добавляет Записи журнала. Адрес и имя модели — в файле настроек.",
    )
    command(
        "import",
        "перенести контакты из Выгрузок телефона (.vcf) в Базу",
        "Создаёт в Базе Контакты из Выгрузок vCard. Контакты, которые уже есть в Базе, "
        "не меняются, поэтому команду можно запускать повторно. Импорт отменяется "
        f"командой {_PROGRAM} undo.",
    ).add_argument(
        "files",
        nargs="*",
        metavar="ФАЙЛ",
        help=f"Выгрузка {_EXPORT_SUFFIX}; без файлов — все Выгрузки из каталога "
        f"{_in_help(imports_dir())}",
    )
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


def _in_help(path: Path) -> str:
    """Путь для текста справки: argparse подставляет в него значения через `%`."""
    return str(path).replace("%", "%%")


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
