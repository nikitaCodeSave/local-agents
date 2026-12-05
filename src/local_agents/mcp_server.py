"""MCP-сервер Базы: тот же реестр tools для внешних агентов — Claude Code, Coddy.

Сервер тонкий: имена, описания и схемы tools берёт из `Toolbox`, вызовы отдаёт ему же, текст
о формате Базы кладёт в инструкции сервера (issue #4, «MCP и CLI»). Разбор аргументов остаётся
за реестром, поэтому неточный вызов внешнего агента исправляется так же, как вызов модели
в чате. Транспорт — stdio: в stdout идёт только протокол, сообщения владельцу — в stderr.
"""

from __future__ import annotations

import asyncio
import sys
import weakref
from typing import Any

import anyio
import mcp.types as types
from mcp.server.lowlevel import Server
from mcp.server.stdio import stdio_server

from local_agents.base import open_base
from local_agents.contacts import BASE_INSTRUCTIONS
from local_agents.settings import Settings
from local_agents.toolkit import Toolbox

SERVER_NAME = "contacts"


def build_server(toolbox: Toolbox, *, instructions: str = BASE_INSTRUCTIONS) -> Server[Any]:
    """Сервер MCP, который отдаёт tools реестра и выполняет их вызовы."""
    queue = _Queue()

    async def list_tools(
        _context: Any, _page: types.PaginatedRequestParams | None
    ) -> types.ListToolsResult:
        return types.ListToolsResult(
            tools=[
                types.Tool(
                    name=tool.name,
                    description=tool.description,
                    # MCP требует у схемы тип; реестр исполняет tool и с пустой схемой.
                    input_schema={"type": "object", **tool.parameters},
                )
                for tool in toolbox.tools()
            ]
        )

    async def call_tool(_context: Any, call: types.CallToolRequestParams) -> types.CallToolResult:
        # Вызовы идут строго по одному и в порядке прихода, даже если клиент прислал их разом:
        # tools и История не рассчитаны на одновременную работу. Вызов, отменённый клиентом,
        # пока он ждал очереди, не выполняется.
        async with queue.turn():
            # В отдельном потоке: пока tool работает, сервер отвечает на другие запросы.
            result = await anyio.to_thread.run_sync(toolbox.call, call.name, call.arguments)
        # Ошибка tool — результат, а не ошибка протокола: агент читает её и исправляет вызов.
        return types.CallToolResult(
            content=[types.TextContent(type="text", text=result.text)], is_error=result.is_error
        )

    return Server(
        SERVER_NAME, instructions=instructions, on_list_tools=list_tools, on_call_tool=call_tool
    )


def serve(settings: Settings) -> None:
    """Сервер для Базы из настроек на stdin/stdout; возвращается, когда клиент закрыл ввод."""
    anyio.run(_serve_stdio, build_server(open_base(settings, warn=_warn)))


async def _serve_stdio(server: Server[Any]) -> None:
    async with stdio_server() as (read_stream, write_stream):
        await server.run(read_stream, write_stream, server.create_initialization_options())


class _Queue:
    """Очередь вызовов: по одному и в порядке прихода.

    Блокировка привязана к циклу событий, а сервер может обслуживать несколько циклов подряд,
    поэтому у каждого цикла она своя.
    """

    def __init__(self) -> None:
        self._locks: weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, anyio.Lock] = (
            weakref.WeakKeyDictionary()
        )

    def turn(self) -> anyio.Lock:
        return self._locks.setdefault(asyncio.get_running_loop(), anyio.Lock())


def _warn(text: str) -> None:
    """Сообщение владельцу: stdout занят протоколом, поэтому — в stderr."""
    print(f"{SERVER_NAME}: {text}", file=sys.stderr)
