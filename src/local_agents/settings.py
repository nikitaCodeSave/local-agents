"""Настройки владельца: файл `config.toml` в Каталоге проекта.

Адрес endpoint, имя модели, каталог Базы, ключ API и параметры запроса: рассуждает ли модель,
размер её окна, потолки ответа и результата tool, число прошлых вопросов в Переписке. Потолки,
которые не заданы, выводятся из размера окна. Файл настроек, База и Выгрузки лежат в Каталоге
проекта и в его git не попадают (ADR 0002). Тексты ошибок адресованы владельцу.
"""

from __future__ import annotations

import json
import os
import tomllib
from dataclasses import dataclass, field, fields, replace
from pathlib import Path
from typing import Any

# Переменная окружения с Каталогом проекта: тесты и проверки работают в стороне от настоящих
# настроек и Базы, а владелец может держать вторую Базу.
PROJECT_VARIABLE = "LOCAL_AGENTS_PROJECT"
# Места в Каталоге проекта.
_SETTINGS_FILE = "config.toml"
_SAMPLE_FILE = "config.example.toml"
_DEFAULT_BASE = "data/base"
_IMPORTS = "data/import"

DEFAULT_ENDPOINT = "http://127.0.0.1:8000/v1"
DEFAULT_CONTEXT_WINDOW = 32768
_MIN_CONTEXT_WINDOW = 1024
# На столько частей делится окно: одна часть — потолок ответа модели и потолок результата tool,
# когда владелец их не задал (issue #4).
_WINDOW_PARTS = 8
# Потолок не задан: при создании настроек на его место встаёт часть окна.
_FROM_WINDOW = 0
_DEFAULT_LIMIT = DEFAULT_CONTEXT_WINDOW // _WINDOW_PARTS
# Рассуждения модели перед ответом; что из двух лучше, замерено в issue #25.
REASONING_ON = "on"
REASONING_OFF = "off"
# Сколько символов приходится на токен. Точного счётчика у OpenAI-совместимого API нет; число
# замерено на модели владельца (issue #15) по самому плотному тексту — результатам tools:
# файлы Базы дают 2,3–2,4, системные инструкции — 2,9, схемы tools — 3,5.
CHARS_PER_TOKEN = 2.3

SETTINGS_SAMPLE = f"""\
endpoint = "{DEFAULT_ENDPOINT}"
model = "имя-модели-на-вашем-сервере"
base = "{_DEFAULT_BASE}"

# Рассуждения модели перед ответом: "{REASONING_ON}" — немного точнее, "{REASONING_OFF}" — быстрее.
reasoning = "{REASONING_ON}"

# Память чата, в токенах. Запрос и ответ вместе занимают не больше context_window.
context_window = {DEFAULT_CONTEXT_WINDOW}
# max_output_tokens = {_DEFAULT_LIMIT}   # потолок одного ответа вместе с рассуждениями; \
без ключа — окно / 8
# max_result_tokens = {_DEFAULT_LIMIT}   # потолок одного результата tool; без ключа — окно / 8
# memory_questions = 10      # сколько прошлых вопросов помнить; без ключа — сколько помещается
"""


def limit_from_window(context_window: int) -> int:
    """Потолок ответа модели или результата tool, когда он не задан: часть окна, в токенах."""
    return context_window // _WINDOW_PARTS


def token_chars(tokens: int) -> int:
    """Сколько символов текста помещается в столько токенов."""
    return int(tokens * CHARS_PER_TOKEN)


def request_chars(context_window: int, max_output_tokens: int) -> int:
    """Место под запрос: сколько символов помещается в окно, если оставить место на ответ."""
    return token_chars(context_window - max_output_tokens)


# Потолки, которые без ключа выводятся из окна.
_LIMITS = ("max_output_tokens", "max_result_tokens")


class SettingsError(Exception):
    """Файл настроек не читается или в нём ошибка; текст адресован владельцу."""


