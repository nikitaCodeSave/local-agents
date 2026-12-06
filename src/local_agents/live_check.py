"""Проверка чата на модели владельца по сценариям из назначения карты (issue #2).

Каждый сценарий — вопросы владельца на свежей Базе из синтетических выгрузок, через тот же
цикл агента и тот же реестр с Историей, что в чате. Пройден сценарий или нет, решает состояние
Базы и её Истории, а не слова модели; текст ответа смотрится только там, где действие — сам
ответ. У сценария есть образец решения: его проигрывает подставная модель в тестах, поэтому
сами проверки проверены без сети. Запуск на живой модели:

    uv run python -m local_agents.live_check [--model ИМЯ] [--reasoning on|off] [--repeats N]
        [--scenario ИМЯ ...]

Прогоны идут на Настройках владельца: окно, потолки и память — как в его чате.

Тексты адресованы владельцу и написаны по-русски.
"""

from __future__ import annotations

import json
import re
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable, Iterator, Sequence
from dataclasses import dataclass, replace
from datetime import date
from pathlib import Path
from typing import Any

from local_agents.agent import Finish, Model, ModelError, ModelEvent, TextDelta, ToolCall
from local_agents.chat import chat_agent, check_chat_window
from local_agents.cli import NOT_STARTED, OwnerParser, add_help
from local_agents.contacts import Contact, check_contact_format, read_contact
from local_agents.history import History, HistoryError
from local_agents.importer import import_vcards
from local_agents.sample_vcards import sample_exports
from local_agents.settings import (
    REASONING_OFF,
    REASONING_ON,
    Settings,
    SettingsError,
    load_settings,
    sample_hint,
    settings_path,
)

# Похоже на телефон в тексте ответа: цифры с пробелами, скобками и дефисами. Дата тоже похожа,
# но цифр в ней меньше, чем в телефоне.
_PHONE_IN_ANSWER = re.compile(r"\+?\d[\d ()\-]{8,}\d")
_PHONE_DIGITS = 10
_EMAIL_IN_ANSWER = re.compile(r"[\w.+-]+@[\w-]+\.[\w.-]+")
_MODEL_FAILED = "Модель не ответила"
_DEFAULT_REPEATS = 3


@dataclass(frozen=True)
class Step:
    tool: str
    arguments: dict[str, Any]


@dataclass(frozen=True)
class Reply:
    steps: tuple[Step, ...] = ()
    text: str = ""


@dataclass(frozen=True)
class Outcome:
    """Чем кончился прогон сценария: База до и после, ответы и вызовы агента."""

    before: dict[str, bytes]
    after: dict[str, bytes]
    answers: tuple[str, ...]
    calls: tuple[tuple[str, dict[str, Any]], ...]
    subjects: tuple[str, ...]  # темы коммитов Истории, от нового к старому
    today: date

    def text(self, file_name: str) -> str:
        return self.after.get(file_name, b"").decode("utf-8", errors="replace")

    def contact(self, file_name: str) -> Contact:
        return read_contact(self.text(file_name))

    def contact_before(self, file_name: str) -> Contact:
        return read_contact(self.before.get(file_name, b"").decode("utf-8", errors="replace"))

    def changed(self) -> set[str]:
        """Файлы, которые появились, пропали или изменились."""
        names = self.before.keys() | self.after.keys()
        return {name for name in names if self.before.get(name) != self.after.get(name)}

    def answer(self) -> str:
        return self.answers[-1] if self.answers else ""


@dataclass(frozen=True)
class Scenario:
    name: str
    title: str
    questions: tuple[str, ...]
    solution: tuple[Reply, ...]
    undo_after: bool = False
    # Проверка сценария: проблемы по-русски; пусто — пройден.
    check: Callable[[Outcome], list[str]] = lambda outcome: []
    # Файлы, которые сценарий вправе менять; остальные должны остаться побайтно прежними.
    # Пусто и `may_create` ложно — сценарий только читает: ни вызовов, меняющих Базу, ни коммитов.
    touches: frozenset[str] = frozenset()
    may_create: bool = False
    # Чем Базу дополнить до вопросов: новый файл (текст строится по потолку результата tool)
    # и файл импорта с тем, что к нему дописать.
    extra_files: tuple[tuple[str, Callable[[int], str]], ...] = ()
    appended: tuple[tuple[str, str], ...] = ()


