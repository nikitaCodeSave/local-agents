"""История изменений Базы: git в её каталоге, коммит на каждое изменение и отмена.

Каждое изменение агента — отдельный коммит; ручные правки владельца коммитятся отдельно, чтобы
отмена их не задела. Отмена — новый коммит, история только растёт. Настройки git владельца
на историю не влияют. Сбой истории не мешает работе с Базой: файл уже изменён, владелец
получает предупреждение. Тексты здесь адресованы владельцу и написаны по-русски.
"""

from __future__ import annotations

import contextlib
import fcntl
import os
import shutil
import subprocess
import time
from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass, replace
from enum import StrEnum
from pathlib import Path

from local_agents.toolkit import Tool

_AUTHOR = "local-agents"
_AUTHOR_EMAIL = f"{_AUTHOR}@localhost"
_MANUAL_LABEL = "Ручные правки"
_UNDO_LABEL = "Отмена"
# Вид коммита и отменённый им коммит хранятся строками `ключ: значение` в конце его сообщения.
_KIND_KEY = "Local-Agents-Kind"
_UNDOES_KEY = "Local-Agents-Undoes"

_SUBJECT_NAMES = 3
_SUBJECT_CHARS = 200
_GIT_TIMEOUT_SECONDS = 30
# Служебные файлы Истории внутри `.git`: в рабочий каталог Базы они не попадают.
_LOCK_FILE = "local-agents.lock"
_PENDING_FILE = "local-agents-pending"
_LOCK_WAIT_SECONDS = 30
_LOCK_POLL_SECONDS = 0.02

_NO_GIT = (
    "Программа git не найдена: история изменений Базы не ведётся, отменить изменения агента нельзя."
)


class HistoryError(Exception):
    """Отмена невозможна; текст адресован владельцу."""


class _GitFailure(Exception):
    """git не выполнил команду; текст — причина для владельца."""


class _Kind(StrEnum):
    """Вид коммита истории. У коммитов, которые владелец сделал своим git, вида нет."""

    CHANGE = "change"  # изменение агента — его отменяет `undo`
    MANUAL = "manual"  # ручные правки владельца
    UNDO = "undo"  # отмена изменения агента


@dataclass(frozen=True)
class _Commit:
    sha: str
    subject: str
    kind: _Kind | None
    undoes: str | None


