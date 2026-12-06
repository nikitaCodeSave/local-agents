"""Крайние случаи слоя Контактов сверх приёмочных проверок тикета #10."""

import os
from datetime import date
from pathlib import Path

import pytest

from local_agents.contacts import contact_tools
from local_agents.filetools import create_atomic
from local_agents.toolkit import Toolbox

NAME = "Иванов Пётр"
SKELETON = "# Иванов Пётр\n\n## Контактные данные\n\n## Факты\n\n## Журнал\n"


@pytest.fixture
def root(tmp_path: Path) -> Path:
    folder = tmp_path / "base"
    folder.mkdir()
    return folder


def box(root: Path) -> Toolbox:
    return Toolbox(contact_tools(root, today=lambda: date(2026, 12, 5)))


def write(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def names_in(folder: Path) -> list[str]:
    return sorted(path.name for path in folder.iterdir())


def test_create_contact_requires_clarification_when_namesake_has_one(root: Path) -> None:
    """Файла `<имя>.md` нет, но тёзка с Уточнением есть — без `clarification` это отказ."""
    write(root / "Иванов Пётр (юрист).md", SKELETON)

    result = box(root).call("create_contact", {"name": NAME})

    assert result.is_error
    assert "Иванов Пётр (юрист).md" in result.text
    assert "clarification" in result.text
    assert names_in(root) == ["Иванов Пётр (юрист).md"]


def test_create_atomic_does_not_replace_existing_file(root: Path) -> None:
    """Файл, появившийся между проверкой тёзок и записью, остаётся цел."""
    existing = write(root / "Иванов Пётр.md", "чужой текст\n")

    with pytest.raises(FileExistsError):
        create_atomic(existing, SKELETON)

    assert existing.read_text(encoding="utf-8") == "чужой текст\n"
    assert names_in(root) == ["Иванов Пётр.md"]


def test_create_contact_keeps_digit_inside_phone_label(root: Path) -> None:
    """Цифра в пометке — часть пометки, а не номера."""
    result = box(root).call(
        "create_contact", {"name": NAME, "phones": ["рабочий 2: +7 495 765-43-21"]}
    )

    assert not result.is_error
    assert "- телефон (рабочий 2): +74957654321\n" in (root / "Иванов Пётр.md").read_text(
        encoding="utf-8"
    )


def test_create_contact_rejects_array_item_that_is_not_a_string(root: Path) -> None:
    result = box(root).call(
        "create_contact", {"name": NAME, "phones": [{"number": "+79161234567"}]}
    )

    assert result.is_error
    assert "phones" in result.text
    assert names_in(root) == []


def test_create_contact_accepts_phone_sent_as_number(root: Path) -> None:
    result = box(root).call("create_contact", {"name": NAME, "phones": 79161234567})

    assert not result.is_error
    assert "- телефон: +79161234567\n" in (root / "Иванов Пётр.md").read_text(encoding="utf-8")


def test_add_journal_entry_goes_before_section_that_follows_journal(root: Path) -> None:
    """Раздел владельца после «Журнала» остаётся на месте, запись встаёт в «Журнал»."""
    file = write(root / "Иванов Пётр.md", SKELETON + "### 2026-12-01\nСтарая.\n\n## Ссылки\n- x\n")

    result = box(root).call(
        "add_journal_entry", {"path": "Иванов Пётр.md", "text": "Давняя.", "date": "2026-01-01"}
    )

    assert not result.is_error
    assert file.read_text(encoding="utf-8") == (
        SKELETON + "### 2026-12-01\nСтарая.\n\n### 2026-01-01\nДавняя.\n\n## Ссылки\n- x\n"
    )


def test_add_journal_entry_separates_entry_from_text_written_without_blank_line(
    root: Path,
) -> None:
    """Записи, которые владелец написал вплотную, новая запись не склеивает с соседней."""
    file = write(
        root / "Иванов Пётр.md",
        SKELETON + "### 2026-12-01\nНовая.\n### 2026-10-12\nСтарая.\n",
    )

    result = box(root).call(
        "add_journal_entry", {"path": "Иванов Пётр.md", "text": "Средняя.", "date": "2026-11-01"}
    )

    assert not result.is_error
    assert file.read_text(encoding="utf-8") == (
        SKELETON + "### 2026-12-01\nНовая.\n\n### 2026-11-01\nСредняя.\n\n### 2026-10-12\nСтарая.\n"
    )


@pytest.mark.skipif(os.geteuid() == 0, reason="root пишет и в файл только для чтения")
def test_add_journal_entry_does_not_change_read_only_file(root: Path) -> None:
    file = write(root / "Иванов Пётр.md", SKELETON)
    file.chmod(0o444)

    result = box(root).call("add_journal_entry", {"path": "Иванов Пётр.md", "text": "Запись."})

    assert result.is_error
    assert file.read_text(encoding="utf-8") == SKELETON


def test_delete_contact_does_not_delete_through_link(root: Path) -> None:
    """Ссылка внутри Базы — не файл Контакта: ни она, ни её цель не удаляются."""
    target = write(root / "Иванов Пётр.md", SKELETON)
    (root / "ссылка.md").symlink_to(target)

    result = box(root).call("delete_contact", {"path": "ссылка.md"})

    assert result.is_error
    assert names_in(root) == ["Иванов Пётр.md", "ссылка.md"]


# --- найдено ревью ------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "line", ["## Планы", "# Итоги", "### 2026-11-01"], ids=["section", "title", "entry_heading"]
)
def test_add_journal_entry_rejects_text_with_heading_line(root: Path, line: str) -> None:
    """Строка-заголовок в тексте разрезала бы «Журнал»: следующие записи встали бы не туда."""
    file = write(root / "Иванов Пётр.md", SKELETON + "### 2026-12-01\nСтарая.\n")

    result = box(root).call(
        "add_journal_entry", {"path": "Иванов Пётр.md", "text": f"Итоги:\n{line}\nпозвонить"}
    )

    assert result.is_error
    assert line in result.text
    assert file.read_text(encoding="utf-8") == SKELETON + "### 2026-12-01\nСтарая.\n"


