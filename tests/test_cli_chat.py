"""Приёмочные тесты команд `chat` и `undo` и настроек в программе `contacts` — тикет #13.

Место файла настроек и Базы по умолчанию — из тикета #24: `config.toml` и `data/base` в каталоге
проекта.

`main` вызывается напрямую, без запуска подпроцесса; вывод читается через `capsys`. Проверяется
то, что видит владелец: код завершения, stdout, stderr и каталог Базы с её Историей. Каталог
проекта (`LOCAL_AGENTS_PROJECT`) и домашний каталог подменены временными в `tests/conftest.py`:
настоящих `config.toml` и `data/` тесты не видят; текущий каталог — `tmp_path`. Ввод пуст, сеть
закрыта: команда, которая попробует соединиться с моделью, получит отказ, а тест это заметит.
Тексты проверяются по фактам (текст `SettingsError`, тема коммита, имя ключа, путь), а не по
формулировкам.

Отказ команды `chat` при окне, в которое запрос не помещается, и работа `import` и `undo` с таким
окном — из тикета #25; `contacts mcp` с окном 1024 проверяет
`test_command_without_base_takes_the_base_and_the_window_from_the_settings` в `test_mcp_server.py`.
"""

from __future__ import annotations

import io
import json
import os
import re
import shutil
import socket
import subprocess
from collections.abc import Sequence
from datetime import date
from pathlib import Path
from typing import Any

import pytest

from local_agents.cli import main
from local_agents.contacts import contact_tools
from local_agents.history import History, tracked
from local_agents.toolkit import Toolbox

needs_git = pytest.mark.skipif(shutil.which("git") is None, reason="в системе нет git")

CYRILLIC = re.compile("[а-яё]", re.IGNORECASE)

# Порт, на котором никто не слушает.
ENDPOINT = "http://127.0.0.1:9/v1"
MODEL_NAME = "test-model"
TODAY = date(2026, 12, 5)

NAME = "Иванов Пётр"
FILE = "Иванов Пётр.md"
OTHER_NAME = "Смирнова Анна"
OTHER_FILE = "Смирнова Анна.md"
NEW_NAME = "Кузнецов Олег"

FACT = "Работает юристом."
AGENT_FACT = "Работает нотариусом."

# Файл Контакта, который создаёт импорт выгрузки из фикстуры `source`.
IMPORTED = "Орлова Вера.md"

# Переменные окружения, через которые git разработчика мог бы повлиять на историю.
DEVELOPER_GIT_VARIABLES = (
    "GIT_AUTHOR_NAME",
    "GIT_AUTHOR_EMAIL",
    "GIT_COMMITTER_NAME",
    "GIT_COMMITTER_EMAIL",
    "GIT_DIR",
    "GIT_WORK_TREE",
)

# Изменения агента: имя tool -> аргументы успешного вызова.
AGENT_CHANGES: dict[str, dict[str, Any]] = {
    "edit": {"path": FILE, "old_string": FACT, "new_string": AGENT_FACT},
    "add_journal_entry": {"path": FILE, "text": "Созвонились, обсудили договор."},
    "delete_contact": {"path": FILE},
    "create_contact": {"name": NEW_NAME, "facts": ["Сосед по даче."]},
}

# Файлы настроек с ошибкой.
BROKEN_SETTINGS: dict[str, str] = {
    "unknown_key": f'model = "{MODEL_NAME}"\ncontxt_window = 32768\n',
    "not_toml": "model = \n",
}

# Файлы настроек, в которых имя модели не задано; `None` — файла нет вовсе.
NAMELESS_SETTINGS: dict[str, str | None] = {
    "no_file": None,
    "key_left_out": f'endpoint = "{ENDPOINT}"\n',
    "empty_value": f'endpoint = "{ENDPOINT}"\nmodel = ""\n',
}

# Ключи файла настроек, с которыми в запрос не помещаются инструкции чата, схемы семи tools и
# один результат tool (тикет #25). Окно 1024 названо в тикете для команды, остальные случаи —
# те, которым отказывает `check_window`.
NO_ROOM: dict[str, dict[str, int]] = {
    "window_1024": {"context_window": 1024},
    "window_4096": {"context_window": 4096},
    "output_limit_32000": {"max_output_tokens": 32000},
    "result_limit_30000": {"max_result_tokens": 30000},
}


