"""Приёмочные тесты каталога проекта и файлов репозитория — тикет #24, пункты 1–5, 13, 14 и 26.

Каталог проекта — место файла настроек, Базы и выгрузок. В тестах он подменён переменной
`LOCAL_AGENTS_PROJECT` на временный каталог, домашний каталог — на другой временный: это делает
`tests/conftest.py` для каждого теста. Имя переменной записано текстом тикета, а не взято из
`local_agents.settings`.

Функции тикета вызываются через модуль (`settings.project_dir()`): пока их нет, каждый тест
падает сам, а сбор файла не срывается.

Исключения из подмены названы в тикете прямо. Тесты без переменной сравнивают `project_dir()`
с корнем клона и ничего в нём не читают и не пишут. Тесты раздела «Файлы репозитория» читают
настоящие `config.example.toml` и `.gitignore`, ничего не меняя. Пакет вне клона проверяется
в подпроцессе: копия `local_agents` лежит во временном каталоге, а интерпретатор запущен без
установленных пакетов (`-S`) и без переменных `PYTHON*` (`-I`) — `local_agents.settings`
обходится стандартной библиотекой. Окружение подпроцессов задано явно.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

import local_agents
from local_agents import settings

needs_git = pytest.mark.skipif(shutil.which("git") is None, reason="в системе нет git")

CYRILLIC = re.compile("[а-яё]", re.IGNORECASE)

VARIABLE = "LOCAL_AGENTS_PROJECT"

# Корень клона, из которого идут тесты.
CLONE = Path(__file__).resolve().parents[1]

# Что было в окружении, когда pytest собирал этот файл, — до подмены в `conftest.py`.
HOME_AT_COLLECTION = Path.home()

# Программа подпроцесса: подключает `local_agents` из каталога, названного в аргументе, и печатает
# JSON — каталог проекта или текст `SettingsError` — и файл, из которого взят модуль настроек.
PROBE = """\
import json
import sys

sys.path.insert(0, sys.argv[1])
from local_agents import settings

try:
    found = {"project": str(settings.project_dir())}
except settings.SettingsError as failure:
    found = {"error": str(failure)}
