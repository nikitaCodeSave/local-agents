"""Слой Контактов: всё, что знает формат файла Контакта.

Вид файла (`Contact`, `read_contact`, имя файла, запись дня рождения) — им пользуются и tools,
и импорт. Проверка формата, которую получают файловые tools. Три своих tools — завести Контакт,
добавить Запись журнала, удалить Контакт — и реестр из семи tools для каталога Базы. Формат
файла — `docs/adr/0001-contact-is-one-markdown-file.md`. Тексты для модели — на английском;
названия разделов и ключи в файле — русские.
"""

from __future__ import annotations

import contextlib
import json
import os
import re
import unicodedata
from collections.abc import Callable
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from typing import Any

from local_agents.filetools import Root, create_atomic, file_tools, format_warning
from local_agents.toolkit import Tool, ToolError

SECTIONS = ("Контактные данные", "Факты", "Журнал")
_CONTACT_DATA, _FACTS, _JOURNAL = SECTIONS
_PHONE_KEY, _EMAIL_KEY, _BIRTHDAY_KEY = "телефон", "email", "день рождения"
# Строка Контактных данных: `- ключ: значение` или `- ключ (пометка): значение`. Владелец
# пишет её и руками: другой маркер списка, заглавная буква, пробелы — не помеха.
_DATA_LINE = re.compile(r"[-*]\s*([^:(]+?)\s*(?:\((.*?)\))?\s*:\s*(.*)")
_BIRTHDAY_WITHOUT_YEAR = re.compile(r"--(\d{2})-?(\d{2})")
_LEAP_YEAR = 2000  # в нём есть 29 февраля

BASE_INSTRUCTIONS = """\
База Контактов — каталог с файлами Markdown, по одному файлу на Контакт. Файл назван по имени \
Контакта: «Иванов Пётр Сергеевич.md». У тёзок в скобках стоит Уточнение: \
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
- День рождения пишется как ГГГГ-ММ-ДД; если год неизвестен — как --ММ-ДД.
- Факт — текущее знание о Контакте, одна строка списка. Когда знание меняется, Факт правят \
на месте, а не дописывают рядом новый.
- Запись журнала — датированная заметка: что обсудили или что произошло. Она стоит под \
заголовком «### ГГГГ-ММ-ДД», новые записи сверху.

Действия:
- Найти Контакт: grep ищет по тексту внутри файлов, glob — по имени файла. Имена в Базе \
записаны как «Фамилия Имя Отчество», а владелец может назвать их в другом порядке, поэтому ищи \
по одному слову — фамилии или имени, а не по всей фразе. Телефон ищи по последним семи цифрам \
подряд, без пробелов и дефисов. Не нашлось — попробуй другое слово, прежде чем отвечать «нет». \
Нашлось несколько файлов с одним именем — это тёзки, разные люди: прочитай каждый и скажи \
владельцу про всех.
- Прочитать Контакт: read. Перед правкой прочитай файл. Длинный файл read показывает не \
целиком — об этом говорит последняя строка результата в квадратных скобках. Пока файл показан \
не весь, не говори, что в нём чего-то нет: найди нужное слово через grep с path этого файла.
- Завести Контакт: create_contact. Сначала убедись поиском, что такого Контакта ещё нет. \
Телефон передавай так, как его назвал владелец, цифра в цифру: к единому виду его приведёт tool.
- Изменить Факты, Контактные данные или имя в заголовке: edit, замена точного фрагмента.
- Добавить Запись журнала: add_journal_entry. Дата записи — день, когда это случилось или \
было сказано, обычно сегодня; дату будущей встречи или срока оставляй в тексте записи. \
Удалить неактуальную запись: edit с пустым new_string.
- Удалить Контакт целиком: delete_contact.
"""


