"""Приёмочные тесты истории Базы (`local_agents.history`) — тикет #11.

История проверяется так, как ею пользуются чат и команда `undo`: через `History`, `HistoryError`
и `tracked`, а её состояние читается командами git из тикета — `git rev-list --count HEAD`,
`git log --format=...`, `git status --porcelain`, `git show --name-only --format= <коммит>`.
Вид коммита (ручная правка, изменение агента, отмена) проверяется только поведением `undo()`.
Тексты для владельца проверяются по фактам (непустой текст, кириллица, имя tool и имя Контакта),
а не по формулировкам; содержимое файлов — побайтно. Каждый тест работает только внутри
`tmp_path` и не видит настроек git разработчика.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
from collections.abc import Callable, Iterable
from datetime import date
from pathlib import Path
from typing import Any

import pytest

from local_agents.contacts import contact_tools
from local_agents.history import History, HistoryError, tracked
from local_agents.toolkit import Tool, Toolbox

needs_git = pytest.mark.skipif(shutil.which("git") is None, reason="в системе нет git")

# Подставная дата для `add_journal_entry`.
TODAY = date(2026, 12, 5)

# Контакт «А» из тикета: его меняет агент.
NAME = "Иванов Пётр"
FILE = "Иванов Пётр.md"

# Контакт «Б» из тикета: его правит владелец.
OTHER_NAME = "Смирнова Анна"
OTHER_FILE = "Смирнова Анна.md"

# Контакт, которого в Базе ещё нет.
NEW_NAME = "Кузнецов Олег"
NEW_FILE = "Кузнецов Олег.md"

FACT = "Работает юристом."
AGENT_FACT = "Работает нотариусом."
OWNER_FACT = "Работает судьёй."

# Имя программы git, которой нет; тесты берут его через фикстуру `missing_git`.
MISSING_GIT = "no-such-git-program-for-local-agents-tests"

# Имя и почта, под которыми владелец коммитит своим git.
OWNER = ("-c", "user.name=Владелец", "-c", "user.email=owner@example.com")

# Переменные окружения, через которые git разработчика мог бы повлиять на историю.
DEVELOPER_GIT_VARIABLES = (
    "GIT_AUTHOR_NAME",
    "GIT_AUTHOR_EMAIL",
    "GIT_COMMITTER_NAME",
    "GIT_COMMITTER_EMAIL",
    "GIT_DIR",
    "GIT_WORK_TREE",
)

# Успешные вызовы четырёх пишущих tools: имя tool -> (аргументы, имя затронутого Контакта).
WRITING_CALLS: dict[str, tuple[dict[str, Any], str]] = {
    "create_contact": ({"name": NEW_NAME, "facts": ["Сосед по даче."]}, NEW_NAME),
    "edit": ({"path": FILE, "old_string": FACT, "new_string": AGENT_FACT}, NAME),
    "add_journal_entry": ({"path": FILE, "text": "Созвонились, обсудили договор."}, NAME),
    "delete_contact": ({"path": FILE}, NAME),
}

# Успешные вызовы трёх читающих tools.
READING_CALLS: dict[str, dict[str, Any]] = {
    "read": {"path": FILE},
    "grep": {"pattern": "юрист"},
    "glob": {"pattern": "*.md"},
}

# Вызовы, которые кончаются ошибкой: случай -> (имя tool, аргументы).
FAILING_CALLS: dict[str, tuple[str, dict[str, Any]]] = {
    "namesake_without_clarification": ("create_contact", {"name": NAME}),
    "edit_fragment_not_found": (
        "edit",
        {"path": FILE, "old_string": "такого текста в файле нет", "new_string": AGENT_FACT},
    ),
}

CYRILLIC = re.compile("[а-яё]", re.IGNORECASE)


# --- помощники ---------------------------------------------------------------------------------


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
    """Все файлы Базы с содержимым в байтах; каталог `.git` в снимок не входит.

    Равенство двух снимков значит: ни один файл не появился, не пропал и не изменился.
    """
    found: dict[str, bytes] = {}
    for folder, folders, names in os.walk(root):
        if Path(folder) == root and ".git" in folders:
            folders.remove(".git")
        for name in names:
            path = Path(folder, name)
            found[path.relative_to(root).as_posix()] = path.read_bytes()
    return found


def run_git(root: Path, *arguments: str) -> subprocess.CompletedProcess[bytes]:
    """Служебная команда git в каталоге `root`; имена файлов в выводе — как есть, без кодов."""
    return subprocess.run(
        ["git", "-C", str(root), "-c", "core.quotepath=false", *arguments],
        capture_output=True,
        check=False,
    )


def git(root: Path, *arguments: str) -> str:
    """Вывод служебной команды git; её сбой роняет тест."""
    done = run_git(root, *arguments)
    assert done.returncode == 0, done.stderr.decode("utf-8", errors="replace")
    return done.stdout.decode("utf-8")


def commit_count(root: Path) -> int:
    """Число коммитов — `git rev-list --count HEAD`; в репозитории без единого коммита — 0."""
    done = run_git(root, "rev-list", "--count", "HEAD")
    if done.returncode != 0:
        # В пустом репозитории `HEAD` ещё ни на что не указывает. Каталог, который вовсе не
        # репозиторий, за пустой репозиторий не сойдёт: команда ниже в нём падает.
        assert git(root, "rev-list", "--count", "--all").strip() == "0"
        return 0
    return int(done.stdout)


def commits(root: Path) -> list[str]:
    """Хеши коммитов, от нового к старому."""
    return git(root, "log", "--format=%H").splitlines()


def subjects(root: Path) -> list[str]:
    """Темы коммитов, от нового к старому."""
    return git(root, "log", "--format=%s").splitlines()


def authors(root: Path) -> list[str]:
    """Авторы коммитов, от нового к старому."""
    return git(root, "log", "--format=%an").splitlines()


def status(root: Path) -> str:
    """Вывод `git status --porcelain`; пустой — каталог чист."""
    return git(root, "status", "--porcelain")


def files_in_commit(root: Path, commit: str = "HEAD") -> list[str]:
    """Файлы, которые называет `git show --name-only --format= <коммит>`."""
    shown = git(root, "show", "--name-only", "--format=", commit)
    return sorted(line for line in shown.splitlines() if line)


def owner_commit(root: Path, subject: str) -> None:
    """Владелец коммитит всё, что изменено в каталоге, своим git и под своим именем."""
    git(root, "add", "--all")
    git(root, *OWNER, "commit", "--quiet", "--message", subject)


def plain_box(root: Path) -> Toolbox:
    """Реестр без истории."""
    return Toolbox(contact_tools(root, today=lambda: TODAY))


def history_box(root: Path, history: Any) -> Toolbox:
    """Реестр с историей — так его соберёт чат."""
    return Toolbox(tracked(contact_tools(root, today=lambda: TODAY), history))


def lines_from_git_directory(text: str) -> list[str]:
    """Строки результата поиска, путь в которых начинается с `.git`."""
    return [line for line in text.splitlines() if line.startswith(".git")]


def assert_text_for_owner(text: str) -> None:
    """Текст для владельца: непустой и с кириллицей."""
    assert text.strip() != ""
    assert CYRILLIC.search(text) is not None, text


def make_commits_of_three_kinds(root: Path) -> None:
    """Коммит ручных правок, коммит изменения агента и коммит отмены — все три проходят."""
    history = History(root)
    write(root / FILE, contact(NAME))
    assert history.commit_manual_edits() is True
    write(root / FILE, contact(NAME, fact=AGENT_FACT))
    assert history.record("note") is True
    history.undo()
    assert commit_count(root) == 3


# --- фикстуры ----------------------------------------------------------------------------------


@pytest.fixture(autouse=True)
def git_settings(tmp_path_factory: pytest.TempPathFactory, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Изоляция от настроек git разработчика — для каждого теста.

    Возвращает файл глобальных настроек git: он пуст и лежит в своём временном каталоге, отдельно
    от каталога Базы. Тесты раздела «Настройки git владельца» пишут в него настройки владельца.
    """
    settings = tmp_path_factory.mktemp("git-settings") / "gitconfig"
    settings.write_bytes(b"")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(settings))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    for variable in DEVELOPER_GIT_VARIABLES:
        monkeypatch.delenv(variable, raising=False)
    return settings