@dataclass(frozen=True)
class Settings:
    endpoint: str = DEFAULT_ENDPOINT
    model: str = ""
    context_window: int = DEFAULT_CONTEXT_WINDOW
    # Каталог проекта берётся в момент создания настроек, а не при загрузке модуля.
    base: Path = field(default_factory=lambda: project_dir() / _DEFAULT_BASE)
    api_key: str = ""
    reasoning: str = REASONING_ON
    # Потолки одного ответа модели (вместе с рассуждениями) и одного результата tool, в токенах.
    max_output_tokens: int = _FROM_WINDOW
    max_result_tokens: int = _FROM_WINDOW
    # Сколько прошлых вопросов помнит чат; `None` — сколько помещается в окно.
    memory_questions: int | None = None

    def __post_init__(self) -> None:
        # Незаданный потолок выводится из окна один раз, при создании: дальше это обычное поле,
        # и `replace(..., context_window=...)` его не пересчитывает.
        for limit in _LIMITS:
            if getattr(self, limit) == _FROM_WINDOW:
                object.__setattr__(self, limit, limit_from_window(self.context_window))

    @property
    def max_result_chars(self) -> int:
        """Потолок одного результата tool, в символах."""
        return token_chars(self.max_result_tokens)

    def with_base(self, base: str) -> Settings:
        """Те же настройки с другим каталогом Базы; `~` раскрывается.

        Относительный путь остаётся относительным к текущему каталогу — так владелец называет
        Базу в командной строке.
        """
        return replace(self, base=_base(base, Path()))


def check_window(settings: Settings, system: str, tools: list[dict[str, Any]]) -> None:
    """Отказывает настройкам, с которыми агент не сможет прочитать ни одного файла.

    В запрос должны поместиться системные инструкции, схемы tools и один результат tool
    наибольшего размера; место под запрос — окно без потолка ответа.
    """
    always = len(system) + len(json.dumps(tools, ensure_ascii=False))
    if always + settings.max_result_chars <= request_chars(
        settings.context_window, settings.max_output_tokens
    ):
        return
    # Потолок, равный части окна, владелец не задавал: он вырастет вместе с окном.
    given = {
        limit: getattr(settings, limit)
        for limit in _LIMITS
        if getattr(settings, limit) != limit_from_window(settings.context_window)
    }

    def fits(window: int) -> bool:
        output = given.get("max_output_tokens", limit_from_window(window))
        result = given.get("max_result_tokens", limit_from_window(window))
        return always + token_chars(result) <= request_chars(window, output)

    # Наименьшее окно, начиная с которого запрос помещается. Выведенные потолки растут
    # ступенями, поэтому подходить должны и окна до следующей ступени: дальше запас только
    # увеличивается.
    enough = settings.context_window + 1
    while not all(fits(enough + ahead) for ahead in range(_WINDOW_PARTS + 1)):
        enough += 1
    named = " и ".join(f"{limit} = {value}" for limit, value in given.items())
    raise SettingsError(
        f"Окно модели мало для чата: при context_window = {settings.context_window} в запрос "
        "не помещаются инструкции, схемы tools и один результат tool. Нужно окно не меньше "
        f"{enough} токенов{f' при {named}' if named else ''}. Увеличьте context_window, если "
        f"окно модели на сервере больше{f', или уменьшите {" и ".join(given)}' if given else ''}."
    )


def _base(text: str, start: Path) -> Path:
    """Каталог Базы, названный владельцем; относительный путь отсчитывается от `start`."""
    if not text.strip():
        # Пустой путь означал бы текущий каталог — и чужие файлы в Истории Базы.
        raise SettingsError(
            f"Каталог Базы не задан: путь пуст. Укажите каталог, например {_DEFAULT_BASE}."
        )
    base = start / _expanded(text.strip(), "Каталог Базы")
    whole = base.resolve()
    if any(inner.resolve().is_relative_to(whole) for inner in (settings_path(), imports_dir())):
        # История Базы записывает всё, что лежит в её каталоге: туда попали бы настройки,
        # Выгрузки и код, а в самом Каталоге проекта коммиты ушли бы в его git.
        raise SettingsError(
            f"Каталог Базы «{text}» — это {whole}: в нём лежат файл настроек или Выгрузки, "
            "и они попали бы в Историю Базы. Укажите отдельный каталог, "
            f"например {_DEFAULT_BASE}."
        )
    return base


def _expanded(text: str, named_by: str) -> Path:
    """Путь с раскрытым `~`; `named_by` — чем владелец его задал, для текста ошибки."""
    try:
        return Path(text).expanduser()
    except RuntimeError:
        raise SettingsError(
            f"{named_by} «{text}» указывает на домашний каталог пользователя, которого нет. "
            "Укажите другой каталог."
        ) from None


def project_dir() -> Path:
    """Каталог проекта: в нём лежат файл настроек, База и Выгрузки."""
    named = os.environ.get(PROJECT_VARIABLE, "")
    if named:
        return _expanded(named, f"Переменная окружения {PROJECT_VARIABLE}").absolute()
    # Код запущен из клона: пакет лежит в `src/` рядом с `pyproject.toml`. От текущего каталога
    # ответ не зависит — чат и MCP-сервер, запущенные из разных мест, работают с одной Базой.
    package = Path(__file__).resolve().parent
    clone = package.parent.parent
    if package.parent.name == "src" and (clone / "pyproject.toml").is_file():
        return clone
    raise SettingsError(
        "Каталог проекта не найден: программа запущена не из клона local-agents. "
        f"Укажите каталог с файлом настроек и Базой в переменной окружения {PROJECT_VARIABLE}."
    )


