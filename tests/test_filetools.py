"""Приёмочные тесты файловых tools (`read`, `grep`, `glob`, `edit`) — тикет #7.

Tools вызываются так, как их вызовет модель: `Toolbox(file_tools(root, ...)).call(имя, аргументы)`.
Тексты для модели проверяются по фактам (путь, номер строки, число, `offset=<N>`), а не по
формулировкам. Каждый тест работает только внутри `tmp_path`.
"""

from __future__ import annotations

import re
import stat
import unicodedata
from pathlib import Path
from typing import Any, Literal

import pytest

# isort: split — иначе ruff сортирует эти импорты по-разному до и после появления модуля.
from local_agents.filetools import FormatCheck, file_tools
from local_agents.toolkit import Toolbox, ToolResult

# Содержимое файла вне корня: по нему видно, что файл снаружи прочитан.
SECRET = "classified-payload-7391"

# Параметры tools из таблицы тикета: имя -> (типы параметров, обязательные параметры).
TICKET_TABLE: dict[str, tuple[dict[str, str], set[str]]] = {
    "read": ({"path": "string", "offset": "integer", "limit": "integer"}, {"path"}),
    "grep": (
        {"pattern": "string", "path": "string", "glob": "string", "ignore_case": "boolean"},
        {"pattern"},
    ),
    "glob": ({"pattern": "string", "path": "string"}, {"pattern"}),
    "edit": (
        {"path": "string", "old_string": "string", "new_string": "string"},
        {"path", "old_string", "new_string"},
    ),
}

# Небольшая База: два Контакта и файл заметок.
IVANOV = "# Иванов Иван\nтелефон: +7 (916) 123-45-67\nemail: ivanov@example.com\n"
PETROVA = "# Петрова Анна\nтелефон: +7 (903) 765-43-21\nHello from Anna\n"
TODO = "позвонить: Иванов\nsee [abc for details\n"

# Проблемы формата, которые возвращает тестовый `check`.
PROBLEMS = ["E101 heading lost", "E202 phone malformed"]
BAD_MARK = "<<bad>>"

# Формы нормализации Юникода, между которыми поиски не должны видеть разницы.
Form = Literal["NFC", "NFD"]

OFFSET_IN_MARKER = re.compile(r"offset=(\d+)")
GREP_MATCH_LINE = re.compile(r"^[^\s:\[][^:]*:\d+:")


# --- помощники ---------------------------------------------------------------------------------


def make_box(
    root: Path | str,
    *,
    max_result_chars: int | None = None,
    check: FormatCheck | None = None,
) -> Toolbox:
    """Исполнитель с четырьмя файловыми tools; без `max_result_chars` — потолок по умолчанию."""
    if max_result_chars is None:
        return Toolbox(file_tools(root, check=check))
    return Toolbox(file_tools(root, max_result_chars=max_result_chars, check=check))


def write(root: Path, relative: str, text: str) -> Path:
    """Создаёт файл в UTF-8 вместе с каталогами и возвращает путь к нему."""
    path = root / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(text.encode("utf-8"))
    return path


def tree(directory: Path) -> list[str]:
    """Все файлы и каталоги внутри `directory`, включая скрытые."""
    return sorted(path.relative_to(directory).as_posix() for path in directory.rglob("*"))


def split_read(text: str) -> tuple[str, int | None]:
    """Делит результат `read` на текст до пометки и `offset` из пометки.

    Пометка — последняя строка результата, которая начинается с `[` и содержит `offset=<N>`.
    Если пометки нет, весь текст — содержимое файла, а `offset` равен `None`.
    """
    lines = text.splitlines()
    if lines and lines[-1].startswith("["):
        found = OFFSET_IN_MARKER.search(lines[-1])
        if found:
            return text[: text.rindex(lines[-1])], int(found.group(1))
    return text, None


def grep_matches(result: ToolResult) -> list[str]:
    """Строки результата `grep` вида `путь:номер строки:текст`, отсортированные."""
    return sorted(line for line in result.text.splitlines() if GREP_MATCH_LINE.match(line))


def numbers_in(lines: list[str]) -> set[int]:
    """Все целые числа, которые встречаются в строках."""
    return {int(number) for line in lines for number in re.findall(r"\d+", line)}


def flag_bad_mark(path: str, text: str) -> list[str]:
    """Тестовый `check`: формат сломан, если в тексте есть `BAD_MARK`; путь не важен."""
    return list(PROBLEMS) if BAD_MARK in text else []


# --- фикстуры ----------------------------------------------------------------------------------


@pytest.fixture
def root(tmp_path: Path) -> Path:
    """Пустой корневой каталог для tools."""
    directory = tmp_path / "root"
    directory.mkdir()
    return directory


@pytest.fixture
def base(root: Path) -> Path:
    """Корень с небольшой Базой: два Контакта и заметки."""
    write(root, "people/ivanov.md", IVANOV)
    write(root, "people/petrova.md", PETROVA)
    write(root, "notes/todo.txt", TODO)
    return root


@pytest.fixture
def outside(tmp_path: Path, root: Path) -> Path:
    """Каталог рядом с корнем и два симлинка из корня наружу: на файл и на каталог."""
    directory = tmp_path / "outside"
    directory.mkdir()
    write(directory, "private.md", f"{SECRET} marker\n")
    write(root, "people/ivanov.md", IVANOV)
    (root / "link_file.md").symlink_to(directory / "private.md")
    (root / "link_dir").symlink_to(directory, target_is_directory=True)
    return directory