class History:
    """История изменений каталога Базы."""

    def __init__(
        self,
        root: str | Path,
        *,
        warn: Callable[[str], None] | None = None,
        git: str = "git",
    ) -> None:
        # Абсолютный путь: git запускается в каталоге Базы и относительный понял бы иначе.
        self._root = Path(os.path.abspath(root))
        self._warn = warn
        self._program = git
        self._warned: set[str] = set()
        # Изменение агента, коммит которого не прошёл: его нельзя потом записать как ручное.
        self._unrecorded: str | None = None
        self._lock_depth = 0

    def commit_manual_edits(self) -> bool:
        """Коммитит всё изменённое в каталоге Базы как ручные правки владельца."""
        with self._exclusive():
            return self._commit_safely(_MANUAL_LABEL, _Kind.MANUAL)

    def record(self, label: str) -> bool:
        """Коммитит всё изменённое в каталоге Базы как одно изменение агента."""
        with self._exclusive():
            return self._commit_safely(_one_line(label), _Kind.CHANGE)

    @contextlib.contextmanager
    def change(self, label: str) -> Iterator[None]:
        """Одно Изменение агента: всё, что изменится внутри блока, — один его коммит.

        До блока коммитятся Ручные правки, после — само изменение. Пока блок идёт, другой
        процесс с той же Базой ждёт. Если блок оборван (прерывание, гибель процесса), пометка
        о начатом изменении остаётся, и следующее обращение к Истории запишет изменённое
        как Изменение агента, а не как Ручную правку.
        """
        label = _one_line(label)
        with self._exclusive():
            # Иначе правка владельца попала бы в коммит агента, и Отмена откатила бы её.
            self._commit_safely(_MANUAL_LABEL, _Kind.MANUAL)
            self._set_pending(label)
            try:
                yield
            except Exception:
                # Изменение не удалось; если оно всё же что-то изменило — это тоже оно.
                self._commit_safely(label, _Kind.CHANGE)
                raise
            self._commit_safely(label, _Kind.CHANGE)

    def undo(self) -> str:
        """Отменяет последнее ещё не отменённое изменение агента; возвращает тему его коммита."""
        with self._exclusive():
            return self._undo()

    def _undo(self) -> str:
        try:
            if not self._open():
                raise HistoryError(_NO_GIT)
            # Незакоммиченные правки владельца сохраняются до отмены: она их не тронет.
            self._commit_changes(_MANUAL_LABEL, _Kind.MANUAL)
            target = self._last_agent_change()
            if target is None:
                raise HistoryError(
                    "Отменять нечего: в истории нет изменений агента, которые ещё не отменены."
                )
            self._revert(target)
            return target.subject
        except _GitFailure as failure:
            raise HistoryError(f"История изменений недоступна: {failure}") from None

    # --- коммиты -----------------------------------------------------------------------

    def _commit_safely(self, label: str, kind: _Kind) -> bool:
        """Коммит, сбой которого не выходит наружу: владелец получает предупреждение."""
        try:
            return self._open() and self._commit_changes(label, kind)
        except _GitFailure as failure:
            self._warn_once(
                f"История изменений не записана: {failure}. Файлы Базы при этом изменены; "
                "пока причина не устранена, команда undo эти изменения не отменит."
            )
            return False

    def _commit_changes(self, label: str, kind: _Kind) -> bool:
        """Коммитит всё изменённое с темой `<label>: <Контакты>`; `False`, если менять нечего."""
        changed = self._changed_files()
        if not changed:
            self._forget_unrecorded()
            return False
        unrecorded = self._unrecorded or self._pending()
        if unrecorded is not None and kind is _Kind.MANUAL:
            # Среди изменённого — изменение агента: отмена должна его найти.
            label, kind = unrecorded, _Kind.CHANGE
        try:
            self._git("add", "--all")
            self._commit(_subject(label, changed), kind)
        except BaseException:
            # И сбой git, и прерывание владельцем: файлы изменены, а коммита нет.
            if kind is _Kind.CHANGE:
                self._unrecorded = label
            raise
        self._forget_unrecorded()
        return True

    # --- начатое изменение и очередь процессов -----------------------------------------

    def _set_pending(self, label: str) -> None:
        """Пометка на диске: агент начал изменение. Переживает гибель процесса."""
        with contextlib.suppress(OSError):
            if self._repository.is_dir():
                (self._repository / _PENDING_FILE).write_text(label, encoding="utf-8")

    def _pending(self) -> str | None:
        """Метка изменения, которое агент начал и не записал, — возможно, в другом процессе."""
        try:
            return (self._repository / _PENDING_FILE).read_text(encoding="utf-8").strip() or None
        except (OSError, UnicodeDecodeError):
            return None

    def _forget_unrecorded(self) -> None:
        self._unrecorded = None
        with contextlib.suppress(OSError):
            (self._repository / _PENDING_FILE).unlink()

    @contextlib.contextmanager
    def _exclusive(self) -> Iterator[None]:
        """Очередь процессов с одной Базой: два агента не пишут Историю вперемешку."""
        if self._lock_depth:
            yield  # блокировка уже взята этим объектом
            return
        with contextlib.suppress(_GitFailure):
            self._open()  # файл блокировки лежит в репозитории: он должен существовать
        lock = self._lock_file()
        self._lock_depth += 1
        try:
            yield
        finally:
            self._lock_depth -= 1
            if lock is not None:
                os.close(lock)  # закрытие файла снимает блокировку

    def _lock_file(self) -> int | None:
        """Открытый и заблокированный файл; `None` — блокировки нет (нет репозитория)."""
        try:
            if not self._repository.is_dir():
                return None
            lock = os.open(self._repository / _LOCK_FILE, os.O_RDWR | os.O_CREAT, 0o644)
        except OSError:
            return None  # каталог недоступен: о нём скажет сама операция с Историей
        deadline = time.monotonic() + _LOCK_WAIT_SECONDS
        while True:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                return lock
            except OSError:
                if time.monotonic() > deadline:
                    os.close(lock)
                    self._warn_once(
                        "Другая программа слишком долго держит Базу занятой; работа идёт "
                        "без очереди, и История может записаться неточно. Проверьте, не запущены "
                        "ли одновременно чат и MCP-сервер."
                    )
                    return None
                time.sleep(_LOCK_POLL_SECONDS)

    def _commit(self, subject: str, kind: _Kind, *, undoes: str | None = None) -> None:
        trailers = f"{_KIND_KEY}: {kind}"
        if undoes is not None:
            trailers += f"\n{_UNDOES_KEY}: {undoes}"
        # Отмена может ничего не менять: владелец уже убрал изменение руками.
        self._git("commit", "--quiet", "--allow-empty", "-m", subject, "-m", trailers)

    def _changed_files(self) -> list[str]:
        """Пути изменённых, новых и удалённых файлов относительно каталога Базы."""
        listed = self._git("status", "--porcelain", "-z", "--no-renames", "--untracked-files=all")
        return [entry[3:] for entry in listed.split("\0") if entry]

    # --- отмена ------------------------------------------------------------------------

    def _last_agent_change(self) -> _Commit | None:
        """Самое позднее изменение агента, которое ещё не отменено."""
        undone: set[str | None] = set()
        for commit in self._commits():
            if commit.kind is _Kind.UNDO:
                undone.add(commit.undoes)
            elif commit.kind is _Kind.CHANGE and commit.sha not in undone:
                return commit
        return None

    def _commits(self) -> list[_Commit]:
        """Коммиты от нового к старому; в репозитории без коммитов — пусто."""
        if not self._git("rev-list", "--all", "--max-count=1").strip():
            return []
        # Коммиты разделены нулевым байтом: в сообщении коммита его быть не может.
        log = self._git("log", "-z", "--format=%H%n%s%n%b")
        commits: list[_Commit] = []
        for record in log.split("\0"):
            if not record:
                continue
            sha, subject, body = (record.split("\n", 2) + ["", ""])[:3]
            kind = _trailer(body, _KIND_KEY)
            commits.append(
                _Commit(
                    sha,
                    subject,
                    _Kind(kind) if kind in set(_Kind) else None,
                    _trailer(body, _UNDOES_KEY),
                )
            )
        return commits

    def _revert(self, target: _Commit) -> None:
        """Отменяет коммит новым коммитом; при любом сбое файлы остаются как были."""
        try:
            self._git("revert", "--no-commit", target.sha)
        except _GitFailure:
            if not self._abort_revert():
                raise  # отмена не начиналась: причина не в конфликте
            raise HistoryError(
                f"Отменить «{target.subject}» автоматически нельзя: те же места файлов "
                "менялись позже. Файлы оставлены как есть; прежний текст можно взять "
                f"из истории: git show {target.sha[:12]}"
            ) from None
        try:
            self._commit(f"{_UNDO_LABEL}: {target.subject}", _Kind.UNDO, undoes=target.sha)
        except _GitFailure:
            self._abort_revert()
            raise

    def _abort_revert(self) -> bool:
        """Возвращает файлы к виду до начатой отмены; `False` — отмена не начиналась."""
        try:
            self._git("rev-parse", "--verify", "--quiet", "REVERT_HEAD")
        except _GitFailure:
            return False
        self._git("revert", "--abort")
        return True

    # --- git ---------------------------------------------------------------------------

    def _open(self) -> bool:
        """Первое обращение: каталог Базы и репозиторий в нём. `False` — программы git нет."""
        try:
            self._root.mkdir(parents=True, exist_ok=True)
        except OSError as error:
            raise _GitFailure(f"каталог Базы не создан: {error.strerror or error}") from None
        if shutil.which(self._program) is None:
            self._warn_once(_NO_GIT)
            return False
        try:
            initialised = self._repository.exists()
        except OSError as error:
            raise _GitFailure(f"каталог Базы не читается: {error.strerror or error}") from None
        if not initialised:
            self._execute([self._program, "init", "--quiet", str(self._root)])
        return True

    @property
    def _repository(self) -> Path:
        return self._root / ".git"

    def _git(self, *arguments: str) -> str:
        """Команда git в репозитории Базы — и только в нём, даже если он не открывается."""
        settings = {
            # Настройки самого репозитория и домашнего каталога владельца не должны мешать
            # коммиту и менять байты файлов.
            "commit.gpgsign": "false",
            "core.hooksPath": os.devnull,
            "core.excludesFile": os.devnull,
            "core.attributesFile": os.devnull,
            "core.autocrlf": "false",
        }
        return self._execute(
            [
                self._program,
                f"--git-dir={self._repository}",
                f"--work-tree={self._root}",
                *(part for key, value in settings.items() for part in ("-c", f"{key}={value}")),
                *arguments,
            ]
        )

    def _execute(self, command: list[str]) -> str:
        try:
            done = subprocess.run(
                command,
                cwd=self._root,
                env=_git_environment(),
                capture_output=True,
                timeout=_GIT_TIMEOUT_SECONDS,
                check=False,
            )
        except (OSError, ValueError, subprocess.SubprocessError) as error:
            raise _GitFailure(f"git не запустился: {error}") from None
        if done.returncode != 0:
            reason = done.stderr.decode("utf-8", errors="replace").strip().splitlines()
            raise _GitFailure(reason[0] if reason else f"git завершился с кодом {done.returncode}")
        return done.stdout.decode("utf-8", errors="replace")

    def _warn_once(self, text: str) -> None:
        """Одно предупреждение на причину: повтор того же текста владельцу не нужен."""
        if self._warn is not None and text not in self._warned:
            self._warn(text)
        self._warned.add(text)


