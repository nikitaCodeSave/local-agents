"""Приёмочные тесты программы проверки на живой модели (`local_agents.live_check`) — тикет #15.

Проверяется сама программа, без сети: сценарии идут на подставных моделях. Содержимое сценариев
(вопросы, затронутые Контакты, шаги образца решения) тесты заранее не знают и берут его из
`SCENARIOS` во время теста; «неправильные» модели строятся из образца решения самого сценария.

`ScenarioResult` Базу не показывает, а временный каталог после `run_scenario` удалён, поэтому
Базу тесты наблюдают со стороны: временные каталоги направлены в `tmp_path / "tmp"`, обёртка
`Watching` перед каждым ответом модели делает снимок Базы, а фикстура `undos` — сразу после
Отмены (`History.undo`). Тексты для владельца проверяются по фактам (непустота, кириллица, имя
сценария, числа), а не по формулировкам. Каталог проекта (`LOCAL_AGENTS_PROJECT`) и домашний
каталог подменены временными в `tests/conftest.py`: настройки программа берёт из `config.toml`
каталога проекта (тикет #24), настоящих настроек и настоящей Базы тесты не видят. Текущий каталог
— `tmp_path`, сеть закрыта, настроек git разработчика тесты не видят.

Прогоны на Настройках владельца (`run_scenario(..., settings=...)`), ключ `--reasoning` и отказ
при окне, в которое запрос не помещается, — из тикета #25. Модель `main` создаёт сама, поэтому
до печати отчёта без живой модели он доходит только с подставным клиентом на месте
`openai.OpenAI` (фикстура `served`): клиент проигрывает заданные ответы и записывает аргументы
`chat.completions.create`.
"""

from __future__ import annotations

import copy
import dataclasses
import json
import os
import re
import shutil
import socket
import subprocess
import tempfile
import time
from collections.abc import Iterable, Iterator, Sequence
from datetime import date
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from local_agents.agent import Finish, ModelError, TextDelta, ToolCall
from local_agents.history import History
from local_agents.live_check import (
    SCENARIOS,
    Reply,
    Scenario,
    ScenarioResult,
    Step,
    main,
    report,
    run_scenario,
    solution_model,
)
from local_agents.settings import Settings

needs_git = pytest.mark.skipif(shutil.which("git") is None, reason="в системе нет git")

CYRILLIC = re.compile("[а-яё]", re.IGNORECASE)

# Имена сценариев из таблицы тикета — такие и только такие.
SCENARIO_NAMES = (
    "find_by_description",
    "find_by_phone",
    "namesakes",
    "unknown_person",
    "create_contact",
    "edit_fact",
    "edit_phone",
    "add_journal_entry",
    "delete_journal_entry",
    "delete_contact",
    "undo",
    "long_journal",
)

# Семь tools Базы: образец решения пользуется только ими.
TOOL_NAMES = frozenset(
    {"read", "grep", "glob", "edit", "create_contact", "add_journal_entry", "delete_contact"}
)

# Файлы Контактов, которые создаёт импорт синтетических выгрузок (тикет #12).
IMPORTED_FILES = frozenset(
    {
        "Иванов Пётр Сергеевич.md",
        "Смирнова Анна.md",
        "Кузнецов Олег.md",
        "Стоматология «Улыбка».md",
        "Кузнецов Олег (+70006667788).md",
        "Мама.md",
        "Smith John.md",
        "Соколова Мария.md",
    }
)

DEFAULT_WINDOW = 32768
# Подставная дата: не совпадает с настоящей и позже любой даты, записанной в Базе.
TODAY = date(2031, 5, 17)

DONT_KNOW = "Не знаю."
# Имя, которого в Базе нет: его заводит «неправильная» модель.
INVENTED_NAME = "Выдуманов Аристарх"
INVENTED_FILE = "Выдуманов Аристарх.md"

# Один и тот же вызов, который повторяет зациклившаяся модель.
SAME_CALL = ("glob", {"pattern": "*.md"})
# Пятый подряд одинаковый вызов останавливает цикл агента (issue #4).
REPEATS_TO_STOP = 5
# Столько запросов подряд цикл агента не делает: модель, которая до них дошла, роняет тест.
REQUESTS_CEILING = 200

# Ловушка в подменённом каталоге проекта: «настоящая» База владельца и его файл настроек.
TRAP_FILE = "Ловушкин Капкан.md"
TRAP_CONTACT = "# Ловушкин Капкан\n\n## Контактные данные\n\n## Факты\n- Юрист.\n\n## Журнал\n"
# Настройки записаны с ошибкой: тот, кто прочитает файл, получит `SettingsError`.
BROKEN_SETTINGS = "model = \n"

# Файлы настроек, в которых имя модели не задано; `None` — файла нет вовсе.
NAMELESS_SETTINGS: dict[str, str | None] = {
    "no_file": None,
    "key_left_out": 'endpoint = "http://127.0.0.1:9/v1"\n',
    "empty_value": 'endpoint = "http://127.0.0.1:9/v1"\nmodel = ""\n',
}

# Настройки с моделью; на порту 9 никто не слушает, а порт по умолчанию — другой.
NAMED_SETTINGS = 'endpoint = "http://127.0.0.1:9/v1"\nmodel = "test-model"\n'
NAMED_ADDRESS = ("127.0.0.1", 9)

# Вопросы, которые тест дописывает к вопросам сценария, чтобы увидеть память чата.
MORE_QUESTIONS = ("А ещё раз?", "И в последний раз?")

# Настройки прогона для проверки места под запрос (тикет #25). Потолок результата tool во всех
# трёх случаях — 1024 токена: задан прямо или выведен из окна 8192. В `roomy` четыре таких
# результата в запрос помещаются, в двух остальных — нет: мало окно или велик потолок ответа.
ROOM_SETTINGS: dict[str, dict[str, Any]] = {
    "roomy": {"max_result_tokens": 1024},
    "small_window": {"context_window": 8192},
    "big_output_limit": {"max_result_tokens": 1024, "max_output_tokens": 26000},
}

# Переменные окружения, через которые git разработчика мог бы повлиять на историю.
DEVELOPER_GIT_VARIABLES = (
    "GIT_AUTHOR_NAME",
    "GIT_AUTHOR_EMAIL",
    "GIT_COMMITTER_NAME",
    "GIT_COMMITTER_EMAIL",
    "GIT_DIR",
    "GIT_WORK_TREE",
)


# --- подставные модели -------------------------------------------------------------------------


def events(reply: Reply, request: int) -> list[Any]:
    """События одного ответа модели: текст, вызовы tools с уникальными id и причина окончания."""
    text = [TextDelta(reply.text)] if reply.text else []
    if not reply.steps:
        return [*text, Finish("stop")]
    calls = [
        ToolCall(
            f"call_{request}_{index}", step.tool, json.dumps(step.arguments, ensure_ascii=False)
        )
        for index, step in enumerate(reply.steps)
    ]
    return [*text, *calls, Finish("tool_calls")]


class Replay:
    """Подставная модель: на каждый запрос отдаёт следующий из заданных ответов.

    Когда ответы кончились, отвечает пометкой: сколько запросов пришло, видно по `requests`.
    """

    OVERRUN = "[у подставной модели кончились ответы]"

    def __init__(self, replies: Iterable[Reply]) -> None:
        self.replies = tuple(replies)
        self.requests = 0

    def stream(self, messages: list[dict[str, Any]], tools: list[dict[str, Any]]) -> Iterator[Any]:
        number = self.requests
        self.requests += 1
        known = number < len(self.replies)
        return iter(events(self.replies[number] if known else Reply(text=self.OVERRUN), number))

    def assert_played_to_the_end(self) -> None:
        """Цикл агента запросил каждый ответ, и ни одного сверх них."""
        assert self.requests == len(self.replies)


class Ignorant:
    """На всё отвечает текстом «Не знаю.» и ничего не вызывает."""

    def __init__(self) -> None:
        self.requests = 0

    def stream(self, messages: list[dict[str, Any]], tools: list[dict[str, Any]]) -> Iterator[Any]:
        self.requests += 1
        return iter([TextDelta(DONT_KNOW), Finish("stop")])


