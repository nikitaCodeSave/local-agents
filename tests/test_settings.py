"""Приёмочные тесты настроек (`local_agents.settings`) — тикет #13; числа потолков — из #15.

Место файла настроек и каталог Базы по умолчанию — из тикета #24: `config.toml` и `data/base`
в каталоге проекта. Настройки читаются так, как их читают команды: `load_settings()` и
`settings_path()`. Каталог проекта (`LOCAL_AGENTS_PROJECT`) и домашний каталог подменены
временными в `tests/conftest.py`: настоящих `config.toml` и `data/` тесты не читают и не меняют.
Текущий каталог — третий временный: путь, по ошибке отсчитанный от него, виден. Тексты
`SettingsError` проверяются по фактам (кириллица, путь файла, имя ключа), а не по формулировкам.

Параметры запроса — рассуждения модели, потолки ответа и результата tool, число прошлых
вопросов — и проверка окна (`check_window`) — из тикета #25. Функция `check_window` вызывается
через модуль (`settings_module.check_window`): пока её нет, каждый её тест падает сам, а сбор
файла не срывается.
"""

from __future__ import annotations

import dataclasses
import json
import re
import tomllib
from datetime import date
from pathlib import Path
from typing import Any

import pytest

import local_agents.settings as settings_module
from local_agents.agent import system_instructions
from local_agents.contacts import contact_tools
from local_agents.settings import (
    CHARS_PER_TOKEN,
    SETTINGS_SAMPLE,
    Settings,
    SettingsError,
    load_settings,
    settings_path,
)
from local_agents.toolkit import Toolbox

CYRILLIC = re.compile("[а-яё]", re.IGNORECASE)

VARIABLE = "LOCAL_AGENTS_PROJECT"

DEFAULT_ENDPOINT = "http://127.0.0.1:8000/v1"
DEFAULT_WINDOW = 32768

# Файл со всеми пятью ключами; значения отличаются от значений по умолчанию.
FULL = """\
endpoint = "http://192.0.2.7:1234/v1"
model = "qwen3.5-35b-a3b-fp8"
context_window = 65536
base = "/srv/data/people"
api_key = "secret-key"
"""

# Один ключ в файле: ключ -> (строка файла, ожидаемое значение поля).
SINGLE_KEYS: dict[str, tuple[str, object]] = {
    "endpoint": ('endpoint = "http://192.0.2.7:1234/v1"', "http://192.0.2.7:1234/v1"),
    "model": ('model = "qwen3.5-35b-a3b-fp8"', "qwen3.5-35b-a3b-fp8"),
    "context_window": ("context_window = 65536", 65536),
    "base": ('base = "/srv/data/people"', Path("/srv/data/people")),
    "api_key": ('api_key = "secret-key"', "secret-key"),
}

# Окно -> (потолок ответа модели в токенах, потолок выдачи tool в символах). Потолок выдачи —
# `int(окно // 8 * 2.3)`, буквально по тикету #15; 2.3 записано в тестах числом, а не взято из
# `local_agents.settings`: ожидания не зависят от того, что стоит в коде.
# Для 1030 важен порядок действий: `int(1030 // 8 * 2.3) == 294`, а `int(1030 * 2.3) // 8 == 296`.
# Для 1360 важно, что формула считается так, как её считает Python: `170 * 2.3` — это
# `390.99999999999994`, а не 391.
LIMITS = [
    (32768, 4096, 9420),
    (16384, 2048, 4710),
    (131072, 16384, 37683),
    (10000, 1250, 2875),
    (1360, 170, 390),
    (1030, 128, 294),
    (1024, 128, 294),
]

# Файлы, которые не разбираются как TOML.
NOT_TOML: dict[str, bytes] = {
    "no_value": b"model = \n",
    "no_equals_sign": b'endpoint "http://127.0.0.1:8000/v1"\n',
    "unclosed_string": b'model = "qwen\n',
    "not_utf8": b'model = "\xff\xfe"\n',
}

# Неизвестные ключи: случай -> (текст файла, имя ключа, которое должно быть в тексте ошибки).
UNKNOWN_KEYS: dict[str, tuple[str, str]] = {
    "misspelled": ("contxt_window = 32768\n", "contxt_window"),
    "extra_next_to_known": ('model = "qwen"\ntemperature = 1\n', "temperature"),
    "table": ('[server]\nendpoint = "http://127.0.0.1:8000/v1"\n', "server"),
}

# Значения не того типа; первые два — из тикета.
WRONG_TYPES: dict[str, str] = {
    "window_is_a_string": 'context_window = "32k"\n',
    "name_is_a_number": "model = 5\n",
    "endpoint_is_a_number": "endpoint = 8000\n",
    "base_is_a_number": "base = 5\n",
    "api_key_is_a_number": "api_key = 123\n",
    "window_is_a_float": "context_window = 32768.5\n",
    "window_is_a_list": "context_window = [32768]\n",
}

TOO_SMALL_WINDOWS = [1023, 512, 1, 0, -32768]

