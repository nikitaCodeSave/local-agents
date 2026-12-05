"""Исполнитель вызовов tools.

Модель возвращает имя tool и аргументы; `Toolbox` разбирает аргументы, приводит их к типам
схемы, вызывает tool и возвращает результат. Любой сбой становится `ToolResult` с
`is_error=True` и текстом, по которому модель может исправить вызов сама.
"""

from __future__ import annotations

import json
import re
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from typing import Any


class ToolError(Exception):
    """Ошибка, текст которой адресован модели."""


@dataclass(frozen=True)
class Tool:
    name: str
    description: str
    parameters: dict[str, Any]
    run: Callable[..., str]


@dataclass(frozen=True)
class ToolResult:
    text: str
    is_error: bool


class Toolbox:
    """Реестр tools: один вход для чата и MCP."""

    def __init__(self, tools: Iterable[Tool]) -> None:
        self._tools = {tool.name: tool for tool in tools}

    def schemas(self) -> list[dict[str, Any]]:
        """Описания tools в формате OpenAI `tools`."""
        return [
            {
                "type": "function",
                "function": {
                    "name": tool.name,
                    "description": tool.description,
                    "parameters": tool.parameters,
                },
            }
            for tool in self._tools.values()
        ]

    def names(self) -> list[str]:
        """Имена tools реестра, по порядку."""
        return list(self._tools)

    def tools(self) -> list[Tool]:
        """Tools реестра, по порядку."""
        return list(self._tools.values())

    def call(self, name: str, arguments: str | Mapping[str, Any] | None) -> ToolResult:
        tool = self._tools.get(name) if isinstance(name, str) else None
        if tool is None:
            available = ", ".join(self._tools)
            return ToolResult(
                f"Unknown tool {_show(name)}. Available tools: {available}.", is_error=True
            )
        try:
            text = tool.run(**_bind(tool, parse_arguments(arguments)))
            return ToolResult(_sendable(text), is_error=False)
        except ToolError as error:
            return ToolResult(_sendable(str(error)), is_error=True)
        except Exception as error:
            # Сбой внутри tool не должен ронять цикл агента: модель получает его текстом.
            failure = f"{name} failed: {type(error).__name__}: {error}"
            return ToolResult(_sendable(failure), is_error=True)


def _sendable(text: str) -> str:
    """Текст, который можно отправить модели: имя файла не в UTF-8 даёт символы вне Юникода."""
    return text.encode("utf-8", errors="replace").decode("utf-8")


def parse_arguments(arguments: str | Mapping[str, Any] | None) -> dict[str, Any]:
    """Аргументы вызова словарём; `ToolError`, если модель прислала не JSON-объект."""
    value: Any = arguments
    # Два прохода: локальные модели иногда кодируют аргументы в JSON дважды.
    for _ in range(2):
        if not isinstance(value, str):
            break
        if not value.strip():
            return {}
        try:
            value = json.loads(value)
        except json.JSONDecodeError as error:
            raise ToolError(
                f"Arguments are not valid JSON ({error.msg} at position {error.pos}). "
                'Send a JSON object, for example {"path": "notes.md"}.'
            ) from None
    if value is None:
        return {}
    if not isinstance(value, Mapping):
        raise ToolError(
            f"Arguments must be a JSON object with named parameters, got {_show(value)}."
        )
    return dict(value)


def _bind(tool: Tool, arguments: dict[str, Any]) -> dict[str, Any]:
    properties: Mapping[str, Any] = tool.parameters.get("properties", {})
    bound: dict[str, Any] = {}
    for key, schema in properties.items():
        value = arguments.get(key)
        if value is not None:
            bound[key] = _coerce(key, schema.get("type"), value)
    missing = [key for key in tool.parameters.get("required", []) if key not in bound]
    if missing:
        names = ", ".join(repr(key) for key in missing)
        raise ToolError(f"Missing required parameter {names} for tool {tool.name!r}.")
    return bound


_TYPE_NAMES = {
    "integer": "an integer",
    "boolean": "a boolean (true or false)",
    "string": "a string",
}
_NO_CONVERSION = object()
_PLAIN_INTEGER = re.compile(r"[+-]?[0-9]+")


def _coerce(key: str, expected: Any, value: Any) -> Any:
    converted = _convert(expected, value)
    if converted is _NO_CONVERSION:
        raise ToolError(f"Parameter {key!r} must be {_TYPE_NAMES[expected]}, got {_show(value)}.")
    return converted


def _convert(expected: Any, value: Any) -> Any:
    """Значение, приведённое к типу схемы, или `_NO_CONVERSION`. Прочие типы схемы не трогаем."""
    is_number = isinstance(value, (int, float)) and not isinstance(value, bool)
    if expected == "integer":
        if isinstance(value, int) and is_number:
            return value
        if isinstance(value, float) and value.is_integer():
            return int(value)
        if isinstance(value, str) and _PLAIN_INTEGER.fullmatch(value.strip()):
            return int(value)
        return _NO_CONVERSION
    if expected == "boolean":
        if isinstance(value, bool):
            return value
        if isinstance(value, str) and value.strip().lower() in ("true", "false"):
            return value.strip().lower() == "true"
        return _NO_CONVERSION
    if expected == "string":
        if isinstance(value, str):
            return value
        if is_number:
            return str(value)
        return _NO_CONVERSION
    return value


def _show(value: Any) -> str:
    """Значение так, как его прислала модель, — для текста ошибки."""
    text = json.dumps(value, ensure_ascii=False, default=str)
    return text if len(text) <= 80 else text[:77] + "..."