@pytest.fixture
def root(tmp_path: Path) -> Path:
    """Пустой каталог Базы; репозитория в нём нет."""
    directory = tmp_path / "base"
    directory.mkdir()
    return directory


@pytest.fixture
def base(root: Path) -> Path:
    """База после запуска чата: два Контакта, история с одним коммитом ручных правок."""
    write(root / FILE, contact(NAME))
    write(root / OTHER_FILE, contact(OTHER_NAME))
    assert History(root).commit_manual_edits() is True
    return root


@pytest.fixture
def twin(tmp_path: Path) -> Path:
    """Такая же База, как `base`, но без истории — для сравнения результатов вызовов."""
    directory = tmp_path / "twin"
    write(directory / FILE, contact(NAME))
    write(directory / OTHER_FILE, contact(OTHER_NAME))
    return directory


@pytest.fixture
def missing_git() -> str:
    """Имя программы git, которой в системе точно нет, — для тестов «без git»."""
    assert shutil.which(MISSING_GIT) is None
    return MISSING_GIT


@pytest.fixture
def broken(root: Path) -> Path:
    """База, в которой git не работает: на месте `.git` лежит файл с мусором."""
    write(root / FILE, contact(NAME))
    (root / ".git").write_bytes(b"\x00\xff garbage, not a git directory\n")
    return root


