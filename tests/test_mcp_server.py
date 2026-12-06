"""Приёмочные тесты сервера MCP (`local_agents.mcp_server`) и команды `contacts mcp` — тикет #14.

Сервер проверяется так, как им пользуется внешний агент: клиентом из пакета `mcp`. Тесты раздела
«Сервер» подключают клиента к `build_server(toolbox)` в памяти, без подпроцессов. Тесты раздела
«Команда» запускают `contacts mcp` подпроцессом и говорят с ним через stdio — четыре запуска на
весь файл: по одному на пункт тикета #14 и один на Базу по умолчанию из тикета #24; окружение
подпроцесса задано явно, вместе с подменённым каталогом проекта, его stderr пишется в файл.

Клиент асинхронный, плагина для асинхронных тестов в репозитории нет: каждый тест — обычная
функция, сценарий которой выполняется через `asyncio.run` с пределом времени. Сценарий только
собирает ответы сервера; утверждения стоят после него, когда сеанс уже закрыт.

Проверяется то, что видит клиент (имя сервера, инструкции, список tools, результаты вызовов),
файлы в каталоге Базы и её История — командами git, как в тестах истории. Тексты для модели
сравниваются с текстом реестра (`toolbox.call`) на такой же Базе, а не с формулировками. Каталог
проекта (`LOCAL_AGENTS_PROJECT`) и домашний каталог подменены временными в `tests/conftest.py`,
текущий каталог — `tmp_path`; настроек git разработчика тесты не видят.
"""

from __future__ import annotations

import asyncio
import io
import json
import os
import re
import shutil
import subprocess
import sys
import threading
import time
from collections.abc import Awaitable, Callable, Coroutine, Sequence
from datetime import date
from pathlib import Path
from typing import Any

import pytest
from mcp import types
from mcp.client.client import Client
from mcp.client.stdio import StdioServerParameters, stdio_client
from mcp.server.lowlevel import Server

from local_agents.cli import main
from local_agents.contacts import BASE_INSTRUCTIONS, contact_tools
from local_agents.history import History, tracked
from local_agents.mcp_server import SERVER_NAME, build_server
from local_agents.settings import Settings, load_settings
from local_agents.toolkit import Tool, Toolbox, ToolError

needs_git = pytest.mark.skipif(shutil.which("git") is None, reason="в системе нет git")

CYRILLIC = re.compile("[а-яё]", re.IGNORECASE)

# Предел времени одного сценария: сервер, который не отвечает, роняет тест, а не вешает его.
TIMEOUT_SECONDS = 30
# Запас сверх предела — на то, чтобы сеанс клиента закрылся после отмены сценария.
GRACE_SECONDS = 10

# Подставная дата для `add_journal_entry`.
TODAY = date(2026, 12, 5)

NAME = "Иванов Пётр"
FILE = "Иванов Пётр.md"
OTHER_NAME = "Смирнова Анна"
OTHER_FILE = "Смирнова Анна.md"

# Контакт, которого в Базе ещё нет.
NEW_NAME = "Кузнецов Олег"
NEW_FILE = "Кузнецов Олег.md"

FACT = "Работает юристом."
AGENT_FACT = "Работает нотариусом."

# Пять Контактов, которые клиент заводит разом; ни одно имя не входит в другое.
SIMULTANEOUS_NAMES = (
    "Первый Антон",
    "Вторая Белла",
    "Третий Вадим",
    "Четвёртая Галина",
    "Пятый Денис",
)

# Переменные окружения, через которые git разработчика мог бы повлиять на историю.
DEVELOPER_GIT_VARIABLES = (
    "GIT_AUTHOR_NAME",
    "GIT_AUTHOR_EMAIL",
    "GIT_COMMITTER_NAME",
    "GIT_COMMITTER_EMAIL",
    "GIT_DIR",
    "GIT_WORK_TREE",
)

# Успешные вызовы всех семи tools: имя tool -> (аргументы, меняет ли вызов файлы Базы).
SUCCESSFUL_CALLS: dict[str, tuple[dict[str, Any], bool]] = {
    "read": ({"path": FILE}, False),
    "grep": ({"pattern": "юрист"}, False),
    "glob": ({"pattern": "*.md"}, False),
    "edit": ({"path": FILE, "old_string": FACT, "new_string": AGENT_FACT}, True),
    "create_contact": ({"name": NEW_NAME, "facts": ["Сосед по даче."]}, True),
    "add_journal_entry": ({"path": FILE, "text": "Созвонились, обсудили договор."}, True),
    "delete_contact": ({"path": FILE}, True),
}

# Ошибки tools из тикета: случай -> (имя tool, аргументы).
FAILING_CALLS: dict[str, tuple[str, dict[str, Any]]] = {
    "file_does_not_exist": ("read", {"path": "Такого Контакта нет.md"}),
    "namesake_without_clarification": ("create_contact", {"name": NAME}),
}