found["module"] = settings.__file__
print(json.dumps(found))
"""

# Где лежит пакет, когда он не в клоне: случай -> (каталог пакета, каталог с `pyproject.toml`).
# Пути — от временного каталога теста; `None` — файла `pyproject.toml` нет нигде.
OUTSIDE_A_CLONE: dict[str, tuple[str, str | None]] = {
    # Установлен обычным образом: каталога `src` нет, `pyproject.toml` нет.
    "installed": ("venv/site-packages/local_agents", None),
    # Лежит в `src`, но двумя уровнями выше пакета нет `pyproject.toml`.
    "src_without_pyproject": ("checkout/src/local_agents", None),
    # `pyproject.toml` есть, но не двумя уровнями выше пакета: это чужой проект, в нём нет
    # `src/local_agents` запущенного кода.
    "pyproject_of_another_project_above": ("another/vendor/lib/local_agents", "another"),
}

PYPROJECT = '[project]\nname = "local-agents"\nversion = "0.1.0"\n'

# Пути, которые git в клоне не должен отслеживать: настройки, Контакт в Базе и выгрузка.
IGNORED = ["config.toml", "data/base/Иванов Иван.md", "data/import/phone.vcf"]

# Каталоги проекта, которые получили тесты проверки `conftest.py`.
GIVEN_PROJECTS: list[Path] = []


# --- помощники ---------------------------------------------------------------------------------


def copy_of_the_package(target: Path) -> Path:
    """Копия пакета `local_agents` в каталоге `target`; возвращает каталог, откуда её подключать."""
    source = Path(local_agents.__file__).resolve().parent
    shutil.copytree(source, target, ignore=shutil.ignore_patterns("__pycache__"))
    return target.parent


def probe(
    package_parent: Path, *, cwd: Path, home: Path, variable: str | None = None
) -> dict[str, str]:
    """Ответ `project_dir()` копии пакета в подпроцессе с заданными окружением и каталогом.

    `variable` — значение `LOCAL_AGENTS_PROJECT`; `None` — переменной в окружении нет.
    """
    environment = {
        "HOME": str(home),
        "USERPROFILE": str(home),
        "PATH": os.environ.get("PATH", os.defpath),
    }
    if variable is not None:
        environment[VARIABLE] = variable
    done = subprocess.run(
        [sys.executable, "-I", "-S", "-B", "-c", PROBE, str(package_parent)],
        env=environment,
        cwd=cwd,
        capture_output=True,
        check=False,
    )
    # Исключение, которое не `SettingsError`, кончает подпроцесс трассировкой: она — в stderr.
    assert done.returncode == 0, done.stderr.decode("utf-8", errors="replace")
    found = json.loads(done.stdout)
    # Отвечала копия, а не пакет из клона.
    assert Path(found["module"]).resolve().parent == (package_parent / "local_agents").resolve()
    return found


def elsewhere(tmp_path: Path, name: str) -> Path:
    """Каталог-приманка со своими `pyproject.toml` и `config.toml`; каталогом проекта не назван."""
    directory = tmp_path / name
    directory.mkdir()
    (directory / "pyproject.toml").write_bytes(PYPROJECT.encode("utf-8"))
    (directory / "config.toml").write_bytes(b'model = "from-the-current-directory"\n')
    return directory


def check_ignore(path: str, home: Path, git_settings: Path, *options: str) -> bool:
    """Признаёт ли `git check-ignore` в клоне путь игнорируемым; сбой git роняет тест."""
    environment = {
        "HOME": str(home),
        "PATH": os.environ.get("PATH", os.defpath),
        "GIT_CONFIG_GLOBAL": str(git_settings),
        "GIT_CONFIG_NOSYSTEM": "1",
    }
    done = subprocess.run(
        ["git", "-C", str(CLONE), "check-ignore", "--quiet", *options, "--", path],
        env=environment,
        capture_output=True,
        check=False,
    )
    # 0 — путь игнорируется, 1 — нет; другой код — git не смог ответить.
    assert done.returncode in (0, 1), done.stderr.decode("utf-8", errors="replace")
    return done.returncode == 0


# --- фикстуры ----------------------------------------------------------------------------------


@pytest.fixture(autouse=True)
def current_directory(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Текущий каталог — временный и не каталог проекта."""
    monkeypatch.chdir(tmp_path)
    return tmp_path


@pytest.fixture
def git_settings(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """Пустой файл глобальных настроек git: правил игнорирования разработчика git не видит."""
    file = tmp_path_factory.mktemp("git-settings") / "gitconfig"
    file.write_bytes(b"")
    return file


# --- каталог проекта: переменная окружения -----------------------------------------------------


def test_variable_is_named_local_agents_project() -> None:
    assert settings.PROJECT_VARIABLE == "LOCAL_AGENTS_PROJECT"


def test_variable_names_the_project_directory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    directory = tmp_path / "second-base"
    directory.mkdir()
    monkeypatch.setenv(VARIABLE, str(directory))

    found = settings.project_dir()

    assert isinstance(found, Path)
    assert found.is_absolute()
    assert found == directory
    assert settings.settings_path() == directory / "config.toml"
    assert settings.imports_dir() == directory / "data" / "import"


@pytest.mark.parametrize(
    ("written", "parts"),
    [("~/second-base", ("second-base",)), ("~/a/b", ("a", "b")), ("~", ())],
    ids=["tilde_directory", "tilde_nested", "tilde_alone"],
)
def test_tilde_in_the_variable_is_expanded_to_home(
    home: Path, monkeypatch: pytest.MonkeyPatch, written: str, parts: tuple[str, ...]
) -> None:
    monkeypatch.setenv(VARIABLE, written)

    found = settings.project_dir()

    assert found == home.joinpath(*parts)
    assert found.is_absolute()
    assert "~" not in str(found)
    assert settings.settings_path() == home.joinpath(*parts, "config.toml")
    assert settings.imports_dir() == home.joinpath(*parts, "data", "import")


@pytest.mark.parametrize("written", ["second-base", "nested/second-base"])
def test_relative_value_of_the_variable_is_counted_from_the_current_directory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, written: str
) -> None:
    current = tmp_path / "current"
    current.mkdir()
    monkeypatch.chdir(current)
    monkeypatch.setenv(VARIABLE, written)

    found = settings.project_dir()

    assert found.is_absolute()
    assert found == current / written
    assert settings.settings_path() == current / written / "config.toml"
    assert settings.imports_dir() == current / written / "data" / "import"


