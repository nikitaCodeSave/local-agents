"""Настройки владельца: файл `~/.config/local-agents/config.toml`.

Адрес endpoint, имя модели, размер её окна, каталог Базы и ключ API. Из размера окна выводятся
потолки ответа модели и выдачи tools. Тексты ошибок адресованы владельцу.
"""

from __future__ import annotations

import tomllib
from dataclasses import dataclass, field, fields, replace
from pathlib import Path
from typing import Any

DEFAULT_ENDPOINT = "http://127.0.0.1:8000/v1"
DEFAULT_CONTEXT_WINDOW = 32768
_MIN_CONTEXT_WINDOW = 1024
# На столько частей делится окно: одна часть — потолок ответа модели и результата tool (issue #4).
_WINDOW_PARTS = 8
# Сколько символов приходится на токен. Точного счётчика у OpenAI-совместимого API нет; число
# замерено на модели владельца (issue #15) по самому плотному тексту — результатам tools:
# файлы Базы дают 2,3–2,4, системные инструкции — 2,9, схемы tools — 3,5.
CHARS_PER_TOKEN = 2.3

SETTINGS_SAMPLE = f"""\
endpoint = "{DEFAULT_ENDPOINT}"
model = "имя-модели-на-вашем-сервере"
context_window = {DEFAULT_CONTEXT_WINDOW}
base = "~/contacts"
"""


def output_tokens(context_window: int) -> int:
    """Часть окна, оставленная на один ответ модели, в токенах."""
    return context_window // _WINDOW_PARTS


def token_chars(tokens: int) -> int:
    """Сколько символов текста помещается в столько токенов."""
    return int(tokens * CHARS_PER_TOKEN)


class SettingsError(Exception):
    """Файл настроек не читается или в нём ошибка; текст адресован владельцу."""


@dataclass(frozen=True)
class Settings:
    endpoint: str = DEFAULT_ENDPOINT
    model: str = ""
    context_window: int = DEFAULT_CONTEXT_WINDOW
    # Домашний каталог берётся в момент создания настроек, а не при загрузке модуля.
    base: Path = field(default_factory=lambda: Path.home() / "contacts")
    api_key: str = ""

    @property
    def max_output_tokens(self) -> int:
        """Потолок одного ответа модели, в токенах."""
        return output_tokens(self.context_window)

    @property
    def max_result_chars(self) -> int:
        """Потолок одного результата tool, в символах."""
        return token_chars(output_tokens(self.context_window))

    def with_base(self, base: str) -> Settings:
        """Те же настройки с другим каталогом Базы; `~` раскрывается."""
        if not base.strip():
            # Пустой путь означал бы текущий каталог — и чужие файлы в Истории Базы.
            raise SettingsError(
                "Каталог Базы не задан: путь пуст. Укажите каталог, например ~/contacts."
            )
        try:
            return replace(self, base=Path(base.strip()).expanduser())
        except RuntimeError:
            raise SettingsError(
                f"Каталог Базы «{base}» указывает на домашний каталог пользователя, "
                "которого нет. Укажите другой каталог."
            ) from None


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
    base = values.pop("base", None)
    settings = Settings(**values)
    if base is None:
        return settings
    try:
        return settings.with_base(base)
    except SettingsError as failure:
        raise SettingsError(f"В файле настроек {path}, ключ «base»: {failure}") from None


def _check_value(path: Path, key: str, value: Any) -> None:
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
    elif key == "endpoint" and not value.strip():
        raise SettingsError(
            f"В файле настроек {path} значение «{key}» пусто. Укажите адрес сервера модели, "
            f"например {DEFAULT_ENDPOINT}, или уберите ключ."
        )