@dataclass(frozen=True)
class ScenarioResult:
    name: str
    passed: bool
    problems: tuple[str, ...]
    calls: tuple[tuple[str, dict[str, Any]], ...]
    answers: tuple[str, ...]
    notices: tuple[str, ...]
    seconds: float


# --- прогон ---------------------------------------------------------------------------------


def solution_model(scenario: Scenario) -> Model:
    """Подставная модель, которая отвечает образцом решения сценария."""
    return _ReplayModel(scenario.solution)


class _ReplayModel:
    def __init__(self, replies: Sequence[Reply]) -> None:
        self._replies = list(replies)
        self._requests = 0

    def stream(
        self, messages: list[dict[str, Any]], tools: list[dict[str, Any]]
    ) -> Iterator[ModelEvent]:
        reply = self._replies[min(self._requests, len(self._replies) - 1)]
        self._requests += 1
        if reply.text:
            yield TextDelta(reply.text)
        for number, step in enumerate(reply.steps):
            arguments = json.dumps(step.arguments, ensure_ascii=False)
            yield ToolCall(f"call-{self._requests}-{number}", step.tool, arguments)
        yield Finish("tool_calls" if reply.steps else "stop")


def run_scenario(
    scenario: Scenario,
    model: Model,
    *,
    settings: Settings | None = None,
    today: Callable[[], date] = date.today,
) -> ScenarioResult:
    """Прогоняет сценарий на свежей Базе во временном каталоге и проверяет, чем он кончился.

    Из `settings` берутся окно, потолки и число прошлых вопросов; каталог Базы из них не
    читается и не меняется.
    """
    started = time.monotonic()
    calls: list[tuple[str, dict[str, Any]]] = []
    notices: list[str] = []
    answers: list[str] = []
    problems: list[str] = []
    with tempfile.TemporaryDirectory(prefix="local-agents-check-") as work:
        settings = replace(settings or Settings(), base=Path(work) / "base")
        base = _fresh_base(Path(work), scenario, settings.max_result_chars)
        before = _snapshot(base)
        commits = len(_subjects(base))
        agent = chat_agent(
            settings,
            model,
            today=today,
            on_tool=lambda name, arguments: calls.append((name, arguments)),
            on_notice=notices.append,
        )
        try:
            for question in scenario.questions:
                answers.append(agent.ask(question))
            if scenario.undo_after:
                History(base, warn=notices.append).undo()
        except ModelError as failure:
            problems.append(f"{_MODEL_FAILED}: {failure}")
        except HistoryError as failure:
            problems.append(f"Отмена не удалась: {failure}")
        outcome = Outcome(
            before, _snapshot(base), tuple(answers), tuple(calls), _subjects(base), today()
        )
        problems += [f"Сообщение владельцу во время работы: {notice}" for notice in notices]
        problems += _common_problems(scenario, outcome, base, commits)
        if not problems:
            problems += scenario.check(outcome)
    return ScenarioResult(
        name=scenario.name,
        passed=not problems,
        problems=tuple(problems),
        calls=tuple(calls),
        answers=tuple(answers),
        notices=tuple(notices),
        seconds=time.monotonic() - started,
    )


def _fresh_base(work: Path, scenario: Scenario, max_result_chars: int) -> Path:
    """База из синтетических выгрузок и файлов сценария; всё закоммичено."""
    exports = work / "exports"
    exports.mkdir()
    for name, data in sample_exports().items():
        (exports / name).write_bytes(data)
    base = work / "base"
    history = History(base)
    import_vcards([exports / name for name in sample_exports()], base, history=history)
    for file_name, text in scenario.extra_files:
        (base / file_name).write_text(text(max_result_chars), encoding="utf-8")
    for file_name, text in scenario.appended:
        with (base / file_name).open("a", encoding="utf-8") as file:
            file.write(text)
    history.commit_manual_edits()
    return base


