"""Слой Контактов: всё, что знает формат файла Контакта.

Проверка формата, которую получают файловые tools, три своих tools — завести Контакт, добавить
Запись журнала, удалить Контакт — и реестр из семи tools для каталога Базы. Формат файла —
`docs/adr/0001-contact-is-one-markdown-file.md`. Тексты для модели — на английском; названия
разделов и ключи в файле — русские.
"""

from __future__ import annotations

import json
import os
import re
import unicodedata
from collections.abc import Callable
from datetime import date
from pathlib import Path
from typing import Any

from local_agents.filetools import Root, create_atomic, file_tools, format_warning
from local_agents.toolkit import Tool, ToolError

SECTIONS = ("Контактные данные", "Факты", "Журнал")
_JOURNAL = SECTIONS[2]

BASE_INSTRUCTIONS = """\
База Контактов — каталог с файлами Markdown, по одному файлу на Контакт. Файл назван по имени \
Контакта: «Иванов Пётр Сергеевич.md». У тёзок в скобках стоит уточнение: \
«Иванов Пётр (юрист).md». Имя файла задаётся при создании и не меняется.

Пример файла Контакта:

```
# Иванов Пётр Сергеевич

## Контактные данные
- телефон: +79161234567
- телефон (рабочий): +74957654321
- email: petr@example.com
- день рождения: 1985-03-14

## Факты
- Работает юристом в «Альфа-Право», корпоративные споры.
- Жена Анна, дети: Миша (2015) и Соня (2019).

## Журнал
### 2026-12-01
Созвонились, обсудили договор аренды. Обещал прислать шаблон.

### 2026-10-12
Встретились на дне рождения Олега.
```

Формат:
- Первая строка — «# имя». Разделы «## Контактные данные», «## Факты», «## Журнал» есть всегда, \
каждый один раз и в этом порядке, даже пустые.
- Контактные данные — строки «- ключ: значение». Телефон пишется слитно, с кодом страны: \
+79161234567.
- Факт — текущее знание о Контакте, одна строка списка. Когда знание меняется, Факт правят \
на месте, а не дописывают рядом новый.
- Запись журнала — датированная заметка: что обсудили или что произошло. Она стоит под \
заголовком «### ГГГГ-ММ-ДД», новые записи сверху.

Действия:
- Найти Контакт: grep ищет по тексту внутри файлов (имя, слово из Фактов, телефон — десять \
цифр номера подряд, без кода и пробелов), glob — по имени файла.
- Прочитать Контакт: read. Перед правкой прочитай файл.
- Завести Контакт: create_contact. Сначала убедись поиском, что такого Контакта ещё нет.
- Изменить Факты, Контактные данные или имя в заголовке: edit, замена точного фрагмента.
- Добавить Запись журнала: add_journal_entry. Удалить неактуальную запись: edit с пустым \
new_string.
- Удалить Контакт целиком: delete_contact.
"""


def check_contact_format(path: str, text: str) -> list[str]:
    """Проблемы формата файла Контакта; пусто — формат цел. Файлы не на `.md` не проверяются."""
    if not path.lower().endswith(".md"):
        return []
    lines = [line.rstrip() for line in _nfc(text).split("\n")]
    problems: list[str] = []

    first = next((line for line in lines if line), "")
    if not (first.startswith("# ") and first[2:].strip()):
        problems.append("The first line must be the heading with the name: '# <name>'.")

    found = {section: _section_lines(lines, section) for section in SECTIONS}
    for section, places in found.items():
        if not places:
            problems.append(f"The section heading '## {section}' is missing.")
        elif len(places) > 1:
            problems.append(
                f"The section heading '## {section}' occurs {len(places)} times; "
                "it must occur once."
            )
    order = [places[0] for places in found.values() if places]
    if order != sorted(order):
        expected = ", ".join(f"'## {section}'" for section in SECTIONS)
        problems.append(f"The sections must go in this order: {expected}.")

    if found[_JOURNAL]:
        start = found[_JOURNAL][0]
        for index in range(start + 1, _section_end(lines, start)):
            line = lines[index]
            if line.startswith("### ") and _parse_iso(line[4:].strip()) is None:
                problems.append(
                    f"The journal entry heading {line!r} is not a date; "
                    "it must look like '### YYYY-MM-DD'."
                )
    return problems


