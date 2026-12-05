"""Разбор выгрузок vCard 2.1, 3.0 и 4.0 — тех, что дают iPhone и Android.

Модуль знает только формат: из байтов файла получаются карточки `VCard`. О Базе и правилах
импорта он ничего не знает. Разбор идёт по байтам: свёртка строк и мягкие переносы
QUOTED-PRINTABLE могут разорвать букву посреди её байтов, поэтому в текст значение
превращается только после склейки. Справка о форматах — в исследовании к issue #3.
"""

from __future__ import annotations

import quopri
import re
from dataclasses import dataclass, field
from datetime import date


@dataclass(frozen=True)
class Phone:
    value: str
    label: str


@dataclass(frozen=True)
class VCard:
    name: str
    phones: tuple[Phone, ...]
    emails: tuple[str, ...]
    birthday: str
    organization: str
    title: str
    notes: tuple[str, ...]
    addresses: tuple[str, ...]
    urls: tuple[str, ...]
    nickname: str


def parse_vcards(data: bytes) -> list[VCard]:
    """Карточки выгрузки по порядку. Всё, что карточкой не является, пропускается."""
    # Карточки, которые ещё читаются. Их бывает несколько: в 2.1 карточка может лежать внутри
    # другой, а оборванная карточка остаётся открытой, когда уже началась следующая.
    unfinished: list[_Card] = []
    started: list[_Card] = []
    for line in _logical_lines(_as_utf8(data)):
        entry = _Property.parse(line)
        if entry is None:
            continue
        if entry.name == "BEGIN":
            unfinished.append(_Card())
            started.append(unfinished[-1])
        elif not unfinished:
            continue
        elif entry.name == "END":
            unfinished.pop()
        else:
            unfinished[-1].add(entry)
    # Карточка, оборванная без `END:VCARD`, отдаётся с тем, что успело прочитаться.
    return [card.finish() for card in started]


# --- строки ---------------------------------------------------------------------------------

_UTF16_MARKS = (b"\xff\xfe", b"\xfe\xff")
# Начало карточки в UTF-16 без BOM: так файл сохраняют некоторые старые программы.
_UTF16_BEGINNINGS = {
    "BEGIN".encode("utf-16-le"): "utf-16-le",
    "BEGIN".encode("utf-16-be"): "utf-16-be",
}
_UTF8_MARK = b"\xef\xbb\xbf"
_QUOTED_PRINTABLE = re.compile(rb"QUOTED-PRINTABLE", re.IGNORECASE)


def _as_utf8(data: bytes) -> bytes:
    """Байты выгрузки в UTF-8 без BOM и с окончаниями строк `\\n`; UTF-16 перекодируется."""
    if data.startswith(_UTF16_MARKS):
        data = data.decode("utf-16", errors="replace").encode("utf-8")
    else:
        for beginning, encoding in _UTF16_BEGINNINGS.items():
            # Чётное место: иначе это та же строка в другом порядке байтов.
            if data.find(beginning) >= 0 and data.find(beginning) % 2 == 0:
                data = data.decode(encoding, errors="replace").encode("utf-8")
                break
    return data.removeprefix(_UTF8_MARK).replace(b"\r\n", b"\n").replace(b"\r", b"\n")


def _logical_lines(data: bytes) -> list[bytes]:
    """Строки свойств: свёртка и мягкие переносы QUOTED-PRINTABLE склеены."""
    lines: list[bytes] = []
    old_folding = False
    for physical in data.split(b"\n"):
        if lines and _has_soft_break(lines[-1]):
            # Мягкий перенос: продолжение идёт без пробела в начале.
            lines[-1] = lines[-1][:-1] + physical
        elif lines and physical[:1] in (b" ", b"\t"):
            # В 2.1 строку сворачивают по пробелу, и он остаётся в значении; в 3.0 и 4.0
            # пробел добавляют при свёртке, и он удаляется.
            lines[-1] += physical if old_folding else physical[1:]
        elif physical:
            lines.append(physical)
            name, _, value = physical.upper().partition(b":")
            if name == b"BEGIN":
                old_folding = False
            elif name == b"VERSION":
                old_folding = value.strip().startswith(b"2")
    return lines


def _has_soft_break(line: bytes) -> bool:
    head, colon, _ = line.partition(b":")
    return bool(colon) and line.endswith(b"=") and _QUOTED_PRINTABLE.search(head) is not None


# --- свойство -------------------------------------------------------------------------------

_ENCODINGS = {"QUOTED-PRINTABLE", "BASE64", "B", "8BIT", "7BIT"}
_FALLBACK_CHARSET = "windows-1251"


