"""Приёмочные тесты импорта vCard в Базу (`local_agents.importer`) — тикет #12.

Импорт проверяется так, как им пользуется команда `contacts import`: `import_vcards` получает
файлы `.vcf` и каталог Базы, а результат читается из отчёта и из файлов Базы. Первая часть идёт на
синтетических выгрузках `sample_exports()`, записанных на диск; правила — на маленьких выгрузках,
написанных в тесте; история — с настоящим git. Содержимое файлов сравнивается точно, тексты для
владельца — по фактам (числа, имя файла, кириллица). Каждый тест работает только внутри
`tmp_path` и не видит настроек git разработчика.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import unicodedata
from collections.abc import Callable, Sequence
from pathlib import Path

import pytest

from local_agents.contacts import check_contact_format, contact_tools
from local_agents.history import History
from local_agents.importer import ImportFailure, ImportReport, import_vcards
from local_agents.sample_vcards import sample_exports
from local_agents.toolkit import Toolbox

needs_git = pytest.mark.skipif(shutil.which("git") is None, reason="в системе нет git")

# Переменные окружения, через которые git разработчика мог бы повлиять на историю.
DEVELOPER_GIT_VARIABLES = (
    "GIT_AUTHOR_NAME",
    "GIT_AUTHOR_EMAIL",
    "GIT_COMMITTER_NAME",
    "GIT_COMMITTER_EMAIL",
    "GIT_DIR",
    "GIT_WORK_TREE",
)

CYRILLIC = re.compile("[а-яё]", re.IGNORECASE)

SECTION_DATA = "Контактные данные"
SECTION_FACTS = "Факты"

# --- синтетические выгрузки: что должно получиться в Базе -------------------------------------

# Порядок, в котором выгрузки импортируются.
SAMPLE_ORDER = ["iphone.vcf", "android.vcf", "vcard4.vcf"]

SAMPLE_CREATED = (
    "Иванов Пётр Сергеевич.md",
    "Смирнова Анна.md",
    "Кузнецов Олег.md",
    "Стоматология «Улыбка».md",
    "Кузнецов Олег (+70006667788).md",
    "Мама.md",
    "Smith John.md",
    "Соколова Мария.md",
)

SAMPLE_MERGED = (
    ("Иванов Пётр Сергеевич", "Иванов Пётр Сергеевич.md"),
    ("Смирнова Анна", "Смирнова Анна.md"),
)

# Имена десяти карточек с именем — по карточке на имя, в порядке файлов.
SAMPLE_CARD_NAMES = [
    "Иванов Пётр Сергеевич",
    "Смирнова Анна",
    "Кузнецов Олег",
    "Стоматология «Улыбка»",
    "Иванов Пётр Сергеевич",
    "Кузнецов Олег",
    "Мама",
    "Smith John",
    "Соколова Мария",
    "Смирнова Анна",
]

SAMPLE_CARD_COUNT = 11

IVANOV_FILE = "Иванов Пётр Сергеевич.md"
IVANOV_TEXT = (
    "# Иванов Пётр Сергеевич\n"
    "\n"
    "## Контактные данные\n"
    "- телефон: +70001112233\n"
    "- телефон (рабочий): +70004445566\n"
    "- email: petr@example.com\n"
    "- email: ivanov.petr@example.org\n"
    "- день рождения: 1985-03-14\n"
    "\n"
    "## Факты\n"
    "- Работа: Альфа-Право, Юрист\n"
    "- Любит шахматы, играет по выходным.\n"
    "- Дети: Миша и Соня; оба школьники.\n"
    "- Познакомились на конференции в Казани.\n"
    "\n"
    "## Журнал\n"
)

# Короткие названия созданных файлов — для идентификаторов параметров тестов.
SAMPLE_IDS = {
    "Иванов Пётр Сергеевич.md": "ivanov",
    "Смирнова Анна.md": "smirnova",
    "Кузнецов Олег.md": "kuznetsov",
    "Стоматология «Улыбка».md": "dentistry",
    "Кузнецов Олег (+70006667788).md": "kuznetsov_namesake",
    "Мама.md": "mama",
    "Smith John.md": "smith",
    "Соколова Мария.md": "sokolova",
}

# Заголовок каждого созданного файла: имя Контакта без уточнения.
SAMPLE_HEADINGS = {
    "Иванов Пётр Сергеевич.md": "# Иванов Пётр Сергеевич",
    "Смирнова Анна.md": "# Смирнова Анна",
    "Кузнецов Олег.md": "# Кузнецов Олег",
    "Стоматология «Улыбка».md": "# Стоматология «Улыбка»",
    "Кузнецов Олег (+70006667788).md": "# Кузнецов Олег",
    "Мама.md": "# Мама",
    "Smith John.md": "# Smith John",
    "Соколова Мария.md": "# Соколова Мария",
}

# Строки раздела «Контактные данные» каждого созданного файла.
SAMPLE_DATA = {
    "Иванов Пётр Сергеевич.md": [
        "- телефон: +70001112233",
        "- телефон (рабочий): +70004445566",
        "- email: petr@example.com",
        "- email: ivanov.petr@example.org",
        "- день рождения: 1985-03-14",
    ],
    "Смирнова Анна.md": [
        "- телефон: +70002223344",
        "- телефон (дача): +70002223355",
        "- email: anna@example.net",
        "- день рождения: --07-01",
    ],
    "Кузнецов Олег.md": ["- телефон: +70003334455"],
    "Стоматология «Улыбка».md": ["- телефон: +70005556677"],
    "Кузнецов Олег (+70006667788).md": ["- телефон: +70006667788"],
    "Мама.md": ["- телефон (домашний): +70007778899", "- телефон: +70007778800"],
    "Smith John.md": ["- телефон: +442079460958", "- email: john.smith@example.com"],
    "Соколова Мария.md": [
        "- телефон: +70001234567",
        "- email: maria@example.net",
        "- день рождения: --04-12",
    ],
}

# Строки раздела «Факты» тех файлов, для которых тикет называет Факты.
SAMPLE_FACTS = {
    "Иванов Пётр Сергеевич.md": [
        "- Работа: Альфа-Право, Юрист",
        "- Любит шахматы, играет по выходным.",
        "- Дети: Миша и Соня; оба школьники.",
        "- Познакомились на конференции в Казани.",
    ],
    "Кузнецов Олег.md": ["- Работа: Вектор"],
    "Стоматология «Улыбка».md": [
        "- Адрес: ул. Лесная, д. 5, Москва, Россия",
        "- Сайт: https://ulybka.example.com",
    ],
    "Соколова Мария.md": [
        "- Врач-терапевт.",
        "- Принимает по вторникам.",
        "- Прозвище: Маша",
    ],
}

# --- маленькие выгрузки для правил ------------------------------------------------------------

NAME = "Иванов Пётр"
FILE = "Иванов Пётр.md"
PHONE_LINE = "TEL;type=CELL:+7 (000) 111-22-33"
PHONE = "+70001112233"

NAMESAKE = "Кузнецов Олег"
NAMESAKE_FILE = "Кузнецов Олег.md"

# Вторая карточка тёзки: строки карточки и ожидаемое имя файла с Уточнением.
NAMESAKE_CARDS = {
    "organization": (
        ("ORG:Альфа-Право", "TEL;type=CELL:+7 000 666-77-88", "EMAIL:oleg@example.org"),
        "Кузнецов Олег (Альфа-Право).md",
    ),
    "phone": (
        ("TEL;type=CELL:+7 000 666-77-88", "EMAIL:oleg@example.org"),
        "Кузнецов Олег (+70006667788).md",
    ),
    "email": (("EMAIL:oleg@example.org",), "Кузнецов Олег (oleg@example.org).md"),
    "number": (("NOTE:Сосед по даче.",), "Кузнецов Олег (2).md"),
}

# Источники, из-за которых импорт не начинается.
BAD_SOURCES = ["missing", "directory", "empty", "garbage"]
BAD_NAME = "broken-export.vcf"


# --- помощники ---------------------------------------------------------------------------------


def card(*lines: str) -> str:
    """Карточка vCard 3.0 из строк свойств."""
    return "\r\n".join(["BEGIN:VCARD", "VERSION:3.0", *lines, "END:VCARD", ""])


def export(directory: Path, name: str, *cards: str) -> Path:
    """Файл выгрузки из карточек, в UTF-8."""
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / name
    path.write_bytes("".join(cards).encode("utf-8"))
    return path


def contact(name: str, data: Sequence[str] = (), facts: Sequence[str] = ()) -> str:
    """Текст файла Контакта в том виде, в каком его пишет `create_contact`."""
    lines = [f"# {name}", "", f"## {SECTION_DATA}", *data, "", f"## {SECTION_FACTS}", *facts]
    return "\n".join([*lines, "", "## Журнал", ""])


def write(path: Path, text: str) -> Path:
    """Создаёт файл в UTF-8 вместе с каталогами и возвращает путь к нему."""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(text.encode("utf-8"))
    return path


def text_of(path: Path) -> str:
    """Текст файла без преобразования переводов строк: равенство текстов — это равенство байтов."""
    return path.read_bytes().decode("utf-8")


def names_in(directory: Path) -> list[str]:
    """Полный список имён в каталоге, включая имена с точкой в начале."""
    return sorted(os.listdir(directory))


def snapshot(directory: Path) -> dict[str, bytes | None]:
    """Все имена внутри каталога на любой глубине с содержимым файлов; у каталога — `None`.

    Равенство двух снимков значит: ничего не появилось, не пропало и не изменилось, в том числе
    временных файлов с точкой в имени.
    """
    found: dict[str, bytes | None] = {}
    for folder, folders, names in os.walk(directory):
        for name in folders:
            found[Path(folder, name).relative_to(directory).as_posix()] = None
        for name in names:
            path = Path(folder, name)
            found[path.relative_to(directory).as_posix()] = path.read_bytes()
    return found


def base_files(root: Path) -> dict[str, bytes]:
    """Все файлы Базы с содержимым в байтах; каталог `.git` в снимок не входит."""
    found: dict[str, bytes] = {}
    for folder, folders, names in os.walk(root):
        if Path(folder) == root and ".git" in folders:
            folders.remove(".git")
        for name in names:
            path = Path(folder, name)
            found[path.relative_to(root).as_posix()] = path.read_bytes()
    return found


def section_lines(text: str, section: str) -> list[str]:
    """Непустые строки раздела `## <section>` до следующего заголовка раздела."""
    lines = text.split("\n")
    body: list[str] = []
    for line in lines[lines.index(f"## {section}") + 1 :]:
        if line.startswith("## "):
            break
        if line:
            body.append(line)
    return body


def data_of(path: Path) -> list[str]:
    """Строки раздела «Контактные данные» файла Контакта."""
    return section_lines(text_of(path), SECTION_DATA)


def facts_of(path: Path) -> list[str]:
    """Строки раздела «Факты» файла Контакта."""
    return section_lines(text_of(path), SECTION_FACTS)


def heading_of(path: Path) -> str:
    """Первая строка файла Контакта."""
    return text_of(path).split("\n")[0]


def nfd(text: str) -> str:
    return unicodedata.normalize("NFD", text)


def numbers_in(text: str) -> list[int]:
    """Все числа, записанные в тексте цифрами."""
    return [int(found) for found in re.findall(r"\d+", text)]


def assert_text_for_owner(text: str) -> None:
    """Текст для владельца: непустой и с кириллицей."""
    assert text.strip() != ""
    assert CYRILLIC.search(text) is not None, text


def bad_source(kind: str, directory: Path) -> Path:
    """Путь с именем `BAD_NAME`, который импорт прочитать не может или в котором нет карточек."""
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / BAD_NAME
    if kind == "directory":
        path.mkdir()
    elif kind == "empty":
        path.write_bytes(b"")
    elif kind == "garbage":
        path.write_bytes("Это не выгрузка контактов.\n\x00\x01\x02\n".encode())
    else:
        assert kind == "missing"
    return path


def run_git(root: Path, *arguments: str) -> subprocess.CompletedProcess[bytes]:
    """Служебная команда git в каталоге `root`; имена файлов в выводе — как есть, без кодов."""
    return subprocess.run(
        ["git", "-C", str(root), "-c", "core.quotepath=false", *arguments],
        capture_output=True,
        check=False,
    )


def git(root: Path, *arguments: str) -> str:
    """Вывод служебной команды git; её сбой роняет тест."""
    done = run_git(root, *arguments)
    assert done.returncode == 0, done.stderr.decode("utf-8", errors="replace")
    return done.stdout.decode("utf-8")


def commit_count(root: Path) -> int:
    """Число коммитов — `git rev-list --count HEAD`; в репозитории без единого коммита — 0."""
    done = run_git(root, "rev-list", "--count", "HEAD")
    if done.returncode != 0:
        # В пустом репозитории `HEAD` ещё ни на что не указывает. Каталог, который вовсе не
        # репозиторий, за пустой репозиторий не сойдёт: команда ниже в нём падает.
        assert git(root, "rev-list", "--count", "--all").strip() == "0"
        return 0
    return int(done.stdout)


def subjects(root: Path) -> list[str]:
    """Темы коммитов, от нового к старому."""
    return git(root, "log", "--format=%s").splitlines()


def status(root: Path) -> str:
    """Вывод `git status --porcelain`; пустой — каталог чист."""
    return git(root, "status", "--porcelain")


def files_in_commit(root: Path, commit: str = "HEAD") -> list[str]:
    """Файлы, которые называет `git show --name-only --format= <коммит>`."""
    shown = git(root, "show", "--name-only", "--format=", commit)
    return sorted(line for line in shown.splitlines() if line)


# --- фикстуры ----------------------------------------------------------------------------------


@pytest.fixture(autouse=True)
def git_settings(tmp_path_factory: pytest.TempPathFactory, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Изоляция от настроек git разработчика — для каждого теста.

    Возвращает файл глобальных настроек git: он пуст и лежит в своём временном каталоге, отдельно
    от каталога Базы.
    """
    settings = tmp_path_factory.mktemp("git-settings") / "gitconfig"
    settings.write_bytes(b"")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(settings))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    for variable in DEVELOPER_GIT_VARIABLES:
        monkeypatch.delenv(variable, raising=False)
    return settings


