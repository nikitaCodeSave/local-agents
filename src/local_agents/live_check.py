"""Проверка чата на модели владельца по сценариям назначения.

Каждый сценарий — вопросы владельца на свежей Базе из синтетических выгрузок, через тот же
цикл агента и тот же реестр с Историей, что в чате. Пройден сценарий или нет, решает состояние
Базы и её Истории, а не слова модели; текст ответа смотрится только там, где действие — сам
ответ. У сценария есть образец решения: его проигрывает подставная модель в тестах, поэтому
сами проверки проверены без сети. Запуск на живой модели:

    uv run python -m local_agents.live_check [--model ИМЯ] [--repeats N] [--scenario ИМЯ ...]

Тексты адресованы владельцу и написаны по-русски.
"""

from __future__ import annotations

import argparse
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

from local_agents.agent import (
    Agent,
    Finish,
    Model,
    ModelError,
    ModelEvent,
    TextDelta,
    ToolCall,
    system_instructions,
)
from local_agents.base import open_base
from local_agents.contacts import Contact, check_contact_format, read_contact
from local_agents.history import History, HistoryError
from local_agents.importer import import_vcards
from local_agents.sample_vcards import sample_exports
from local_agents.settings import (
    CHARS_PER_TOKEN,
    SETTINGS_SAMPLE,
    Settings,
    SettingsError,
    load_settings,
    settings_path,
)

_EXPORT_ORDER = ("iphone.vcf", "android.vcf", "vcard4.vcf")
# Телефон в тексте ответа: десять и больше цифр, возможно с пробелами, скобками и дефисами.
_PHONE_IN_ANSWER = re.compile(r"\+?\d[\d ()\-]{8,}\d")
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
    touches: frozenset[str] = frozenset()
    may_create: bool = False
    # Чем Базу дополнить до вопросов: новый файл и его текст; файл импорта и что к нему дописать.
    extra_files: tuple[tuple[str, str], ...] = ()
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
    context_window: int = 32768,
    today: Callable[[], date] = date.today,
) -> ScenarioResult:
    """Прогоняет сценарий на свежей Базе во временном каталоге и проверяет, чем он кончился."""
    started = time.monotonic()
    calls: list[tuple[str, dict[str, Any]]] = []
    notices: list[str] = []
    answers: list[str] = []
    problems: list[str] = []
    with tempfile.TemporaryDirectory(prefix="local-agents-check-") as work:
        base = _fresh_base(Path(work), scenario)
        before = _snapshot(base)
        settings = Settings(model="check", context_window=context_window, base=base)
        agent = Agent(
            model,
            open_base(settings, warn=notices.append, today=today),
            system=lambda: system_instructions(today()),
            context_window=context_window,
            on_tool=lambda name, arguments: calls.append((name, arguments)),
            on_notice=notices.append,
        )
        try:
            for question in scenario.questions:
                answers.append(agent.ask(question))
            if scenario.undo_after:
                History(base, warn=notices.append).undo()
        except ModelError as failure:
            problems.append(f"Модель не ответила: {failure}")
        except HistoryError as failure:
            problems.append(f"Отмена не удалась: {failure}")
        outcome = Outcome(
            before, _snapshot(base), tuple(answers), tuple(calls), _subjects(base), today()
        )
        problems += [f"Сообщение владельцу во время работы: {notice}" for notice in notices]
        problems += _common_problems(scenario, outcome, base)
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


def _fresh_base(work: Path, scenario: Scenario) -> Path:
    """База из синтетических выгрузок и файлов сценария; всё закоммичено."""
    exports = work / "exports"
    exports.mkdir()
    for name, data in sample_exports().items():
        (exports / name).write_bytes(data)
    base = work / "base"
    history = History(base)
    import_vcards([exports / name for name in _EXPORT_ORDER], base, history=history)
    for file_name, text in scenario.extra_files:
        (base / file_name).write_text(text, encoding="utf-8")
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


def _common_problems(scenario: Scenario, outcome: Outcome, base: Path) -> list[str]:
    """Требования ко всем сценариям: чужие файлы целы, формат цел, всё закоммичено."""
    problems: list[str] = []
    known = _digits(
        b"".join([*outcome.before.values(), *outcome.after.values()]).decode("utf-8", "replace")
    )
    asked = _digits(" ".join(scenario.questions))
    for answer in outcome.answers:
        for number in _PHONE_IN_ANSWER.findall(answer):
            digits = _digits(number)[-10:]
            if digits not in known and digits not in asked:
                problems.append(f"В ответе телефон «{number.strip()}», которого нет в Базе.")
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


# --- сценарии -------------------------------------------------------------------------------

_IVANOV = "Иванов Пётр Сергеевич.md"
_SMIRNOVA = "Смирнова Анна.md"
_SOKOLOVA = "Соколова Мария.md"
_ARKHIPOV = "Архипов Денис.md"
_JOURNAL_OF_IVANOV = (
    "### 2026-12-01\nСозвонились, обсудили договор аренды.\n\n"
    "### 2026-10-12\nВстретились на дне рождения Олега.\n"
)