def tracked(tools: Iterable[Tool], history: History) -> list[Tool]:
    """Те же tools; каждый вызов окружён историей.

    До вызова коммитятся ручные правки владельца, после успешного — изменение агента. Tool,
    который ничего не изменил или кончился ошибкой, коммита не оставляет.
    """
    return [replace(tool, run=_with_history(tool, history)) for tool in tools]


def _with_history(tool: Tool, history: History) -> Callable[..., str]:
    def run(**arguments: object) -> str:
        with history.change(tool.name):
            return tool.run(**arguments)

    return run


def _one_line(text: str) -> str:
    """Текст для темы коммита: одна строка без управляющих символов."""
    return " ".join("".join(char if char.isprintable() else " " for char in text).split())


def _subject(label: str, changed: list[str]) -> str:
    """Тема коммита `<label>: <Контакты>`: первые имена и число остальных."""
    names = sorted(_one_line(path.removesuffix(".md")) for path in changed)
    shown = ", ".join(names[:_SUBJECT_NAMES])
    if len(names) > _SUBJECT_NAMES:
        shown += f" и ещё {len(names) - _SUBJECT_NAMES}"
    subject = f"{label}: {shown}"
    if len(subject) > _SUBJECT_CHARS:
        subject = subject[: _SUBJECT_CHARS - 1] + "…"
    return subject


def _trailer(body: str, key: str) -> str | None:
    """Значение строки `ключ: значение` из сообщения коммита."""
    prefix = f"{key}: "
    for line in body.splitlines():
        if line.startswith(prefix):
            return line[len(prefix) :].strip()
    return None


def _git_environment() -> dict[str, str]:
    """Окружение git без настроек владельца: его имя, подпись и хуки на историю не влияют."""
    environment = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
    environment.update(
        GIT_CONFIG_GLOBAL=os.devnull,
        GIT_CONFIG_NOSYSTEM="1",
        GIT_AUTHOR_NAME=_AUTHOR,
        GIT_AUTHOR_EMAIL=_AUTHOR_EMAIL,
        GIT_COMMITTER_NAME=_AUTHOR,
        GIT_COMMITTER_EMAIL=_AUTHOR_EMAIL,
        GIT_TERMINAL_PROMPT="0",
        # Сообщения git попадают в предупреждения: пусть не зависят от языка системы.
        LC_ALL="C",
    )
    return environment