@pytest.fixture
def root(tmp_path: Path) -> Path:
    """Пустой каталог Базы; репозитория в нём нет."""
    directory = tmp_path / "base"
    directory.mkdir()
    return directory


@pytest.fixture
def exports(tmp_path: Path) -> Path:
    """Каталог для файлов выгрузок — рядом с Базой, не внутри неё."""
    directory = tmp_path / "exports"
    directory.mkdir()
    return directory


@pytest.fixture
def sample_files(exports: Path) -> list[Path]:
    """Три синтетические выгрузки, записанные на диск, в порядке импорта."""
    data = sample_exports()
    paths: list[Path] = []
    for name in SAMPLE_ORDER:
        path = exports / name
        path.write_bytes(data[name])
        paths.append(path)
    return paths


@pytest.fixture
def imported(sample_files: list[Path], root: Path) -> ImportReport:
    """Отчёт импорта трёх синтетических выгрузок в пустую Базу."""
    return import_vcards(sample_files, root)


@pytest.fixture
def two_cards(exports: Path) -> Path:
    """Выгрузка с двумя карточками разных людей."""
    return export(
        exports,
        "two.vcf",
        card("N:Иванов;Пётр;;;", PHONE_LINE, "NOTE:Любит шахматы."),
        card("N:Смирнова;Анна;;;", "EMAIL:anna@example.net"),
    )