# --- первое обращение --------------------------------------------------------------------------


@pytest.mark.parametrize("as_root", [str, Path], ids=["str", "Path"])
def test_constructor_does_not_touch_disk(
    tmp_path: Path, as_root: Callable[[Path], str | Path]
) -> None:
    root = tmp_path / "base"

    History(as_root(root))

    assert not root.exists()
    assert os.listdir(tmp_path) == []


@needs_git
def test_first_commit_manual_edits_creates_directory_and_empty_repository(tmp_path: Path) -> None:
    """Каталога Базы нет: появляются каталог и репозиторий, коммитить нечего."""
    root = tmp_path / "base"

    assert History(root).commit_manual_edits() is False

    assert (root / ".git").is_dir()
    assert commit_count(root) == 0


@needs_git
@pytest.mark.parametrize("operation", ["record", "undo"])
def test_first_access_by_any_operation_creates_directory_and_repository(
    tmp_path: Path, operation: str
) -> None:
    """Первым обращением может быть и `record`, и `undo`: каталог и репозиторий появляются."""
    root = tmp_path / "base"
    history = History(root)

    if operation == "record":
        assert history.record("note") is False
    else:
        with pytest.raises(HistoryError):
            history.undo()

    assert (root / ".git").is_dir()
    assert commit_count(root) == 0


@needs_git
def test_first_commit_manual_edits_commits_files_of_existing_directory(root: Path) -> None:
    """Каталог с файлами, но без `.git`: репозиторий создаётся, файлы попадают в один коммит."""
    write(root / FILE, contact(NAME))
    write(root / OTHER_FILE, contact(OTHER_NAME))

    assert History(root).commit_manual_edits() is True

    assert (root / ".git").is_dir()
    assert commit_count(root) == 1
    assert status(root) == ""


@needs_git
def test_existing_repository_of_owner_is_used_as_is(root: Path) -> None:
    """Владелец сам сделал `git init` и два коммита: они на месте, новый коммит — поверх них."""
    git(root, "init", "--quiet")
    write(root / FILE, contact(NAME))
    owner_commit(root, "первый коммит владельца")
    write(root / OTHER_FILE, contact(OTHER_NAME))
    owner_commit(root, "второй коммит владельца")
    owner_commits = commits(root)
    assert len(owner_commits) == 2

    write(root / NEW_FILE, contact(NEW_NAME))
    assert History(root).commit_manual_edits() is True

    after = commits(root)
    assert len(after) == 3
    assert after[1:] == owner_commits
    assert files_in_commit(root) == [NEW_FILE]


@needs_git
def test_base_inside_foreign_repository_gets_its_own_repository(tmp_path: Path) -> None:
    """У родительского каталога свой `.git`: история Базы в него не пишет."""
    parent = tmp_path / "foreign"
    write(parent / "README.md", "чужой проект\n")
    git(parent, "init", "--quiet")
    owner_commit(parent, "коммит чужого проекта")
    parent_commits = commits(parent)
    root = parent / "base"
    write(root / FILE, contact(NAME))

    assert History(root).commit_manual_edits() is True

    assert (root / ".git").is_dir()
    assert commits(parent) == parent_commits
    assert commit_count(root) == 1
    assert files_in_commit(root) == [FILE]


@needs_git
@pytest.mark.parametrize("as_root", [str, Path], ids=["str", "Path"])
def test_root_is_accepted_as_str_and_as_path(
    root: Path, as_root: Callable[[Path], str | Path]
) -> None:
    write(root / FILE, contact(NAME))

    assert History(as_root(root)).commit_manual_edits() is True

    assert commit_count(root) == 1
    assert status(root) == ""