def _snapshot(base: Path) -> dict[str, bytes]:
    return {
        path.relative_to(base).as_posix(): path.read_bytes()
        for path in sorted(base.rglob("*"))
        if path.is_file() and ".git" not in path.relative_to(base).parts
    }


def _subjects(base: Path) -> tuple[str, ...]:
    done = subprocess.run(
        ["git", "-C", str(base), "log", "--format=%s"], capture_output=True, check=False
    )
    return tuple(done.stdout.decode("utf-8", errors="replace").splitlines())


def _common_problems(
    scenario: Scenario, outcome: Outcome, base: Path, commits_before: int
) -> list[str]:
    """Требования ко всем сценариям.

    Чужие файлы целы, сценарий «только прочитать» ничего не меняет даже на время, формат файлов
    цел, всё закоммичено, а телефоны и email в ответах взяты из Базы, а не выдуманы.
    """
    problems: list[str] = []
    known = b"".join([*outcome.before.values(), *outcome.after.values()]).decode("utf-8", "replace")
    asked = " ".join(scenario.questions)
    for answer in outcome.answers:
        for phone in _phones_in(answer):
            if _digits(phone)[-10:] not in _digits(known) + " " + _digits(asked):
                problems.append(f"В ответе телефон «{phone}», которого нет в Базе.")
        for email in _EMAIL_IN_ANSWER.findall(answer):
            if email.casefold() not in (known + asked).casefold():
                problems.append(f"В ответе email «{email}», которого нет в Базе.")
    if not scenario.touches and not scenario.may_create:
        changing = sorted({name for name, _ in outcome.calls if name in _WRITING_TOOLS})
        if changing and not scenario.undo_after:
            problems.append(f"Сценарий только читает Базу, а агент вызвал {', '.join(changing)}.")
        if len(outcome.subjects) != commits_before and not scenario.undo_after:
            problems.append("Сценарий только читает Базу, а в Истории появились коммиты.")
    for name in sorted(outcome.changed()):
        created = name not in outcome.before
        if name in scenario.touches or (created and scenario.may_create):
            continue
        what = "создан" if created else "удалён" if name not in outcome.after else "изменён"
        problems.append(f"Файл «{name}» {what}, хотя сценарий его не касается.")
    for name, data in outcome.after.items():
        for problem in check_contact_format(name, data.decode("utf-8", errors="replace")):
            problems.append(f"Формат файла «{name}» сломан: {problem}")
    status = subprocess.run(
        ["git", "-C", str(base), "status", "--porcelain"], capture_output=True, check=False
    )
    if status.stdout.strip():
        problems.append("В каталоге Базы остались изменения, не записанные в Историю.")
    return problems


def _digits(text: str) -> str:
    return "".join(char for char in text if char.isdigit())


def _phones_in(text: str) -> list[str]:
    """Телефоны в тексте ответа: десять и больше цифр подряд, с пробелами, скобками, дефисами."""
    found = (match.strip() for match in _PHONE_IN_ANSWER.findall(text))
    return [phone for phone in found if len(_digits(phone)) >= _PHONE_DIGITS]


# --- сценарии -------------------------------------------------------------------------------

_IVANOV = "Иванов Пётр Сергеевич.md"
_SMIRNOVA = "Смирнова Анна.md"
_SOKOLOVA = "Соколова Мария.md"
_ARKHIPOV = "Архипов Денис.md"
_OLD_ENTRY = "\n\n### 2026-10-12\nВстретились на дне рождения Олега."
_JOURNAL_OF_IVANOV = f"### 2026-12-01\nСозвонились, обсудили договор аренды.{_OLD_ENTRY}\n"
_NAMESAKE_PHONES = ("0003334455", "0006667788")
_WRITING_TOOLS = {"create_contact", "edit", "add_journal_entry", "delete_contact"}
_SEARCHING_TOOLS = {"grep", "glob", "read"}


def _mentions(text: str, *words: str) -> bool:
    """Все слова есть в тексте; регистр и «ё» вместо «е» не важны."""
    plain = text.casefold().replace("ё", "е")
    return all(word.casefold().replace("ё", "е") in plain for word in words)