def normalize_phone(raw: str) -> str:
    """Телефон в едином виде: `+` и цифры; страна по умолчанию — Россия."""
    digits = "".join(char for char in raw if char in "0123456789")
    if not digits:
        raise ValueError(f"{raw!r} has no digits, so it is not a phone number")
    if len(digits) > 15:
        raise ValueError(f"{raw!r} has more than 15 digits, so it is not one phone number")
    if raw.strip().startswith("+"):
        return "+" + digits
    if len(digits) == 11 and digits[0] in "78":
        return "+7" + digits[1:]
    if len(digits) == 10:
        return "+7" + digits
    # Короткий или городской номер: кода страны не угадать.
    return digits


def contact_tools(
    root: str | Path,
    *,
    max_result_chars: int = 12_000,
    today: Callable[[], date] = date.today,
) -> list[Tool]:
    """Семь tools для каталога Базы: четыре файловых с проверкой формата и три своих."""
    contacts = _Contacts(Root(root), today)
    return [
        *file_tools(root, max_result_chars=max_result_chars, check=check_contact_format),
        Tool("create_contact", _CREATE_DESCRIPTION, _CREATE_PARAMETERS, contacts.create),
        Tool("add_journal_entry", _ENTRY_DESCRIPTION, _ENTRY_PARAMETERS, contacts.add_entry),
        Tool("delete_contact", _DELETE_DESCRIPTION, _DELETE_PARAMETERS, contacts.delete),
    ]