def test_add_journal_entry_rejects_breaking_text_even_in_broken_file(root: Path) -> None:
    """Файл сломан и до вызова, но текст записи не должен ломать его дальше."""
    broken = SKELETON.replace("## Факты\n\n", "")
    file = write(root / "Иванов Пётр.md", broken)

    result = box(root).call(
        "add_journal_entry", {"path": "Иванов Пётр.md", "text": "a\n### не дата\nb"}
    )

    assert result.is_error
    assert file.read_text(encoding="utf-8") == broken


def test_add_journal_entry_refuses_file_with_two_journals(root: Path) -> None:
    """Два раздела «Журнал» — неясно, в какой писать: отказ, а не выбор первого."""
    doubled = SKELETON + "\n## Журнал\n### 2026-01-01\nСтарая.\n"
    file = write(root / "Иванов Пётр.md", doubled)

    result = box(root).call("add_journal_entry", {"path": "Иванов Пётр.md", "text": "Запись."})

    assert result.is_error
    assert "Журнал" in result.text
    assert file.read_text(encoding="utf-8") == doubled


@pytest.mark.parametrize("path", [".git/desc", "notes.txt"], ids=["hidden", "not_markdown"])
def test_add_journal_entry_writes_only_into_contact_files(root: Path, path: str) -> None:
    file = write(root / path, "## Журнал\n")

    result = box(root).call("add_journal_entry", {"path": path, "text": "Запись."})

    assert result.is_error
    assert file.read_text(encoding="utf-8") == "## Журнал\n"


def test_add_journal_entry_accepts_path_without_extension(root: Path) -> None:
    file = write(root / "Иванов Пётр.md", SKELETON)

    result = box(root).call("add_journal_entry", {"path": "Иванов Пётр", "text": "Запись."})

    assert not result.is_error
    assert "Иванов Пётр.md" in result.text
    assert file.read_text(encoding="utf-8") == SKELETON + "### 2026-12-05\nЗапись.\n"