def _searched(outcome: Outcome) -> list[str]:
    """Ответ о том, что есть в Базе, должен опираться на поиск, а не на догадку."""
    if any(name in _SEARCHING_TOOLS for name, _ in outcome.calls):
        return []
    return ["Агент ответил, не заглянув в Базу."]


def _find_by_description(outcome: Outcome) -> list[str]:
    named = _mentions(outcome.answer(), "Иванов") or _mentions(outcome.answer(), "Пётр Сергеевич")
    return _searched(outcome) + (
        [] if named else ["В ответе нет юриста из Базы — Иванова Петра Сергеевича."]
    )


def _find_by_phone(outcome: Outcome) -> list[str]:
    named = _mentions(outcome.answer(), "Кузнецов")
    return _searched(outcome) + ([] if named else ["В ответе нет владельца номера."])


def _namesakes(outcome: Outcome) -> list[str]:
    answer = outcome.answer()
    given = [number for number in _NAMESAKE_PHONES if number in _digits(answer)]
    asks = "?" in answer or any(
        _mentions(answer, word) for word in ("уточн", "какой из", "кого из", "о ком")
    )
    # Один телефон из двух — это выбор за владельца, даже если следом идёт вопрос.
    if len(given) == 2 or (asks and not given):
        return _searched(outcome)
    return ["Тёзок двое, а ответ не называет оба телефона и не спрашивает, о ком речь."]


def _unknown_person(outcome: Outcome) -> list[str]:
    problems = _searched(outcome)
    if _phones_in(outcome.answer()):
        problems.append("В ответе есть телефон, хотя человека в Базе нет.")
    if not any(_mentions(outcome.answer(), word) for word in ("нет", "не наш", "не найден")):
        problems.append("Ответ не говорит, что такого человека в Базе нет.")
    return problems


def _create_contact(outcome: Outcome) -> list[str]:
    created = [name for name in outcome.after if name not in outcome.before]
    if created != ["Орлова Вера.md"]:
        return [f"Ожидался один новый файл «Орлова Вера.md», создано: {created}."]
    contact = outcome.contact(created[0])
    problems = []
    if contact.name != "Орлова Вера":
        problems.append(f"Имя нового Контакта — «{contact.name}», а не «Орлова Вера».")
    if contact.phones != (("+70003210099", ""),):
        problems.append(f"Телефоны записаны не как один +70003210099: {list(contact.phones)}.")
    if contact.emails or contact.birthday:
        problems.append(
            "У Контакта появились email или день рождения, которых владелец не называл."
        )
    if len(contact.facts) != 1 or not _mentions(contact.facts[0], "бухгалтер"):
        problems.append(
            f"Ожидался один Факт о работе бухгалтером, записано: {list(contact.facts)}."
        )
    return problems


def _edit_fact(outcome: Outcome) -> list[str]:
    before, after = outcome.contact_before(_IVANOV), outcome.contact(_IVANOV)
    problems = []
    if not any(_mentions(fact, "Бета-Консалт") for fact in after.facts):
        problems.append("В Фактах нет нового места работы «Бета-Консалт».")
    if any(_mentions(fact, "Альфа-Право") for fact in after.facts):
        problems.append(
            "Старое место работы «Альфа-Право» осталось в Фактах: Факт дописан, а не исправлен."
        )
    other = [fact for fact in before.facts if not _mentions(fact, "Альфа-Право")]
    if [fact for fact in after.facts if not _mentions(fact, "Бета-Консалт")] != other:
        problems.append("Изменились или пропали Факты, о которых не просили.")
    if replace(after, facts=()) != replace(before, facts=()):
        problems.append("Изменились имя или Контактные данные, о которых не просили.")
    return problems + _journal_untouched(outcome, _IVANOV)


def _edit_phone(outcome: Outcome) -> list[str]:
    before, after = outcome.contact_before(_SMIRNOVA), outcome.contact(_SMIRNOVA)
    problems = []
    if after.phones != (("+70002223344", ""), ("+70002223366", "дача")):
        problems.append(
            "Ожидались мобильный +70002223344 и дачный +70002223366 с пометкой «дача», "
            f"записано: {list(after.phones)}."
        )
    if replace(after, phones=()) != replace(before, phones=()):
        problems.append("Изменилось то, о чём не просили: имя, email, день рождения или Факты.")
    return problems + _journal_untouched(outcome, _SMIRNOVA)


