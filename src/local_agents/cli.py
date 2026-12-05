"""Программа `contacts`: команды владельца в терминале.

Пока здесь одна команда — `import`. Сообщения адресованы владельцу и написаны по-русски.
"""

from __future__ import annotations

import argparse
import sys
from collections.abc import Sequence
from pathlib import Path

from local_agents.history import History
from local_agents.importer import ImportFailure, import_vcards

_PROGRAM = "contacts"


def main(argv: Sequence[str] | None = None) -> int:
    """Разбирает аргументы и выполняет команду; возвращает код завершения."""
    arguments = _parser().parse_args(argv)
    base = Path(arguments.base).expanduser() if arguments.base else default_base()
    try:
        report = import_vcards(arguments.files, base, history=History(base, warn=_warn))
    except ImportFailure as failure:
        _warn(str(failure))
        return 1
    print(report.summary())
    return 0


def default_base() -> Path:
    """Каталог Базы, когда он не задан."""
    return Path.home() / "contacts"


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog=_PROGRAM, description="Персональная база Контактов для локальных агентов."
    )
    commands = parser.add_subparsers(dest="command", required=True)
    importing = commands.add_parser(
        "import",
        help="перенести контакты из выгрузок телефона (.vcf) в Базу",
        description="Создаёт в Базе Контакты из выгрузок vCard. Контакты, которые уже есть "
        "в Базе, не меняются. Импорт отменяется командой undo.",
    )
    importing.add_argument("files", nargs="+", metavar="ФАЙЛ", help="файл выгрузки .vcf")
    importing.add_argument(
        "--base", metavar="КАТАЛОГ", help="каталог Базы (по умолчанию ~/contacts)"
    )
    return parser


def _warn(text: str) -> None:
    print(f"{_PROGRAM}: {text}", file=sys.stderr)
