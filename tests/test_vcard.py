"""Приёмочные тесты разбора vCard (`local_agents.vcard`) — тикет #12.

Выгрузки написаны в тестах байтами, по одной особенности формата на тест: версии 2.1, 3.0 и 4.0,
свёртка, экранирование, QUOTED-PRINTABLE с мягкими переносами, группы Apple, фото в base64, BOM.
Проверяется только то, что возвращает `parse_vcards`: список `VCard` с полями из тикета.
Файлов тесты не создают.
"""

from __future__ import annotations

import base64
import codecs
from collections.abc import Sequence
from typing import Any

import pytest

from local_agents.vcard import Phone, VCard, parse_vcards

# Параметры свойства vCard 2.1 с кириллицей — так их пишет Android.
QP = "CHARSET=UTF-8;ENCODING=QUOTED-PRINTABLE"

# «Фото»: байты, base64 которых кончается на `==` и содержит `+` и `/`.
PHOTO_BYTES = bytes(range(256)) * 2 + b"\xff\xd9"
PHOTO_BASE64 = base64.b64encode(PHOTO_BYTES).decode("ascii")
BASE64_LINE_CHARS = 72


# --- помощники ---------------------------------------------------------------------------------


def card(*lines: str | bytes, version: str = "3.0", eol: str = "\r\n") -> bytes:
    """Одна карточка: `BEGIN`, `VERSION`, строки свойств, `END`. Строки-`str` идут в UTF-8."""
    body = [line.encode("utf-8") if isinstance(line, str) else line for line in lines]
    parts = [b"BEGIN:VCARD", f"VERSION:{version}".encode("ascii"), *body, b"END:VCARD", b""]
    return eol.encode("ascii").join(parts)


def vcard(name: str = "", **fields: Any) -> VCard:
    """`VCard`, у которого пусты все поля, кроме названных."""
    values: dict[str, Any] = {
        "phones": (),
        "emails": (),
        "birthday": "",
        "organization": "",
        "title": "",
        "notes": (),
        "addresses": (),
        "urls": (),
        "nickname": "",
    }
    values.update(fields)
    return VCard(name=name, **values)


def only(data: bytes) -> VCard:
    """Единственная карточка выгрузки."""
    cards = parse_vcards(data)
    assert len(cards) == 1, cards
    return cards[0]


def qp(text: str, charset: str = "utf-8") -> bytes:
    """Текст в QUOTED-PRINTABLE так, как его пишет Android: каждый байт — `=XX`."""
    return "".join(f"={byte:02X}" for byte in text.encode(charset)).encode("ascii")


def soft_wrapped(encoded: bytes, cuts: Sequence[int], eol: str) -> bytes:
    """Вставляет мягкие переносы (`=` и конец строки) перед байтами с номерами `cuts`."""
    edges = [0, *cuts, len(encoded)]
    pieces = [encoded[start:end] for start, end in zip(edges, edges[1:], strict=False)]
    return (b"=" + eol.encode("ascii")).join(pieces)


def base64_lines(first_line: str, eol: str = "\r\n") -> bytes:
    """Свойство с фото: начало строки и base64, свёрнутый строками с пробелом в начале."""
    chunks = [
        PHOTO_BASE64[start : start + BASE64_LINE_CHARS]
        for start in range(0, len(PHOTO_BASE64), BASE64_LINE_CHARS)
    ]
    assert len(chunks) > 2
    return (eol + " ").join([first_line + chunks[0], *chunks[1:]]).encode("ascii")


# --- карточки файла, окончания строк, регистр -------------------------------------------------


def test_cards_are_returned_in_file_order() -> None:
    data = card("FN:Первый") + card("FN:Второй") + card("FN:Третий")

    cards = parse_vcards(data)

    assert isinstance(cards, list)
    assert [found.name for found in cards] == ["Первый", "Второй", "Третий"]


def test_card_without_other_properties_has_empty_fields() -> None:
    assert parse_vcards(card("FN:Мама")) == [
        VCard(
            name="Мама",
            phones=(),
            emails=(),
            birthday="",
            organization="",
            title="",
            notes=(),
            addresses=(),
            urls=(),
            nickname="",
        )
    ]


