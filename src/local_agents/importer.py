"""Импорт выгрузок vCard в Базу — разовый перенос контактов с телефона.

Правила — в issue #8: импортируются все карточки с именем; заметка превращается в Факты
построчно, без модели; карточки с общим телефоном или email — один Контакт; Контакты, которые
уже есть в Базе, импорт не трогает. Сначала разбираются все файлы и строится план, потом
пишутся файлы: если выгрузка не читается, База не меняется. Данные карточки, которые нельзя
записать в Контактные данные как есть, не теряются, а становятся Фактами. Тексты адресованы
владельцу.
"""

from __future__ import annotations

import os
import re
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path

from local_agents.contacts import (
    Contact,
    birthday_as_stored,
    clean_fact,
    contact_file_name,
    is_namesake_file,
    name_key,
    normalize_phone,
    one_line,
    read_contact,
)
from local_agents.filetools import create_atomic
from local_agents.history import History
from local_agents.vcard import VCard, parse_vcards

_HISTORY_LABEL = "import"
# Подписи телефонов из выгрузки, которые становятся пометкой в Контактных данных.
_PHONE_LABELS = {"WORK": "рабочий", "HOME": "домашний", "FAX": "факс"}
# Подписи, которые ничего не сообщают: телефон остаётся без пометки.
_PLAIN_LABELS = {"", "CELL", "MAIN", "OTHER", "IPHONE", "MOBILE"}
_EMAIL = re.compile(r"[^\s@]+@[^\s@]+")
# Добавочный номер и паузы набора после самого номера: `,,123`, `;ext=55`, `доб. 12`, `x12`.
_EXTENSION = re.compile(r"[,;pw]|ext|доб|x(?=\s*\d)", re.IGNORECASE)
# Имя файла не длиннее 255 байт; имя Контакта и Уточнение режутся с запасом.
_STEM_BYTES = 180
_CLARIFICATION_BYTES = 60
_NAMELESS_DETAILS_CHARS = 120


class ImportFailure(Exception):
    """Импорт не начат; текст адресован владельцу."""


@dataclass(frozen=True)
class ImportReport:
    created: tuple[str, ...]
    merged: tuple[tuple[str, str], ...]
    skipped_existing: tuple[str, ...]
    skipped_nameless: int
    nameless: tuple[str, ...] = ()  # что было в карточках без имени, по строке на карточку

    def summary(self) -> str:
        """Отчёт для владельца."""
        lines = [
            "Импорт завершён.",
            f"Создано Контактов: {len(self.created)}",
            f"Слито карточек одного человека: {len(self.merged)}",
            f"Пропущено карточек — Контакт уже есть в Базе: {len(self.skipped_existing)}",
            f"Пропущено карточек без имени: {self.skipped_nameless}",
        ]
        renamed = [
            f"  «{name}» → {file_name}"
            for name, file_name in self.merged
            if not is_namesake_file(file_name, name)
        ]
        if renamed:
            lines += ["Слиты карточки с разными именами — проверьте, что это один человек:"]
            lines += renamed
        if self.nameless:
            lines += ["В карточках без имени было (если они нужны, заведите Контакты сами):"]
            lines += [f"  {details}" for details in self.nameless]
        return "\n".join(lines)


def import_vcards(
    sources: Iterable[str | Path],
    root: str | Path,
    *,
    history: History | None = None,
) -> ImportReport:
    """Создаёт в Базе Контакты из выгрузок vCard.

    С `history` весь импорт — одно Изменение агента в Истории: его отменяет одна Отмена.
    """
    cards = [card for source in sources for card in _read_export(Path(source))]
    base_directory = Path(root)
    try:
        base_directory.mkdir(parents=True, exist_ok=True)
        known = _KnownContacts.scan(base_directory)
    except OSError as error:
        raise ImportFailure(
            f"Каталог Базы не читается: {error.strerror or error}. Импорт не начат."
        ) from None

    plan = _plan(cards, known)
    if plan.contacts:
        if history is not None:
            # Иначе Ручные правки попали бы в Изменение агента, и Отмена откатила бы их.
            history.commit_manual_edits()
        try:
            for file_name, contact in plan.contacts:
                create_atomic(base_directory / file_name, contact.text())
        except OSError as error:
            raise ImportFailure(
                f"Импорт прерван: файл Контакта не создан ({error.strerror or error}). "
                "Уже созданные файлы остались в Базе."
            ) from None
        finally:
            if history is not None:
                history.record(_HISTORY_LABEL)
    return plan.report


# --- чтение выгрузок и Базы -----------------------------------------------------------------


