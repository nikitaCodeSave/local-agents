"""Приёмочные тесты слоя Контактов (`local_agents.contacts`) — тикет #10.

Tools вызываются так, как их вызовет модель:
`Toolbox(contact_tools(root, ...)).call(имя, аргументы)`. Тексты для модели проверяются по фактам
(`is_error`, относительный путь, имя параметра, значение, название раздела), а не по
формулировкам; содержимое файлов — точно. Каждый тест работает только внутри `tmp_path`.
"""

from __future__ import annotations

import json
import os
import re
import stat
import unicodedata
from datetime import date
from pathlib import Path
from typing import Any

import pytest

from local_agents.contacts import (
    BASE_INSTRUCTIONS,
    check_contact_format,
    contact_tools,
    normalize_phone,
)
from local_agents.filetools import file_tools
from local_agents.toolkit import Toolbox

# Имена семи tools в порядке из тикета.
TOOL_NAMES = [
    "read",
    "grep",
    "glob",
    "edit",
    "create_contact",
    "add_journal_entry",
    "delete_contact",
]

# Параметры трёх своих tools из таблицы тикета: имя -> (типы параметров, обязательные параметры).
OWN_TOOLS: dict[str, tuple[dict[str, str], set[str]]] = {
    "create_contact": (
        {
            "name": "string",
            "clarification": "string",
            "phones": "array",
            "emails": "array",
            "birthday": "string",
            "facts": "array",
        },
        {"name"},
    ),
    "add_journal_entry": ({"path": "string", "text": "string", "date": "string"}, {"path", "text"}),
    "delete_contact": ({"path": "string"}, {"path"}),
}

SECTIONS = ["Контактные данные", "Факты", "Журнал"]

# «Пример из #5», собранный из частей: всё до строки `## Журнал` включительно и две записи.
EXAMPLE_NAME = "Иванов Пётр Сергеевич"
EXAMPLE_FILE = "Иванов Пётр Сергеевич.md"
EXAMPLE_HEAD = (
    "# Иванов Пётр Сергеевич\n"
    "\n"
    "## Контактные данные\n"
    "- телефон: +79161234567\n"
    "- телефон (рабочий): +74957654321\n"
    "- email: petr@example.com\n"
    "- день рождения: 1985-03-14\n"
    "\n"
    "## Факты\n"
    "- Работает юристом в «Альфа-Право», корпоративные споры.\n"
    "- Жена Анна, дети: Миша (2015) и Соня (2019).\n"
    "\n"
    "## Журнал\n"
)
ENTRY_DECEMBER = "### 2026-12-01\nСозвонились, обсудили договор аренды. Обещал прислать шаблон.\n"
ENTRY_OCTOBER = "### 2026-10-12\nВстретились на дне рождения Олега.\n"
EXAMPLE = EXAMPLE_HEAD + ENTRY_DECEMBER + "\n" + ENTRY_OCTOBER

# Аргументы `create_contact` с данными примера из #5.
EXAMPLE_ARGUMENTS: dict[str, Any] = {
    "name": EXAMPLE_NAME,
    "phones": ["+79161234567", "рабочий: +74957654321"],
    "emails": ["petr@example.com"],
    "birthday": "1985-03-14",
    "facts": [
        "Работает юристом в «Альфа-Право», корпоративные споры.",
        "Жена Анна, дети: Миша (2015) и Соня (2019).",
    ],
}

# Контакт покороче — для проверок имён файлов и тёзок.
NAME = "Иванов Пётр"
FILE = "Иванов Пётр.md"

# Подставная дата из тикета.
TODAY = date(2026, 12, 5)

# Строка-ограждение блока с примером в `BASE_INSTRUCTIONS`.
FENCE = "```"

OFFSET_IN_MARKER = re.compile(r"offset=\d+")


# --- помощники ---------------------------------------------------------------------------------


def make_box(root: Path | str, *, today: date = TODAY) -> Toolbox:
    """Реестр из семи tools с подставной датой."""
    return Toolbox(contact_tools(root, today=lambda: today))


def skeleton(name: str) -> str:
    """Каркас Контакта без данных — точный текст из тикета."""
    return f"# {name}\n\n## Контактные данные\n\n## Факты\n\n## Журнал\n"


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
    """Все имена внутри каталога на любой глубине с содержимым файлов.

    У каталога значение `None`, у симлинка — его цель. Равенство двух снимков значит: ничего
    не появилось, не пропало и не изменилось, в том числе временных файлов с точкой в имени.
    """
    found: dict[str, bytes | None] = {}
    for folder, folders, names in os.walk(directory):
        for name in folders:
            found[Path(folder, name).relative_to(directory).as_posix()] = None
        for name in names:
            path = Path(folder, name)
            content = os.fsencode(os.readlink(path)) if path.is_symlink() else path.read_bytes()
            found[path.relative_to(directory).as_posix()] = content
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


def nfc(text: str) -> str:
    return unicodedata.normalize("NFC", text)


def nfd(text: str) -> str:
    return unicodedata.normalize("NFD", text)


def without_section(text: str, section: str) -> str:
    """Текст без строки-заголовка раздела; содержимое раздела остаётся на месте."""
    heading = f"## {section}\n"
    assert text.count(heading) == 1
    return text.replace(heading, "")


def fenced_blocks(text: str) -> list[str]:
    """Тексты блоков, ограждённых строками ровно из трёх обратных апострофов."""
    blocks: list[str] = []
    current: list[str] | None = None
    for line in text.split("\n"):
        if line.strip() == FENCE:
            if current is None:
                current = []
            else:
                blocks.append("".join(inner + "\n" for inner in current))
                current = None
        elif current is not None:
            current.append(line)
    assert current is None, "блок открыт строкой из трёх обратных апострофов и не закрыт"
    return blocks


# --- фикстуры ----------------------------------------------------------------------------------


@pytest.fixture
def root(tmp_path: Path) -> Path:
    """Пустой каталог Базы."""
    directory = tmp_path / "base"
    directory.mkdir()
    return directory


@pytest.fixture
def example(root: Path) -> Path:
    """Файл примера из #5 в корне Базы."""
    return write(root / EXAMPLE_FILE, EXAMPLE)


@pytest.fixture
def blank(root: Path) -> Path:
    """Каркас Контакта без данных в корне Базы."""
    return write(root / FILE, skeleton(NAME))


@pytest.fixture
def outside(tmp_path: Path, root: Path) -> Path:
    """Цельный файл Контакта вне Базы и симлинк на него из корня Базы."""
    target = write(tmp_path / "outside" / "Чужой.md", skeleton("Чужой"))
    (root / "ссылка.md").symlink_to(target)
    return target


OUTSIDE_KINDS = ["dotdot", "absolute", "symlink"]