def test_phone_and_vcard_are_frozen_values() -> None:
    data = card("FN:Мама", "TEL;type=HOME:(000) 777-88-99", "NOTE:Звонить по вечерам.")

    # Неизменяемые значения с кортежами в полях можно сравнивать и класть в множество.
    assert len({Phone("1", "CELL"), Phone("1", "CELL"), Phone("1", "WORK")}) == 2
    assert len({only(data), only(data), only(card("FN:Мама"))}) == 2


def test_crlf_and_lf_line_endings_read_the_same() -> None:
    lines = (
        "N:Иванов;Пётр;Сергеевич;;",
        "TEL;type=CELL:+7 (000) 111-22-33",
        "EMAIL:petr@example.com",
        "NOTE:Любит шахматы.",
    )
    expected = [
        vcard(
            "Иванов Пётр Сергеевич",
            phones=(Phone("+7 (000) 111-22-33", "CELL"),),
            emails=("petr@example.com",),
            notes=("Любит шахматы.",),
        ),
        vcard("Мама"),
    ]

    crlf = card(*lines, eol="\r\n") + card("FN:Мама", eol="\r\n")
    lf = card(*lines, eol="\n") + card("FN:Мама", eol="\n")

    assert b"\r" not in lf
    assert parse_vcards(crlf) == expected
    assert parse_vcards(lf) == expected


@pytest.mark.parametrize(
    "lines",
    [
        (
            "begin:vcard",
            "version:3.0",
            "fn:Иванов Пётр",
            "tel;type=cell:+7 000 111-22-33",
            "email:petr@example.com",
            "bday:1985-03-14",
            "org:Вектор",
            "note:Любит шахматы.",
            "end:vcard",
        ),
        (
            "Begin:VCard",
            "Version:3.0",
            "Fn:Иванов Пётр",
            "Tel;Type=Cell:+7 000 111-22-33",
            "Email:petr@example.com",
            "Bday:1985-03-14",
            "Org:Вектор",
            "Note:Любит шахматы.",
            "End:VCard",
        ),
    ],
    ids=["lower", "mixed"],
)
def test_property_names_and_begin_end_ignore_case(lines: tuple[str, ...]) -> None:
    data = "".join(line + "\r\n" for line in lines).encode("utf-8")

    assert parse_vcards(data) == [
        vcard(
            "Иванов Пётр",
            phones=(Phone("+7 000 111-22-33", "CELL"),),
            emails=("petr@example.com",),
            birthday="1985-03-14",
            organization="Вектор",
            notes=("Любит шахматы.",),
        )
    ]


# --- версии и незнакомые свойства -------------------------------------------------------------


@pytest.mark.parametrize(
    ("version", "lines"),
    [
        (
            "2.1",
            (
                "N:Smith;John;;;",
                "FN:John Smith",
                "TEL;CELL:+44 20 7946 0958",
                "EMAIL;WORK:john.smith@example.com",
                "NOTE:Met in London.",
            ),
        ),
        (
            "3.0",
            (
                "N:Smith;John;;;",
                "FN:John Smith",
                "TEL;TYPE=CELL:+44 20 7946 0958",
                "EMAIL;TYPE=INTERNET,WORK:john.smith@example.com",
                "NOTE:Met in London.",
            ),
        ),
        (
            "4.0",
            (
                "FN:John Smith",
                "N:Smith;John;;;",
                "TEL;TYPE=cell:+44 20 7946 0958",
                "EMAIL;TYPE=work:john.smith@example.com",
                "NOTE:Met in London.",
            ),
        ),
    ],
    ids=["2.1", "3.0", "4.0"],
)
def test_versions_are_read(version: str, lines: tuple[str, ...]) -> None:
    assert parse_vcards(card(*lines, version=version)) == [
        vcard(
            "Smith John",
            phones=(Phone("+44 20 7946 0958", "CELL"),),
            emails=("john.smith@example.com",),
            notes=("Met in London.",),
        )
    ]