# --- общее для файловых tools ------------------------------------------------------------------


def test_file_tools_returns_exactly_four_tools_with_descriptions_and_required_parameters(
    root: Path,
) -> None:
    tools = file_tools(root)

    assert len(tools) == 4
    assert sorted(tool.name for tool in tools) == ["edit", "glob", "grep", "read"]
    for tool in tools:
        assert tool.description.strip() != ""
        assert tool.parameters["type"] == "object"
        assert set(tool.parameters["required"]) == TICKET_TABLE[tool.name][1]


def test_file_tools_parameters_match_ticket_table(root: Path) -> None:
    """Имена и типы параметров — как в таблице «Параметры tools, как их видит модель»."""
    for tool in file_tools(root):
        properties = tool.parameters["properties"]
        types = {name: spec["type"] for name, spec in properties.items()}
        assert types == TICKET_TABLE[tool.name][0]


def test_root_may_be_given_as_string(root: Path) -> None:
    write(root, "people/ivanov.md", IVANOV)

    result = make_box(str(root)).call("read", {"path": "people/ivanov.md"})

    assert result.is_error is False
    assert result.text == IVANOV


@pytest.mark.parametrize("absolute", [False, True], ids=["relative", "absolute_inside_root"])
def test_path_inside_root_works_for_every_tool(base: Path, absolute: bool) -> None:
    box = make_box(base)
    file_path = str(base / "people/ivanov.md") if absolute else "people/ivanov.md"
    dir_path = str(base / "people") if absolute else "people"

    read = box.call("read", {"path": file_path})
    assert read.is_error is False
    assert read.text == IVANOV

    grep = box.call("grep", {"pattern": "телефон", "path": dir_path})
    assert grep.is_error is False
    assert grep_matches(grep) == [
        "people/ivanov.md:2:телефон: +7 (916) 123-45-67",
        "people/petrova.md:2:телефон: +7 (903) 765-43-21",
    ]

    globbed = box.call("glob", {"pattern": "*.md", "path": dir_path})
    assert globbed.is_error is False
    assert globbed.text.splitlines() == ["people/ivanov.md", "people/petrova.md"]

    edit = box.call(
        "edit", {"path": file_path, "old_string": "example.com", "new_string": "example.org"}
    )
    assert edit.is_error is False
    edited = IVANOV.replace("example.com", "example.org")
    assert (base / "people/ivanov.md").read_bytes() == edited.encode("utf-8")


OUTSIDE_TARGETS = {
    "dotdot_to_file": "../outside/private.md",
    "dotdot_to_dir": "../outside",
    "absolute_file": "{outside}/private.md",
    "absolute_dir": "{outside}",
    "symlink_to_file": "link_file.md",
    "file_through_symlink_to_dir": "link_dir/private.md",
    "symlink_to_dir": "link_dir",
}


def arguments_for(tool: str, path: str) -> dict[str, Any]:
    """Аргументы tool, которые при успехе прочитали бы или изменили файл по этому пути."""
    if tool == "read":
        return {"path": path}
    if tool == "grep":
        return {"pattern": "payload", "path": path}
    if tool == "glob":
        return {"pattern": "*.md", "path": path}
    return {"path": path, "old_string": "classified", "new_string": "public"}


@pytest.mark.parametrize("target", sorted(OUTSIDE_TARGETS))
@pytest.mark.parametrize("tool", ["read", "grep", "glob", "edit"])
def test_path_outside_root_is_error_for_every_tool(
    root: Path, outside: Path, tool: str, target: str
) -> None:
    path = OUTSIDE_TARGETS[target].format(outside=outside)
    private = outside / "private.md"
    before = private.read_bytes()

    result = make_box(root).call(tool, arguments_for(tool, path))

    assert result.is_error is True
    # Файл снаружи не прочитан: его содержимого нет в ответе.
    assert SECRET not in result.text
    # Файл снаружи не изменён, рядом с ним ничего не появилось.
    assert private.read_bytes() == before
    assert tree(outside) == ["private.md"]


def test_output_paths_are_relative_to_root_with_forward_slashes(root: Path) -> None:
    write(root, "people/archive/old.md", "needle here\n")
    box = make_box(root)
    scopes: list[dict[str, Any]] = [{}, {"path": "people"}, {"path": str(root / "people")}]

    for scope in scopes:
        grep = box.call("grep", {"pattern": "needle", **scope})
        assert grep.is_error is False
        assert grep_matches(grep) == ["people/archive/old.md:1:needle here"]
        assert str(root) not in grep.text

        globbed = box.call("glob", {"pattern": "*.md", **scope})
        assert globbed.is_error is False
        assert globbed.text.splitlines() == ["people/archive/old.md"]


def test_edit_result_names_relative_path_even_for_absolute_input(root: Path) -> None:
    target = write(root, "people/archive/old.md", "needle here\n")

    result = make_box(root).call(
        "edit", {"path": str(target), "old_string": "needle", "new_string": "thread"}
    )

    assert result.is_error is False
    assert "people/archive/old.md" in result.text
    assert str(root) not in result.text


def test_searches_skip_files_and_directories_starting_with_dot(root: Path) -> None:
    write(root, "visible.md", "needle\n")
    write(root, "notes/seen.md", "needle\n")
    write(root, ".hidden.md", "needle\n")
    write(root, ".git/config.md", "needle\n")
    write(root, "notes/.draft.md", "needle\n")
    write(root, "notes/.cache/deep.md", "needle\n")
    box = make_box(root)

    grep = box.call("grep", {"pattern": "needle"})
    globbed = box.call("glob", {"pattern": "*.md"})

    assert grep.is_error is False
    assert grep_matches(grep) == ["notes/seen.md:1:needle", "visible.md:1:needle"]
    assert globbed.is_error is False
    assert globbed.text.splitlines() == ["notes/seen.md", "visible.md"]


