"""Приёмочные тесты терминального чата (`local_agents.chat`) — тикет #13.

`run_chat` вызывается так, как его вызовет команда `chat`, но с подставными вводом, выводом и
моделью: `read_line` отдаёт заданные строки и затем `None`, `write` собирает вывод, модель
записывает запросы и отдаёт заранее заданные события. База — настоящая, во временном каталоге,
с настоящими `contact_tools` и Историей. Тексты для владельца проверяются по фактам (текст ответа
модели, аргумент вызова, кириллица), а не по формулировкам. Каждый тест работает только внутри
`tmp_path` и не видит настроек git разработчика; каталог проекта (`LOCAL_AGENTS_PROJECT`) и
домашний каталог подменены временными в `tests/conftest.py` (тикет #24).

Потолки ответа и результата tool, число прошлых вопросов и отказ при окне, в которое запрос
не помещается, — из тикета #25. Окно 4096, с которым потолки проверялись раньше, чат больше не
принимает: в него не помещаются инструкции и схемы семи tools.
"""

from __future__ import annotations

import copy
import json
import re
import shutil
import subprocess
from collections.abc import Callable, Iterator
from datetime import date
from pathlib import Path
from typing import Any

import pytest

from local_agents.agent import Finish, ModelError, TextDelta, ToolCall, system_instructions
from local_agents.chat import TOOL_LINE_PREFIX, run_chat
from local_agents.contacts import contact_tools
from local_agents.history import History, HistoryError
from local_agents.settings import Settings, SettingsError
from local_agents.toolkit import Toolbox

needs_git = pytest.mark.skipif(shutil.which("git") is None, reason="в системе нет git")

CYRILLIC = re.compile("[а-яё]", re.IGNORECASE)

# Порт, на котором никто не слушает: чат с подставной моделью к сети не обращается вовсе.
ENDPOINT = "http://127.0.0.1:9/v1"
DEFAULT_WINDOW = 32768
TODAY = date(2026, 12, 5)

NAME = "Иванов Пётр"
FILE = "Иванов Пётр.md"
OTHER_NAME = "Смирнова Анна"
OTHER_FILE = "Смирнова Анна.md"
NEW_NAME = "Кузнецов Олег"
NEW_FILE = "Кузнецов Олег.md"

FACT = "Работает нотариусом."
NEW_FACT = "Работает судьёй."

BIG_FILE = "Орлова Вера.md"

# Переменные окружения, через которые git разработчика мог бы повлиять на историю.
DEVELOPER_GIT_VARIABLES = (
    "GIT_AUTHOR_NAME",
    "GIT_AUTHOR_EMAIL",
    "GIT_COMMITTER_NAME",
    "GIT_COMMITTER_EMAIL",
    "GIT_DIR",
    "GIT_WORK_TREE",
)

# Вызовы семи tools: имя -> (аргументы, ключевой аргумент, который должен быть в строке о вызове).
KEY_ARGUMENTS: dict[str, tuple[dict[str, Any], str]] = {
    "grep": ({"pattern": "нотариус"}, "нотариус"),
    "glob": ({"pattern": "Иванов*"}, "Иванов*"),
    "read": ({"path": FILE}, FILE),
    "edit": ({"path": FILE, "old_string": FACT, "new_string": NEW_FACT}, FILE),
    "add_journal_entry": ({"path": FILE, "text": "Созвонились."}, FILE),
    "delete_contact": ({"path": FILE}, FILE),
    "create_contact": ({"name": NEW_NAME}, NEW_NAME),
}

# Вызовы, которые кончаются ошибкой tool: случай -> (имя tool, аргументы).
FAILING_CALLS: dict[str, tuple[str, dict[str, Any]]] = {
    "read_missing_file": ("read", {"path": "Нет такого.md"}),
    "edit_fragment_not_found": (
        "edit",
        {"path": FILE, "old_string": "такого текста в файле нет", "new_string": NEW_FACT},
    ),
    "unknown_tool": ("no_such_tool", {"path": FILE}),
}