# Вызовы без обязательного параметра: случай -> (имя tool, аргументы, имя пропущенного параметра).
CALLS_WITHOUT_REQUIRED: dict[str, tuple[str, dict[str, Any] | None, str]] = {
    "empty_arguments": ("read", {}, "path"),
    "no_arguments_at_all": ("read", None, "path"),
    "one_of_three": ("edit", {"path": FILE, "old_string": FACT}, "new_string"),
}

# Файлы настроек с ошибкой.
BROKEN_SETTINGS: dict[str, str] = {
    "unknown_key": 'model = "test-model"\ncontxt_window = 32768\n',
    "not_toml": "model = \n",
}

# Одновременные вызовы: какие tools свои реестра клиент вызывает разом.
SIMULTANEOUS_CALLS: dict[str, list[str]] = {
    "one_tool_with_itself": ["probe"] * 6,
    "two_tools": ["probe", "second_probe"] * 3,
}


# --- помощники: сценарии и сеансы клиента ------------------------------------------------------


def run[T](scenario: Coroutine[Any, Any, T]) -> T:
    """Выполняет сценарий через `asyncio.run`; не кончился за отведённое время — тест падает.

    Сценарий идёт в своём потоке. Сервер в памяти живёт в том же цикле событий, что и клиент:
    если он займёт цикл и не отпустит, предел `asyncio.wait_for` не сработает, и тест повис бы
    вместе с сервером. Поток, который не кончился и после запаса времени, тест бросает.
    """
    results: list[T] = []
    failures: list[BaseException] = []

    def work() -> None:
        try:
            results.append(asyncio.run(asyncio.wait_for(scenario, timeout=TIMEOUT_SECONDS)))
        except BaseException as failure:
            failures.append(failure)

    worker = threading.Thread(target=work, daemon=True)
    worker.start()
    worker.join(TIMEOUT_SECONDS + GRACE_SECONDS)
    if worker.is_alive():
        pytest.fail(f"сценарий не кончился за {TIMEOUT_SECONDS + GRACE_SECONDS} с: сервер завис")
    if failures:
        raise failures[0]
    return results[0]


def with_client[T](server: Server[Any], scenario: Callable[[Client], Awaitable[T]]) -> T:
    """Сценарий в одном сеансе клиента, подключённого к серверу в памяти."""

    async def session() -> T:
        async with Client(server) as client:
            return await scenario(client)

    return run(session())


def call_tools(
    toolbox: Toolbox, *calls: tuple[str, dict[str, Any] | None]
) -> list[types.CallToolResult]:
    """Вызовы один за другим в одном сеансе клиента; сервер собран для этого реестра."""

    async def scenario(client: Client) -> list[types.CallToolResult]:
        return [await client.call_tool(name, arguments) for name, arguments in calls]

    return with_client(build_server(toolbox), scenario)


def call_tool(
    toolbox: Toolbox, name: str, arguments: dict[str, Any] | None
) -> types.CallToolResult:
    """Один вызов tool через сервер, собранный для этого реестра."""
    return call_tools(toolbox, (name, arguments))[0]


def list_tools(toolbox: Toolbox) -> list[types.Tool]:
    """Tools, которые сервер, собранный для этого реестра, отдаёт клиенту."""

    async def scenario(client: Client) -> list[types.Tool]:
        return (await client.list_tools()).tools

    return with_client(build_server(toolbox), scenario)


def only_text(result: types.CallToolResult) -> str:
    """Текст результата: в `content` ровно один элемент, и он текстовый."""
    assert len(result.content) == 1, result.content
    item = result.content[0]
    assert isinstance(item, types.TextContent), item
    return item.text


def listed(tools: Sequence[types.Tool]) -> list[tuple[str, str | None, dict[str, Any]]]:
    """Имя, описание и схема параметров каждого tool, как их получил клиент."""
    return [(tool.name, tool.description, tool.input_schema) for tool in tools]


def registry(toolbox: Toolbox) -> list[tuple[str, str | None, dict[str, Any]]]:
    """Имя, описание и параметры каждого tool реестра — из `toolbox.schemas()`."""
    functions = [schema["function"] for schema in toolbox.schemas()]
    return [(entry["name"], entry["description"], entry["parameters"]) for entry in functions]


# --- помощники: База и её История --------------------------------------------------------------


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


def long_contact(name: str, facts: int) -> str:
    """Текст файла Контакта с длинным списком Фактов; последний Факт — в конце списка."""
    lines = "".join(f"- Факт номер {number} из {facts}.\n" for number in range(1, facts + 1))
    return f"# {name}\n\n## Контактные данные\n\n## Факты\n{lines}\n## Журнал\n"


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