def test_unknown_properties_are_skipped() -> None:
    data = card(
        "PRODID:-//Apple Inc.//iPhone OS 18.1.1//EN",
        "N:Иванов;Пётр;;;",
        "X-PHONETIC-FIRST-NAME:Petr",
        "IMPP;X-SERVICE-TYPE=Telegram;type=pref:x-apple:petr_ivanov",
        "TEL;type=CELL:+7 000 111-22-33",
        "X-SOCIALPROFILE;type=twitter:https://twitter.example.com/petr",
        "CATEGORIES:Друзья,Работа",
        "item1.X-ABRELATEDNAMES:Анна",
        "item1.X-ABLabel:_$!<Spouse>!$_",
        "EMAIL:petr@example.com",
        "REV:2026-12-01T10:00:00Z",
        "UID:4fbe8971-0bc3-424c-9c26-36c3e1eff6b1",
        "X-ABUID:4FBE8971-0BC3-424C-9C26-36C3E1EFF6B1:ABPerson",
    )

    assert parse_vcards(data) == [
        vcard(
            "Иванов Пётр",
            phones=(Phone("+7 000 111-22-33", "CELL"),),
            emails=("petr@example.com",),
        )
    ]


# --- имя ---------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("lines", "name"),
    [
        (("N:Иванов;Пётр;Сергеевич;;",), "Иванов Пётр Сергеевич"),
        (("N:Иванов;Пётр;Сергеевич;;", "FN:Пётр Сергеевич Иванов"), "Иванов Пётр Сергеевич"),
        (("FN:Пётр Иванов", "N:Иванов;Пётр;;;"), "Иванов Пётр"),
        (("N:;Мама;;;",), "Мама"),
        (("N:;Мама;;;", "FN:Мама"), "Мама"),
        (("N:;;;;", "FN:Стоматология «Улыбка»"), "Стоматология «Улыбка»"),
        (("N:", "FN:Стоматология «Улыбка»"), "Стоматология «Улыбка»"),
        (("FN:Стоматология «Улыбка»",), "Стоматология «Улыбка»"),
        (("N:;;;;",), ""),
        (("TEL;type=CELL:+7 000 999-00-11", "NOTE:Сантехник"), ""),
    ],
    ids=[
        "n_three_components",
        "n_wins_over_fn",
        "n_wins_over_fn_written_first",
        "n_empty_components_skipped",
        "n_given_name_only_with_fn",
        "n_empty_then_fn",
        "n_without_value_then_fn",
        "n_absent_then_fn",
        "n_empty_and_no_fn",
        "no_n_and_no_fn",
    ],
)
def test_name_comes_from_n_then_fn(lines: tuple[str, ...], name: str) -> None:
    assert only(card(*lines)).name == name


# --- свёртка 3.0/4.0 ---------------------------------------------------------------------------

FOLDED_NOTE = "Любит шахматы и долгие прогулки"

# Место разрыва строки `NOTE:<FOLDED_NOTE>` — номер байта, перед которым стоит свёртка.
FOLD_PLACES = {
    # «ша|хматы»: между двумя буквами.
    "inside_word": len("NOTE:Любит ша".encode()),
    # «Любит| шахматы»: пробел после свёртки — часть текста, он остаётся.
    "before_space": len("NOTE:Любит".encode()),
    # Между двумя байтами буквы «х».
    "inside_letter": len("NOTE:Любит ша".encode()) + 1,
}


@pytest.mark.parametrize("version", ["3.0", "4.0"])
@pytest.mark.parametrize("eol", ["\r\n", "\n"], ids=["crlf", "lf"])
@pytest.mark.parametrize("indent", [b" ", b"\t"], ids=["space", "tab"])
@pytest.mark.parametrize("place", list(FOLD_PLACES))
def test_folded_line_is_joined_without_the_fold_whitespace(
    version: str, eol: str, indent: bytes, place: str
) -> None:
    line = f"NOTE:{FOLDED_NOTE}".encode()
    cut = FOLD_PLACES[place]
    folded = line[:cut] + eol.encode("ascii") + indent + line[cut:]
    if place == "inside_letter":
        # Обе половины по отдельности — не UTF-8: буква и правда разорвана.
        with pytest.raises(UnicodeDecodeError):
            line[:cut].decode("utf-8")

    found = only(
        card("FN:Иванов Пётр", folded, "TEL;TYPE=CELL:+7 000 111-22-33", version=version, eol=eol)
    )

    assert found.notes == (FOLDED_NOTE,)
    assert found.name == "Иванов Пётр"
    assert found.phones == (Phone("+7 000 111-22-33", "CELL"),)


