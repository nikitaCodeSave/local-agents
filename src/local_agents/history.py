"""История изменений Базы: git в её каталоге, коммит на каждое изменение и отмена.

Каждое изменение агента — отдельный коммит; ручные правки владельца коммитятся отдельно, чтобы
отмена их не задела. Отмена — новый коммит, история только растёт. Настройки git владельца
на историю не влияют. Сбой истории не мешает работе с Базой: файл уже изменён, владелец
получает предупреждение. Тексты здесь адресованы владельцу и написаны по-русски.
"""

from __future__ import annotations

import os
import shutil
import subprocess
from collections.abc import Callable, Iterable
from dataclasses import dataclass, replace
from pathlib import Path

from local_agents.toolkit import Tool

_AUTHOR = "local-agents"
_MANUAL_LABEL = "Ручные правки"
_UNDO_LABEL = "Отмена"
# Вид коммита и отменённый им коммит хранятся строками в конце сообщения коммита.
_KIND_KEY = "Local-Agents-Kind"
_UNDOES_KEY = "Local-Agents-Undoes"
_CHANGE, _MANUAL, _UNDO = "change", "manual", "undo"

_SUBJECT_NAMES = 3
_SUBJECT_CHARS = 200
_GIT_TIMEOUT_SECONDS = 30


class HistoryError(Exception):
    """Отмена невозможна; текст адресован владельцу."""


class _GitFailure(Exception):
    """git не выполнил команду; текст — причина для владельца."""


@dataclass(frozen=True)
class _Commit:
    sha: str
    subject: str
    kind: str
    undoes: str


class History:
    """История изменений каталога Базы."""

    def __init__(
        self,
        root: str | Path,
        *,
        warn: Callable[[str], None] | None = None,
        git: str = "git",
    ) -> None:
        self._root = Path(root)
        self._warn = warn
        self._git = git
        self._last_warning = ""

    def commit_manual_edits(self) -> bool:
        """Коммитит всё изменённое в каталоге Базы как ручные правки владельца."""
        return self._commit_safely(_MANUAL_LABEL, _MANUAL)

    def record(self, label: str) -> bool:
        """Коммитит всё изменённое в каталоге Базы как одно изменение агента."""
        return self._commit_safely(label, _CHANGE)

    def undo(self) -> str:
        """Отменяет последнее ещё не отменённое изменение агента; возвращает тему его коммита."""
        try:
            if not self._ready():
                raise HistoryError(
                    "История изменений не ведётся: программа git не найдена. Отменять нечего."
                )
            # Незакоммиченные правки владельца сохраняются до отмены: она их не тронет.
            self._commit_changes(_MANUAL_LABEL, _MANUAL)
            target = self._last_agent_change()
            if target is None:
                raise HistoryError(
                    "Отменять нечего: в истории нет изменений агента, которые ещё не отменены."
                )
            try:
                self._run("revert", "--no-commit", target.sha)
            except _GitFailure:
                if not (self._root / ".git" / "REVERT_HEAD").exists():
                    raise  # отмена не начиналась: причина не в конфликте
                self._run("revert", "--abort")
                raise HistoryError(
                    f"Отменить «{target.subject}» автоматически нельзя: те же места файлов "
                    "менялись позже. Файлы оставлены как есть; прежний текст можно взять "
                    f"из истории: git show {target.sha[:12]}"
                ) from None
            self._commit(f"{_UNDO_LABEL}: {target.subject}", _UNDO, undoes=target.sha)
            return target.subject
        except _GitFailure as failure:
            raise HistoryError(f"История изменений недоступна: {failure}") from None

    # --- коммиты -----------------------------------------------------------------------

    def _commit_safely(self, label: str, kind: str) -> bool:
        """Коммит, сбой которого не выходит наружу: владелец получает предупреждение."""
        try:
            return self._ready() and self._commit_changes(label, kind)
        except _GitFailure as failure:
            self._warn_once(f"История изменений не записана: {failure}")
            return False

    def _commit_changes(self, label: str, kind: str) -> bool:
        """Коммитит всё изменённое с темой `<label>: <Контакты>`; `False`, если менять нечего."""
        changed = self._changed_files()
        if not changed:
            return False
        self._run("add", "--all")
        self._commit(_subject(label, changed), kind)
        return True

    def _commit(self, subject: str, kind: str, *, undoes: str = "") -> None:
        marks = f"{_KIND_KEY}: {kind}"
        if undoes:
            marks += f"\n{_UNDOES_KEY}: {undoes}"
        # Отмена может ничего не менять: владелец уже убрал изменение руками.
        self._run("commit", "--quiet", "--allow-empty", "-m", subject, "-m", marks)

    def _changed_files(self) -> list[str]:
        """Пути изменённых, новых и удалённых файлов относительно каталога Базы."""
        listed = self._run("status", "--porcelain", "-z", "--no-renames", "--untracked-files=all")
        return [entry[3:] for entry in listed.split("\0") if entry]

    def _last_agent_change(self) -> _Commit | None:
        """Самое позднее изменение агента, которое ещё не отменено."""
        undone: set[str] = set()
        for commit in self._commits():
            if commit.kind == _UNDO:
                undone.add(commit.undoes)
            elif commit.kind == _CHANGE and commit.sha not in undone:
                return commit
        return None

    def _commits(self) -> list[_Commit]:
        """Коммиты от нового к старому; в репозитории без коммитов — пусто."""
        if not self._run("rev-list", "--all", "--max-count=1").strip():
            return []
        log = self._run("log", "--format=%H%x00%s%x00%b%x1e")
        commits: list[_Commit] = []
        for record in log.split("\x1e"):
            if not record.strip():
                continue
            sha, subject, body = record.strip("\n").split("\0", 2)
            marks = dict(line.split(": ", 1) for line in body.splitlines() if ": " in line)
            commits.append(
                _Commit(sha, subject, marks.get(_KIND_KEY, ""), marks.get(_UNDOES_KEY, ""))
            )
        return commits

    # --- git ---------------------------------------------------------------------------

    def _ready(self) -> bool:
        """Первое обращение: каталог Базы и репозиторий в нём. `False` — программы git нет."""
        try:
            self._root.mkdir(parents=True, exist_ok=True)
        except OSError as error:
            raise _GitFailure(f"каталог Базы не создан: {error.strerror or error}") from None
        if shutil.which(self._git) is None:
            self._warn_once(
                "Программа git не найдена: история изменений Базы не ведётся, "
                "отменить изменения агента будет нельзя."
            )
            return False
        if not (self._root / ".git").exists():
            self._call([self._git, "init", "--quiet", str(self._root)])
        return True

    def _run(self, *arguments: str) -> str:
        """Команда git в репозитории Базы — и только в нём, даже если он не открывается."""
        return self._call(
            [
                self._git,
                f"--git-dir={self._root / '.git'}",
                f"--work-tree={self._root}",
                # Настройки самого репозитория тоже не должны мешать коммиту.
                "-c",
                "commit.gpgsign=false",
                "-c",
                f"core.hooksPath={os.devnull}",
                *arguments,
            ]
        )

    def _call(self, command: list[str]) -> str:
        try:
            done = subprocess.run(
                command,
                cwd=self._root,
                env=_git_environment(),
                capture_output=True,
                timeout=_GIT_TIMEOUT_SECONDS,
                check=False,
            )
        except (OSError, subprocess.SubprocessError) as error:
            raise _GitFailure(f"git не запустился: {error}") from None
        if done.returncode != 0:
            reason = done.stderr.decode("utf-8", errors="replace").strip().splitlines()
            raise _GitFailure(reason[0] if reason else f"git завершился с кодом {done.returncode}")
        return done.stdout.decode("utf-8", errors="replace")

    def _warn_once(self, text: str) -> None:
        """Одно предупреждение на причину: повтор того же текста владельцу не нужен."""
        if self._warn is not None and text != self._last_warning:
            self._warn(text)
        self._last_warning = text