@pytest.fixture
def tracked_base(root: Path) -> Path:
    """База с одним Контактом и историей из одного коммита ручных правок."""
    write(root / "Орлова Вера.md", contact("Орлова Вера", ["- телефон: +70008880000"]))
    assert History(root).commit_manual_edits() is True
    assert commit_count(root) == 1
    return root


# --- на синтетических выгрузках ---------------------------------------------------------------


def test_sample_import_creates_contacts_in_card_order(imported: ImportReport, root: Path) -> None:
    assert imported.created == SAMPLE_CREATED
    assert names_in(root) == sorted(SAMPLE_CREATED)


def test_sample_import_reports_merged_cards_and_nameless_card(imported: ImportReport) -> None:
    assert imported.merged == SAMPLE_MERGED
    assert imported.skipped_existing == ()
    assert imported.skipped_nameless == 1


def test_sample_import_accounts_for_every_card(imported: ImportReport) -> None:
    counted = (
        len(imported.created)
        + len(imported.merged)
        + len(imported.skipped_existing)
        + imported.skipped_nameless
    )

    assert counted == SAMPLE_CARD_COUNT


@pytest.mark.usefixtures("imported")
def test_sample_import_writes_merged_contact_byte_for_byte(root: Path) -> None:
    assert (root / IVANOV_FILE).read_bytes() == IVANOV_TEXT.encode("utf-8")


@pytest.mark.usefixtures("imported")
@pytest.mark.parametrize("file_name", list(SAMPLE_DATA), ids=SAMPLE_IDS.get)
def test_sample_import_writes_contact_data(root: Path, file_name: str) -> None:
    assert data_of(root / file_name) == SAMPLE_DATA[file_name]


@pytest.mark.usefixtures("imported")
@pytest.mark.parametrize("file_name", list(SAMPLE_FACTS), ids=SAMPLE_IDS.get)
def test_sample_import_writes_facts(root: Path, file_name: str) -> None:
    assert facts_of(root / file_name) == SAMPLE_FACTS[file_name]


@pytest.mark.usefixtures("imported")
def test_sample_import_writes_no_work_fact_for_organization_card(root: Path) -> None:
    facts = facts_of(root / "Стоматология «Улыбка».md")

    assert [fact for fact in facts if "Работа" in fact or "Должность" in fact] == []


@pytest.mark.usefixtures("imported")
@pytest.mark.parametrize("file_name", list(SAMPLE_CREATED), ids=SAMPLE_IDS.get)
def test_sample_import_writes_name_without_clarification_in_heading(
    root: Path, file_name: str
) -> None:
    assert heading_of(root / file_name) == SAMPLE_HEADINGS[file_name]


@pytest.mark.usefixtures("imported")
@pytest.mark.parametrize("file_name", list(SAMPLE_CREATED), ids=SAMPLE_IDS.get)
def test_sample_import_writes_files_in_contact_format(root: Path, file_name: str) -> None:
    text = text_of(root / file_name)

    assert check_contact_format(file_name, text) == []
    # Последняя строка файла — заголовок пустого Журнала, как у `create_contact`.
    assert text.split("\n")[-2:] == ["## Журнал", ""]


def test_repeated_sample_import_changes_nothing(
    sample_files: list[Path], root: Path, imported: ImportReport
) -> None:
    assert imported.created == SAMPLE_CREATED
    before = snapshot(root)

    again = import_vcards(sample_files, root)

    assert again.created == ()
    assert again.merged == ()
    assert len(again.skipped_existing) == 10
    assert sorted(again.skipped_existing) == sorted(SAMPLE_CARD_NAMES)
    assert again.skipped_nameless == 1
    assert snapshot(root) == before


# --- правила: счёт карточек -------------------------------------------------------------------


def test_report_counts_add_up_to_the_number_of_cards(root: Path, exports: Path) -> None:
    write(root / "Орлова Вера.md", contact("Орлова Вера", ["- телефон: +70008880000"]))
    first = export(
        exports,
        "first.vcf",
        card("N:Иванов;Пётр;;;", PHONE_LINE),
        card("FN:Пётр Иванов", "TEL;type=WORK:80001112233"),
        card("TEL;type=CELL:+7 000 999-00-11", "NOTE:Сантехник"),
        card("N:Орлова;Вера;;;", "TEL;type=CELL:8 000 888-00-00"),
    )
    second = export(
        exports,
        "second.vcf",
        card("N:Смирнова;Анна;;;", "EMAIL:anna@example.net"),
        card("NOTE:Карточка без имени и без данных"),
        card("FN:Петя", "TEL:+7 000 111 22 33", "EMAIL:petya@example.org"),
    )

    report = import_vcards([first, second], root)

    assert report.created == (FILE, "Смирнова Анна.md")
    assert sorted(report.merged) == [("Петя", FILE), ("Пётр Иванов", FILE)]
    assert report.skipped_existing == ("Орлова Вера",)
    assert report.skipped_nameless == 2
    counted = (
        len(report.created)
        + len(report.merged)
        + len(report.skipped_existing)
        + report.skipped_nameless
    )
    assert counted == 7


# --- правила: слияние -------------------------------------------------------------------------


def test_cards_with_one_phone_written_differently_merge(root: Path, exports: Path) -> None:
    source = export(
        exports,
        "phones.vcf",
        card("N:Иванов;Пётр;;;", "TEL;type=CELL:+7 (000) 111-22-33"),
        card("N:Иванов;Пётр;;;", "TEL;type=CELL:80001112233"),
    )

    report = import_vcards([source], root)

    assert report.created == (FILE,)
    assert report.merged == ((NAME, FILE),)
    assert names_in(root) == [FILE]
    assert data_of(root / FILE) == [f"- телефон: {PHONE}"]