def test_create_contact_rejects_two_numbers_in_one_item(root: Path) -> None:
    item = "+7 916 123-45-67 +7 495 765-43-21"

    result = box(root).call("create_contact", {"name": NAME, "phones": [item]})

    assert result.is_error
    assert item in result.text
    assert names_in(root) == []


def test_create_contact_does_not_split_array_item_by_comma(root: Path) -> None:
    """Запятая делит только строку, присланную вместо массива; элемент массива цел."""
    result = box(root).call(
        "create_contact", {"name": NAME, "phones": ["+7 916 123-45-67 (раб, до 18:00)"]}
    )

    assert not result.is_error
    text = (root / "Иванов Пётр.md").read_text(encoding="utf-8")
    assert "## Контактные данные\n- телефон (раб, до 18:00): +79161234567\n\n" in text


def test_create_contact_reads_phone_sent_as_float(root: Path) -> None:
    result = box(root).call("create_contact", {"name": NAME, "phones": [79161234567.0]})

    assert not result.is_error
    assert "- телефон: +79161234567\n" in (root / "Иванов Пётр.md").read_text(encoding="utf-8")


def test_create_contact_in_missing_base_reports_no_absolute_path(tmp_path: Path) -> None:
    missing = tmp_path / "нет такой"

    result = box(missing).call("create_contact", {"name": NAME})

    assert result.is_error
    assert str(tmp_path) not in result.text
    assert not missing.exists()


@pytest.mark.parametrize("path", [".ссылка/x.md", ".скрытый/../x.md"], ids=["link", "dotdot"])
def test_delete_contact_checks_dot_names_in_given_path(root: Path, path: str) -> None:
    """Имя с точкой в переданном пути — отказ, даже если путь приводит к обычному файлу."""
    write(root / "люди" / "x.md", SKELETON)
    write(root / "x.md", SKELETON)
    (root / ".ссылка").symlink_to(root / "люди")
    (root / ".скрытый").mkdir()

    result = box(root).call("delete_contact", {"path": path})

    assert result.is_error
    assert (root / "люди" / "x.md").exists()
    assert (root / "x.md").exists()


def test_create_contact_result_names_phones_as_they_are_stored(root: Path) -> None:
    """Модель пересказывает владельцу результат: в нём телефон должен быть таким, как в файле."""
    result = box(root).call(
        "create_contact",
        {"name": NAME, "phones": ["8 (916) 123-45-67", "рабочий: 8 495 765 43 21"]},
    )

    assert not result.is_error
    assert "+79161234567" in result.text
    assert "+74957654321" in result.text


def test_add_journal_entry_refuses_date_in_the_future(root: Path) -> None:
    """Журнал — о том, что уже было: будущая дата — это дата из текста записи, а не её дата."""
    file = write(root / "Иванов Пётр.md", SKELETON)

    result = box(root).call(
        "add_journal_entry",
        {"path": "Иванов Пётр.md", "text": "Записалась на приём во вторник.", "date": "2026-12-08"},
    )

    assert result.is_error
    assert "2026-12-08" in result.text
    assert "2026-12-05" in result.text
    assert file.read_text(encoding="utf-8") == SKELETON


def test_add_journal_entry_accepts_today_given_as_date(root: Path) -> None:
    file = write(root / "Иванов Пётр.md", SKELETON)

    result = box(root).call(
        "add_journal_entry",
        {"path": "Иванов Пётр.md", "text": "Созвонились.", "date": "2026-12-05"},
    )

    assert not result.is_error
    assert "### 2026-12-05\nСозвонились.\n" in file.read_text(encoding="utf-8")


def test_grep_without_matches_for_a_phrase_advises_one_word(root: Path) -> None:
    """В Базе «Кузнецов Олег», владелец говорит «Олег Кузнецов»: фразой это не найти."""
    write(root / "Кузнецов Олег.md", SKELETON.replace("Иванов Пётр", "Кузнецов Олег"))
    tools = box(root)

    phrase = tools.call("grep", {"pattern": "Олег Кузнецов"})
    word = tools.call("grep", {"pattern": "Сидоров"})

    assert not phrase.is_error
    assert "one word" in phrase.text
    assert "one word" not in word.text
