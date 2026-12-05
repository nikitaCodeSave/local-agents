"""Крайние случаи истории Базы сверх приёмочных проверок тикета #11."""

import shutil
import subprocess
from datetime import date
from pathlib import Path

import pytest

from local_agents.contacts import contact_tools
from local_agents.history import History, HistoryError, tracked
from local_agents.toolkit import Toolbox

needs_git = pytest.mark.skipif(shutil.which("git") is None, reason="в системе нет git")

OWNER = ("-c", "user.name=Владелец", "-c", "user.email=owner@example.com")
SKELETON = "# Иванов Пётр\n\n## Контактные данные\n\n## Факты\n- Юрист.\n\n## Журнал\n"


@pytest.fixture(autouse=True)
def git_settings(tmp_path_factory: pytest.TempPathFactory, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Настройки git разработчика тестам не видны; файл глобальных настроек — пустой."""
    settings = tmp_path_factory.mktemp("git-settings") / "gitconfig"
    settings.write_bytes(b"")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(settings))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    for variable in (
        "GIT_AUTHOR_NAME",
        "GIT_AUTHOR_EMAIL",
        "GIT_COMMITTER_NAME",
        "GIT_COMMITTER_EMAIL",
        "GIT_DIR",
        "GIT_WORK_TREE",
        "GIT_INDEX_FILE",
    ):
        monkeypatch.delenv(variable, raising=False)
    return settings


@pytest.fixture
def root(tmp_path: Path) -> Path:
    folder = tmp_path / "base"
    folder.mkdir()
    return folder


def git(folder: Path, *arguments: str) -> str:
    done = subprocess.run(
        ["git", "-C", str(folder), "-c", "core.quotepath=false", *arguments],
        capture_output=True,
        check=False,
    )
    assert done.returncode == 0, done.stderr.decode("utf-8", errors="replace")
    return done.stdout.decode("utf-8")


def subject(folder: Path) -> str:
    return git(folder, "log", "-1", "--format=%s").strip()


def box(root: Path, history: History) -> Toolbox:
    return Toolbox(tracked(contact_tools(root, today=lambda: date(2026, 12, 5)), history))


def foreign_repository(folder: Path) -> Path:
    """Чужой репозиторий с одним коммитом владельца."""
    folder.mkdir(parents=True, exist_ok=True)
    git(folder, "init", "--quiet")
    (folder / "чужой.txt").write_text("чужое\n", encoding="utf-8")
    git(folder, "add", "--all")
    git(folder, *OWNER, "commit", "--quiet", "--message", "коммит владельца")
    return folder


@needs_git
def test_undo_restores_bytes_when_owner_settings_convert_line_endings(
    tmp_path: Path, root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`core.autocrlf` в `~/.gitconfig` владельца не меняет переводы строк в файлах Базы."""
    home = tmp_path / "home"
    home.mkdir()
    (home / ".gitconfig").write_text("[core]\n\tautocrlf = true\n", encoding="utf-8")
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.delenv("GIT_CONFIG_GLOBAL")
    history = History(root)
    file = root / "Иванов Пётр.md"
    file.write_bytes(SKELETON.encode("utf-8"))
    history.commit_manual_edits()
    file.unlink()
    assert history.record("delete_contact") is True

    history.undo()

    assert file.read_bytes() == SKELETON.encode("utf-8")


@needs_git
def test_subject_names_first_contacts_and_counts_the_rest(root: Path) -> None:
    for number in range(1, 11):
        (root / f"Контакт {number:02d}.md").write_text(SKELETON, encoding="utf-8")

    assert History(root).record("import") is True

    assert subject(root) == "import: Контакт 01, Контакт 02, Контакт 03 и ещё 7"


@needs_git
def test_subject_with_long_names_is_cut_to_200_characters(root: Path) -> None:
    for letter in "абв":
        (root / f"{letter * 100}.md").write_text(SKELETON, encoding="utf-8")

    assert History(root).record("import") is True

    assert len(subject(root)) <= 200
    assert subject(root).startswith("import: " + "а" * 100)


def test_without_git_first_access_still_creates_base_directory(tmp_path: Path) -> None:
    """Каталог Базы нужен и без истории: иначе `create_contact` некуда писать."""
    root = tmp_path / "нет" / "base"
    history = History(root, git="no-such-git-program-for-local-agents-tests")

    result = box(root, history).call("create_contact", {"name": "Иванов Пётр"})

    assert not result.is_error, result.text
    assert (root / "Иванов Пётр.md").is_file()


@needs_git
def test_undo_of_change_that_owner_already_removed_moves_on(root: Path) -> None:
    """Агент завёл Контакт, владелец удалил файл руками: отмена засчитана, следующая идёт дальше."""
    history = History(root)
    tools = box(root, history)
    assert not tools.call("create_contact", {"name": "Иванов Пётр"}).is_error
    assert not tools.call("create_contact", {"name": "Смирнова Анна"}).is_error
    (root / "Смирнова Анна.md").unlink()

    assert "Смирнова Анна" in history.undo()
    assert "Иванов Пётр" in history.undo()

    assert not (root / "Иванов Пётр.md").exists()
    with pytest.raises(HistoryError):
        history.undo()


@needs_git
def test_broken_repository_of_base_does_not_send_commits_to_parent_repository(
    tmp_path: Path,
) -> None:
    """Пустой `.git` в Базе git за репозиторий не считает — и нашёл бы репозиторий выше."""
    parent = foreign_repository(tmp_path / "parent")
    root = parent / "base"
    (root / ".git").mkdir(parents=True)
    (root / "Иванов Пётр.md").write_text(SKELETON, encoding="utf-8")
    history = History(root, warn=lambda text: None)

    assert history.record("import") is False
    assert history.commit_manual_edits() is False

    assert git(parent, "rev-list", "--count", "HEAD").strip() == "1"
    assert git(parent, "diff", "--cached", "--name-only") == ""


@needs_git
def test_git_environment_of_caller_does_not_redirect_history(
    tmp_path: Path, root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`GIT_DIR` и `GIT_WORK_TREE` вызывающей программы указывают на чужой репозиторий."""
    other = foreign_repository(tmp_path / "other")
    monkeypatch.setenv("GIT_DIR", str(other / ".git"))
    monkeypatch.setenv("GIT_WORK_TREE", str(other))
    (root / "Иванов Пётр.md").write_text(SKELETON, encoding="utf-8")

    assert History(root).record("import") is True

    monkeypatch.delenv("GIT_DIR")
    monkeypatch.delenv("GIT_WORK_TREE")
    assert subject(root) == "import: Иванов Пётр"
    assert git(other, "rev-list", "--count", "HEAD").strip() == "1"


# --- найдено ревью ------------------------------------------------------------------------------


def owner_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Домашний каталог владельца со своими настройками git в `~/.config/git`."""
    home = tmp_path / "home"
    (home / ".config" / "git").mkdir(parents=True)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.delenv("XDG_CONFIG_HOME", raising=False)
    monkeypatch.delenv("GIT_CONFIG_GLOBAL")
    return home / ".config" / "git"


def revert_in_progress(folder: Path) -> bool:
    done = subprocess.run(
        ["git", "-C", str(folder), "rev-parse", "--verify", "--quiet", "REVERT_HEAD"],
        capture_output=True,
        check=False,
    )
    return done.returncode == 0


@needs_git
def test_owner_ignore_file_does_not_hide_contacts_from_history(
    tmp_path: Path, root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`~/.config/git/ignore` владельца не прячет файлы Базы от истории."""
    (owner_home(tmp_path, monkeypatch) / "ignore").write_text("TODO*\n", encoding="utf-8")
    (root / "TODO Иванов.md").write_text(SKELETON, encoding="utf-8")

    assert History(root).record("import") is True

    assert git(root, "status", "--porcelain") == ""
    assert subject(root) == "import: TODO Иванов"


@needs_git
def test_owner_attributes_file_does_not_change_bytes_on_undo(
    tmp_path: Path, root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`~/.config/git/attributes` владельца не меняет переводы строк при отмене."""
    attributes = owner_home(tmp_path, monkeypatch) / "attributes"
    attributes.write_text("*.md text eol=crlf\n", encoding="utf-8")
    history = History(root)
    file = root / "Иванов Пётр.md"
    file.write_bytes(SKELETON.encode("utf-8"))
    history.commit_manual_edits()
    file.unlink()
    assert history.record("delete_contact") is True

    history.undo()

    assert file.read_bytes() == SKELETON.encode("utf-8")


@needs_git
def test_relative_root_keeps_history_in_base_directory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    (tmp_path / "base").mkdir()
    (tmp_path / "base" / "Иванов Пётр.md").write_text(SKELETON, encoding="utf-8")

    assert History("base").record("import") is True

    assert (tmp_path / "base" / ".git").is_dir()
    assert not (tmp_path / "base" / "base").exists()
    assert subject(tmp_path / "base") == "import: Иванов Пётр"


@needs_git
def test_agent_change_whose_commit_failed_is_still_undone_as_agent_change(root: Path) -> None:
    """Коммит изменения агента не прошёл — позже оно записано как изменение агента."""
    history = History(root, warn=lambda text: None)
    tools = box(root, history)
    assert not tools.call("create_contact", {"name": "Первый Контакт"}).is_error
    lock = root / ".git" / "index.lock"
    lock.write_bytes(b"")
    assert not tools.call("create_contact", {"name": "Второй Контакт"}).is_error
    lock.unlink()
    assert not tools.call("create_contact", {"name": "Третий Контакт"}).is_error

    assert "Третий Контакт" in history.undo()
    assert "Второй Контакт" in history.undo()

    assert sorted(path.name for path in root.glob("*.md")) == ["Первый Контакт.md"]


@needs_git
def test_undo_conflict_is_rolled_back_when_repository_lives_outside_base(
    tmp_path: Path, root: Path
) -> None:
    """`.git` Базы — файл-ссылка на каталог репозитория в другом месте."""
    git(root, "init", "--quiet", f"--separate-git-dir={tmp_path / 'store'}")
    history = History(root)
    file = root / "Иванов Пётр.md"
    file.write_text(SKELETON, encoding="utf-8")
    history.commit_manual_edits()
    file.write_text(SKELETON.replace("Юрист", "Нотариус"), encoding="utf-8")
    assert history.record("edit") is True
    owner_text = SKELETON.replace("Юрист", "Судья").encode("utf-8")
    file.write_bytes(owner_text)

    with pytest.raises(HistoryError):
        history.undo()

    assert file.read_bytes() == owner_text
    assert git(root, "status", "--porcelain") == ""
    assert not revert_in_progress(root)


@needs_git
def test_git_failure_in_the_middle_of_undo_leaves_files_untouched(
    tmp_path: Path, root: Path
) -> None:
    """Отмена уже вернула файлы, но её коммит не прошёл: файлы возвращаются в прежний вид."""
    marker = tmp_path / "commit-fails"
    program = tmp_path / "git-that-may-fail"
    program.write_text(
        "#!/bin/sh\n"
        f'if [ -e "{marker}" ]; then\n'
        '  for argument in "$@"; do [ "$argument" = commit ] && exit 1; done\n'
        "fi\n"
        'exec git "$@"\n',
        encoding="utf-8",
    )
    program.chmod(0o755)
    history = History(root, git=str(program))
    file = root / "Иванов Пётр.md"
    file.write_text(SKELETON, encoding="utf-8")
    history.commit_manual_edits()
    agent_text = SKELETON.replace("Юрист", "Нотариус").encode("utf-8")
    file.write_bytes(agent_text)
    assert history.record("edit") is True
    marker.write_bytes(b"")

    with pytest.raises(HistoryError):
        history.undo()

    assert file.read_bytes() == agent_text
    assert git(root, "status", "--porcelain") == ""
    assert not revert_in_progress(root)
    marker.unlink()
    assert history.undo() == "edit: Иванов Пётр"
    assert file.read_bytes() == SKELETON.encode("utf-8")


@needs_git
def test_label_with_control_characters_does_not_raise(root: Path) -> None:
    (root / "Иванов Пётр.md").write_text(SKELETON, encoding="utf-8")

    assert History(root).record("imp\0ort\nвторая строка") is True

    assert "\n" not in subject(root)
    assert subject(root).endswith(": Иванов Пётр")


@needs_git
def test_owner_commit_with_unusual_message_does_not_break_undo(root: Path) -> None:
    """Разделитель записей в сообщении коммита владельца разбору истории не мешает."""
    history = History(root)
    file = root / "Иванов Пётр.md"
    file.write_text(SKELETON, encoding="utf-8")
    assert history.record("create_contact") is True
    (root / "заметка.txt").write_text("x\n", encoding="utf-8")
    git(root, "add", "--all")
    git(root, *OWNER, "commit", "--quiet", "--message", "тема\x1eхвост\n\nтело\x1e x: y")

    assert history.undo() == "create_contact: Иванов Пётр"
    assert not file.exists()


@needs_git
def test_agent_change_interrupted_at_its_commit_is_still_undone_as_agent_change(
    root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Ctrl+C пришёлся на запись коммита: изменение позже записано как Изменение агента."""
    history = History(root)
    tools = box(root, history)
    assert not tools.call("create_contact", {"name": "Первый Контакт"}).is_error
    real_run = subprocess.run

    def interrupted_commit(command: list[str], **options: object) -> object:
        if "commit" in command:
            monkeypatch.setattr(subprocess, "run", real_run)
            raise KeyboardInterrupt
        return real_run(command, **options)  # type: ignore[call-overload]

    monkeypatch.setattr(subprocess, "run", interrupted_commit)
    with pytest.raises(KeyboardInterrupt):
        tools.call("create_contact", {"name": "Второй Контакт"})
    assert not tools.call("create_contact", {"name": "Третий Контакт"}).is_error

    assert "Третий Контакт" in history.undo()
    assert "Второй Контакт" in history.undo()

    assert sorted(path.name for path in root.glob("*.md")) == ["Первый Контакт.md"]
