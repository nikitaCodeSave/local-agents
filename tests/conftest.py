"""Изоляция тестов от настоящих настроек и настоящей Базы — тикет #24, пункт 26.

Файл настроек, База и выгрузки лежат в каталоге проекта, то есть в самом клоне. Поэтому для
каждого теста каталог проекта подменён переменной `LOCAL_AGENTS_PROJECT` на пустой временный
каталог, а домашний каталог — на другой временный: тест, который забыл подменить их сам, не
дотянется до настоящих `config.toml` и `data/`. Каталоги берутся у `tmp_path_factory`, а не
внутри `tmp_path`: в `tmp_path` тест хозяйничает сам.

Сторож `clone_is_left_alone` проверяет то же после всего прогона: в корне клона не появились
`config.toml` и `data/`, а `config.toml`, который там был, не изменён.
"""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path

import pytest

# Имя переменной записано текстом тикета, а не взято из `local_agents.settings`.
PROJECT_VARIABLE = "LOCAL_AGENTS_PROJECT"

# Корень клона, из которого идут тесты.
CLONE = Path(__file__).resolve().parents[1]


@pytest.fixture(autouse=True)
def project(tmp_path_factory: pytest.TempPathFactory, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Каталог проекта теста: пустой временный каталог, названный в `LOCAL_AGENTS_PROJECT`."""
    directory = tmp_path_factory.mktemp("project")
    monkeypatch.setenv(PROJECT_VARIABLE, str(directory))
    return directory


@pytest.fixture(autouse=True)
def home(tmp_path_factory: pytest.TempPathFactory, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Домашний каталог теста: пустой временный каталог, не тот, что каталог проекта."""
    directory = tmp_path_factory.mktemp("home")
    monkeypatch.setenv("HOME", str(directory))
    monkeypatch.setenv("USERPROFILE", str(directory))
    assert Path.home() == directory
    return directory


def own_places() -> dict[str, tuple[int, int] | bool]:
    """Что лежит в клоне на местах настоящих настроек и настоящей Базы.

    Файлы не читаются: у `config.toml` берутся размер и время изменения, у `data/` — только то,
    есть ли каталог. Содержимое `data/` не просматривается: там личные данные владельца, и они
    вправе меняться, пока идут тесты, — с Базой может работать сам владелец.
    """
    found: dict[str, tuple[int, int] | bool] = {}
    try:
        status = (CLONE / "config.toml").lstat()
    except FileNotFoundError:
        found["config.toml"] = False
    else:
        found["config.toml"] = (status.st_size, status.st_mtime_ns)
    try:
        (CLONE / "data").lstat()
    except FileNotFoundError:
        found["data"] = False
    else:
        found["data"] = True
    return found


@pytest.fixture(scope="session", autouse=True)
def clone_is_left_alone() -> Iterator[None]:
    """После прогона в корне клона нет новых `config.toml` и `data/`, прежний файл не изменён."""
    before = own_places()
    yield
    after = own_places()
    assert after == before, (
        f"Тесты тронули настоящие настройки или Базу в {CLONE}: было {before}, стало {after}. "
        "Тест должен работать в каталоге из LOCAL_AGENTS_PROJECT."
    )