def tracked(tools: Iterable[Tool], history: History) -> list[Tool]:
    """Те же tools; каждый вызов окружён историей.

    До вызова коммитятся ручные правки владельца, после успешного — изменение агента. Tool,
    который ничего не изменил или кончился ошибкой, коммита не оставляет.
    """
    return [replace(tool, run=_with_history(tool, history)) for tool in tools]


def _with_history(tool: Tool, history: History) -> Callable[..., str]:
    def run(**arguments: object) -> str:
        # Иначе правка владельца попала бы в коммит агента, и отмена откатила бы её.
        history.commit_manual_edits()
        result = tool.run(**arguments)
        history.record(tool.name)
        return result

    return run


def _subject(label: str, changed: list[str]) -> str:
    """Тема коммита `<label>: <Контакты>`: первые имена и число остальных."""
    names = sorted(path.removesuffix(".md") for path in changed)
    shown = ", ".join(names[:_SUBJECT_NAMES])
    if len(names) > _SUBJECT_NAMES:
        shown += f" и ещё {len(names) - _SUBJECT_NAMES}"
    subject = f"{label}: {shown}"
    if len(subject) > _SUBJECT_CHARS:
        subject = subject[: _SUBJECT_CHARS - 1] + "…"
    return subject


def _git_environment() -> dict[str, str]:
    """Окружение git без настроек владельца: его имя, подпись и хуки на историю не влияют."""
    environment = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
    environment.update(
        GIT_CONFIG_GLOBAL=os.devnull,
        GIT_CONFIG_NOSYSTEM="1",
        GIT_AUTHOR_NAME=_AUTHOR,
        GIT_AUTHOR_EMAIL=f"{_AUTHOR}@localhost",
        GIT_COMMITTER_NAME=_AUTHOR,
        GIT_COMMITTER_EMAIL=f"{_AUTHOR}@localhost",
        GIT_TERMINAL_PROMPT="0",
        # Сообщения git попадают в предупреждения: пусть не зависят от языка системы.
        LC_ALL="C",
    )
    return environment