def path_to_outside(kind: str, outside: Path) -> str:
    """Путь наружу одного из трёх видов из тикета: через `..`, абсолютный, через симлинк."""
    return {
        "dotdot": f"../{outside.parent.name}/{outside.name}",
        "absolute": str(outside),
        "symlink": "ссылка.md",
    }[kind]


# --- реестр (`contact_tools`) ------------------------------------------------------------------


def test_contact_tools_returns_seven_tools_in_ticket_order_with_descriptions(root: Path) -> None:
    tools = contact_tools(root)

    assert [tool.name for tool in tools] == TOOL_NAMES
    for tool in tools:
        assert tool.description.strip() != ""


def test_first_four_tools_are_the_file_tools(root: Path) -> None:
    """Первые четыре tool — те, что отдаёт `file_tools`: имена, описания и параметры те же."""
    ours = [(tool.name, tool.description, tool.parameters) for tool in contact_tools(root)[:4]]
    general = [(tool.name, tool.description, tool.parameters) for tool in file_tools(root)]

    assert ours == general


@pytest.mark.parametrize("name", sorted(OWN_TOOLS))
def test_own_tool_parameters_match_ticket_table(root: Path, name: str) -> None:
    """Имена, типы и обязательность — как в таблице тикета; у массивов `items` типа string."""
    tool = next(tool for tool in contact_tools(root) if tool.name == name)
    types, required = OWN_TOOLS[name]
    properties = tool.parameters["properties"]

    assert tool.parameters["type"] == "object"
    assert {key: spec["type"] for key, spec in properties.items()} == types
    assert set(tool.parameters["required"]) == required
    for key, kind in types.items():
        if kind == "array":
            assert properties[key]["items"]["type"] == "string"


@pytest.mark.parametrize("as_string", [False, True], ids=["path", "string"])
def test_root_may_be_given_as_path_or_string(root: Path, as_string: bool) -> None:
    box = Toolbox(contact_tools(str(root) if as_string else root))

    created = box.call("create_contact", {"name": NAME})
    read = box.call("read", {"path": FILE})

    assert created.is_error is False
    assert text_of(root / FILE) == skeleton(NAME)
    assert read.is_error is False
    assert read.text == skeleton(NAME)


def test_schemas_of_seven_tools_fit_into_7000_characters(root: Path) -> None:
    schemas = Toolbox(contact_tools(root)).schemas()

    assert len(schemas) == 7
    assert len(json.dumps(schemas, ensure_ascii=False)) <= 7000


def test_max_result_chars_reaches_file_tools(root: Path) -> None:
    """`read` большого файла при маленьком потолке обрезан с пометкой, при обычном — цел."""
    content = "".join(f"строка {number:03d} с текстом для объёма\n" for number in range(1, 81))
    write(root / "длинный.md", content)

    small = Toolbox(contact_tools(root, max_result_chars=300)).call("read", {"path": "длинный.md"})
    default = Toolbox(contact_tools(root)).call("read", {"path": "длинный.md"})

    assert default.is_error is False
    assert default.text == content
    assert small.is_error is False
    lines = small.text.splitlines()
    assert OFFSET_IN_MARKER.search(lines[-1])
    shown = "".join(line + "\n" for line in lines[:-1])
    assert shown != ""
    assert len(shown) <= 300
    assert content.startswith(shown)


def test_edit_that_removes_a_section_from_intact_contact_is_rejected(example: Path) -> None:
    result = make_box(example.parent).call(
        "edit", {"path": EXAMPLE_FILE, "old_string": "## Факты\n", "new_string": ""}
    )

    assert result.is_error is True
    assert text_of(example) == EXAMPLE


def test_edit_of_already_broken_contact_is_applied_with_warning(root: Path) -> None:
    """Раздела `## Журнал` не было и до правки: правка проходит, проблемы названы в результате."""
    broken = EXAMPLE_HEAD.removesuffix("\n## Журнал\n")
    target = write(root / EXAMPLE_FILE, broken)

    result = make_box(root).call(
        "edit", {"path": EXAMPLE_FILE, "old_string": "## Факты\n", "new_string": ""}
    )

    assert result.is_error is False
    assert text_of(target) == without_section(broken, "Факты")
    # Предупреждение перечисляет проблемы; у каждого потерянного раздела в проблеме его название.
    assert "Журнал" in result.text
    assert "Факты" in result.text


# --- проверка формата (`check_contact_format`) -------------------------------------------------


def test_check_accepts_example_from_ticket() -> None:
    assert check_contact_format(EXAMPLE_FILE, EXAMPLE) == []


def test_check_accepts_skeleton_without_data() -> None:
    assert check_contact_format(FILE, skeleton(NAME)) == []


def test_check_returns_list_of_non_empty_strings() -> None:
    broken = without_section(EXAMPLE, "Факты").replace("### 2026-10-12", "### вчера")

    problems = check_contact_format(EXAMPLE_FILE, broken)

    assert isinstance(problems, list)
    assert len(problems) > 0
    for problem in problems:
        assert isinstance(problem, str)
        assert problem.strip() != ""


@pytest.mark.parametrize(
    "text",
    [
        EXAMPLE.removeprefix("# Иванов Пётр Сергеевич\n\n"),
        EXAMPLE.replace("# Иванов Пётр Сергеевич\n", "# \n"),
        "Строка текста перед заголовком.\n" + EXAMPLE,
    ],
    ids=["starts_with_section", "heading_without_name", "text_before_heading"],
)
def test_check_reports_missing_name_heading(text: str) -> None:
    assert text != EXAMPLE
    assert len(check_contact_format(EXAMPLE_FILE, text)) > 0


@pytest.mark.parametrize("section", SECTIONS)
def test_check_reports_missing_section_by_its_name(section: str) -> None:
    problems = check_contact_format(EXAMPLE_FILE, without_section(EXAMPLE, section))

    assert any(section in problem for problem in problems)


@pytest.mark.parametrize("section", SECTIONS)
def test_check_reports_section_met_twice_by_its_name(section: str) -> None:
    heading = f"## {section}\n"
    doubled = EXAMPLE.replace(heading, f"{heading}\n{heading}")
    assert doubled.count(heading) == 2

    problems = check_contact_format(EXAMPLE_FILE, doubled)

    assert any(section in problem for problem in problems)


@pytest.mark.parametrize(
    "order",
    [
        ["Контактные данные", "Журнал", "Факты"],
        ["Факты", "Контактные данные", "Журнал"],
        ["Журнал", "Факты", "Контактные данные"],
    ],
    ids=["journal_before_facts", "facts_before_contact_data", "reversed"],
)
def test_check_reports_sections_out_of_order(order: list[str]) -> None:
    """Каждый раздел есть ровно один раз — нарушен только порядок."""
    text = f"# {NAME}\n" + "".join(f"\n## {section}\n" for section in order)

    assert len(check_contact_format(FILE, text)) > 0