def test_cards_with_one_email_in_different_case_merge(root: Path, exports: Path) -> None:
    source = export(
        exports,
        "emails.vcf",
        card("N:Иванов;Пётр;;;", "EMAIL:Petr.Ivanov@Example.com"),
        card("N:Иванов;Пётр;;;", "EMAIL:petr.ivanov@example.COM"),
    )

    report = import_vcards([source], root)

    assert report.created == (FILE,)
    assert report.merged == ((NAME, FILE),)
    assert names_in(root) == [FILE]
    lines = data_of(root / FILE)
    assert len(lines) == 1
    assert lines[0].lower() == "- email: petr.ivanov@example.com"


def test_cards_from_different_files_merge(root: Path, exports: Path) -> None:
    first = export(exports, "first.vcf", card("N:Иванов;Пётр;;;", PHONE_LINE))
    second = export(exports, "second.vcf", card("N:Иванов;Пётр;;;", "TEL:8 000 111-22-33"))

    report = import_vcards([first, second], root)

    assert report.created == (FILE,)
    assert report.merged == ((NAME, FILE),)
    assert names_in(root) == [FILE]


@pytest.mark.parametrize("order", ["a_b_c", "a_c_b"])
def test_merge_is_transitive(root: Path, exports: Path, order: str) -> None:
    # «А» и «Б» делят телефон, «Б» и «В» — email; у «А» и «В» общего нет.
    cards = {
        "a": card("N:Иванов;Пётр;;;", PHONE_LINE),
        "b": card("FN:Пётр Иванов", "TEL:80001112233", "EMAIL:petr@example.com"),
        "c": card("FN:Петя", "EMAIL:petr@example.com", "TEL;type=HOME:+7 000 444-55-66"),
    }
    source = export(exports, "chain.vcf", *(cards[key] for key in order.split("_")))

    report = import_vcards([source], root)

    assert report.created == (FILE,)
    assert sorted(report.merged) == [("Петя", FILE), ("Пётр Иванов", FILE)]
    assert names_in(root) == [FILE]
    phones = [line for line in data_of(root / FILE) if line.startswith("- телефон")]
    assert sorted(phones) == sorted([f"- телефон: {PHONE}", "- телефон (домашний): +70004445566"])


def test_cards_with_one_name_and_no_shared_data_do_not_merge(root: Path, exports: Path) -> None:
    source = export(
        exports,
        "namesakes.vcf",
        card("N:Кузнецов;Олег;;;", "TEL;type=CELL:+7 000 333-44-55", "EMAIL:oleg@example.com"),
        card("N:Кузнецов;Олег;;;", "TEL;type=CELL:+7 000 666-77-88", "EMAIL:oleg@example.org"),
    )

    report = import_vcards([source], root)

    assert len(report.created) == 2
    assert report.merged == ()
    assert len(names_in(root)) == 2


def test_merged_contact_collects_data_of_all_cards(root: Path, exports: Path) -> None:
    source = export(
        exports,
        "merged.vcf",
        card(
            "N:Иванов;Пётр;;;",
            "TEL;type=CELL:+7 (000) 111-22-33",
            "EMAIL:petr@example.com",
            "NOTE:Любит шахматы.",
        ),
        card(
            "N:Иванов;Пётр;;;",
            # Тот же номер в другой записи и с другой подписью: остаётся первая пометка.
            "TEL;type=WORK:80001112233",
            "TEL;type=HOME:+7 000 444-55-66",
            "EMAIL:petr@example.com",
            "EMAIL:second@example.org",
            "BDAY:1985-03-14",
            r"NOTE:Любит шахматы.\nИграет в теннис.",
        ),
        card(
            "N:Иванов;Пётр;;;",
            "TEL;type=WORK:+7 000 555-66-77",
            "TEL;type=CELL:8 (000) 444-55-66",
            "EMAIL:second@example.org",
            "BDAY:1990-01-01",
            r"NOTE:Играет в теннис.\nЖивёт в Казани.",
        ),
    )

    report = import_vcards([source], root)

    assert report.created == (FILE,)
    assert report.merged == ((NAME, FILE), (NAME, FILE))
    assert text_of(root / FILE) == (
        "# Иванов Пётр\n"
        "\n"
        "## Контактные данные\n"
        "- телефон: +70001112233\n"
        "- телефон (домашний): +70004445566\n"
        "- телефон (рабочий): +70005556677\n"
        "- email: petr@example.com\n"
        "- email: second@example.org\n"
        "- день рождения: 1985-03-14\n"
        "\n"
        "## Факты\n"
        "- Любит шахматы.\n"
        "- Играет в теннис.\n"
        "- Живёт в Казани.\n"
        "\n"
        "## Журнал\n"
    )


@pytest.mark.parametrize(
    ("first_line", "second_line", "written"),
    [
        ("TEL;type=WORK:+7 000 111-22-33", "TEL;type=CELL:80001112233", "- телефон (рабочий): "),
        ("TEL;type=CELL:+7 000 111-22-33", "TEL;type=WORK:80001112233", "- телефон: "),
        ("TEL;type=HOME:+7 000 111-22-33", "TEL;type=WORK:80001112233", "- телефон (домашний): "),
    ],
    ids=["label_then_none", "none_then_label", "label_then_other_label"],
)
def test_phone_label_comes_from_its_first_appearance(
    root: Path, exports: Path, first_line: str, second_line: str, written: str
) -> None:
    source = export(
        exports,
        "labels.vcf",
        card("N:Иванов;Пётр;;;", first_line),
        card("N:Иванов;Пётр;;;", second_line),
    )

    import_vcards([source], root)

    assert data_of(root / FILE) == [written + PHONE]


def test_merged_contact_takes_name_of_the_first_card(root: Path, exports: Path) -> None:
    first = export(exports, "first.vcf", card("FN:Петя сосед", PHONE_LINE))
    second = export(exports, "second.vcf", card("N:Иванов;Пётр;;;", "TEL:80001112233"))
    other_root = root.parent / "other-base"

    forward = import_vcards([first, second], root)
    backward = import_vcards([second, first], other_root)

    assert forward.created == ("Петя сосед.md",)
    assert forward.merged == ((NAME, "Петя сосед.md"),)
    assert heading_of(root / "Петя сосед.md") == "# Петя сосед"
    assert backward.created == (FILE,)
    assert backward.merged == (("Петя сосед", FILE),)
    assert heading_of(other_root / FILE) == f"# {NAME}"


def test_other_name_of_merged_card_becomes_a_fact(root: Path, exports: Path) -> None:
    source = export(
        exports,
        "names.vcf",
        card("N:Иванов;Пётр;;;", PHONE_LINE, "NOTE:Любит шахматы."),
        card("FN:Петя с работы", "TEL:80001112233"),
        card("FN:Петя с работы", "TEL:+7 000 111 22 33"),
    )

    report = import_vcards([source], root)

    assert report.merged == (("Петя с работы", FILE), ("Петя с работы", FILE))
    facts = facts_of(root / FILE)
    assert sorted(facts) == sorted(["- Любит шахматы.", "- Также записан как: Петя с работы"])


def test_same_name_of_merged_card_gives_no_fact(root: Path, exports: Path) -> None:
    source = export(
        exports,
        "names.vcf",
        card("N:Иванов;Пётр;;;", PHONE_LINE, "NOTE:Любит шахматы."),
        card("N:Иванов;Пётр;;;", "FN:Пётр Иванов", "TEL:80001112233"),
    )

    import_vcards([source], root)

    assert facts_of(root / FILE) == ["- Любит шахматы."]