# --- `commit_manual_edits` ---------------------------------------------------------------------


@needs_git
def test_commit_manual_edits_commits_new_changed_and_deleted_files(base: Path) -> None:
    write(base / NEW_FILE, contact(NEW_NAME, fact="Сосед по даче."))
    write(base / FILE, contact(NAME, fact=OWNER_FACT))
    (base / OTHER_FILE).unlink()
    before = commit_count(base)

    assert History(base).commit_manual_edits() is True

    assert commit_count(base) == before + 1
    assert status(base) == ""


@needs_git
def test_commit_manual_edits_without_changes_returns_false(base: Path) -> None:
    before = commit_count(base)

    assert History(base).commit_manual_edits() is False

    assert commit_count(base) == before


@needs_git
def test_commit_manual_edits_commits_files_with_cyrillic_and_spaces_in_names(base: Path) -> None:
    names = ["Иванов Пётр Сергеевич.md", "Смирнова Анна (юрист из Казани).md"]
    for name in names:
        write(base / name, contact(name.removesuffix(".md")))

    assert History(base).commit_manual_edits() is True

    assert files_in_commit(base) == sorted(names)


@needs_git
def test_manual_edits_commit_is_not_an_agent_change(base: Path) -> None:
    """После коммита ручных правок отменять нечего: `undo()` отказывает, файлы те же."""
    history = History(base)
    write(base / FILE, contact(NAME, fact=OWNER_FACT))
    assert history.commit_manual_edits() is True
    files = base_files(base)

    with pytest.raises(HistoryError):
        history.undo()

    assert base_files(base) == files


# --- `record` ----------------------------------------------------------------------------------


@needs_git
def test_record_commits_changes_with_label_and_contact_name_in_subject(base: Path) -> None:
    """Имя Контакта в теме — имя изменённого файла без `.md`; тема — `<label>: <Контакты>`."""
    write(base / FILE, contact(NAME, fact=AGENT_FACT))
    before = commit_count(base)

    assert History(base).record("import") is True

    assert commit_count(base) == before + 1
    assert status(base) == ""
    subject = subjects(base)[0]
    assert "import" in subject
    assert NAME in subject
    assert FILE not in subject
    assert subject.startswith("import: ")


@needs_git
def test_record_without_changes_returns_false(base: Path) -> None:
    before = commit_count(base)

    assert History(base).record("import") is False

    assert commit_count(base) == before


@needs_git
def test_record_of_fifty_files_makes_one_commit_with_short_subject(base: Path) -> None:
    """Одних имён пятидесяти Контактов больше 200 символов — тема всё равно не длиннее 200."""
    for number in range(1, 51):
        name = f"Контакт номер {number:02d}"
        write(base / f"{name}.md", contact(name))
    before = commit_count(base)

    assert History(base).record("import") is True

    assert commit_count(base) == before + 1
    assert status(base) == ""
    subject = subjects(base)[0]
    assert len(subject) <= 200
    assert "import" in subject


@needs_git
def test_record_commit_is_an_agent_change_undone_as_a_whole(base: Path) -> None:
    """Одно изменение агента затронуло три файла: изменён, удалён, создан — отмена вернёт все."""
    history = History(base)
    files = base_files(base)
    write(base / FILE, contact(NAME, fact=AGENT_FACT))
    (base / OTHER_FILE).unlink()
    write(base / NEW_FILE, contact(NEW_NAME, fact="Сосед по даче."))
    assert history.record("import") is True

    history.undo()

    assert base_files(base) == files


# --- `tracked` ---------------------------------------------------------------------------------


@pytest.mark.parametrize("as_iterable", [list, iter], ids=["list", "iterator"])
def test_tracked_returns_same_tools_in_same_order(
    root: Path, as_iterable: Callable[[list[Tool]], Iterable[Tool]]
) -> None:
    """Столько же tools с теми же `name`, `description`, `parameters` в том же порядке."""
    tools = contact_tools(root, today=lambda: TODAY)

    wrapped = tracked(as_iterable(tools), History(root))

    assert isinstance(wrapped, list)
    assert len(wrapped) == 7
    assert [(tool.name, tool.description, tool.parameters) for tool in wrapped] == [
        (tool.name, tool.description, tool.parameters) for tool in tools
    ]