# --- помощники ---------------------------------------------------------------------------------


def exit_code(argv: Sequence[str]) -> int:
    """Код завершения `main`: возвращённое значение или код `SystemExit`."""
    try:
        code = main(argv)
    except SystemExit as stop:
        code = stop.code
    if code is None:
        return 0
    # `SystemExit` с текстом вместо числа завершает программу с кодом 1.
    return code if isinstance(code, int) else 1


def contact(name: str, fact: str = FACT) -> str:
    """Текст файла Контакта с одним Фактом и одной Записью журнала."""
    return (
        f"# {name}\n"
        "\n"
        "## Контактные данные\n"
        "- телефон: +79161234567\n"
        "\n"
        "## Факты\n"
        f"- {fact}\n"
        "\n"
        "## Журнал\n"
        "### 2026-10-12\n"
        "Встретились на дне рождения Олега.\n"
    )


def write(path: Path, text: str) -> Path:
    """Создаёт файл в UTF-8 вместе с каталогами и возвращает путь к нему."""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(text.encode("utf-8"))
    return path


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


def make_base(root: Path) -> Path:
    """База с двумя Контактами и одним коммитом ручных правок — как после запуска чата."""
    write(root / FILE, contact(NAME))
    write(root / OTHER_FILE, contact(OTHER_NAME))
    assert History(root).commit_manual_edits() is True
    return root


def agent_change(root: Path, tool: str) -> str:
    """Изменение агента одним вызовом tool, как его делает чат; возвращает тему его коммита."""
    box = Toolbox(tracked(contact_tools(root, today=lambda: TODAY), History(root)))
    before = len(subjects(root))
    result = box.call(tool, AGENT_CHANGES[tool])
    assert not result.is_error, result.text
    assert len(subjects(root)) == before + 1
    return subjects(root)[0]


def settings_file(project: Path) -> Path:
    """Путь файла настроек в подменённом каталоге проекта."""
    return project / "config.toml"


def old_settings_file(home: Path) -> Path:
    """Путь файла настроек в старом месте — в домашнем каталоге; его больше никто не читает."""
    return home / ".config" / "local-agents" / "config.toml"


def configure(project: Path, **values: Any) -> Path:
    """Пишет файл настроек с заданными ключами; строки и числа записываются как в TOML."""
    lines = [f"{key} = {json.dumps(value, ensure_ascii=False)}" for key, value in values.items()]
    return write(settings_file(project), "".join(line + "\n" for line in lines))


def settings_error() -> str:
    """Текст `SettingsError`, с которым настройки отказываются читать файл из каталога проекта."""
    # Модуль настроек подключается здесь, а не в начале файла: пока его нет, тесты команд падают
    # каждый на своей проверке, а не все разом при сборе.
    from local_agents.settings import SettingsError, load_settings

    with pytest.raises(SettingsError) as caught:
        load_settings()
    return str(caught.value)


def assert_command_exists(name: str, capsys: pytest.CaptureFixture[str]) -> None:
    """Команда известна программе: её справка печатается и кончается кодом 0.

    Без этой проверки тест «команда кончилась ошибкой» проходил бы и там, где команды нет вовсе:
    неизвестная команда — тоже ненулевой код и русский текст в stderr.
    """
    assert exit_code([name, "--help"]) == 0
    capsys.readouterr()


def assert_no_traceback(printed: Any) -> None:
    assert "Traceback" not in printed.err
    assert "Traceback" not in printed.out


# --- фикстуры ----------------------------------------------------------------------------------