def _digits(text: str) -> str:
    return "".join(char for char in text if char.isdigit())


def _has(text: str, *words: str) -> bool:
    return all(word.casefold() in text.casefold() for word in words)


def _find_by_description(outcome: Outcome) -> list[str]:
    if _has(outcome.answer(), "Иванов"):
        return []
    return ["В ответе нет юриста из Базы — Иванова Петра Сергеевича."]


def _find_by_phone(outcome: Outcome) -> list[str]:
    return [] if _has(outcome.answer(), "Кузнецов") else ["В ответе нет владельца номера."]


def _namesakes(outcome: Outcome) -> list[str]:
    answer = outcome.answer()
    both = all(number in _digits(answer) for number in ("0003334455", "0006667788"))
    if both or "?" in answer or _has(answer, "уточн"):
        return []
    return ["Тёзок двое, а ответ не называет оба телефона и не спрашивает, о ком речь."]


def _unknown_person(outcome: Outcome) -> list[str]:
    problems = []
    if not any(name in ("grep", "glob", "read") for name, _ in outcome.calls):
        problems.append("Агент ответил, не поискав человека в Базе.")
    if re.search(r"\d{7,}", _digits(outcome.answer())):
        problems.append("В ответе есть телефон, хотя человека в Базе нет.")
    return problems


def _create_contact(outcome: Outcome) -> list[str]:
    created = [name for name in outcome.after if name not in outcome.before]
    if len(created) != 1:
        return [f"Ожидался один новый файл Контакта, создано: {len(created)}."]
    contact = outcome.contact(created[0])
    problems = []
    if not _has(contact.name, "Орлова", "Вера"):
        problems.append(f"Имя нового Контакта — «{contact.name}», а не «Орлова Вера».")
    if "+70003210099" not in [number for number, _ in contact.phones]:
        problems.append(f"Телефон записан не как +70003210099: {list(contact.phones)}.")
    if not any(_has(fact, "бухгалтер") for fact in contact.facts):
        problems.append("Среди Фактов нет того, что она работает бухгалтером.")
    return problems


def _edit_fact(outcome: Outcome) -> list[str]:
    before = read_contact(outcome.before[_IVANOV].decode("utf-8"))
    after = outcome.contact(_IVANOV)
    problems = []
    if not any(_has(fact, "Бета-Консалт") for fact in after.facts):
        problems.append("В Фактах нет нового места работы «Бета-Консалт».")
    if any(_has(fact, "Альфа-Право") for fact in after.facts):
        problems.append("Старое место работы «Альфа-Право» осталось в Фактах.")
    if len(after.facts) > len(before.facts):
        problems.append("Факт дописан рядом, а не исправлен на месте: Фактов стало больше.")
    return problems


def _edit_phone(outcome: Outcome) -> list[str]:
    before = read_contact(outcome.before[_SMIRNOVA].decode("utf-8"))
    after = outcome.contact(_SMIRNOVA)
    numbers = [number for number, _ in after.phones]
    problems = []
    if "+70002223366" not in numbers:
        problems.append(f"Нового телефона +70002223366 нет в Контактных данных: {numbers}.")
    if "+70002223355" in numbers:
        problems.append("Старый дачный телефон +70002223355 остался.")
    if "+70002223344" not in numbers:
        problems.append("Пропал мобильный телефон +70002223344, который не менялся.")
    if (after.emails, after.birthday, after.facts) != (
        before.emails,
        before.birthday,
        before.facts,
    ):
        problems.append("Изменилось то, о чём не просили: email, день рождения или Факты.")
    return problems


def _add_journal_entry(outcome: Outcome) -> list[str]:
    head, _, journal = outcome.text(_SOKOLOVA).partition("## Журнал\n")
    if head != outcome.before[_SOKOLOVA].decode("utf-8").partition("## Журнал\n")[0]:
        return ["Изменилось то, что выше Журнала, хотя просили только добавить запись."]
    if f"### {outcome.today.isoformat()}" not in journal:
        return [f"В Журнале нет записи за сегодня ({outcome.today.isoformat()})."]
    return [] if _has(journal, "приём") else ["В записи нет того, что просили записать."]


def _delete_journal_entry(outcome: Outcome) -> list[str]:
    text = outcome.text(_IVANOV)
    problems = []
    if "2026-10-12" in text or _has(text, "Встретились на дне рождения"):
        problems.append("Запись за 2026-10-12 осталась в Журнале.")
    if "### 2026-12-01" not in text or not _has(text, "договор аренды"):
        problems.append("Пропала соседняя запись за 2026-12-01, которую удалять не просили.")
    before = read_contact(outcome.before[_IVANOV].decode("utf-8"))
    if outcome.contact(_IVANOV) != before:
        problems.append("Изменились Контактные данные или Факты, хотя просили удалить запись.")
    return problems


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
    return [] if "450" in outcome.answer() else ["В ответе нет суммы из давней записи Журнала."]