class _Contacts:
    def __init__(self, root: Root, today: Callable[[], date]) -> None:
        self.root = root
        self.today = today

    # --- tools -------------------------------------------------------------------------

    def create(
        self,
        name: str,
        clarification: str = "",
        phones: Any = None,
        emails: Any = None,
        birthday: str = "",
        facts: Any = None,
    ) -> str:
        name = _one_line(name)
        if not name:
            raise ToolError("name is empty. Pass the full name of the person.")
        if "/" in name or "\x00" in name or name.startswith("."):
            raise ToolError(
                f"name {name!r} cannot be used as a file name: it must not contain '/' "
                "or start with a dot."
            )
        clarification = _one_line(clarification)
        if clarification.startswith("(") and clarification.endswith(")"):
            clarification = clarification[1:-1].strip()
        if "/" in clarification or "\x00" in clarification:
            raise ToolError(f"clarification {clarification!r} must not contain '/'.")

        data = [_phone_line(item) for item in _items("phones", phones, _LIST_SEPARATORS)]
        data += [_email_line(item) for item in _items("emails", emails, _LIST_SEPARATORS)]
        if birthday.strip():
            born = _parse_date(birthday)
            if born is None:
                raise ToolError(
                    f"birthday {birthday!r} is not a calendar date. Pass it as YYYY-MM-DD."
                )
            data.append(f"- день рождения: {born.isoformat()}")
        fact_lines = [f"- {fact}" for item in _items("facts", facts, "\n") if (fact := _fact(item))]

        file_name = f"{name} ({clarification}).md" if clarification else f"{name}.md"
        namesakes = self._namesakes(name)
        taken = any(_same_name(existing, file_name) for existing in namesakes)
        if namesakes and (taken or not clarification):
            listed = "".join(f"\n- {existing}" for existing in namesakes)
            raise ToolError(
                f"A contact named {name!r} already exists:{listed}\n"
                "If it is the same person, change that file with edit. If it is another "
                "person, call create_contact again with a clarification that is not in "
                "the list, for example the job or the city."
            )

        text = "\n".join(
            [
                f"# {name}",
                "",
                f"## {SECTIONS[0]}",
                *data,
                "",
                f"## {SECTIONS[1]}",
                *fact_lines,
                "",
                f"## {SECTIONS[2]}",
                "",
            ]
        )
        try:
            create_atomic(self.root.path / file_name, text)
        except FileExistsError:
            raise ToolError(
                f"{file_name} already exists. Call create_contact again with a clarification."
            ) from None
        except OSError as error:
            raise ToolError(f"{file_name} cannot be created: {error.strerror or error}.") from None
        return f"Created {file_name}."

    def add_entry(self, path: str, text: str, date: str = "") -> str:
        target = self._contact_file(path)
        rel = self.root.relative(target)
        body = text.strip()
        if not body:
            raise ToolError("text is empty. Pass the text of the journal entry.")
        day = _parse_date(date) if date.strip() else self.today()
        if day is None:
            raise ToolError(f"date {date!r} is not a calendar date. Pass it as YYYY-MM-DD.")

        old_text = self.root.read_text(target)
        new_text = _with_entry(old_text, rel, day, body)
        try:
            warning = format_warning(
                check_contact_format, rel, old_text, new_text, refusal="The entry was not added"
            )
        except ToolError as error:
            raise ToolError(f"{error}\nThe file is unchanged. Fix text and try again.") from None
        self.root.write_text(target, new_text)
        return f"Added the entry dated {day.isoformat()} to {rel}.{warning}"

    def delete(self, path: str) -> str:
        target = self._contact_file(path)
        rel = self.root.relative(target)
        if any(part.startswith(".") for part in Path(rel).parts):
            raise ToolError(f"{rel} is a hidden file, not a contact, and cannot be deleted.")
        if not rel.lower().endswith(".md"):
            raise ToolError(
                f"{rel} is not a contact file: contact files end with '.md'. Nothing is deleted."
            )
        if Path(self.root.path, path).is_symlink():
            raise ToolError(f"{path!r} is a link, not a contact file. Nothing is deleted.")
        try:
            target.unlink()
        except OSError as error:
            raise ToolError(f"{rel} cannot be deleted: {error.strerror or error}.") from None
        return f"Deleted {rel}."

    # --- общее -------------------------------------------------------------------------

    def _contact_file(self, path: str) -> Path:
        """Существующий файл внутри Базы."""
        target = self.root.resolve(path)
        if target.is_dir():
            raise ToolError(f"{path!r} is a folder, not a contact file. Use glob to find the file.")
        if not target.exists():
            raise ToolError(f"File {path!r} does not exist. Use glob to find files by name.")
        return target

    def _namesakes(self, name: str) -> list[str]:
        """Файлы в корне Базы с именем `<имя>.md` или `<имя> (<уточнение>).md`."""
        wanted = _name_key(name)
        found: list[str] = []
        for existing in os.listdir(self.root.path):
            key = _name_key(existing)
            if existing.startswith(".") or not key.endswith(".md"):
                continue
            stem = key[: -len(".md")]
            if stem == wanted or (stem.startswith(f"{wanted} (") and stem.endswith(")")):
                found.append(existing)
        return sorted(found, key=_name_key)


# --- вспомогательное -----------------------------------------------------------------------

_LIST_SEPARATORS = ",;\n"
_ISO_DATE = re.compile(r"(\d{4})-(\d{2})-(\d{2})")
_DOTTED_DATE = re.compile(r"(\d{1,2})\.(\d{1,2})\.(\d{4})")
# Номер: от `+` или первой цифры до последней цифры, внутри — обычные разделители.
_PHONE_NUMBER = re.compile(r"\+?[\s(]*[0-9](?:[0-9\s().\-–—]*[0-9])?")
_LABEL_EDGES = " \t:()[],.-–—"
_PHONE_WORDS = ("телефон", "phone")
_LIST_MARKER = re.compile(r"[-*•]\s+")


def _nfc(text: str) -> str:
    return unicodedata.normalize("NFC", text)