@dataclass(frozen=True)
class Contact:
    """Контакт так, как он записывается в новый файл: без Журнала."""

    name: str
    phones: tuple[tuple[str, str], ...] = ()  # (номер в едином виде, пометка или "")
    emails: tuple[str, ...] = ()
    birthday: str = ""
    facts: tuple[str, ...] = ()

    def text(self) -> str:
        """Текст файла Контакта с пустым Журналом. Каждое значение занимает одну строку."""
        data_lines = [
            f"- {_PHONE_KEY} ({one_line(label)}): {one_line(number)}"
            if label
            else f"- {_PHONE_KEY}: {one_line(number)}"
            for number, label in self.phones
        ]
        data_lines += [f"- {_EMAIL_KEY}: {one_line(email)}" for email in self.emails]
        if self.birthday:
            data_lines.append(f"- {_BIRTHDAY_KEY}: {one_line(self.birthday)}")
        lines = [
            f"# {one_line(self.name)}",
            "",
            f"## {_CONTACT_DATA}",
            *data_lines,
            "",
            f"## {_FACTS}",
            *(f"- {one_line(fact)}" for fact in self.facts),
            "",
            f"## {_JOURNAL}",
            "",
        ]
        return "\n".join(lines)


def read_contact(text: str) -> Contact:
    """Имя, Контактные данные и Факты из текста файла Контакта; чего нет в файле — пусто."""
    lines = [line.rstrip() for line in _nfc(text).split("\n")]
    first = next((line for line in lines if line), "")
    phones: list[tuple[str, str]] = []
    emails: list[str] = []
    birthday = ""
    for line in _section_body(lines, _CONTACT_DATA):
        entry = _DATA_LINE.fullmatch(line)
        if entry is None:
            continue
        key, label, value = entry.group(1).lower(), entry.group(2) or "", entry.group(3).strip()
        if key == _PHONE_KEY:
            phones.append((value, label))
        elif key == _EMAIL_KEY:
            emails.append(value)
        elif key == _BIRTHDAY_KEY:
            birthday = value
    facts = [line[2:].strip() for line in _section_body(lines, _FACTS) if line.startswith("- ")]
    return Contact(
        name=first[2:].strip() if first.startswith("# ") else "",
        phones=tuple(phones),
        emails=tuple(emails),
        birthday=birthday,
        facts=tuple(facts),
    )


def contact_file_name(name: str, clarification: str = "") -> str:
    """Имя файла Контакта: по имени, тёзки — с Уточнением в скобках."""
    return f"{name} ({clarification}).md" if clarification else f"{name}.md"


def birthday_as_stored(text: str) -> str | None:
    """День рождения в том виде, в каком он лежит в файле; `None`, если это не дата.

    `ГГГГ-ММ-ДД`, а когда год неизвестен — `--ММ-ДД`. Принимаются ещё `ДД.ММ.ГГГГ` и `--ММДД`.
    """
    text = text.strip()
    without_year = _BIRTHDAY_WITHOUT_YEAR.fullmatch(text)
    if without_year is not None:
        month, day = (int(part) for part in without_year.groups())
        known = _calendar_date(_LEAP_YEAR, month, day)
        return known.strftime("--%m-%d") if known else None
    full = _given_date(text)
    return full.isoformat() if full else None


def is_namesake_file(file_name: str, name: str) -> bool:
    """Файл назван по этому имени — с Уточнением или без; регистр и форма Юникода не важны."""
    key, wanted = name_key(file_name), name_key(name)
    if not _is_markdown(key):
        return False
    stem = key[: -len(".md")]
    return stem == wanted or (stem.startswith(f"{wanted} (") and stem.endswith(")"))


