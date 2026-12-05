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