def test_line_folded_several_times_is_joined() -> None:
    line = f"NOTE:{FOLDED_NOTE}".encode()
    cuts = [FOLD_PLACES["before_space"], FOLD_PLACES["inside_letter"], len(line) - 3]
    edges = [0, *cuts, len(line)]
    folded = b"\r\n ".join(line[start:end] for start, end in zip(edges, edges[1:], strict=False))

    assert only(card("FN:Иванов Пётр", folded)).notes == (FOLDED_NOTE,)


# --- экранирование 3.0/4.0 ---------------------------------------------------------------------


@pytest.mark.parametrize("version", ["3.0", "4.0"])
@pytest.mark.parametrize(
    ("written", "text"),
    [
        (r"Первая строка\nВторая строка", "Первая строка\nВторая строка"),
        (r"Первая строка\NВторая строка", "Первая строка\nВторая строка"),
        (r"Любит шахматы\, играет по выходным.", "Любит шахматы, играет по выходным."),
        (r"Дети: Миша и Соня\; оба школьники.", "Дети: Миша и Соня; оба школьники."),
        (r"Папка C\\Документы", "Папка C\\Документы"),
        (r"Звонить после 18\:00", "Звонить после 18:00"),
        # Экранированная обратная черта перед буквой `n` — это черта и буква, а не перевод строки.
        (r"Папка C\\new", "Папка C\\new"),
        (
            r"Любит шахматы\, играет по выходным.\nДети: Миша и Соня\; оба школьники.",
            "Любит шахматы, играет по выходным.\nДети: Миша и Соня; оба школьники.",
        ),
    ],
    ids=[
        "newline_lower",
        "newline_upper",
        "comma",
        "semicolon",
        "backslash",
        "colon",
        "backslash_before_n",
        "note_of_two_lines",
    ],
)
def test_escaped_characters_are_unescaped(version: str, written: str, text: str) -> None:
    found = only(card("FN:Иванов Пётр", f"NOTE:{written}", version=version))

    assert found.notes == (text,)


# --- 2.1: QUOTED-PRINTABLE ---------------------------------------------------------------------


def test_quoted_printable_value_is_decoded() -> None:
    data = card(
        # «Мама» и «Привет», записанные руками.
        f"N;{QP}:;=D0=9C=D0=B0=D0=BC=D0=B0;;;",
        f"NOTE;{QP}:=D0=9F=D1=80=D0=B8=D0=B2=D0=B5=D1=82, Anna: 2+2=3D4",
        "TEL;CELL:+7 000 777 88 00",
        version="2.1",
    )

    assert parse_vcards(data) == [
        vcard(
            "Мама",
            phones=(Phone("+7 000 777 88 00", "CELL"),),
            notes=("Привет, Anna: 2+2=4",),
        )
    ]


SOFT_WRAPPED_NOTE = "Сантехник из соседнего дома"


@pytest.mark.parametrize("eol", ["\r\n", "\n"], ids=["crlf", "lf"])
@pytest.mark.parametrize(
    "cuts",
    # Каждый байт записан тремя знаками `=XX`; буква кириллицы — два байта, шесть знаков.
    [(6,), (3,), (3, 33, 69)],
    ids=["between_letters", "inside_letter", "several"],
)
def test_soft_line_break_is_joined(eol: str, cuts: tuple[int, ...]) -> None:
    value = soft_wrapped(qp(SOFT_WRAPPED_NOTE), cuts, eol)
    assert value.count(b"=" + eol.encode("ascii")) == len(cuts)

    found = only(
        card(
            b"N;" + QP.encode("ascii") + b":;" + qp("Мастер") + b";;;",
            b"NOTE;" + QP.encode("ascii") + b":" + value,
            "TEL;CELL:+7 000 999-00-11",
            version="2.1",
            eol=eol,
        )
    )

    assert found.notes == (SOFT_WRAPPED_NOTE,)
    assert found.name == "Мастер"
    assert found.phones == (Phone("+7 000 999-00-11", "CELL"),)