def check_contact_format(path: str, text: str) -> list[str]:
    """Проблемы формата файла Контакта; пусто — формат цел. Файлы не на `.md` не проверяются."""
    if not _is_markdown(path):
        return []
    lines = [line.rstrip() for line in _nfc(text).split("\n")]
    problems: list[str] = []

    first = next((line for line in lines if line), "")
    if not (first.startswith("# ") and first[2:].strip()):
        problems.append("The first line must be the heading with the name: '# <name>'.")

    found = {section: _heading_indexes(lines, section) for section in SECTIONS}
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
            if _is_entry_heading(line) and _entry_day(line) is None:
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
        name = one_line(name)
        if not name:
            raise ToolError("name is empty. Pass the full name of the person.")
        if "/" in name or "\x00" in name or name.startswith("."):
            raise ToolError(
                f"name {name!r} cannot be used as a file name: it must not contain '/' "
                "or start with a dot."
            )
        clarification = one_line(clarification)
        if clarification.startswith("(") and clarification.endswith(")"):
            clarification = clarification[1:-1].strip()
        if "/" in clarification or "\x00" in clarification:
            raise ToolError(f"clarification {clarification!r} must not contain '/'.")

        born = birthday_as_stored(birthday) if birthday.strip() else ""
        if born is None:
            raise ToolError(
                f"birthday {birthday!r} is not a calendar date. Pass it as YYYY-MM-DD, "
                "or as --MM-DD when the year is unknown."
            )
        contact = Contact(
            name=name,
            phones=tuple(_phone(item) for item in _items("phones", phones, _LIST_SEPARATORS)),
            emails=tuple(_email(item) for item in _items("emails", emails, _LIST_SEPARATORS)),
            birthday=born,
            facts=tuple(
                fact
                for item in _items("facts", facts, "\n")
                for line in item.split("\n")
                if (fact := clean_fact(line))
            ),
        )

        file_name = contact_file_name(name, clarification)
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

        try:
            create_atomic(self.root.path / file_name, contact.text())
        except FileExistsError:
            raise ToolError(
                f"{file_name} already exists. Call create_contact again with a clarification."
            ) from None
        except OSError as error:
            raise ToolError(
                f"{file_name} cannot be created: {error.strerror or error}. "
                "Try a shorter name without special characters."
            ) from None
        # Телефоны — в том виде, в каком они записаны: модель перескажет их владельцу.
        stored = ", ".join(number for number, _ in contact.phones)
        return f"Created {file_name}." + (f" Phones are stored as: {stored}." if stored else "")

    def add_entry(self, path: str, text: str, date: str = "") -> str:
        target = self._contact_file(path, add_extension=True)
        rel = self.root.relative(target)
        body = text.strip()
        if not body:
            raise ToolError("text is empty. Pass the text of the journal entry.")
        # Заголовок внутри записи разрезал бы «Журнал»: следующие записи встали бы не туда.
        heading = next((line for line in body.split("\n") if _HEADING_LINE.match(line)), None)
        if heading is not None:
            raise ToolError(
                f"text has the heading line {heading!r}, which would break the format of "
                f"{rel}. The file is unchanged. An entry is plain text: remove the leading "
                "'#' from that line and try again."
            )
        today = self.today()
        day = _given_date(date) if date.strip() else today
        if day is None:
            raise ToolError(f"date {date!r} is not a calendar date. Pass it as YYYY-MM-DD.")
        if day > today:
            # Журнал — о том, что уже было; будущая дата — это дата из текста записи.
            raise ToolError(
                f"date {date!r} is in the future (today is {today.isoformat()}). A journal "
                "entry records what already happened: leave date out to use today and keep "
                "the planned date in the text."
            )

        new_text = _with_entry(self.root.read_text(target), rel, day, body)
        self.root.write_text(target, new_text)
        # Сама запись формат не ломает; предупреждение — о файле, сломанном до неё.
        warning = format_warning(rel, check_contact_format(rel, new_text))
        return f"Added the entry dated {day.isoformat()} to {rel}.{warning}"

    def delete(self, path: str) -> str:
        target = self._contact_file(path)
        rel = self.root.relative(target)
        if Path(self.root.path, path).is_symlink():
            raise ToolError(
                f"{path!r} is a link, not a contact file. Nothing is deleted. "
                f"The contact file itself is {rel}."
            )
        try:
            target.unlink()
        except OSError as error:
            raise ToolError(
                f"{rel} cannot be deleted: {error.strerror or error}. "
                "Tell the user that the file is still there."
            ) from None
        return f"Deleted {rel}."

    # --- общее -------------------------------------------------------------------------

    def _contact_file(self, path: str, *, add_extension: bool = False) -> Path:
        """Существующий файл Контакта внутри Базы: `.md`, без имён с точкой в начале пути."""
        target = self.root.resolve(path)
        if add_extension and not target.exists() and not _is_markdown(path):
            # Имя Контакта вместо имени файла — намерение очевидно.
            path += ".md"
            target = self.root.resolve(path)
        if target.is_dir():
            raise ToolError(f"{path!r} is a folder, not a contact file. Use glob to find the file.")
        rel = self.root.relative(target)
        # Точка проверяется и в переданном пути: скрытое имя может вести к обычному файлу.
        given = os.path.relpath(path, self.root.path) if os.path.isabs(path) else path
        parts = (*Path(given).parts, *Path(rel).parts)
        if any(part.startswith(".") and part not in (".", "..") for part in parts):
            raise ToolError(
                f"{path!r} is a hidden file, not a contact file. Use glob to find contact files."
            )
        if not _is_markdown(rel):
            raise ToolError(
                f"{path!r} is not a contact file: contact files end with '.md'. "
                "Use glob to find contact files."
            )
        if not target.exists():
            raise ToolError(f"File {path!r} does not exist. Use glob to find files by name.")
        return target

    def _namesakes(self, name: str) -> list[str]:
        """Файлы в корне Базы с именем `<имя>.md` или `<имя> (<уточнение>).md`."""
        try:
            names = os.listdir(self.root.path)
        except OSError as error:
            raise ToolError(
                f"The base directory cannot be read: {error.strerror or error}. "
                "Tell the user that the contact was not created."
            ) from None
        found = [
            existing
            for existing in names
            if not existing.startswith(".") and is_namesake_file(existing, name)
        ]
        return sorted(found, key=name_key)