@pytest.mark.parametrize(
    "heading",
    ["### вчера", "### 01.12.2026", "### 2026-13-01", "### 2026-02-30", "### 2026-12-01 созвон"],
    ids=["word", "dotted_date", "month_13", "february_30", "date_with_text"],
)
def test_check_reports_journal_heading_that_is_not_a_date(heading: str) -> None:
    """В тексте проблемы — сам заголовок, как он стоит в файле."""
    text = EXAMPLE.replace("### 2026-10-12", heading)
    assert text != EXAMPLE

    problems = check_contact_format(EXAMPLE_FILE, text)

    assert any(heading in problem for problem in problems)


def test_check_reports_every_violation_when_there_are_several() -> None:
    text = without_section(EXAMPLE, "Факты").replace("### 2026-10-12", "### вчера")

    assert len(check_contact_format(EXAMPLE_FILE, text)) >= 2


@pytest.mark.parametrize(
    "text",
    [
        "\n\n" + EXAMPLE,
        "".join(
            (line + "  \n") if line.startswith("#") else (line + "\n")
            for line in EXAMPLE.splitlines()
        ),
        (
            "# Иванов Пётр\n"
            "\n"
            "## Контактные данные\n"
            "Телефона пока нет, пишет в мессенджер.\n"
            "\n"
            "## Факты\n"
            "Просто абзац без маркера списка.\n"
            "1. Нумерованный пункт.\n"
            "\n"
            "## Журнал\n"
            "Текст до первой записи.\n"
            "### 2026-12-01\n"
            "Созвонились.\n"
        ),
        EXAMPLE_HEAD + ENTRY_OCTOBER + "\n" + ENTRY_DECEMBER,
        EXAMPLE_HEAD,
    ],
    ids=[
        "blank_lines_before_name",
        "trailing_spaces_in_headings",
        "free_text_in_sections",
        "entries_not_newest_first",
        "empty_journal",
    ],
)
def test_check_does_not_report_what_the_ticket_allows(text: str) -> None:
    assert check_contact_format(EXAMPLE_FILE, text) == []


@pytest.mark.parametrize("path", ["notes.txt", "заметки/список.txt", "README"])
@pytest.mark.parametrize(
    "text", ["", "совсем не Контакт\n", "## Журнал\n### вчера\n"], ids=["empty", "prose", "broken"]
)
def test_check_ignores_files_that_are_not_markdown(path: str, text: str) -> None:
    assert check_contact_format(path, text) == []


def test_check_treats_markdown_in_subfolder_like_in_root() -> None:
    broken = without_section(EXAMPLE, "Журнал")

    assert check_contact_format("люди/иванов.md", EXAMPLE) == []
    assert any("Журнал" in problem for problem in check_contact_format("люди/иванов.md", broken))


def test_check_reports_empty_markdown_file() -> None:
    assert len(check_contact_format(FILE, "")) > 0


# --- телефон в едином виде (`normalize_phone`) -------------------------------------------------


@pytest.mark.parametrize(
    "raw",
    ["+7 (916) 123-45-67", "8 916 123 45 67", "8(916)1234567", "79161234567", "916 123-45-67"],
)
def test_normalize_phone_gives_russian_number_one_form(raw: str) -> None:
    assert normalize_phone(raw) == "+79161234567"


def test_normalize_phone_keeps_foreign_country_code() -> None:
    assert normalize_phone("+44 20 7946 0958") == "+442079460958"


def test_normalize_phone_accepts_fifteen_digits() -> None:
    """Ошибка — когда цифр больше 15; ровно 15 — ещё телефон."""
    assert normalize_phone("+123456789012345") == "+123456789012345"


@pytest.mark.parametrize(("raw", "expected"), [("112", "112"), ("765-43-21", "7654321")])
def test_normalize_phone_leaves_short_number_as_digits(raw: str, expected: str) -> None:
    assert normalize_phone(raw) == expected


@pytest.mark.parametrize(
    "raw",
    [
        "+7\u00a0916\u00a0123\u00a045\u00a067",
        "+7\u202f916\u202f123\u202f45\u202f67",
        "+7.916.123.45.67",
        "+7 916 123\u201345\u201367",
        "+7\t916\t123\t45\t67",
    ],
    ids=["no_break_space", "narrow_no_break_space", "dots", "en_dash", "tabs"],
)
def test_normalize_phone_drops_separators_between_digits(raw: str) -> None:
    assert normalize_phone(raw) == "+79161234567"


@pytest.mark.parametrize(
    "raw",
    ["", "   ", "нет номера", "+", "1234567890123456", "+7 916 123 45 67 89 01 23 4"],
    ids=["empty", "spaces", "words", "plus_only", "sixteen_digits", "eighteen_digits"],
)
def test_normalize_phone_rejects_what_is_not_a_phone(raw: str) -> None:
    with pytest.raises(ValueError):
        normalize_phone(raw)


# --- `create_contact` --------------------------------------------------------------------------


def test_create_contact_with_example_data_writes_example_up_to_journal(root: Path) -> None:
    """Файл побайтно равен примеру из #5 до строки `## Журнал` включительно."""
    result = make_box(root).call("create_contact", EXAMPLE_ARGUMENTS)

    assert result.is_error is False
    assert names_in(root) == [EXAMPLE_FILE]
    assert text_of(root / EXAMPLE_FILE) == EXAMPLE_HEAD


def test_create_contact_with_name_only_writes_skeleton(root: Path) -> None:
    result = make_box(root).call("create_contact", {"name": NAME})

    assert result.is_error is False
    assert names_in(root) == [FILE]
    assert (
        text_of(root / FILE) == "# Иванов Пётр\n\n## Контактные данные\n\n## Факты\n\n## Журнал\n"
    )


@pytest.mark.parametrize(
    "arguments",
    [
        EXAMPLE_ARGUMENTS,
        {"name": NAME},
        {"name": NAME, "clarification": "юрист", "birthday": "14.03.1985"},
        {"name": NAME, "phones": "8 916 123 45 67; 112", "emails": "a@example.com, b@example.com"},
        {"name": NAME, "facts": ["Юрист.\n\n- Любит шахматы.", "* Живёт в Казани."]},
    ],
    ids=["example", "name_only", "clarification", "strings_for_arrays", "multiline_facts"],
)
def test_created_file_passes_format_check(root: Path, arguments: dict[str, Any]) -> None:
    result = make_box(root).call("create_contact", arguments)

    assert result.is_error is False
    (name,) = names_in(root)
    assert check_contact_format(name, text_of(root / name)) == []


