"""Крайние случаи исполнителя и файловых tools сверх приёмочных проверок."""

import os
import unicodedata
from pathlib import Path

import pytest

from local_agents.filetools import file_tools
from local_agents.toolkit import Tool, Toolbox


@pytest.fixture
def root(tmp_path: Path) -> Path:
    folder = tmp_path / "root"
    folder.mkdir()
    return folder


def box(root: Path) -> Toolbox:
    return Toolbox(file_tools(root))


def write(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def test_edit_counts_overlapping_occurrences(root: Path) -> None:
    """Два пересекающихся вхождения — это неоднозначный фрагмент, а не одно вхождение."""
    file = write(root / "o.md", "A\n\n\nB\n")

    result = box(root).call("edit", {"path": "o.md", "old_string": "\n\n", "new_string": "\nX\n"})

    assert result.is_error
    assert "2" in result.text
    assert file.read_text(encoding="utf-8") == "A\n\n\nB\n"


def test_edit_accepts_nfc_fragment_for_nfd_file(root: Path) -> None:
    """Фрагмент, скопированный из результата поиска, находится в файле с другой формой Юникода."""
    file = root / "a.md"
    file.write_bytes(unicodedata.normalize("NFD", "Город: Нью-Йорк\n").encode("utf-8"))

    result = box(root).call(
        "edit",
        {
            "path": "a.md",
            "old_string": unicodedata.normalize("NFC", "Нью-Йорк"),
            "new_string": "Бостон",
        },
    )

    assert not result.is_error
    assert file.read_text(encoding="utf-8") == unicodedata.normalize("NFD", "Город: Бостон\n")


@pytest.mark.skipif(os.geteuid() == 0, reason="root пишет и в каталог только для чтения")
def test_edit_in_read_only_folder_reports_relative_path(root: Path) -> None:
    file = write(root / "locked" / "a.md", "old\n")
    file.parent.chmod(0o555)
    try:
        result = box(root).call(
            "edit", {"path": "locked/a.md", "old_string": "old", "new_string": "new"}
        )
    finally:
        file.parent.chmod(0o755)

    assert result.is_error
    assert str(root) not in result.text
    assert file.read_text(encoding="utf-8") == "old\n"


def test_read_path_under_a_file_reports_relative_path(root: Path) -> None:
    write(root / "ivan.md", "x\n")

    result = box(root).call("read", {"path": "ivan.md/x"})

    assert result.is_error
    assert str(root) not in result.text


def test_read_offset_beyond_empty_file_is_an_error(root: Path) -> None:
    write(root / "empty.md", "")

    result = box(root).call("read", {"path": "empty.md", "offset": 5})

    assert result.is_error
    assert "0" in result.text


def test_grep_finds_plain_text_that_is_also_a_valid_regex(root: Path) -> None:
    """«7 (916)» — валидное выражение, но ищут им именно этот текст."""
    write(root / "ivan.md", "тел: +7 (916) 123-45-67\n")
    write(root / "anna.md", "тел: 7 916 555\n")

    result = box(root).call("grep", {"pattern": "7 (916)"})

    assert "ivan.md:1:" in result.text


def test_grep_does_not_report_a_line_after_the_final_newline(root: Path) -> None:
    write(root / "a.md", "todo\n\nline three\n")

    result = box(root).call("grep", {"pattern": "^$"})

    assert "a.md:2:" in result.text
    assert "a.md:4:" not in result.text


def test_search_skips_symlink_into_hidden_folder(root: Path) -> None:
    hidden = write(root / ".hidden" / "h.md", "secret-marker\n")
    (root / "link.md").symlink_to(hidden)

    assert "link.md" not in box(root).call("grep", {"pattern": "secret-marker"}).text
    assert "link.md" not in box(root).call("glob", {"pattern": "*.md"}).text


def test_search_skips_symlinks_leading_outside_the_root(root: Path, tmp_path: Path) -> None:
    outside = write(tmp_path / "outside" / "o.md", "outside-marker\n")
    (root / "link.md").symlink_to(outside)
    (root / "folder").symlink_to(outside.parent, target_is_directory=True)

    for name, arguments in (("grep", {"pattern": "outside-marker"}), ("glob", {"pattern": "*"})):
        result = box(root).call(name, arguments)
        assert not result.is_error
        assert "link.md" not in result.text
        assert "o.md" not in result.text


@pytest.mark.parametrize("pattern", ["people", "people/"])
def test_glob_with_folder_name_lists_the_folder(root: Path, pattern: str) -> None:
    """Ошибка `read` на каталоге советует `glob`; имя каталога в шаблоне должно сработать."""
    write(root / "people" / "ivan.md", "x\n")
    write(root / "other.md", "y\n")

    result = box(root).call("glob", {"pattern": pattern})

    assert result.text.splitlines() == ["people/ivan.md"]


def test_glob_sorts_by_the_russian_alphabet(root: Path) -> None:
    for name in ("е.md", "ж.md", "ю.md", "Я.md", "ё.md"):
        write(root / name, "x\n")

    result = box(root).call("glob", {"pattern": "*.md"})

    assert result.text.splitlines() == ["е.md", "ё.md", "ж.md", "ю.md", "Я.md"]


def test_call_with_non_string_tool_name_is_an_error(root: Path) -> None:
    result = box(root).call(["read"], {})  # pyright: ignore[reportArgumentType]

    assert result.is_error


@pytest.mark.parametrize("value", ["1_0", "٣", "1.5"])
def test_integer_coercion_accepts_only_plain_digits(value: str) -> None:
    calls: list[int] = []

    def run(n: int) -> str:
        calls.append(n)
        return "ok"

    schema = {"type": "object", "properties": {"n": {"type": "integer"}}, "required": ["n"]}

    result = Toolbox([Tool("t", "d", schema, run)]).call("t", {"n": value})

    assert result.is_error
    assert calls == []
