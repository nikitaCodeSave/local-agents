"""Приёмочные тесты программы `contacts` (`local_agents.cli`) — тикет #12.

Импорт без файлов — из каталога выгрузок проекта, База по умолчанию и пути в справке — тикет #24.

`main` вызывается напрямую, без запуска подпроцесса; вывод читается через `capsys`. Проверяется
то, что видит владелец: код завершения, отчёт в stdout, ошибка в stderr и файлы в каталоге Базы.
Тексты проверяются по фактам (текст `summary()`, имя файла, путь каталога, слово `import`
в подсказке), а не по формулировкам. Каталог проекта (`LOCAL_AGENTS_PROJECT`) и домашний каталог
подменены временными в `tests/conftest.py`, текущий каталог — `tmp_path`; настроек git
разработчика тест не видит.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
from collections.abc import Sequence
from pathlib import Path

import pytest

from local_agents.cli import main
from local_agents.importer import import_vcards

needs_git = pytest.mark.skipif(shutil.which("git") is None, reason="в системе нет git")

CYRILLIC = re.compile("[а-яё]", re.IGNORECASE)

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

# Файлы Контактов, которые создаёт импорт выгрузок `a.VCF` и `b.vcf` из фикстуры `exports`.
FROM_EXPORTS = ["Иванов Пётр.md", "Мама.md", "Смирнова Анна.md"]

# Выгрузки одного человека под разными именами — в том порядке, в каком тест создаёт файлы.
# Имя Контакта и порядок его Фактов зависят от порядка, в котором выгрузки прочитаны.
SCATTERED: dict[str, str] = {
    "d.vcf": "FN:Иванов П.",
    "b.VCF": "FN:Петя",
    "e.vcf": "FN:Пётр",
    "a.vcf": "N:Иванов;Пётр;;;",
    "c.Vcf": "FN:Пётр Иванов",
}

# Каталог выгрузок, в котором нет выгрузок: случай -> файлы каталога.
NO_EXPORTS: dict[str, list[str]] = {
    "empty": [],
    "notes_only": ["notes.txt"],
    "exports_only_in_a_subdirectory": ["old/c.vcf"],
}

HELP_CALLS = [["--help"], ["chat", "--help"], ["import", "--help"]]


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


def assert_names_the_directory(text: str, directory: Path) -> None:
    """Текст для владельца: с кириллицей и с путём каталога."""
    assert str(directory) in text
    # Путь лежит во временном каталоге и кириллицы не содержит: она — из самого сообщения.
    assert CYRILLIC.search(str(directory)) is None
    assert CYRILLIC.search(text.replace(str(directory), "")) is not None, text


def unwrapped(text: str) -> str:
    """Текст справки без пробелов и переводов строк.

    Справка переносит длинные строки, и перенос может прийтись на середину пути.
    """
    return "".join(text.split())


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
def current_directory(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Текущий каталог — временный и не каталог проекта."""
    monkeypatch.chdir(tmp_path)
    return tmp_path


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


@pytest.fixture
def exports(project: Path) -> Path:
    """Каталог выгрузок проекта из тикета: две выгрузки, заметки и подкаталог с выгрузкой.

    В `a.VCF` и `b.vcf` — три человека, один из них — в обеих под разными именами. В заметках
    и в подкаталоге лежат такие же карточки: попади они в импорт, в Базе появились бы Контакты.
    """
    directory = project / "data" / "import"
    # Файлы появляются не в порядке имён.
    export(
        directory,
        "b.vcf",
        card("FN:Петя", "TEL;type=CELL:8 000 111-22-33", "NOTE:Играет в шахматы."),
        card("N:;Мама;;;", "TEL;type=HOME:(000) 777-88-99"),
    )
    export(
        directory,
        "a.VCF",
        card("N:Иванов;Пётр;;;", "TEL;type=CELL:+7 (000) 111-22-33", "NOTE:Юрист."),
        card("N:Смирнова;Анна;;;", "EMAIL:anna@example.net"),
    )
    export(directory, "notes.txt", card("N:Заметкин;Фома;;;", "TEL;type=CELL:+7 000 555-00-01"))
    export(directory / "old", "c.vcf", card("N:Старов;Клим;;;", "TEL;type=CELL:+7 000 555-00-02"))
    return directory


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
def test_base_defaults_to_data_base_in_the_project(
    project: Path, home: Path, sources: list[Path], capsys: pytest.CaptureFixture[str]
) -> None:
    code = main(["import", str(sources[0]), str(sources[1])])

    assert code == 0
    assert sorted(base_files(project / "data" / "base")) == CREATED
    assert capsys.readouterr().out.strip() != ""
    # В старом месте Базы не появилось.
    assert not (home / "contacts").exists()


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


