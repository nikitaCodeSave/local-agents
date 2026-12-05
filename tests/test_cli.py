"""Приёмочные тесты программы `contacts` (`local_agents.cli`) — тикет #12.

`main` вызывается напрямую, без запуска подпроцесса; вывод читается через `capsys`. Проверяется
то, что видит владелец: код завершения, отчёт в stdout, ошибка в stderr и файлы в каталоге Базы.
Тексты проверяются по фактам (текст `summary()`, имя файла, слово `import` в подсказке), а не по
формулировкам. Каждый тест работает только внутри `tmp_path`, домашний каталог подменён, настроек
git разработчика тест не видит.
"""

from __future__ import annotations

import os
import shutil
import subprocess
from collections.abc import Sequence
from pathlib import Path

import pytest

from local_agents.cli import main
from local_agents.importer import import_vcards

needs_git = pytest.mark.skipif(shutil.which("git") is None, reason="в системе нет git")

# Переменные окружения, через которые git разработчика мог бы повлиять на историю.
DEVELOPER_GIT_VARIABLES = (
    "GIT_AUTHOR_NAME",
    "GIT_AUTHOR_EMAIL",
    "GIT_COMMITTER_NAME",
    "GIT_COMMITTER_EMAIL",
    "GIT_DIR",
    "GIT_WORK_TREE",
)

# Файлы Контактов, которые создаёт импорт двух выгрузок из фикстуры `sources`.
CREATED = ["Иванов Пётр.md", "Мама.md", "Смирнова Анна.md"]

MISSING_NAME = "no-such-export.vcf"

EXISTING_FILE = "Орлова Вера.md"
EXISTING_TEXT = "# Орлова Вера\n\n## Контактные данные\n\n## Факты\n\n## Журнал\n"


# --- помощники ---------------------------------------------------------------------------------


def card(*lines: str) -> str:
    """Карточка vCard 3.0 из строк свойств."""
    return "\r\n".join(["BEGIN:VCARD", "VERSION:3.0", *lines, "END:VCARD", ""])


def export(directory: Path, name: str, *cards: str) -> Path:
    """Файл выгрузки из карточек, в UTF-8."""
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / name
    path.write_bytes("".join(cards).encode("utf-8"))
    return path


def exit_code(argv: Sequence[str]) -> int:
    """Код завершения `main`: возвращённое значение или код `SystemExit`.

    `argparse` на неверные аргументы бросает `SystemExit`; для владельца это тот же код
    завершения программы, что и возвращённое число.
    """
    try:
        code = main(argv)
    except SystemExit as stop:
        code = stop.code
    if code is None:
        return 0
    # `SystemExit` с текстом вместо числа завершает программу с кодом 1.
    return code if isinstance(code, int) else 1


def base_files(root: Path) -> dict[str, bytes]:
    """Все файлы Базы с содержимым в байтах; каталог `.git` в снимок не входит."""
    found: dict[str, bytes] = {}
    for folder, folders, names in os.walk(root):
        if Path(folder) == root and ".git" in folders:
            folders.remove(".git")
        for name in names:
            path = Path(folder, name)
            found[path.relative_to(root).as_posix()] = path.read_bytes()
    return found


def git(root: Path, *arguments: str) -> str:
    """Вывод служебной команды git в каталоге `root`; её сбой роняет тест."""
    done = subprocess.run(
        ["git", "-C", str(root), "-c", "core.quotepath=false", *arguments],
        capture_output=True,
        check=False,
    )
    assert done.returncode == 0, done.stderr.decode("utf-8", errors="replace")
    return done.stdout.decode("utf-8")


def subjects(root: Path) -> list[str]:
    """Темы коммитов, от нового к старому."""
    return git(root, "log", "--format=%s").splitlines()


def import_subjects(root: Path) -> list[str]:
    """Темы коммитов импорта; в каталоге без истории — пусто."""
    if not (root / ".git").exists():
        return []
    # В репозитории без коммитов `git log` падает: коммитов импорта там тоже нет.
    if git(root, "rev-list", "--all", "--max-count=1").strip() == "":
        return []
    return [subject for subject in subjects(root) if subject.startswith("import: ")]


# --- фикстуры ----------------------------------------------------------------------------------