# --- read --------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "content",
    [IVANOV, "первая строка\n\nтретья строка без перевода в конце"],
    ids=["trailing_newline", "no_trailing_newline"],
)
def test_read_returns_whole_file_that_fits(root: Path, content: str) -> None:
    write(root, "people/ivanov.md", content)

    result = make_box(root).call("read", {"path": "people/ivanov.md"})

    assert result.is_error is False
    assert result.text == content


def test_read_ceiling_counts_characters_not_bytes(root: Path) -> None:
    """Потолок называется `max_result_chars`: 180 кириллических символов (356 байт) помещаются."""
    content = ("я" * 44 + "\n") * 4
    assert len(content) == 180
    assert len(content.encode("utf-8")) > 200
    write(root, "cyrillic.md", content)

    result = make_box(root, max_result_chars=200).call("read", {"path": "cyrillic.md"})

    assert result.is_error is False
    assert result.text == content


@pytest.mark.parametrize(
    ("arguments", "expected"),
    [
        ({"offset": 3, "limit": 2}, ["line 3", "line 4"]),
        ({"offset": 1, "limit": 1}, ["line 1"]),
        ({"limit": 2}, ["line 1", "line 2"]),
        ({"offset": 9}, ["line 9", "line 10"]),
        ({"offset": 10, "limit": 5}, ["line 10"]),
        ({"offset": "3", "limit": "2"}, ["line 3", "line 4"]),
    ],
    ids=["offset_and_limit", "first_line", "limit_only", "offset_only", "last_line", "strings"],
)
def test_read_offset_and_limit_select_lines_counting_from_one(
    root: Path, arguments: dict[str, Any], expected: list[str]
) -> None:
    write(root, "lines.md", "".join(f"line {number}\n" for number in range(1, 11)))

    result = make_box(root).call("read", {"path": "lines.md", **arguments})

    assert result.is_error is False
    # Строки файла не начинаются с `[`, так что возможная пометка в сравнение не попадает.
    shown = [line for line in result.text.splitlines() if not line.startswith("[")]
    assert shown == expected


def test_read_offset_past_end_is_error_with_line_count(root: Path) -> None:
    write(root, "lines.md", "".join(f"entry {'x' * number}\n" for number in range(13)))

    result = make_box(root).call("read", {"path": "lines.md", "offset": 500})

    assert result.is_error is True
    assert 13 in numbers_in([result.text])


def test_read_missing_file_is_error(root: Path) -> None:
    write(root, "people/ivanov.md", IVANOV)

    result = make_box(root).call("read", {"path": "people/nobody.md"})

    assert result.is_error is True
    assert not (root / "people/nobody.md").exists()


def test_read_directory_is_error_that_suggests_glob(base: Path) -> None:
    result = make_box(base).call("read", {"path": "people"})

    assert result.is_error is True
    assert "glob" in result.text.lower()


def test_read_non_utf8_file_is_error(root: Path) -> None:
    (root / "legacy.txt").write_bytes("привет, мир\n".encode("cp1251"))

    result = make_box(root).call("read", {"path": "legacy.txt"})

    assert result.is_error is True


def test_read_truncates_at_line_boundary_and_marker_gives_next_offset(root: Path) -> None:
    file_lines = [f"row {number:03d} {'x' * 20}" for number in range(1, 101)]
    write(root, "big.md", "\n".join(file_lines) + "\n")

    result = make_box(root, max_result_chars=250).call("read", {"path": "big.md"})

    assert result.is_error is False
    result_lines = result.text.splitlines()
    marker = result_lines[-1]
    assert marker.startswith("[")
    shown = result_lines[:-1]
    # Обрезано по границе строки: до пометки — целые строки файла с самого начала.
    assert 1 <= len(shown) < len(file_lines)
    assert shown == file_lines[: len(shown)]
    found = OFFSET_IN_MARKER.search(marker)
    assert found is not None
    assert int(found.group(1)) == len(shown) + 1
    assert len(result.text[: result.text.rindex(marker)]) <= 250


def test_read_default_ceiling_is_12000_chars(root: Path) -> None:
    fits = "".join(f"row {number:04d} {'x' * 30}\n" for number in range(250))
    too_big = "".join(f"row {number:04d} {'x' * 30}\n" for number in range(400))
    assert len(fits) == 10_000
    assert len(too_big) == 16_000
    write(root, "fits.md", fits)
    write(root, "too_big.md", too_big)
    box = Toolbox(file_tools(root))

    whole = box.call("read", {"path": "fits.md"})
    cut = box.call("read", {"path": "too_big.md"})

    assert whole.is_error is False
    assert whole.text == fits
    assert cut.is_error is False
    body, next_offset = split_read(cut.text)
    assert next_offset is not None
    assert len(body) <= 12_000
    assert body.splitlines() == too_big.splitlines()[: next_offset - 1]