def test_facts_of_merged_cards_go_in_card_order(root: Path, exports: Path) -> None:
    source = export(
        exports,
        "facts.vcf",
        card("N:Иванов;Пётр;;;", PHONE_LINE, "ORG:Альфа-Право", "NOTE:Любит шахматы."),
        card("FN:Петя с работы", "TEL:80001112233", "ORG:Вектор", "NOTE:Играет в теннис."),
    )

    import_vcards([source], root)

    assert facts_of(root / FILE) == [
        "- Работа: Альфа-Право",
        "- Любит шахматы.",
        "- Также записан как: Петя с работы",
        "- Работа: Вектор",
        "- Играет в теннис.",
    ]


# --- правила: тёзки ---------------------------------------------------------------------------


@pytest.mark.parametrize("kind", list(NAMESAKE_CARDS))
def test_namesake_gets_a_clarification(root: Path, exports: Path, kind: str) -> None:
    lines, clarified_file = NAMESAKE_CARDS[kind]
    source = export(
        exports,
        "namesakes.vcf",
        card("N:Кузнецов;Олег;;;", "TEL;type=CELL:+7 000 333-44-55", "ORG:Вектор"),
        card("N:Кузнецов;Олег;;;", *lines),
    )

    report = import_vcards([source], root)

    assert report.created == (NAMESAKE_FILE, clarified_file)
    assert report.merged == ()
    assert names_in(root) == sorted([NAMESAKE_FILE, clarified_file])
    assert heading_of(root / NAMESAKE_FILE) == f"# {NAMESAKE}"
    assert heading_of(root / clarified_file) == f"# {NAMESAKE}"
    assert data_of(root / NAMESAKE_FILE) == ["- телефон: +70003334455"]
    assert check_contact_format(clarified_file, text_of(root / clarified_file)) == []


def test_namesakes_without_any_data_are_numbered(root: Path, exports: Path) -> None:
    source = export(
        exports,
        "namesakes.vcf",
        card("N:Кузнецов;Олег;;;", "NOTE:Сосед по даче."),
        card("N:Кузнецов;Олег;;;", "NOTE:Тренер по плаванию."),
        card("N:Кузнецов;Олег;;;", "NOTE:Одноклассник."),
    )

    report = import_vcards([source], root)

    assert report.created == (NAMESAKE_FILE, "Кузнецов Олег (2).md", "Кузнецов Олег (3).md")
    assert facts_of(root / NAMESAKE_FILE) == ["- Сосед по даче."]
    assert facts_of(root / "Кузнецов Олег (2).md") == ["- Тренер по плаванию."]
    assert facts_of(root / "Кузнецов Олег (3).md") == ["- Одноклассник."]


@pytest.mark.parametrize("kind", ["organization", "phone", "email"])
def test_namesake_of_contact_in_base_gets_a_clarification(
    root: Path, exports: Path, kind: str
) -> None:
    lines, clarified_file = NAMESAKE_CARDS[kind]
    existing = write(root / NAMESAKE_FILE, contact(NAMESAKE, ["- телефон: +70003334455"]))
    before = existing.read_bytes()
    source = export(exports, "namesake.vcf", card("N:Кузнецов;Олег;;;", *lines))

    report = import_vcards([source], root)

    assert report.created == (clarified_file,)
    assert report.skipped_existing == ()
    assert existing.read_bytes() == before
    assert names_in(root) == sorted([NAMESAKE_FILE, clarified_file])
    assert heading_of(root / clarified_file) == f"# {NAMESAKE}"


# --- правила: Факты карточки ------------------------------------------------------------------


def test_facts_of_a_card_go_in_the_order_of_the_ticket(root: Path, exports: Path) -> None:
    source = export(
        exports,
        "facts.vcf",
        card(
            "N:Иванов;Пётр;;;",
            PHONE_LINE,
            "NICKNAME:Петя",
            "URL:https://petr.example.com",
            r"ADR;type=HOME:;;ул. Лесная\, д. 5;Москва;;;Россия",
            r"NOTE:Любит шахматы\, играет по выходным.\nДети: Миша и Соня\; оба школьники.",
            "NOTE:Познакомились на конференции в Казани.",
            "TITLE:Юрист",
            "ORG:Альфа-Право",
        ),
    )

    import_vcards([source], root)

    assert facts_of(root / FILE) == [
        "- Работа: Альфа-Право, Юрист",
        "- Любит шахматы, играет по выходным.",
        "- Дети: Миша и Соня; оба школьники.",
        "- Познакомились на конференции в Казани.",
        "- Адрес: ул. Лесная, д. 5, Москва, Россия",
        "- Сайт: https://petr.example.com",
        "- Прозвище: Петя",
    ]


def test_other_name_goes_before_the_other_facts_of_its_card(root: Path, exports: Path) -> None:
    source = export(
        exports,
        "facts.vcf",
        # У первой карточки Фактов нет: все Факты Контакта — из второй.
        card("N:Иванов;Пётр;;;", PHONE_LINE),
        card(
            "FN:Петя с работы",
            "TEL:80001112233",
            "ORG:Альфа-Право",
            "TITLE:Юрист",
            "NOTE:Любит шахматы.",
            r"ADR:;;ул. Лесная\, д. 5;Москва;;;Россия",
            "URL:https://petr.example.com",
            "NICKNAME:Петя",
        ),
    )

    import_vcards([source], root)

    assert facts_of(root / FILE) == [
        "- Также записан как: Петя с работы",
        "- Работа: Альфа-Право, Юрист",
        "- Любит шахматы.",
        "- Адрес: ул. Лесная, д. 5, Москва, Россия",
        "- Сайт: https://petr.example.com",
        "- Прозвище: Петя",
    ]


@pytest.mark.parametrize(
    ("lines", "facts"),
    [
        (("ORG:Альфа-Право", "TITLE:Юрист"), ["- Работа: Альфа-Право, Юрист"]),
        (
            ("ORG:Альфа-Право;Юридический отдел", "TITLE:Юрист"),
            ["- Работа: Альфа-Право, Юридический отдел, Юрист"],
        ),
        (("ORG:Вектор",), ["- Работа: Вектор"]),
        (("TITLE:Юрист",), ["- Должность: Юрист"]),
        (("ORG:Иванов Пётр",), []),
        ((), []),
    ],
    ids=[
        "organization_and_title",
        "organization_of_two_components_and_title",
        "organization_only",
        "title_only",
        "organization_equals_name",
        "neither",
    ],
)
def test_work_fact(root: Path, exports: Path, lines: tuple[str, ...], facts: list[str]) -> None:
    source = export(exports, "work.vcf", card("FN:Иванов Пётр", PHONE_LINE, *lines))

    import_vcards([source], root)

    assert facts_of(root / FILE) == facts


