"""Синтетические выгрузки vCard в тех видах, которые дают iPhone и Android.

На них проверяются импорт, прототипы и чат на живой модели; настоящие выгрузки владельца
в репозиторий не попадают. Люди вымышлены: телефоны — с кодом 000, который операторам
не выдаётся, зарубежный — из диапазона для вымышленных номеров, email — на example.com/org/net.
Состав и неудобные случаи (тёзки, один человек в двух выгрузках, номера в разной записи,
карточка без имени) перечислены в issue #12. Как выглядит каждая выгрузка — в исследовании
к issue #3.
"""

from __future__ import annotations

import base64

_EOL = b"\r\n"
_FOLD_OCTETS = 75
_SOFT_BREAK_CHARS = 66
_BASE64_LINE_CHARS = 72
# «Фото»: байты с началом и концом JPEG, одни и те же при каждом вызове.
_PHOTO = base64.b64encode(b"\xff\xd8\xff\xe0" + bytes(range(256)) + b"\xff\xd9").decode("ascii")


def sample_exports() -> dict[str, bytes]:
    """Три выгрузки: имя файла и его байты."""
    return {
        "iphone.vcf": _iphone_export(),
        "android.vcf": _android_export(),
        "vcard4.vcf": _vcard4_export(),
    }


# --- iPhone: vCard 3.0, как пишет «Контакты → Lists → Export» ------------------------------


def _iphone_export() -> bytes:
    cards = [
        [
            "N:Иванов;Пётр;Сергеевич;;",
            "FN:Пётр Сергеевич Иванов",
            "ORG:Альфа-Право;",
            "TITLE:Юрист",
            "EMAIL;type=INTERNET;type=HOME;type=pref:petr@example.com",
            "TEL;type=CELL;type=VOICE;type=pref:+7 (000) 111-22-33",
            "TEL;type=WORK;type=VOICE:8 (000) 444-55-66",
            "BDAY:1985-03-14",
            "NOTE:Любит шахматы\\, играет по выходным.\\nДети: Миша и Соня\\; оба школьники.",
            f"PHOTO;ENCODING=b;TYPE=JPEG:{_PHOTO}",
        ],
        [
            "N:Смирнова;Анна;;;",
            "FN:Анна Смирнова",
            "TEL;type=CELL;type=VOICE;type=pref:+7 000 222-33-44",
            "item1.TEL:+7 000 222-33-55",
            "item1.X-ABLabel:дача",
            "BDAY;X-APPLE-OMIT-YEAR=1604:1604-07-01",
        ],
        [
            "N:Кузнецов;Олег;;;",
            "FN:Олег Кузнецов",
            "ORG:Вектор;",
            "TEL;type=CELL;type=VOICE;type=pref:+7 000 333-44-55",
        ],
        [
            "N:;;;;",
            "FN:Стоматология «Улыбка»",
            "ORG:Стоматология «Улыбка»;",
            "TEL;type=MAIN:8 (000) 555-66-77",
            "item1.ADR;type=WORK;type=pref:;;ул. Лесная\\, д. 5;Москва;;;Россия",
            "item1.X-ABADR:ru",
            "item2.URL;type=pref:https\\://ulybka.example.com",
            "item2.X-ABLabel:_$!<HomePage>!$_",
            "X-ABShowAs:COMPANY",
        ],
    ]
    return _text_export("3.0", ["PRODID:-//Apple Inc.//iPhone OS 18.1.1//EN"], cards)


def _text_export(version: str, first_lines: list[str], cards: list[list[str]]) -> bytes:
    """Выгрузка 3.0 или 4.0: карточки строками в UTF-8, длинные строки свёрнуты."""
    lines: list[bytes] = []
    for card in cards:
        for line in ("BEGIN:VCARD", f"VERSION:{version}", *first_lines, *card, "END:VCARD"):
            lines += _folded(line)
    return _file_bytes(lines)


def _folded(line: str) -> list[bytes]:
    """Свёртка 3.0: продолжение строки начинается с пробела; буквы не разрываются."""
    pieces = [b""]
    for char in line:
        encoded = char.encode("utf-8")
        if len(pieces[-1]) + len(encoded) > _FOLD_OCTETS:
            pieces.append(b" ")
        pieces[-1] += encoded
    return pieces