# --- вспомогательное -----------------------------------------------------------------------

_LIST_SEPARATORS = ",;\n"
_ISO_DATE = re.compile(r"(\d{4})-(\d{2})-(\d{2})")
_DOTTED_DATE = re.compile(r"(\d{1,2})\.(\d{1,2})\.(\d{4})")
# Номер: от `+` или первой цифры до последней цифры, внутри — обычные разделители.
_PHONE_NUMBER = re.compile(r"\+?[\s(]*[0-9](?:[0-9\s().\-–—]*[0-9])?")
_LABEL_EDGES = " \t:()[],.-–—"
_PHONE_WORDS = ("телефон", "phone")
_LIST_MARKER = re.compile(r"[-*•]\s+")
# Заголовок первого–третьего уровня: такие строки задают структуру файла Контакта.
_HEADING_LINE = re.compile(r"#{1,3}\s")
# Столько цифр в пометке телефона — уже второй номер, а не «рабочий 2» или «до 18:00».
_SECOND_NUMBER_DIGITS = 5


def _nfc(text: str) -> str:
    return unicodedata.normalize("NFC", text)


def name_key(name: str) -> str:
    """Ключ сравнения имён: без учёта регистра, формы Юникода и лишних пробелов."""
    return one_line(name).casefold()


def _same_name(left: str, right: str) -> bool:
    return name_key(left) == name_key(right)


def one_line(text: str) -> str:
    """Текст в NFC, без пробелов по краям, с одним пробелом между словами."""
    return " ".join(_nfc(text).split())


def _is_markdown(name: str) -> bool:
    return name.lower().endswith(".md")


def _heading_indexes(lines: list[str], section: str) -> list[int]:
    """Номера строк с заголовком `## <section>`."""
    return [
        index
        for index, line in enumerate(lines)
        if line.startswith("## ") and line[3:].strip() == section
    ]


def _section_body(lines: list[str], section: str) -> list[str]:
    """Строки первого раздела `## <section>` без его заголовка; раздела нет — пусто."""
    starts = _heading_indexes(lines, section)
    return lines[starts[0] + 1 : _section_end(lines, starts[0])] if starts else []


def _section_end(lines: list[str], start: int) -> int:
    """Номер строки, на которой кончается раздел: следующий заголовок `## ` или конец файла."""
    for index in range(start + 1, len(lines)):
        if lines[index].startswith("## "):
            return index
    return len(lines)


def _is_entry_heading(line: str) -> bool:
    return line.startswith("### ")


def _entry_day(line: str) -> date | None:
    """Дата Записи журнала из её заголовка; `None`, если строка — не заголовок с датой."""
    return _file_date(line[4:].strip()) if _is_entry_heading(line) else None


def _file_date(text: str) -> date | None:
    """Дата в том виде, в каком она хранится в файле: строго `ГГГГ-ММ-ДД`."""
    match = _ISO_DATE.fullmatch(text)
    if match is None:
        return None
    year, month, day = (int(part) for part in match.groups())
    return _calendar_date(year, month, day)


def _given_date(text: str) -> date | None:
    """Дата, как её прислала модель: `ГГГГ-ММ-ДД` или `ДД.ММ.ГГГГ`; иначе `None`."""
    text = text.strip()
    match = _DOTTED_DATE.fullmatch(text)
    if match is None:
        return _file_date(text)
    day, month, year = (int(part) for part in match.groups())
    return _calendar_date(year, month, day)