# Ответ модели в сценарии: события по порядку; функция на месте события вызывается, когда до неё
# дошла очередь; исключение на месте события бросается; исключение вместо списка — сбой запроса.
Reply = list[Any] | Exception
Script = Callable[[int], Reply]


# --- подставные модель, ввод и вывод -----------------------------------------------------------


class FakeModel:
    """Подставная модель: записывает запросы и отдаёт заранее заданные ответы.

    Ответы заданы списком (по одному на запрос) или функцией от номера запроса. Сообщения
    записываются глубокой копией: цикл может менять их позже.
    """

    def __init__(self, *replies: Reply, script: Script | None = None) -> None:
        self._replies = list(replies)
        self._script = script
        self.requests: list[list[dict[str, Any]]] = []
        self.tools: list[list[dict[str, Any]]] = []

    def stream(self, messages: list[dict[str, Any]], tools: list[dict[str, Any]]) -> Iterator[Any]:
        number = len(self.requests)
        self.requests.append(copy.deepcopy(messages))
        self.tools.append(copy.deepcopy(tools))
        if self._script is not None:
            reply = self._script(number)
        else:
            assert number < len(self._replies), "модель получила запрос, которого сценарий не ждал"
            reply = self._replies[number]
        if isinstance(reply, Exception):
            raise reply
        return _play(reply)


def _play(reply: list[Any]) -> Iterator[Any]:
    for event in reply:
        if isinstance(event, Exception):
            raise event
        if callable(event):
            event()
            continue
        yield event


def answer(*chunks: str, reason: str = "stop") -> list[Any]:
    """Текстовый ответ модели кусками."""
    return [*(TextDelta(chunk) for chunk in chunks), Finish(reason)]


def call(call_id: str, name: str, /, **arguments: Any) -> Any:
    """Вызов tool с аргументами в JSON, как их присылает модель."""
    return ToolCall(call_id, name, json.dumps(arguments, ensure_ascii=False))


def calling(*calls: Any, text: str = "") -> list[Any]:
    """Ответ модели с вызовами tools; `text` — текст, пришедший вместе с ними."""
    return [*([TextDelta(text)] if text else []), *calls, Finish("tool_calls")]


class Reader:
    """Подставной ввод: отдаёт заданные строки, затем `None`."""

    def __init__(self, *lines: str) -> None:
        self._lines = list(lines)
        self.ended = False
        self.calls = 0

    def __call__(self) -> str | None:
        self.calls += 1
        # Чат, который не заметил конца ввода, роняет тест, а не крутится вечно.
        assert not self.ended, "`read_line` вызван снова после конца ввода"
        if self._lines:
            return self._lines.pop(0)
        self.ended = True
        return None


class Screen:
    """Подставной вывод: собирает куски, которые чат пишет через `write`."""

    def __init__(self) -> None:
        self.pieces: list[str] = []

    def write(self, text: str) -> None:
        assert isinstance(text, str)
        self.pieces.append(text)

    @property
    def text(self) -> str:
        return "".join(self.pieces)

    @property
    def tool_lines(self) -> list[str]:
        """Строки вывода о вызовах tools."""
        return [line for line in self.text.split("\n") if line.startswith(TOOL_LINE_PREFIX)]


def make_settings(base: Path, window: int = DEFAULT_WINDOW, **options: Any) -> Settings:
    """Настройки чата; `options` — остальные поля настроек (тикет #25)."""
    return Settings(
        endpoint=ENDPOINT, model="test-model", context_window=window, base=base, **options
    )