@pytest.mark.parametrize("written", ["{tmp}/missing", "~/missing", "missing"])
def test_directory_that_does_not_exist_is_not_an_error(
    tmp_path: Path, home: Path, monkeypatch: pytest.MonkeyPatch, written: str
) -> None:
    monkeypatch.setenv(VARIABLE, written.replace("{tmp}", str(tmp_path)))
    directory = (home if written.startswith("~") else tmp_path) / "missing"
    assert not directory.exists()

    assert settings.project_dir() == directory
    assert settings.settings_path() == directory / "config.toml"
    assert settings.imports_dir() == directory / "data" / "import"
    # Настройки в таком каталоге — как в каталоге без файла настроек: по умолчанию.
    assert settings.load_settings().base == directory / "data" / "base"


# --- каталог проекта: без переменной -----------------------------------------------------------


@pytest.mark.parametrize("value", [None, ""], ids=["not_set", "empty"])
def test_without_the_variable_the_project_is_the_clone_the_tests_run_from(
    monkeypatch: pytest.MonkeyPatch, value: str | None
) -> None:
    """Тест только сравнивает пути: в клоне он ничего не читает и не пишет."""
    if value is None:
        monkeypatch.delenv(VARIABLE)
    else:
        monkeypatch.setenv(VARIABLE, value)
    # Тесты исполняют код этого клона: пакет лежит в его `src/local_agents`.
    assert Path(local_agents.__file__).resolve().parent == CLONE / "src" / "local_agents"

    found = settings.project_dir()

    assert found.is_absolute()
    assert found.resolve() == CLONE
    assert settings.settings_path().resolve() == CLONE / "config.toml"
    assert settings.imports_dir().resolve() == CLONE / "data" / "import"


@pytest.mark.parametrize("value", [None, ""], ids=["not_set", "empty"])
def test_package_copied_into_a_clone_finds_that_clone(
    tmp_path: Path, home: Path, value: str | None
) -> None:
    """Каталог проекта — тот, где лежат `pyproject.toml` и `src/local_agents` запущенного кода."""
    checkout = tmp_path / "checkout"
    parent = copy_of_the_package(checkout / "src" / "local_agents")
    (checkout / "pyproject.toml").write_bytes(PYPROJECT.encode("utf-8"))

    found = probe(parent, cwd=tmp_path, home=home, variable=value)

    assert "error" not in found, found
    assert Path(found["project"]).is_absolute()
    assert Path(found["project"]).resolve() == checkout.resolve()


@pytest.mark.parametrize("value", [None, ""], ids=["not_set", "empty"])
@pytest.mark.parametrize("case", list(OUTSIDE_A_CLONE))
def test_package_outside_a_clone_asks_for_the_variable(
    tmp_path: Path, home: Path, case: str, value: str | None
) -> None:
    package, pyproject = OUTSIDE_A_CLONE[case]
    parent = copy_of_the_package(tmp_path / package)
    if pyproject is not None:
        (tmp_path / pyproject / "pyproject.toml").write_bytes(PYPROJECT.encode("utf-8"))
    # Двумя уровнями выше пакета файла `pyproject.toml` нет.
    assert not (parent.parent / "pyproject.toml").exists()
    # Кириллица ищется в самом сообщении: в путях временного каталога её нет.
    assert CYRILLIC.search(str(tmp_path)) is None

    found = probe(parent, cwd=tmp_path, home=home, variable=value)

    assert "project" not in found, found
    assert VARIABLE in found["error"]
    assert CYRILLIC.search(found["error"]) is not None, found["error"]


def test_package_outside_a_clone_works_with_the_variable(tmp_path: Path, home: Path) -> None:
    parent = copy_of_the_package(tmp_path / "venv" / "site-packages" / "local_agents")
    directory = tmp_path / "second-base"

    found = probe(parent, cwd=tmp_path, home=home, variable=str(directory))

    assert "error" not in found, found
    assert Path(found["project"]) == directory


# --- каталог проекта: текущий каталог ----------------------------------------------------------