# --- импорт без файлов: выгрузки из каталога проекта -------------------------------------------


@needs_git
def test_import_without_files_takes_the_exports_of_the_project(
    tmp_path: Path, project: Path, exports: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    in_order = [exports / "a.VCF", exports / "b.vcf"]
    # Тот же импорт этих двух файлов в другую Базу даёт Контакты и текст отчёта команды.
    expected = import_vcards(in_order, tmp_path / "twin").summary()
    assert sorted(base_files(tmp_path / "twin")) == FROM_EXPORTS
    # Порядок выгрузок виден в итоге: в обратном порядке и Контакты, и отчёт другие.
    backwards = import_vcards(in_order[::-1], tmp_path / "backwards").summary()
    assert backwards != expected
    assert base_files(tmp_path / "backwards") != base_files(tmp_path / "twin")
    before = base_files(exports)

    code = main(["import"])

    assert code == 0
    printed = capsys.readouterr()
    assert expected.strip() in printed.out
    base = project / "data" / "base"
    # Заметки и выгрузка из подкаталога в Базу не попали.
    assert base_files(base) == base_files(tmp_path / "twin")
    # Каталог выгрузок остался как был: команда ничего в нём не меняет.
    assert base_files(exports) == before
    assert len(subjects(base)) == 1
    assert subjects(base)[0].startswith("import: ")
    assert git(base, "status", "--porcelain") == ""


@needs_git
def test_exports_are_imported_in_the_order_of_their_names(
    tmp_path: Path, project: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    directory = project / "data" / "import"
    for number, (name, person) in enumerate(SCATTERED.items()):
        export(
            directory, name, card(person, "TEL;type=CELL:+7 000 111-22-33", f"NOTE:Факт {number}.")
        )
    in_order = [directory / name for name in sorted(SCATTERED)]
    assert [path.name for path in in_order] == ["a.vcf", "b.VCF", "c.Vcf", "d.vcf", "e.vcf"]
    expected = import_vcards(in_order, tmp_path / "twin").summary()
    assert sorted(base_files(tmp_path / "twin")) == ["Иванов Пётр.md"]

    code = main(["import"])

    assert code == 0
    assert expected.strip() in capsys.readouterr().out
    assert base_files(project / "data" / "base") == base_files(tmp_path / "twin")


@needs_git
def test_import_without_files_puts_the_contacts_into_the_given_base(
    tmp_path: Path, project: Path, exports: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    base = tmp_path / "given"
    expected = import_vcards([exports / "a.VCF", exports / "b.vcf"], tmp_path / "twin").summary()

    code = main(["import", "--base", str(base)])

    assert code == 0
    assert expected.strip() in capsys.readouterr().out
    assert base_files(base) == base_files(tmp_path / "twin")
    assert sorted(base_files(base)) == FROM_EXPORTS
    assert not (project / "data" / "base").exists()


@needs_git
def test_repeated_import_without_files_adds_nothing(
    project: Path, exports: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    base = project / "data" / "base"
    assert main(["import"]) == 0
    contacts = base_files(base)
    assert sorted(contacts) == FROM_EXPORTS
    commits = git(base, "rev-list", "--all").splitlines()
    assert len(commits) == 1
    capsys.readouterr()

    code = main(["import"])

    assert code == 0
    printed = capsys.readouterr()
    assert printed.out.strip() != ""
    assert "Traceback" not in printed.err
    assert base_files(base) == contacts
    assert git(base, "rev-list", "--all").splitlines() == commits
    assert git(base, "status", "--porcelain") == ""


@pytest.mark.parametrize("with_base", [False, True], ids=["base_from_settings", "base_given"])
def test_import_without_files_and_without_the_directory_creates_it_and_stops(
    tmp_path: Path, project: Path, capsys: pytest.CaptureFixture[str], with_base: bool
) -> None:
    directory = project / "data" / "import"
    assert not (project / "data").exists()
    given = tmp_path / "given"

    code = exit_code(["import"] + (["--base", str(given)] if with_base else []))

    assert code == 2
    printed = capsys.readouterr()
    assert_names_the_directory(printed.err, directory)
    assert "Traceback" not in printed.err
    # Каталог выгрузок создан — владельцу есть куда положить файл; Базы нет.
    assert directory.is_dir()
    assert list(directory.iterdir()) == []
    assert not (project / "data" / "base").exists()
    assert not given.exists()


@pytest.mark.parametrize("case", list(NO_EXPORTS))
@pytest.mark.parametrize("with_base", [False, True], ids=["base_from_settings", "base_given"])
def test_import_without_files_and_without_exports_in_the_directory_stops(
    tmp_path: Path, project: Path, capsys: pytest.CaptureFixture[str], with_base: bool, case: str
) -> None:
    directory = project / "data" / "import"
    directory.mkdir(parents=True)
    for name in NO_EXPORTS[case]:
        path = directory / name
        export(path.parent, path.name, card("N:Заметкин;Фома;;;", "TEL;type=CELL:+7 000 555-00-01"))
    before = base_files(directory)
    given = tmp_path / "given"

    code = exit_code(["import"] + (["--base", str(given)] if with_base else []))

    assert code == 2
    printed = capsys.readouterr()
    assert_names_the_directory(printed.err, directory)
    assert "Traceback" not in printed.err
    assert base_files(directory) == before
    assert not (project / "data" / "base").exists()
    assert not given.exists()


# --- импорт названных файлов: каталог выгрузок ни при чём --------------------------------------


@needs_git
def test_import_of_named_files_does_not_create_the_directory_of_exports(
    tmp_path: Path, project: Path, sources: list[Path]
) -> None:
    base = tmp_path / "base"

    code = main(["import", str(sources[0]), str(sources[1]), "--base", str(base)])

    assert code == 0
    assert sorted(base_files(base)) == CREATED
    assert list(project.iterdir()) == []


@needs_git
def test_import_of_named_files_does_not_take_the_exports_of_the_project(
    tmp_path: Path, project: Path, exports: Path, sources: list[Path]
) -> None:
    import_vcards(sources, tmp_path / "twin")
    before = base_files(exports)

    code = main(["import", str(sources[0]), str(sources[1])])

    assert code == 0
    # В Базе только Контакты из названных файлов: ни одного из каталога выгрузок.
    assert sorted(base_files(project / "data" / "base")) == CREATED
    assert base_files(project / "data" / "base") == base_files(tmp_path / "twin")
    assert base_files(exports) == before


@needs_git
def test_import_of_named_files_does_not_read_the_directory_of_exports(
    project: Path, sources: list[Path], capsys: pytest.CaptureFixture[str]
) -> None:
    """На месте каталога выгрузок лежит файл: команде, которая туда не заглядывает, всё равно."""
    obstacle = project / "data" / "import"
    obstacle.parent.mkdir()
    obstacle.write_bytes(b"not a directory\n")

    code = main(["import", str(sources[0]), str(sources[1])])

    assert code == 0
    assert sorted(base_files(project / "data" / "base")) == CREATED
    assert obstacle.read_bytes() == b"not a directory\n"
    assert "Traceback" not in capsys.readouterr().err


# --- справка -----------------------------------------------------------------------------------


@pytest.mark.parametrize("argv", HELP_CALLS, ids=["program", "chat", "import"])
def test_help_names_the_settings_file_of_the_project(
    project: Path, capsys: pytest.CaptureFixture[str], argv: list[str]
) -> None:
    path = project / "config.toml"
    # Путь ищется в справке без пробелов: в нём самом пробелов нет.
    assert unwrapped(str(path)) == str(path)

    code = exit_code(argv)

    assert code == 0
    assert str(path) in unwrapped(capsys.readouterr().out)


def test_import_help_names_the_directory_of_exports(
    project: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    directory = project / "data" / "import"
    assert unwrapped(str(directory)) == str(directory)

    code = exit_code(["import", "--help"])

    assert code == 0
    assert str(directory) in unwrapped(capsys.readouterr().out)


# --- неверный вызов ----------------------------------------------------------------------------


# `import` без файлов — больше не неверный вызов (тикет #24): файлы берутся из каталога выгрузок.
@pytest.mark.parametrize("argv", [[]], ids=["no_arguments"])
def test_wrong_call_prints_usage_to_stderr(
    argv: list[str], capsys: pytest.CaptureFixture[str]
) -> None:
    code = exit_code(argv)

    assert code != 0
    printed = capsys.readouterr()
    # Подсказка об использовании называет команду `import`.
    assert "import" in printed.err
    assert "Traceback" not in printed.err
