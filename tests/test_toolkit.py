"""Приёмочные тесты исполнителя вызовов tools (`Toolbox`) — тикет #7.

Каждый тест соответствует проверке из раздела «Исполнитель (`Toolbox`)». Тексты для модели
проверяются по фактам (имя параметра, тип, значение, имена tools), а не по формулировкам.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from typing import Any

import pytest

# isort: split — иначе ruff сортирует этот импорт по-разному до и после появления модуля.
from local_agents.toolkit import Tool, Toolbox, ToolError, ToolResult

# Схема тестового tool: один обязательный параметр и по одному необязательному каждого типа.
PROBE_PARAMETERS: dict[str, Any] = {
    "type": "object",
    "properties": {
        "subject": {"type": "string"},
        "retries": {"type": "integer"},
        "verbose": {"type": "boolean"},
        "note": {"type": "string"},
    },
    "required": ["subject"],
}

# Схема tool без параметров.
NO_PARAMETERS: dict[str, Any] = {"type": "object", "properties": {}, "required": []}


class Probe:
    """Тестовый `run`: запоминает именованные аргументы каждого вызова."""

    def __init__(self, reply: str = "probe reply") -> None:
        self.calls: list[dict[str, Any]] = []
        self.reply = reply

    def __call__(self, **kwargs: Any) -> str:
        self.calls.append(kwargs)
        return self.reply


def probe_tool(probe: Probe, name: str = "probe", parameters: dict[str, Any] | None = None) -> Tool:
    return Tool(
        name=name,
        description=f"Test tool {name}.",
        parameters=PROBE_PARAMETERS if parameters is None else parameters,
        run=probe,
    )


def assert_called_once_with(probe: Probe, **expected: Any) -> None:
    """Tool вызван ровно один раз, и названные параметры дошли до него с этими значениями и типами.

    Сравниваются только названные параметры: тикет не закрепляет, как tool получает необязательный
    параметр, которого нет в вызове, — как `None` или вовсе не получает.
    """
    assert len(probe.calls) == 1
    for name, value in expected.items():
        assert name in probe.calls[0]
        assert probe.calls[0][name] == value
        assert type(probe.calls[0][name]) is type(value)


def raising(error: Exception) -> Callable[..., str]:
    """Тестовый `run`, который всегда падает с заданным исключением."""

    def run(**_: Any) -> str:
        raise error

    return run


# --- schemas() ---------------------------------------------------------------------------------


def test_schemas_describe_every_tool_in_openai_format() -> None:
    first = Tool(
        name="alpha_lookup",
        description="Looks a thing up.",
        parameters=PROBE_PARAMETERS,
        run=Probe(),
    )
    second = Tool(
        name="beta_store",
        description="Stores a thing.",
        parameters=NO_PARAMETERS,
        run=Probe(),
    )

    schemas = Toolbox([first, second]).schemas()

    assert len(schemas) == 2
    assert [entry["type"] for entry in schemas] == ["function", "function"]
    by_name = {entry["function"]["name"]: entry["function"] for entry in schemas}
    assert set(by_name) == {"alpha_lookup", "beta_store"}
    for tool in (first, second):
        assert by_name[tool.name]["description"] == tool.description
        assert by_name[tool.name]["parameters"] == tool.parameters


def test_toolbox_accepts_any_iterable_of_tools() -> None:
    """`tools` объявлен как `Iterable[Tool]` — одноразовый генератор тоже подходит."""
    probe = Probe()
    box = Toolbox(tool for tool in [probe_tool(probe)])

    assert [entry["function"]["name"] for entry in box.schemas()] == ["probe"]
    assert [entry["function"]["name"] for entry in box.schemas()] == ["probe"]
    assert not box.call("probe", {"subject": "x"}).is_error
    assert_called_once_with(probe, subject="x")


# --- call(): успешный вызов и неизвестное имя --------------------------------------------------


def test_call_returns_tool_text_as_successful_result() -> None:
    probe = Probe(reply="all done: 3 items")
    box = Toolbox([probe_tool(probe)])

    result = box.call("probe", {"subject": "x"})

    assert isinstance(result, ToolResult)
    assert result.is_error is False
    assert result.text == "all done: 3 items"
    assert_called_once_with(probe, subject="x")


def test_unknown_tool_is_error_listing_available_tools() -> None:
    alpha, beta = Probe(), Probe()
    box = Toolbox([probe_tool(alpha, "alpha_lookup"), probe_tool(beta, "beta_store")])

    result = box.call("gamma_delete", {"subject": "x"})

    assert result.is_error is True
    assert "alpha_lookup" in result.text
    assert "beta_store" in result.text
    assert alpha.calls == []
    assert beta.calls == []


# --- call(): формы `arguments` -----------------------------------------------------------------


def test_arguments_as_json_string() -> None:
    probe = Probe()
    box = Toolbox([probe_tool(probe)])

    result = box.call("probe", '{"subject": "привет", "retries": 2, "verbose": true}')

    assert result.is_error is False
    assert_called_once_with(probe, subject="привет", retries=2, verbose=True)


def test_arguments_as_mapping() -> None:
    probe = Probe()
    box = Toolbox([probe_tool(probe)])

    result = box.call("probe", {"subject": "привет", "retries": 2, "verbose": False})

    assert result.is_error is False
    assert_called_once_with(probe, subject="привет", retries=2, verbose=False)


@pytest.mark.parametrize("arguments", [None, ""], ids=["none", "empty_string"])
def test_none_and_empty_string_mean_no_arguments(arguments: str | None) -> None:
    probe = Probe(reply="pong")
    box = Toolbox([probe_tool(probe, "ping", NO_PARAMETERS)])

    result = box.call("ping", arguments)

    assert result.is_error is False
    assert result.text == "pong"
    assert probe.calls == [{}]


@pytest.mark.parametrize("arguments", [None, ""], ids=["none", "empty_string"])
def test_no_arguments_for_tool_with_required_parameter_is_error(arguments: str | None) -> None:
    """«Нет аргументов» + обязательный параметр = ошибка об отсутствующем параметре."""
    probe = Probe()
    box = Toolbox([probe_tool(probe)])

    result = box.call("probe", arguments)

    assert result.is_error is True
    assert "subject" in result.text
    assert probe.calls == []


def test_arguments_as_double_encoded_json_string() -> None:
    probe = Probe()
    box = Toolbox([probe_tool(probe)])
    double_encoded = json.dumps(json.dumps({"subject": "привет", "retries": 2}))

    result = box.call("probe", double_encoded)

    assert result.is_error is False
    assert_called_once_with(probe, subject="привет", retries=2)


@pytest.mark.parametrize(
    "arguments",
    ['{"subject": ', "{subject: x}", "not json at all", '{"subject": "x"'],
    ids=["cut_off", "unquoted_key", "plain_text", "missing_brace"],
)
def test_invalid_json_is_error_and_tool_is_not_called(arguments: str) -> None:
    probe = Probe()
    box = Toolbox([probe_tool(probe)])

    result = box.call("probe", arguments)

    assert result.is_error is True
    assert probe.calls == []


@pytest.mark.parametrize(
    "arguments",
    ['["subject", "x"]', "42", "true"],
    ids=["array", "number", "boolean"],
)
def test_json_that_is_not_an_object_is_error_and_tool_is_not_called(arguments: str) -> None:
    probe = Probe()
    box = Toolbox([probe_tool(probe)])

    result = box.call("probe", arguments)

    assert result.is_error is True
    assert probe.calls == []


# --- call(): приведение типов ------------------------------------------------------------------


def test_string_is_coerced_to_integer() -> None:
    probe = Probe()
    box = Toolbox([probe_tool(probe)])

    result = box.call("probe", {"subject": "x", "retries": "10"})

    assert result.is_error is False
    assert_called_once_with(probe, retries=10)


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("true", True),
        ("True", True),
        ("TRUE", True),
        ("false", False),
        ("False", False),
        ("FALSE", False),
    ],
)
def test_string_is_coerced_to_boolean_in_any_case(raw: str, expected: bool) -> None:
    probe = Probe()
    box = Toolbox([probe_tool(probe)])

    result = box.call("probe", {"subject": "x", "verbose": raw})

    assert result.is_error is False
    assert_called_once_with(probe, verbose=expected)


@pytest.mark.parametrize(
    "arguments",
    [{"subject": 79161234567}, '{"subject": 79161234567}'],
    ids=["mapping", "json_string"],
)
def test_number_is_coerced_to_string(arguments: str | dict[str, Any]) -> None:
    probe = Probe()
    box = Toolbox([probe_tool(probe)])

    result = box.call("probe", arguments)

    assert result.is_error is False
    assert_called_once_with(probe, subject="79161234567")


@pytest.mark.parametrize(
    "with_null",
    [{"subject": "x", "note": None, "retries": None}, '{"subject": "x", "note": null}'],
    ids=["mapping", "json_string"],
)
def test_null_for_optional_parameter_equals_its_absence(with_null: str | dict[str, Any]) -> None:
    probe = Probe()
    box = Toolbox([probe_tool(probe)])

    absent = box.call("probe", {"subject": "x"})
    null = box.call("probe", with_null)

    assert absent.is_error is False
    assert null.is_error is False
    assert len(probe.calls) == 2
    # Tool не отличает null от отсутствия параметра: оба вызова пришли с одними аргументами.
    assert probe.calls[1] == probe.calls[0]
    assert probe.calls[1].get("note") is None
    assert probe.calls[1]["subject"] == "x"


def test_parameters_missing_from_schema_are_ignored() -> None:
    probe = Probe()
    box = Toolbox([probe_tool(probe)])

    plain = box.call("probe", {"subject": "x"})
    extra = box.call("probe", {"subject": "x", "colour": "red", "depth": 3})

    assert plain.is_error is False
    assert extra.is_error is False
    assert len(probe.calls) == 2
    assert "colour" not in probe.calls[1]
    assert "depth" not in probe.calls[1]
    assert probe.calls[1] == probe.calls[0]


@pytest.mark.parametrize(
    ("parameter", "value", "expected_type"),
    [("retries", "twelve", "integer"), ("verbose", "perhaps", "boolean")],
    ids=["integer", "boolean"],
)
def test_value_that_cannot_be_coerced_is_error_naming_parameter_type_and_value(
    parameter: str, value: str, expected_type: str
) -> None:
    probe = Probe()
    box = Toolbox([probe_tool(probe)])

    result = box.call("probe", {"subject": "x", parameter: value})

    assert result.is_error is True
    assert parameter in result.text
    assert expected_type in result.text
    assert value in result.text
    assert probe.calls == []


@pytest.mark.parametrize(
    "arguments",
    [{}, {"retries": 3}, "{}", '{"note": "only optional"}'],
    ids=["empty_mapping", "only_optional", "empty_json", "only_optional_json"],
)
def test_missing_required_parameter_is_error_naming_it(arguments: str | dict[str, Any]) -> None:
    probe = Probe()
    box = Toolbox([probe_tool(probe)])

    result = box.call("probe", arguments)

    assert result.is_error is True
    assert "subject" in result.text
    assert probe.calls == []


# --- call(): сбои внутри tool ------------------------------------------------------------------


def test_tool_error_becomes_error_result_with_its_text() -> None:
    tool = Tool(
        name="failing",
        description="Always fails.",
        parameters=NO_PARAMETERS,
        run=raising(ToolError("quota exhausted for zone 17")),
    )

    result = Toolbox([tool]).call("failing", None)

    assert result.is_error is True
    assert "quota exhausted for zone 17" in result.text


class _CustomFailure(Exception):
    """Исключение, о котором исполнитель заранее знать не может."""


@pytest.mark.parametrize(
    "error",
    [
        RuntimeError("engine stalled at step 42"),
        ValueError("engine stalled at step 42"),
        OSError("engine stalled at step 42"),
        _CustomFailure("engine stalled at step 42"),
    ],
    ids=["runtime_error", "value_error", "os_error", "custom"],
)
def test_any_other_exception_becomes_error_result_with_its_text(error: Exception) -> None:
    tool = Tool(
        name="failing",
        description="Always fails.",
        parameters=NO_PARAMETERS,
        run=raising(error),
    )

    # Исключение не должно выйти наружу: иначе тест упадёт здесь, а не на утверждении.
    result = Toolbox([tool]).call("failing", {})

    assert result.is_error is True
    assert "engine stalled at step 42" in result.text


@pytest.mark.parametrize(
    ("name", "arguments"),
    [
        ("no_such_tool", {}),
        ("no_such_tool", "{broken"),
        ("probe", "{broken"),
        ("probe", "[]"),
        ("probe", {}),
        ("probe", {"subject": "x", "retries": "many"}),
        ("failing", {}),
    ],
    ids=[
        "unknown_tool",
        "unknown_tool_bad_json",
        "bad_json",
        "not_an_object",
        "missing_required",
        "uncoercible",
        "tool_crash",
    ],
)
def test_call_never_raises_and_reports_every_failure_as_error(
    name: str, arguments: str | dict[str, Any]
) -> None:
    box = Toolbox(
        [
            probe_tool(Probe()),
            Tool(
                name="failing",
                description="Always fails.",
                parameters=NO_PARAMETERS,
                run=raising(ZeroDivisionError("division by zero")),
            ),
        ]
    )

    result = box.call(name, arguments)

    assert isinstance(result, ToolResult)
    assert result.is_error is True