def test_with_the_variable_the_current_directory_does_not_matter(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    directory = tmp_path / "second-base"
    monkeypatch.setenv(VARIABLE, str(directory))
    answers = []

    for name in ("first", "second"):
        monkeypatch.chdir(elsewhere(tmp_path, name))
        answers.append((settings.project_dir(), settings.settings_path(), settings.imports_dir()))

    assert answers[0] == answers[1]
    assert answers[0] == (directory, directory / "config.toml", directory / "data" / "import")


def test_without_the_variable_the_current_directory_does_not_matter(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Тест только сравнивает пути: в клоне он ничего не читает и не пишет."""
    monkeypatch.delenv(VARIABLE)
    answers = []

    for name in ("first", "second"):
        monkeypatch.chdir(elsewhere(tmp_path, name))
        answers.append((settings.project_dir(), settings.settings_path(), settings.imports_dir()))

    assert answers[0] == answers[1]
    assert answers[0][0].resolve() == CLONE


def test_package_copied_into_a_clone_answers_the_same_from_any_directory(
    tmp_path: Path, home: Path
) -> None:
    checkout = tmp_path / "checkout"
    parent = copy_of_the_package(checkout / "src" / "local_agents")
    (checkout / "pyproject.toml").write_bytes(PYPROJECT.encode("utf-8"))

    answers = [
        probe(parent, cwd=current, home=home)
        for current in (elsewhere(tmp_path, "first"), elsewhere(tmp_path, "second"), checkout)
    ]

    assert all("error" not in found for found in answers), answers
    assert {Path(found["project"]).resolve() for found in answers} == {checkout.resolve()}


# --- файлы репозитория -------------------------------------------------------------------------


def test_config_example_toml_is_the_settings_sample_byte_for_byte() -> None:
    assert (CLONE / "config.example.toml").read_bytes() == settings.SETTINGS_SAMPLE.encode("utf-8")


def test_gitignore_has_the_two_lines_of_the_ticket() -> None:
    lines = (CLONE / ".gitignore").read_bytes().decode("utf-8").splitlines()

    assert "/config.toml" in lines
    assert "/data/" in lines


@needs_git
@pytest.mark.parametrize("path", IGNORED, ids=["settings", "contact_in_the_base", "export"])
def test_git_ignores_the_settings_the_base_and_the_exports(
    home: Path, git_settings: Path, path: str
) -> None:
    assert check_ignore(path, home, git_settings) is True


@needs_git
def test_git_does_not_ignore_config_example_toml(home: Path, git_settings: Path) -> None:
    assert check_ignore("config.example.toml", home, git_settings) is False
    # И по одним правилам, без оглядки на то, что файл уже отслеживается.
    assert check_ignore("config.example.toml", home, git_settings, "--no-index") is False


# --- изоляция тестов ---------------------------------------------------------------------------


@pytest.mark.parametrize("turn", ["first", "second"])
def test_test_that_substitutes_nothing_works_in_temporary_directories(
    tmp_path_factory: pytest.TempPathFactory, turn: str
) -> None:
    """Тест сам ничего не подменяет: каталоги ему дал `conftest.py`, каждому тесту — свои."""
    temporary = tmp_path_factory.getbasetemp()
    directory = Path(os.environ[VARIABLE])
    home = Path(os.environ["HOME"])

    for given in (directory, home):
        assert given.is_absolute()
        assert temporary in given.parents
        assert given.is_dir()
        assert list(given.iterdir()) == []
    assert directory != home
    assert directory != CLONE
    assert Path.home() == home
    assert home != HOME_AT_COLLECTION
    GIVEN_PROJECTS.append(directory)
    assert len(set(GIVEN_PROJECTS)) == len(GIVEN_PROJECTS)


def test_test_that_substitutes_nothing_does_not_reach_the_real_settings_and_base() -> None:
    directory = Path(os.environ[VARIABLE])

    assert settings.project_dir() == directory
    assert settings.settings_path() == directory / "config.toml"
    assert settings.imports_dir() == directory / "data" / "import"
    assert settings.Settings().base == directory / "data" / "base"
    assert settings.load_settings() == settings.Settings()
    # Настоящие места — в клоне, и это не они.
    assert settings.settings_path() != CLONE / "config.toml"
    assert settings.imports_dir() != CLONE / "data" / "import"
    assert settings.Settings().base != CLONE / "data" / "base"
