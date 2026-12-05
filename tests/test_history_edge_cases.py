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
    for variable in ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_AUTHOR_NAME"):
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