def commits(root: Path) -> list[str]:
    """Хеши коммитов, от нового к старому."""
    return git(root, "log", "--format=%H").splitlines()


def subjects(root: Path) -> list[str]:
    """Темы коммитов, от нового к старому."""
    return git(root, "log", "--format=%s").splitlines()


def subjects_so_far(root: Path) -> list[str]:
    """Темы коммитов, от нового к старому; пусто, пока в каталоге нет ни одного коммита.

    Вызывается посреди сеанса клиента: там, где Истории ещё нет, тест должен упасть потом, на
    своём утверждении, а не здесь.
    """
    done = run_git(root, "log", "--format=%s")
    return done.stdout.decode("utf-8").splitlines() if done.returncode == 0 else []


def status(root: Path) -> str:
    """Вывод `git status --porcelain`; пустой — каталог чист."""
    return git(root, "status", "--porcelain")


def files_in_commit(root: Path, commit: str = "HEAD") -> list[str]:
    """Файлы, которые называет `git show --name-only --format= <коммит>`."""
    shown = git(root, "show", "--name-only", "--format=", commit)
    return sorted(line for line in shown.splitlines() if line)


def plain_box(root: Path) -> Toolbox:
    """Реестр из семи tools без Истории."""
    return Toolbox(contact_tools(root, today=lambda: TODAY))


def settings_file(project: Path) -> Path:
    """Путь файла настроек в подменённом каталоге проекта."""
    return project / "config.toml"


def configure(project: Path, **values: Any) -> Path:
    """Пишет файл настроек с заданными ключами; строки и числа записываются как в TOML."""
    lines = [f"{key} = {json.dumps(value, ensure_ascii=False)}" for key, value in values.items()]
    return write(settings_file(project), "".join(line + "\n" for line in lines))


# --- помощники: свои tools теста ---------------------------------------------------------------


def own_box() -> Toolbox:
    """Реестр из своих tools теста; имена идут не по алфавиту."""

    def shout(text: str, times: int = 1) -> str:
        return " ".join([text.upper()] * times)

    def refuse(reason: str) -> str:
        raise ToolError(f"Refused: {reason}. Do not call this tool again.")

    def explode() -> str:
        raise RuntimeError("the tool is broken inside")

    return Toolbox(
        [
            Tool(
                "shout",
                "Return the text in upper case, repeated several times.",
                {
                    "type": "object",
                    "properties": {
                        "text": {"type": "string", "description": "Text to shout."},
                        "times": {"type": "integer", "description": "How many times. Default: 1."},
                    },
                    "required": ["text"],
                },
                shout,
            ),
            Tool(
                "refuse",
                "Always refuse with the given reason.",
                {
                    "type": "object",
                    "properties": {"reason": {"type": "string", "description": "Why."}},
                    "required": ["reason"],
                },
                refuse,
            ),
            Tool(
                "explode",
                "Break inside with an error that is not addressed to the model.",
                {"type": "object", "properties": {}},
                explode,
            ),
        ]
    )