@pytest.fixture(autouse=True)
def git_settings(tmp_path_factory: pytest.TempPathFactory, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Изоляция от настроек git разработчика — для каждого теста.

    Возвращает файл глобальных настроек git: он пуст и лежит в своём временном каталоге, отдельно
    от каталога Базы.
    """
    settings = tmp_path_factory.mktemp("git-settings") / "gitconfig"
    settings.write_bytes(b"")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(settings))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    for variable in DEVELOPER_GIT_VARIABLES:
        monkeypatch.delenv(variable, raising=False)
    return settings


@pytest.fixture(autouse=True)
def home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Подменённый домашний каталог: настоящий `~/contacts` тесты не видят и не трогают."""
    directory = tmp_path / "home"
    directory.mkdir()
    monkeypatch.setenv("HOME", str(directory))
    monkeypatch.setenv("USERPROFILE", str(directory))
    return directory


@pytest.fixture
def sources(tmp_path: Path) -> list[Path]:
    """Две маленькие выгрузки: три человека, один из них — в обеих."""
    directory = tmp_path / "exports"
    first = export(
        directory,
        "first.vcf",
        card("N:Иванов;Пётр;;;", "TEL;type=CELL:+7 (000) 111-22-33", "NOTE:Любит шахматы."),
        card("N:Смирнова;Анна;;;", "EMAIL:anna@example.net"),
    )
    second = export(
        directory,
        "second.vcf",
        card("N:Иванов;Пётр;;;", "TEL;type=CELL:8 000 111-22-33"),
        card("N:;Мама;;;", "TEL;type=HOME:(000) 777-88-99"),
        card("TEL;type=CELL:+7 000 999-00-11", "NOTE:Сантехник"),
    )
    return [first, second]


# --- импорт ------------------------------------------------------------------------------------


@needs_git
def test_import_command_imports_into_the_given_base(
    tmp_path: Path, sources: list[Path], capsys: pytest.CaptureFixture[str]
) -> None:
    base = tmp_path / "base"
    # Тот же импорт в другую Базу даёт текст отчёта, который должна напечатать команда.
    expected = import_vcards(sources, tmp_path / "twin").summary()
    assert expected.strip() != ""

    code = main(["import", str(sources[0]), str(sources[1]), "--base", str(base)])

    assert code == 0
    printed = capsys.readouterr()
    assert expected.strip() in printed.out
    assert sorted(base_files(base)) == CREATED
    assert base_files(base) == base_files(tmp_path / "twin")
    # В Базе один коммит — коммит импорта.
    assert len(subjects(base)) == 1
    assert subjects(base)[0].startswith("import: ")
    assert git(base, "status", "--porcelain") == ""


@needs_git
def test_base_defaults_to_contacts_in_home(
    home: Path, sources: list[Path], capsys: pytest.CaptureFixture[str]
) -> None:
    code = main(["import", str(sources[0]), str(sources[1])])

    assert code == 0
    assert sorted(base_files(home / "contacts")) == CREATED
    assert capsys.readouterr().out.strip() != ""


def test_missing_file_is_reported_without_traceback(
    tmp_path: Path, sources: list[Path], capsys: pytest.CaptureFixture[str]
) -> None:
    base = tmp_path / "base"
    base.mkdir()
    (base / EXISTING_FILE).write_bytes(EXISTING_TEXT.encode("utf-8"))
    before = base_files(base)
    missing = tmp_path / "exports" / MISSING_NAME

    code = exit_code(["import", str(sources[0]), str(missing), "--base", str(base)])

    assert code != 0
    printed = capsys.readouterr()
    assert MISSING_NAME in printed.err
    assert "Traceback" not in printed.err
    assert "Traceback" not in printed.out
    assert base_files(base) == before
    assert import_subjects(base) == []


# --- неверный вызов ----------------------------------------------------------------------------


@pytest.mark.parametrize("argv", [["import"], []], ids=["import_without_files", "no_arguments"])
def test_wrong_call_prints_usage_to_stderr(
    argv: list[str], capsys: pytest.CaptureFixture[str]
) -> None:
    code = exit_code(argv)

    assert code != 0
    printed = capsys.readouterr()
    # Подсказка об использовании называет команду `import`.
    assert "import" in printed.err
    assert "Traceback" not in printed.err