@pytest.mark.parametrize("line_break", [b"=0D=0A", b"=0A"], ids=["crlf", "lf"])
def test_encoded_line_break_becomes_newline(line_break: bytes) -> None:
    value = qp("Врач-терапевт.") + line_break + qp("Принимает по вторникам.")

    found = only(card("FN:Sokolova", b"NOTE;" + QP.encode("ascii") + b":" + value, version="2.1"))

    assert found.notes == ("Врач-терапевт.\nПринимает по вторникам.",)


@pytest.mark.parametrize("charset", ["UTF-8", "windows-1251"])
def test_charset_of_quoted_printable_gives_the_same_text(charset: str) -> None:
    parameters = f"CHARSET={charset};ENCODING=QUOTED-PRINTABLE".encode("ascii")
    name = b";".join([qp("Иванов", charset), qp("Пётр", charset), qp("Сергеевич", charset)])
    note = soft_wrapped(qp("Любит шахматы.\nИграет по выходным.", charset), [21], "\r\n")
    if charset == "windows-1251":
        # Те же байты как UTF-8 не читаются: без `CHARSET` текст не восстановить.
        with pytest.raises(UnicodeDecodeError):
            "Иванов".encode(charset).decode("utf-8")

    found = only(
        card(
            b"N;" + parameters + b":" + name + b";;",
            b"NOTE;" + parameters + b":" + note,
            b"ORG;" + parameters + b":" + qp("Альфа-Право", charset),
            version="2.1",
        )
    )

    assert found.name == "Иванов Пётр Сергеевич"
    assert found.notes == ("Любит шахматы.\nИграет по выходным.",)
    assert found.organization == "Альфа-Право"


# --- несколько NOTE ---------------------------------------------------------------------------


def test_every_note_is_kept_in_order() -> None:
    data = card(
        "FN:Иванов Пётр",
        "NOTE:Познакомились на конференции в Казани.",
        "TEL;TYPE=CELL:+7 000 111-22-33",
        r"NOTE:Любит шахматы\, играет по выходным.",
        "NOTE:Третья заметка",
    )

    assert only(data).notes == (
        "Познакомились на конференции в Казани.",
        "Любит шахматы, играет по выходным.",
        "Третья заметка",
    )


def test_every_quoted_printable_note_is_kept_in_order() -> None:
    data = card(
        "FN:Ivanov",
        b"NOTE;" + QP.encode("ascii") + b":" + qp("Познакомились на конференции в Казани."),
        b"NOTE;" + QP.encode("ascii") + b":" + qp("Любит шахматы, играет по выходным."),
        version="2.1",
    )

    assert only(data).notes == (
        "Познакомились на конференции в Казани.",
        "Любит шахматы, играет по выходным.",
    )


# --- телефоны ----------------------------------------------------------------------------------

# Четыре записи телефона из тикета: версия, строка, ожидаемый телефон.
TICKET_PHONES = [
    ("2.1", "TEL;CELL:+7 000 111-22-33", Phone("+7 000 111-22-33", "CELL")),
    ("3.0", "TEL;TYPE=WORK,VOICE:8 (000) 444-55-66", Phone("8 (000) 444-55-66", "WORK")),
    (
        "3.0",
        "TEL;type=HOME;type=VOICE;type=pref:(000) 777-88-99",
        Phone("(000) 777-88-99", "HOME"),
    ),
    (
        "4.0",
        'TEL;VALUE=uri;TYPE="cell,voice":tel:+7-000-123-45-67',
        Phone("+7-000-123-45-67", "CELL"),
    ),
]