@needs_git
@pytest.mark.parametrize("tool", list(WRITING_CALLS))
def test_writing_tool_call_leaves_exactly_one_commit(base: Path, tool: str) -> None:
    """Один новый коммит, каталог чист, тема называет tool и Контакт."""
    arguments, contact_name = WRITING_CALLS[tool]
    box = history_box(base, History(base))
    before = commit_count(base)

    result = box.call(tool, arguments)

    assert not result.is_error, result.text
    assert commit_count(base) == before + 1
    assert status(base) == ""
    subject = subjects(base)[0]
    assert tool in subject
    assert contact_name in subject


@needs_git
@pytest.mark.parametrize("tool", [*WRITING_CALLS, *READING_CALLS])
def test_result_of_tracked_call_equals_result_without_history(
    base: Path, twin: Path, tool: str
) -> None:
    """`is_error` и текст — те же, что у такого же вызова реестра без истории на такой же Базе."""
    arguments = WRITING_CALLS[tool][0] if tool in WRITING_CALLS else READING_CALLS[tool]
    expected = plain_box(twin).call(tool, arguments)
    assert not expected.is_error, expected.text

    result = history_box(base, History(base)).call(tool, arguments)

    assert (result.is_error, result.text) == (expected.is_error, expected.text)


@needs_git
@pytest.mark.parametrize("tool", list(READING_CALLS))
def test_reading_tool_call_leaves_no_commit(base: Path, tool: str) -> None:
    box = history_box(base, History(base))
    before = commit_count(base)

    result = box.call(tool, READING_CALLS[tool])

    assert not result.is_error, result.text
    assert commit_count(base) == before


@needs_git
@pytest.mark.parametrize("case", list(FAILING_CALLS))
def test_failed_tool_call_leaves_no_commit_and_returns_same_error(
    base: Path, twin: Path, case: str
) -> None:
    """Ошибка — тот же `ToolResult` с `is_error=True`, что у реестра без истории."""
    tool, arguments = FAILING_CALLS[case]
    expected = plain_box(twin).call(tool, arguments)
    box = history_box(base, History(base))
    before = commit_count(base)

    result = box.call(tool, arguments)

    assert result.is_error
    assert result == expected
    assert commit_count(base) == before


@needs_git
def test_manual_edit_made_before_tool_call_gets_its_own_commit(base: Path) -> None:
    """Владелец изменил «Б», затем агент изменил «А»: два коммита, в каждом — свой файл."""
    box = history_box(base, History(base))
    before = commit_count(base)
    write(base / OTHER_FILE, contact(OTHER_NAME, fact=OWNER_FACT))

    result = box.call("add_journal_entry", WRITING_CALLS["add_journal_entry"][0])

    assert not result.is_error, result.text
    assert commit_count(base) == before + 2
    assert files_in_commit(base, "HEAD") == [FILE]
    assert files_in_commit(base, "HEAD~1") == [OTHER_FILE]


@needs_git
def test_first_create_contact_creates_directory_repository_file_and_commit(tmp_path: Path) -> None:
    """Базы и репозитория ещё нет: всё появляется при первом вызове tool."""
    root = tmp_path / "base"
    box = history_box(root, History(root))

    result = box.call("create_contact", {"name": NAME})

    assert not result.is_error, result.text
    assert (root / ".git").is_dir()
    assert (root / FILE).is_file()
    assert commit_count(root) == 1
    assert files_in_commit(root) == [FILE]


@needs_git
def test_search_tools_do_not_show_git_directory(base: Path) -> None:
    """После нескольких коммитов `glob` и `grep` не выдают путей, начинающихся с `.git`."""
    box = history_box(base, History(base))
    assert not box.call("create_contact", {"name": NEW_NAME}).is_error
    assert not box.call("add_journal_entry", WRITING_CALLS["add_journal_entry"][0]).is_error
    surname = NEW_NAME.split()[0]
    created = next(subject for subject in subjects(base) if "create_contact" in subject)
    assert surname in created

    listed = box.call("glob", {"pattern": "**"})
    by_tool_name = box.call("grep", {"pattern": "create_contact"})
    by_surname = box.call("grep", {"pattern": surname})

    assert not listed.is_error, listed.text
    assert NEW_FILE in listed.text.splitlines()
    assert lines_from_git_directory(listed.text) == []
    assert not by_tool_name.is_error, by_tool_name.text
    assert lines_from_git_directory(by_tool_name.text) == []
    assert not by_surname.is_error, by_surname.text
    assert any(line.startswith(f"{NEW_FILE}:") for line in by_surname.text.splitlines())
    assert lines_from_git_directory(by_surname.text) == []