def _read_export(source: Path) -> list[VCard]:
    try:
        data = source.read_bytes()
    except OSError as error:
        raise ImportFailure(
            f"Файл {source} не читается: {error.strerror or error}. "
            "Импорт не начат, База не изменена."
        ) from None
    cards = parse_vcards(data)
    if not cards:
        raise ImportFailure(
            f"В файле {source} нет ни одной карточки vCard: это не выгрузка контактов. "
            "Импорт не начат, База не изменена."
        )
    return cards


@dataclass(frozen=True)
class _KnownContacts:
    """Что уже есть в Базе: по этим данным импорт узнаёт знакомых людей и занятые имена файлов."""

    phones: frozenset[str]
    emails: frozenset[str]
    names: frozenset[str]
    file_names: tuple[str, ...]

    @classmethod
    def scan(cls, root: Path) -> _KnownContacts:
        phones: set[str] = set()
        emails: set[str] = set()
        names: set[str] = set()
        for folder, folders, files in os.walk(root):
            folders[:] = [name for name in folders if not name.startswith(".")]
            for file in files:
                if file.startswith(".") or not file.lower().endswith(".md"):
                    continue
                try:
                    text = Path(folder, file).read_bytes().decode("utf-8")
                except (OSError, UnicodeDecodeError):
                    continue
                contact = read_contact(text)
                phones.update(filter(None, (_phone_key(value) for value, _ in contact.phones)))
                emails.update(_email_key(email) for email in contact.emails)
                if contact.name:
                    names.add(name_key(contact.name))
        return cls(frozenset(phones), frozenset(emails), frozenset(names), tuple(os.listdir(root)))


# --- план импорта ---------------------------------------------------------------------------


@dataclass(frozen=True)
class _Plan:
    contacts: tuple[tuple[str, Contact], ...]  # имя файла и Контакт, по порядку создания
    report: ImportReport


def _plan(cards: list[VCard], base: _KnownContacts) -> _Plan:
    named = [card for card in cards if card.name]
    contacts: list[tuple[str, Contact]] = []
    merged: list[tuple[str, str]] = []
    skipped: list[str] = []
    taken = list(base.file_names)
    for person in _people(named):
        keys = [key for card in person for key in _keys(card)]
        known = (
            any(key in base.phones or key in base.emails for key in keys)
            if keys
            else name_key(person[0].name) in base.names
        )
        if known:
            skipped += [card.name for card in person]
            continue
        contact = _contact(person)
        file_name = _free_file_name(person, contact, taken)
        taken.append(file_name)
        contacts.append((file_name, contact))
        merged += [(card.name, file_name) for card in person[1:]]
    report = ImportReport(
        created=tuple(file_name for file_name, _ in contacts),
        merged=tuple(merged),
        skipped_existing=tuple(skipped),
        skipped_nameless=len(cards) - len(named),
        nameless=tuple(_details(card) for card in cards if not card.name),
    )
    return _Plan(tuple(contacts), report)


def _people(cards: list[VCard]) -> list[list[VCard]]:
    """Карточки по людям: общий телефон или email — один человек; порядок карточек сохранён."""
    owner_of_key: dict[str, int] = {}
    group_of = list(range(len(cards)))

    def root_of(index: int) -> int:
        while group_of[index] != index:
            index = group_of[index]
        return index

    for index, card in enumerate(cards):
        for key in _keys(card):
            if key in owner_of_key:
                first, second = sorted((root_of(owner_of_key[key]), root_of(index)))
                group_of[second] = first
            else:
                owner_of_key[key] = index
    people: dict[int, list[VCard]] = {}
    for index, card in enumerate(cards):
        people.setdefault(root_of(index), []).append(card)
    return list(people.values())


def _keys(card: VCard) -> list[str]:
    """То, по чему человека узнают: телефоны в едином виде и email без учёта регистра."""
    phones = filter(None, (_phone_key(phone.value) for phone in card.phones))
    return [*phones, *(_email_key(email) for email in card.emails if _EMAIL.fullmatch(email))]


def _details(card: VCard) -> str:
    """Что было в карточке без имени: по этой строке владелец решит, нужна ли она ему."""
    parts = [
        card.organization,
        card.title,
        *(phone.value for phone in card.phones),
        *card.emails,
        *card.notes,
    ]
    text = one_line("; ".join(filter(None, parts))) or "ничего, кроме служебных полей"
    return text if len(text) <= _NAMELESS_DETAILS_CHARS else text[:_NAMELESS_DETAILS_CHARS] + "…"