def _calendar_date(year: int, month: int, day: int) -> date | None:
    try:
        return date(year, month, day)
    except ValueError:
        return None


def _items(parameter: str, value: Any, separators: str) -> list[str]:
    """Элементы параметра-массива. Строку, присланную вместо массива, делят `separators`."""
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
    if isinstance(value, str):
        value = re.split(f"[{re.escape(separators)}]", value)
    elif not isinstance(value, list):
        value = [value]
    items: list[str] = []
    for item in value:
        if isinstance(item, float) and item.is_integer():
            item = int(item)
        if isinstance(item, bool) or not isinstance(item, (str, int)):
            raise ToolError(
                f"Parameter {parameter!r} must be an array of strings, got an item "
                f"{json.dumps(item, ensure_ascii=False, default=str)}."
            )
        if str(item).strip():
            items.append(str(item).strip())
    return items


def _phone(item: str) -> tuple[str, str]:
    """Номер в едином виде и пометка при нём из элемента `phones`."""
    # Номер — тот кусок, где больше цифр: цифра может стоять и в пометке («рабочий 2»).
    numbers = sorted(_PHONE_NUMBER.finditer(item), key=lambda match: _digit_count(match.group()))
    number = None
    if numbers and all(_digit_count(m.group()) < _SECOND_NUMBER_DIGITS for m in numbers[:-1]):
        with contextlib.suppress(ValueError):
            number = normalize_phone(numbers[-1].group())
    if number is None:
        raise ToolError(
            f"phones item {item!r} is not one phone number. Pass one number per item, "
            "at most 15 digits, for example '+7 916 123-45-67'."
        )
    label = item[: numbers[-1].start()] + " " + item[numbers[-1].end() :]
    label = label.strip(_LABEL_EDGES)
    for word in _PHONE_WORDS:
        if label.casefold().startswith(word):
            label = label[len(word) :].strip(_LABEL_EDGES)
    label = one_line(label)
    return number, label


def _digit_count(text: str) -> int:
    return sum(char.isdigit() for char in text)


def _email(item: str) -> str:
    if re.fullmatch(r"[^\s@]+@[^\s@]+", item) is None:
        raise ToolError(
            f"emails item {item!r} is not an email address. Pass one address per item, "
            "for example 'name@example.com'."
        )
    return item


def clean_fact(line: str) -> str:
    """Текст Факта одной строкой, без маркера списка, который мог стоять в исходном тексте."""
    line = _nfc(line).strip()
    marker = _LIST_MARKER.match(line)
    return line[marker.end() :].strip() if marker else line


def _with_entry(text: str, rel: str, day: date, body: str) -> str:
    """Текст файла с новой Записью журнала на её месте по дате; остальное не меняется."""
    lines = text.split("\n")
    journals = _heading_indexes([line.rstrip() for line in lines], _JOURNAL)
    if len(journals) != 1:
        found = "no section" if not journals else f"{len(journals)} sections"
        raise ToolError(
            f"{rel} has {found} '## {_JOURNAL}', so the place for the entry is unclear. "
            f"The file is unchanged. Read it and leave exactly one heading '## {_JOURNAL}' "
            "with edit, then try again."
        )
    journal = journals[0]
    end = _section_end(lines, journal)
    entry = [f"### {day.isoformat()}", *body.split("\n")]

    # Новые сверху: запись встаёт перед первой записью с той же или более ранней датой.
    for index in range(journal + 1, end):
        older = _entry_day(lines[index].rstrip())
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
                "Phone numbers exactly as the user gave them, digit for digit, one per item; "
                "the tool brings them to one form itself. "
                "A label may go first: 'work: +7 495 765-43-21'."
            ),
        },
        "emails": {
            "type": "array",
            "items": {"type": "string"},
            "description": "Email addresses, one per item.",
        },
        "birthday": {
            "type": "string",
            "description": "Date of birth as YYYY-MM-DD; --MM-DD when the year is unknown.",
        },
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
            "description": (
                "Day the talk or event took place, as YYYY-MM-DD; leave it out for today. "
                "A date mentioned in the text (a planned meeting, a deadline) is not it."
            ),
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