@pytest.mark.parametrize(
    ("version", "line", "phone"),
    [
        *TICKET_PHONES,
        ("3.0", "TEL;TYPE=VOICE,WORK:8 (000) 444-55-66", Phone("8 (000) 444-55-66", "WORK")),
        ("3.0", "TEL;type=pref;type=HOME:(000) 777-88-99", Phone("(000) 777-88-99", "HOME")),
        ("3.0", "TEL;type=MAIN:8 (000) 555-66-77", Phone("8 (000) 555-66-77", "MAIN")),
        ("3.0", "TEL;TYPE=fax:8 (000) 555-66-78", Phone("8 (000) 555-66-78", "FAX")),
        ("2.1", "TEL;HOME;VOICE:(000) 777-88-99", Phone("(000) 777-88-99", "HOME")),
        ("3.0", "TEL:+7 000 333-44-55", Phone("+7 000 333-44-55", "")),
        ("4.0", "TEL;VALUE=uri:tel:+7-000-222-33-44", Phone("+7-000-222-33-44", "")),
    ],
    ids=[
        "v21_cell",
        "v30_work_voice",
        "v30_home_voice_pref",
        "v40_uri_cell_voice",
        "v30_voice_before_work",
        "v30_pref_before_home",
        "v30_main",
        "v30_fax_lower_case",
        "v21_home_voice",
        "v30_no_label",
        "v40_uri_no_label",
    ],
)
def test_phone_value_and_label(version: str, line: str, phone: Phone) -> None:
    found = only(card("FN:Contact", line, version=version))

    assert found.phones == (phone,)


def test_phones_are_kept_in_order() -> None:
    lines = [line for _, line, _ in TICKET_PHONES]

    found = only(card("FN:Contact", *lines))

    assert found.phones == tuple(phone for _, _, phone in TICKET_PHONES)


# --- группы Apple ------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("label_line", "label"),
    [
        ("item1.X-ABLabel:дача", "дача"),
        ("item1.X-ABLabel:_$!<Work>!$_", "WORK"),
    ],
    ids=["own_label", "apple_work"],
)
def test_group_label_becomes_phone_label(label_line: str, label: str) -> None:
    data = card("N:Смирнова;Анна;;;", "item1.TEL:+7 000 222-33-55", label_line)

    assert only(data).phones == (Phone("+7 000 222-33-55", label),)


def test_group_labels_go_to_the_phones_of_their_groups() -> None:
    data = card(
        "N:Смирнова;Анна;;;",
        "TEL;type=CELL;type=VOICE;type=pref:+7 000 222-33-44",
        "item1.TEL:+7 000 222-33-55",
        "item1.X-ABLabel:дача",
        "item2.TEL:+7 000 222-33-66",
        "item2.X-ABLabel:_$!<Work>!$_",
        "TEL;type=HOME:+7 000 222-33-77",
    )

    assert only(data).phones == (
        Phone("+7 000 222-33-44", "CELL"),
        Phone("+7 000 222-33-55", "дача"),
        Phone("+7 000 222-33-66", "WORK"),
        Phone("+7 000 222-33-77", "HOME"),
    )


# --- email -------------------------------------------------------------------------------------


def test_every_email_is_kept_in_order() -> None:
    data = card(
        "FN:Иванов Пётр",
        "EMAIL;type=INTERNET;type=HOME;type=pref:petr@example.com",
        "TEL;type=CELL:+7 000 111-22-33",
        "EMAIL;TYPE=WORK:ivanov.petr@example.org",
        "EMAIL:p.ivanov@example.net",
    )

    assert only(data).emails == (
        "petr@example.com",
        "ivanov.petr@example.org",
        "p.ivanov@example.net",
    )


# --- день рождения -----------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("line", "birthday"),
    [
        ("BDAY:1985-03-14", "1985-03-14"),
        ("BDAY:19850314", "1985-03-14"),
        ("BDAY:1985-03-14T00:00:00Z", "1985-03-14"),
        ("BDAY;value=date:1985-03-14", "1985-03-14"),
        ("BDAY;X-APPLE-OMIT-YEAR=1604:1604-07-01", "--07-01"),
        ("BDAY:--0701", "--07-01"),
        ("BDAY:--07-01", "--07-01"),
        ("BDAY:около 1980 года", "около 1980 года"),
        ("BDAY;VALUE=text:весной", "весной"),
    ],
    ids=[
        "iso",
        "basic",
        "with_time",
        "iso_with_value_parameter",
        "apple_omit_year",
        "no_year_basic",
        "no_year_extended",
        "text_with_digits",
        "text",
    ],
)
def test_birthday(line: str, birthday: str) -> None:
    assert only(card("FN:Смирнова Анна", line)).birthday == birthday