def chat(
    base: Path,
    model: FakeModel,
    *lines: str,
    window: int = DEFAULT_WINDOW,
    today: date = TODAY,
    screen: Screen | None = None,
    **options: Any,
) -> Screen:
    """Запускает чат на заданных строках владельца и возвращает то, что он вывел.

    `options` — поля настроек сверх окна: потолки и число прошлых вопросов.
    """
    screen = screen or Screen()
    reader = Reader(*lines)
    run_chat(
        make_settings(base, window, **options),
        model,
        read_line=reader,
        write=screen.write,
        today=lambda: today,
    )
    assert reader.ended
    return screen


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


def big_contact(name: str, entries: int) -> str:
    """Файл Контакта с длинным Журналом: около ста символов на запись."""
    journal = "".join(
        f"### 2025-01-{day % 28 + 1:02d}\nЗапись номер {day:03d}: "
        + "обсудили договор " * 4
        + "\n\n"
        for day in range(entries)
    )
    return (
        f"# {name}\n\n## Контактные данные\n\n## Факты\n\n## Журнал\n{journal}"
        "### 2024-12-31\nСамая старая запись в конце файла.\n"
    )


def write(path: Path, text: str) -> Path:
    """Создаёт файл в UTF-8 вместе с каталогами и возвращает путь к нему."""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(text.encode("utf-8"))
    return path


def text_of(path: Path) -> str:
    return path.read_bytes().decode("utf-8")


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
        # Каталог, который вовсе не репозиторий, за пустой репозиторий не сойдёт: команда ниже
        # в нём падает.
        assert git(root, "rev-list", "--count", "--all").strip() == "0"
        return 0
    return int(done.stdout)


def subjects(root: Path) -> list[str]:
    """Темы коммитов, от нового к старому."""
    return git(root, "log", "--format=%s").splitlines()


def status(root: Path) -> str:
    """Вывод `git status --porcelain`; пустой — каталог чист."""
    return git(root, "status", "--porcelain")


def files_in_commit(root: Path, commit: str = "HEAD") -> list[str]:
    """Файлы, которые называет `git show --name-only --format= <коммит>`."""
    shown = git(root, "show", "--name-only", "--format=", commit)
    return sorted(line for line in shown.splitlines() if line)


def results(messages: list[dict[str, Any]]) -> list[str]:
    """Содержимое сообщений `tool` в запросе к модели, по порядку."""
    return [message["content"] for message in messages if message["role"] == "tool"]


def questions(messages: list[dict[str, Any]]) -> list[str]:
    """Содержимое сообщений `user` в запросе к модели, по порядку."""
    return [message["content"] for message in messages if message["role"] == "user"]


def cyrillic_letters(text: str) -> int:
    return len(CYRILLIC.findall(text))


def size(messages: list[dict[str, Any]], tools: list[dict[str, Any]]) -> int:
    """Размер запроса по тикету #15: содержимое сообщений, имена и аргументы вызовов, JSON схем."""
    total = len(json.dumps(tools, ensure_ascii=False))
    for message in messages:
        total += len(message.get("content") or "")
        for requested in message.get("tool_calls") or []:
            total += len(requested["function"]["name"]) + len(requested["function"]["arguments"])
    return total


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


@pytest.fixture
def base(tmp_path: Path) -> Path:
    """Каталог Базы с двумя Контактами; репозитория в нём ещё нет."""
    directory = tmp_path / "base"
    write(directory / FILE, contact(NAME))
    write(directory / OTHER_FILE, contact(OTHER_NAME))
    return directory


# --- запуск ------------------------------------------------------------------------------------


@needs_git
def test_start_creates_the_base_directory_and_the_repository(tmp_path: Path) -> None:
    base = tmp_path / "base"
    model = FakeModel()

    chat(base, model)

    assert base.is_dir()
    assert (base / ".git").exists()
    assert git(base, "rev-parse", "--is-inside-work-tree").strip() == "true"
    assert model.requests == []