@pytest.mark.parametrize(
    ("arguments", "created"),
    [
        (EXAMPLE_ARGUMENTS, EXAMPLE_FILE),
        ({"name": NAME, "clarification": "юрист"}, f"{NAME} (юрист).md"),
    ],
    ids=["plain", "with_clarification"],
)
def test_create_contact_result_names_relative_path(
    root: Path, arguments: dict[str, Any], created: str
) -> None:
    result = make_box(root).call("create_contact", arguments)

    assert result.is_error is False
    assert created in result.text
    assert str(root) not in result.text


def test_create_contact_orders_contact_data_by_kind_and_keeps_given_order(root: Path) -> None:
    """Телефоны, email, день рождения; внутри вида — порядок передачи, а не алфавит."""
    result = make_box(root).call(
        "create_contact",
        {
            "birthday": "1990-07-01",
            "emails": ["zoya@example.com", "anna@example.com"],
            "phones": ["+79161234567", "+74951112233 (домашний)", "112"],
            "name": NAME,
        },
    )

    assert result.is_error is False
    assert section_lines(text_of(root / FILE), "Контактные данные") == [
        "- телефон: +79161234567",
        "- телефон (домашний): +74951112233",
        "- телефон: 112",
        "- email: zoya@example.com",
        "- email: anna@example.com",
        "- день рождения: 1990-07-01",
    ]


def test_create_contact_writes_each_fact_as_list_line(root: Path) -> None:
    result = make_box(root).call(
        "create_contact", {"name": NAME, "facts": ["Юрист.", "Любит шахматы."]}
    )

    assert result.is_error is False
    assert section_lines(text_of(root / FILE), "Факты") == ["- Юрист.", "- Любит шахматы."]


def test_create_contact_trims_and_collapses_spaces_in_name(root: Path) -> None:
    result = make_box(root).call("create_contact", {"name": "  Иванов   Пётр  "})

    assert result.is_error is False
    assert names_in(root) == [FILE]
    assert text_of(root / FILE) == skeleton(NAME)


def test_create_contact_brings_nfd_name_to_nfc_in_heading_and_file_name(root: Path) -> None:
    decomposed = nfd(EXAMPLE_NAME)
    assert decomposed != EXAMPLE_NAME

    result = make_box(root).call("create_contact", {"name": decomposed})

    assert result.is_error is False
    assert names_in(root) == [EXAMPLE_FILE]
    assert text_of(root / EXAMPLE_FILE) == skeleton(EXAMPLE_NAME)


@pytest.mark.parametrize(
    "name",
    ["", "   ", "Иванов/Пётр", "../Иванов", ".Иванов"],
    ids=["empty", "spaces", "slash", "dotdot_slash", "leading_dot"],
)
def test_create_contact_rejects_bad_name_and_creates_nothing(
    tmp_path: Path, root: Path, name: str
) -> None:
    before = snapshot(tmp_path)

    result = make_box(root).call("create_contact", {"name": name})

    assert result.is_error is True
    assert snapshot(tmp_path) == before


@pytest.mark.parametrize("clarification", ["юрист", "(юрист)"], ids=["bare", "in_brackets"])
def test_create_contact_puts_clarification_into_file_name_only(
    root: Path, clarification: str
) -> None:
    """Уточнение — в имени файла в одних скобках; в заголовке только имя."""
    result = make_box(root).call("create_contact", {"name": NAME, "clarification": clarification})

    assert result.is_error is False
    assert names_in(root) == ["Иванов Пётр (юрист).md"]
    assert text_of(root / "Иванов Пётр (юрист).md") == skeleton(NAME)


def test_create_contact_rejects_clarification_with_slash(tmp_path: Path, root: Path) -> None:
    before = snapshot(tmp_path)

    result = make_box(root).call(
        "create_contact", {"name": NAME, "clarification": "юрист/нотариус"}
    )

    assert result.is_error is True
    assert snapshot(tmp_path) == before


def test_create_contact_normalizes_phones(root: Path) -> None:
    result = make_box(root).call(
        "create_contact",
        {"name": NAME, "phones": ["8 (916) 123-45-67", "+44 20 7946 0958", "765-43-21"]},
    )

    assert result.is_error is False
    assert section_lines(text_of(root / FILE), "Контактные данные") == [
        "- телефон: +79161234567",
        "- телефон: +442079460958",
        "- телефон: 7654321",
    ]


@pytest.mark.parametrize(
    "phone",
    [
        "рабочий: +7 495 765-43-21",
        "+7 495 765-43-21 (рабочий)",
        "телефон (рабочий): +7 495 765-43-21",
    ],
    ids=["label_before", "label_after", "as_in_file"],
)
def test_create_contact_reads_phone_label_in_three_notations(root: Path, phone: str) -> None:
    result = make_box(root).call("create_contact", {"name": NAME, "phones": [phone]})

    assert result.is_error is False
    assert section_lines(text_of(root / FILE), "Контактные данные") == [
        "- телефон (рабочий): +74957654321"
    ]


def test_create_contact_does_not_take_area_code_in_brackets_for_label(root: Path) -> None:
    result = make_box(root).call("create_contact", {"name": NAME, "phones": ["+7 (916) 123-45-67"]})

    assert result.is_error is False
    assert section_lines(text_of(root / FILE), "Контактные данные") == ["- телефон: +79161234567"]


@pytest.mark.parametrize(
    "phone",
    ["позвонить позже", "1234567890123456", "+7 916 123 45 67 89 01 23 4"],
    ids=["no_digits", "sixteen_digits", "eighteen_digits"],
)
def test_create_contact_rejects_bad_phone_with_its_value(root: Path, phone: str) -> None:
    """Плохой элемент рядом с хорошим: ошибка называет значение, файл не создан."""
    result = make_box(root).call(
        "create_contact", {"name": NAME, "phones": ["+7 916 123-45-67", phone]}
    )

    assert result.is_error is True
    assert phone in result.text
    assert names_in(root) == []


def test_create_contact_rejects_email_without_at_sign_with_its_value(root: Path) -> None:
    result = make_box(root).call(
        "create_contact", {"name": NAME, "emails": ["petr@example.com", "petr.example.com"]}
    )

    assert result.is_error is True
    assert "petr.example.com" in result.text
    assert names_in(root) == []


@pytest.mark.parametrize("birthday", ["1985-03-14", "14.03.1985"], ids=["iso", "dotted"])
def test_create_contact_writes_birthday_as_iso_date(root: Path, birthday: str) -> None:
    result = make_box(root).call("create_contact", {"name": NAME, "birthday": birthday})

    assert result.is_error is False
    assert section_lines(text_of(root / FILE), "Контактные данные") == [
        "- день рождения: 1985-03-14"
    ]