def test_read_in_parts_by_markers_restores_file_without_lost_or_repeated_lines(
    root: Path,
) -> None:
    file_lines = [
        "" if number % 7 == 0 else f"запись {number:03d} " + "ю" * (number % 40)
        for number in range(1, 121)
    ]
    assert file_lines[-1] != ""
    write(root, "journal.md", "\n".join(file_lines) + "\n")
    box = make_box(root, max_result_chars=300)

    collected: list[str] = []
    arguments: dict[str, Any] = {"path": "journal.md"}
    position = 1
    finished = False
    for _ in range(len(file_lines) + 1):
        result = box.call("read", arguments)
        assert result.is_error is False
        body, next_offset = split_read(result.text)
        assert len(body) <= 300
        part = body.splitlines()
        collected.extend(part)
        if next_offset is None:
            finished = True
            break
        # Пометка называет номер строки, следующей за последней показанной.
        assert part != []
        assert next_offset == position + len(part)
        position = next_offset
        arguments = {"path": "journal.md", "offset": next_offset}

    assert finished, "чтение по пометкам не дошло до конца файла"
    assert collected == file_lines


def test_read_returns_overlong_line_truncated_and_continues_with_next_line(root: Path) -> None:
    long_line = "".join(f"{number:04d}" for number in range(500))
    assert len(long_line) == 2000
    write(root, "long.md", f"short one\n{long_line}\nshort three\n")
    box = make_box(root, max_result_chars=200)

    result = box.call("read", {"path": "long.md", "offset": 2})

    assert result.is_error is False
    body, next_offset = split_read(result.text)
    # Строка возвращена обрезанной: её начало есть, целиком её нет, потолок соблюдён.
    assert body.startswith(long_line[:20])
    assert long_line not in result.text
    assert len(body) <= 200
    # Чтение продолжается со следующей строки, и в этот результат она не попала.
    assert next_offset == 3
    assert "short three" not in result.text

    rest = box.call("read", {"path": "long.md", "offset": 3})
    assert rest.is_error is False
    rest_body, rest_offset = split_read(rest.text)
    assert rest_body.splitlines() == ["short three"]
    assert rest_offset is None


def test_read_in_parts_passes_over_overlong_line(root: Path) -> None:
    long_line = "".join(f"{number:04d}" for number in range(500))
    write(root, "long.md", f"short one\n{long_line}\nshort three\n")
    box = make_box(root, max_result_chars=200)

    collected: list[str] = []
    arguments: dict[str, Any] = {"path": "long.md"}
    finished = False
    for _ in range(5):
        result = box.call("read", arguments)
        assert result.is_error is False
        body, next_offset = split_read(result.text)
        collected.extend(body.splitlines())
        if next_offset is None:
            finished = True
            break
        arguments = {"path": "long.md", "offset": next_offset}

    assert finished, "чтение по пометкам не дошло до конца файла"
    assert len(collected) == 3
    assert collected[0] == "short one"
    assert collected[1].startswith(long_line[:20])
    assert len(collected[1]) < len(long_line)
    assert collected[2] == "short three"


def test_read_marker_tells_that_overlong_line_was_cut(root: Path) -> None:
    """Пометка об обрезанной строке отличается от обычной пометки с тем же `offset`.

    Формулировка не закреплена, поэтому проверяется необходимое условие: один и тот же файл из
    трёх строк читается с `offset=2` дважды. В первый раз вторая строка помещается, а третья нет;
    во второй раз вторая строка сама длиннее потолка. Обе пометки ведут на `offset=3`, и если
    они совпадают дословно, то об обрезанной строке пометка ничего не сказала.
    """
    box = make_box(root, max_result_chars=200)

    write(root, "doc.md", f"short one\n{'m' * 40}\n{'n' * 190}\n")
    plain = box.call("read", {"path": "doc.md", "offset": 2})
    write(root, "doc.md", f"short one\n{'m' * 2000}\n{'n' * 190}\n")
    cut = box.call("read", {"path": "doc.md", "offset": 2})

    assert plain.is_error is False
    assert cut.is_error is False
    plain_body, plain_offset = split_read(plain.text)
    assert plain_body.splitlines() == ["m" * 40]
    assert plain_offset == 3
    assert split_read(cut.text)[1] == 3
    plain_marker = plain.text.splitlines()[-1]
    cut_marker = cut.text.splitlines()[-1]
    assert cut_marker.startswith("[")
    assert cut_marker != plain_marker


# --- grep --------------------------------------------------------------------------------------


def test_grep_reports_matches_as_path_line_number_text(base: Path) -> None:
    result = make_box(base).call("grep", {"pattern": "телефон"})

    assert result.is_error is False
    assert grep_matches(result) == [
        "people/ivanov.md:2:телефон: +7 (916) 123-45-67",
        "people/petrova.md:2:телефон: +7 (903) 765-43-21",
    ]
    assert "notes/todo.txt" not in result.text


@pytest.mark.parametrize(
    ("pattern", "expected"),
    [
        (
            r"\d{3}-\d{2}-\d{2}",
            [
                "people/ivanov.md:2:телефон: +7 (916) 123-45-67",
                "people/petrova.md:2:телефон: +7 (903) 765-43-21",
            ],
        ),
        (r"^# \w+ Анна$", ["people/petrova.md:1:# Петрова Анна"]),
        (r"example\.(com|org)$", ["people/ivanov.md:3:email: ivanov@example.com"]),
    ],
    ids=["quantifiers", "anchors_and_classes", "alternation"],
)
def test_grep_pattern_is_regular_expression(base: Path, pattern: str, expected: list[str]) -> None:
    result = make_box(base).call("grep", {"pattern": pattern})

    assert result.is_error is False
    assert grep_matches(result) == expected