@needs_git
def test_start_commits_manual_edits_even_when_no_question_follows(base: Path) -> None:
    before = {FILE: text_of(base / FILE), OTHER_FILE: text_of(base / OTHER_FILE)}

    chat(base, FakeModel())

    assert commit_count(base) == 1
    assert status(base) == ""
    assert files_in_commit(base) == sorted([FILE, OTHER_FILE])
    assert {FILE: text_of(base / FILE), OTHER_FILE: text_of(base / OTHER_FILE)} == before
    # Коммит записан как ручные правки владельца: отмена их не трогает.
    with pytest.raises(HistoryError):
        History(base).undo()
    assert {FILE: text_of(base / FILE), OTHER_FILE: text_of(base / OTHER_FILE)} == before


@needs_git
def test_manual_edits_are_committed_before_the_first_question(base: Path) -> None:
    assert History(base).commit_manual_edits() is True
    # Ручные правки владельца между запусками чата: изменён один файл и добавлен другой.
    write(base / FILE, contact(NAME, fact=NEW_FACT))
    write(base / NEW_FILE, contact(NEW_NAME))
    assert status(base) != ""
    seen: list[tuple[int, str]] = []

    def script(number: int) -> Reply:
        seen.append((commit_count(base), status(base)))
        return answer("Никто.")

    chat(base, FakeModel(script=script), "Кто работает юристом?")

    # К первому запросу к модели правки уже закоммичены.
    assert seen == [(2, "")]
    assert files_in_commit(base) == sorted([FILE, NEW_FILE])
    assert text_of(base / FILE) == contact(NAME, fact=NEW_FACT)
    with pytest.raises(HistoryError):
        History(base).undo()
    assert text_of(base / FILE) == contact(NAME, fact=NEW_FACT)
    assert (base / NEW_FILE).exists()


# --- вывод ответа ------------------------------------------------------------------------------


def test_answer_of_the_model_is_written(base: Path) -> None:
    model = FakeModel(answer("Нотариусом ", "работает ", "Иванов."))

    screen = chat(base, model, "Кто работает нотариусом?")

    # Ответ выведен, и выведен один раз.
    assert screen.text.count("Нотариусом работает Иванов.") == 1
    assert questions(model.requests[0]) == ["Кто работает нотариусом?"]
    assert screen.tool_lines == []


def test_answer_is_written_while_its_chunks_are_coming(base: Path) -> None:
    screen = Screen()
    seen: list[str] = []
    model = FakeModel(
        [
            TextDelta("Нотариусом "),
            lambda: seen.append(screen.text),
            TextDelta("работает Иванов."),
            lambda: seen.append(screen.text),
            Finish("stop"),
        ]
    )

    chat(base, model, "Кто работает нотариусом?", screen=screen)

    assert len(seen) == 2
    # Первый кусок уже выведен, когда модель ещё только отдаёт второй.
    assert "Нотариусом " in seen[0]
    assert "работает Иванов." not in seen[0]
    assert "Нотариусом работает Иванов." in seen[1]


# --- строка о вызове tool ----------------------------------------------------------------------


@pytest.mark.parametrize("name", list(KEY_ARGUMENTS))
def test_tool_call_is_one_line_with_its_key_argument(base: Path, name: str) -> None:
    arguments, key = KEY_ARGUMENTS[name]
    model = FakeModel(calling(call("call-1", name, **arguments)), answer("Готово."))

    screen = chat(base, model, "Сделай.")

    assert len(model.requests) == 2
    assert len(screen.tool_lines) == 1
    assert key in screen.tool_lines[0]
    assert "Готово." in screen.text


@pytest.mark.parametrize(
    "before", ["", "Сейчас поищу", "Сейчас поищу.\n"], ids=["no_text", "text", "text_with_newline"]
)
def test_tool_line_is_not_glued_to_the_text_of_the_answer(base: Path, before: str) -> None:
    model = FakeModel(
        calling(call("call-1", "grep", pattern="нотариус"), text=before),
        answer("Нашёл одного."),
    )

    screen = chat(base, model, "Кто работает нотариусом?")

    assert len(screen.tool_lines) == 1
    line = screen.tool_lines[0]
    assert "нотариус" in line
    assert "Нашёл одного." not in line
    assert "Сейчас поищу" not in line
    assert "Нашёл одного." in screen.text
    assert before.strip() in screen.text


