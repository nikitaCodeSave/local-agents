"""Приёмочные тесты синтетических выгрузок (`local_agents.sample_vcards`) — тикет #12.

Проверяются свойства самих байтов, которые возвращает `sample_exports`: версии и приметы видов
iPhone и Android, вымышленные телефоны и email, записи номеров из таблицы тикета. Через
`parse_vcards` выгрузки разбираются только для подсчёта карточек; что из них получается в Базе,
проверяют тесты импорта. Файлов тесты не создают.
"""

from __future__ import annotations

import re

import pytest

from local_agents.contacts import normalize_phone
from local_agents.sample_vcards import sample_exports
from local_agents.vcard import parse_vcards

FILES = ["iphone.vcf", "android.vcf", "vcard4.vcf"]

# Версия vCard каждой выгрузки.
VERSIONS = {"iphone.vcf": b"3.0", "android.vcf": b"2.1", "vcard4.vcf": b"4.0"}

# Число карточек в каждой выгрузке.
CARD_COUNTS = {"iphone.vcf": 4, "android.vcf": 5, "vcard4.vcf": 2}

EMAIL_DOMAINS = {"example.com", "example.org", "example.net"}
PHONE_PREFIXES = ("+7000", "+4420794609")

# Приметы вида выгрузки: файл, название приметы, образец строки файла.
FEATURES = [
    ("iphone.vcf", "prodid_apple", rb"^PRODID:[^\r\n]*Apple"),
    ("iphone.vcf", "folded_line", rb"\n[ \t]"),
    ("iphone.vcf", "property_in_group_item1", rb"^item1\.(?!X-ABLabel)[A-Za-z-]+[;:]"),
    ("iphone.vcf", "label_of_group_item1", rb"^item1\.X-ABLabel:"),
    ("iphone.vcf", "apple_omit_year", rb"X-APPLE-OMIT-YEAR"),
    ("iphone.vcf", "photo", rb"^PHOTO[;:]"),
    ("android.vcf", "charset_utf8", rb"^[^\r\n:]*;CHARSET=UTF-8[;:]"),
    ("android.vcf", "quoted_printable", rb"^[^\r\n:]*;ENCODING=QUOTED-PRINTABLE[;:]"),
    # Мягкий перенос: строка свойства в QUOTED-PRINTABLE кончается на `=`. Знак `=` в конце
    # строки base64 у фото переносом не считается.
    ("android.vcf", "soft_line_break", rb"^[^\r\n:]*;ENCODING=QUOTED-PRINTABLE[^\r\n]*=\r?$"),
    ("android.vcf", "photo_base64", rb"^PHOTO;ENCODING=BASE64[;:]"),
    ("vcard4.vcf", "phone_as_tel_uri", rb"^TEL[^\r\n:]*:tel:\+"),
]

# Записи из таблицы состава: файл, вид значения, запись в файле.
TABLE_VALUES = [
    ("iphone.vcf", "phone", "+7 (000) 111-22-33"),
    ("iphone.vcf", "phone", "8 (000) 444-55-66"),
    ("iphone.vcf", "email", "petr@example.com"),
    ("iphone.vcf", "phone", "+7 000 222-33-44"),
    ("iphone.vcf", "phone", "+7 000 222-33-55"),
    ("iphone.vcf", "phone", "+7 000 333-44-55"),
    ("iphone.vcf", "phone", "8 (000) 555-66-77"),
    ("android.vcf", "phone", "8 000 111-22-33"),
    ("android.vcf", "email", "ivanov.petr@example.org"),
    ("android.vcf", "phone", "+7 000 666-77-88"),
    ("android.vcf", "phone", "+7 000 999-00-11"),
    ("android.vcf", "phone", "(000) 777-88-99"),
    ("android.vcf", "phone", "+7 000 777 88 00"),
    ("android.vcf", "phone", "+44 20 7946 0958"),
    ("android.vcf", "email", "john.smith@example.com"),
    ("vcard4.vcf", "phone", "tel:+7-000-123-45-67"),
    ("vcard4.vcf", "email", "maria@example.net"),
    ("vcard4.vcf", "phone", "tel:+7-000-222-33-44"),
    ("vcard4.vcf", "email", "anna@example.net"),
]

# Строка телефона: необязательная группа, `TEL`, параметры, значение.
TEL_LINE = re.compile(
    rb"^(?:[A-Za-z0-9-]+\.)?TEL(?:;[^\r\n:]*)?:([^\r\n]*?)\r?$", re.MULTILINE | re.IGNORECASE
)
EMAIL_LINE = re.compile(
    rb"^(?:[A-Za-z0-9-]+\.)?EMAIL(?:;[^\r\n:]*)?:([^\r\n]*?)\r?$", re.MULTILINE | re.IGNORECASE
)
# Всё, что похоже на адрес почты, где бы оно ни стояло.
EMAIL_TOKEN = re.compile(rb"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]*[A-Za-z0-9]")
CARD_BEGIN = re.compile(rb"^BEGIN:VCARD\r?$", re.MULTILINE | re.IGNORECASE)
NOTE_LINE = re.compile(rb"^NOTE[;:]", re.MULTILINE | re.IGNORECASE)
VERSION_LINE = re.compile(rb"^VERSION:([^\r\n]*?)\r?$", re.MULTILINE)