# Пустые значения, с которыми команды работали бы в текущем каталоге или без адреса модели.
EMPTY_VALUES: dict[str, str] = {
    "base_is_empty": 'base = ""\n',
    "base_is_one_space": 'base = " "\n',
    "base_is_spaces": 'base = "    "\n',
    "base_is_empty_among_right_keys": FULL.replace('"/srv/data/people"', '""'),
    "endpoint_is_empty": 'endpoint = ""\n',
    "endpoint_is_empty_among_right_keys": FULL.replace('"http://192.0.2.7:1234/v1"', '""'),
}

# По одной ошибке каждого вида из тикета — для файла, путь которого задан явно.
ERRORS_OF_EVERY_KIND: dict[str, str] = {
    "not_toml": "model = \n",
    "unknown_key": "contxt_window = 32768\n",
    "wrong_type": 'context_window = "32k"\n',
    "window_below_1024": "context_window = 1023\n",
    "empty_base": 'base = ""\n',
    "empty_endpoint": 'endpoint = ""\n',
}

# Ключ `base` в файле настроек -> каталог Базы: `{project}`, `{home}` и `{tmp}` — каталог проекта,
# домашний каталог и каталог теста.
BASES: dict[str, tuple[str, str]] = {
    "relative": ("people", "{project}/people"),
    "relative_nested": ("data/base", "{project}/data/base"),
    "tilde": ("~/x", "{home}/x"),
    "absolute": ("{tmp}/absolute/people", "{tmp}/absolute/people"),
}

# Файл настроек старого места: его больше никто не читает.
OLD_PLACE = 'model = "x"\nbase = "/srv/old/contacts"\n'

# --- тикет #25: параметры запроса ---------------------------------------------------------------

# Четыре новых ключа; значения — из тикета, все отличаются от значений по умолчанию.
REQUEST_KEYS = """\
reasoning = "off"
max_output_tokens = 8192
max_result_tokens = 2048
memory_questions = 3
"""
REQUEST_KEY_NAMES = ("reasoning", "max_output_tokens", "max_result_tokens", "memory_questions")

# Значения новых ключей, когда в файле их нет, при окне по умолчанию.
REQUEST_DEFAULTS: dict[str, object] = {
    "reasoning": "on",
    "max_output_tokens": 4096,
    "max_result_tokens": 4096,
    "memory_questions": None,
}

# Один новый ключ в файле: ключ -> (строка файла, ожидаемое значение поля).
SINGLE_REQUEST_KEYS: dict[str, tuple[str, object]] = {
    "reasoning": ('reasoning = "off"', "off"),
    "max_output_tokens": ("max_output_tokens = 8192", 8192),
    "max_result_tokens": ("max_result_tokens = 2048", 2048),
    "memory_questions": ("memory_questions = 3", 3),
}

# Откуда берутся настройки без новых ключей: `None` — файла нет, иначе текст файла.
WITHOUT_REQUEST_KEYS: dict[str, str | None] = {
    "no_file": None,
    "empty_file": "",
    "old_keys_only": 'endpoint = "http://192.0.2.7:1234/v1"\nmodel = "qwen3.5-35b-a3b-fp8"\n',
}

# Потолки `max_output_tokens` и `max_result_tokens`.
LIMIT_KEYS = ("max_output_tokens", "max_result_tokens")

# Потолок, который принимается: случай -> (текст файла с `{key}`, ожидаемое значение потолка).
ACCEPTED_LIMITS: dict[str, tuple[str, int]] = {
    "one_token": ("{key} = 1\n", 1),
    "one_below_the_default_window": ("{key} = 32767\n", 32767),
    # Больше окна по умолчанию, но меньше окна из того же файла.
    "below_the_window_of_the_file": ("context_window = 65536\n{key} = 40000\n", 40000),
    "written_before_the_window": ("{key} = 40000\ncontext_window = 65536\n", 40000),
    "one_below_the_window_of_the_file": ("context_window = 1024\n{key} = 1023\n", 1023),
}

# Значения `reasoning`, которые не `"on"` и не `"off"`, — как они записаны в файле.
WRONG_REASONING: dict[str, str] = {
    "auto": '"auto"',
    "upper_case": '"ON"',
    "true": "true",
    "one": "1",
    "empty_string": '""',
}

# Потолок, который не принимается: случай -> текст файла с `{key}`.
WRONG_LIMITS: dict[str, str] = {
    "string": '{key} = "4096"\n',
    "float": "{key} = 4096.0\n",
    "true": "{key} = true\n",
    "zero": "{key} = 0\n",
    "negative": "{key} = -4096\n",
    "the_default_window": "{key} = 32768\n",
    "above_the_default_window": "{key} = 40000\n",
    "the_window_of_the_file": "context_window = 8192\n{key} = 8192\n",
    # Меньше окна по умолчанию, но больше окна из того же файла.
    "above_the_window_of_the_file": "context_window = 8192\n{key} = 10000\n",
    "written_before_the_window_of_the_file": "{key} = 8192\ncontext_window = 8192\n",
    "among_right_keys": 'reasoning = "off"\n{key} = 0\nmemory_questions = 3\n',
}