def test_every_call_gets_its_own_line_in_the_order_of_the_calls(base: Path) -> None:
    model = FakeModel(
        calling(
            call("call-1", "grep", pattern="нотариус"),
            call("call-2", "read", path=FILE),
        ),
        calling(call("call-3", "create_contact", name=NEW_NAME)),
        answer("Готово."),
    )

    screen = chat(base, model, "Сделай.")

    lines = screen.tool_lines
    assert len(lines) == 3
    assert "нотариус" in lines[0]
    assert FILE in lines[1]
    assert NEW_NAME in lines[2]
    assert (base / NEW_FILE).exists()


# --- ошибки tools ------------------------------------------------------------------------------


@pytest.mark.parametrize("case", list(FAILING_CALLS))
def test_text_of_a_tool_error_is_not_written(base: Path, case: str) -> None:
    name, arguments = FAILING_CALLS[case]
    error = Toolbox(contact_tools(base)).call(name, arguments)
    assert error.is_error
    model = FakeModel(calling(call("call-1", name, **arguments)), answer("Не получилось."))

    screen = chat(base, model, "Сделай.")

    # Ошибку получила модель...
    assert results(model.requests[1]) == [error.text]
    # ...а владелец — нет: ни целиком, ни по частям.
    assert error.text not in screen.text
    sentences = [piece.strip() for piece in re.split(r"\.\s+", error.text) if piece.strip()]
    assert len(sentences) >= 2
    for sentence in sentences:
        assert sentence not in screen.text
    assert "Не получилось." in screen.text


# --- История -----------------------------------------------------------------------------------


@needs_git
def test_change_made_through_the_chat_is_one_commit_that_names_the_tool_and_the_contact(
    base: Path,
) -> None:
    assert History(base).commit_manual_edits() is True
    model = FakeModel(calling(call("call-1", "create_contact", name=NEW_NAME)), answer("Завёл."))

    chat(base, model, "Заведи Кузнецова Олега.")

    assert text_of(base / NEW_FILE).startswith(f"# {NEW_NAME}\n")
    assert commit_count(base) == 2
    assert status(base) == ""
    subject = subjects(base)[0]
    assert "create_contact" in subject
    assert NEW_NAME in subject
    assert files_in_commit(base) == [NEW_FILE]
    # Это изменение агента: отмена находит его и убирает файл.
    assert History(base).undo() == subject
    assert not (base / NEW_FILE).exists()


@needs_git
def test_change_in_a_new_base_is_the_only_commit(tmp_path: Path) -> None:
    base = tmp_path / "base"
    model = FakeModel(calling(call("call-1", "create_contact", name=NEW_NAME)), answer("Завёл."))

    chat(base, model, "Заведи Кузнецова Олега.")

    assert (base / NEW_FILE).exists()
    assert commit_count(base) == 1
    assert "create_contact" in subjects(base)[0]
    assert NEW_NAME in subjects(base)[0]


# --- потолок выдачи ----------------------------------------------------------------------------


def test_tools_get_the_result_limit_from_the_settings(base: Path) -> None:
    window = 8192
    whole = big_contact("Орлова Вера", 60)
    write(base / BIG_FILE, whole)
    limit = make_settings(base, window).max_result_chars
    assert limit == 2355
    # Файл целиком проходит под потолок по умолчанию и не проходит под потолок из настроек.
    assert limit < len(whole) < 12_000
    assert Toolbox(contact_tools(base)).call("read", {"path": BIG_FILE}).text == whole
    cut = Toolbox(contact_tools(base, max_result_chars=limit)).call("read", {"path": BIG_FILE})
    assert not cut.is_error
    model = FakeModel(calling(call("call-1", "read", path=BIG_FILE)), answer("Прочитал."))

    chat(base, model, "Прочитай Орлову.", window=window)

    received = results(model.requests[1])
    assert received == [cut.text]
    assert len(received[0]) < len(whole)
    assert "Самая старая запись в конце файла." not in received[0]
    assert received[0].startswith("# Орлова Вера\n")