@dataclass(frozen=True)
class _Property:
    group: str
    name: str
    types: tuple[str, ...]
    parameters: dict[str, str]
    raw: bytes

    @classmethod
    def parse(cls, line: bytes) -> _Property | None:
        colon = _find_unquoted(line, b":")
        if colon < 0:
            return None
        head = line[:colon].decode("utf-8", errors="replace")
        full_name, *chunks = _split_unquoted(head, ";")
        group, _, name = full_name.strip().rpartition(".")
        types: list[str] = []
        parameters: dict[str, str] = {}
        for chunk in chunks:
            key, equals, value = chunk.partition("=")
            key, value = key.strip().upper(), value.strip().strip('"')
            if not equals:
                # vCard 2.1 пишет типы и кодировку без имени параметра: `TEL;CELL`.
                key, value = ("ENCODING", key) if key in _ENCODINGS else ("TYPE", chunk.strip())
            if key == "TYPE":
                types += [part.strip() for part in value.split(",") if part.strip()]
            else:
                parameters[key] = value
        return cls(group.lower(), name.upper(), tuple(types), parameters, line[colon + 1 :])

    def text(self) -> str:
        """Значение свойства текстом, ещё с экранированием."""
        raw = self.raw
        quoted = self.parameters.get("ENCODING", "").upper() == "QUOTED-PRINTABLE"
        if quoted:
            raw = quopri.decodestring(raw)
        text = _decode(raw, self.parameters.get("CHARSET", ""))
        return text.replace("\r\n", "\n").replace("\r", "\n") if quoted else text


def _decode(raw: bytes, charset: str) -> str:
    for encoding in (charset, "utf-8", _FALLBACK_CHARSET):
        try:
            return raw.decode(encoding) if encoding else raw.decode()
        except (UnicodeError, LookupError):
            continue
    return raw.decode("utf-8", errors="replace")


def _find_unquoted(line: bytes, mark: bytes) -> int:
    """Место первого `mark` вне двойных кавычек; -1, если его нет."""
    quoted = False
    for index in range(len(line)):
        char = line[index : index + 1]
        if char == b'"':
            quoted = not quoted
        elif char == mark and not quoted:
            return index
    return -1


def _split_unquoted(text: str, separator: str) -> list[str]:
    parts = [""]
    quoted = False
    for char in text:
        if char == '"':
            quoted = not quoted
        if char == separator and not quoted:
            parts.append("")
        else:
            parts[-1] += char
    return parts


# --- значения -------------------------------------------------------------------------------


def _components(text: str, *, newlines: bool) -> list[str]:
    """Составное значение по `;`, которые не экранированы; каждая часть — без экранирования."""
    parts = [""]
    index = 0
    while index < len(text):
        char = text[index]
        if char == "\\" and index + 1 < len(text):
            parts[-1] += text[index : index + 2]
            index += 2
            continue
        if char == ";":
            parts.append("")
        else:
            parts[-1] += char
        index += 1
    return [_unescape(part, newlines=newlines).strip() for part in parts]


def _unescape(text: str, *, newlines: bool) -> str:
    r"""Снимает экранирование: `\,` `\;` `\\` `\:` — сам символ; `\n` — перевод строки в 3.0/4.0."""
    out: list[str] = []
    index = 0
    while index < len(text):
        char = text[index]
        if char == "\\" and index + 1 < len(text):
            following = text[index + 1]
            if following in "nN":
                out.append("\n" if newlines else char + following)
            elif following in ",;:\\":
                out.append(following)
            else:
                # Незнакомое экранирование в 3.0/4.0 — это сам символ; в 2.1 черта остаётся.
                out.append(following if newlines else char + following)
            index += 2
        else:
            out.append(char)
            index += 1
    return "".join(out)


_FULL_DATE = re.compile(r"(\d{4})-?(\d{2})-?(\d{2})(?:T.*)?")
_DATE_WITHOUT_YEAR = re.compile(r"--(\d{2})-?(\d{2})")
_APPLE_UNKNOWN_YEAR = 1604
_LEAP_YEAR = 2000


def _birthday(text: str, year_omitted: bool) -> str:
    """`ГГГГ-ММ-ДД`, `--ММ-ДД`, если год неизвестен, или текст как есть, если это не дата."""
    text = text.strip()
    full = _FULL_DATE.fullmatch(text)
    short = _DATE_WITHOUT_YEAR.fullmatch(text)
    try:
        if full is not None:
            year, month, day = (int(part) for part in full.groups())
            if year_omitted or year == _APPLE_UNKNOWN_YEAR:
                return date(_LEAP_YEAR, month, day).strftime("--%m-%d")
            return date(year, month, day).isoformat()
        if short is not None:
            month, day = (int(part) for part in short.groups())
            return date(_LEAP_YEAR, month, day).strftime("--%m-%d")
    except ValueError:
        pass  # такой даты нет в календаре
    return text


