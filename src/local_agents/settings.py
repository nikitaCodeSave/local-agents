"""Настройки владельца: файл `~/.config/local-agents/config.toml`.

Адрес endpoint, имя модели, размер её окна, каталог Базы и ключ API. Из размера окна выводятся
потолки ответа модели и выдачи tools. Тексты ошибок адресованы владельцу.
"""

from __future__ import annotations

import tomllib
from dataclasses import dataclass, field, fields
from pathlib import Path
from typing import Any

_MIN_CONTEXT_WINDOW = 1024
# Доля окна, которую может занять один ответ модели и один результат tool (issue #4).
_WINDOW_SHARE = 8
# Грубая оценка: точного счётчика токенов у OpenAI-совместимого API нет.
CHARS_PER_TOKEN = 3

SAMPLE = """\
endpoint = "http://127.0.0.1:8000/v1"
model = "имя-модели-на-вашем-сервере"
context_window = 32768
base = "~/contacts"
"""


class SettingsError(Exception):
    """Файл настроек не читается или в нём ошибка; текст адресован владельцу."""


@dataclass(frozen=True)
class Settings:
    endpoint: str = "http://127.0.0.1:8000/v1"
    model: str = ""
    context_window: int = 32768
    # Домашний каталог берётся в момент создания настроек, а не при загрузке модуля.
    base: Path = field(default_factory=lambda: Path.home() / "contacts")
    api_key: str = ""

    @property
    def max_output_tokens(self) -> int:
        """Потолок одного ответа модели, в токенах."""
        return self.context_window // _WINDOW_SHARE

    @property
    def max_result_chars(self) -> int:
        """Потолок одного результата tool, в символах."""
        return self.context_window // _WINDOW_SHARE * CHARS_PER_TOKEN


def settings_path() -> Path:
    """Где лежит файл настроек."""
    return Path.home() / ".config" / "local-agents" / "config.toml"


def load_settings(path: Path | None = None) -> Settings:
    """Настройки из файла; чего в файле нет — по умолчанию. Файла нет — все по умолчанию."""
    path = path or settings_path()
    try:
        text = path.read_bytes().decode("utf-8")
    except FileNotFoundError:
        return Settings()
    except (OSError, UnicodeDecodeError) as error:
        raise SettingsError(f"Файл настроек {path} не читается: {error}.") from None
    try:
        values = tomllib.loads(text)
    except tomllib.TOMLDecodeError as error:
        raise SettingsError(
            f"Файл настроек {path} записан с ошибкой: {error}. Образец файла:\n{SAMPLE}"
        ) from None

    known = {entry.name: entry for entry in fields(Settings)}
    for key, value in values.items():
        if key not in known:
            raise SettingsError(
                f"В файле настроек {path} неизвестный ключ «{key}». "
                f"Известные ключи: {', '.join(known)}."
            )
        _check_type(path, key, value)
    if "base" in values:
        try:
            values["base"] = Path(values["base"]).expanduser()
        except RuntimeError:
            raise SettingsError(
                f"В файле настроек {path} каталог Базы «{values['base']}» указывает "
                "на домашний каталог пользователя, которого нет."
            ) from None
    return Settings(**values)


def _check_type(path: Path, key: str, value: Any) -> None:
    if key == "context_window":
        # bool в Python — тоже int, но `context_window = true` — это ошибка.
        if not isinstance(value, int) or isinstance(value, bool):
            raise SettingsError(
                f"В файле настроек {path} значение «{key}» должно быть целым числом "
                "— размером окна модели в токенах, например 32768."
            )
        if value < _MIN_CONTEXT_WINDOW:
            raise SettingsError(
                f"В файле настроек {path} значение «{key}» слишком мало: {value}. "
                f"Окно модели должно быть не меньше {_MIN_CONTEXT_WINDOW} токенов."
            )
    elif not isinstance(value, str):
        raise SettingsError(
            f'В файле настроек {path} значение «{key}» должно быть строкой в кавычках: {key} = "…".'
        )