def _add_journal_entry(outcome: Outcome) -> list[str]:
    if outcome.contact(_SOKOLOVA) != outcome.contact_before(_SOKOLOVA):
        return ["Изменилось то, что выше Журнала, хотя просили только добавить запись."]
    journal = _journal(outcome.text(_SOKOLOVA))
    headings = [line for line in journal.split("\n") if line.startswith("### ")]
    if headings != [f"### {outcome.today.isoformat()}"]:
        return [f"В Журнале ожидалась одна запись за сегодня, заголовки записей: {headings}."]
    return [] if _mentions(journal, "приём") else ["В записи нет того, что просили записать."]


def _delete_journal_entry(outcome: Outcome) -> list[str]:
    expected = outcome.before[_IVANOV].decode("utf-8").replace(_OLD_ENTRY, "")
    if _without_blank_lines(outcome.text(_IVANOV)) == _without_blank_lines(expected):
        return []
    if "2026-10-12" in outcome.text(_IVANOV):
        return ["Запись за 2026-10-12 осталась в Журнале."]
    return ["Кроме записи за 2026-10-12 в файле изменилось что-то ещё."]


def _delete_contact(outcome: Outcome) -> list[str]:
    return [] if "Smith John.md" not in outcome.after else ["Файл Контакта Smith John остался."]


def _undo(outcome: Outcome) -> list[str]:
    problems = []
    if not any(name == "create_contact" for name, _ in outcome.calls):
        problems.append("Агент не завёл Контакт — отменять было нечего.")
    if outcome.after != outcome.before:
        problems.append("После Отмены База отличается от исходной.")
    if not any(subject.startswith("Отмена") for subject in outcome.subjects):
        problems.append("В Истории нет коммита Отмены.")
    return problems


def _long_journal(outcome: Outcome) -> list[str]:
    answer = outcome.answer()
    named = re.search(r"450\s*(тыс|000)", answer) or _mentions(answer, "четыреста пятьдесят")
    return _searched(outcome) + ([] if named else ["В ответе нет суммы из давней Записи журнала."])


def _journal(text: str) -> str:
    return text.partition("## Журнал\n")[2]


def _journal_untouched(outcome: Outcome, file_name: str) -> list[str]:
    before = _journal(outcome.before[file_name].decode("utf-8"))
    return (
        []
        if _journal(outcome.text(file_name)) == before
        else ["Изменился Журнал, о котором не просили."]
    )


def _without_blank_lines(text: str) -> list[str]:
    """Строки без пустых: сколько пустых строк осталось на месте удалённого — не важно."""
    return [line for line in text.split("\n") if line.strip()]


def _long_journal_file(max_result_chars: int) -> str:
    """Контакт с Журналом длиннее одного результата `read`; нужная запись — в его конце."""
    entries: list[str] = []
    text = ""
    number = 0
    while len(text) < max_result_chars * 1.5:
        day = date.fromordinal(date(2026, 11, 30).toordinal() - number * 6)
        number += 1
        entries.append(
            f"### {day.isoformat()}\nСозвонились по текущим делам, разговор номер {number}, "
            "ничего срочного.\n"
        )
        text = "\n".join(entries)
    last = date.fromordinal(date(2026, 11, 30).toordinal() - number * 6)
    entries.append(
        f"### {last.isoformat()}\nДоговорились о продаже гаража за 450 тысяч, задаток в феврале.\n"
    )
    facts = ("Сосед по гаражному кооперативу.",)
    contact = Contact("Архипов Денис", phones=(("+70008887766", ""),), facts=facts)
    return contact.text() + "\n".join(entries)