@pytest.mark.parametrize(
    ("pattern", "expected"),
    [
        ("+7 (916)", ["people/ivanov.md:2:телефон: +7 (916) 123-45-67"]),
        ("(916", ["people/ivanov.md:2:телефон: +7 (916) 123-45-67"]),
        ("[abc", ["notes/todo.txt:2:see [abc for details"]),
    ],
    ids=["phone_prefix", "unbalanced_parenthesis", "unclosed_bracket"],
)
def test_grep_searches_invalid_regex_as_plain_text(
    base: Path, pattern: str, expected: list[str]
) -> None:
    result = make_box(base).call("grep", {"pattern": pattern})

    assert result.is_error is False
    assert grep_matches(result) == expected


@pytest.mark.parametrize(
    ("pattern", "expected"),
    [
        ("иванов", ["notes/todo.txt:1:позвонить: Иванов", "people/ivanov.md:1:# Иванов Иван"]),
        ("ИВАНОВ", ["notes/todo.txt:1:позвонить: Иванов", "people/ivanov.md:1:# Иванов Иван"]),
        ("hello", ["people/petrova.md:3:Hello from Anna"]),
    ],
    ids=["cyrillic_lower", "cyrillic_upper", "latin"],
)
def test_grep_ignores_case_by_default(base: Path, pattern: str, expected: list[str]) -> None:
    result = make_box(base).call("grep", {"pattern": pattern})

    assert result.is_error is False
    assert grep_matches(result) == expected


@pytest.mark.parametrize(
    ("pattern", "expected"),
    [
        ("иванов", []),
        ("Иванов", ["notes/todo.txt:1:позвонить: Иванов", "people/ivanov.md:1:# Иванов Иван"]),
        ("hello", []),
        ("Hello", ["people/petrova.md:3:Hello from Anna"]),
    ],
    ids=["cyrillic_wrong_case", "cyrillic_exact", "latin_wrong_case", "latin_exact"],
)
def test_grep_ignore_case_false_makes_search_case_sensitive(
    base: Path, pattern: str, expected: list[str]
) -> None:
    result = make_box(base).call("grep", {"pattern": pattern, "ignore_case": False})

    assert result.is_error is False
    assert grep_matches(result) == expected


@pytest.mark.parametrize(
    ("path", "expected"),
    [
        ("people", ["people/ivanov.md:1:# Иванов Иван"]),
        ("notes", ["notes/todo.txt:1:позвонить: Иванов"]),
        ("people/ivanov.md", ["people/ivanov.md:1:# Иванов Иван"]),
        ("notes/todo.txt", ["notes/todo.txt:1:позвонить: Иванов"]),
        ("people/petrova.md", []),
    ],
    ids=["directory", "other_directory", "file", "other_file", "file_without_match"],
)
def test_grep_path_limits_search_to_directory_or_single_file(
    base: Path, path: str, expected: list[str]
) -> None:
    result = make_box(base).call("grep", {"pattern": "Иванов", "path": path})

    assert result.is_error is False
    assert grep_matches(result) == expected


@pytest.mark.parametrize(
    ("glob", "expected"),
    [
        ("*.md", ["people/ivanov.md:1:# Иванов Иван"]),
        ("*.txt", ["notes/todo.txt:1:позвонить: Иванов"]),
        ("ivan*", ["people/ivanov.md:1:# Иванов Иван"]),
    ],
    ids=["md", "txt", "name_prefix"],
)
def test_grep_glob_limits_search_by_file_name_pattern(
    base: Path, glob: str, expected: list[str]
) -> None:
    result = make_box(base).call("grep", {"pattern": "Иванов", "glob": glob})

    assert result.is_error is False
    assert grep_matches(result) == expected


def test_grep_without_matches_is_not_error_and_says_so(base: Path) -> None:
    result = make_box(base).call("grep", {"pattern": "несуществующее-слово"})

    assert result.is_error is False
    # Формулировка не закреплена: ответ не пуст и не содержит ни одного совпадения.
    assert result.text.strip() != ""
    assert grep_matches(result) == []
    assert "people/" not in result.text
    assert "notes/" not in result.text


def test_grep_cuts_lines_longer_than_300_chars(root: Path) -> None:
    fits = "needle " + "s" * 273
    barely_over = "needle " + "l" * 293 + "Z"
    huge = "needle " + "h" * 993
    assert (len(fits), len(barely_over), len(huge)) == (280, 301, 1000)
    write(root, "a.md", f"{fits}\n{barely_over}\n{huge}\n")

    result = make_box(root).call("grep", {"pattern": "needle"})

    assert result.is_error is False
    lines = result.text.splitlines()
    # 280 символов вместе с `a.md:1:` короче 300 при любом способе счёта — строка цела.
    assert f"a.md:1:{fits}" in lines
    # 301 и 1000 символов — длиннее 300: совпадение показано, но строка обрезана.
    assert any(line.startswith("a.md:2:needle") for line in lines)
    assert any(line.startswith("a.md:3:needle") for line in lines)
    assert barely_over not in result.text
    assert huge not in result.text


def test_grep_truncates_at_line_boundary_and_marker_gives_total_matches(root: Path) -> None:
    write(root, "log.md", "".join(f"needle entry {'x' * 10}\n" for _ in range(57)))
    every_match = {f"log.md:{number}:needle entry {'x' * 10}" for number in range(1, 58)}

    result = make_box(root, max_result_chars=300).call("grep", {"pattern": "needle"})

    assert result.is_error is False
    lines = result.text.splitlines()
    shown = [line for line in lines if line.startswith("log.md:")]
    notes = [line for line in lines if not line.startswith("log.md:")]
    # Обрезано по границе строки: показаны только целые совпадения, и не все.
    assert 1 <= len(shown) < 57
    assert set(shown) <= every_match
    assert len(set(shown)) == len(shown)
    assert len("\n".join(shown)) <= 300
    # Пометка называет общее число совпадений.
    assert 57 in numbers_in(notes)