def test_every_non_empty_line_of_every_note_is_a_fact(root: Path, exports: Path) -> None:
    source = export(
        exports,
        "notes.vcf",
        card(
            "N:Иванов;Пётр;;;",
            PHONE_LINE,
            r"NOTE:Любит шахматы.\n\nИграет в теннис.\n",
            "NOTE:Познакомились на конференции в Казани.",
        ),
    )

    import_vcards([source], root)

    assert facts_of(root / FILE) == [
        "- Любит шахматы.",
        "- Играет в теннис.",
        "- Познакомились на конференции в Казани.",
    ]
    assert check_contact_format(FILE, text_of(root / FILE)) == []


# --- правила: Контактные данные ---------------------------------------------------------------


@pytest.mark.parametrize(
    ("lines", "written"),
    [
        (("TEL;type=WORK:+7 000 111-22-33",), "- телефон (рабочий): +70001112233"),
        (("TEL;type=WORK;type=VOICE:+7 000 111-22-33",), "- телефон (рабочий): +70001112233"),
        (("TEL;type=HOME:+7 000 111-22-33",), "- телефон (домашний): +70001112233"),
        (("TEL;type=FAX:+7 000 111-22-33",), "- телефон (факс): +70001112233"),
        (("item1.TEL:+7 000 111-22-33", "item1.X-ABLabel:дача"), "- телефон (дача): +70001112233"),
        (
            ("item1.TEL:+7 000 111-22-33", "item1.X-ABLabel:_$!<Work>!$_"),
            "- телефон (рабочий): +70001112233",
        ),
        (("TEL;type=CELL:+7 000 111-22-33",), "- телефон: +70001112233"),
        (("TEL;type=VOICE:+7 000 111-22-33",), "- телефон: +70001112233"),
        (("TEL;type=MAIN:+7 000 111-22-33",), "- телефон: +70001112233"),
        (("TEL;type=pref:+7 000 111-22-33",), "- телефон: +70001112233"),
        (("TEL;type=OTHER:+7 000 111-22-33",), "- телефон: +70001112233"),
        (
            ("TEL;type=IPHONE;type=CELL;type=VOICE;type=pref:+7 000 111-22-33",),
            "- телефон: +70001112233",
        ),
        (("TEL:+7 000 111-22-33",), "- телефон: +70001112233"),
    ],
    ids=[
        "work",
        "work_voice",
        "home",
        "fax",
        "own_label",
        "apple_work_label",
        "cell",
        "voice",
        "main",
        "pref",
        "other",
        "iphone",
        "no_label",
    ],
)
def test_phone_label_in_contact_data(
    root: Path, exports: Path, lines: tuple[str, ...], written: str
) -> None:
    source = export(exports, "labels.vcf", card("FN:Иванов Пётр", *lines))

    import_vcards([source], root)

    assert data_of(root / FILE) == [written]


@pytest.mark.parametrize(
    ("line", "written"),
    [
        ("BDAY:1985-03-14", "- день рождения: 1985-03-14"),
        ("BDAY:19850314", "- день рождения: 1985-03-14"),
        ("BDAY;X-APPLE-OMIT-YEAR=1604:1604-07-01", "- день рождения: --07-01"),
        ("BDAY:--0701", "- день рождения: --07-01"),
    ],
    ids=["iso", "basic", "apple_omit_year", "no_year"],
)
def test_birthday_in_contact_data(root: Path, exports: Path, line: str, written: str) -> None:
    source = export(exports, "birthday.vcf", card("FN:Иванов Пётр", PHONE_LINE, line))

    import_vcards([source], root)

    assert data_of(root / FILE) == [f"- телефон: {PHONE}", written]
    assert facts_of(root / FILE) == []


@pytest.mark.parametrize(
    "written",
    ["8 (000) 111-22-33 или 8 (000) 444-55-66", "спросить у Анны"],
    ids=["two_numbers", "no_digits"],
)
def test_phone_that_cannot_be_normalized_becomes_a_fact(
    root: Path, exports: Path, written: str
) -> None:
    source = export(
        exports,
        "phone.vcf",
        card("FN:Иванов Пётр", f"TEL;type=CELL:{written}", "EMAIL:petr@example.com"),
    )

    report = import_vcards([source], root)

    assert report.created == (FILE,)
    assert data_of(root / FILE) == ["- email: petr@example.com"]
    assert facts_of(root / FILE) == [f"- Телефон: {written}"]


def test_birthday_that_is_not_a_date_becomes_a_fact(root: Path, exports: Path) -> None:
    source = export(
        exports,
        "birthday.vcf",
        card("FN:Иванов Пётр", PHONE_LINE, "BDAY:около 1980 года"),
    )

    import_vcards([source], root)

    assert data_of(root / FILE) == [f"- телефон: {PHONE}"]
    assert facts_of(root / FILE) == ["- День рождения: около 1980 года"]


def test_import_writes_the_file_as_create_contact_does(root: Path, exports: Path) -> None:
    source = export(
        exports,
        "one.vcf",
        card(
            "N:Иванов;Пётр;Сергеевич;;",
            "TEL;type=CELL:+7 (000) 111-22-33",
            "TEL;type=WORK:8 (000) 444-55-66",
            "EMAIL:petr@example.com",
            "BDAY:1985-03-14",
            r"NOTE:Любит шахматы\, играет по выходным.\nДети: Миша и Соня\; оба школьники.",
        ),
    )
    twin = root.parent / "twin"
    twin.mkdir()
    made = Toolbox(contact_tools(twin)).call(
        "create_contact",
        {
            "name": "Иванов Пётр Сергеевич",
            "phones": ["+7 (000) 111-22-33", "рабочий: 8 (000) 444-55-66"],
            "emails": ["petr@example.com"],
            "birthday": "1985-03-14",
            "facts": ["Любит шахматы, играет по выходным.", "Дети: Миша и Соня; оба школьники."],
        },
    )
    assert made.is_error is False, made.text

    report = import_vcards([source], root)

    assert report.created == (IVANOV_FILE,)
    assert snapshot(root) == snapshot(twin)


# --- правила: Контакт уже есть в Базе ---------------------------------------------------------


@pytest.mark.parametrize(
    ("data_line", "card_line"),
    [
        ("- телефон: +70001112233", "TEL;type=CELL:+7 (000) 111-22-33"),
        ("- телефон: 8 (000) 111-22-33", "TEL;type=CELL:+70001112233"),
        ("- телефон (рабочий): +7 000 111 22 33", "TEL:80001112233"),
        ("- email: petr@example.com", "EMAIL:petr@example.com"),
        ("- email: Petr@Example.com", "EMAIL:petr@example.com"),
    ],
    ids=[
        "phone_in_one_form",
        "phone_written_by_hand",
        "phone_with_label_written_by_hand",
        "email",
        "email_in_other_case",
    ],
)
def test_card_whose_phone_or_email_is_in_base_is_skipped(
    root: Path, exports: Path, data_line: str, card_line: str
) -> None:
    write(root / FILE, contact(NAME, [data_line], ["- Любит шахматы."]))
    before = snapshot(root)
    source = export(
        exports,
        "known.vcf",
        # Имя другое, и есть новые данные: Контакт узнаётся только по совпавшей строке.
        card("FN:Петя с работы", card_line, "TEL;type=HOME:+7 000 444-55-66", "NOTE:Новое."),
    )

    report = import_vcards([source], root)

    assert report.created == ()
    assert report.merged == ()
    assert report.skipped_existing == ("Петя с работы",)
    assert report.skipped_nameless == 0
    assert snapshot(root) == before