# --- `undo` ------------------------------------------------------------------------------------


@needs_git
def test_undo_after_create_contact_removes_file_and_names_tool_and_contact(base: Path) -> None:
    """Отменяет новый объект `History` — так работает команда `undo`."""
    result = history_box(base, History(base)).call("create_contact", {"name": NEW_NAME})
    assert not result.is_error, result.text
    assert (base / NEW_FILE).is_file()

    undone = History(base).undo()

    assert not (base / NEW_FILE).exists()
    assert "create_contact" in undone
    assert NEW_NAME in undone


@needs_git
@pytest.mark.parametrize("tool", ["edit", "add_journal_entry", "delete_contact"])
def test_undo_restores_file_byte_for_byte(base: Path, tool: str) -> None:
    """После отмены файл Контакта побайтно такой же, как до вызова tool."""
    history = History(base)
    target = base / FILE
    original = target.read_bytes()
    result = history_box(base, history).call(tool, WRITING_CALLS[tool][0])
    assert not result.is_error, result.text
    assert not target.exists() or target.read_bytes() != original

    history.undo()

    assert target.is_file()
    assert target.read_bytes() == original


@needs_git
def test_undo_returns_subject_of_undone_commit(base: Path) -> None:
    history = History(base)
    result = history_box(base, history).call("edit", WRITING_CALLS["edit"][0])
    assert not result.is_error, result.text
    subject = subjects(base)[0]

    assert history.undo() == subject


@needs_git
def test_undo_is_a_new_commit_on_top_of_history(base: Path) -> None:
    """Число коммитов выросло на один, прежние коммиты на месте, каталог чист."""
    history = History(base)
    result = history_box(base, history).call("edit", WRITING_CALLS["edit"][0])
    assert not result.is_error, result.text
    before = commits(base)

    history.undo()

    after = commits(base)
    assert len(after) == len(before) + 1
    assert after[1:] == before
    assert status(base) == ""


@needs_git
def test_two_undos_go_back_through_two_agent_changes_and_third_refuses(base: Path) -> None:
    """Первая отмена снимает более позднее изменение, вторая — более раннее, третьей нечего."""
    history = History(base)
    box = history_box(base, history)
    at_start = base_files(base)
    assert not box.call("create_contact", {"name": NEW_NAME}).is_error
    after_first_change = base_files(base)
    assert not box.call("add_journal_entry", WRITING_CALLS["add_journal_entry"][0]).is_error
    assert base_files(base) != after_first_change

    history.undo()
    assert base_files(base) == after_first_change
    history.undo()
    assert base_files(base) == at_start

    count = commit_count(base)
    with pytest.raises(HistoryError):
        history.undo()
    assert base_files(base) == at_start
    assert commit_count(base) == count


@needs_git
def test_second_undo_of_single_change_refuses_and_does_not_bring_change_back(base: Path) -> None:
    history = History(base)
    at_start = base_files(base)
    result = history_box(base, history).call("edit", WRITING_CALLS["edit"][0])
    assert not result.is_error, result.text
    history.undo()
    assert base_files(base) == at_start

    with pytest.raises(HistoryError):
        history.undo()

    assert base_files(base) == at_start


@needs_git
@pytest.mark.parametrize("manual_commits", [0, 2], ids=["empty_repository", "manual_edits_only"])
def test_undo_without_agent_changes_refuses(root: Path, manual_commits: int) -> None:
    """Истории нет вовсе или в ней только ручные правки — `HistoryError` с текстом для владельца."""
    history = History(root)
    assert history.commit_manual_edits() is False
    for number in range(manual_commits):
        write(root / FILE, contact(NAME, fact=f"Факт номер {number}."))
        assert history.commit_manual_edits() is True

    with pytest.raises(HistoryError) as refusal:
        history.undo()

    assert commit_count(root) == manual_commits
    assert_text_for_owner(str(refusal.value))


@needs_git
def test_undo_skips_manual_edits_committed_after_agent_change(base: Path) -> None:
    """Агент изменил «А», владелец — «Б» (закоммичено): «А» прежний, «Б» с правкой владельца."""
    history = History(base)
    original = (base / FILE).read_bytes()
    result = history_box(base, history).call("edit", WRITING_CALLS["edit"][0])
    assert not result.is_error, result.text
    owner_text = contact(OTHER_NAME, fact=OWNER_FACT).encode("utf-8")
    (base / OTHER_FILE).write_bytes(owner_text)
    assert history.commit_manual_edits() is True

    history.undo()

    assert (base / FILE).read_bytes() == original
    assert (base / OTHER_FILE).read_bytes() == owner_text