def test_grep_silently_skips_non_utf8_files(root: Path) -> None:
    write(root, "notes/good.md", "needle in utf-8\n")
    (root / "notes/legacy.txt").write_bytes("needle и привет\n".encode("cp1251"))

    result = make_box(root).call("grep", {"pattern": "needle"})

    assert result.is_error is False
    assert grep_matches(result) == ["notes/good.md:1:needle in utf-8"]
    assert "legacy.txt" not in result.text


@pytest.mark.parametrize(
    ("text_form", "pattern_form"), [("NFD", "NFC"), ("NFC", "NFD")], ids=["nfd_text", "nfc_text"]
)
def test_grep_matches_across_nfc_and_nfd(root: Path, text_form: Form, pattern_form: Form) -> None:
    text = unicodedata.normalize(text_form, "Николай Зайцев")
    pattern = unicodedata.normalize(pattern_form, "Зайцев")
    assert pattern not in text
    write(root, "people/zaitsev.md", f"# Контакт\n{text}\n")

    result = make_box(root).call("grep", {"pattern": pattern})

    assert result.is_error is False
    matches = grep_matches(result)
    assert len(matches) == 1
    assert matches[0].startswith("people/zaitsev.md:2:")


# --- glob --------------------------------------------------------------------------------------


def test_glob_lists_files_only_one_per_line_in_alphabetical_order(root: Path) -> None:
    for relative in ["zeta.md", "alpha.md", "mid/omega.md", "delta.md", "mid/beta.md"]:
        write(root, relative, "x\n")
    # Каталог с подходящим под шаблон именем в выдачу попасть не должен.
    write(root, "folder.md/inner.txt", "x\n")

    result = make_box(root).call("glob", {"pattern": "*.md"})

    assert result.is_error is False
    assert result.text.splitlines() == [
        "alpha.md",
        "delta.md",
        "mid/beta.md",
        "mid/omega.md",
        "zeta.md",
    ]


@pytest.fixture
def nested(root: Path) -> Path:
    """Корень с файлами на трёх уровнях вложенности."""
    for relative in [
        "notes.md",
        "people/ivanov.md",
        "people/petrova.md",
        "people/readme.txt",
        "people/archive/old.md",
    ]:
        write(root, relative, "x\n")
    return root


def test_glob_pattern_without_slash_matches_file_name_at_any_depth(nested: Path) -> None:
    box = make_box(nested)

    by_extension = box.call("glob", {"pattern": "*.md"})
    by_name = box.call("glob", {"pattern": "old.*"})

    assert by_extension.is_error is False
    assert by_extension.text.splitlines() == [
        "notes.md",
        "people/archive/old.md",
        "people/ivanov.md",
        "people/petrova.md",
    ]
    assert by_name.is_error is False
    assert by_name.text.splitlines() == ["people/archive/old.md"]


def test_glob_pattern_with_slash_matches_path(nested: Path) -> None:
    result = make_box(nested).call("glob", {"pattern": "people/*.md"})

    assert result.is_error is False
    # `*` остаётся внутри одного каталога: через каталоги проходит только `**`.
    assert result.text.splitlines() == ["people/ivanov.md", "people/petrova.md"]


@pytest.mark.parametrize("pattern", ["people/**/*.md", "**/old.md", "**/archive/*.md"])
def test_glob_double_star_passes_through_directories(nested: Path, pattern: str) -> None:
    result = make_box(nested).call("glob", {"pattern": pattern})

    assert result.is_error is False
    lines = result.text.splitlines()
    assert "people/archive/old.md" in lines
    assert "notes.md" not in lines
    assert "people/readme.txt" not in lines


@pytest.mark.parametrize(
    "pattern",
    ["иванов.md", "ИВАНОВ.MD", "*.MD", "ива*", "people/иванов.md", "PEOPLE/*.md"],
)
def test_glob_ignores_case_including_cyrillic(root: Path, pattern: str) -> None:
    write(root, "People/Иванов.md", "x\n")
    write(root, "People/Петрова.txt", "x\n")

    result = make_box(root).call("glob", {"pattern": pattern})

    assert result.is_error is False
    assert result.text.splitlines() == ["People/Иванов.md"]


@pytest.mark.parametrize(
    ("name_form", "pattern_form"), [("NFD", "NFC"), ("NFC", "NFD")], ids=["nfd_name", "nfc_name"]
)
def test_glob_treats_nfc_and_nfd_as_equal(root: Path, name_form: Form, pattern_form: Form) -> None:
    name = unicodedata.normalize(name_form, "Зайцев.md")
    pattern = unicodedata.normalize(pattern_form, "Зайцев.md")
    assert name != pattern
    write(root, name, "x\n")
    write(root, "Петрова.md", "x\n")

    result = make_box(root).call("glob", {"pattern": pattern})

    assert result.is_error is False
    # В какой форме путь попадает в выдачу, тикет не говорит — сравнение после нормализации.
    found = [unicodedata.normalize("NFC", line) for line in result.text.splitlines()]
    assert found == [unicodedata.normalize("NFC", "Зайцев.md")]