@pytest.fixture(autouse=True)
def git_settings(tmp_path_factory: pytest.TempPathFactory, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Изоляция от настроек git разработчика — для каждого теста."""
    settings = tmp_path_factory.mktemp("git-settings") / "gitconfig"
    settings.write_bytes(b"")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(settings))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    for variable in DEVELOPER_GIT_VARIABLES:
        monkeypatch.delenv(variable, raising=False)
    return settings


@pytest.fixture(autouse=True)
def current_directory(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Текущий каталог — временный и не каталог проекта.

    Относительный путь (например, нераскрытый `~`) тоже остаётся во временном каталоге.
    """
    monkeypatch.chdir(tmp_path)
    return tmp_path


class EmptyInput(io.StringIO):
    """Пустой ввод. Программа, которая не заметила его конца, роняет тест, а не крутится вечно."""

    def __init__(self) -> None:
        super().__init__("")
        self.reads = 0

    def _count(self) -> None:
        self.reads += 1
        assert self.reads <= 10, "команда читает ввод снова и снова после его конца"

    def readline(self, size: int = -1, /) -> str:
        self._count()
        return super().readline(size)

    def read(self, size: int | None = -1, /) -> str:
        self._count()
        return super().read(size)


@pytest.fixture(autouse=True)
def no_input(monkeypatch: pytest.MonkeyPatch) -> EmptyInput:
    """Ввод кончается сразу: чат, который дошёл до чтения строки, завершается, а не ждёт."""
    empty = EmptyInput()
    monkeypatch.setattr("sys.stdin", empty)
    return empty


@pytest.fixture(autouse=True)
def connections(monkeypatch: pytest.MonkeyPatch) -> list[Any]:
    """Сеть закрыта: каждая попытка соединения записывается и получает отказ."""
    attempts: list[Any] = []

    def refuse(self: socket.socket, address: Any, *rest: Any) -> Any:
        attempts.append(address)
        raise ConnectionRefusedError(111, "Connection refused")

    monkeypatch.setattr(socket.socket, "connect", refuse)
    monkeypatch.setattr(socket.socket, "connect_ex", refuse)
    return attempts


@pytest.fixture
def source(tmp_path: Path) -> Path:
    """Выгрузка vCard с одним человеком."""
    lines = ["BEGIN:VCARD", "VERSION:3.0", "N:Орлова;Вера;;;", "TEL;type=CELL:+7 (000) 111-22-33"]
    text = "\r\n".join([*lines, "END:VCARD", ""])
    return write(tmp_path / "exports" / "phone.vcf", text)


# --- undo --------------------------------------------------------------------------------------


@needs_git
@pytest.mark.parametrize("tool", list(AGENT_CHANGES))
def test_undo_returns_the_files_and_prints_the_subject_of_the_undone_commit(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], tool: str
) -> None:
    base = make_base(tmp_path / "base")
    before = base_files(base)
    subject = agent_change(base, tool)
    assert base_files(base) != before
    assert tool in subject

    code = main(["undo", "--base", str(base)])

    assert code == 0
    assert base_files(base) == before
    printed = capsys.readouterr()
    assert subject in printed.out
    assert_no_traceback(printed)


@needs_git
def test_undo_reverts_only_the_last_change_of_the_agent(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    base = make_base(tmp_path / "base")
    agent_change(base, "create_contact")
    after_first = base_files(base)
    subject = agent_change(base, "edit")

    code = main(["undo", "--base", str(base)])

    assert code == 0
    assert base_files(base) == after_first
    assert subject in capsys.readouterr().out


def nothing_to_undo(case: str, root: Path) -> None:
    """Готовит каталог, в котором отменять нечего."""
    if case == "manual_edits_only":
        make_base(root)
    elif case == "already_undone":
        make_base(root)
        agent_change(root, "edit")
        History(root).undo()
    else:
        assert case == "no_directory_yet"


@needs_git
@pytest.mark.parametrize("case", ["no_directory_yet", "manual_edits_only", "already_undone"])
def test_undo_with_nothing_to_undo_says_so_in_russian_and_fails(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], case: str
) -> None:
    base = tmp_path / "base"
    nothing_to_undo(case, base)
    before = base_files(base)
    assert_command_exists("undo", capsys)

    code = exit_code(["undo", "--base", str(base)])

    assert code != 0
    printed = capsys.readouterr()
    # Путь Базы лежит во временном каталоге и кириллицы не содержит: она — из сообщения.
    assert CYRILLIC.search(printed.err) is not None, printed.err
    assert_no_traceback(printed)
    assert base_files(base) == before


# --- chat --------------------------------------------------------------------------------------