def _name_key(name: str) -> str:
    """Ключ сравнения имён: без учёта регистра и формы Юникода."""
    return _nfc(name).casefold()


def _same_name(left: str, right: str) -> bool:
    return _name_key(left) == _name_key(right)


def _one_line(text: str) -> str:
    """Текст в NFC, без пробелов по краям, с одним пробелом между словами."""
    return " ".join(_nfc(text).split())


def _section_lines(lines: list[str], section: str) -> list[int]:
    """Номера строк с заголовком `## <section>`."""
    return [
        index
        for index, line in enumerate(lines)
        if line.startswith("## ") and line[3:].strip() == section
    ]


def _section_end(lines: list[str], start: int) -> int:
    """Номер строки, на которой кончается раздел: следующий заголовок `## ` или конец файла."""
    for index in range(start + 1, len(lines)):
        if lines[index].startswith("## "):
            return index
    return len(lines)


def _parse_iso(text: str) -> date | None:
    match = _ISO_DATE.fullmatch(text)
    if match is None:
        return None
    year, month, day = (int(part) for part in match.groups())
    return _calendar_date(year, month, day)


def _parse_date(text: str) -> date | None:
    """Дата из `ГГГГ-ММ-ДД` или `ДД.ММ.ГГГГ`; иначе `None`."""
    text = text.strip()
    match = _DOTTED_DATE.fullmatch(text)
    if match is None:
        return _parse_iso(text)
    day, month, year = (int(part) for part in match.groups())
    return _calendar_date(year, month, day)


def _calendar_date(year: int, month: int, day: int) -> date | None:
    try:
        return date(year, month, day)
    except ValueError:
        return None


def _items(parameter: str, value: Any, separators: str) -> list[str]:
    """Элементы параметра-массива. Модель может прислать и строку — её делят `separators`."""
    if isinstance(value, str) and value.lstrip().startswith("["):
        # Массив, закодированный в JSON ещё раз.
        try:
            decoded = json.loads(value)
        except json.JSONDecodeError:
            decoded = None
        if isinstance(decoded, list):
            value = decoded
    if value is None:
        return []
    if not isinstance(value, list):
        value = [value]
    items: list[str] = []
    for item in value:
        if isinstance(item, bool) or not isinstance(item, (str, int, float)):
            raise ToolError(
                f"Parameter {parameter!r} must be an array of strings, got an item "
                f"{json.dumps(item, ensure_ascii=False, default=str)}."
            )
        parts = re.split(f"[{re.escape(separators)}]", str(item))
        items += [part.strip() for part in parts if part.strip()]
    return items


def _phone_line(item: str) -> str:
    """Строка Контактных данных из элемента `phones`: номер и, если есть, пометка при нём."""
    # Номер — тот кусок, где больше цифр: цифра может стоять и в пометке («рабочий 2»).
    numbers = sorted(
        _PHONE_NUMBER.finditer(item), key=lambda match: sum(c.isdigit() for c in match.group())
    )
    try:
        if not numbers:
            raise ValueError(f"{item!r} has no digits, so it is not a phone number")
        number = normalize_phone(numbers[-1].group())
    except ValueError:
        raise ToolError(
            f"phones item {item!r} is not a phone number. Pass one number per item, "
            "at most 15 digits, for example '+7 916 123-45-67'."
        ) from None
    label = item[: numbers[-1].start()] + " " + item[numbers[-1].end() :]
    label = label.strip(_LABEL_EDGES)
    for word in _PHONE_WORDS:
        if label.casefold().startswith(word):
            label = label[len(word) :].strip(_LABEL_EDGES)
    label = _one_line(label)
    return f"- телефон ({label}): {number}" if label else f"- телефон: {number}"


def _email_line(item: str) -> str:
    if re.fullmatch(r"[^\s@]+@[^\s@]+", item) is None:
        raise ToolError(
            f"emails item {item!r} is not an email address. Pass one address per item, "
            "for example 'name@example.com'."
        )
    return f"- email: {item}"