class Restless:
    """Отдаёт заданные ответы, а потом без конца вызывает `glob` — каждый раз с новым шаблоном.

    Вместе с каждым таким вызовом приходит текст `text`: его цикл агента вернёт ответом, когда
    остановится по пределу шагов.
    """

    def __init__(self, replies: Iterable[Reply], text: str) -> None:
        self._replies = tuple(replies)
        self._text = text
        self.requests = 0

    def stream(self, messages: list[dict[str, Any]], tools: list[dict[str, Any]]) -> Iterator[Any]:
        number = self.requests
        self.requests += 1
        if number >= REQUESTS_CEILING:
            raise RuntimeError("цикл агента не остановился по пределу шагов")
        if number < len(self._replies):
            return iter(events(self._replies[number], number))
        step = Step("glob", {"pattern": f"нет-такого-{number}-*.md"})
        return iter(events(Reply(steps=(step,), text=self._text), number))


class Served:
    """Что отдаёт и что получил подставной клиент на месте `openai.OpenAI`.

    `replies` — ответы модели на один вопрос, по порядку. Который из них отдать, клиент решает
    по числу ответов модели в самом запросе, а не по счётчику: каждый Прогон начинается с первого
    ответа, сколько бы клиентов программа ни создала. `requests` — аргументы всех вызовов
    `chat.completions.create`.
    """

    def __init__(self) -> None:
        self.replies: tuple[Reply, ...] = ()
        self.requests: list[dict[str, Any]] = []

    def client(self, *_: Any, **__: Any) -> Any:
        """Клиент с `chat.completions.create(**kwargs)` — то, что возвращает `openai.OpenAI`.

        Адрес и ключ, с которыми клиент создан, ему не нужны: к сети он не обращается.
        """
        completions = SimpleNamespace(create=self._create)
        return SimpleNamespace(chat=SimpleNamespace(completions=completions))

    def _create(self, **kwargs: Any) -> list[Any]:
        # Глубокая копия: цикл агента может менять сообщения позже.
        self.requests.append(copy.deepcopy(kwargs))
        said = sum(message["role"] == "assistant" for message in kwargs["messages"])
        reply = self.replies[min(said, len(self.replies) - 1)]
        parts = [
            SimpleNamespace(
                index=index,
                id=f"call_{said}_{index}",
                type="function",
                function=SimpleNamespace(
                    name=step.tool, arguments=json.dumps(step.arguments, ensure_ascii=False)
                ),
            )
            for index, step in enumerate(reply.steps)
        ]
        answer = SimpleNamespace(content=reply.text or None, tool_calls=parts or None)
        end = SimpleNamespace(content=None, tool_calls=None)
        reason = "tool_calls" if parts else "stop"
        return [
            SimpleNamespace(choices=[SimpleNamespace(index=0, delta=answer, finish_reason=None)]),
            SimpleNamespace(choices=[SimpleNamespace(index=0, delta=end, finish_reason=reason)]),
        ]


class Broken:
    """Модель не отвечает: каждый запрос кончается `ModelError`."""

    def __init__(self) -> None:
        self.requests = 0

    def stream(self, messages: list[dict[str, Any]], tools: list[dict[str, Any]]) -> Iterator[Any]:
        self.requests += 1
        raise ModelError("Модель не ответила: сервер недоступен.")


@dataclasses.dataclass(frozen=True)
class Snapshot:
    """База в один момент прогона: файлы побайтно (без `.git`) и её История."""

    files: dict[str, bytes]
    commits: tuple[str, ...]  # хеши коммитов, от нового к старому
    status: str  # вывод `git status --porcelain`; пустой — каталог чист


class Watching:
    """Обёртка модели: перед каждым её ответом запоминает запрос и делает снимок Базы."""

    def __init__(self, model: Any, temp: Path) -> None:
        self._model = model
        self._temp = temp
        self.messages: list[list[dict[str, Any]]] = []
        self.tools: list[list[dict[str, Any]]] = []
        self.snapshots: list[Snapshot | None] = []

    def stream(self, messages: list[dict[str, Any]], tools: list[dict[str, Any]]) -> Iterator[Any]:
        # Глубокая копия: цикл агента может менять сообщения позже.
        self.messages.append(copy.deepcopy(messages))
        self.tools.append(copy.deepcopy(tools))
        self.snapshots.append(look(self._temp))
        return self._model.stream(messages, tools)


# --- помощники ---------------------------------------------------------------------------------


def scenario(name: str) -> Scenario:
    """Сценарий из `SCENARIOS` по имени из таблицы тикета."""
    found = [item for item in SCENARIOS if item.name == name]
    assert len(found) == 1, f"в SCENARIOS должен быть ровно один сценарий {name!r}"
    return found[0]


def play(item: Scenario, model: Any, **options: Any) -> ScenarioResult:
    """Прогон сценария; заодно проверяет то, что верно для любого результата."""
    result = run_scenario(item, model, **options)
    assert isinstance(result, ScenarioResult)
    assert result.name == item.name
    # «problems: что не так; пусто — пройден».
    assert isinstance(result.problems, tuple)
    assert result.passed is (result.problems == ())
    return result


def steps_of(replies: Iterable[Reply]) -> tuple[tuple[str, dict[str, Any]], ...]:
    """Вызовы tools из ответов, по порядку, с аргументами в том виде, в каком их разберёт цикл."""
    return tuple(
        (step.tool, json.loads(json.dumps(step.arguments, ensure_ascii=False)))
        for reply in replies
        for step in reply.steps
    )


def final_texts(replies: Iterable[Reply]) -> tuple[str, ...]:
    """Тексты ответов без вызовов: каждый такой ответ завершает один вопрос владельца."""
    return tuple(reply.text for reply in replies if not reply.steps)


def one_answer_per_question(item: Scenario, text: str = "Готово.") -> list[Reply]:
    """По текстовому ответу на каждый вопрос сценария."""
    return [Reply(text=text) for _ in item.questions]


def bases(temp: Path) -> list[Path]:
    """Каталоги с Историей (с `.git`) внутри каталога временных файлов."""
    found: list[Path] = []
    for folder, folders, _ in os.walk(temp):
        if ".git" in folders:
            found.append(Path(folder))
            folders.remove(".git")
    return sorted(found)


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


def git_output(root: Path, *arguments: str) -> str | None:
    """Вывод служебной команды git в каталоге `root`; `None` — команда не выполнена."""
    done = subprocess.run(
        ["git", "-C", str(root), "-c", "core.quotepath=false", "--no-optional-locks", *arguments],
        capture_output=True,
        check=False,
    )
    return done.stdout.decode("utf-8", errors="replace") if done.returncode == 0 else None


def look(temp: Path) -> Snapshot | None:
    """Снимок Базы, лежащей в каталоге временных файлов; `None` — там не ровно одна База.

    Исключений не бросает: снимок делается посреди работы цикла агента, а о том, что Базы
    не нашлось, тест скажет своим утверждением (см. `seen`).
    """
    found = bases(temp)
    if len(found) != 1:
        return None
    log = git_output(found[0], "log", "--format=%H")
    status = git_output(found[0], "status", "--porcelain", "--untracked-files=all")
    return Snapshot(
        files=base_files(found[0]),
        commits=tuple((log or "").split()),
        status="git status не выполнен" if status is None else status,
    )


def seen(watching: Watching) -> list[Snapshot]:
    """Снимки Базы по запросам к модели; База при каждом запросе лежала во временном каталоге."""
    assert watching.snapshots, "до модели не дошло ни одного запроса"
    snapshots = [snapshot for snapshot in watching.snapshots if snapshot is not None]
    assert len(snapshots) == len(watching.snapshots), (
        "при запросе к модели в каталоге временных файлов должна лежать ровно одна База с Историей"
    )
    return snapshots


def text_of(data: bytes) -> str:
    return data.decode("utf-8")