@pytest.mark.parametrize(
    "birthday",
    ["14 марта 1985", "1985/03/14", "1985-02-30", "30.02.1985"],
    ids=["words", "slashes", "iso_february_30", "dotted_february_30"],
)
def test_create_contact_rejects_bad_birthday_with_its_value(root: Path, birthday: str) -> None:
    result = make_box(root).call("create_contact", {"name": NAME, "birthday": birthday})

    assert result.is_error is True
    assert birthday in result.text
    assert names_in(root) == []


def test_create_contact_splits_facts_by_lines_and_does_not_double_markers(root: Path) -> None:
    """Каждая непустая строка каждого элемента — отдельный Факт; маркер `- ` или `* ` один."""
    result = make_box(root).call(
        "create_contact",
        {
            "name": NAME,
            "facts": [
                "Юрист.\n\nЛюбит шахматы.",
                "- Живёт в Казани.",
                "* Двое детей.\n- Вегетарианец.",
            ],
        },
    )

    assert result.is_error is False
    assert section_lines(text_of(root / FILE), "Факты") == [
        "- Юрист.",
        "- Любит шахматы.",
        "- Живёт в Казани.",
        "- Двое детей.",
        "- Вегетарианец.",
    ]


@pytest.mark.parametrize("separator", [",", ", ", ";", "; ", "\n"], ids=repr)
def test_create_contact_accepts_string_with_several_phones(root: Path, separator: str) -> None:
    result = make_box(root).call(
        "create_contact",
        {"name": NAME, "phones": f"+7 916 123-45-67{separator}рабочий: 8 495 765 43 21"},
    )

    assert result.is_error is False
    assert section_lines(text_of(root / FILE), "Контактные данные") == [
        "- телефон: +79161234567",
        "- телефон (рабочий): +74957654321",
    ]


@pytest.mark.parametrize("separator", [",", ", ", ";", "; ", "\n"], ids=repr)
def test_create_contact_accepts_string_with_several_emails(root: Path, separator: str) -> None:
    result = make_box(root).call(
        "create_contact",
        {"name": NAME, "emails": f"petr@example.com{separator}work@example.org"},
    )

    assert result.is_error is False
    assert section_lines(text_of(root / FILE), "Контактные данные") == [
        "- email: petr@example.com",
        "- email: work@example.org",
    ]


def test_create_contact_accepts_string_with_single_phone_and_single_email(root: Path) -> None:
    result = make_box(root).call(
        "create_contact",
        {"name": NAME, "phones": "+7 916 123-45-67", "emails": "petr@example.com"},
    )

    assert result.is_error is False
    assert section_lines(text_of(root / FILE), "Контактные данные") == [
        "- телефон: +79161234567",
        "- email: petr@example.com",
    ]


def test_create_contact_accepts_string_with_facts_one_per_line(root: Path) -> None:
    """Строку Фактов делят только переводы строк: запятые и точки с запятой — часть Факта."""
    result = make_box(root).call(
        "create_contact",
        {
            "name": NAME,
            "facts": (
                "Работает юристом в «Альфа-Право», корпоративные споры.\n"
                "\n"
                "Жена Анна; дети: Миша (2015) и Соня (2019).\n"
            ),
        },
    )

    assert result.is_error is False
    assert section_lines(text_of(root / FILE), "Факты") == [
        "- Работает юристом в «Альфа-Право», корпоративные споры.",
        "- Жена Анна; дети: Миша (2015) и Соня (2019).",
    ]


@pytest.mark.parametrize(
    ("parameter", "value", "section", "expected"),
    [
        ("phones", '["+7 916 123-45-67"]', "Контактные данные", ["- телефон: +79161234567"]),
        (
            "phones",
            '["+7 916 123-45-67", "8 495 765 43 21"]',
            "Контактные данные",
            ["- телефон: +79161234567", "- телефон: +74957654321"],
        ),
        (
            "emails",
            '["petr@example.com", "work@example.org"]',
            "Контактные данные",
            ["- email: petr@example.com", "- email: work@example.org"],
        ),
        (
            "facts",
            json.dumps(["Юрист, корпоративные споры.", "Любит шахматы."], ensure_ascii=False),
            "Факты",
            ["- Юрист, корпоративные споры.", "- Любит шахматы."],
        ),
    ],
    ids=["one_phone", "two_phones", "emails", "facts"],
)
def test_create_contact_accepts_string_with_json_array(
    root: Path, parameter: str, value: str, section: str, expected: list[str]
) -> None:
    result = make_box(root).call("create_contact", {"name": NAME, parameter: value})

    assert result.is_error is False
    assert section_lines(text_of(root / FILE), section) == expected


def test_create_contact_does_not_take_other_names_for_namesakes(root: Path) -> None:
    """Тёзка — только `<имя>.md` и `<имя> (…).md`; имя, которое лишь начинается так же, — нет."""
    write(root / EXAMPLE_FILE, EXAMPLE)
    write(root / "Иванова Петра.md", skeleton("Иванова Петра"))
    before = snapshot(root)

    result = make_box(root).call("create_contact", {"name": NAME})

    assert result.is_error is False
    assert snapshot(root) == {**before, FILE: skeleton(NAME).encode("utf-8")}


@pytest.mark.parametrize(
    "name", [NAME, "иванов пётр", "ИВАНОВ ПЁТР", nfd(NAME)], ids=["same", "lower", "upper", "nfd"]
)
def test_create_contact_without_clarification_lists_all_namesakes(root: Path, name: str) -> None:
    """Имя сравнивается без учёта регистра и формы Юникода; в каталоге ничего не меняется."""
    namesakes = [FILE, "Иванов Пётр (юрист).md", "ИВАНОВ ПЁТР (сосед).md"]
    for namesake in namesakes:
        write(root / namesake, skeleton(NAME))
    write(root / "Петров Иван.md", skeleton("Петров Иван"))
    before = snapshot(root)

    result = make_box(root).call("create_contact", {"name": name, "phones": ["112"]})

    assert result.is_error is True
    for namesake in namesakes:
        assert namesake in nfc(result.text)
    assert "Петров Иван.md" not in nfc(result.text)
    assert "clarification" in result.text
    assert snapshot(root) == before


def test_create_contact_finds_namesake_whose_file_name_is_in_nfd(root: Path) -> None:
    write(root / nfd(FILE), skeleton(NAME))
    before = snapshot(root)

    result = make_box(root).call("create_contact", {"name": NAME})

    assert result.is_error is True
    assert FILE in nfc(result.text)
    assert "clarification" in result.text
    assert snapshot(root) == before