# Значения `memory_questions`, которые не принимаются, — как они записаны в файле.
WRONG_MEMORY: dict[str, str] = {
    "string": '"3"',
    "float": "3.0",
    "fraction": "3.5",
    "true": "true",
    "false": "false",
    "negative": "-1",
    "list": "[3]",
}

# --- тикет #25: проверка окна -------------------------------------------------------------------

# Семь tools Базы: их схемы уходят модели в каждом запросе чата.
TOOL_NAMES = frozenset(
    {"read", "grep", "glob", "edit", "create_contact", "add_journal_entry", "delete_contact"}
)

# Настройки, с которыми инструкции чата, схемы семи tools и один результат tool в запрос не
# помещаются, — три случая из тикета.
NO_ROOM: dict[str, dict[str, Any]] = {
    "window_1024": {"context_window": 1024},
    "output_limit_32000": {"max_output_tokens": 32000},
    "result_limit_30000": {"max_result_tokens": 30000},
}

# Настройки для проверки границы: в третьем случае оба потолка заданы и не равны восьмой части
# окна — место под запрос и результат tool считаются каждый по своему полю.
BOUNDARY_SETTINGS: dict[str, dict[str, Any]] = {
    "defaults": {},
    "window_16384": {"context_window": 16384},
    "own_limits": {"context_window": 10000, "max_output_tokens": 3000, "max_result_tokens": 700},
}

# Схемы с кириллицей: в размер запроса она входит символами, а не записью `\uXXXX`.
BOUNDARY_TOOLS: list[dict[str, Any]] = [
    {
        "type": "function",
        "function": {
            "name": "поиск",
            "description": "Ищет слово в файлах Базы.",
            "parameters": {
                "type": "object",
                "properties": {"слово": {"type": "string"}},
                "required": ["слово"],
            },
        },
    }
]


# --- помощники ---------------------------------------------------------------------------------


def config(path: Path, text: str | bytes) -> Path:
    """Пишет файл настроек (текст — в UTF-8) вместе с каталогами и возвращает путь к нему."""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(text.encode("utf-8") if isinstance(text, str) else text)
    return path


def error_text(path: Path | None = None) -> str:
    """Текст `SettingsError`, с которым `load_settings` отказывается читать файл.

    Без пути настройки читаются так, как их читают команды: из файла в каталоге проекта.
    """
    with pytest.raises(SettingsError) as caught:
        load_settings(path)
    return str(caught.value)


def assert_defaults(settings: Settings, project: Path) -> None:
    """Все пять значений — по умолчанию; База — `data/base` в каталоге проекта."""
    assert isinstance(settings, Settings)
    assert settings.endpoint == DEFAULT_ENDPOINT
    assert settings.model == ""
    assert settings.context_window == DEFAULT_WINDOW
    assert settings.base == project / "data" / "base"
    assert isinstance(settings.base, Path)
    assert settings.api_key == ""


def place(written: str, project: Path, home: Path, tmp_path: Path) -> str:
    """Подставляет в текст каталоги теста."""
    return written.format(project=project, home=home, tmp=tmp_path)


def assert_names_the_file(text: str, path: Path) -> None:
    """Текст для владельца: с кириллицей и с путём файла настроек."""
    assert str(path) in text
    # Путь лежит во временном каталоге и кириллицы не содержит: она — из самого сообщения.
    assert CYRILLIC.search(text.replace(str(path), "")) is not None, text


def assert_names_the_key(text: str, path: Path, key: str) -> None:
    """Текст для владельца: с кириллицей, с путём файла настроек и с именем ключа."""
    assert_names_the_file(text, path)
    # Имя ключа — в самом сообщении, а не в пути файла.
    assert key in text.replace(str(path), "")


def request_values(settings: Settings) -> dict[str, object]:
    """Значения четырёх новых полей настроек."""
    return {name: getattr(settings, name) for name in REQUEST_KEY_NAMES}


def chat_request(tmp_path: Path) -> tuple[str, list[dict[str, Any]]]:
    """То, с чем окно проверяет чат: его системные инструкции и схемы семи tools Базы."""
    base = tmp_path / "base-for-schemas"
    base.mkdir()
    schemas = Toolbox(contact_tools(base)).schemas()
    assert {schema["function"]["name"] for schema in schemas} == TOOL_NAMES
    return system_instructions(date(2026, 12, 6)), schemas


def room_for_the_request(settings: Settings) -> int:
    """Сколько символов запроса помещается в окно: окно без потолка ответа, по 2,3 на токен."""
    return int((settings.context_window - settings.max_output_tokens) * 2.3)


def window_error(settings: Settings, system: str, tools: list[dict[str, Any]]) -> str:
    """Текст `SettingsError`, с которым `check_window` отказывает настройкам."""
    with pytest.raises(SettingsError) as caught:
        settings_module.check_window(settings, system, tools)
    return str(caught.value)