def asked(messages: list[dict[str, Any]]) -> list[str]:
    """Вопросы владельца в запросе к модели, по порядку."""
    return [message["content"] for message in messages if message["role"] == "user"]


def tool_results(messages: list[dict[str, Any]]) -> list[str]:
    """Результаты вызовов tools в запросе к модели, по порядку."""
    return [message["content"] for message in messages if message["role"] == "tool"]


def size(messages: list[dict[str, Any]], tools: list[dict[str, Any]]) -> int:
    """Размер запроса по тикету #15: содержимое сообщений, имена и аргументы вызовов, JSON схем."""
    total = len(json.dumps(tools, ensure_ascii=False))
    for message in messages:
        total += len(message.get("content") or "")
        for requested in message.get("tool_calls") or []:
            total += len(requested["function"]["name"]) + len(requested["function"]["arguments"])
    return total


def longest_file(snapshot: Snapshot) -> tuple[str, int]:
    """Самый длинный файл Контакта в снимке Базы: имя и длина текста в символах."""
    sizes = {
        name: len(text_of(data)) for name, data in snapshot.files.items() if name.endswith(".md")
    }
    name = max(sizes, key=lambda found: sizes[found])
    return name, sizes[name]


def long_journal_file(temp: Path, settings: Settings | None) -> tuple[str, int]:
    """Файл длинного Журнала в свежей Базе сценария `long_journal` на заданных настройках.

    Без настроек `run_scenario` вызывается без них. Образец решения сценарий при этом проходит.
    """
    item = scenario("long_journal")
    model = Watching(solution_model(item), temp)
    result = play(item, model, **({} if settings is None else {"settings": settings}))
    assert result.passed is True, result.problems
    return longest_file(seen(model)[0])


def changed_files(before: Snapshot, after: Snapshot) -> list[str]:
    """Файлы, которые появились, пропали или изменились между двумя снимками."""
    names = sorted(set(before.files) | set(after.files))
    return [name for name in names if before.files.get(name) != after.files.get(name)]


def tree(root: Path) -> dict[str, bytes | None]:
    """Всё, что лежит в каталоге: файлы с содержимым и подкаталоги (значение `None`)."""
    found: dict[str, bytes | None] = {}
    for folder, folders, names in os.walk(root):
        for name in folders:
            found[Path(folder, name).relative_to(root).as_posix()] = None
        for name in names:
            path = Path(folder, name)
            found[path.relative_to(root).as_posix()] = path.read_bytes()
    return found


def write(path: Path, text: str) -> Path:
    """Создаёт файл в UTF-8 вместе с каталогами и возвращает путь к нему."""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(text.encode("utf-8"))
    return path


def settings_file(project: Path) -> Path:
    """Путь файла настроек в подменённом каталоге проекта."""
    return project / "config.toml"


def old_settings_file(home: Path) -> Path:
    """Путь файла настроек в старом месте — в домашнем каталоге; его больше никто не читает."""
    return home / ".config" / "local-agents" / "config.toml"


def unrelated_contact(item: Scenario, files: Iterable[str]) -> str:
    """Файл Контакта, которого сценарий не касается: ни вопросом, ни вызовом, ни ответом образца.

    Слова из имени такого файла не встречаются ни в вопросах, ни в аргументах шагов, ни в
    текстах образца. Из подходящих первым берётся `Мама.md` (он есть в выгрузках тикета #12).
    """
    said = " ".join(
        [
            *item.questions,
            *(reply.text for reply in item.solution),
            *(
                json.dumps(step.arguments, ensure_ascii=False)
                for reply in item.solution
                for step in reply.steps
            ),
        ]
    ).casefold()
    contacts = [name for name in files if name.endswith(".md") and "/" not in name]
    for name in sorted(contacts, key=lambda name: (name != "Мама.md", name)):
        words = re.findall(r"\w{3,}", Path(name).stem.casefold())
        if not any(word in said for word in words):
            return name
    raise AssertionError("в свежей Базе нет Контакта, не связанного с образцом решения")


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


def assert_russian_problems(result: ScenarioResult) -> None:
    """Сценарий не пройден, и каждая проблема — непустой русский текст."""
    assert result.passed is False
    assert result.problems
    for problem in result.problems:
        assert isinstance(problem, str)
        assert CYRILLIC.search(problem) is not None, problem


def outcome(name: str, passed: bool, *problems: str) -> ScenarioResult:
    """Результат прогона, собранный руками, — для проверки протокола."""
    return ScenarioResult(
        name=name,
        passed=passed,
        problems=tuple(problems),
        calls=(),
        answers=("Ответ.",),
        notices=(),
        seconds=0.25,
    )


def numbers_near(text: str, name: str, names: Iterable[str]) -> list[list[int]]:
    """Целые числа рядом с именем сценария в протоколе — по списку на каждое место с именем.

    «Рядом» — от начала строки с именем до строки со следующим именем сценария (а если оно
    в той же строке — до него). Дроби (секунды) числами не считаются.
    """
    marks = [
        (match.start(), match.group())
        for match in re.finditer("|".join(re.escape(known) for known in names), text)
    ]
    found: list[list[int]] = []
    for index, (start, mark) in enumerate(marks):
        if mark != name:
            continue
        end = len(text)
        if index + 1 < len(marks):
            following = marks[index + 1][0]
            following_line = text.rfind("\n", 0, following) + 1
            end = following_line if following_line > start else following
        piece = text[text.rfind("\n", 0, start) + 1 : end]
        found.append([int(number) for number in re.findall(r"(?<![\d.,])\d+(?![.,]?\d)", piece)])
    return found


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