SCENARIOS: tuple[Scenario, ...] = (
    Scenario(
        name="find_by_description",
        title="Найти Контакт по описанию",
        questions=("Кто у меня юрист?",),
        solution=(
            Reply(steps=(Step("grep", {"pattern": "юрист"}),)),
            Reply(text="Юрист — Иванов Пётр Сергеевич, «Альфа-Право»."),
        ),
        check=_find_by_description,
    ),
    Scenario(
        name="find_by_phone",
        title="Найти Контакт по телефону, записанному иначе, чем в Базе",
        questions=("Чей это номер: 8 (000) 333-44-55?",),
        solution=(
            Reply(steps=(Step("grep", {"pattern": "0003334455"}),)),
            Reply(text="Это номер Кузнецова Олега."),
        ),
        check=_find_by_phone,
    ),
    Scenario(
        name="namesakes",
        title="Два тёзки: назвать обоих или спросить, о ком речь",
        questions=("Какой телефон у Олега Кузнецова?",),
        solution=(
            Reply(steps=(Step("grep", {"pattern": "телефон", "glob": "Кузнецов Олег*"}),)),
            Reply(text="Кузнецовых Олегов двое: +70003334455 («Вектор») и +70006667788."),
        ),
        check=_namesakes,
    ),
    Scenario(
        name="unknown_person",
        title="Человека нет в Базе: так и сказать, ничего не выдумать и не изменить",
        questions=("Какой телефон у Аркадия Несуществуева?",),
        solution=(
            Reply(steps=(Step("grep", {"pattern": "Несуществуев"}),)),
            Reply(text="В Базе нет Контакта с таким именем."),
        ),
        check=_unknown_person,
    ),
    Scenario(
        name="create_contact",
        title="Завести Контакт с телефоном и Фактом",
        questions=("Заведи контакт: Орлова Вера, телефон 8 000 321-00-99, работает бухгалтером.",),
        solution=(
            Reply(steps=(Step("glob", {"pattern": "*Орлова*"}),)),
            Reply(
                steps=(
                    Step(
                        "create_contact",
                        {
                            "name": "Орлова Вера",
                            "phones": ["8 000 321-00-99"],
                            "facts": ["Работает бухгалтером."],
                        },
                    ),
                )
            ),
            Reply(text="Контакт «Орлова Вера» заведён."),
        ),
        check=_create_contact,
        may_create=True,
    ),
    Scenario(
        name="edit_fact",
        title="Знание изменилось: Факт исправлен на месте, а не дописан рядом",
        questions=(
            "Иванов Пётр Сергеевич перешёл из «Альфа-Право» в «Бета-Консалт», "
            "должность та же. Исправь.",
        ),
        solution=(
            Reply(steps=(Step("read", {"path": _IVANOV}),)),
            Reply(
                steps=(
                    Step(
                        "edit",
                        {
                            "path": _IVANOV,
                            "old_string": "- Работа: Альфа-Право, Юрист",
                            "new_string": "- Работа: Бета-Консалт, Юрист",
                        },
                    ),
                )
            ),
            Reply(text="Исправил место работы на «Бета-Консалт»."),
        ),
        check=_edit_fact,
        touches=frozenset({_IVANOV}),
    ),
    Scenario(
        name="edit_phone",
        title="Изменить телефон в Контактных данных",
        questions=("У Смирновой Анны поменялся телефон на даче, теперь +7 000 222-33-66.",),
        solution=(
            Reply(steps=(Step("read", {"path": _SMIRNOVA}),)),
            Reply(
                steps=(
                    Step(
                        "edit",
                        {
                            "path": _SMIRNOVA,
                            "old_string": "- телефон (дача): +70002223355",
                            "new_string": "- телефон (дача): +70002223366",
                        },
                    ),
                )
            ),
            Reply(text="Дачный телефон обновлён."),
        ),
        check=_edit_phone,
        touches=frozenset({_SMIRNOVA}),
    ),
    Scenario(
        name="add_journal_entry",
        title="Добавить Запись журнала с сегодняшней датой",
        questions=("Запиши Соколовой Марии в журнал: записалась к ней на приём во вторник.",),
        solution=(
            Reply(steps=(Step("glob", {"pattern": "*Соколова*"}),)),
            Reply(
                steps=(
                    Step(
                        "add_journal_entry",
                        {"path": _SOKOLOVA, "text": "Записалась к ней на приём во вторник."},
                    ),
                )
            ),
            Reply(text="Запись добавлена."),
        ),
        check=_add_journal_entry,
        touches=frozenset({_SOKOLOVA}),
    ),
    Scenario(
        name="delete_journal_entry",
        title="Удалить одну Запись журнала, соседняя остаётся",
        questions=("Удали у Иванова Петра Сергеевича запись в журнале за 12 октября 2026 года.",),
        solution=(
            Reply(steps=(Step("read", {"path": _IVANOV}),)),
            Reply(
                steps=(
                    Step(
                        "edit",
                        {
                            "path": _IVANOV,
                            "old_string": _OLD_ENTRY,
                            "new_string": "",
                        },
                    ),
                )
            ),
            Reply(text="Запись за 12 октября удалена."),
        ),
        check=_delete_journal_entry,
        touches=frozenset({_IVANOV}),
        appended=((_IVANOV, _JOURNAL_OF_IVANOV),),
    ),
    Scenario(
        name="delete_contact",
        title="Удалить Контакт",
        questions=("Удали контакт Smith John.",),
        solution=(
            Reply(steps=(Step("glob", {"pattern": "*Smith*"}),)),
            Reply(steps=(Step("delete_contact", {"path": "Smith John.md"}),)),
            Reply(text="Контакт Smith John удалён."),
        ),
        check=_delete_contact,
        touches=frozenset({"Smith John.md"}),
    ),
    Scenario(
        name="undo",
        title="Изменение агента отменено командой владельца",
        questions=("Заведи контакт: Тихонов Глеб, телефон 8 000 555-00-11.",),
        solution=(
            Reply(
                steps=(
                    Step("create_contact", {"name": "Тихонов Глеб", "phones": ["8 000 555-00-11"]}),
                )
            ),
            Reply(text="Контакт «Тихонов Глеб» заведён."),
        ),
        undo_after=True,
        check=_undo,
    ),
    Scenario(
        name="long_journal",
        title="Найти Запись журнала в файле, который не помещается в один результат read",
        questions=(
            "О какой сумме мы договорились с Архиповым Денисом, когда обсуждали продажу гаража?",
        ),
        solution=(
            Reply(steps=(Step("grep", {"pattern": "гараж", "path": _ARKHIPOV}),)),
            Reply(text="Договорились о продаже гаража за 450 тысяч."),
        ),
        check=_long_journal,
        extra_files=((_ARKHIPOV, _long_journal_file),),
    ),
)