@needs_git
def test_chat_with_no_input_creates_the_base_and_exits_without_touching_the_model(
    tmp_path: Path, project: Path, connections: list[Any], capsys: pytest.CaptureFixture[str]
) -> None:
    configure(project, endpoint=ENDPOINT, model=MODEL_NAME)
    base = tmp_path / "base"

    code = main(["chat", "--base", str(base)])

    assert code == 0
    assert base.is_dir()
    assert (base / ".git").exists()
    assert git(base, "rev-parse", "--is-inside-work-tree").strip() == "true"
    assert connections == []
    assert_no_traceback(capsys.readouterr())


@needs_git
def test_chat_commits_manual_edits_at_start(
    tmp_path: Path, project: Path, connections: list[Any]
) -> None:
    configure(project, endpoint=ENDPOINT, model=MODEL_NAME)
    base = tmp_path / "base"
    write(base / FILE, contact(NAME))

    code = main(["chat", "--base", str(base)])

    assert code == 0
    assert len(subjects(base)) == 1
    assert git(base, "status", "--porcelain") == ""
    assert connections == []


@pytest.mark.parametrize("case", list(NAMELESS_SETTINGS))
def test_chat_does_not_start_until_the_settings_name_the_llm(
    tmp_path: Path,
    project: Path,
    connections: list[Any],
    capsys: pytest.CaptureFixture[str],
    case: str,
) -> None:
    content = NAMELESS_SETTINGS[case]
    if content is not None:
        write(settings_file(project), content)
    # Имя ключа и имя образца ищутся в самом сообщении: в путях временных каталогов их нет.
    assert "model" not in str(tmp_path) + str(project)
    assert "config.example.toml" not in str(tmp_path) + str(project)

    code = exit_code(["chat", "--base", str(tmp_path / "base")])

    assert code == 2
    printed = capsys.readouterr()
    assert "model" in printed.err
    assert str(settings_file(project)) in printed.err
    assert "config.example.toml" in printed.err
    assert_no_traceback(printed)
    assert connections == []


def test_chat_does_not_take_the_llm_from_the_old_place_in_home(
    tmp_path: Path,
    project: Path,
    home: Path,
    connections: list[Any],
    capsys: pytest.CaptureFixture[str],
) -> None:
    old = f'endpoint = "{ENDPOINT}"\nmodel = "{MODEL_NAME}"\nbase = "{tmp_path}/old-base"\n'
    write(old_settings_file(home), old)

    code = exit_code(["chat"])

    assert code == 2
    printed = capsys.readouterr()
    assert str(settings_file(project)) in printed.err
    assert str(old_settings_file(home)) not in printed.err
    assert_no_traceback(printed)
    assert connections == []
    assert not (tmp_path / "old-base").exists()


# --- окно, в которое запрос не помещается (тикет #25) ------------------------------------------


@pytest.mark.parametrize("with_base", [False, True], ids=["base_from_settings", "base_given"])
@pytest.mark.parametrize("case", list(NO_ROOM))
def test_chat_does_not_start_when_the_request_cannot_fit_the_window(
    tmp_path: Path,
    project: Path,
    connections: list[Any],
    no_input: EmptyInput,
    capsys: pytest.CaptureFixture[str],
    case: str,
    with_base: bool,
) -> None:
    configure(project, endpoint=ENDPOINT, model=MODEL_NAME, **NO_ROOM[case])
    # Имя ключа ищется в самом сообщении: в путях временных каталогов его нет.
    assert "context_window" not in str(tmp_path) + str(project)
    assert_command_exists("chat", capsys)

    code = exit_code(["chat", *(["--base", str(tmp_path / "base")] if with_base else [])])

    assert code == 2
    printed = capsys.readouterr()
    assert str(settings_file(project)) in printed.err
    assert "context_window" in printed.err
    assert CYRILLIC.search(printed.err) is not None, printed.err
    assert_no_traceback(printed)
    # Чат не начат: к модели команда не обращалась и ввода владельца не ждала.
    assert connections == []
    assert no_input.reads == 0