def test_create_contact_with_new_clarification_is_created_next_to_namesake(root: Path) -> None:
    write(root / FILE, EXAMPLE)
    write(root / "Иванов Пётр (юрист).md", skeleton(NAME))
    before = snapshot(root)

    result = make_box(root).call("create_contact", {"name": NAME, "clarification": "сосед"})

    assert result.is_error is False
    assert snapshot(root) == {**before, "Иванов Пётр (сосед).md": skeleton(NAME).encode("utf-8")}


@pytest.mark.parametrize(
    ("name", "clarification"),
    [
        (NAME, "знакомый"),
        (NAME, "ЗНАКОМЫЙ"),
        (NAME, nfd("знакомый")),
        ("иванов пётр", "Знакомый"),
        (nfd(NAME), "знакомый"),
    ],
    ids=["same", "upper_clarification", "nfd_clarification", "lower_name", "nfd_name"],
)
def test_create_contact_with_taken_clarification_is_rejected_with_namesakes(
    root: Path, name: str, clarification: str
) -> None:
    """Такое же имя и уточнение без учёта регистра и формы Юникода: существующий файл цел."""
    namesakes = [FILE, "Иванов Пётр (знакомый).md"]
    write(root / FILE, skeleton(NAME))
    write(root / "Иванов Пётр (знакомый).md", EXAMPLE)
    before = snapshot(root)

    result = make_box(root).call("create_contact", {"name": name, "clarification": clarification})

    assert result.is_error is True
    for namesake in namesakes:
        assert namesake in nfc(result.text)
    assert snapshot(root) == before


def test_create_contact_leaves_no_temporary_files_after_success(root: Path) -> None:
    write(root / "Петров Иван.md", skeleton("Петров Иван"))

    result = make_box(root).call("create_contact", EXAMPLE_ARGUMENTS)

    assert result.is_error is False
    assert names_in(root) == sorted([EXAMPLE_FILE, "Петров Иван.md"])


@pytest.mark.parametrize(
    "arguments",
    [
        {"name": NAME},
        {"name": NAME, "clarification": "юрист"},
        {"name": "Сидоров Олег", "phones": ["нет номера"]},
        {"name": "Сидоров Олег", "emails": ["oleg.example.com"]},
        {"name": "Сидоров Олег", "birthday": "1985-02-30"},
        {"name": "Сидоров/Олег"},
    ],
    ids=["namesake", "taken_clarification", "bad_phone", "bad_email", "bad_birthday", "bad_name"],
)
def test_create_contact_leaves_no_temporary_files_after_rejection(
    root: Path, arguments: dict[str, Any]
) -> None:
    write(root / FILE, skeleton(NAME))
    write(root / "Иванов Пётр (юрист).md", skeleton(NAME))

    result = make_box(root).call("create_contact", arguments)

    assert result.is_error is True
    assert names_in(root) == ["Иванов Пётр (юрист).md", FILE]


def test_created_file_has_mode_644_under_umask_022(root: Path) -> None:
    previous = os.umask(0o022)
    try:
        result = make_box(root).call("create_contact", EXAMPLE_ARGUMENTS)
    finally:
        os.umask(previous)

    assert result.is_error is False
    assert stat.S_IMODE((root / EXAMPLE_FILE).stat().st_mode) == 0o644


# --- `add_journal_entry` -----------------------------------------------------------------------


def test_add_journal_entry_to_skeleton_writes_entry_under_journal(blank: Path) -> None:
    """Всё выше `## Журнал` побайтно то же; файл кончается одним переводом строки."""
    result = make_box(blank.parent).call(
        "add_journal_entry", {"path": FILE, "text": "Созвонились."}
    )

    assert result.is_error is False
    assert text_of(blank) == skeleton(NAME) + "### 2026-12-05\nСозвонились.\n"


def test_add_journal_entry_without_date_goes_on_top_of_example_journal(example: Path) -> None:
    """Хвост файла — как в тикете: новая запись, пустая строка, прежние записи без изменений."""
    result = make_box(example.parent).call(
        "add_journal_entry", {"path": EXAMPLE_FILE, "text": "Текст новой записи."}
    )

    assert result.is_error is False
    assert text_of(example) == (
        EXAMPLE_HEAD
        + "### 2026-12-05\n"
        + "Текст новой записи.\n"
        + "\n"
        + "### 2026-12-01\n"
        + "Созвонились, обсудили договор аренды. Обещал прислать шаблон.\n"
        + "\n"
        + "### 2026-10-12\n"
        + "Встретились на дне рождения Олега.\n"
    )


def test_add_journal_entry_asks_today_at_call_time(blank: Path) -> None:
    """Дата берётся в момент вызова, а не сборки реестра: вторая запись получает новую дату."""
    current = [date(2026, 12, 5)]
    box = Toolbox(contact_tools(blank.parent, today=lambda: current[0]))

    first = box.call("add_journal_entry", {"path": FILE, "text": "Первая."})
    current[0] = date(2026, 12, 6)
    second = box.call("add_journal_entry", {"path": FILE, "text": "Вторая."})

    assert first.is_error is False
    assert second.is_error is False
    assert text_of(blank) == (
        skeleton(NAME) + "### 2026-12-06\nВторая.\n\n### 2026-12-05\nПервая.\n"
    )


@pytest.mark.parametrize("entry_date", ["2026-11-01", "01.11.2026"], ids=["iso", "dotted"])
def test_add_journal_entry_writes_given_date_as_iso_heading(blank: Path, entry_date: str) -> None:
    result = make_box(blank.parent).call(
        "add_journal_entry", {"path": FILE, "text": "Созвонились.", "date": entry_date}
    )

    assert result.is_error is False
    assert text_of(blank) == skeleton(NAME) + "### 2026-11-01\nСозвонились.\n"


@pytest.mark.parametrize(
    "entry_date",
    ["вчера", "2026/11/01", "2026-13-01", "2026-02-30", "31.11.2026"],
    ids=["word", "slashes", "month_13", "iso_february_30", "dotted_november_31"],
)
def test_add_journal_entry_rejects_bad_date_with_its_value(example: Path, entry_date: str) -> None:
    before = snapshot(example.parent)

    result = make_box(example.parent).call(
        "add_journal_entry", {"path": EXAMPLE_FILE, "text": "Созвонились.", "date": entry_date}
    )

    assert result.is_error is True
    assert entry_date in result.text
    assert snapshot(example.parent) == before


