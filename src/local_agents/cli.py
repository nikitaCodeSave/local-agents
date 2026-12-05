"""Программа `contacts`: команды владельца в терминале.

Пока здесь одна команда — `import`. Сообщения адресованы владельцу и написаны по-русски.
"""

from __future__ import annotations

import argparse
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import NoReturn

from local_agents.history import History
from local_agents.importer import ImportFailure, import_vcards

_PROGRAM = "contacts"
_WRONG_CALL = 2
_FAILURE = 1


def main(argv: Sequence[str] | None = None) -> int:
    """Разбирает аргументы и выполняет команду; возвращает код завершения."""
    try:
        arguments = _parser().parse_args(argv)
    except SystemExit as stop:
        # Так argparse кончает работу после справки (код 0) и после неверного вызова.
        return stop.code if isinstance(stop.code, int) else _WRONG_CALL
    try:
        base = Path(arguments.base).expanduser() if arguments.base else default_base()
    except RuntimeError:
        _warn(f"каталог Базы {arguments.base} не найден: такого пользователя нет. Импорт не начат.")
        return _WRONG_CALL
    try:
        report = import_vcards(arguments.files, base, history=History(base, warn=_warn))
    except ImportFailure as failure:
        _warn(str(failure))
        return _FAILURE
    print(report.summary())
    return 0


def default_base() -> Path:
    """Каталог Базы, когда он не задан."""
    return Path.home() / "contacts"


class _Parser(argparse.ArgumentParser):
    """Разбор аргументов, который о неверном вызове говорит по-русски."""

    def error(self, message: str) -> NoReturn:
        _warn(f"команда вызвана неверно ({message}).")
        print(self.format_usage().replace("usage:", "Вызов:", 1), end="", file=sys.stderr)
        print(f"Справка: {self.prog} --help", file=sys.stderr)
        raise SystemExit(_WRONG_CALL)


def _parser() -> argparse.ArgumentParser:
    parser = _Parser(
        prog=_PROGRAM,
        description="Персональная база Контактов для локальных агентов.",
        add_help=False,
    )
    _add_help(parser)
    commands = parser.add_subparsers(dest="command", required=True, title="команды")
    importing = commands.add_parser(
        "import",
        help="перенести контакты из выгрузок телефона (.vcf) в Базу",
        description="Создаёт в Базе Контакты из выгрузок vCard. Контакты, которые уже есть "
        "в Базе, не меняются, поэтому команду можно запускать повторно.",
        add_help=False,
    )
    _add_help(importing)
    importing.add_argument("files", nargs="+", metavar="ФАЙЛ", help="файл выгрузки .vcf")
    importing.add_argument(
        "--base", metavar="КАТАЛОГ", help="каталог Базы (по умолчанию ~/contacts)"
    )
    return parser


def _add_help(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("-h", "--help", action="help", help="показать эту справку и выйти")


def _warn(text: str) -> None:
    print(f"{_PROGRAM}: {text}", file=sys.stderr)