@needs_git
def test_undo_keeps_manual_edit_that_is_not_committed_yet(base: Path) -> None:
    """Владелец изменил «Б», и сразу вызван `undo()`: правка не теряется, каталог чист."""
    history = History(base)
    original = (base / FILE).read_bytes()
    result = history_box(base, history).call("edit", WRITING_CALLS["edit"][0])
    assert not result.is_error, result.text
    owner_text = contact(OTHER_NAME, fact=OWNER_FACT).encode("utf-8")
    (base / OTHER_FILE).write_bytes(owner_text)

    history.undo()

    assert (base / FILE).read_bytes() == original
    assert (base / OTHER_FILE).read_bytes() == owner_text
    assert status(base) == ""


@needs_git
def test_undo_skips_commit_made_by_owner_with_own_git(base: Path) -> None:
    """Коммит владельца после изменения агента остаётся, отменяется изменение агента."""
    history = History(base)
    original = (base / FILE).read_bytes()
    result = history_box(base, history).call("edit", WRITING_CALLS["edit"][0])
    assert not result.is_error, result.text
    owner_text = contact(OTHER_NAME, fact=OWNER_FACT).encode("utf-8")
    (base / OTHER_FILE).write_bytes(owner_text)
    owner_commit(base, "правка владельца своим git")

    history.undo()

    assert (base / FILE).read_bytes() == original
    assert (base / OTHER_FILE).read_bytes() == owner_text


@needs_git
@pytest.mark.parametrize("committed", [False, True], ids=["owner_edit_pending", "owner_edit_saved"])
def test_undo_refuses_on_conflict_and_leaves_file_as_owner_left_it(
    base: Path, committed: bool
) -> None:
    """Агент и затем владелец изменили одну строку «А»: отмена не применяется.

    Правка владельца на момент `undo()` либо ещё не закоммичена, либо уже закоммичена через
    `commit_manual_edits`; число коммитов считается до правки владельца.
    """
    history = History(base)
    result = history_box(base, history).call("edit", WRITING_CALLS["edit"][0])
    assert not result.is_error, result.text
    before = commit_count(base)
    owner_text = contact(NAME, fact=OWNER_FACT).encode("utf-8")
    (base / FILE).write_bytes(owner_text)
    if committed:
        assert history.commit_manual_edits() is True

    with pytest.raises(HistoryError) as refusal:
        history.undo()

    assert (base / FILE).read_bytes() == owner_text
    assert status(base) == ""
    assert not (base / ".git" / "REVERT_HEAD").exists()
    assert commit_count(base) <= before + 1
    assert_text_for_owner(str(refusal.value))


# --- настройки git владельца -------------------------------------------------------------------


@needs_git
@pytest.mark.parametrize(
    "settings",
    ["", "[user]\n\tuseConfigOnly = true\n"],
    ids=["empty_settings", "identity_only_from_settings"],
)
def test_commits_pass_without_user_name_and_email(
    root: Path, git_settings: Path, settings: str
) -> None:
    """В глобальных настройках нет `user.name` и `user.email`.

    Второй вариант запрещает git подставлять имя из учётной записи системы: без него коммит
    «без имени» на одних машинах проходит сам, на других нет.
    """
    git_settings.write_text(settings, encoding="utf-8")

    make_commits_of_three_kinds(root)


@needs_git
def test_commits_pass_with_commit_signing_enabled(
    root: Path, git_settings: Path, tmp_path: Path
) -> None:
    """`commit.gpgsign=true`; программа подписи — несуществующая, чтобы подпись точно не прошла."""
    git_settings.write_text(
        f"[commit]\n\tgpgsign = true\n[gpg]\n\tprogram = {tmp_path / 'no-such-gpg'}\n",
        encoding="utf-8",
    )

    make_commits_of_three_kinds(root)


@needs_git
def test_failing_pre_commit_hook_does_not_block_history_commits(root: Path) -> None:
    """Хук лежит в репозитории Базы, запускается и завершается с ошибкой."""
    assert History(root).commit_manual_edits() is False
    hook = root / ".git" / "hooks" / "pre-commit"
    hook.parent.mkdir(exist_ok=True)
    hook.write_text("#!/bin/sh\nexit 1\n", encoding="utf-8")
    hook.chmod(0o755)
    assert subprocess.run([str(hook)], check=False).returncode == 1

    make_commits_of_three_kinds(root)