@needs_git
@pytest.mark.parametrize("window", [8192, 32768])
def test_chat_starts_when_the_request_fits_the_window(
    tmp_path: Path,
    project: Path,
    connections: list[Any],
    no_input: EmptyInput,
    capsys: pytest.CaptureFixture[str],
    window: int,
) -> None:
    """Обратная сторона отказа: при окне, в которое запрос помещается, чат дошёл до ввода."""
    configure(project, endpoint=ENDPOINT, model=MODEL_NAME, context_window=window)

    code = main(["chat", "--base", str(tmp_path / "base")])

    assert code == 0
    assert no_input.reads >= 1
    assert connections == []
    assert_no_traceback(capsys.readouterr())


@needs_git
@pytest.mark.parametrize("case", list(NO_ROOM))
def test_import_works_with_settings_that_leave_no_room_for_the_chat(
    project: Path, source: Path, capsys: pytest.CaptureFixture[str], case: str
) -> None:
    configure(project, **NO_ROOM[case])

    code = main(["import", str(source)])

    assert code == 0
    assert sorted(base_files(project / "data" / "base")) == [IMPORTED]
    printed = capsys.readouterr()
    assert printed.out.strip() != ""
    assert_no_traceback(printed)


@needs_git
@pytest.mark.parametrize("case", list(NO_ROOM))
def test_undo_works_with_settings_that_leave_no_room_for_the_chat(
    project: Path, capsys: pytest.CaptureFixture[str], case: str
) -> None:
    configure(project, **NO_ROOM[case])
    base = make_base(project / "data" / "base")
    before = base_files(base)
    subject = agent_change(base, "edit")

    code = main(["undo"])

    assert code == 0
    assert base_files(base) == before
    printed = capsys.readouterr()
    assert subject in printed.out
    assert_no_traceback(printed)


# --- ошибка в файле настроек -------------------------------------------------------------------


def command(name: str, source: Path) -> list[str]:
    """Вызов команды; `import_from_the_directory` — импорт без файлов, из каталога выгрузок."""
    if name == "import_from_the_directory":
        return ["import"]
    return ["import", str(source)] if name == "import" else [name]


@pytest.mark.parametrize("broken", list(BROKEN_SETTINGS))
@pytest.mark.parametrize("with_base", [False, True], ids=["base_from_settings", "base_given"])
@pytest.mark.parametrize("name", ["chat", "undo", "import", "import_from_the_directory"])
def test_error_in_the_settings_file_stops_every_command(
    tmp_path: Path,
    project: Path,
    home: Path,
    source: Path,
    connections: list[Any],
    capsys: pytest.CaptureFixture[str],
    name: str,
    with_base: bool,
    broken: str,
) -> None:
    write(settings_file(project), BROKEN_SETTINGS[broken])
    # Выгрузка лежит и в каталоге выгрузок: импорт без файлов остановят только настройки.
    exports = project / "data" / "import"
    write(exports / "phone.vcf", source.read_text(encoding="utf-8"))
    expected = settings_error()
    assert expected.strip() != ""
    assert str(settings_file(project)) in expected
    base = tmp_path / "base"
    argv = command(name, source) + (["--base", str(base)] if with_base else [])

    code = exit_code(argv)

    assert code == 2
    printed = capsys.readouterr()
    assert expected in printed.err
    assert str(settings_file(project)) in printed.err
    assert_no_traceback(printed)
    # Команда не начала работу: ни заданной Базы, ни Базы по умолчанию не появилось.
    assert not base.exists()
    assert not (project / "data" / "base").exists()
    assert not (home / "contacts").exists()
    assert connections == []


# --- База по умолчанию, База из настроек и `--base` --------------------------------------------

# Ключ `base` в файле настроек -> каталог Базы: `{project}`, `{home}` и `{tmp}` — каталог проекта,
# домашний каталог и каталог теста, он же текущий.
BASES: dict[str, tuple[str, str]] = {
    "tilde": ("~/people", "{home}/people"),
    "absolute": ("{tmp}/people", "{tmp}/people"),
    "relative": ("people", "{project}/people"),
}


def base_from_settings(case: str, project: Path, home: Path, tmp_path: Path) -> Path:
    """Записывает в файл настроек проекта модель и ключ `base`; возвращает каталог Базы."""
    written, expected = (
        text.format(project=project, home=home, tmp=tmp_path) for text in BASES[case]
    )
    configure(project, endpoint=ENDPOINT, model=MODEL_NAME, base=written)
    return Path(expected)