def assert_names_the_window(text: str, settings: Settings) -> None:
    """Текст для владельца: с кириллицей, с именем ключа окна и с размером окна."""
    assert "context_window" in text
    assert str(settings.context_window) in text
    assert CYRILLIC.search(text) is not None, text


# --- фикстуры ----------------------------------------------------------------------------------


@pytest.fixture(autouse=True)
def current_directory(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Текущий каталог — временный и не каталог проекта.

    Относительный путь (например, нераскрытый `~`) тоже остаётся во временном каталоге.
    """
    directory = tmp_path / "current"
    directory.mkdir()
    monkeypatch.chdir(directory)
    return directory


@pytest.fixture
def path(project: Path) -> Path:
    """Путь файла настроек в каталоге проекта; самого файла ещё нет."""
    return project / "config.toml"


@pytest.fixture
def other_path(tmp_path: Path) -> Path:
    """Путь файла настроек вне каталога проекта — его называют `load_settings` явно."""
    return tmp_path / "settings" / "config.toml"


# --- значения по умолчанию ---------------------------------------------------------------------


def test_missing_file_gives_defaults(project: Path) -> None:
    assert not (project / "config.toml").exists()

    settings = load_settings()

    assert_defaults(settings, project)
    assert not (project / "config.toml").exists()


def test_missing_file_at_a_given_path_gives_defaults(other_path: Path, project: Path) -> None:
    settings = load_settings(other_path)

    # База по умолчанию — в каталоге проекта, а не рядом с названным файлом.
    assert_defaults(settings, project)
    assert not other_path.parent.exists()


def test_settings_created_without_a_file_have_the_base_in_the_project(project: Path) -> None:
    assert_defaults(Settings(), project)
    assert Settings() == load_settings()


def test_default_base_is_computed_when_the_settings_are_created(
    tmp_path: Path, project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    before = Settings()
    other = tmp_path / "other-project"
    monkeypatch.setenv(VARIABLE, str(other))

    after = Settings()

    assert after.base == other / "data" / "base"
    assert load_settings().base == other / "data" / "base"
    # Настройки, созданные раньше, остались при своём каталоге.
    assert before.base == project / "data" / "base"


# --- путь файла настроек -----------------------------------------------------------------------


def test_settings_path_is_config_toml_in_the_project(project: Path) -> None:
    assert settings_path() == project / "config.toml"


def test_load_without_argument_reads_settings_path(project: Path) -> None:
    config(project / "config.toml", FULL)

    settings = load_settings()

    assert settings.model == "qwen3.5-35b-a3b-fp8"
    assert settings.context_window == 65536
    assert settings == load_settings(settings_path())


def test_explicit_path_wins_over_settings_path(other_path: Path, project: Path) -> None:
    config(project / "config.toml", 'model = "from-project"\n')
    config(other_path, 'model = "from-argument"\n')

    assert load_settings(other_path).model == "from-argument"
    assert load_settings().model == "from-project"


@pytest.mark.parametrize("location", ["no_file_in_the_project", "empty_file_in_the_project"])
def test_old_place_in_home_is_not_read(project: Path, home: Path, location: str) -> None:
    old = config(home / ".config" / "local-agents" / "config.toml", OLD_PLACE)
    if location == "empty_file_in_the_project":
        config(project / "config.toml", "")

    settings = load_settings()

    assert_defaults(settings, project)
    assert Settings().base == project / "data" / "base"
    assert old.read_bytes() == OLD_PLACE.encode("utf-8")


# --- ключи -------------------------------------------------------------------------------------


def test_all_five_keys_are_read(path: Path) -> None:
    config(path, FULL)

    settings = load_settings()

    assert settings.endpoint == "http://192.0.2.7:1234/v1"
    assert settings.model == "qwen3.5-35b-a3b-fp8"
    assert settings.context_window == 65536
    assert settings.base == Path("/srv/data/people")
    assert isinstance(settings.base, Path)
    assert settings.api_key == "secret-key"


@pytest.mark.parametrize("key", list(SINGLE_KEYS))
def test_keys_left_out_keep_their_defaults(path: Path, project: Path, key: str) -> None:
    line, value = SINGLE_KEYS[key]
    expected: dict[str, object] = {
        "endpoint": DEFAULT_ENDPOINT,
        "model": "",
        "context_window": DEFAULT_WINDOW,
        "base": project / "data" / "base",
        "api_key": "",
    }
    expected[key] = value
    config(path, line + "\n")

    settings = load_settings()

    found = {name: getattr(settings, name) for name in expected}
    assert found == expected


def test_empty_file_gives_defaults(path: Path, project: Path) -> None:
    config(path, "")

    assert_defaults(load_settings(), project)


@pytest.mark.parametrize(
    ("written", "parts"),
    [("~/x", ("x",)), ("~/data/people", ("data", "people")), ("~", ())],
    ids=["tilde_x", "tilde_nested", "tilde_alone"],
)
def test_tilde_in_base_is_expanded_to_home(
    path: Path, home: Path, written: str, parts: tuple[str, ...]
) -> None:
    settings = load_settings(config(path, f'base = "{written}"\n'))

    assert settings.base == home.joinpath(*parts)
    assert isinstance(settings.base, Path)
    assert "~" not in str(settings.base)


# --- каталог Базы из файла ---------------------------------------------------------------------


@pytest.mark.parametrize("case", list(BASES))
def test_base_from_the_file_is_counted_from_the_project(
    tmp_path: Path,
    project: Path,
    home: Path,
    current_directory: Path,
    monkeypatch: pytest.MonkeyPatch,
    case: str,
) -> None:
    written, expected = (place(text, project, home, tmp_path) for text in BASES[case])
    config(project / "config.toml", f'base = "{written}"\n')
    assert Path.cwd() == current_directory != project

    settings = load_settings()

    assert settings.base == Path(expected)
    assert isinstance(settings.base, Path)
    assert settings.base.is_absolute()
    # Из другого текущего каталога ответ тот же.
    monkeypatch.chdir(tmp_path)
    assert load_settings().base == Path(expected)


@pytest.mark.parametrize("case", list(BASES))
def test_base_from_a_file_at_a_given_path_is_counted_from_the_project(
    tmp_path: Path, project: Path, home: Path, other_path: Path, case: str
) -> None:
    written, expected = (place(text, project, home, tmp_path) for text in BASES[case])
    config(other_path, f'model = "from-argument"\nbase = "{written}"\n')

    settings = load_settings(other_path)

    assert settings.model == "from-argument"
    # Относительный путь — от каталога проекта, а не от каталога названного файла.
    assert settings.base == Path(expected)


def test_file_at_a_given_path_without_base_has_the_base_in_the_project(
    project: Path, other_path: Path
) -> None:
    config(other_path, 'model = "from-argument"\n')

    settings = load_settings(other_path)

    assert settings.model == "from-argument"
    assert settings.base == project / "data" / "base"


def test_base_from_the_command_line_is_still_counted_from_the_current_directory(
    project: Path, current_directory: Path
) -> None:
    """`with_base` — путь из `--base`: тикет его не меняет."""
    config(project / "config.toml", 'base = "people"\n')

    settings = load_settings().with_base("given")

    assert Path.cwd() / settings.base == current_directory / "given"


# --- образец файла настроек --------------------------------------------------------------------


def test_settings_sample_is_toml_with_the_base_in_data_base() -> None:
    values = tomllib.loads(SETTINGS_SAMPLE)

    assert values["base"] == "data/base"


@pytest.mark.parametrize("given", [False, True], ids=["in_the_project", "at_a_given_path"])
def test_file_with_the_text_of_the_sample_is_read_without_an_error(
    project: Path, other_path: Path, given: bool
) -> None:
    values = tomllib.loads(SETTINGS_SAMPLE)
    file = config(other_path if given else project / "config.toml", SETTINGS_SAMPLE)

    settings = load_settings(file) if given else load_settings()

    assert settings.base == project / "data" / "base"
    # Остальные значения — те, что записаны в образце.
    for key in values.keys() - {"base"}:
        assert getattr(settings, key) == values[key]


# --- потолки -----------------------------------------------------------------------------------


def test_chars_per_token_is_2_3() -> None:
    assert CHARS_PER_TOKEN == 2.3


@pytest.mark.parametrize(("window", "output_tokens", "result_chars"), LIMITS)
def test_limits_are_one_eighth_of_the_window(
    window: int, output_tokens: int, result_chars: int
) -> None:
    settings = Settings(context_window=window)

    assert settings.max_output_tokens == window // 8 == output_tokens
    assert settings.max_result_tokens == window // 8 == output_tokens
    assert settings.max_result_chars == int(window // 8 * 2.3) == result_chars
    # Потолок — целое число символов и там, где произведение вышло без дробной части.
    assert isinstance(settings.max_result_chars, int)


@pytest.mark.parametrize(("window", "output_tokens", "result_chars"), LIMITS)
def test_limits_follow_the_window_from_the_file(
    path: Path, window: int, output_tokens: int, result_chars: int
) -> None:
    settings = load_settings(config(path, f"context_window = {window}\n"))

    assert settings.context_window == window
    assert settings.max_output_tokens == output_tokens
    assert settings.max_result_tokens == output_tokens
    assert settings.max_result_chars == result_chars
    # Без остальных новых ключей — они по умолчанию.
    assert settings.reasoning == "on"
    assert settings.memory_questions is None


def test_default_limits_are_4096_tokens_and_9420_chars(path: Path) -> None:
    settings = load_settings(path)

    assert settings.context_window == 32768
    assert settings.max_output_tokens == 4096
    assert settings.max_result_chars == 9420


# --- ошибки ------------------------------------------------------------------------------------


@pytest.mark.parametrize("case", list(NOT_TOML))
def test_file_that_is_not_toml_is_an_error(path: Path, case: str) -> None:
    config(path, NOT_TOML[case])

    text = error_text()

    assert_names_the_file(text, path)


@pytest.mark.parametrize("case", list(UNKNOWN_KEYS))
def test_unknown_key_is_an_error_that_names_it(path: Path, case: str) -> None:
    content, key = UNKNOWN_KEYS[case]
    config(path, content)

    text = error_text()

    assert_names_the_file(text, path)
    # Имя ключа — в самом сообщении, а не в пути файла.
    assert key not in str(path)
    assert key in text


@pytest.mark.parametrize("case", list(WRONG_TYPES))
def test_value_of_a_wrong_type_is_an_error(path: Path, case: str) -> None:
    config(path, WRONG_TYPES[case])

    text = error_text()

    assert_names_the_file(text, path)


@pytest.mark.parametrize("window", TOO_SMALL_WINDOWS)
def test_window_below_1024_is_an_error(path: Path, window: int) -> None:
    config(path, f"context_window = {window}\n")

    text = error_text()

    assert_names_the_file(text, path)


@pytest.mark.parametrize("case", list(EMPTY_VALUES))
def test_empty_base_or_endpoint_is_an_error(path: Path, case: str) -> None:
    config(path, EMPTY_VALUES[case])

    text = error_text()

    assert_names_the_file(text, path)


def test_window_of_exactly_1024_is_accepted(path: Path) -> None:
    assert load_settings(config(path, "context_window = 1024\n")).context_window == 1024


def test_error_in_the_file_at_the_default_path_names_that_path(project: Path) -> None:
    default = config(project / "config.toml", "contxt_window = 32768\n")
    assert default == settings_path()

    with pytest.raises(SettingsError) as caught:
        load_settings()

    assert_names_the_file(str(caught.value), default)
    assert "contxt_window" in str(caught.value)


@pytest.mark.parametrize("case", list(ERRORS_OF_EVERY_KIND))
def test_error_in_a_file_at_a_given_path_names_that_path(other_path: Path, case: str) -> None:
    text = error_text(config(other_path, ERRORS_OF_EVERY_KIND[case]))

    assert_names_the_file(text, other_path)


def test_one_wrong_key_among_right_ones_is_still_an_error(path: Path) -> None:
    config(path, FULL + 'context_window_tokens = "32k"\n')

    text = error_text()

    assert_names_the_file(text, path)
    assert "context_window_tokens" in text


# --- параметры запроса: значения по умолчанию (тикет #25) --------------------------------------


@pytest.mark.parametrize("case", list(WITHOUT_REQUEST_KEYS))
def test_request_settings_have_defaults_without_the_new_keys(path: Path, case: str) -> None:
    content = WITHOUT_REQUEST_KEYS[case]
    if content is not None:
        config(path, content)

    settings = load_settings()

    assert request_values(settings) == REQUEST_DEFAULTS
    assert settings.max_result_chars == 9420
    assert settings.context_window == DEFAULT_WINDOW


def test_settings_created_without_arguments_have_the_request_defaults() -> None:
    settings = Settings()

    assert request_values(settings) == REQUEST_DEFAULTS
    assert settings.max_result_chars == 9420
    assert settings == load_settings()


def test_request_settings_are_fields_of_the_settings() -> None:
    names = {entry.name for entry in dataclasses.fields(Settings)}

    assert set(REQUEST_KEY_NAMES) <= names
    # Поля заполнены числами и у настроек, созданных без них: это не свойства, считаемые на лету.
    values = dataclasses.asdict(Settings(context_window=16384))
    assert (values["max_output_tokens"], values["max_result_tokens"]) == (2048, 2048)


def test_limits_given_to_the_settings_are_kept() -> None:
    assert Settings(max_output_tokens=8192).max_output_tokens == 8192
    # Потолок, который не задан, по-прежнему выводится из окна.
    assert Settings(max_output_tokens=8192).max_result_tokens == 4096
    settings = Settings(context_window=16384, max_result_tokens=1000)
    assert settings.max_output_tokens == 2048
    assert settings.max_result_tokens == 1000
    assert settings.max_result_chars == int(1000 * 2.3) == 2300
    assert Settings(memory_questions=0).memory_questions == 0
    assert Settings(reasoning="off").reasoning == "off"


def test_replace_of_the_window_does_not_recompute_the_limits() -> None:
    settings = dataclasses.replace(Settings(), context_window=16384)

    assert settings.context_window == 16384
    assert (settings.max_output_tokens, settings.max_result_tokens) == (4096, 4096)
    assert settings.max_result_chars == 9420
    # Окно меняют вместе с потолками.
    changed = dataclasses.replace(
        Settings(), context_window=16384, max_output_tokens=2048, max_result_tokens=2048
    )
    assert changed == Settings(context_window=16384)


def test_another_base_keeps_the_request_settings() -> None:
    settings = Settings(
        context_window=16384, reasoning="off", max_output_tokens=3000, memory_questions=2
    )

    moved = settings.with_base("given")

    assert request_values(moved) == request_values(settings)
    assert moved.max_result_chars == settings.max_result_chars == 4710
    assert moved.context_window == 16384


# --- параметры запроса: ключи файла (тикет #25) ------------------------------------------------


def test_the_four_request_keys_are_read(path: Path) -> None:
    settings = load_settings(config(path, REQUEST_KEYS))

    assert settings.reasoning == "off"
    assert settings.max_output_tokens == 8192
    assert settings.max_result_tokens == 2048
    assert settings.memory_questions == 3
    assert settings.max_result_chars == int(2048 * 2.3) == 4710
    # Окно остаётся своим: потолки его не меняют.
    assert settings.context_window == DEFAULT_WINDOW


@pytest.mark.parametrize("window_first", [True, False], ids=["window_first", "window_last"])
def test_request_keys_do_not_change_the_window_of_the_file(path: Path, window_first: bool) -> None:
    window = "context_window = 65536\n"
    config(path, window + REQUEST_KEYS if window_first else REQUEST_KEYS + window)

    settings = load_settings()

    assert settings.context_window == 65536
    assert request_values(settings) == {
        "reasoning": "off",
        "max_output_tokens": 8192,
        "max_result_tokens": 2048,
        "memory_questions": 3,
    }


@pytest.mark.parametrize("key", list(SINGLE_REQUEST_KEYS))
def test_request_keys_left_out_keep_their_defaults(path: Path, key: str) -> None:
    line, value = SINGLE_REQUEST_KEYS[key]
    config(path, line + "\n")

    settings = load_settings()

    assert request_values(settings) == {**REQUEST_DEFAULTS, key: value}
    assert settings.context_window == DEFAULT_WINDOW


def test_reasoning_on_written_in_the_file_is_read(path: Path) -> None:
    assert load_settings(config(path, 'reasoning = "on"\n')).reasoning == "on"


def test_memory_questions_of_zero_is_accepted(path: Path) -> None:
    settings = load_settings(config(path, "memory_questions = 0\n"))

    # Ноль — это «не помнить прошлых вопросов», а не «ключ не задан».
    assert settings.memory_questions == 0
    assert settings.memory_questions is not None
    assert type(settings.memory_questions) is int


@pytest.mark.parametrize(
    ("content", "output_tokens", "result_tokens"),
    [
        ("context_window = 16384\nmax_result_tokens = 1000\n", 2048, 1000),
        ("max_output_tokens = 1000\ncontext_window = 16384\n", 1000, 2048),
    ],
    ids=["result_limit_given", "output_limit_given"],
)
def test_limit_left_out_follows_the_window_of_the_file_next_to_a_given_one(
    path: Path, content: str, output_tokens: int, result_tokens: int
) -> None:
    settings = load_settings(config(path, content))

    assert settings.context_window == 16384
    assert settings.max_output_tokens == output_tokens
    assert settings.max_result_tokens == result_tokens
    assert settings.max_result_chars == int(result_tokens * 2.3)


@pytest.mark.parametrize("key", LIMIT_KEYS)
@pytest.mark.parametrize("case", list(ACCEPTED_LIMITS))
def test_limit_of_at_least_one_token_and_below_the_window_is_accepted(
    path: Path, case: str, key: str
) -> None:
    content, value = ACCEPTED_LIMITS[case]

    settings = load_settings(config(path, content.format(key=key)))

    assert getattr(settings, key) == value


# --- параметры запроса: ошибки (тикет #25) -----------------------------------------------------


@pytest.mark.parametrize("case", list(WRONG_REASONING))
def test_reasoning_other_than_on_or_off_is_an_error_that_names_both(path: Path, case: str) -> None:
    config(path, f"reasoning = {WRONG_REASONING[case]}\n")

    text = error_text()

    assert_names_the_key(text, path, "reasoning")
    # Оба допустимых значения — отдельными словами: `on` внутри `reasoning` не в счёт.
    said = text.replace(str(path), "")
    assert re.search(r"\bon\b", said) is not None, text
    assert re.search(r"\boff\b", said) is not None, text


@pytest.mark.parametrize("key", LIMIT_KEYS)
@pytest.mark.parametrize("case", list(WRONG_LIMITS))
def test_limit_that_is_not_a_count_of_tokens_below_the_window_is_an_error(
    path: Path, case: str, key: str
) -> None:
    config(path, WRONG_LIMITS[case].format(key=key))

    text = error_text()

    assert_names_the_key(text, path, key)


@pytest.mark.parametrize("case", list(WRONG_MEMORY))
def test_memory_questions_that_is_not_a_count_is_an_error(path: Path, case: str) -> None:
    config(path, f"memory_questions = {WRONG_MEMORY[case]}\n")

    text = error_text()

    assert_names_the_key(text, path, "memory_questions")


@pytest.mark.parametrize(
    "content",
    ['reasoning = "auto"\n', "max_output_tokens = 0\n", "memory_questions = -1\n"],
    ids=["reasoning", "max_output_tokens", "memory_questions"],
)
def test_error_in_a_request_key_of_a_file_at_a_given_path_names_that_path(
    other_path: Path, content: str
) -> None:
    text = error_text(config(other_path, content))

    assert_names_the_file(text, other_path)


# --- образец файла настроек: параметры запроса (тикет #25) -------------------------------------


@pytest.mark.parametrize("given", [False, True], ids=["in_the_project", "at_a_given_path"])
def test_file_with_the_text_of_the_sample_gives_the_defaults_except_the_model(
    project: Path, other_path: Path, given: bool
) -> None:
    model = tomllib.loads(SETTINGS_SAMPLE)["model"]
    file = config(other_path if given else project / "config.toml", SETTINGS_SAMPLE)

    settings = load_settings(file) if given else load_settings()

    assert settings == dataclasses.replace(Settings(), model=model)
    assert request_values(settings) == REQUEST_DEFAULTS


@pytest.mark.parametrize("key", REQUEST_KEY_NAMES)
def test_settings_sample_names_the_new_key(key: str) -> None:
    assert key in SETTINGS_SAMPLE


def test_keys_commented_out_in_the_sample_are_read_when_uncommented(path: Path) -> None:
    """Ключ образца, с которого владелец снял `#`, — годная строка файла настроек."""
    keys = "|".join(REQUEST_KEY_NAMES)
    uncommented = re.sub(rf"^#\s*(?=(?:{keys})\s*=)", "", SETTINGS_SAMPLE, flags=re.MULTILINE)
    values = tomllib.loads(uncommented)
    # В образце тикета каждый из четырёх ключей записан строкой «ключ = значение».
    assert set(REQUEST_KEY_NAMES) <= set(values)

    settings = load_settings(config(path, uncommented))

    assert request_values(settings) == {key: values[key] for key in REQUEST_KEY_NAMES}


# --- проверка окна (тикет #25) -----------------------------------------------------------------


@pytest.mark.parametrize(
    "options",
    [{}, {"context_window": 16384}],
    ids=["defaults", "window_16384"],
)
def test_check_window_accepts_the_chat_request_with_room_to_spare(
    tmp_path: Path, options: dict[str, Any]
) -> None:
    system, tools = chat_request(tmp_path)

    assert settings_module.check_window(Settings(**options), system, tools) is None


@pytest.mark.parametrize("from_the_sample", [False, True], ids=["no_file", "sample"])
def test_check_window_accepts_the_settings_read_by_default(
    tmp_path: Path, path: Path, from_the_sample: bool
) -> None:
    system, tools = chat_request(tmp_path)
    if from_the_sample:
        config(path, SETTINGS_SAMPLE)

    assert settings_module.check_window(load_settings(), system, tools) is None


@pytest.mark.parametrize("case", list(NO_ROOM))
def test_check_window_refuses_settings_that_leave_no_room_for_the_chat_request(
    tmp_path: Path, case: str
) -> None:
    system, tools = chat_request(tmp_path)
    settings = Settings(**NO_ROOM[case])
    # Сумма из тикета больше места под запрос.
    needed = len(system) + len(json.dumps(tools, ensure_ascii=False)) + settings.max_result_chars
    assert needed > room_for_the_request(settings)

    text = window_error(settings, system, tools)

    assert_names_the_window(text, settings)


def test_check_window_refuses_the_smallest_window_read_from_the_file(
    tmp_path: Path, path: Path
) -> None:
    system, tools = chat_request(tmp_path)
    # Окно 1024 файл настроек принимает: оно мало для чата, а не для импорта и Отмены.
    settings = load_settings(config(path, "context_window = 1024\n"))

    text = window_error(settings, system, tools)

    assert_names_the_window(text, settings)


@pytest.mark.parametrize("excess", [0, 1], ids=["exactly_the_room", "one_char_over"])
@pytest.mark.parametrize("case", list(BOUNDARY_SETTINGS))
def test_request_of_exactly_the_room_passes_check_window_and_one_char_more_does_not(
    case: str, excess: int
) -> None:
    settings = Settings(**BOUNDARY_SETTINGS[case])
    room = room_for_the_request(settings)
    result = int(settings.max_result_tokens * 2.3)
    assert settings.max_result_chars == result
    schemas = len(json.dumps(BOUNDARY_TOOLS, ensure_ascii=False))
    # Кириллица в схемах считается символами: в записи `\uXXXX` схемы были бы длиннее.
    assert schemas < len(json.dumps(BOUNDARY_TOOLS))
    system = "я" * (room - schemas - result + excess)
    assert len(system) + schemas + result == room + excess

    if excess == 0:
        assert settings_module.check_window(settings, system, BOUNDARY_TOOLS) is None
    else:
        assert_names_the_window(window_error(settings, system, BOUNDARY_TOOLS), settings)


def test_check_window_counts_the_schemas_of_the_tools() -> None:
    """Инструкции и результат tool помещаются, а вместе со схемами — уже нет."""
    settings = Settings()
    room = room_for_the_request(settings)
    system = "я" * (room - settings.max_result_chars)

    assert settings_module.check_window(settings, system[:-2], []) is None
    assert_names_the_window(window_error(settings, system, BOUNDARY_TOOLS), settings)
