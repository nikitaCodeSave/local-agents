"""Крайние случаи MCP-сервера и общей работы с Базой сверх приёмочных проверок тикета #14."""

import asyncio
import os
import shutil
import subprocess
import threading
import time
from pathlib import Path
from typing import Any

import pytest
from mcp.client.client import Client

from local_agents.contacts import contact_tools
from local_agents.history import History, tracked
from local_agents.mcp_server import build_server
from local_agents.toolkit import Tool, Toolbox

needs_git = pytest.mark.skipif(shutil.which("git") is None, reason="в системе нет git")
NO_PARAMETERS: dict[str, Any] = {"type": "object", "properties": {}}


@pytest.fixture(autouse=True)
def git_settings(tmp_path_factory: pytest.TempPathFactory, monkeypatch: pytest.MonkeyPatch) -> None:
    """Настройки git разработчика тестам не видны."""
    settings = tmp_path_factory.mktemp("git-settings") / "gitconfig"
    settings.write_bytes(b"")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(settings))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")


@pytest.fixture
def root(tmp_path: Path) -> Path:
    folder = tmp_path / "base"
    folder.mkdir()
    return folder


def run(scenario: Any) -> Any:
    """Выполняет асинхронный сценарий с пределом времени: зависший сервер роняет тест."""
    return asyncio.run(asyncio.wait_for(scenario, timeout=30))


def subjects(folder: Path) -> list[str]:
    done = subprocess.run(
        ["git", "-C", str(folder), "-c", "core.quotepath=false", "log", "--format=%s"],
        capture_output=True,
        check=True,
    )
    return done.stdout.decode("utf-8").splitlines()


def test_file_name_that_is_not_utf8_does_not_break_the_answer(root: Path) -> None:
    """Имя файла не в UTF-8: результат остаётся текстом, который можно отправить клиенту."""
    (root / "Иванов Пётр.md").write_text("x\n", encoding="utf-8")
    with open(os.fsencode(root) + b"/Bad\xffName.md", "wb") as file:
        file.write(b"x\n")

    async def scenario() -> tuple[str, str]:
        async with Client(build_server(Toolbox(contact_tools(root)))) as client:
            listed = await client.call_tool("glob", {"pattern": "*"})
            read = await client.call_tool("read", {"path": "Иванов Пётр.md"})
            return listed.content[0].text, read.content[0].text  # type: ignore[union-attr]

    listed, read = run(scenario())

    listed.encode("utf-8")
    assert "Иванов Пётр.md" in listed
    assert read == "x\n"


def test_calls_sent_at_once_run_in_the_order_they_were_sent() -> None:
    """Клиент прислал вызовы разом: сначала выполняется тот, что прислан раньше."""
    ran: list[int] = []

    def note(number: int) -> str:
        ran.append(number)
        return "ok"

    parameters = {"type": "object", "properties": {"number": {"type": "integer"}}}
    server = build_server(Toolbox([Tool("note", "Note.", parameters, note)]))

    async def scenario() -> None:
        async with Client(server) as client:
            for _ in range(rounds):
                await asyncio.gather(*(client.call_tool("note", {"number": n}) for n in range(30)))

    rounds = 20
    run(scenario())

    assert ran == list(range(30)) * rounds


def test_call_cancelled_while_it_waits_for_its_turn_is_not_run() -> None:
    """Клиент отменил вызов, который ждал своей очереди: вызов не выполняется."""
    ran: list[str] = []

    def slow() -> str:
        time.sleep(0.3)
        ran.append("slow")
        return "ok"

    def delete() -> str:
        ran.append("delete")
        return "deleted"

    tools = [
        Tool("slow", "Slow.", NO_PARAMETERS, slow),
        Tool("delete", "Delete.", NO_PARAMETERS, delete),
    ]
    server = build_server(Toolbox(tools))

    async def scenario() -> None:
        async with Client(server) as client:
            first = asyncio.create_task(client.call_tool("slow", {}))
            await asyncio.sleep(0.05)
            second = asyncio.create_task(client.call_tool("delete", {}))
            await asyncio.sleep(0.05)
            second.cancel()
            await first
            await asyncio.sleep(0.2)

    run(scenario())

    assert ran == ["slow"]


def test_tool_whose_parameters_are_an_empty_schema_is_listed() -> None:
    """Реестр исполняет tool с пустой схемой параметров — сервер должен его показать."""
    server = build_server(Toolbox([Tool("ping", "Ping.", {}, lambda: "pong")]))

    async def scenario() -> tuple[list[str], str]:
        async with Client(server) as client:
            listed = await client.list_tools()
            called = await client.call_tool("ping", {})
            return [tool.name for tool in listed.tools], called.content[0].text  # type: ignore[union-attr]

    assert run(scenario()) == (["ping"], "pong")


@needs_git
def test_two_agents_on_one_base_keep_one_commit_per_change(root: Path) -> None:
    """Два процесса с одной Базой (два сеанса внешнего агента): История не перемешивается."""
    people = 8

    def work(prefix: str) -> None:
        box = Toolbox(tracked(contact_tools(root), History(root)))
        for number in range(people):
            assert not box.call("create_contact", {"name": f"{prefix} Номер{number}"}).is_error

    History(root).commit_manual_edits()
    workers = [threading.Thread(target=work, args=(prefix,)) for prefix in ("Альфа", "Бета")]
    for worker in workers:
        worker.start()
    for worker in workers:
        worker.join(timeout=60)

    written = subjects(root)
    assert len(written) == 2 * people
    assert all(subject.startswith("create_contact: ") and "," not in subject for subject in written)
    status = subprocess.run(
        ["git", "-C", str(root), "status", "--porcelain"], capture_output=True, check=True
    )
    assert status.stdout == b""


@needs_git
def test_agent_change_cut_short_before_its_commit_is_recorded_by_the_next_process(
    root: Path,
) -> None:
    """Процесс убит между записью файла и коммитом: следующий запуск видит Изменение агента."""
    first = History(root)
    first.commit_manual_edits()
    with pytest.raises(KeyboardInterrupt), first.change("create_contact"):
        (root / "Анна Прерванная.md").write_text("x\n", encoding="utf-8")
        raise KeyboardInterrupt

    second = History(root)
    second.commit_manual_edits()

    assert subjects(root)[0] == "create_contact: Анна Прерванная"
    assert second.undo() == "create_contact: Анна Прерванная"
    assert not (root / "Анна Прерванная.md").exists()


@needs_git
def test_manual_edit_after_a_clean_stop_is_not_taken_for_an_agent_change(root: Path) -> None:
    """Пометка о начатом изменении не переживает его запись: правка владельца остаётся ручной."""
    history = History(root)
    with history.change("create_contact"):
        (root / "Первый.md").write_text("x\n", encoding="utf-8")
    (root / "Заметка владельца.md").write_text("y\n", encoding="utf-8")

    History(root).commit_manual_edits()

    assert subjects(root)[0].startswith("Ручные правки")


@needs_git
@pytest.mark.skipif(os.geteuid() == 0, reason="root читает и каталог без прав")
def test_base_directory_without_access_does_not_raise(tmp_path: Path) -> None:
    """Каталог Базы недоступен: История предупреждает, а не падает трассировкой."""
    locked = tmp_path / "base"
    locked.mkdir()
    locked.chmod(0o000)
    warnings: list[str] = []
    try:
        history = History(locked, warn=warnings.append)
        assert history.commit_manual_edits() is False
        assert history.record("note") is False
    finally:
        locked.chmod(0o755)

    assert len(warnings) == 1