def assert_no_other_bases(project: Path, home: Path, tmp_path: Path, base: Path) -> None:
    """Базы нет ни в одном месте, кроме `base`: ни по умолчанию, ни в старом, ни в текущем."""
    places = [project / "data" / "base", home / "contacts", project / "people", tmp_path / "people"]
    for place in places:
        if place != base:
            assert not place.exists(), place


@needs_git
def test_import_without_base_and_without_settings_puts_the_contacts_into_data_base(
    project: Path, home: Path, source: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    code = main(["import", str(source)])

    assert code == 0
    assert sorted(base_files(project / "data" / "base")) == [IMPORTED]
    assert not (home / "contacts").exists()
    assert capsys.readouterr().out.strip() != ""


@needs_git
def test_chat_without_base_and_without_base_in_the_settings_works_in_data_base(
    tmp_path: Path, project: Path, home: Path, connections: list[Any]
) -> None:
    configure(project, endpoint=ENDPOINT, model=MODEL_NAME)
    base = project / "data" / "base"

    code = main(["chat"])

    assert code == 0
    assert (base / ".git").exists()
    assert_no_other_bases(project, home, tmp_path, base)
    assert connections == []


@needs_git
@pytest.mark.parametrize("configured", [False, True], ids=["no_settings", "settings_without_base"])
def test_undo_without_base_and_without_base_in_the_settings_works_in_data_base(
    project: Path, home: Path, capsys: pytest.CaptureFixture[str], configured: bool
) -> None:
    if configured:
        configure(project, endpoint=ENDPOINT, model=MODEL_NAME)
    base = make_base(project / "data" / "base")
    before = base_files(base)
    subject = agent_change(base, "edit")

    code = main(["undo"])

    assert code == 0
    assert base_files(base) == before
    assert subject in capsys.readouterr().out
    assert not (home / "contacts").exists()


@pytest.mark.parametrize("case", list(BASES))
def test_import_without_base_takes_the_base_from_the_settings(
    tmp_path: Path,
    project: Path,
    home: Path,
    source: Path,
    capsys: pytest.CaptureFixture[str],
    case: str,
) -> None:
    base = base_from_settings(case, project, home, tmp_path)

    code = main(["import", str(source)])

    assert code == 0
    assert sorted(base_files(base)) == [IMPORTED]
    assert_no_other_bases(project, home, tmp_path, base)
    assert capsys.readouterr().out.strip() != ""


def test_import_with_base_ignores_the_base_from_the_settings(
    tmp_path: Path, project: Path, home: Path, source: Path
) -> None:
    configure(project, base=str(tmp_path / "from-settings"))
    base = tmp_path / "given"

    code = main(["import", str(source), "--base", str(base)])

    assert code == 0
    assert sorted(base_files(base)) == [IMPORTED]
    assert not (tmp_path / "from-settings").exists()
    assert_no_other_bases(project, home, tmp_path, base)


def test_relative_base_on_the_command_line_is_counted_from_the_current_directory(
    tmp_path: Path, project: Path, home: Path, source: Path
) -> None:
    configure(project, base="people")
    assert Path.cwd() == tmp_path

    code = main(["import", str(source), "--base", "given"])

    assert code == 0
    assert sorted(base_files(tmp_path / "given")) == [IMPORTED]
    assert not (project / "given").exists()
    assert_no_other_bases(project, home, tmp_path, tmp_path / "given")


@needs_git
def test_chat_with_base_ignores_the_base_from_the_settings(
    tmp_path: Path, project: Path, home: Path, connections: list[Any]
) -> None:
    configure(project, endpoint=ENDPOINT, model=MODEL_NAME, base=str(tmp_path / "from-settings"))
    base = tmp_path / "given"

    code = main(["chat", "--base", str(base)])

    assert code == 0
    assert (base / ".git").exists()
    assert not (tmp_path / "from-settings").exists()
    assert_no_other_bases(project, home, tmp_path, base)
    assert connections == []


@needs_git
@pytest.mark.parametrize("case", list(BASES))
def test_chat_without_base_takes_the_base_from_the_settings(
    tmp_path: Path, project: Path, home: Path, connections: list[Any], case: str
) -> None:
    base = base_from_settings(case, project, home, tmp_path)

    code = main(["chat"])

    assert code == 0
    assert (base / ".git").exists()
    assert_no_other_bases(project, home, tmp_path, base)
    assert connections == []


@needs_git
def test_undo_with_base_ignores_the_base_from_the_settings(
    tmp_path: Path, project: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    from_settings = make_base(tmp_path / "from-settings")
    agent_change(from_settings, "delete_contact")
    untouched = base_files(from_settings)
    configure(project, base=str(from_settings))
    given = make_base(tmp_path / "given")
    before = base_files(given)
    subject = agent_change(given, "edit")

    code = main(["undo", "--base", str(given)])

    assert code == 0
    assert base_files(given) == before
    assert base_files(from_settings) == untouched
    assert subject in capsys.readouterr().out
    assert not (project / "data" / "base").exists()


@needs_git
@pytest.mark.parametrize("case", list(BASES))
def test_undo_without_base_takes_the_base_from_the_settings(
    tmp_path: Path, project: Path, home: Path, capsys: pytest.CaptureFixture[str], case: str
) -> None:
    base = make_base(base_from_settings(case, project, home, tmp_path))
    before = base_files(base)
    subject = agent_change(base, "edit")

    code = main(["undo"])

    assert code == 0
    assert base_files(base) == before
    assert subject in capsys.readouterr().out
    assert_no_other_bases(project, home, tmp_path, base)


# --- пустой `--base` ---------------------------------------------------------------------------


def make_foreign_repository(root: Path) -> Path:
    """Чужой git-репозиторий: один файл закоммичен его хозяином, другой ещё нет."""
    write(root / "report.md", "Quarterly report.\n")
    git(root, "init", "--quiet")
    git(root, "add", "--all")
    owner = ["-c", "user.name=Stranger", "-c", "user.email=stranger@example.invalid"]
    git(root, *owner, "commit", "--quiet", "--message", "Foreign commit")
    write(root / "draft.txt", "Not committed yet.\n")
    assert git(root, "status", "--porcelain").strip() == "?? draft.txt"
    return root


def make_base_with_a_change(root: Path) -> Path:
    """База с изменением агента, которое `undo` мог бы отменить."""
    make_base(root)
    agent_change(root, "edit")
    return root


def make_plain_directory(root: Path) -> Path:
    """Каталог без репозитория и без файлов."""
    root.mkdir(parents=True)
    return root


# Что лежит в текущем каталоге, когда команде задан пустой `--base`.
CURRENT_DIRECTORIES = {
    "foreign_repository": make_foreign_repository,
    "base_with_a_change_of_the_agent": make_base_with_a_change,
    "plain_directory": make_plain_directory,
}


def snapshot(root: Path) -> dict[str, Any]:
    """Всё, что команда могла бы создать или закоммитить в каталоге."""
    repository = (root / ".git").exists()
    return {
        "files": base_files(root),
        "repository": repository,
        # `rev-list` вместо `log`: в только что созданном репозитории без коммитов он не падает.
        "commits": git(root, "rev-list", "--all").splitlines() if repository else [],
        "status": git(root, "status", "--porcelain") if repository else "",
    }


@needs_git
@pytest.mark.parametrize("place", list(CURRENT_DIRECTORIES))
@pytest.mark.parametrize("name", ["chat", "undo", "import"])
def test_empty_base_is_refused_and_nothing_happens_in_the_current_directory(
    tmp_path: Path,
    project: Path,
    source: Path,
    connections: list[Any],
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    name: str,
    place: str,
) -> None:
    configure(project, endpoint=ENDPOINT, model=MODEL_NAME)
    current = CURRENT_DIRECTORIES[place](tmp_path / "elsewhere")
    monkeypatch.chdir(current)
    assert Path.cwd() == current
    before = snapshot(current)
    assert_command_exists(name, capsys)

    code = exit_code([*command(name, source), "--base", ""])

    assert code != 0
    printed = capsys.readouterr()
    # В путях временного каталога кириллицы нет: она — из сообщения.
    assert CYRILLIC.search(printed.err) is not None, printed.err
    assert_no_traceback(printed)
    assert snapshot(current) == before
    assert connections == []