@needs_git
@pytest.mark.parametrize(
    "settings",
    ["", "[user]\n\tname = Владелец\n\temail = owner@example.com\n"],
    ids=["no_owner_identity", "owner_identity_in_settings"],
)
def test_author_of_history_commits_is_local_agents(
    root: Path, git_settings: Path, settings: str
) -> None:
    """Автор всех трёх видов коммитов — `local-agents`, даже когда у владельца задано своё имя."""
    git_settings.write_text(settings, encoding="utf-8")

    make_commits_of_three_kinds(root)

    assert authors(root) == ["local-agents"] * 3


# --- без git и при сбое git --------------------------------------------------------------------


def test_without_git_commit_functions_return_false_and_make_no_repository(
    root: Path, missing_git: str
) -> None:
    history = History(root, git=missing_git, warn=lambda text: None)
    write(root / FILE, contact(NAME))

    assert history.commit_manual_edits() is False
    write(root / FILE, contact(NAME, fact=AGENT_FACT))
    assert history.record("note") is False

    assert not (root / ".git").exists()


def test_without_git_tracked_tools_work(root: Path, missing_git: str) -> None:
    history = History(root, git=missing_git, warn=lambda text: None)

    result = history_box(root, history).call("create_contact", {"name": NAME})

    assert not result.is_error, result.text
    assert (root / FILE).is_file()


def test_without_git_undo_raises_history_error(root: Path, missing_git: str) -> None:
    history = History(root, git=missing_git, warn=lambda text: None)

    with pytest.raises(HistoryError) as refusal:
        history.undo()

    assert_text_for_owner(str(refusal.value))


def test_without_git_warn_is_called_exactly_once_per_history_object(
    root: Path, missing_git: str
) -> None:
    """Семь операций подряд — одно предупреждение, непустое и с кириллицей."""
    warnings: list[str] = []
    history = History(root, git=missing_git, warn=warnings.append)
    box = history_box(root, history)

    history.commit_manual_edits()
    box.call("create_contact", {"name": NAME})
    history.record("note")
    box.call("add_journal_entry", {"path": FILE, "text": "Созвонились."})
    box.call("read", {"path": FILE})
    with pytest.raises(HistoryError):
        history.undo()
    history.commit_manual_edits()

    assert len(warnings) == 1
    assert_text_for_owner(warnings[0])


def test_without_git_and_without_warn_nothing_fails(root: Path, missing_git: str) -> None:
    """`warn` по умолчанию `None`: операции отвечают так же, как с `warn`."""
    history = History(root, git=missing_git)

    assert history.commit_manual_edits() is False
    result = history_box(root, history).call("create_contact", {"name": NAME})
    assert history.record("note") is False
    with pytest.raises(HistoryError):
        history.undo()

    assert not result.is_error, result.text
    assert (root / FILE).is_file()


@needs_git
def test_git_failure_does_not_break_writing_tool_call(broken: Path, tmp_path: Path) -> None:
    """Результат — как у реестра без истории на такой же Базе, файл изменён, `warn` вызван."""
    twin = shutil.copytree(broken, tmp_path / "twin")
    expected = plain_box(twin).call("edit", WRITING_CALLS["edit"][0])
    assert not expected.is_error, expected.text
    warnings: list[str] = []
    history = History(broken, warn=warnings.append)
    before = (broken / FILE).read_bytes()

    result = history_box(broken, history).call("edit", WRITING_CALLS["edit"][0])

    assert (result.is_error, result.text) == (expected.is_error, expected.text)
    assert (broken / FILE).read_bytes() != before
    assert (broken / FILE).read_bytes() == (twin / FILE).read_bytes()
    assert len(warnings) >= 1


@needs_git
def test_git_failure_makes_commit_functions_return_false(broken: Path) -> None:
    history = History(broken, warn=lambda text: None)

    assert history.commit_manual_edits() is False
    write(broken / FILE, contact(NAME, fact=AGENT_FACT))
    assert history.record("note") is False


@needs_git
def test_git_failure_makes_undo_raise_history_error(broken: Path) -> None:
    history = History(broken, warn=lambda text: None)

    with pytest.raises(HistoryError) as refusal:
        history.undo()

    assert_text_for_owner(str(refusal.value))