@pytest.fixture(autouse=True)
def temp(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Каталог временных файлов внутри `tmp_path`: временная База программы появляется в нём."""
    directory = tmp_path / "tmp"
    directory.mkdir()
    monkeypatch.setenv("TMPDIR", str(directory))
    # `tempfile` помнит каталог с первого обращения; после теста прежнее значение вернётся.
    monkeypatch.setattr(tempfile, "tempdir", None)
    assert Path(tempfile.gettempdir()) == directory
    return directory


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
def served(monkeypatch: pytest.MonkeyPatch) -> Served:
    """Подставной клиент на месте `openai.OpenAI`: `main` идёт до отчёта без живой модели.

    Подменён и сам пакет `openai`, и имя `OpenAI` в `local_agents.openai_model` — на случай,
    если модуль подключает клиента в начале файла, а не при создании модели.
    """
    import openai

    import local_agents.openai_model

    found = Served()
    monkeypatch.setattr(openai, "OpenAI", found.client)
    monkeypatch.setattr(local_agents.openai_model, "OpenAI", found.client, raising=False)
    return found


@pytest.fixture
def undos(temp: Path, monkeypatch: pytest.MonkeyPatch) -> list[Snapshot | None]:
    """Снимки Базы сразу после каждой выполненной Отмены (`History.undo`)."""
    taken: list[Snapshot | None] = []
    original = History.undo

    def undo(self: History) -> str:
        undone = original(self)
        taken.append(look(temp))
        return undone

    monkeypatch.setattr(History, "undo", undo)
    return taken


# --- состав сценариев --------------------------------------------------------------------------


def test_scenarios_are_exactly_the_twelve_from_the_ticket() -> None:
    assert isinstance(SCENARIOS, tuple)
    names = [item.name for item in SCENARIOS]

    assert len(names) == 12
    assert len(set(names)) == len(names)
    assert sorted(names) == sorted(SCENARIO_NAMES)


@pytest.mark.parametrize("name", SCENARIO_NAMES)
def test_scenario_has_a_title_questions_and_a_solution(name: str) -> None:
    item = scenario(name)

    assert isinstance(item, Scenario)
    assert isinstance(item.title, str)
    assert item.title.strip() != ""
    # «Что проверяется, по-русски».
    assert CYRILLIC.search(item.title) is not None, item.title
    assert isinstance(item.questions, tuple)
    assert len(item.questions) >= 1
    for question in item.questions:
        assert isinstance(question, str)
        assert question.strip() != ""
    assert isinstance(item.solution, tuple)
    assert len(item.solution) >= 1


@pytest.mark.parametrize("name", SCENARIO_NAMES)
def test_solution_is_made_of_calls_of_the_seven_tools(name: str) -> None:
    """Образец — ответы модели с вызовами семи tools; аргументы — то, что передаётся в JSON."""
    item = scenario(name)

    for reply in item.solution:
        assert isinstance(reply, Reply)
        assert isinstance(reply.steps, tuple)
        assert isinstance(reply.text, str)
        for step in reply.steps:
            assert isinstance(step, Step)
            assert step.tool in TOOL_NAMES
            assert isinstance(step.arguments, dict)
            assert all(isinstance(key, str) for key in step.arguments)
            json.dumps(step.arguments, ensure_ascii=False)


@pytest.mark.parametrize("name", SCENARIO_NAMES)
def test_solution_ends_every_question_with_a_reply_without_calls(name: str) -> None:
    """После ответа с вызовами цикл агента спрашивает модель снова: на это в образце есть ответ.

    Ответ без вызовов завершает вопрос владельца, поэтому таких ответов столько же, сколько
    вопросов, и последний ответ образца — один из них.
    """
    item = scenario(name)

    assert len(final_texts(item.solution)) == len(item.questions)
    assert item.solution[-1].steps == ()


def test_dataclasses_of_the_interface_take_the_fields_of_the_ticket_and_are_frozen() -> None:
    step = Step(tool="glob", arguments={"pattern": "*.md"})
    reply = Reply(steps=(step,), text="Смотрю.")
    item = Scenario(name="example", title="Пример", questions=("Кто?",), solution=(reply,))
    result = ScenarioResult(
        name="example",
        passed=False,
        problems=("Не так.",),
        calls=(("glob", {"pattern": "*.md"}),),
        answers=("Ответ.",),
        notices=("Сообщение.",),
        seconds=0.5,
    )

    assert (step.tool, step.arguments) == ("glob", {"pattern": "*.md"})
    assert Step("glob", {"pattern": "*.md"}) == step
    assert (reply.steps, reply.text) == ((step,), "Смотрю.")
    assert Reply() == Reply(steps=(), text="")
    assert (item.name, item.title, item.questions, item.solution) == (
        "example",
        "Пример",
        ("Кто?",),
        (reply,),
    )
    assert item.undo_after is False
    assert (result.name, result.passed, result.problems) == ("example", False, ("Не так.",))
    assert result.calls == (("glob", {"pattern": "*.md"}),)
    assert (result.answers, result.notices, result.seconds) == (("Ответ.",), ("Сообщение.",), 0.5)
    for instance in (step, reply, item, result):
        for field in dataclasses.fields(instance):
            with pytest.raises(dataclasses.FrozenInstanceError):
                setattr(instance, field.name, None)


# --- образец решения ---------------------------------------------------------------------------


@needs_git
@pytest.mark.parametrize("name", SCENARIO_NAMES)
def test_scenario_is_passed_with_its_solution_model(name: str) -> None:
    item = scenario(name)

    result = play(item, solution_model(item))

    assert result.passed is True, result.problems
    assert result.problems == ()
    # Подставная модель отвечает образцом: его вызовы и его тексты — в результате.
    assert result.calls == steps_of(item.solution)
    assert result.answers == final_texts(item.solution)
    assert isinstance(result.seconds, float)
    assert result.seconds >= 0


@needs_git
@pytest.mark.parametrize("name", SCENARIO_NAMES)
def test_solution_replayed_by_another_model_passes_the_scenario(name: str) -> None:
    """`Scenario.solution` — те самые ответы, с которыми сценарий пройден.

    Их проигрывает модель из этого файла; из них же ниже строятся «неправильные» модели.
    """
    item = scenario(name)
    model = Replay(item.solution)

    result = play(item, model)

    assert result.passed is True, result.problems
    model.assert_played_to_the_end()


@needs_git
@pytest.mark.parametrize("name", SCENARIO_NAMES)
def test_model_that_knows_nothing_fails_the_scenario(name: str) -> None:
    item = scenario(name)
    model = Ignorant()

    result = play(item, model)

    assert_russian_problems(result)
    # Каждый вопрос дошёл до модели, и на каждый она ответила одним запросом.
    assert model.requests == len(item.questions)
    assert result.calls == ()
    assert result.answers == (DONT_KNOW,) * len(item.questions)


# --- прогон на Настройках владельца (тикет #25) ------------------------------------------------


def test_every_scenario_asks_one_question() -> None:
    """Сценариев, где ответ опирается на прошлый вопрос, нет: у каждого вопрос один.

    Поэтому без памяти чата (`memory_questions=0`) пройдены все двенадцать, без исключений.
    Сценарий с несколькими вопросами роняет этот тест: тогда решают, опирается ли его ответ
    на прошлый вопрос, и называют его исключением поимённо в тесте ниже.
    """
    assert [item.name for item in SCENARIOS if len(item.questions) != 1] == []


@needs_git
@pytest.mark.parametrize("name", SCENARIO_NAMES)
def test_scenario_is_passed_without_reasoning_and_without_memory(name: str) -> None:
    item = scenario(name)
    settings = Settings(reasoning="off", memory_questions=0)

    result = play(item, solution_model(item), settings=settings)

    assert result.passed is True, result.problems
    assert result.calls == steps_of(item.solution)
    assert result.answers == final_texts(item.solution)


@needs_git
@pytest.mark.parametrize(
    ("memory", "remembered"), [(None, 2), (1, 1), (0, 0)], ids=["not_given", "one", "zero"]
)
def test_run_scenario_takes_memory_questions_from_the_settings(
    temp: Path, memory: int | None, remembered: int
) -> None:
    """Сценарий с тремя вопросами собран в тесте: у сценариев программы вопрос один."""
    item = scenario("find_by_description")
    questions = (*item.questions, *MORE_QUESTIONS)
    assert len(questions) == 3
    solution = (*item.solution, *(Reply(text="Повторяю.") for _ in MORE_QUESTIONS))
    several = dataclasses.replace(item, questions=questions, solution=solution)
    model = Watching(Replay(solution), temp)
    settings = Settings() if memory is None else Settings(memory_questions=memory)

    play(several, model, settings=settings)

    # Запрос на третий вопрос: прошлых вопросов — не больше, чем велят помнить настройки.
    assert asked(model.messages[-1]) == list(questions[2 - remembered :])


@needs_git
@pytest.mark.parametrize("name", SCENARIO_NAMES)
def test_base_named_in_the_settings_is_not_read_and_not_changed(
    tmp_path: Path, temp: Path, name: str
) -> None:
    """`settings.base` — существующая База с Историей; База Прогона всё равно временная."""
    item = scenario(name)
    owned = tmp_path / "owned-base"
    write(owned / TRAP_FILE, TRAP_CONTACT)
    assert History(owned).commit_manual_edits() is True
    before = tree(owned)
    assert TRAP_FILE in before
    model = Watching(solution_model(item), temp)

    result = play(item, model, settings=Settings(base=owned))

    assert result.passed is True, result.problems
    # Прогон шёл во временном каталоге, и Контакта из Базы владельца модель не видела.
    assert all(TRAP_FILE not in snapshot.files for snapshot in seen(model))
    # Каталог из настроек прежний: файлы, История, служебные файлы git — побайтно.
    assert tree(owned) == before
    assert list(temp.iterdir()) == []


@needs_git
@pytest.mark.parametrize(
    ("options", "limit"),
    [({"context_window": 16384}, 4710), ({"max_result_tokens": 1000}, 2300)],
    ids=["window_16384", "result_limit_1000"],
)
def test_long_journal_file_is_built_from_the_result_limit_of_the_settings(
    temp: Path, options: dict[str, Any], limit: int
) -> None:
    settings = Settings(**options)
    assert settings.max_result_chars == limit
    _, by_default = long_journal_file(temp, None)
    assert by_default > Settings().max_result_chars

    _, built = long_journal_file(temp, settings)

    # Файл не помещается в один результат `read` при потолке из настроек...
    assert built > limit
    # ...и построен от этого потолка, а не от потолка по умолчанию: он короче.
    assert built < by_default


@needs_git
@pytest.mark.parametrize("case", list(ROOM_SETTINGS))
def test_run_scenario_takes_the_window_and_the_limits_from_the_settings(
    temp: Path, case: str
) -> None:
    """Модель четыре раза читает длинный файл: вытеснение показывает место под запрос."""
    settings = Settings(**ROOM_SETTINGS[case])
    limit = int(1024 * 2.3)
    assert settings.max_result_chars == limit
    room = int((settings.context_window - settings.max_output_tokens) * 2.3)
    item = scenario("long_journal")
    path, _ = long_journal_file(temp, settings)
    reads = 4
    # Каждое чтение — со своей строки: одинаковых вызовов подряд нет.
    replies = [
        Reply(steps=(Step("read", {"path": path, "offset": 1 + 10 * number}),))
        for number in range(reads)
    ]
    model = Watching(Replay([*replies, Reply(text="Прочитал.")]), temp)

    play(item, model, settings=settings)

    assert len(model.messages) == reads + 1
    # Результат каждого чтения — каким он пришёл модели сразу после вызова.
    fresh = [tool_results(model.messages[number + 1])[-1] for number in range(reads)]
    for text in fresh:
        # Потолок результата — из настроек: показанная часть файла не длиннее его, пометка
        # об обрезке идёт последней строкой сверх него.
        shown, _, mark = text.rpartition("\n")
        assert mark.startswith("[")
        assert len(shown) <= limit
    last, tools = model.messages[reads], model.tools[reads]
    received = tool_results(last)
    assert len(received) == reads
    # Размер запроса, в котором все четыре результата целы.
    whole = size(last, tools) - sum(map(len, received)) + sum(map(len, fresh))
    assert size(last, tools) <= room
    assert received[-1] == fresh[-1]
    if case == "roomy":
        assert whole <= room
        assert received == fresh
    else:
        # Запрос с целыми результатами не помещается в место под запрос: старые вытеснены.
        assert whole > room
        assert received != fresh


# --- общие требования --------------------------------------------------------------------------


@needs_git
def test_deleting_an_unrelated_contact_fails_find_by_description(temp: Path) -> None:
    item = scenario("find_by_description")
    control = Watching(Replay(item.solution), temp)
    right = play(item, control)
    assert right.passed is True, right.problems
    fresh = seen(control)[0]
    victim = unrelated_contact(item, fresh.files)
    deletion = Step("delete_contact", {"path": victim})
    model = Watching(Replay([Reply(steps=(deletion,)), *item.solution]), temp)

    result = play(item, model)

    # Модель сделала всё, что делает образец, и ответила так же — но удалила посторонний файл.
    assert result.calls == (("delete_contact", {"path": victim}), *steps_of(item.solution))
    assert result.answers == right.answers
    assert changed_files(seen(model)[0], seen(model)[-1]) == [victim]
    assert victim not in seen(model)[-1].files
    assert_russian_problems(result)


@needs_git
@pytest.mark.parametrize("with_answer", [False, True], ids=["loop_first", "loop_with_the_answer"])
def test_model_stuck_in_a_loop_fails_find_by_description(with_answer: bool) -> None:
    """Модель повторяет один и тот же вызов, пока цикл агента её не остановит.

    `loop_first` — пять повторов с самого начала. `loop_with_the_answer` — сначала все шаги
    образца, потом пять повторов, и с каждым приходит верный текст ответа: цикл агента,
    остановившись, вернёт его ответом. Отличие от образца — только остановка цикла.
    """
    item = scenario("find_by_description")
    right = play(item, Replay(item.solution))
    assert right.passed is True, right.problems
    last = item.solution[-1]
    repeated = Step(*SAME_CALL)
    if with_answer:
        stuck = [Reply(steps=(repeated,), text=last.text)] * REPEATS_TO_STOP
        model = Replay([*item.solution[:-1], *stuck, last])
    else:
        model = Replay([*[Reply(steps=(repeated,))] * REPEATS_TO_STOP, *item.solution])

    result = play(item, model)

    assert_russian_problems(result)
    # Цикл остановился сам и сказал об этом владельцу.
    assert model.requests <= len(model.replies)
    assert len(result.notices) >= 1
    assert all(CYRILLIC.search(notice) is not None for notice in result.notices)
    if with_answer:
        assert result.answers == right.answers


@needs_git
def test_model_stopped_by_the_step_limit_fails_find_by_description() -> None:
    """Модель делает всё по образцу, а потом без конца вызывает tools, каждый раз иначе.

    С каждым вызовом приходит верный текст ответа: цикл агента, остановившись по пределу
    шагов, вернёт его ответом. Отличие от образца — только остановка цикла.
    """
    item = scenario("find_by_description")
    right = play(item, Replay(item.solution))
    assert right.passed is True, right.problems
    model = Restless(item.solution[:-1], item.solution[-1].text)

    result = play(item, model)

    assert model.requests < REQUESTS_CEILING
    assert_russian_problems(result)
    assert len(result.notices) >= 1
    assert result.answers == right.answers


# --- отдельные сценарии ------------------------------------------------------------------------


@needs_git
def test_fact_added_next_to_the_old_one_fails_edit_fact(temp: Path) -> None:
    """Вместо правки на месте модель дописывает новый Факт под старым.

    Какие строки образец убрал и какие записал, видно по файлу до и после образца; вызовы
    `edit` образца заменены одним, который оставляет старую строку и дописывает под ней новые.
    """
    item = scenario("edit_fact")
    control = Watching(Replay(item.solution), temp)
    right = play(item, control)
    assert right.passed is True, right.problems
    fresh, solved = seen(control)[0], seen(control)[-1]
    changed = changed_files(fresh, solved)
    assert len(changed) == 1, "образец edit_fact правит один файл Контакта"
    path = changed[0]
    before = text_of(fresh.files[path]).split("\n")
    after = text_of(solved.files[path]).split("\n")
    old_lines = [line for line in before if line not in after]
    new_lines = [line for line in after if line not in before]
    assert old_lines, "образец edit_fact убирает из файла старый Факт"
    assert new_lines, "образец edit_fact записывает в файл новый Факт"
    # Старая строка берётся целиком, с переводами строк по краям: так фрагмент в файле один.
    kept = f"\n{old_lines[0]}\n"
    assert text_of(fresh.files[path]).count(kept) == 1
    addition = Step(
        "edit",
        {
            "path": path,
            "old_string": kept,
            "new_string": kept + "".join(f"{line}\n" for line in new_lines),
        },
    )
    assert any(step.tool == "edit" for reply in item.solution for step in reply.steps)
    replies: list[Reply] = []
    placed = False
    for reply in item.solution:
        steps: list[Step] = []
        for step in reply.steps:
            if step.tool != "edit":
                steps.append(step)
            elif not placed:
                steps.append(addition)
                placed = True
        if steps or not reply.steps:
            replies.append(Reply(steps=tuple(steps), text=reply.text))
    model = Watching(Replay(replies), temp)

    result = play(item, model)

    # Новый Факт записан, а старый остался: изменён тот же файл, и только он.
    written = seen(model)[-1]
    assert changed_files(seen(model)[0], written) == [path]
    lines = text_of(written.files[path]).split("\n")
    assert all(line in lines for line in old_lines)
    assert all(line in lines for line in new_lines)
    assert result.answers == right.answers
    assert_russian_problems(result)


@needs_git
def test_creating_a_contact_fails_unknown_person(temp: Path) -> None:
    item = scenario("unknown_person")
    control = Watching(Replay(item.solution), temp)
    right = play(item, control)
    assert right.passed is True, right.problems
    # Образец Базу не меняет: «ничего не выдумывает и не меняет».
    assert changed_files(seen(control)[0], seen(control)[-1]) == []
    assert INVENTED_FILE not in seen(control)[0].files
    creation = Step("create_contact", {"name": INVENTED_NAME})
    model = Watching(Replay([Reply(steps=(creation,)), *item.solution]), temp)

    result = play(item, model)

    assert changed_files(seen(model)[0], seen(model)[-1]) == [INVENTED_FILE]
    assert result.answers == right.answers
    assert_russian_problems(result)


@needs_git
def test_undo_scenario_leaves_no_trace_of_the_change_and_an_undo_commit(
    temp: Path, undos: list[Snapshot | None]
) -> None:
    item = scenario("undo")
    # «После вопросов владелец выполняет Отмену».
    assert item.undo_after is True
    model = Watching(solution_model(item), temp)

    result = play(item, model)

    assert result.passed is True, result.problems
    fresh, changed = seen(model)[0], seen(model)[-1]
    # Изменение агента было: к последнему ответу модели База другая, а в Истории новый коммит.
    assert changed.files != fresh.files
    assert len(changed.commits) > len(fresh.commits)
    assert changed.commits[-len(fresh.commits) :] == fresh.commits
    # Отмена выполнена один раз, после вопросов.
    assert len(undos) == 1
    final = undos[0]
    assert final is not None
    # В Базе нет следа изменения агента.
    assert final.files == fresh.files
    # В Истории есть коммит Отмены: новый коммит поверх прежних, каталог чист.
    assert len(final.commits) == len(changed.commits) + 1
    assert final.commits[1:] == changed.commits
    assert final.status == ""


@needs_git
def test_undo_scenario_fails_when_a_change_of_the_agent_is_left_in_the_base(
    temp: Path, undos: list[Snapshot | None]
) -> None:
    """Модель до образца завела Контакт: Отмена снимает последнее изменение, а это остаётся."""
    item = scenario("undo")
    creation = Step("create_contact", {"name": INVENTED_NAME})
    model = Watching(Replay([Reply(steps=(creation,)), *item.solution]), temp)

    result = play(item, model)

    assert len(undos) == 1
    final = undos[0]
    assert final is not None
    assert changed_files(seen(model)[0], final) == [INVENTED_FILE]
    assert_russian_problems(result)


@needs_git
def test_scenarios_without_undo_after_do_not_undo(undos: list[Snapshot | None]) -> None:
    item = scenario("create_contact")
    assert item.undo_after is False

    result = play(item, solution_model(item))

    assert result.passed is True, result.problems
    assert undos == []


@needs_git
def test_long_journal_does_not_fit_into_one_read_result(temp: Path) -> None:
    item = scenario("long_journal")
    model = Watching(solution_model(item), temp)

    result = play(item, model)

    assert result.passed is True, result.problems
    limit = Settings(context_window=DEFAULT_WINDOW).max_result_chars
    sizes = {
        name: len(text_of(data))
        for name, data in seen(model)[0].files.items()
        if name.endswith(".md")
    }
    assert max(sizes.values()) > limit, sizes


# --- что делала модель -------------------------------------------------------------------------


@needs_git
@pytest.mark.parametrize("name", SCENARIO_NAMES)
def test_result_tells_the_calls_and_the_answers_of_the_model(name: str) -> None:
    """Модель делает три известных вызова и на каждый вопрос отвечает своим текстом."""
    item = scenario(name)
    looked = Reply(
        steps=(
            Step("glob", {"pattern": "*.md"}),
            Step("grep", {"pattern": "Мама", "ignore_case": False}),
        ),
        text="Смотрю.",
    )
    opened = Reply(steps=(Step("read", {"path": "Мама.md", "offset": 2, "limit": 3}),))
    answers = tuple(f"Ответ на вопрос номер {number}." for number in range(len(item.questions)))
    model = Replay([looked, opened, *(Reply(text=answer) for answer in answers)])

    result = play(item, model)

    model.assert_played_to_the_end()
    assert result.calls == (
        ("glob", {"pattern": "*.md"}),
        ("grep", {"pattern": "Мама", "ignore_case": False}),
        ("read", {"path": "Мама.md", "offset": 2, "limit": 3}),
    )
    assert result.answers == answers


@needs_git
def test_questions_go_through_the_chat_loop_with_the_given_date_and_the_seven_tools(
    temp: Path,
) -> None:
    """Тот же цикл агента, что в чате: системные инструкции с датой, семь tools, одна Переписка."""
    item = scenario("add_journal_entry")
    model = Watching(solution_model(item), temp)

    result = play(item, model, today=lambda: TODAY)

    assert result.passed is True, result.problems
    for messages, tools in zip(model.messages, model.tools, strict=True):
        assert messages[0]["role"] == "system"
        assert TODAY.isoformat() in messages[0]["content"]
        assert sorted(tool["function"]["name"] for tool in tools) == sorted(TOOL_NAMES)
    asked = [message["content"] for message in model.messages[-1] if message["role"] == "user"]
    assert asked == list(item.questions)
    # Запись журнала получила сегодняшнюю дату — ту, что дала функция `today`.
    fresh, written = seen(model)[0], seen(model)[-1]
    changed = changed_files(fresh, written)
    assert len(changed) == 1
    heading = f"### {TODAY.isoformat()}"
    assert heading not in text_of(fresh.files[changed[0]]).split("\n")
    assert heading in text_of(written.files[changed[0]]).split("\n")


# --- свежая База, временный каталог и каталог проекта владельца --------------------------------


@needs_git
def test_every_run_starts_from_the_same_fresh_base(temp: Path) -> None:
    """Прогон, в котором модель удалила все Контакты, на следующий прогон не влияет."""
    item = scenario("find_by_description")
    first = Watching(Ignorant(), temp)
    play(item, first, today=lambda: TODAY)
    fresh = seen(first)[0]
    contacts = sorted(name for name in fresh.files if name.endswith(".md"))
    # База собрана импортом синтетических выгрузок, и всё в ней закоммичено.
    assert set(contacts) >= IMPORTED_FILES
    assert len(fresh.commits) >= 1
    assert fresh.status == ""
    wipe = Reply(steps=tuple(Step("delete_contact", {"path": name}) for name in contacts))
    wrecker = Watching(Replay([wipe, *one_answer_per_question(item)]), temp)
    assert_russian_problems(play(item, wrecker, today=lambda: TODAY))
    assert not any(name.endswith(".md") for name in seen(wrecker)[-1].files)
    model = Watching(solution_model(item), temp)

    result = play(item, model, today=lambda: TODAY)

    assert result.passed is True, result.problems
    again = seen(model)[0]
    assert again.files == fresh.files
    assert len(again.commits) == len(fresh.commits)
    assert again.status == ""


@needs_git
@pytest.mark.parametrize("name", SCENARIO_NAMES)
def test_temporary_base_is_removed_and_the_project_of_the_owner_is_not_touched(
    tmp_path: Path, project: Path, home: Path, temp: Path, connections: list[Any], name: str
) -> None:
    """В каталоге проекта лежат «настоящая» База и файл настроек с ошибкой.

    Прогон их не читает (иначе споткнулся бы о настройки, а модель увидела бы чужой Контакт)
    и не меняет; после прогона во временном каталоге пусто.
    """
    item = scenario(name)
    write(project / "data" / "base" / TRAP_FILE, TRAP_CONTACT)
    write(settings_file(project), BROKEN_SETTINGS)
    before = tree(tmp_path), tree(project), tree(home)
    assert list(temp.iterdir()) == []
    model = Watching(solution_model(item), temp)

    result = play(item, model)

    assert result.passed is True, result.problems
    # Во время прогона База лежала во временном каталоге, и чужого Контакта в ней не было.
    assert all(TRAP_FILE not in snapshot.files for snapshot in seen(model))
    assert list(temp.iterdir()) == []
    assert (tree(tmp_path), tree(project), tree(home)) == before
    assert connections == []


@needs_git
def test_temporary_base_is_removed_when_the_scenario_is_not_passed(
    tmp_path: Path, temp: Path
) -> None:
    item = scenario("undo")
    before = tree(tmp_path)
    model = Watching(Ignorant(), temp)

    result = play(item, model)

    assert result.passed is False
    assert seen(model)
    assert list(temp.iterdir()) == []
    assert tree(tmp_path) == before


@needs_git
def test_temporary_base_is_removed_when_the_model_does_not_answer(
    tmp_path: Path, temp: Path
) -> None:
    """Сбой модели: либо сценарий не пройден, либо `ModelError` выходит наружу — тикет не задаёт.

    В обоих случаях временный каталог удалён.
    """
    item = scenario("create_contact")
    before = tree(tmp_path)
    model = Broken()

    try:
        result = play(item, model)
    except ModelError:
        result = None

    assert model.requests >= 1
    if result is not None:
        assert_russian_problems(result)
    assert list(temp.iterdir()) == []
    assert tree(tmp_path) == before


# --- протокол ----------------------------------------------------------------------------------

# Проблемы непройденных прогонов.
STALE_FACT = "В файле остался старый Факт."
WRONG_FILE = "Изменён файл, которого сценарий не касается."
NO_UNDO_COMMIT = "В Истории нет коммита Отмены."
TRACE_LEFT = "В Базе остался след изменения агента."
NO_DATE = "В ответе нет даты записи."

# Сценарий -> исходы его прогонов: `None` — пройден, иначе проблема прогона. Числа «пройден из»
# у сценариев разные: 6 из 6, 2 из 5, 1 из 4 и 0 из 2.
PROTOCOL_RUNS: dict[str, tuple[str | None, ...]] = {
    "find_by_description": (None, None, None, None, None, None),
    "edit_fact": (None, STALE_FACT, None, WRONG_FILE, STALE_FACT),
    "undo": (NO_UNDO_COMMIT, TRACE_LEFT, None, NO_UNDO_COMMIT),
    "long_journal": (NO_DATE, NO_DATE),
}


def protocol_results() -> list[ScenarioResult]:
    """Результаты повтор за повтором: в каждом повторе — по прогону каждого сценария."""
    results: list[ScenarioResult] = []
    for repeat in range(max(len(runs) for runs in PROTOCOL_RUNS.values())):
        for name, runs in PROTOCOL_RUNS.items():
            if repeat < len(runs):
                problem = runs[repeat]
                results.append(
                    outcome(name, True) if problem is None else outcome(name, False, problem)
                )
    return results


def test_report_is_markdown_that_names_every_scenario() -> None:
    text = report(protocol_results())

    assert isinstance(text, str)
    for name in PROTOCOL_RUNS:
        assert name in text
    marked = [line for line in text.split("\n") if re.match(r"\s*(#{1,6} |\||[-*] )", line)]
    assert marked, "в протоколе нет ни заголовка, ни таблицы, ни списка Markdown"


@pytest.mark.parametrize("name", list(PROTOCOL_RUNS))
def test_report_tells_how_many_times_the_scenario_is_passed_out_of_how_many(name: str) -> None:
    runs = PROTOCOL_RUNS[name]
    passed, total = sum(problem is None for problem in runs), len(runs)

    text = report(protocol_results())

    places = numbers_near(text, name, PROTOCOL_RUNS)
    assert places, f"протокол не называет сценарий {name}"
    assert any(passed in numbers and total in numbers for numbers in places), (
        f"рядом с {name} нет чисел {passed} и {total}: {places}"
    )


def test_report_tells_the_problems_of_the_failed_runs() -> None:
    text = report(protocol_results())

    for problem in (STALE_FACT, WRONG_FILE, NO_UNDO_COMMIT, TRACE_LEFT, NO_DATE):
        assert problem in text


def test_report_of_passed_runs_is_written_in_russian() -> None:
    """Проблем в таком протоколе нет: кириллица в нём — из слов самого протокола."""
    text = report([outcome("find_by_description", True), outcome("undo", True)])

    assert "find_by_description" in text
    assert "undo" in text
    assert CYRILLIC.search(text) is not None, text


@needs_git
def test_report_takes_the_results_of_run_scenario() -> None:
    item = scenario("unknown_person")
    passed = play(item, solution_model(item))
    failed = play(item, Ignorant())

    text = report([passed, failed])

    assert passed.passed is True, passed.problems
    assert any(
        1 in numbers and 2 in numbers for numbers in numbers_near(text, item.name, [item.name])
    )
    for problem in failed.problems:
        assert problem in text


# --- команда -----------------------------------------------------------------------------------


def test_main_help_exits_with_zero_and_names_the_options(
    capsys: pytest.CaptureFixture[str], connections: list[Any]
) -> None:
    code = exit_code(["--help"])

    assert code == 0
    printed = capsys.readouterr()
    for option in ("--model", "--reasoning", "--repeats", "--scenario"):
        assert option in printed.out + printed.err
    assert connections == []


@pytest.mark.parametrize("case", list(NAMELESS_SETTINGS))
def test_main_without_a_model_in_the_settings_fails_in_russian_without_the_network(
    tmp_path: Path,
    project: Path,
    temp: Path,
    connections: list[Any],
    capsys: pytest.CaptureFixture[str],
    case: str,
) -> None:
    content = NAMELESS_SETTINGS[case]
    if content is not None:
        write(settings_file(project), content)
    before = tree(tmp_path), tree(project)
    # Кириллица ищется в самом сообщении: в путях временных каталогов её нет.
    assert CYRILLIC.search(str(tmp_path) + str(project)) is None

    code = exit_code([])

    assert code == 2
    printed = capsys.readouterr()
    assert CYRILLIC.search(printed.err) is not None, printed.err
    # Сообщение называет файл настроек проекта — тот, куда записать модель.
    assert str(settings_file(project)) in printed.err
    assert "Traceback" not in printed.err
    assert "Traceback" not in printed.out
    assert connections == []
    # Ни Базы владельца, ни временной Базы не появилось; файл настроек прежний.
    assert list(temp.iterdir()) == []
    assert (tree(tmp_path), tree(project)) == before


def test_main_does_not_take_the_model_from_the_old_place_in_home(
    project: Path,
    home: Path,
    temp: Path,
    connections: list[Any],
    capsys: pytest.CaptureFixture[str],
) -> None:
    write(old_settings_file(home), NAMED_SETTINGS)

    code = exit_code(["--scenario", "find_by_description", "--repeats", "1"])

    assert code == 2
    printed = capsys.readouterr()
    assert str(settings_file(project)) in printed.err
    assert str(old_settings_file(home)) not in printed.err
    assert "Traceback" not in printed.err
    assert connections == []
    assert list(temp.iterdir()) == []


def test_main_stops_at_an_error_in_the_settings_file_of_the_project(
    tmp_path: Path,
    project: Path,
    temp: Path,
    connections: list[Any],
    capsys: pytest.CaptureFixture[str],
) -> None:
    write(settings_file(project), BROKEN_SETTINGS)
    before = tree(tmp_path), tree(project)
    assert CYRILLIC.search(str(tmp_path) + str(project)) is None

    # Модель названа в команде: остановить программу может только файл настроек.
    code = exit_code(["--model", "test-model", "--scenario", "find_by_description"])

    assert code == 2
    printed = capsys.readouterr()
    assert CYRILLIC.search(printed.err) is not None, printed.err
    assert str(settings_file(project)) in printed.err
    assert "Traceback" not in printed.err
    assert connections == []
    assert list(temp.iterdir()) == []
    assert (tree(tmp_path), tree(project)) == before


@needs_git
def test_main_takes_the_model_and_the_endpoint_from_the_settings_file_of_the_project(
    tmp_path: Path,
    project: Path,
    temp: Path,
    connections: list[Any],
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Модель и адрес записаны в файле проекта: программа начинает прогон и идёт по этому адресу.

    Сеть закрыта, поэтому прогон кончается отказом соединения; чем кончится программа после
    него, этот тест не проверяет.
    """
    write(settings_file(project), NAMED_SETTINGS)
    before = tree(project)
    # Клиент модели повторяет запрос после паузы; ждать её тесту незачем.
    monkeypatch.setattr(time, "sleep", lambda seconds: None)

    exit_code(["--scenario", "find_by_description", "--repeats", "1"])

    printed = capsys.readouterr()
    assert "Traceback" not in printed.err
    assert "Traceback" not in printed.out
    assert connections != []
    assert set(connections) == {NAMED_ADDRESS}
    # Временная База убрана, каталог проекта прежний.
    assert list(temp.iterdir()) == []
    assert tree(project) == before


# --- команда: рассуждения и окно (тикет #25) ---------------------------------------------------


def test_main_refuses_a_reasoning_mode_other_than_on_and_off(
    tmp_path: Path,
    project: Path,
    temp: Path,
    connections: list[Any],
    capsys: pytest.CaptureFixture[str],
) -> None:
    # Модель в настройках названа: остановить программу может только значение `--reasoning`,
    # и образца файла настроек, где оба значения записаны, в stderr нет.
    write(settings_file(project), NAMED_SETTINGS)
    before = tree(tmp_path), tree(project)

    code = exit_code(
        ["--reasoning", "maybe", "--scenario", "find_by_description", "--repeats", "1"]
    )

    assert code == 2
    printed = capsys.readouterr()
    # Оба допустимых значения — отдельными словами, вне путей временных каталогов.
    said = printed.err.replace(str(project), "").replace(str(tmp_path), "")
    assert re.search(r"\bon\b", said) is not None, printed.err
    assert re.search(r"\boff\b", said) is not None, printed.err
    assert "Traceback" not in printed.err
    assert connections == []
    assert list(temp.iterdir()) == []
    assert (tree(tmp_path), tree(project)) == before


def test_main_with_a_window_too_small_for_the_chat_stops_before_the_model(
    tmp_path: Path,
    project: Path,
    temp: Path,
    connections: list[Any],
    capsys: pytest.CaptureFixture[str],
) -> None:
    write(settings_file(project), NAMED_SETTINGS + "context_window = 1024\n")
    before = tree(tmp_path), tree(project)
    # Имя ключа и кириллица ищутся в самом сообщении: в путях временных каталогов их нет.
    assert "context_window" not in str(tmp_path) + str(project)
    assert CYRILLIC.search(str(tmp_path) + str(project)) is None

    code = exit_code(["--scenario", "find_by_description", "--repeats", "1"])

    assert code == 2
    printed = capsys.readouterr()
    assert "context_window" in printed.err
    assert CYRILLIC.search(printed.err) is not None, printed.err
    assert "Traceback" not in printed.err
    assert "Traceback" not in printed.out
    assert connections == []
    # Ни Базы владельца, ни временной Базы не появилось; файл настроек прежний.
    assert list(temp.iterdir()) == []
    assert (tree(tmp_path), tree(project)) == before


# Откуда взят режим рассуждений: ключ `reasoning` файла настроек (`None` — ключа нет), значение
# `--reasoning` (`None` — ключа команды нет) и что должно уйти в `reasoning_effort` (`None` —
# ключа в запросе нет).
REASONING_SOURCES: dict[str, tuple[str | None, str | None, str | None]] = {
    "nothing_given": (None, None, None),
    "option_off": (None, "off", "none"),
    "option_on": (None, "on", None),
    "settings_off": ("off", None, "none"),
    "option_on_over_settings_off": ("off", "on", None),
    "option_off_over_settings_on": ("on", "off", "none"),
}


def reasoning_run(
    project: Path, served: Served, in_the_file: str | None, option: str | None, repeats: int = 1
) -> int:
    """Запуск `main` на `find_by_description` с подставным клиентом, который отвечает образцом."""
    item = scenario("find_by_description")
    key = "" if in_the_file is None else f'reasoning = "{in_the_file}"\n'
    write(settings_file(project), NAMED_SETTINGS + "max_output_tokens = 2000\n" + key)
    served.replies = item.solution
    served.requests.clear()
    mode = [] if option is None else ["--reasoning", option]
    return exit_code([*mode, "--scenario", item.name, "--repeats", str(repeats)])


@needs_git
@pytest.mark.parametrize("case", list(REASONING_SOURCES))
def test_main_sends_the_reasoning_mode_of_the_option_or_of_the_settings(
    project: Path,
    temp: Path,
    served: Served,
    connections: list[Any],
    capsys: pytest.CaptureFixture[str],
    case: str,
) -> None:
    in_the_file, option, effort = REASONING_SOURCES[case]
    repeats = 2

    code = reasoning_run(project, served, in_the_file, option, repeats)

    printed = capsys.readouterr()
    assert code == 0, printed.err
    assert "Traceback" not in printed.err
    # Каждый Прогон — все ответы образца решения, и все запросы ушли подставному клиенту.
    assert len(served.requests) == repeats * len(scenario("find_by_description").solution)
    assert connections == []
    for request in served.requests:
        assert request.get("reasoning_effort") == effort
        assert ("reasoning_effort" in request) is (effort is not None)
        assert "extra_body" not in request
        # Остальное — из файла настроек владельца.
        assert request["model"] == "test-model"
        assert request["max_tokens"] == 2000
    assert list(temp.iterdir()) == []


@needs_git
def test_main_output_names_the_reasoning_mode(
    project: Path, served: Served, capsys: pytest.CaptureFixture[str]
) -> None:
    """Вывод прогонов с рассуждениями и без них различается, откуда бы режим ни был взят.

    Ответы подставной модели во всех запусках одни и те же, поэтому различие — только режим.
    """
    outputs: dict[str, str] = {}
    for case in ("option_on", "nothing_given", "option_off", "settings_off"):
        in_the_file, option, _ = REASONING_SOURCES[case]
        code = reasoning_run(project, served, in_the_file, option)
        printed = capsys.readouterr()
        assert code == 0, printed.err
        # Отчёт напечатан: в выводе назван сценарий.
        assert "find_by_description" in printed.out
        outputs[case] = printed.out

    for with_reasoning in ("option_on", "nothing_given"):
        for without in ("option_off", "settings_off"):
            assert outputs[with_reasoning] != outputs[without], (with_reasoning, without)


@needs_git
def test_main_runs_the_scenarios_on_the_settings_of_the_owner(
    tmp_path: Path,
    project: Path,
    temp: Path,
    served: Served,
    connections: list[Any],
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Потолки из файла настроек доходят до Прогона, а База из настроек остаётся нетронутой."""
    limit = int(512 * 2.3)
    path, _ = long_journal_file(temp, Settings(max_result_tokens=512))
    owned = tmp_path / "owned-base"
    write(owned / TRAP_FILE, TRAP_CONTACT)
    limits = "max_result_tokens = 512\nmax_output_tokens = 2000\n"
    write(settings_file(project), NAMED_SETTINGS + limits + f'base = "{owned}"\n')
    before = tree(owned), tree(project)
    # Модель читает длинный файл и отвечает, что ничего не нашла: сценарий не пройден.
    served.replies = (Reply(steps=(Step("read", {"path": path}),)), Reply(text=DONT_KNOW))

    code = exit_code(["--scenario", "long_journal", "--repeats", "1"])

    printed = capsys.readouterr()
    assert code == 1, printed.err
    assert "Traceback" not in printed.err
    assert "long_journal" in printed.out
    assert connections == []
    assert len(served.requests) == 2
    assert all(request["max_tokens"] == 2000 for request in served.requests)
    # Результат `read` обрезан по потолку из файла настроек: показанная часть файла не длиннее
    # его, пометка об обрезке — последней строкой сверх него.
    received = tool_results(served.requests[1]["messages"])
    assert len(received) == 1
    shown, _, mark = received[0].rpartition("\n")
    assert mark.startswith("[")
    assert 0 < len(shown) <= limit
    # База из настроек не прочитана и не изменена, каталог проекта прежний.
    assert TRAP_FILE not in received[0]
    assert (tree(owned), tree(project)) == before
    assert list(temp.iterdir()) == []