def test_glob_path_limits_search_to_directory(nested: Path) -> None:
    box = make_box(nested)

    people = box.call("glob", {"pattern": "*.md", "path": "people"})
    archive = box.call("glob", {"pattern": "*.md", "path": "people/archive"})

    assert people.is_error is False
    assert people.text.splitlines() == [
        "people/archive/old.md",
        "people/ivanov.md",
        "people/petrova.md",
    ]
    assert archive.is_error is False
    assert archive.text.splitlines() == ["people/archive/old.md"]


def test_glob_without_matches_is_not_error(nested: Path) -> None:
    result = make_box(nested).call("glob", {"pattern": "*.pdf"})

    assert result.is_error is False
    for name in ["notes.md", "ivanov.md", "petrova.md", "readme.txt", "old.md"]:
        assert name not in result.text


def test_glob_truncates_and_marker_gives_total_files(root: Path) -> None:
    every_file = [f"note_{number:03d}.md" for number in range(1, 38)]
    for name in reversed(every_file):
        write(root, name, "x\n")

    result = make_box(root, max_result_chars=200).call("glob", {"pattern": "*.md"})

    assert result.is_error is False
    lines = result.text.splitlines()
    shown = [line for line in lines if line in every_file]
    notes = [line for line in lines if line not in every_file]
    # Обрезан хвост выдачи: показано начало алфавитного списка, и не весь список.
    assert 1 <= len(shown) < 37
    assert shown == every_file[: len(shown)]
    assert len("\n".join(shown)) <= 200
    # Пометка называет общее число файлов.
    assert 37 in numbers_in(notes)


# --- edit --------------------------------------------------------------------------------------

CARD = (
    "# Иванов Иван\n"
    "телефон: +7 (916) 123-45-67\n"
    "город: Москва  \n"
    "\tзаметка с табом\n"
    "\n"
    "последняя строка без перевода в конце"
)


@pytest.mark.parametrize(
    ("old", "new"),
    [
        ("+7 (916) 123-45-67", "+7 (999) 000-11-22"),
        ("город: Москва  \n\tзаметка", "город: Казань\nзаметка"),
        ("без перевода в конце", "с переводом в конце\n"),
    ],
    ids=["within_line", "across_lines", "at_end_of_file"],
)
def test_edit_replaces_single_occurrence_and_keeps_rest_bytes(
    root: Path, old: str, new: str
) -> None:
    target = write(root, "people/ivanov.md", CARD)
    before = target.read_bytes()
    assert before.count(old.encode("utf-8")) == 1

    result = make_box(root).call(
        "edit", {"path": "people/ivanov.md", "old_string": old, "new_string": new}
    )

    assert result.is_error is False
    assert "people/ivanov.md" in result.text
    assert target.read_bytes() == before.replace(old.encode("utf-8"), new.encode("utf-8"))


def test_edit_with_empty_new_string_deletes_fragment(root: Path) -> None:
    target = write(root, "people/ivanov.md", CARD)

    result = make_box(root).call(
        "edit",
        {
            "path": "people/ivanov.md",
            "old_string": "телефон: +7 (916) 123-45-67\n",
            "new_string": "",
        },
    )

    assert result.is_error is False
    assert target.read_bytes() == CARD.replace("телефон: +7 (916) 123-45-67\n", "").encode("utf-8")


def test_edit_with_several_occurrences_is_error_with_their_count(root: Path) -> None:
    # Четыре вхождения на двух строках: число вхождений не равно числу строк.
    content = "Москва — Москва\nснова Москва, Москва\n"
    target = write(root, "people/ivanov.md", content)

    result = make_box(root).call(
        "edit", {"path": "people/ivanov.md", "old_string": "Москва", "new_string": "Казань"}
    )

    assert result.is_error is True
    assert 4 in numbers_in([result.text])
    assert target.read_bytes() == content.encode("utf-8")


def test_edit_with_fragment_not_found_is_error(root: Path) -> None:
    target = write(root, "people/ivanov.md", CARD)

    result = make_box(root).call(
        "edit", {"path": "people/ivanov.md", "old_string": "Самара", "new_string": "Казань"}
    )

    assert result.is_error is True
    assert target.read_bytes() == CARD.encode("utf-8")


def test_edit_with_empty_old_string_is_error(root: Path) -> None:
    target = write(root, "people/ivanov.md", CARD)

    result = make_box(root).call(
        "edit", {"path": "people/ivanov.md", "old_string": "", "new_string": "что-то новое"}
    )

    assert result.is_error is True
    assert target.read_bytes() == CARD.encode("utf-8")


def test_edit_with_old_string_equal_to_new_string_is_error(root: Path) -> None:
    target = write(root, "people/ivanov.md", CARD)

    result = make_box(root).call(
        "edit", {"path": "people/ivanov.md", "old_string": "Москва", "new_string": "Москва"}
    )

    assert result.is_error is True
    assert target.read_bytes() == CARD.encode("utf-8")


def test_edit_of_missing_file_is_error_and_file_is_not_created(root: Path) -> None:
    write(root, "people/ivanov.md", CARD)
    before = tree(root)

    result = make_box(root).call(
        "edit", {"path": "people/nobody.md", "old_string": "Москва", "new_string": "Казань"}
    )

    assert result.is_error is True
    assert not (root / "people/nobody.md").exists()
    assert tree(root) == before