# --- карточка -------------------------------------------------------------------------------

_APPLE_LABEL = re.compile(r"_\$!<(.*)>!\$_")
_GENERIC_TYPES = {"VOICE", "PREF"}
_FAX = "FAX"
_OWN_TYPE_PREFIX = "X-"
_SEVERAL_VALUES = "; "


def _phone_label(types: tuple[str, ...]) -> str:
    """Подпись телефона по его типам: стандартная — в верхнем регистре, своя — как есть."""
    labels = [kind for kind in types if kind.upper() not in _GENERIC_TYPES]
    if any(kind.upper() == _FAX for kind in labels):
        # `TEL;WORK;FAX` — это факс на работе, а не рабочий телефон.
        return _FAX
    if not labels:
        return ""
    first = labels[0]
    own = first.upper().startswith(_OWN_TYPE_PREFIX)
    return first[len(_OWN_TYPE_PREFIX) :] if own else first.upper()


@dataclass
class _Card:
    """Карточка, пока она читается."""

    version: str = "3.0"
    structured_name: str = ""
    formatted_name: str = ""
    phones: list[tuple[str, str, str]] = field(default_factory=list)  # группа, значение, подпись
    group_labels: dict[str, str] = field(default_factory=dict)
    emails: list[str] = field(default_factory=list)
    birthday: str = ""
    organization: str = ""
    title: str = ""
    notes: list[str] = field(default_factory=list)
    addresses: list[str] = field(default_factory=list)
    urls: list[str] = field(default_factory=list)
    nickname: str = ""

    def add(self, entry: _Property) -> None:
        name = entry.name
        if name == "VERSION":
            self.version = entry.text().strip()
        elif name == "N":
            self.structured_name = " ".join(part for part in self._parts(entry)[:3] if part)
        elif name == "FN":
            self.formatted_name = self._value(entry)
        elif name == "TEL":
            value = re.sub(r"(?i)^tel:", "", self._value(entry))
            self.phones.append((entry.group, value, _phone_label(entry.types)))
        elif name == "X-ABLABEL":
            apple = _APPLE_LABEL.fullmatch(self._value(entry))
            self.group_labels[entry.group] = apple.group(1).upper() if apple else self._value(entry)
        elif name == "EMAIL":
            self.emails.append(re.sub(r"(?i)^mailto:", "", self._value(entry)))
        elif name == "BDAY":
            self.birthday = _birthday(entry.text(), "X-APPLE-OMIT-YEAR" in entry.parameters)
        elif name == "ORG":
            self.organization = _several(self.organization, self._joined(entry))
        elif name == "TITLE":
            self.title = _several(self.title, self._value(entry))
        elif name == "NOTE":
            self.notes.append(self._value(entry))
        elif name == "ADR":
            self.addresses.append(self._joined(entry))
        elif name == "URL":
            self.urls.append(self._value(entry))
        elif name == "NICKNAME" and not self.nickname:
            self.nickname = self._value(entry)

    def finish(self) -> VCard:
        phones = tuple(
            Phone(value, self.group_labels.get(group, label) if group else label)
            for group, value, label in self.phones
            if value
        )
        return VCard(
            name=self.structured_name or self.formatted_name,
            phones=phones,
            emails=tuple(email for email in self.emails if email),
            birthday=self.birthday,
            organization=self.organization,
            title=self.title,
            notes=tuple(note for note in self.notes if note),
            addresses=tuple(address for address in self.addresses if address),
            urls=tuple(url for url in self.urls if url),
            nickname=self.nickname,
        )

    @property
    def _newlines(self) -> bool:
        """В 2.1 `\\n` — не перевод строки: там его пишут в QUOTED-PRINTABLE."""
        return not self.version.startswith("2")

    def _value(self, entry: _Property) -> str:
        return _unescape(entry.text(), newlines=self._newlines).strip()

    def _parts(self, entry: _Property) -> list[str]:
        return _components(entry.text(), newlines=self._newlines)

    def _joined(self, entry: _Property) -> str:
        return ", ".join(part for part in self._parts(entry) if part)


def _several(known: str, value: str) -> str:
    """Свойство, которое встретилось ещё раз: значения остаются оба."""
    return _SEVERAL_VALUES.join(part for part in (known, value) if part)