# --- организация, должность, прозвище, сайт, адрес --------------------------------------------


def test_org_components_are_joined_with_comma() -> None:
    found = only(card("FN:Иванов Пётр", "ORG:Альфа-Право;Юридический отдел"))

    assert found.organization == "Альфа-Право, Юридический отдел"


def test_title_nickname_and_urls_are_values() -> None:
    data = card(
        "FN:Соколова Мария",
        "ORG:Вектор",
        "TITLE:Врач-терапевт",
        "NICKNAME:Маша",
        "URL:https://ulybka.example.com",
        "URL;type=WORK:http://example.org/maria?page=1",
    )

    assert parse_vcards(data) == [
        vcard(
            "Соколова Мария",
            organization="Вектор",
            title="Врач-терапевт",
            nickname="Маша",
            urls=("https://ulybka.example.com", "http://example.org/maria?page=1"),
        )
    ]


def test_adr_keeps_non_empty_components() -> None:
    found = only(card("FN:Стоматология «Улыбка»", r"ADR:;;ул. Лесная\, д. 5;Москва;;;Россия"))

    assert found.addresses == ("ул. Лесная, д. 5, Москва, Россия",)


def test_every_address_is_kept_in_order() -> None:
    data = card(
        "FN:Иванов Пётр",
        r"ADR;type=WORK;type=pref:;;ул. Лесная\, д. 5;Москва;;;Россия",
        "ADR;type=HOME:;;пр. Мира 10;Казань;;420000;",
    )

    assert only(data).addresses == (
        "ул. Лесная, д. 5, Москва, Россия",
        "пр. Мира 10, Казань, 420000",
    )


# --- фото --------------------------------------------------------------------------------------


def test_folded_base64_photo_is_skipped() -> None:
    first = (
        "N:Иванов;Пётр;Сергеевич;;",
        "TEL;type=CELL:+7 (000) 111-22-33",
    )
    last = (
        "NOTE:Любит шахматы.",
        "EMAIL:petr@example.com",
    )
    photo = base64_lines("PHOTO;ENCODING=b;TYPE=JPEG:")
    second = card("FN:Мама", "TEL;type=HOME:(000) 777-88-99")

    with_photo = parse_vcards(card(*first, photo, *last) + second)

    assert with_photo == parse_vcards(card(*first, *last) + second)
    assert with_photo == [
        vcard(
            "Иванов Пётр Сергеевич",
            phones=(Phone("+7 (000) 111-22-33", "CELL"),),
            emails=("petr@example.com",),
            notes=("Любит шахматы.",),
        ),
        vcard("Мама", phones=(Phone("(000) 777-88-99", "HOME"),)),
    ]


@pytest.mark.parametrize("eol", ["\r\n", "\n"], ids=["crlf", "lf"])
def test_base64_photo_of_version_21_with_blank_line_is_skipped(eol: str) -> None:
    name = b"N;" + QP.encode("ascii") + b":;" + qp("Мама") + b";;;"
    # После данных фото — пустая строка: так пишет Android. Последняя строка данных кончается
    # на `=`, но это не мягкий перенос.
    photo = base64_lines("PHOTO;ENCODING=BASE64;JPEG:", eol) + eol.encode("ascii")
    assert photo.rstrip().endswith(b"=")
    note = b"NOTE;" + QP.encode("ascii") + b":" + qp("Звонить по вечерам.")
    second = card("FN:Smith John", "TEL;CELL:+44 20 7946 0958", version="2.1", eol=eol)

    with_photo = parse_vcards(
        card(
            name,
            "TEL;HOME:(000) 777-88-99",
            photo,
            "TEL;CELL:+7 000 777 88 00",
            note,
            version="2.1",
            eol=eol,
        )
        + second
    )

    assert with_photo == [
        vcard(
            "Мама",
            phones=(Phone("(000) 777-88-99", "HOME"), Phone("+7 000 777 88 00", "CELL")),
            notes=("Звонить по вечерам.",),
        ),
        vcard("Smith John", phones=(Phone("+44 20 7946 0958", "CELL"),)),
    ]


