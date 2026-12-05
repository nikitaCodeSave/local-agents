"""Крайние случаи разбора vCard и импорта сверх приёмочных проверок тикета #12."""

import re
import shutil
import subprocess
from pathlib import Path

import pytest

from local_agents.contacts import Contact, read_contact
from local_agents.history import History
from local_agents.importer import import_vcards
from local_agents.sample_vcards import sample_exports
from local_agents.vcard import parse_vcards

needs_git = pytest.mark.skipif(shutil.which("git") is None, reason="в системе нет git")


@pytest.fixture
def root(tmp_path: Path) -> Path:
    folder = tmp_path / "base"
    folder.mkdir()
    return folder


def card(*lines: str, version: str = "3.0") -> bytes:
    """Одна карточка vCard в UTF-8."""
    return "\r\n".join(["BEGIN:VCARD", f"VERSION:{version}", *lines, "END:VCARD", ""]).encode()


def bring(tmp_path: Path, root: Path, *cards: bytes) -> tuple[str, ...]:
    """Импортирует карточки одной выгрузкой; возвращает имена созданных файлов."""
    export = tmp_path / "export.vcf"
    export.write_bytes(b"".join(cards))
    return import_vcards([export], root).created


def facts_of(file: Path) -> tuple[str, ...]:
    return read_contact(file.read_text(encoding="utf-8")).facts


# --- разбор ------------------------------------------------------------------------------------


def test_charset_of_property_is_used_for_decoding() -> None:
    """KOI8-R: без учёта `CHARSET` запасная кодировка дала бы другие буквы."""
    encoded = "".join(f"={byte:02X}" for byte in "Сантехник".encode("koi8-r"))
    data = card(
        f"N:;X;;;\r\nNOTE;CHARSET=KOI8-R;ENCODING=QUOTED-PRINTABLE:{encoded}", version="2.1"
    )

    assert parse_vcards(data)[0].notes == ("Сантехник",)


def test_backslash_n_in_version_2_1_is_not_a_line_break() -> None:
    """В 2.1 перевод строки пишут в QUOTED-PRINTABLE, а `\\n` — это черта и буква."""
    data = card("N:;X;;;", "NOTE:Папка C:\\new", version="2.1")

    assert parse_vcards(data)[0].notes == ("Папка C:\\new",)


def test_year_1604_means_unknown_year_even_without_apple_mark() -> None:
    assert parse_vcards(card("N:;X;;;", "BDAY:1604-07-01"))[0].birthday == "--07-01"


def test_name_takes_family_given_and_additional_only() -> None:
    """Обращение и суффикс (4-й и 5-й компоненты `N`) в имя не идут."""
    data = card("N:Иванов;Пётр;Сергеевич;д-р;мл.")

    assert parse_vcards(data)[0].name == "Иванов Пётр Сергеевич"


def test_organization_without_department_has_no_trailing_separator() -> None:
    """iPhone пишет `ORG:Вектор;` — с пустым вторым компонентом."""
    assert parse_vcards(card("N:;X;;;", "ORG:Вектор;"))[0].organization == "Вектор"


def test_group_prefix_is_removed_from_any_property() -> None:
    """iPhone ставит группу не только на телефоны: `item1.EMAIL`, `item2.URL`."""
    data = card(
        "N:;X;;;", "item1.EMAIL;type=INTERNET:x@example.com", "item2.URL:https\\://x.example.com"
    )

    parsed = parse_vcards(data)[0]

    assert parsed.emails == ("x@example.com",)
    assert parsed.urls == ("https://x.example.com",)


def test_phone_with_only_generic_type_has_no_label() -> None:
    data = card("N:;X;;;", "TEL;type=VOICE;type=pref:+7 000 111-22-33")

    assert parse_vcards(data)[0].phones[0].label == ""


def test_sample_android_export_never_breaks_an_encoded_byte() -> None:
    """Мягкий перенос Android ставит между `=XX`, а не посреди такой записи."""
    lines = sample_exports()["android.vcf"].split(b"\r\n")
    broken = [
        line.rpartition(b":")[2]
        for line in lines
        if line.endswith(b"=") and not line.startswith((b" ", b"PHOTO"))
    ]

    assert len(broken) > 3
    for piece in broken:
        assert re.fullmatch(rb"(?:=[0-9A-F]{2}|;)*=", piece) is not None, piece


# --- импорт ------------------------------------------------------------------------------------