# --- помощники ---------------------------------------------------------------------------------


def export(name: str) -> bytes:
    """Байты одной выгрузки."""
    return sample_exports()[name]


def unfolded(data: bytes) -> bytes:
    """Выгрузка без свёртки: продолжение строки после пробела или табуляции приклеено к ней."""
    return re.sub(rb"\r?\n[ \t]", b"", data)


def table_values(name: str, kind: str) -> set[str]:
    """Записи одного вида из таблицы состава для одной выгрузки."""
    return {value for file, value_kind, value in TABLE_VALUES if (file, value_kind) == (name, kind)}


def phone_values(data: bytes) -> list[str]:
    """Значения всех строк `TEL` выгрузки, как они записаны."""
    return [found.decode("ascii") for found in TEL_LINE.findall(unfolded(data))]


def email_values(data: bytes) -> list[str]:
    """Значения всех строк `EMAIL` выгрузки."""
    return [found.decode("ascii") for found in EMAIL_LINE.findall(unfolded(data))]


# --- состав ------------------------------------------------------------------------------------


def test_sample_exports_returns_exactly_three_files() -> None:
    exports = sample_exports()

    assert sorted(exports) == sorted(FILES)
    for name in FILES:
        assert isinstance(exports[name], bytes), name
        assert exports[name] != b"", name


def test_two_calls_give_the_same_bytes() -> None:
    first = sample_exports()
    second = sample_exports()

    assert first == second


@pytest.mark.parametrize("name", FILES)
def test_card_count_of_each_export(name: str) -> None:
    data = export(name)

    assert len(parse_vcards(data)) == CARD_COUNTS[name]
    assert len(CARD_BEGIN.findall(data)) == CARD_COUNTS[name]


def test_exports_hold_eleven_cards() -> None:
    assert sum(len(parse_vcards(data)) for data in sample_exports().values()) == 11


# --- приметы видов -----------------------------------------------------------------------------


@pytest.mark.parametrize("name", FILES)
def test_every_card_of_the_export_has_its_version(name: str) -> None:
    versions = VERSION_LINE.findall(export(name))

    assert versions == [VERSIONS[name]] * CARD_COUNTS[name]


@pytest.mark.parametrize(
    ("name", "pattern"),
    [(name, pattern) for name, _, pattern in FEATURES],
    ids=[f"{name}:{feature}" for name, feature, _ in FEATURES],
)
def test_export_has_the_feature_of_its_kind(name: str, pattern: bytes) -> None:
    assert re.search(pattern, export(name), re.MULTILINE) is not None


def test_iphone_export_has_crlf_line_endings() -> None:
    data = export("iphone.vcf")

    assert b"\r\n" in data
    assert data.endswith(b"\r\n")
    # Ни одного `\n` без `\r` перед ним и ни одного `\r` без `\n` после него.
    assert re.search(rb"(?<!\r)\n", data) is None
    assert re.search(rb"\r(?!\n)", data) is None


def test_android_export_has_a_card_with_two_notes() -> None:
    data = export("android.vcf")
    cards = CARD_BEGIN.split(data)[1:]
    assert len(cards) == CARD_COUNTS["android.vcf"]

    note_counts = [len(NOTE_LINE.findall(text)) for text in cards]

    assert 2 in note_counts, note_counts


# --- вымышленные данные ------------------------------------------------------------------------


@pytest.mark.parametrize("name", FILES)
def test_every_email_is_on_a_reserved_domain(name: str) -> None:
    data = export(name)
    listed = email_values(data)
    # Поиск по строкам `EMAIL` и поиск по всему файлу находят адреса из таблицы тикета.
    assert table_values(name, "email") <= set(listed)

    found = [token.decode("ascii") for token in EMAIL_TOKEN.findall(data)]

    assert set(listed) <= set(found)
    for address in found:
        assert address.rpartition("@")[2].lower() in EMAIL_DOMAINS, address


@pytest.mark.parametrize("name", FILES)
def test_every_phone_is_in_a_reserved_range(name: str) -> None:
    written = phone_values(export(name))
    # Поиск по строкам `TEL` находит все номера из таблицы тикета.
    assert table_values(name, "phone") <= set(written)

    for value in written:
        number = normalize_phone(value.removeprefix("tel:"))
        assert number.startswith(PHONE_PREFIXES), (value, number)


@pytest.mark.parametrize(
    ("name", "value"),
    [(name, value) for name, _, value in TABLE_VALUES],
    ids=[f"{name}:{value}" for name, _, value in TABLE_VALUES],
)
def test_value_is_written_as_in_the_ticket_table(name: str, value: str) -> None:
    assert value.encode("ascii") in unfolded(export(name))


def test_vcard4_export_writes_birthday_without_year() -> None:
    assert re.search(rb"^BDAY[^\r\n:]*:--0412\r?$", export("vcard4.vcf"), re.MULTILINE) is not None