def test_agent_gets_the_window_from_the_settings(base: Path) -> None:
    window = 8192
    budget = int((window - window // 8) * 2.3)
    whole = big_contact("Орлова Вера", 100)
    write(base / BIG_FILE, whole)
    limit = make_settings(base, window).max_result_chars
    reads = 7
    # Каждое чтение — со своей строки: одинаковых вызовов подряд нет.
    arguments = [{"path": BIG_FILE, "offset": 1 + 10 * number} for number in range(reads)]
    twin = Toolbox(contact_tools(base, max_result_chars=limit))
    originals = [twin.call("read", one).text for one in arguments]
    model = FakeModel(
        *(calling(call(f"call-{number}", "read", **one)) for number, one in enumerate(arguments)),
        answer("Прочитал."),
    )

    chat(base, model, "Прочитай Орлову.", window=window)

    assert len(model.requests) == reads + 1
    last = model.requests[reads]
    # Семь результатов вместе с системным сообщением в окно из настроек не помещаются...
    assert len(last[0]["content"]) + sum(map(len, originals)) > budget
    # ...поэтому старые вытеснены, а результат последнего вызова цел.
    received = results(last)
    assert len(received) == reads
    assert sum(len(message.get("content") or "") for message in last) <= budget
    assert received[-1] == originals[-1]
    assert received != originals
    # При первом чтении переписка ещё помещалась: результат пришёл модели как есть.
    assert results(model.requests[1]) == [originals[0]]


# --- потолки и память из настроек (тикет #25) --------------------------------------------------


def test_tools_get_the_result_limit_given_in_the_settings(base: Path) -> None:
    whole = big_contact("Орлова Вера", 60)
    write(base / BIG_FILE, whole)
    limit = int(512 * 2.3)
    assert make_settings(base, max_result_tokens=512).max_result_chars == limit == 1177
    # Под потолок, выведенный из окна, файл проходит целиком; под заданный — нет.
    assert limit < len(whole) < make_settings(base).max_result_chars
    cut = Toolbox(contact_tools(base, max_result_chars=limit)).call("read", {"path": BIG_FILE})
    assert not cut.is_error
    model = FakeModel(calling(call("call-1", "read", path=BIG_FILE)), answer("Прочитал."))

    chat(base, model, "Прочитай Орлову.", max_result_tokens=512)

    received = results(model.requests[1])
    assert received == [cut.text]
    # Показанная часть файла — не длиннее потолка; пометка об обрезке идёт последней строкой
    # сверх него (так потолок считают файловые tools, тикет #4).
    shown, _, mark = received[0].rpartition("\n")
    assert mark.startswith("[")
    assert whole.startswith(shown)
    assert len(shown) <= limit
    assert len(received[0]) < len(whole)
    assert "Самая старая запись в конце файла." not in received[0]


@pytest.mark.parametrize(
    ("max_output_tokens", "evicted"), [(256, False), (2000, True)], ids=["small", "big"]
)
def test_agent_gets_the_output_limit_from_the_settings(
    base: Path, max_output_tokens: int, evicted: bool
) -> None:
    window = 8192
    room = int((window - max_output_tokens) * 2.3)
    write(base / BIG_FILE, big_contact("Орлова Вера", 100))
    limit = make_settings(base, window).max_result_chars
    reads = 3
    # Каждое чтение — со своей строки: одинаковых вызовов подряд нет.
    arguments = [{"path": BIG_FILE, "offset": 1 + 10 * number} for number in range(reads)]
    twin = Toolbox(contact_tools(base, max_result_chars=limit))
    originals = [twin.call("read", one).text for one in arguments]
    model = FakeModel(
        *(calling(call(f"call-{number}", "read", **one)) for number, one in enumerate(arguments)),
        answer("Прочитал."),
    )

    chat(base, model, "Прочитай Орлову.", window=window, max_output_tokens=max_output_tokens)

    assert len(model.requests) == reads + 1
    last, tools = model.requests[reads], model.tools[reads]
    received = results(last)
    assert len(received) == reads
    # Размер запроса, в котором все три результата целы.
    whole = size(last, tools) - sum(map(len, received)) + sum(map(len, originals))
    # В месте под запрос — окно без потолка ответа — запрос помещается всегда.
    assert size(last, tools) <= room
    assert received[-1] == originals[-1]
    if evicted:
        # При большом потолке ответа три результата не помещаются: старые вытеснены.
        assert whole > room
        assert received != originals
    else:
        # При малом — помещаются: Переписка цела.
        assert whole <= room
        assert received == originals


@pytest.mark.parametrize(
    ("memory", "remembered"),
    [(None, [0, 1, 2]), (2, [0, 1, 2]), (1, [1, 2]), (0, [2])],
    ids=["not_given", "two", "one", "zero"],
)
def test_agent_gets_memory_questions_from_the_settings(
    base: Path, memory: int | None, remembered: list[int]
) -> None:
    asked = ["FIRST QUESTION", "SECOND QUESTION", "THIRD QUESTION"]
    answers = ["ANSWER-ONE", "ANSWER-TWO", "ANSWER-THREE"]
    model = FakeModel(*(answer(text) for text in answers))
    options: dict[str, Any] = {} if memory is None else {"memory_questions": memory}

    chat(base, model, *asked, **options)

    assert len(model.requests) == 3
    # Запрос на третий вопрос: прошлых вопросов — не больше, чем велят помнить настройки.
    third = model.requests[2]
    assert questions(third) == [asked[number] for number in remembered]
    said = [message["content"] for message in third if message["role"] == "assistant"]
    assert said == [answers[number] for number in remembered[:-1]]
    if 0 not in remembered:
        # Первого вопроса и ответа на него нет нигде, кроме, быть может, слов инструкций.
        assert all("FIRST QUESTION" not in message["content"] for message in third[1:])
        assert all("ANSWER-ONE" not in message["content"] for message in third[1:])


# --- окно, в которое запрос не помещается (тикет #25) ------------------------------------------

# Настройки, с которыми в запрос не помещаются инструкции чата, схемы семи tools и один результат
# tool. Первый, третий и четвёртый случаи названы в тикете; окно 4096 — то, с которым потолки
# проверялись до тикета.
NO_ROOM: dict[str, dict[str, Any]] = {
    "window_1024": {"context_window": 1024},
    "window_4096": {"context_window": 4096},
    "output_limit_32000": {"max_output_tokens": 32000},
    "result_limit_30000": {"max_result_tokens": 30000},
}


@pytest.mark.parametrize("case", list(NO_ROOM))
def test_chat_does_not_start_when_the_request_cannot_fit_the_window(base: Path, case: str) -> None:
    settings = Settings(endpoint=ENDPOINT, model="test-model", base=base, **NO_ROOM[case])
    # Предпосылка — сумма из тикета: инструкции, схемы и результат tool больше места под запрос.
    schemas = Toolbox(contact_tools(base)).schemas()
    needed = (
        len(system_instructions(TODAY))
        + len(json.dumps(schemas, ensure_ascii=False))
        + settings.max_result_chars
    )
    assert needed > int((settings.context_window - settings.max_output_tokens) * 2.3)
    reader = Reader("Кто работает юристом?")
    model = FakeModel(answer("Никто."))

    with pytest.raises(SettingsError):
        run_chat(settings, model, read_line=reader, write=Screen().write, today=lambda: TODAY)

    # Отказ — до первого вопроса владельца и до первого запроса к модели.
    assert reader.calls == 0
    assert model.requests == []


# --- системное сообщение -----------------------------------------------------------------------


@pytest.mark.parametrize(
    ("today", "written"),
    [(date(2027, 2, 3), "2027-02-03"), (date(1999, 11, 30), "1999-11-30")],
    ids=["2027-02-03", "1999-11-30"],
)
def test_system_message_has_the_date_from_today(base: Path, today: date, written: str) -> None:
    model = FakeModel(answer("Никто."))

    chat(base, model, "Какое сегодня число?", today=today)

    first = model.requests[0][0]
    assert first["role"] == "system"
    assert written in first["content"]


# --- ввод --------------------------------------------------------------------------------------


def test_blank_lines_are_not_questions(base: Path) -> None:
    model = FakeModel(answer("Никто."))

    chat(base, model, "", "   ", "\t", "\n", " \n", "Кто работает юристом?", "", "  ")

    assert len(model.requests) == 1
    assert questions(model.requests[0]) == ["Кто работает юристом?"]


def test_input_of_blank_lines_only_asks_nothing(base: Path) -> None:
    model = FakeModel()

    chat(base, model, "", "   ", "\n")

    assert model.requests == []


def test_run_chat_returns_when_the_input_ends(base: Path) -> None:
    model = FakeModel(answer("Никто."))
    reader = Reader("Кто работает юристом?")
    screen = Screen()

    returned = run_chat(make_settings(base), model, read_line=reader, write=screen.write)

    assert returned is None
    assert reader.ended
    assert len(model.requests) == 1
    assert "Никто." in screen.text


def test_run_chat_returns_at_once_when_there_is_no_input(base: Path) -> None:
    model = FakeModel()
    reader = Reader()

    run_chat(make_settings(base), model, read_line=reader, write=Screen().write)

    assert reader.ended
    assert model.requests == []


# --- сбой модели и сообщения владельцу ---------------------------------------------------------


def test_model_error_is_reported_in_russian_and_the_chat_goes_on(tmp_path: Path) -> None:
    failure = ModelError(f"Модель по адресу {ENDPOINT} не ответила: соединение не установлено.")
    failing = FakeModel(failure, answer("ANSWER-TWO"))
    working = FakeModel(answer("ANSWER-ONE"), answer("ANSWER-TWO"))

    with_failure = chat(tmp_path / "first", failing, "first question", "second question")
    without = chat(tmp_path / "second", working, "first question", "second question")

    # Чат не остановился: второй вопрос задан и получил ответ.
    assert len(failing.requests) == 2
    assert "ANSWER-TWO" in with_failure.text
    # Вопрос, на котором модель не ответила, в переписке не остался.
    assert questions(failing.requests[1]) == ["second question"]
    # Вопросы и ответы здесь латиницей: кириллицы в выводе прибавилось от сообщения о сбое.
    assert "ANSWER-ONE" in without.text
    assert cyrillic_letters(with_failure.text) > cyrillic_letters(without.text)


def test_notices_of_the_agent_are_written(tmp_path: Path) -> None:
    # Оборванный текстовый ответ: цикл агента сообщает о нём владельцу через `on_notice`.
    cut_off = FakeModel(answer("PARTIAL ANSW", reason="length"))
    complete = FakeModel(answer("PARTIAL ANSW"))

    with_notice = chat(tmp_path / "first", cut_off, "question")
    without = chat(tmp_path / "second", complete, "question")

    assert "PARTIAL ANSW" in with_notice.text
    assert "PARTIAL ANSW" in without.text
    # Ответы одинаковы и латиницей: кириллицы в выводе прибавилось от сообщения владельцу.
    assert cyrillic_letters(with_notice.text) > cyrillic_letters(without.text)