def test_whole_merged_group_is_skipped_when_one_card_is_in_base(root: Path, exports: Path) -> None:
    write(root / FILE, contact(NAME, [f"- телефон: {PHONE}"]))
    before = (root / FILE).read_bytes()
    source = export(
        exports,
        "group.vcf",
        # Первая карточка с Базой не совпадает, но слита со второй по email.
        card("FN:Пётр на работе", "TEL;type=WORK:+7 000 444-55-66", "EMAIL:petr@example.com"),
        card("FN:Пётр Иванов", "EMAIL:petr@example.com", "TEL;type=CELL:8 (000) 111-22-33"),
        card("N:Смирнова;Анна;;;", "TEL:+7 000 222-33-44"),
    )

    report = import_vcards([source], root)

    assert report.created == ("Смирнова Анна.md",)
    assert report.merged == ()
    assert sorted(report.skipped_existing) == ["Пётр Иванов", "Пётр на работе"]
    assert (root / FILE).read_bytes() == before
    assert names_in(root) == sorted([FILE, "Смирнова Анна.md"])


@pytest.mark.parametrize(
    "card_line", [PHONE_LINE, "EMAIL:petr@example.com"], ids=["phone", "email"]
)
def test_phone_or_email_outside_contact_data_does_not_make_the_card_known(
    root: Path, exports: Path, card_line: str
) -> None:
    # Телефон и email Петра записаны у Анны в Фактах и в Журнале, но не в Контактных данных.
    facts = [
        f"- Муж Пётр, его номер {PHONE}, почта petr@example.com.",
        f"- телефон: {PHONE}",
        "- email: petr@example.com",
    ]
    entry = f"### 2026-12-01\nЗвонила с номера {PHONE}.\n- телефон: {PHONE}\n"
    text = contact("Смирнова Анна", ["- телефон: +70002223344"], facts) + entry
    assert check_contact_format("Смирнова Анна.md", text) == []
    write(root / "Смирнова Анна.md", text)
    source = export(exports, "new.vcf", card("N:Иванов;Пётр;;;", card_line))

    report = import_vcards([source], root)

    assert report.created == (FILE,)
    assert report.skipped_existing == ()
    assert names_in(root) == sorted([FILE, "Смирнова Анна.md"])


@pytest.mark.parametrize(
    ("heading", "file_name"),
    [
        ("Иванов Пётр", "Иванов Пётр.md"),
        ("иванов пётр", "иванов пётр.md"),
        ("ИВАНОВ ПЁТР", "Иванов Пётр.md"),
        (nfd("Иванов Пётр"), "Иванов Пётр.md"),
        ("Иванов Пётр", "Иванов Пётр (юрист).md"),
        ("Иванов Пётр", "petr.md"),
    ],
    ids=[
        "same_name",
        "lower_case",
        "upper_case",
        "other_unicode_form",
        "file_with_clarification",
        "file_named_otherwise",
    ],
)
def test_card_without_phone_and_email_is_skipped_when_name_is_in_base(
    root: Path, exports: Path, heading: str, file_name: str
) -> None:
    write(root / file_name, contact(heading, ["- телефон: +70005550000"]))
    before = snapshot(root)
    source = export(
        exports,
        "known.vcf",
        card("N:Иванов;Пётр;;;", "ORG:Вектор", "NOTE:Любит шахматы."),
    )

    report = import_vcards([source], root)

    assert report.created == ()
    assert report.skipped_existing == (NAME,)
    assert snapshot(root) == before


def test_card_without_phone_and_email_is_created_when_name_is_not_in_base(
    root: Path, exports: Path
) -> None:
    write(root / "Смирнова Анна.md", contact("Смирнова Анна", facts=["- Дружит с Иванов Пётр."]))
    source = export(
        exports,
        "new.vcf",
        card("N:Иванов;Пётр;;;", "ORG:Вектор", "NOTE:Любит шахматы."),
    )

    first = import_vcards([source], root)
    second = import_vcards([source], root)

    assert first.created == (FILE,)
    assert first.skipped_existing == ()
    assert text_of(root / FILE) == contact(NAME, facts=["- Работа: Вектор", "- Любит шахматы."])
    # Повторный запуск копию не плодит.
    assert second.created == ()
    assert second.skipped_existing == (NAME,)
    assert names_in(root) == sorted([FILE, "Смирнова Анна.md"])


# --- правила: имя ------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "nameless",
    [
        ("TEL;type=CELL:+7 000 999-00-11", "NOTE:Сантехник"),
        ("N:;;;;", "FN:", "EMAIL:someone@example.com"),
        ("ORG:Вектор",),
    ],
    ids=["phone_and_note", "empty_n_and_fn", "organization_only"],
)
def test_nameless_cards_are_counted_and_create_no_files(
    root: Path, exports: Path, nameless: tuple[str, ...]
) -> None:
    source = export(
        exports,
        "nameless.vcf",
        card(*nameless),
        card("N:Иванов;Пётр;;;", PHONE_LINE),
        card("NOTE:Ещё одна карточка без имени"),
    )

    report = import_vcards([source], root)

    assert report.skipped_nameless == 2
    assert report.created == (FILE,)
    assert report.merged == ()
    assert report.skipped_existing == ()
    assert names_in(root) == [FILE]


def test_file_with_nameless_cards_only_is_not_a_failure(root: Path, exports: Path) -> None:
    source = export(exports, "nameless.vcf", card("TEL:+7 000 999-00-11", "NOTE:Сантехник"))

    report = import_vcards([source], root)

    assert report.skipped_nameless == 1
    assert report.created == ()
    assert names_in(root) == []


@pytest.mark.parametrize(
    ("name_line", "heading", "file_name"),
    [
        ("FN:Мама/Папа", "# Мама/Папа", "Мама-Папа.md"),
        ("N:Иванов/Петров;Пётр;;;", "# Иванов/Петров Пётр", "Иванов-Петров Пётр.md"),
        ("FN:.NET разработчик", "# .NET разработчик", "NET разработчик.md"),
    ],
    ids=["slash", "slash_in_n", "leading_dot"],
)
def test_name_that_cannot_be_a_file_name(
    root: Path, exports: Path, name_line: str, heading: str, file_name: str
) -> None:
    source = export(exports, "names.vcf", card(name_line, PHONE_LINE))

    report = import_vcards([source], root)

    assert report.created == (file_name,)
    assert names_in(root) == [file_name]
    assert heading_of(root / file_name) == heading
    assert check_contact_format(file_name, text_of(root / file_name)) == []


# --- правила: сбой до записи ------------------------------------------------------------------


@pytest.mark.parametrize("position", ["first", "last"])
@pytest.mark.parametrize("kind", BAD_SOURCES)
def test_bad_source_fails_the_import_and_leaves_base_unchanged(
    root: Path, exports: Path, two_cards: Path, kind: str, position: str
) -> None:
    write(root / "Орлова Вера.md", contact("Орлова Вера", ["- телефон: +70008880000"]))
    before = snapshot(root)
    bad = bad_source(kind, exports / "bad")
    sources = [bad, two_cards] if position == "first" else [two_cards, bad]

    with pytest.raises(ImportFailure) as caught:
        import_vcards(sources, root)

    message = str(caught.value)
    assert BAD_NAME in message
    assert_text_for_owner(message)
    assert snapshot(root) == before