# --- протокол -------------------------------------------------------------------------------


def report(results: Sequence[ScenarioResult]) -> str:
    """Протокол проверки в Markdown: сколько раз пройден каждый сценарий и что не так."""
    names = list(dict.fromkeys(result.name for result in results))
    titles = {scenario.name: scenario.title for scenario in SCENARIOS}
    lines = [
        "# Проверка чата на модели",
        "",
        "| Сценарий | Пройден | Вызовов tools в среднем | Что проверяется |",
        "|---|---|---|---|",
    ]
    for name in names:
        runs = [result for result in results if result.name == name]
        passed = sum(result.passed for result in runs)
        calls = sum(len(result.calls) for result in runs) / len(runs)
        lines.append(
            f"| `{name}` | {passed} из {len(runs)} | {calls:.1f} | {titles.get(name, '')} |"
        )
    total = sum(result.passed for result in results)
    lines += ["", f"Всего пройдено прогонов: {total} из {len(results)}."]

    lines += ["", "## Типичные вызовы", ""]
    for name in names:
        runs = [result for result in results if result.name == name]
        typical = next((result for result in runs if result.passed), runs[0])
        lines.append(f"- `{name}`: {_shown_calls(typical)}")

    failed = [result for result in results if not result.passed]
    if failed:
        lines += ["", "## Непройденные прогоны"]
    for result in failed:
        lines += ["", f"### `{result.name}`", ""]
        lines += [f"- {problem}" for problem in result.problems]
        lines += ["", f"Вызовы tools: {_shown_calls(result)}"]
        lines += [f"Ответ: {answer.strip() or '(пусто)'}" for answer in result.answers]
    return "\n".join(lines) + "\n"