def settings_path() -> Path:
    """Где лежит файл настроек."""
    return project_dir() / _SETTINGS_FILE


def imports_dir() -> Path:
    """Каталог Выгрузок, из которого `contacts import` берёт файлы, когда они не названы."""
    return project_dir() / _IMPORTS


def sample_hint() -> str:
    """Где взять образец файла настроек — концовка сообщения о настройке, которой нет."""
    return f"Образец файла — {_SAMPLE_FILE} в Каталоге проекта:\n{SETTINGS_SAMPLE}"


def load_settings(path: Path | None = None) -> Settings:
    """Настройки из файла; чего в файле нет — по умолчанию. Файла нет — все по умолчанию."""
    path = path or settings_path()
    try:
        text = path.read_bytes().decode("utf-8")
    except FileNotFoundError:
        return Settings()
    except (OSError, UnicodeDecodeError) as error:
        raise SettingsError(
            f"Файл настроек {path} не читается: {error}. Проверьте права доступа и кодировку UTF-8."
        ) from None
    try:
        values = tomllib.loads(text)
    except tomllib.TOMLDecodeError as error:
        raise SettingsError(
            f"Файл настроек {path} записан с ошибкой: {error}. Исправьте его по образцу:\n"
            f"{SETTINGS_SAMPLE}"
        ) from None

    known = {entry.name: entry for entry in fields(Settings)}
    for key, value in values.items():
        if key not in known:
            raise SettingsError(
                f"В файле настроек {path} неизвестный ключ «{key}». "
                f"Исправьте или уберите его. Известные ключи: {', '.join(known)}."
            )
        _check_value(path, key, value)
    window = values.get("context_window", DEFAULT_CONTEXT_WINDOW)
    for key in _LIMITS:
        if key in values and values[key] >= window:
            raise SettingsError(
                f"В файле настроек {path} значение «{key}» — {values[key]} — не меньше окна "
                f"модели ({window} токенов, ключ context_window). Потолок должен быть меньше "
                "окна: запрос и ответ занимают его вместе."
            )
    base = values.pop("base", None)
    settings = Settings(**values)
    if base is None:
        return settings
    try:
        # Относительный путь из файла отсчитывается от Каталога проекта, а не от текущего.
        return replace(settings, base=_base(base, project_dir()))
    except SettingsError as failure:
        raise SettingsError(f"В файле настроек {path}, ключ «base»: {failure}") from None


# Ключи с целыми числами: наименьшее значение и что это за число.
_INTEGER_KEYS = {
    "context_window": (_MIN_CONTEXT_WINDOW, "размером окна модели в токенах, например 32768"),
    "max_output_tokens": (1, "потолком одного ответа модели в токенах, например 4096"),
    "max_result_tokens": (1, "потолком одного результата tool в токенах, например 4096"),
    "memory_questions": (0, "числом прошлых вопросов, которые помнит чат, например 10"),
}


def _check_value(path: Path, key: str, value: Any) -> None:
    if key in _INTEGER_KEYS:
        minimum, meaning = _INTEGER_KEYS[key]
        # bool в Python — тоже int, но `context_window = true` — это ошибка.
        if not isinstance(value, int) or isinstance(value, bool):
            raise SettingsError(
                f"В файле настроек {path} значение «{key}» должно быть целым числом — {meaning}."
            )
        if value < minimum:
            raise SettingsError(
                f"В файле настроек {path} значение «{key}» слишком мало: {value}. "
                f"Наименьшее допустимое — {minimum}."
            )
    elif key == "reasoning":
        if value not in (REASONING_ON, REASONING_OFF):
            raise SettingsError(
                f"В файле настроек {path} значение «{key}» должно быть "
                f'"{REASONING_ON}" (модель рассуждает перед ответом) или "{REASONING_OFF}" '
                "(отвечает сразу)."
            )
    elif not isinstance(value, str):
        raise SettingsError(
            f'В файле настроек {path} значение «{key}» должно быть строкой в кавычках: {key} = "…".'
        )
    elif key == "endpoint" and not value.strip():
        raise SettingsError(
            f"В файле настроек {path} значение «{key}» пусто. Укажите адрес сервера модели, "
            f"например {DEFAULT_ENDPOINT}, или уберите ключ."
        )