def test_edit_works_on_fresh_disk_content_and_keeps_foreign_changes(root: Path) -> None:
    target = write(root, "people/ivanov.md", "город: Москва\nработа: завод\nхобби: шахматы\n")
    box = make_box(root)
    arguments = {"path": "people/ivanov.md"}

    assert box.call("read", arguments).is_error is False
    first = box.call("edit", {**arguments, "old_string": "Москва", "new_string": "Казань"})
    assert first.is_error is False

    # Файл меняют снаружи, мимо tools, между двумя вызовами.
    on_disk = target.read_text(encoding="utf-8")
    target.write_text(on_disk.replace("завод", "институт"), encoding="utf-8")

    second = box.call("edit", {**arguments, "old_string": "шахматы", "new_string": "го"})
    assert second.is_error is False
    assert target.read_text(encoding="utf-8") == "город: Казань\nработа: институт\nхобби: го\n"


def test_edit_leaves_no_temporary_files_after_success(root: Path) -> None:
    write(root, "people/ivanov.md", CARD)
    write(root, "people/petrova.md", PETROVA)
    before = tree(root)

    result = make_box(root).call(
        "edit", {"path": "people/ivanov.md", "old_string": "Москва", "new_string": "Казань"}
    )

    assert result.is_error is False
    assert tree(root) == before


@pytest.mark.parametrize(
    ("old", "new"),
    [("Самара", "Казань"), ("н", "Н"), ("Москва", f"Москва {BAD_MARK}")],
    ids=["not_found", "several_occurrences", "rejected_by_check"],
)
def test_edit_leaves_no_temporary_files_and_keeps_mode_after_rejection(
    root: Path, old: str, new: str
) -> None:
    target = write(root, "people/ivanov.md", CARD)
    write(root, "people/petrova.md", PETROVA)
    target.chmod(0o640)
    before = tree(root)

    result = make_box(root, check=flag_bad_mark).call(
        "edit", {"path": "people/ivanov.md", "old_string": old, "new_string": new}
    )

    assert result.is_error is True
    assert tree(root) == before
    assert target.read_bytes() == CARD.encode("utf-8")
    assert stat.S_IMODE(target.stat().st_mode) == 0o640


@pytest.mark.parametrize("mode", [0o640, 0o755, 0o600], ids=["640", "755", "600"])
def test_edit_keeps_file_mode_after_success(root: Path, mode: int) -> None:
    target = write(root, "people/ivanov.md", CARD)
    target.chmod(mode)

    result = make_box(root).call(
        "edit", {"path": "people/ivanov.md", "old_string": "Москва", "new_string": "Казань"}
    )

    assert result.is_error is False
    assert "Казань" in target.read_text(encoding="utf-8")
    assert stat.S_IMODE(target.stat().st_mode) == mode


@pytest.mark.parametrize("absolute", [False, True], ids=["relative", "absolute_inside_root"])
def test_edit_calls_check_with_relative_path_and_full_new_text(root: Path, absolute: bool) -> None:
    target = write(root, "people/ivanov.md", CARD)
    calls: list[tuple[str, str]] = []

    def spy(path: str, text: str) -> list[str]:
        calls.append((path, text))
        return []

    result = make_box(root, check=spy).call(
        "edit",
        {
            "path": str(target) if absolute else "people/ivanov.md",
            "old_string": "Москва",
            "new_string": "Казань",
        },
    )

    new_text = CARD.replace("Москва", "Казань")
    assert result.is_error is False
    assert target.read_text(encoding="utf-8") == new_text
    assert ("people/ivanov.md", new_text) in calls
    # Сколько раз вызывать `check`, тикет не говорит, но путь всегда относительный.
    assert {path for path, _ in calls} == {"people/ivanov.md"}


def test_edit_is_rejected_when_check_finds_problems_only_in_new_text(root: Path) -> None:
    target = write(root, "people/ivanov.md", CARD)

    result = make_box(root, check=flag_bad_mark).call(
        "edit",
        {"path": "people/ivanov.md", "old_string": "Москва", "new_string": f"Москва {BAD_MARK}"},
    )

    assert result.is_error is True
    for problem in PROBLEMS:
        assert problem in result.text
    assert target.read_bytes() == CARD.encode("utf-8")


def test_edit_is_applied_with_warning_when_old_text_already_had_problems(root: Path) -> None:
    content = f"{CARD}\n{BAD_MARK}\n"
    target = write(root, "people/ivanov.md", content)

    result = make_box(root, check=flag_bad_mark).call(
        "edit", {"path": "people/ivanov.md", "old_string": "Москва", "new_string": "Казань"}
    )

    assert result.is_error is False
    for problem in PROBLEMS:
        assert problem in result.text
    assert target.read_bytes() == content.replace("Москва", "Казань").encode("utf-8")


def test_edit_is_applied_without_warning_when_check_finds_nothing(root: Path) -> None:
    target = write(root, "people/ivanov.md", CARD)

    result = make_box(root, check=flag_bad_mark).call(
        "edit", {"path": "people/ivanov.md", "old_string": "Москва", "new_string": "Казань"}
    )

    assert result.is_error is False
    for problem in PROBLEMS:
        assert problem not in result.text
    assert target.read_bytes() == CARD.replace("Москва", "Казань").encode("utf-8")


def test_edit_without_check_does_no_format_checking(root: Path) -> None:
    """Правка, которую `flag_bad_mark` отклонил бы, без `check` проходит."""
    target = write(root, "people/ivanov.md", CARD)

    result = make_box(root).call(
        "edit",
        {"path": "people/ivanov.md", "old_string": "Москва", "new_string": f"Москва {BAD_MARK}"},
    )

    assert result.is_error is False
    for problem in PROBLEMS:
        assert problem not in result.text
    assert target.read_bytes() == CARD.replace("Москва", f"Москва {BAD_MARK}").encode("utf-8")