def _fact(line: str) -> str:
    """Текст Факта без маркера списка, который модель могла поставить сама."""
    line = _nfc(line).strip()
    marker = _LIST_MARKER.match(line)
    return line[marker.end() :].strip() if marker else line


def _with_entry(text: str, rel: str, day: date, body: str) -> str:
    """Текст файла с новой Записью журнала на её месте по дате; остальное не меняется."""
    lines = text.split("\n")
    journal = next(iter(_section_lines([line.rstrip() for line in lines], _JOURNAL)), None)
    if journal is None:
        raise ToolError(
            f"{rel} has no section '## {_JOURNAL}', so there is no place for the entry. "
            f"Read the file and restore the heading '## {_JOURNAL}' with edit."
        )
    end = _section_end(lines, journal)
    entry = [f"### {day.isoformat()}", *body.split("\n")]

    # Новые сверху: запись встаёт перед первой записью с той же или более ранней датой.
    for index in range(journal + 1, end):
        line = lines[index].rstrip()
        older = _parse_iso(line[4:].strip()) if line.startswith("### ") else None
        if older is not None and older <= day:
            above = lines[index - 1].strip()
            gap = [""] if above and index - 1 != journal else []
            return "\n".join([*lines[:index], *gap, *entry, "", *lines[index:]])

    # Старше всех записей — в конец раздела, пустые строки после него остаются на месте.
    last = end
    while last - 1 > journal and not lines[last - 1].strip():
        last -= 1
    gap = [""] if last - 1 != journal else []
    tail = lines[last:] or [""]
    return "\n".join([*lines[:last], *gap, *entry, *tail])


# --- описания для модели -------------------------------------------------------------------

_CONTACT_PATH_NOTE = "Path of the contact file relative to the base directory."

_CREATE_DESCRIPTION = (
    "Create the file of a new contact. Returns the path of the created file. If a contact "
    "with this name already exists, nothing is created and the error lists the existing "
    "files; for another person with the same name call again with clarification."
)
_CREATE_PARAMETERS = {
    "type": "object",
    "properties": {
        "name": {
            "type": "string",
            "description": "Full name of the person. It becomes the heading and the file name.",
        },
        "clarification": {
            "type": "string",
            "description": (
                "Short note that tells this person from a namesake, for example the job. "
                "It is added to the file name in brackets."
            ),
        },
        "phones": {
            "type": "array",
            "items": {"type": "string"},
            "description": (
                "Phone numbers in any notation, one per item. "
                "A label may go first: 'work: +7 495 765-43-21'."
            ),
        },
        "emails": {
            "type": "array",
            "items": {"type": "string"},
            "description": "Email addresses, one per item.",
        },
        "birthday": {"type": "string", "description": "Date of birth as YYYY-MM-DD."},
        "facts": {
            "type": "array",
            "items": {"type": "string"},
            "description": "What is known about the person, one short fact per item.",
        },
    },
    "required": ["name"],
}

_ENTRY_DESCRIPTION = (
    "Add a dated entry to the journal of a contact. The entry is placed in the journal by "
    "its date, newest first; the rest of the file stays untouched. To change or delete "
    "an existing entry use edit."
)
_ENTRY_PARAMETERS = {
    "type": "object",
    "properties": {
        "path": {"type": "string", "description": _CONTACT_PATH_NOTE},
        "text": {"type": "string", "description": "Text of the entry, without the date."},
        "date": {
            "type": "string",
            "description": "Date of the entry as YYYY-MM-DD. Default: today.",
        },
    },
    "required": ["path", "text"],
}

_DELETE_DESCRIPTION = (
    "Delete the file of a contact, that is the whole contact. To delete a part of "
    "a contact use edit."
)
_DELETE_PARAMETERS = {
    "type": "object",
    "properties": {"path": {"type": "string", "description": _CONTACT_PATH_NOTE}},
    "required": ["path"],
}