def test_each_address_and_site_becomes_its_own_fact(tmp_path: Path, root: Path) -> None:
    created = bring(
        tmp_path,
        root,
        card(
            "N:;Офис;;;",
            "ADR:;;ул. Лесная\\, д. 5;Москва;;;",
            "ADR:;;пр. Мира\\, д. 1;Казань;;;",
            "URL:https://a.example.com",
            "URL:https://b.example.com",
        ),
    )

    assert facts_of(root / created[0]) == (
        "Адрес: ул. Лесная, д. 5, Москва",
        "Адрес: пр. Мира, д. 1, Казань",
        "Сайт: https://a.example.com",
        "Сайт: https://b.example.com",
    )


def test_list_marker_in_note_line_is_not_doubled(tmp_path: Path, root: Path) -> None:
    created = bring(tmp_path, root, card("N:;Мама;;;", "NOTE:- купить молоко\\n* позвонить"))

    assert facts_of(root / created[0]) == ("купить молоко", "позвонить")


def test_merged_card_whose_name_differs_only_by_case_adds_no_fact(
    tmp_path: Path, root: Path
) -> None:
    created = bring(
        tmp_path,
        root,
        card("N:;Мама;;;", "TEL:+7 000 111-22-33"),
        card("N:;МАМА;;;", "TEL:8 000 111-22-33"),
    )

    assert created == ("Мама.md",)
    assert facts_of(root / "Мама.md") == ()


def test_namesake_of_contact_that_has_clarification_gets_one_too(
    tmp_path: Path, root: Path
) -> None:
    """В Базе тёзка только с Уточнением: новый Контакт без Уточнения рядом не встаёт."""
    existing = root / "Иванов Пётр (юрист).md"
    existing.write_text(Contact("Иванов Пётр", phones=(("+70009990000", ""),)).text(), "utf-8")

    created = bring(tmp_path, root, card("N:Иванов;Пётр;;;", "TEL:+7 000 111-22-33"))

    assert created == ("Иванов Пётр (+70001112233).md",)


def test_title_of_organization_card_is_kept_as_position(tmp_path: Path, root: Path) -> None:
    created = bring(tmp_path, root, card("FN:Вектор", "ORG:Вектор;", "TITLE:Приёмная"))

    assert facts_of(root / created[0]) == ("Должность: Приёмная",)


def test_nameless_card_does_not_join_named_card_with_the_same_phone(
    tmp_path: Path, root: Path
) -> None:
    export = tmp_path / "export.vcf"
    export.write_bytes(
        card("TEL:+7 000 111-22-33", "NOTE:Сантехник") + card("N:;Мама;;;", "TEL:+7 000 111-22-33")
    )

    report = import_vcards([export], root)

    assert report.created == ("Мама.md",)
    assert report.merged == ()
    assert report.skipped_nameless == 1
    assert facts_of(root / "Мама.md") == ()


def test_card_with_only_unusable_phone_is_known_by_its_name(tmp_path: Path, root: Path) -> None:
    """Телефон, который нельзя привести к единому виду, человека не опознаёт — остаётся имя."""
    bring(tmp_path, root, card("N:;Мама;;;", "TEL:позвонить вечером"))

    report = import_vcards([tmp_path / "export.vcf"], root)

    assert report.created == ()
    assert report.skipped_existing == ("Мама",)
    assert sorted(path.name for path in root.iterdir()) == ["Мама.md"]


def test_contact_written_by_import_is_read_back_unchanged() -> None:
    contact = Contact(
        name="Иванов Пётр",
        phones=(("+70001112233", ""), ("+70004445566", "рабочий")),
        emails=("petr@example.com",),
        birthday="--07-01",
        facts=("Работа: Вектор", "Любит шахматы."),
    )

    assert read_contact(contact.text()) == contact


@needs_git
def test_import_that_creates_nothing_leaves_manual_edits_uncommitted(
    tmp_path: Path, root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Импорт, который ничего не создал, историю не трогает — даже при ручной правке владельца."""
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(tmp_path / "gitconfig"))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    (tmp_path / "gitconfig").write_bytes(b"")
    history = History(root)
    export = tmp_path / "export.vcf"
    export.write_bytes(card("N:;Мама;;;", "TEL:+7 000 111-22-33"))
    import_vcards([export], root, history=history)
    (root / "Мама.md").write_text(
        Contact("Мама", phones=(("+70001112233", "дом"),)).text(), encoding="utf-8"
    )

    report = import_vcards([export], root, history=history)

    assert report.created == ()
    commits = subprocess.run(
        ["git", "-C", str(root), "rev-list", "--count", "HEAD"], capture_output=True, check=True
    )
    assert commits.stdout.strip() == b"1"