# --- кодировка файла ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("bom", "encoding"),
    [
        (codecs.BOM_UTF8, "utf-8"),
        (codecs.BOM_UTF16_LE, "utf-16-le"),
        (codecs.BOM_UTF16_BE, "utf-16-be"),
    ],
    ids=["utf8_bom", "utf16_le_bom", "utf16_be_bom"],
)
def test_file_with_bom_is_read(bom: bytes, encoding: str) -> None:
    text = card(
        "N:Иванов;Пётр;Сергеевич;;",
        "TEL;type=CELL:+7 (000) 111-22-33",
        r"NOTE:Любит шахматы\, играет по выходным.",
    ) + card("FN:Мама")

    data = bom + text.decode("utf-8").encode(encoding)

    assert parse_vcards(data) == [
        vcard(
            "Иванов Пётр Сергеевич",
            phones=(Phone("+7 (000) 111-22-33", "CELL"),),
            notes=("Любит шахматы, играет по выходным.",),
        ),
        vcard("Мама"),
    ]


# --- данные без карточек и оборванные карточки ------------------------------------------------


@pytest.mark.parametrize(
    "data",
    [
        b"",
        b"\r\n\r\n",
        "Это не выгрузка контактов, а просто текст.\n".encode(),
        b"\x00\x01\x02\x80\x81\xfe\xff\xfa garbage \xc3\x28\n",
        b"%PDF-1.7\n%\xe2\xe3\xcf\xd3\n1 0 obj\n<< /Type /Catalog >>\nendobj\n",
        "VERSION:3.0\r\nFN:Иванов Пётр\r\nTEL:+7 000 111-22-33\r\n".encode(),
        b"Name,Given Name,Notes\r\nIvanov,Petr,likes chess\r\n",
    ],
    ids=["empty", "blank_lines", "plain_text", "binary", "pdf", "properties_without_begin", "csv"],
)
def test_data_without_cards_gives_empty_list(data: bytes) -> None:
    assert parse_vcards(data) == []


@pytest.mark.parametrize("ending", ["\r\n", ""], ids=["with_line_end", "without_line_end"])
def test_card_cut_off_without_end_is_returned(ending: str) -> None:
    whole = card("FN:Иванов Пётр", "TEL;type=CELL:+7 000 111-22-33")
    cut = f"BEGIN:VCARD\r\nVERSION:3.0\r\nFN:Мама\r\nTEL;type=HOME:(000) 777-88-99{ending}".encode()

    assert parse_vcards(whole + cut) == [
        vcard("Иванов Пётр", phones=(Phone("+7 000 111-22-33", "CELL"),)),
        vcard("Мама", phones=(Phone("(000) 777-88-99", "HOME"),)),
    ]
    assert parse_vcards(cut) == [vcard("Мама", phones=(Phone("(000) 777-88-99", "HOME"),))]


@pytest.mark.parametrize(
    "line",
    [
        b"NOTE:\xff\xfe\x80 broken bytes",
        b"NOTE;ENCODING=QUOTED-PRINTABLE:=ZZ=D0 broken",
        b"a line without a colon",
        b":value without a name",
        b"BDAY:",
        b"TEL;TYPE=:",
        b"PHOTO;ENCODING=b:@@@ not base64 @@@",
    ],
    ids=[
        "bytes_not_utf8",
        "broken_quoted_printable",
        "no_colon",
        "no_name",
        "empty_birthday",
        "empty_parameter",
        "broken_base64",
    ],
)
def test_broken_line_does_not_raise(line: bytes) -> None:
    data = card("FN:Иванов Пётр", line) + card("FN:Мама")

    cards = parse_vcards(data)

    assert [found.name for found in cards] == ["Иванов Пётр", "Мама"]