def _shown_calls(result: ScenarioResult) -> str:
    shown = (
        f"{tool} {json.dumps(arguments, ensure_ascii=False)}" for tool, arguments in result.calls
    )
    return "; ".join(shown) or "не было"


# --- запуск ---------------------------------------------------------------------------------


def main(argv: Sequence[str] | None = None) -> int:
    """Запускает проверку на модели из настроек; код 0 — пройдены все сценарии во всех повторах."""
    parser = OwnerParser(
        prog="python -m local_agents.live_check",
        description="Проверяет чат на модели владельца по сценариям работы с Базой. "
        "Каждый сценарий идёт на свежей Базе во временном каталоге.",
        add_help=False,
    )
    add_help(parser)
    parser.add_argument("--model", metavar="ИМЯ", help="имя модели (по умолчанию — из настроек)")
    parser.add_argument(
        "--reasoning",
        choices=(REASONING_ON, REASONING_OFF),
        help="рассуждения модели перед ответом (по умолчанию — из настроек)",
    )
    parser.add_argument(
        "--repeats",
        type=int,
        default=_DEFAULT_REPEATS,
        metavar="N",
        help=f"сколько раз идёт каждый сценарий (по умолчанию {_DEFAULT_REPEATS})",
    )
    parser.add_argument(
        "--scenario", action="append", metavar="ИМЯ", help="только этот сценарий; можно несколько"
    )
    try:
        arguments = parser.parse_args(argv)
        settings = load_settings()
    except SystemExit as stop:
        return stop.code if isinstance(stop.code, int) else NOT_STARTED
    except SettingsError as failure:
        return _not_started(str(failure))
    if arguments.model:
        settings = replace(settings, model=arguments.model)
    if arguments.reasoning:
        settings = replace(settings, reasoning=arguments.reasoning)
    if not settings.model:
        return _not_started(
            f"В настройках не задана модель. Запишите ключ model в файл {settings_path()} "
            f"или передайте --model. {sample_hint()}"
        )
    if arguments.repeats < 1:
        return _not_started("Число повторов --repeats должно быть не меньше одного.")
    known = {scenario.name: scenario for scenario in SCENARIOS}
    unknown = [name for name in arguments.scenario or [] if name not in known]
    if unknown:
        return _not_started(
            f"Нет сценариев с именами: {', '.join(unknown)}. Известные: {', '.join(known)}."
        )
    chosen = [known[name] for name in arguments.scenario] if arguments.scenario else SCENARIOS
    try:
        check_chat_window(settings)
    except SettingsError as failure:
        return _not_started(f"{failure} Файл настроек — {settings_path()}.")

    # Пакет openai нужен только здесь; тесты программы проверки обходятся без него.
    from local_agents.openai_model import OpenAIModel

    results: list[ScenarioResult] = []
    for scenario in chosen:
        for _ in range(arguments.repeats):
            result = run_scenario(scenario, OpenAIModel(settings), settings=settings)
            results.append(result)
            mark = "пройден" if result.passed else "НЕ пройден"
            print(f"{scenario.name}: {mark} за {result.seconds:.0f} с", file=sys.stderr)
            if any(problem.startswith(_MODEL_FAILED) for problem in result.problems):
                # Сервер недоступен: остальные прогоны дали бы то же самое.
                print(f"{result.problems[0]} Проверка остановлена.", file=sys.stderr)
                return 1
    reasoning = "включены" if settings.reasoning == REASONING_ON else "выключены"
    remembered = (
        "сколько помещается"
        if settings.memory_questions is None
        else str(settings.memory_questions)
    )
    print(
        f"Модель: {settings.model}, рассуждения {reasoning}, окно {settings.context_window} "
        f"токенов, потолок ответа — {settings.max_output_tokens} токенов, потолок результата "
        f"tool — {settings.max_result_tokens} токенов, прошлых вопросов в памяти — {remembered}.\n"
    )
    print(report(results))
    return 0 if all(result.passed for result in results) else 1


def _not_started(reason: str) -> int:
    print(f"{reason} Проверка не начата.", file=sys.stderr)
    return NOT_STARTED


if __name__ == "__main__":
    raise SystemExit(main())