# --- Android: vCard 2.1, как пишет экспорт AOSP ---------------------------------------------


def _android_export() -> bytes:
    cards = [
        [
            _quoted("N", "Иванов", "Пётр", "Сергеевич", "", ""),
            _quoted("FN", "Иванов Пётр Сергеевич"),
            [b"TEL;CELL:8 000 111-22-33"],
            [b"EMAIL;HOME:ivanov.petr@example.org"],
            _quoted("NOTE", "Познакомились на конференции в Казани."),
            _quoted("NOTE", "Любит шахматы, играет по выходным."),
        ],
        [
            _quoted("N", "Кузнецов", "Олег", "", "", ""),
            _quoted("FN", "Кузнецов Олег"),
            [b"TEL;CELL:+7 000 666-77-88"],
        ],
        [
            [b"N:;;;;"],
            [b"FN:"],
            [b"TEL;CELL:+7 000 999-00-11"],
            _quoted("NOTE", "Сантехник"),
        ],
        [
            _quoted("N", "", "Мама", "", "", ""),
            _quoted("FN", "Мама"),
            [b"TEL;HOME:(000) 777-88-99"],
            [b"TEL;CELL:+7 000 777 88 00"],
            _photo_with_blank_line(),
        ],
        [
            [b"N:Smith;John;;;"],
            [b"FN:John Smith"],
            [b"TEL;CELL:+44 20 7946 0958"],
            [b"EMAIL;WORK:john.smith@example.com"],
        ],
    ]
    lines: list[bytes] = []
    for card in cards:
        lines += [b"BEGIN:VCARD", b"VERSION:2.1"]
        for entry in card:
            lines += entry
        lines.append(b"END:VCARD")
    return _file_bytes(lines)


def _quoted(name: str, *components: str) -> list[bytes]:
    """Свойство 2.1 с кириллицей: каждый байт — `=XX`, длинное значение — с мягкими переносами.

    Перенос может прийтись между байтами одной буквы — так пишет Android.
    """
    tokens: list[str] = []
    for index, component in enumerate(components):
        tokens += [";"] if index else []
        tokens += [f"={byte:02X}" for byte in component.encode("utf-8")]
    chunks = [""]
    for token in tokens:
        if len(chunks[-1]) + len(token) > _SOFT_BREAK_CHARS:
            chunks.append("")
        chunks[-1] += token
    head = f"{name};CHARSET=UTF-8;ENCODING=QUOTED-PRINTABLE:"
    wrapped = [chunk + "=" for chunk in chunks[:-1]] + chunks[-1:]
    return [(head + wrapped[0]).encode("ascii"), *(chunk.encode("ascii") for chunk in wrapped[1:])]


def _photo_with_blank_line() -> list[bytes]:
    """Фото 2.1: base64 строками с пробелом в начале и пустая строка после данных."""
    chunks = [
        _PHOTO[start : start + _BASE64_LINE_CHARS]
        for start in range(0, len(_PHOTO), _BASE64_LINE_CHARS)
    ]
    first = f"PHOTO;ENCODING=BASE64;JPEG:{chunks[0]}".encode("ascii")
    return [first, *(f" {chunk}".encode("ascii") for chunk in chunks[1:]), b""]


# --- vCard 4.0 ------------------------------------------------------------------------------


def _vcard4_export() -> bytes:
    cards = [
        [
            "N:Соколова;Мария;;;",
            "FN:Мария Соколова",
            "NICKNAME:Маша",
            'TEL;VALUE=uri;TYPE="cell,voice":tel:+7-000-123-45-67',
            "EMAIL:maria@example.net",
            "BDAY:--0412",
            "NOTE:Врач-терапевт.\\nПринимает по вторникам.",
        ],
        [
            "N:Смирнова;Анна;;;",
            "FN:Анна Смирнова",
            "TEL;VALUE=uri;TYPE=cell:tel:+7-000-222-33-44",
            "EMAIL:anna@example.net",
        ],
    ]
    return _text_export("4.0", [], cards)


def _file_bytes(lines: list[bytes]) -> bytes:
    return b"".join(line + _EOL for line in lines)