def test_import_failure_is_an_exception() -> None:
    assert issubclass(ImportFailure, Exception)


# --- правила: каталог Базы и пути -------------------------------------------------------------


@pytest.mark.parametrize("as_argument", [str, Path], ids=["str", "Path"])
def test_missing_base_directory_is_created(
    tmp_path: Path, two_cards: Path, as_argument: Callable[[Path], str | Path]
) -> None:
    root = tmp_path / "new-base"
    assert not root.exists()

    report = import_vcards([as_argument(two_cards)], as_argument(root))

    assert report.created == (FILE, "Смирнова Анна.md")
    assert names_in(root) == sorted([FILE, "Смирнова Анна.md"])


def test_sources_are_any_iterable_of_strings_and_paths(root: Path, exports: Path) -> None:
    first = export(exports, "first.vcf", card("N:Иванов;Пётр;;;", PHONE_LINE))
    second = export(exports, "second.vcf", card("N:Смирнова;Анна;;;", "EMAIL:anna@example.net"))

    report = import_vcards(iter([str(second), first]), str(root))

    # Файлы обрабатываются в том порядке, в каком названы.
    assert report.created == ("Смирнова Анна.md", FILE)


def test_import_leaves_no_temporary_files(root: Path, sample_files: list[Path]) -> None:
    report = import_vcards(sample_files, root)

    assert sorted(snapshot(root)) == sorted(report.created)


# --- правила: отчёт ----------------------------------------------------------------------------


def test_summary_names_the_four_counts() -> None:
    report = ImportReport(
        created=tuple(f"Контакт {letter}.md" for letter in "АБВГДЕЖЗИКЛМ"),
        merged=tuple((f"Карточка {letter}", "Контакт А.md") for letter in "АБВГД"),
        skipped_existing=tuple(f"Знакомый {letter}" for letter in "АБВГДЕЖ"),
        skipped_nameless=3,
    )

    summary = report.summary()

    assert isinstance(summary, str)
    assert_text_for_owner(summary)
    found = numbers_in(summary)
    assert {12, 5, 7, 3} <= set(found), summary


def test_summary_of_sample_import(imported: ImportReport) -> None:
    summary = imported.summary()

    assert_text_for_owner(summary)
    # Создано 8, слито 2, без имени 1; телефон в имени файла — одно длинное число, не эти три.
    found = numbers_in(summary)
    assert {8, 2, 1} <= set(found), summary


def test_summary_of_repeated_sample_import(
    imported: ImportReport, sample_files: list[Path], root: Path
) -> None:
    again = import_vcards(sample_files, root)

    summary = again.summary()

    assert_text_for_owner(summary)
    # Пропущено десять карточек, чьи Контакты уже есть в Базе, и одна без имени.
    assert {10, 1} <= set(numbers_in(summary)), summary
    assert summary != imported.summary()


# --- история -----------------------------------------------------------------------------------


@needs_git
def test_import_into_empty_base_is_one_commit(root: Path, two_cards: Path) -> None:
    report = import_vcards([two_cards], root, history=History(root))

    assert report.created == (FILE, "Смирнова Анна.md")
    assert commit_count(root) == 1
    assert subjects(root)[0].startswith("import: ")
    assert status(root) == ""
    assert files_in_commit(root) == sorted(report.created)


@needs_git
def test_import_adds_one_commit_to_the_history(tracked_base: Path, two_cards: Path) -> None:
    report = import_vcards([two_cards], tracked_base, history=History(tracked_base))

    assert commit_count(tracked_base) == 2
    assert subjects(tracked_base)[0].startswith("import: ")
    assert status(tracked_base) == ""
    assert files_in_commit(tracked_base) == sorted(report.created)


@needs_git
def test_sample_import_is_one_commit(root: Path, sample_files: list[Path]) -> None:
    report = import_vcards(sample_files, root, history=History(root))

    assert report.created == SAMPLE_CREATED
    assert commit_count(root) == 1
    assert subjects(root)[0].startswith("import: ")
    assert status(root) == ""
    assert files_in_commit(root) == sorted(SAMPLE_CREATED)


@needs_git
def test_undo_removes_every_file_the_import_created(tracked_base: Path, two_cards: Path) -> None:
    before = base_files(tracked_base)
    history = History(tracked_base)
    report = import_vcards([two_cards], tracked_base, history=history)
    assert sorted(base_files(tracked_base)) == sorted([*before, *report.created])

    undone = history.undo()

    assert undone.startswith("import: ")
    assert base_files(tracked_base) == before
    assert status(tracked_base) == ""


@needs_git
def test_manual_edit_before_import_gets_its_own_commit(tracked_base: Path, two_cards: Path) -> None:
    edited = contact("Орлова Вера", ["- телефон: +70008880000"], ["- Переехала в Казань."])
    write(tracked_base / "Орлова Вера.md", edited)
    history = History(tracked_base)

    report = import_vcards([two_cards], tracked_base, history=history)

    assert commit_count(tracked_base) == 3
    assert subjects(tracked_base)[0].startswith("import: ")
    assert not subjects(tracked_base)[1].startswith("import: ")
    assert files_in_commit(tracked_base, "HEAD") == sorted(report.created)
    assert files_in_commit(tracked_base, "HEAD~1") == ["Орлова Вера.md"]
    assert status(tracked_base) == ""
    # Отмена импорта ручную правку не трогает.
    history.undo()
    assert base_files(tracked_base) == {"Орлова Вера.md": edited.encode("utf-8")}


@needs_git
def test_import_that_creates_nothing_leaves_no_commit(tracked_base: Path, two_cards: Path) -> None:
    history = History(tracked_base)
    import_vcards([two_cards], tracked_base, history=history)
    assert commit_count(tracked_base) == 2

    again = import_vcards([two_cards], tracked_base, history=history)

    assert again.created == ()
    assert commit_count(tracked_base) == 2
    assert status(tracked_base) == ""


@needs_git
def test_import_of_nameless_cards_leaves_no_commit(tracked_base: Path, exports: Path) -> None:
    source = export(exports, "nameless.vcf", card("TEL:+7 000 999-00-11", "NOTE:Сантехник"))

    report = import_vcards([source], tracked_base, history=History(tracked_base))

    assert report.created == ()
    assert commit_count(tracked_base) == 1
    assert status(tracked_base) == ""


@needs_git
def test_failed_import_leaves_no_commit(tracked_base: Path, exports: Path, two_cards: Path) -> None:
    before = base_files(tracked_base)
    missing = bad_source("missing", exports / "bad")

    with pytest.raises(ImportFailure):
        import_vcards([two_cards, missing], tracked_base, history=History(tracked_base))

    assert commit_count(tracked_base) == 1
    assert base_files(tracked_base) == before
    assert status(tracked_base) == ""


def test_import_without_history_creates_no_repository(root: Path, two_cards: Path) -> None:
    report = import_vcards([two_cards], root)

    assert report.created == (FILE, "Смирнова Анна.md")
    assert names_in(root) == sorted([FILE, "Смирнова Анна.md"])
    assert not (root / ".git").exists()