class Probe:
    """Свои tools теста, которые записывают моменты входа и выхода каждого вызова.

    Оба tool пишут в один журнал: `most_inside` — сколько вызовов было внутри одновременно.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._inside = 0
        self.most_inside = 0
        self.events: list[tuple[str, str]] = []

    def run(self, label: str) -> str:
        with self._lock:
            self._inside += 1
            self.most_inside = max(self.most_inside, self._inside)
            self.events.append(("enter", label))
        # Пауза между входом и выходом: одновременный вызов успел бы войти.
        time.sleep(0.02)
        with self._lock:
            self._inside -= 1
            self.events.append(("exit", label))
        return f"done {label}"

    def toolbox(self) -> Toolbox:
        parameters = {
            "type": "object",
            "properties": {"label": {"type": "string", "description": "Label of the call."}},
            "required": ["label"],
        }
        return Toolbox(
            [
                Tool("probe", "Record when the call starts and ends.", parameters, self.run),
                Tool("second_probe", "Record it in the same log.", parameters, self.run),
            ]
        )


# --- фикстуры ----------------------------------------------------------------------------------


@pytest.fixture(autouse=True)
def git_settings(tmp_path_factory: pytest.TempPathFactory, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Изоляция от настроек git разработчика — для каждого теста.

    Возвращает пустой файл глобальных настроек git; его же получает подпроцесс сервера.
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
    """Текущий каталог — временный и не каталог проекта.

    Относительный путь (например, нераскрытый `~`) тоже остаётся во временном каталоге.
    """
    monkeypatch.chdir(tmp_path)
    return tmp_path


@pytest.fixture
def root(tmp_path: Path) -> Path:
    """Пустой каталог Базы; репозитория в нём нет."""
    directory = tmp_path / "base"
    directory.mkdir()
    return directory


@pytest.fixture
def base(root: Path) -> Path:
    """База с двумя Контактами, без Истории."""
    write(root / FILE, contact(NAME))
    write(root / OTHER_FILE, contact(OTHER_NAME))
    return root


@pytest.fixture
def twin(tmp_path: Path) -> Path:
    """Такая же База, как `base`, — на ней тот же вызов делает сам реестр, без сервера."""
    directory = tmp_path / "twin"
    write(directory / FILE, contact(NAME))
    write(directory / OTHER_FILE, contact(OTHER_NAME))
    return directory


class Launcher:
    """Запуск `contacts <аргументы>` подпроцессом и сеанс клиента с ним через stdio."""

    def __init__(self, folder: Path, project: Path, home: Path, git_settings: Path) -> None:
        self._folder = folder
        self._project = project
        self._home = home
        self._git_settings = git_settings
        self._errors = folder / "server-stderr.txt"
        # Строки stdout подпроцесса, которые клиент не смог разобрать как сообщения протокола.
        self.faults: list[Exception] = []

    def session[T](
        self,
        arguments: Sequence[str],
        scenario: Callable[[Client], Awaitable[T]],
        *,
        path: str | None = None,
    ) -> T:
        """Запускает сервер, ведёт сценарий в одном сеансе клиента и закрывает сеанс.

        `path` — значение `PATH` подпроцесса; по умолчанию — настоящий `PATH`.
        """
        program = f"from local_agents.cli import main; raise SystemExit(main({list(arguments)!r}))"
        # Окружение задано явно. Клиент добавляет к нему только `LOGNAME`, `SHELL`, `TERM` и
        # `USER`: `XDG_CONFIG_HOME` и переменных git разработчика подпроцесс не получает.
        environment = {
            "LOCAL_AGENTS_PROJECT": str(self._project),
            "HOME": str(self._home),
            "USERPROFILE": str(self._home),
            "PATH": os.environ.get("PATH", os.defpath) if path is None else path,
            "GIT_CONFIG_GLOBAL": str(self._git_settings),
            "GIT_CONFIG_NOSYSTEM": "1",
        }
        # Подпроцесс исполняет тот же код, что и тесты: настройки самого Python передаются.
        environment.update(
            {key: value for key, value in os.environ.items() if key.startswith("PYTHON")}
        )
        parameters = StdioServerParameters(
            command=sys.executable, args=["-c", program], env=environment, cwd=self._folder
        )

        async def note(message: object) -> None:
            if isinstance(message, Exception):
                self.faults.append(message)

        async def session() -> T:
            # `Client(StdioServerParameters(...))` пишет stderr подпроцесса в stderr тестов;
            # чтобы его прочитать, транспорт собран явно, с файлом для ошибок.
            with self._errors.open("w", encoding="utf-8") as errlog:
                transport = stdio_client(parameters, errlog=errlog)
                async with Client(transport, message_handler=note) as client:
                    return await scenario(client)

        try:
            return run(session())
        finally:
            # При падении теста pytest покажет, что сервер написал в stderr.
            print(self.stderr(), file=sys.stderr)

    def stderr(self) -> str:
        """Всё, что подпроцесс написал в stderr; пусто, если он не запускался."""
        if not self._errors.exists():
            return ""
        return self._errors.read_text(encoding="utf-8", errors="replace")


@pytest.fixture
def launcher(tmp_path: Path, project: Path, home: Path, git_settings: Path) -> Launcher:
    """Запускает сервер подпроцессом; тест вызывает `session` один раз.

    Подпроцесс получает те же подменённые каталог проекта и домашний каталог, что и тест,
    а запускается из `tmp_path` — не из каталога проекта.
    """
    return Launcher(tmp_path, project, home, git_settings)


# --- сервер: имя и инструкции ------------------------------------------------------------------


def test_server_is_named_contacts(root: Path) -> None:
    async def scenario(client: Client) -> types.Implementation | None:
        return client.server_info

    info = with_client(build_server(plain_box(root)), scenario)

    assert info is not None
    assert info.name == "contacts"
    assert SERVER_NAME == "contacts"


def test_instructions_are_the_base_instructions_by_default(root: Path) -> None:
    async def scenario(client: Client) -> str | None:
        return client.instructions

    instructions = with_client(build_server(plain_box(root)), scenario)

    assert instructions == BASE_INSTRUCTIONS


def test_instructions_are_the_given_text(root: Path) -> None:
    given = "Свои инструкции сервера.\nВторая строка — «как есть», без изменений.\n"
    assert given != BASE_INSTRUCTIONS

    async def scenario(client: Client) -> str | None:
        return client.instructions

    instructions = with_client(build_server(plain_box(root), instructions=given), scenario)

    assert instructions == given


# --- сервер: список tools ----------------------------------------------------------------------


def test_list_tools_gives_the_seven_tools_of_the_registry_in_its_order(root: Path) -> None:
    toolbox = Toolbox(contact_tools(root))

    tools = list_tools(toolbox)

    assert len(tools) == 7
    assert [tool.name for tool in tools] == toolbox.names()
    assert listed(tools) == registry(toolbox)


def test_list_tools_gives_the_tools_of_any_registry_in_its_order() -> None:
    toolbox = own_box()
    assert toolbox.names() == ["shout", "refuse", "explode"]

    tools = list_tools(toolbox)

    assert [tool.name for tool in tools] == ["shout", "refuse", "explode"]
    assert listed(tools) == registry(toolbox)


# --- сервер: успешный вызов --------------------------------------------------------------------


@pytest.mark.parametrize("tool", list(SUCCESSFUL_CALLS))
def test_successful_call_returns_the_text_of_the_registry_and_does_the_action(
    base: Path, twin: Path, tool: str
) -> None:
    arguments, changes_files = SUCCESSFUL_CALLS[tool]
    before = base_files(base)
    expected = plain_box(twin).call(tool, arguments)
    assert not expected.is_error, expected.text
    assert (base_files(twin) != before) is changes_files

    result = call_tool(plain_box(base), tool, arguments)

    assert not result.is_error, result.content
    assert only_text(result) == expected.text
    assert base_files(base) == base_files(twin)


def test_create_contact_through_the_server_creates_the_file(base: Path) -> None:
    assert not (base / NEW_FILE).exists()

    result = call_tool(plain_box(base), "create_contact", {"name": NEW_NAME})

    assert not result.is_error, result.content
    assert (base / NEW_FILE).is_file()
    assert (base / NEW_FILE).read_text(encoding="utf-8").startswith(f"# {NEW_NAME}\n")


# --- сервер: ошибки ----------------------------------------------------------------------------


@pytest.mark.parametrize("case", list(FAILING_CALLS))
def test_tool_error_is_a_result_with_the_text_of_the_registry(
    base: Path, twin: Path, case: str
) -> None:
    tool, arguments = FAILING_CALLS[case]
    before = base_files(base)
    expected = plain_box(twin).call(tool, arguments)
    assert expected.is_error, expected.text

    # Клиент получает результат, а не исключение: ошибка протокола уронила бы тест здесь.
    result = call_tool(plain_box(base), tool, arguments)

    assert result.is_error is True
    assert only_text(result) == expected.text
    assert base_files(base) == before


def test_unknown_tool_is_a_result_that_names_the_available_tools(base: Path) -> None:
    toolbox = plain_box(base)
    names = toolbox.names()
    assert len(names) == 7

    result = call_tool(toolbox, "send_email", {"to": NAME})

    assert result.is_error is True
    text = only_text(result)
    assert [name for name in names if name not in text] == []


def test_exception_inside_a_tool_is_a_result_and_the_server_keeps_answering() -> None:
    results = call_tools(
        own_box(),
        ("explode", {}),
        ("shout", {"text": "привет"}),
        ("explode", {}),
        ("shout", {"text": "ещё раз"}),
    )

    assert [result.is_error is True for result in results] == [True, False, True, False]
    assert only_text(results[1]) == "ПРИВЕТ"
    assert only_text(results[3]) == "ЕЩЁ РАЗ"


# --- сервер: терпимость реестра ----------------------------------------------------------------


def test_read_with_limit_given_as_a_string_is_executed(base: Path, twin: Path) -> None:
    whole = plain_box(twin).call("read", {"path": FILE})
    expected = plain_box(twin).call("read", {"path": FILE, "limit": 3})
    assert not expected.is_error, expected.text
    # Иначе тест не отличил бы выполненный `limit` от пропущенного.
    assert expected.text != whole.text

    result = call_tool(plain_box(base), "read", {"path": FILE, "limit": "3"})

    assert not result.is_error, result.content
    assert only_text(result) == expected.text


@pytest.mark.parametrize("case", list(CALLS_WITHOUT_REQUIRED))
def test_call_without_a_required_parameter_is_a_result_that_names_the_parameter(
    base: Path, case: str
) -> None:
    tool, arguments, parameter = CALLS_WITHOUT_REQUIRED[case]
    before = base_files(base)

    # Клиент получает результат, а не исключение: ошибка протокола уронила бы тест здесь.
    result = call_tool(plain_box(base), tool, arguments)

    assert result.is_error is True
    assert parameter in only_text(result)
    assert base_files(base) == before


def test_extra_parameters_are_ignored(base: Path, twin: Path) -> None:
    expected = plain_box(twin).call("read", {"path": FILE})
    assert not expected.is_error, expected.text

    result = call_tool(
        plain_box(base), "read", {"path": FILE, "encoding": "utf-8", "follow_links": True}
    )

    assert not result.is_error, result.content
    assert only_text(result) == expected.text


# --- сервер: любой реестр ----------------------------------------------------------------------


def test_call_tool_works_the_same_for_any_registry() -> None:
    toolbox = own_box()
    calls: list[tuple[str, dict[str, Any] | None]] = [
        ("shout", {"text": "привет"}),
        ("shout", {"text": "эй", "times": "2", "volume": 11}),
        ("refuse", {"reason": "not today"}),
        ("shout", {}),
        ("whisper", {"text": "привет"}),
    ]
    expected = [toolbox.call(name, arguments) for name, arguments in calls]
    assert [result.is_error for result in expected] == [False, False, True, True, True]
    assert expected[1].text == "ЭЙ ЭЙ"

    results = call_tools(toolbox, *calls)

    assert [result.is_error is True for result in results] == [False, False, True, True, True]
    assert [only_text(result) for result in results] == [result.text for result in expected]
    # Неизвестное имя: в тексте — имена tools этого реестра.
    assert [name for name in toolbox.names() if name not in only_text(results[4])] == []


def test_listing_and_calling_in_one_session_do_not_interfere() -> None:
    toolbox = own_box()

    async def scenario(
        client: Client,
    ) -> tuple[list[types.Tool], types.CallToolResult, list[types.Tool]]:
        before = (await client.list_tools()).tools
        result = await client.call_tool("shout", {"text": "привет"})
        after = (await client.list_tools(cache_mode="bypass")).tools
        return before, result, after

    before, result, after = with_client(build_server(toolbox), scenario)

    assert listed(before) == registry(toolbox)
    assert listed(after) == registry(toolbox)
    assert not result.is_error, result.content
    assert only_text(result) == "ПРИВЕТ"


# --- сервер: одновременные вызовы --------------------------------------------------------------


@pytest.mark.parametrize("case", list(SIMULTANEOUS_CALLS))
def test_simultaneous_calls_are_never_inside_a_tool_at_the_same_time(case: str) -> None:
    names = SIMULTANEOUS_CALLS[case]
    labels = [f"call-{number}" for number in range(len(names))]
    probe = Probe()

    async def scenario(client: Client) -> list[types.CallToolResult]:
        calls = [
            client.call_tool(name, {"label": label})
            for name, label in zip(names, labels, strict=True)
        ]
        return await asyncio.gather(*calls)

    results = with_client(build_server(probe.toolbox()), scenario)

    # Каждый вызов получил свой ответ.
    assert [result.is_error is True for result in results] == [False] * len(labels)
    assert [only_text(result) for result in results] == [f"done {label}" for label in labels]
    # Каждый вызов выполнен один раз, и за каждым входом идёт выход того же вызова.
    entered = [label for kind, label in probe.events if kind == "enter"]
    assert sorted(entered) == sorted(labels)
    assert probe.events == [(kind, label) for label in entered for kind in ("enter", "exit")]
    assert probe.most_inside == 1


@needs_git
def test_five_simultaneous_create_contact_give_five_files_and_five_commits(root: Path) -> None:
    toolbox = Toolbox(tracked(contact_tools(root), History(root)))
    files = sorted(f"{name}.md" for name in SIMULTANEOUS_NAMES)

    async def scenario(client: Client) -> list[types.CallToolResult]:
        calls = [client.call_tool("create_contact", {"name": name}) for name in SIMULTANEOUS_NAMES]
        return await asyncio.gather(*calls)

    results = with_client(build_server(toolbox), scenario)

    assert [result.is_error is True for result in results] == [False] * 5, results
    assert sorted(base_files(root)) == files
    history = commits(root)
    assert len(history) == 5
    # Каждый коммит называет один Контакт, и все пять — разные.
    in_commits = [files_in_commit(root, commit) for commit in history]
    assert sorted(in_commits) == [[file] for file in files]
    for subject, changed in zip(subjects(root), in_commits, strict=True):
        named = [name for name in SIMULTANEOUS_NAMES if name in subject]
        assert [f"{name}.md" for name in named] == changed, subject
    assert status(root) == ""


def test_server_answers_the_client_while_a_tool_is_running() -> None:
    entered = threading.Event()
    release = threading.Event()
    released_in_time: list[bool] = []

    def wait() -> str:
        entered.set()
        # Сервер, который выполняет tool, не отвечая клиенту, дождётся здесь только конца паузы.
        released_in_time.append(release.wait(timeout=3))
        return "done"

    toolbox = Toolbox(
        [Tool("wait", "Wait until the test lets go.", {"type": "object", "properties": {}}, wait)]
    )

    async def scenario(client: Client) -> tuple[list[types.Tool], types.CallToolResult]:
        call = asyncio.ensure_future(client.call_tool("wait", {}))
        while not entered.is_set() and not call.done():
            await asyncio.sleep(0.005)
        # Tool ещё внутри: запрос списка tools сервер выполняет, не дожидаясь его. Запрос идёт
        # мимо кэша клиента — до самого сервера.
        tools = (await client.list_tools(cache_mode="bypass")).tools
        release.set()
        return tools, await call

    tools, result = with_client(build_server(toolbox), scenario)

    assert released_in_time == [True]
    assert [tool.name for tool in tools] == ["wait"]
    assert not result.is_error, result.content
    assert only_text(result) == "done"


# --- команда: подпроцесс, stdio ----------------------------------------------------------------


@needs_git
def test_command_serves_the_base_given_on_the_command_line_and_keeps_its_history(
    tmp_path: Path, project: Path, launcher: Launcher, capsys: pytest.CaptureFixture[str]
) -> None:
    base = tmp_path / "base"
    # Ручная правка до запуска сервера; репозитория в каталоге ещё нет.
    write(base / FILE, contact(NAME))
    seen: dict[str, list[str]] = {}

    async def scenario(
        client: Client,
    ) -> tuple[str | None, list[str], types.CallToolResult, types.CallToolResult]:
        names = [tool.name for tool in (await client.list_tools()).tools]
        seen["at_start"] = subjects_so_far(base)
        created = await client.call_tool("create_contact", {"name": NEW_NAME})
        seen["after_create"] = subjects_so_far(base)
        # Ручная правка при работающем сервере.
        write(base / OTHER_FILE, contact(OTHER_NAME))
        edited = await client.call_tool(
            "edit", {"path": FILE, "old_string": FACT, "new_string": AGENT_FACT}
        )
        return client.instructions, names, created, edited

    instructions, names, created, edited = launcher.session(["mcp", "--base", str(base)], scenario)

    assert launcher.faults == []
    assert len(names) == 7
    assert names == plain_box(tmp_path / "twin").names()
    assert instructions == BASE_INSTRUCTIONS

    # `create_contact`: файл в заданном каталоге и один коммит, который называет tool и Контакт.
    assert not created.is_error, created.content
    assert (base / NEW_FILE).is_file()
    # `--base` важнее Базы по умолчанию: в каталоге проекта её не появилось.
    assert not (project / "data").exists()
    assert len(seen["at_start"]) == 1
    assert len(seen["after_create"]) == 2
    assert "create_contact" in seen["after_create"][0]
    assert NEW_NAME in seen["after_create"][0]

    # Ручные правки — до запуска и перед вызовом — закоммичены отдельно, раньше коммита агента.
    assert not edited.is_error, edited.content
    history = commits(base)
    assert [files_in_commit(base, commit) for commit in history] == [
        [FILE],
        [OTHER_FILE],
        [NEW_FILE],
        [FILE],
    ]
    assert subjects(base)[2:] == seen["after_create"]
    assert status(base) == ""

    # Изменение внешнего агента — Изменение агента: его отменяет `contacts undo`.
    last_subject = subjects(base)[0]
    assert "edit" in last_subject
    assert AGENT_FACT in (base / FILE).read_text(encoding="utf-8")
    capsys.readouterr()

    code = main(["undo", "--base", str(base)])

    assert code == 0
    assert last_subject in capsys.readouterr().out
    # Отменена только правка агента: ручная правка и заведённый раньше Контакт на месте.
    after_undo = base_files(base)
    assert sorted(after_undo) == sorted([FILE, OTHER_FILE, NEW_FILE])
    assert after_undo[FILE] == contact(NAME).encode("utf-8")
    assert after_undo[OTHER_FILE] == contact(OTHER_NAME).encode("utf-8")


def test_command_without_git_serves_and_warns_in_russian_on_stderr(
    tmp_path: Path, launcher: Launcher
) -> None:
    base = tmp_path / "base"
    no_programs = tmp_path / "no-programs"
    no_programs.mkdir()
    assert shutil.which("git", path=str(no_programs)) is None
    # Кириллица в stderr — из предупреждения: в путях временного каталога её нет.
    assert CYRILLIC.search(str(tmp_path)) is None

    async def scenario(
        client: Client,
    ) -> tuple[list[str], types.CallToolResult, types.CallToolResult]:
        names = [tool.name for tool in (await client.list_tools()).tools]
        created = await client.call_tool("create_contact", {"name": NEW_NAME})
        read = await client.call_tool("read", {"path": NEW_FILE})
        return names, created, read

    names, created, read = launcher.session(
        ["mcp", "--base", str(base)], scenario, path=str(no_programs)
    )

    # Протокол не нарушен: клиент получил ответы на все запросы, лишнего в stdout не было.
    assert launcher.faults == []
    assert names == plain_box(tmp_path / "twin").names()
    assert not created.is_error, created.content
    assert (base / NEW_FILE).is_file()
    assert not read.is_error, read.content
    assert only_text(read) == (base / NEW_FILE).read_text(encoding="utf-8")
    assert not (base / ".git").exists()
    stderr = launcher.stderr()
    assert CYRILLIC.search(stderr) is not None, stderr
    assert "Traceback" not in stderr


def test_command_without_base_takes_the_base_and_the_window_from_the_settings(
    tmp_path: Path, project: Path, home: Path, launcher: Launcher
) -> None:
    # Относительный путь в ключе `base` — от каталога проекта; сервер запущен из `tmp_path`.
    base = project / "people"
    twin = tmp_path / "twin"
    configure(project, base="people", context_window=1024)
    text = long_contact(NAME, facts=200)
    last_fact = "Факт номер 200 из 200."
    write(base / FILE, text)
    write(twin / FILE, text)
    # При окне по умолчанию файл уместился бы целиком: обрезать его может только окно из файла.
    by_default = Toolbox(contact_tools(twin, max_result_chars=Settings().max_result_chars))
    assert by_default.call("read", {"path": FILE}).text == text
    settings = load_settings()
    assert settings.context_window == 1024
    expected = Toolbox(contact_tools(twin, max_result_chars=settings.max_result_chars)).call(
        "read", {"path": FILE}
    )
    assert not expected.is_error, expected.text
    assert last_fact not in expected.text

    async def scenario(client: Client) -> tuple[types.CallToolResult, types.CallToolResult]:
        created = await client.call_tool("create_contact", {"name": NEW_NAME})
        read = await client.call_tool("read", {"path": FILE})
        return created, read

    created, read = launcher.session(["mcp"], scenario)

    assert launcher.faults == []
    assert not created.is_error, created.content
    assert (base / NEW_FILE).is_file()
    # Ни Базы по умолчанию, ни Базы в текущем каталоге сервера, ни Базы в старом месте.
    assert not (project / "data").exists()
    assert not (tmp_path / "people").exists()
    assert not (home / "contacts").exists()
    assert not read.is_error, read.content
    assert last_fact not in only_text(read)
    assert only_text(read) == expected.text


def test_command_without_base_and_without_settings_serves_data_base_of_the_project(
    tmp_path: Path, project: Path, home: Path, launcher: Launcher
) -> None:
    base = project / "data" / "base"
    write(base / FILE, contact(NAME))
    assert not settings_file(project).exists()

    async def scenario(client: Client) -> tuple[types.CallToolResult, types.CallToolResult]:
        created = await client.call_tool("create_contact", {"name": NEW_NAME})
        read = await client.call_tool("read", {"path": FILE})
        return created, read

    created, read = launcher.session(["mcp"], scenario)

    assert launcher.faults == []
    assert not created.is_error, created.content
    assert (base / NEW_FILE).is_file()
    assert not read.is_error, read.content
    assert only_text(read) == contact(NAME)
    # Сервер запущен из `tmp_path`: Базы нет ни там, ни в старом месте.
    assert sorted(path.name for path in tmp_path.iterdir()) == ["server-stderr.txt"]
    assert not (home / "contacts").exists()


# --- команда: без подпроцесса ------------------------------------------------------------------


@pytest.mark.parametrize("broken", list(BROKEN_SETTINGS))
def test_error_in_the_settings_file_stops_the_command(
    tmp_path: Path,
    project: Path,
    home: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    broken: str,
) -> None:
    write(settings_file(project), BROKEN_SETTINGS[broken])
    # Кириллица в stderr — из сообщения: в путях временных каталогов её нет.
    assert CYRILLIC.search(str(tmp_path) + str(project)) is None
    # Команда известна программе: иначе ненулевой код и русский текст дал бы неверный вызов.
    assert main(["mcp", "--help"]) == 0
    capsys.readouterr()
    # Сервер, который всё же запустился, получит конец ввода, а не будет ждать терминал.
    monkeypatch.setattr("sys.stdin", io.StringIO(""))

    code = main(["mcp"])

    assert code == 2
    printed = capsys.readouterr()
    assert printed.out == ""
    assert CYRILLIC.search(printed.err) is not None, printed.err
    assert str(settings_file(project)) in printed.err
    assert "Traceback" not in printed.err
    # Команда не начала работу: Базы по умолчанию не появилось — ни в проекте, ни в старом месте.
    assert not (project / "data").exists()
    assert not (home / "contacts").exists()


def test_help_names_the_new_command(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    # Имя команды ищется в самой справке: в путях временного каталога его нет.
    assert "mcp" not in str(tmp_path)

    code = main(["--help"])

    assert code == 0
    assert re.search(r"\bmcp\b", capsys.readouterr().out) is not None
