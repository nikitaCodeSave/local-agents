"""MCP-сервер Базы: тот же реестр tools для внешних агентов — Claude Code, Coddy.

Сервер тонкий: имена, описания и схемы tools берёт из `Toolbox`, вызовы отдаёт ему же, текст
о формате Базы кладёт в инструкции сервера (issue #4, «MCP и CLI»). Разбор аргументов остаётся
за реестром, поэтому неточный вызов внешнего агента исправляется так же, как вызов модели
в чате. Транспорт — stdio: в stdout идёт только протокол, сообщения владельцу — в stderr.
"""

from __future__ import annotations

import sys
import threading
from typing import Any

import anyio
import mcp.types as types
from mcp.server.lowlevel import Server
from mcp.server.stdio import stdio_server

from local_agents.contacts import BASE_INSTRUCTIONS, contact_tools
from local_agents.history import History, tracked
from local_agents.settings import Settings
from local_agents.toolkit import Toolbox, ToolResult

SERVER_NAME = "contacts"


def build_server(toolbox: Toolbox, *, instructions: str = BASE_INSTRUCTIONS) -> Server[Any]:
    """Сервер MCP, который отдаёт tools реестра и выполняет их вызовы."""
    # Вызовы идут строго по одному, даже если клиент прислал их разом: tools и История
    # не рассчитаны на одновременную работу.
    one_at_a_time = threading.Lock()

    def call(name: str, arguments: dict[str, Any] | None) -> ToolResult:
        with one_at_a_time:
            return toolbox.call(name, arguments)

    async def list_tools(_: Any, __: types.PaginatedRequestParams | None) -> types.ListToolsResult:
        return types.ListToolsResult(
            tools=[
                types.Tool(
                    name=schema["function"]["name"],
                    description=schema["function"]["description"],
                    input_schema=schema["function"]["parameters"],
                )
                for schema in toolbox.schemas()
            ]
        )

    async def call_tool(_: Any, params: types.CallToolRequestParams) -> types.CallToolResult:
        # В отдельном потоке: пока tool работает, сервер отвечает на другие запросы клиента.
        result = await anyio.to_thread.run_sync(call, params.name, params.arguments)
        # Ошибка tool — результат, а не ошибка протокола: агент читает её и исправляет вызов.
        return types.CallToolResult(
            content=[types.TextContent(type="text", text=result.text)], is_error=result.is_error
        )

    return Server(
        SERVER_NAME, instructions=instructions, on_list_tools=list_tools, on_call_tool=call_tool
    )


def serve(settings: Settings) -> None:
    """Сервер для Базы из настроек на stdin/stdout; возвращается, когда клиент закрыл ввод."""
    history = History(settings.base, warn=_warn)
    # Ручные правки, сделанные до запуска, — отдельно от Изменений агента.
    history.commit_manual_edits()
    tools = contact_tools(settings.base, max_result_chars=settings.max_result_chars)
    anyio.run(_serve_stdio, build_server(Toolbox(tracked(tools, history))))


async def _serve_stdio(server: Server[Any]) -> None:
    async with stdio_server() as (read_stream, write_stream):
        await server.run(read_stream, write_stream, server.create_initialization_options())


def _warn(text: str) -> None:
    """Сообщение владельцу: stdout занят протоколом, поэтому — в stderr."""
    print(f"{SERVER_NAME}: {text}", file=sys.stderr)