@pytest.mark.parametrize(
    ("entry_date", "expected"),
    [
        (
            "2026-11-01",
            EXAMPLE_HEAD
            + ENTRY_DECEMBER
            + "\n### 2026-11-01\nЗадним числом.\n"
            + "\n"
            + ENTRY_OCTOBER,
        ),
        ("2026-01-01", EXAMPLE + "\n### 2026-01-01\nЗадним числом.\n"),
        (
            "2026-12-01",
            EXAMPLE_HEAD
            + "### 2026-12-01\nЗадним числом.\n"
            + "\n"
            + ENTRY_DECEMBER
            + "\n"
            + ENTRY_OCTOBER,
        ),
    ],
    ids=["between_entries", "oldest_goes_last", "same_date_goes_above"],
)
def test_add_journal_entry_is_placed_by_its_date(
    example: Path, entry_date: str, expected: str
) -> None:
    """Выше записей с той же или более ранней датой, ниже записей с более поздней."""
    result = make_box(example.parent).call(
        "add_journal_entry", {"path": EXAMPLE_FILE, "text": "Задним числом.", "date": entry_date}
    )

    assert result.is_error is False
    assert text_of(example) == expected


def test_add_journal_entry_keeps_line_breaks_and_trims_the_edges(blank: Path) -> None:
    result = make_box(blank.parent).call(
        "add_journal_entry",
        {"path": FILE, "text": "\n \n  Первая строка.\nВторая строка.\n\nПосле пустой.  \n\n"},
    )

    assert result.is_error is False
    assert text_of(blank) == (
        skeleton(NAME) + "### 2026-12-05\nПервая строка.\nВторая строка.\n\nПосле пустой.\n"
    )


@pytest.mark.parametrize("text", ["", "   ", "\n \n\t\n"], ids=["empty", "spaces", "blank_lines"])
def test_add_journal_entry_rejects_empty_text(example: Path, text: str) -> None:
    before = snapshot(example.parent)

    result = make_box(example.parent).call(
        "add_journal_entry", {"path": EXAMPLE_FILE, "text": text}
    )

    assert result.is_error is True
    assert snapshot(example.parent) == before


@pytest.mark.parametrize(
    ("text", "named"),
    [
        ("Обсудили.\n## Журнал\nПродолжение.", "Журнал"),
        ("Обсудили.\n### не дата\nИ ещё.", "### не дата"),
    ],
    ids=["section_heading", "heading_that_is_not_a_date"],
)
def test_add_journal_entry_rejects_text_that_breaks_format(
    example: Path, text: str, named: str
) -> None:
    """Ошибка перечисляет проблемы: в них название раздела-двойника или сам плохой заголовок."""
    before = snapshot(example.parent)

    result = make_box(example.parent).call(
        "add_journal_entry", {"path": EXAMPLE_FILE, "text": text}
    )

    assert result.is_error is True
    assert named in result.text
    assert snapshot(example.parent) == before


def test_add_journal_entry_to_file_without_journal_is_rejected_with_section_name(
    root: Path,
) -> None:
    write(root / EXAMPLE_FILE, without_section(EXAMPLE, "Журнал"))
    before = snapshot(root)

    result = make_box(root).call(
        "add_journal_entry", {"path": EXAMPLE_FILE, "text": "Созвонились."}
    )

    assert result.is_error is True
    assert "Журнал" in result.text
    assert snapshot(root) == before


def test_add_journal_entry_to_otherwise_broken_file_is_applied_with_warning(root: Path) -> None:
    """Раздела `## Факты` нет, «Журнал» есть: запись добавлена, проблема названа в результате."""
    broken_head = without_section(EXAMPLE_HEAD, "Факты")
    target = write(root / EXAMPLE_FILE, broken_head + ENTRY_DECEMBER + "\n" + ENTRY_OCTOBER)

    result = make_box(root).call(
        "add_journal_entry", {"path": EXAMPLE_FILE, "text": "Созвонились."}
    )

    assert result.is_error is False
    assert "Факты" in result.text
    assert text_of(target) == (
        broken_head
        + "### 2026-12-05\nСозвонились.\n"
        + "\n"
        + ENTRY_DECEMBER
        + "\n"
        + ENTRY_OCTOBER
    )


def test_add_journal_entry_to_file_without_final_newline_keeps_entry_on_own_lines(
    root: Path,
) -> None:
    target = write(root / FILE, skeleton(NAME).removesuffix("\n"))

    result = make_box(root).call("add_journal_entry", {"path": FILE, "text": "Созвонились."})

    assert result.is_error is False
    text = text_of(target)
    assert text.splitlines()[-3:] == ["## Журнал", "### 2026-12-05", "Созвонились."]
    assert check_contact_format(FILE, text) == []


@pytest.mark.parametrize(
    ("arguments", "written"),
    [({}, "2026-12-05"), ({"date": "2026-11-01"}, "2026-11-01")],
    ids=["today", "given_date"],
)
def test_add_journal_entry_result_names_relative_path_and_date(
    root: Path, arguments: dict[str, str], written: str
) -> None:
    write(root / "люди" / FILE, skeleton(NAME))

    result = make_box(root).call(
        "add_journal_entry", {"path": f"люди/{FILE}", "text": "Созвонились.", **arguments}
    )

    assert result.is_error is False
    assert f"люди/{FILE}" in result.text
    assert str(root) not in result.text
    assert written in result.text


def test_add_journal_entry_to_missing_file_is_rejected_and_creates_nothing(root: Path) -> None:
    result = make_box(root).call("add_journal_entry", {"path": FILE, "text": "Созвонились."})

    assert result.is_error is True
    assert names_in(root) == []


@pytest.mark.parametrize("path", ["архив", "."], ids=["folder", "root"])
def test_add_journal_entry_to_folder_is_rejected(root: Path, path: str) -> None:
    write(root / "архив" / FILE, skeleton(NAME))
    before = snapshot(root)

    result = make_box(root).call("add_journal_entry", {"path": path, "text": "Созвонились."})

    assert result.is_error is True
    assert snapshot(root) == before


@pytest.mark.parametrize("kind", OUTSIDE_KINDS)
def test_add_journal_entry_does_not_touch_file_outside_root(
    root: Path, outside: Path, kind: str
) -> None:
    """Файл снаружи — цельный Контакт: отказать можно только из-за пути."""
    result = make_box(root).call(
        "add_journal_entry", {"path": path_to_outside(kind, outside), "text": "Созвонились."}
    )

    assert result.is_error is True
    assert text_of(outside) == skeleton("Чужой")
    assert names_in(outside.parent) == ["Чужой.md"]


def test_add_journal_entry_accepts_absolute_path_inside_root(blank: Path) -> None:
    result = make_box(blank.parent).call(
        "add_journal_entry", {"path": str(blank), "text": "Созвонились."}
    )

    assert result.is_error is False
    assert text_of(blank) == skeleton(NAME) + "### 2026-12-05\nСозвонились.\n"