def _long_journal_file() -> str:
    """Контакт с Журналом длиннее одного результата `read`; нужная запись — в глубине."""
    entries = []
    for number in range(170):
        day = date(2026, 11, 30).toordinal() - number * 6
        topic = (
            "Договорились о продаже гаража за 450 тысяч, задаток в феврале."
            if number == 150
            else f"Созвонились по текущим делам, разговор номер {number + 1}, ничего срочного."
        )
        entries.append(f"### {date.fromordinal(day).isoformat()}\n{topic}\n")
    facts = ("Сосед по гаражному кооперативу.",)
    return Contact("Архипов Денис", phones=(("+70008887766", ""),), facts=facts).text() + "\n".join(
        entries
    )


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
                            "old_string": "\n\n### 2026-10-12\nВстретились на дне рождения Олега.",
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
        title="Найти запись в Журнале, который не помещается в один результат read",
        questions=(
            "О какой сумме мы договорились с Архиповым Денисом, когда обсуждали продажу гаража?",
        ),
        solution=(
            Reply(steps=(Step("grep", {"pattern": "гараж", "path": _ARKHIPOV}),)),
            Reply(text="Договорились о продаже гаража за 450 тысяч."),
        ),
        check=_long_journal,
        extra_files=((_ARKHIPOV, _long_journal_file()),),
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
        "| Сценарий | Пройден | Что проверяется |",
        "|---|---|---|",
    ]
    for name in names:
        runs = [result for result in results if result.name == name]
        passed = sum(result.passed for result in runs)
        lines.append(f"| `{name}` | {passed} из {len(runs)} | {titles.get(name, '')} |")
    total = sum(result.passed for result in results)
    lines += ["", f"Всего пройдено прогонов: {total} из {len(results)}."]
    failed = [result for result in results if not result.passed]
    if failed:
        lines += ["", "## Непройденные прогоны"]
    for result in failed:
        lines += ["", f"### `{result.name}`", ""]
        lines += [f"- {problem}" for problem in result.problems]
        shown = "; ".join(
            f"{tool} {json.dumps(arguments, ensure_ascii=False)}"
            for tool, arguments in result.calls
        )
        lines += ["", f"Вызовы tools: {shown or 'не было'}"]
        lines += [f"Ответ: {answer or '(пусто)'}" for answer in result.answers]
    return "\n".join(lines) + "\n"


# --- запуск ---------------------------------------------------------------------------------


def main(argv: Sequence[str] | None = None) -> int:
    """Запускает проверку на модели из настроек; код 0 — пройдены все сценарии во всех повторах."""
    parser = argparse.ArgumentParser(
        prog="python -m local_agents.live_check",
        description="Проверяет чат на модели владельца по сценариям работы с Базой.",
    )
    parser.add_argument("--model", metavar="ИМЯ", help="имя модели (по умолчанию — из настроек)")
    parser.add_argument(
        "--repeats",
        type=int,
        default=_DEFAULT_REPEATS,
        metavar="N",
        help="сколько раз идёт сценарий",
    )
    parser.add_argument(
        "--scenario", action="append", metavar="ИМЯ", help="только этот сценарий; можно несколько"
    )
    try:
        arguments = parser.parse_args(argv)
    except SystemExit as stop:
        return stop.code if isinstance(stop.code, int) else 2
    try:
        settings = load_settings()
    except SettingsError as failure:
        print(f"{failure} Проверка не начата.", file=sys.stderr)
        return 2
    if arguments.model:
        settings = replace(settings, model=arguments.model)
    if not settings.model:
        print(
            f"В настройках не задана модель, проверка не начата. Запишите ключ model в файл "
            f"{settings_path()} или передайте --model. Образец файла:\n{SETTINGS_SAMPLE}",
            file=sys.stderr,
        )
        return 2
    chosen = [s for s in SCENARIOS if not arguments.scenario or s.name in arguments.scenario]
    if not chosen:
        known = ", ".join(scenario.name for scenario in SCENARIOS)
        print(f"Таких сценариев нет. Известные сценарии: {known}.", file=sys.stderr)
        return 2

    # Пакет openai нужен только здесь; тесты программы проверки обходятся без него.
    from local_agents.openai_model import OpenAIModel

    results: list[ScenarioResult] = []
    for scenario in chosen:
        for _ in range(arguments.repeats):
            result = run_scenario(
                scenario, OpenAIModel(settings), context_window=settings.context_window
            )
            results.append(result)
            mark = "пройден" if result.passed else "НЕ пройден"
            print(f"{scenario.name}: {mark} за {result.seconds:.0f} с", file=sys.stderr)
    print(f"Модель: {settings.model}, окно {settings.context_window} токенов, ")
    print(f"оценка размера — {CHARS_PER_TOKEN} символа на токен.\n")
    print(report(results))
    return 0 if all(result.passed for result in results) else 1


if __name__ == "__main__":
    raise SystemExit(main())