def _contact(person: list[VCard]) -> Contact:
    """Один Контакт из карточек одного человека: имя первой, данные и Факты — всех по порядку."""
    name = one_line(person[0].name)
    phones: dict[str, str] = {}
    emails: dict[str, str] = {}
    birthday = ""
    facts: list[str] = []
    for card in person:
        card_facts = (
            [f"Также записан как: {card.name}"] if name_key(card.name) != name_key(name) else []
        )
        card_facts += _work_facts(card)
        card_facts += [line for note in card.notes for line in note.split("\n")]
        card_facts += [f"Адрес: {address}" for address in card.addresses]
        card_facts += [f"Сайт: {url}" for url in card.urls]
        if card.nickname:
            card_facts.append(f"Прозвище: {card.nickname}")
        for phone in card.phones:
            number = _phone_key(phone.value)
            if number is not None:
                phones.setdefault(number, _phone_label(phone.label))
            if number is None or _has_extension(phone.value):
                # Запись из выгрузки остаётся: в номер она не вошла или вошла не целиком.
                card_facts.append(f"Телефон: {phone.value}")
        for email in card.emails:
            if _EMAIL.fullmatch(email):
                emails.setdefault(_email_key(email), email)
            else:
                card_facts.append(f"Email: {email}")
        stored_birthday = birthday_as_stored(card.birthday) if card.birthday else ""
        if stored_birthday is None:
            card_facts.append(f"День рождения: {card.birthday}")
        birthday = birthday or stored_birthday or ""
        # Повтор убирается только между карточками: одна заметка в двух выгрузках — один Факт,
        # а одинаковые строки внутри одной заметки остаются.
        cleaned = [fact for fact in (clean_fact(one_line(raw)) for raw in card_facts) if fact]
        earlier = set(facts)
        facts += [fact for fact in cleaned if fact not in earlier]
    return Contact(
        name=name,
        phones=tuple(phones.items()),
        emails=tuple(emails.values()),
        birthday=birthday,
        facts=tuple(facts),
    )


def _work_facts(card: VCard) -> list[str]:
    # Карточка организации: её название — это уже имя Контакта.
    organization = "" if name_key(card.organization) == name_key(card.name) else card.organization
    if organization:
        return [f"Работа: {', '.join(filter(None, (organization, card.title)))}"]
    return [f"Должность: {card.title}"] if card.title else []


def _phone_label(label: str) -> str:
    if label.upper() in _PLAIN_LABELS:
        return ""
    return _PHONE_LABELS.get(label.upper(), one_line(label))


def _free_file_name(person: list[VCard], contact: Contact, taken: list[str]) -> str:
    """Имя файла Контакта; тёзке — с Уточнением: организация, телефон, email или номер."""
    stem = _file_stem(contact.name)
    namesakes = [file_name for file_name in taken if is_namesake_file(file_name, stem)]
    if not namesakes:
        return contact_file_name(stem)
    used = {name_key(file_name) for file_name in namesakes}
    organization = next((card.organization for card in person if card.organization), "")
    candidates = [
        _file_stem(organization, _CLARIFICATION_BYTES) if organization else "",
        *(number for number, _ in contact.phones[:1]),
        *(_file_stem(email, _CLARIFICATION_BYTES) for email in contact.emails[:1]),
    ]
    numbers = (str(number) for number in range(2, len(used) + 3))
    for clarification in (*filter(None, candidates), *numbers):
        file_name = contact_file_name(stem, clarification)
        if name_key(file_name) not in used:
            return file_name
    raise AssertionError("свободный номер есть всегда: их на один больше, чем занятых имён")


def _file_stem(text: str, max_bytes: int = _STEM_BYTES) -> str:
    """Текст, пригодный для имени файла: без `/`, без точки в начале и не слишком длинный."""
    stem = one_line(text.replace("/", "-").replace("\0", "")).lstrip(". ") or "Контакт"
    # Обрезка по байтам может разорвать букву — её остаток отбрасывается.
    return stem.encode("utf-8")[:max_bytes].decode("utf-8", errors="ignore").rstrip()


def _phone_key(value: str) -> str | None:
    """Телефон в едином виде без добавочного номера; `None`, если это не телефон."""
    try:
        return normalize_phone(_main_number(value))
    except ValueError:
        return None


def _has_extension(value: str) -> bool:
    return _main_number(value) != value


def _main_number(value: str) -> str:
    """Номер без добавочного и пауз набора, которые идут после него."""
    extension = _EXTENSION.search(value)
    if extension is None:
        return value
    main, rest = value[: extension.start()], value[extension.start() :]
    has_digits = any(char.isdigit() for char in main) and any(char.isdigit() for char in rest)
    return main if has_digits else value


def _email_key(email: str) -> str:
    return email.strip().casefold()