@pytest.mark.parametrize("mode", [0o640, 0o600], ids=["640", "600"])
def test_add_journal_entry_keeps_mode_and_leaves_no_temporary_files_after_success(
    example: Path, mode: int
) -> None:
    write(example.parent / FILE, skeleton(NAME))
    example.chmod(mode)

    result = make_box(example.parent).call(
        "add_journal_entry", {"path": EXAMPLE_FILE, "text": "Созвонились."}
    )

    assert result.is_error is False
    assert "### 2026-12-05\nСозвонились.\n" in text_of(example)
    assert names_in(example.parent) == sorted([EXAMPLE_FILE, FILE])
    assert stat.S_IMODE(example.stat().st_mode) == mode


@pytest.mark.parametrize(
    "arguments",
    [{"text": "  "}, {"text": "Созвонились.", "date": "вчера"}, {"text": "Итог.\n### не дата"}],
    ids=["empty_text", "bad_date", "text_breaks_format"],
)
def test_add_journal_entry_keeps_mode_and_leaves_no_temporary_files_after_rejection(
    example: Path, arguments: dict[str, str]
) -> None:
    write(example.parent / FILE, skeleton(NAME))
    example.chmod(0o640)

    result = make_box(example.parent).call("add_journal_entry", {"path": EXAMPLE_FILE, **arguments})

    assert result.is_error is True
    assert text_of(example) == EXAMPLE
    assert names_in(example.parent) == sorted([EXAMPLE_FILE, FILE])
    assert stat.S_IMODE(example.stat().st_mode) == 0o640


# --- `delete_contact` --------------------------------------------------------------------------


def test_delete_contact_removes_only_that_file_and_names_its_relative_path(example: Path) -> None:
    root = example.parent
    write(root / FILE, skeleton(NAME))
    write(root / "заметки" / "список.txt", "позвонить Иванову\n")
    write(root / ".скрытый", "служебное\n")
    before = snapshot(root)

    result = make_box(root).call("delete_contact", {"path": EXAMPLE_FILE})

    assert result.is_error is False
    assert EXAMPLE_FILE in result.text
    assert str(root) not in result.text
    remaining = dict(before)
    del remaining[EXAMPLE_FILE]
    assert snapshot(root) == remaining


def test_delete_contact_removes_markdown_file_with_broken_format(root: Path) -> None:
    write(root / "Сломанный.md", "просто текст без заголовка и разделов\n")
    write(root / FILE, skeleton(NAME))

    result = make_box(root).call("delete_contact", {"path": "Сломанный.md"})

    assert result.is_error is False
    assert names_in(root) == [FILE]


def test_delete_contact_accepts_absolute_path_inside_root(example: Path) -> None:
    write(example.parent / FILE, skeleton(NAME))

    result = make_box(example.parent).call("delete_contact", {"path": str(example)})

    assert result.is_error is False
    assert names_in(example.parent) == [FILE]


def test_delete_contact_of_missing_file_is_rejected(blank: Path) -> None:
    before = snapshot(blank.parent)

    result = make_box(blank.parent).call("delete_contact", {"path": "Никто.md"})

    assert result.is_error is True
    assert snapshot(blank.parent) == before


@pytest.mark.parametrize("path", ["архив", "каталог.md", "."], ids=["folder", "folder_md", "root"])
def test_delete_contact_of_folder_is_rejected_and_deletes_nothing(root: Path, path: str) -> None:
    write(root / FILE, skeleton(NAME))
    write(root / "архив" / "Петров Иван.md", skeleton("Петров Иван"))
    write(root / "каталог.md" / "Сидоров Олег.md", skeleton("Сидоров Олег"))
    (root / "пустой.md").mkdir()
    before = snapshot(root)

    result = make_box(root).call("delete_contact", {"path": path})

    assert result.is_error is True
    assert snapshot(root) == before


def test_delete_contact_of_empty_folder_with_markdown_name_is_rejected(root: Path) -> None:
    (root / "пустой.md").mkdir()

    result = make_box(root).call("delete_contact", {"path": "пустой.md"})

    assert result.is_error is True
    assert (root / "пустой.md").is_dir()


@pytest.mark.parametrize("path", ["notes.txt", "README", "заметки/список.txt"])
def test_delete_contact_of_file_that_is_not_markdown_is_rejected(root: Path, path: str) -> None:
    write(root / path, "позвонить Иванову\n")
    before = snapshot(root)

    result = make_box(root).call("delete_contact", {"path": path})

    assert result.is_error is True
    assert snapshot(root) == before


@pytest.mark.parametrize("path", [".git/config", ".git/x.md", ".скрытый.md"])
def test_delete_contact_of_path_with_dot_name_is_rejected(root: Path, path: str) -> None:
    """Файл — цельный Контакт: отказать можно только из-за имени с точкой в начале."""
    write(root / path, skeleton(NAME))
    before = snapshot(root)

    result = make_box(root).call("delete_contact", {"path": path})

    assert result.is_error is True
    assert snapshot(root) == before


@pytest.mark.parametrize("kind", OUTSIDE_KINDS)
def test_delete_contact_does_not_delete_file_outside_root(
    root: Path, outside: Path, kind: str
) -> None:
    result = make_box(root).call("delete_contact", {"path": path_to_outside(kind, outside)})

    assert result.is_error is True
    assert names_in(outside.parent) == ["Чужой.md"]
    assert text_of(outside) == skeleton("Чужой")


# --- текст о формате Базы (`BASE_INSTRUCTIONS`) ------------------------------------------------


def test_base_instructions_is_short_russian_text() -> None:
    assert isinstance(BASE_INSTRUCTIONS, str)
    assert BASE_INSTRUCTIONS.strip() != ""
    assert len(BASE_INSTRUCTIONS) <= 3000
    assert re.search("[а-яё]", BASE_INSTRUCTIONS)


@pytest.mark.parametrize("section", SECTIONS)
def test_base_instructions_names_each_section(section: str) -> None:
    assert section in BASE_INSTRUCTIONS


def test_base_instructions_has_exactly_one_fenced_example_of_intact_contact() -> None:
    """Блок один, проходит проверку формата, в нём есть телефон `+7XXXXXXXXXX` и запись журнала."""
    blocks = fenced_blocks(BASE_INSTRUCTIONS)

    assert len(blocks) == 1
    (block,) = blocks
    assert check_contact_format("пример.md", block) == []
    assert re.search(r"\+7\d{10}(?!\d)", block)
    journal = block[block.index("## Журнал\n") :]
    assert re.search(r"^### \d{4}-\d{2}-\d{2}\s*$", journal, flags=re.MULTILINE)


@pytest.mark.parametrize("name", TOOL_NAMES)
def test_base_instructions_names_each_tool(name: str) -> None:
    """Имя стоит отдельным словом, а не частью другого."""
    assert re.search(rf"(?<![A-Za-z0-9_]){name}(?![A-Za-z0-9_])", BASE_INSTRUCTIONS)
