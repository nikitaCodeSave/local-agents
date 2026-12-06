"""База, открытая для агента: реестр из семи tools, каждый вызов которых записан в Историю.

Одна сборка для чата и для MCP-сервера: оба получают одни и те же tools с одними и теми же
границами, потолком выдачи из Настроек и Историей.
"""

from __future__ import annotations

from collections.abc import Callable
from datetime import date
from typing import Any

from local_agents.contacts import contact_tools
from local_agents.history import History, tracked
from local_agents.settings import Settings
from local_agents.toolkit import Tool, Toolbox


def open_base(
    settings: Settings,
    *,
    warn: Callable[[str], None],
    today: Callable[[], date] = date.today,
) -> Toolbox:
    """Реестр tools для Базы из Настроек; `warn` получает предупреждения Истории для владельца."""
    history = History(settings.base, warn=warn)
    # Ручные правки, сделанные до запуска, — отдельно от Изменений агента.
    history.commit_manual_edits()
    return Toolbox(tracked(_tools(settings, today), history))


def tool_schemas(settings: Settings) -> list[dict[str, Any]]:
    """Схемы tools, которые получит агент; Базу не открывает и не создаёт."""
    return Toolbox(_tools(settings, date.today)).schemas()


def _tools(settings: Settings, today: Callable[[], date]) -> list[Tool]:
    return contact_tools(settings.base, max_result_chars=settings.max_result_chars, today=today)
