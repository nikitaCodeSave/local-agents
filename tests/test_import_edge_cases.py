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


# --- найдено ревью: разбор ---------------------------------------------------------------------


def test_second_organization_does_not_replace_the_first() -> None:
    data = card(
        "N:;X;;;", "ORG:Первая работа", "TITLE:Юрист", "ORG:Вторая работа", "TITLE:Консультант"
    )

    parsed = parse_vcards(data)[0]

    assert parsed.organization == "Первая работа; Вторая работа"
    assert parsed.title == "Юрист; Консультант"


def test_card_without_end_before_the_next_card_is_kept() -> None:
    cut = (
        b"BEGIN:VCARD\r\nVERSION:3.0\r\nN:;\xd0\x9f\xd0\xb5\xd1\x80\xd0\xb2\xd1\x8b\xd0\xb9;;;\r\n"
    )

    names = [parsed.name for parsed in parse_vcards(cut + card("N:;Второй;;;"))]

    assert names == ["Первый", "Второй"]


def test_card_nested_in_agent_property_does_not_erase_the_outer_card() -> None:
    """vCard 2.1: карточка секретаря внутри карточки начальника — два человека."""
    data = (
        "BEGIN:VCARD\r\nVERSION:2.1\r\nN:;Начальник;;;\r\nAGENT:\r\n"
        "BEGIN:VCARD\r\nVERSION:2.1\r\nN:;Секретарь;;;\r\nEND:VCARD\r\n"
        "EMAIL:boss@example.com\r\nEND:VCARD\r\n"
    ).encode()

    cards = parse_vcards(data)

    assert [parsed.name for parsed in cards] == ["Начальник", "Секретарь"]
    assert cards[0].emails == ("boss@example.com",)


def test_folding_of_version_2_1_keeps_the_space() -> None:
    """В 2.1 строку сворачивают по пробелу, и этот пробел — часть значения."""
    data = card("N:;X;;;", "NOTE:Hello dear\r\n world of notes", version="2.1")

    assert parse_vcards(data)[0].notes == ("Hello dear world of notes",)


def test_file_with_cr_line_endings_is_read() -> None:
    data = card("N:;Мама;;;", "TEL:+7 000 111-22-33").replace(b"\r\n", b"\r")

    assert [parsed.name for parsed in parse_vcards(data)] == ["Мама"]


@pytest.mark.parametrize("encoding", ["utf-16-le", "utf-16-be"])
def test_utf16_file_without_bom_is_read(encoding: str) -> None:
    data = card("N:;Мама;;;").decode().encode(encoding)

    assert [parsed.name for parsed in parse_vcards(data)] == ["Мама"]


@pytest.mark.parametrize(
    ("line", "label"),
    [("TEL;WORK;FAX:+7 000 111-22-33", "FAX"), ("TEL;X-Dacha:+7 000 111-22-33", "Dacha")],
    ids=["fax_at_work", "own_label_of_android"],
)
def test_phone_label_prefers_fax_and_keeps_own_label(line: str, label: str) -> None:
    assert parse_vcards(card("N:;X;;;", line, version="2.1"))[0].phones[0].label == label


def test_unknown_charset_does_not_raise() -> None:
    assert parse_vcards(card("FN;CHARSET=undefined:X", version="2.1"))[0].name == "X"


# --- найдено ревью: импорт ---------------------------------------------------------------------


def data_lines_of(file: Path) -> list[str]:
    """Непустые строки раздела «Контактные данные»."""
    text = file.read_text(encoding="utf-8")
    section = text.split("## Контактные данные\n", 1)[1].split("## Факты", 1)[0]
    return [line for line in section.splitlines() if line]


@pytest.mark.parametrize(
    ("line", "version", "raw"),
    [
        ("TEL;type=WORK:8 (000) 123-45-67,,123", "3.0", "8 (000) 123-45-67,,123"),
        ("TEL;TYPE=work:tel:+7-000-123-45-67;ext=55", "4.0", "+7-000-123-45-67;ext=55"),
        ("TEL;type=WORK:8 (000) 123-45-67 доб. 12", "3.0", "8 (000) 123-45-67 доб. 12"),
    ],
    ids=["pause_and_digits", "ext_parameter", "words"],
)
def test_extension_is_not_glued_to_the_phone_number(
    tmp_path: Path, root: Path, line: str, version: str, raw: str
) -> None:
    """Добавочный номер не входит в номер; запись из выгрузки остаётся Фактом."""
    created = bring(tmp_path, root, card("N:;Офис;;;", line, version=version))

    assert data_lines_of(root / created[0]) == ["- телефон (рабочий): +70001234567"]
    assert facts_of(root / created[0]) == (f"Телефон: {raw}",)


def test_repeated_lines_of_one_note_are_all_kept(tmp_path: Path, root: Path) -> None:
    created = bring(tmp_path, root, card("N:;Сосед;;;", "NOTE:Долги:\\n500\\nВернул:\\n500"))

    assert facts_of(root / created[0]) == ("Долги:", "500", "Вернул:", "500")


def test_email_with_line_break_does_not_break_the_file(tmp_path: Path, root: Path) -> None:
    """Значение с переводом строки — не email: оно уходит в Факты одной строкой."""
    from local_agents.contacts import check_contact_format

    line = "EMAIL;ENCODING=QUOTED-PRINTABLE:a@example.com=0A## =D0=96=D1=83=D1=80=D0=BD=D0=B0=D0=BB"
    created = bring(tmp_path, root, card("N:;Мама;;;", line, version="2.1"))

    text = (root / created[0]).read_text(encoding="utf-8")
    assert check_contact_format(created[0], text) == []
    assert data_lines_of(root / created[0]) == []
    assert facts_of(root / created[0]) == ("Email: a@example.com ## Журнал",)


def test_very_long_name_does_not_stop_the_import(tmp_path: Path, root: Path) -> None:
    """Имя длиннее, чем позволяет имя файла: файл назван короче, заголовок — полностью."""
    long_name = "Я" * 130
    created = bring(
        tmp_path,
        root,
        card("N:;Первый;;;"),
        card(f"N:;{long_name};;;"),
        card("N:;Третий;;;"),
    )

    assert len(created) == 3
    assert all(len(name.encode("utf-8")) <= 255 for name in created)
    assert (root / created[1]).read_text(encoding="utf-8").startswith(f"# {long_name}\n")


@pytest.mark.parametrize(
    "line",
    ["- Телефон: +7 000 111-22-33", "* телефон: 8 000 111 22 33", "- телефон:+70001112233"],
    ids=["capital", "asterisk", "no_space"],
)
def test_phone_written_by_hand_in_base_is_recognised(tmp_path: Path, root: Path, line: str) -> None:
    text = f"# Иванов Пётр\n\n## Контактные данные\n{line}\n\n## Факты\n\n## Журнал\n"
    (root / "Иванов Пётр.md").write_text(text, encoding="utf-8")

    created = bring(tmp_path, root, card("N:Иванов;Пётр;;;", "TEL:80001112233"))

    assert created == ()
    assert sorted(path.name for path in root.iterdir()) == ["Иванов Пётр.md"]


def test_birthday_that_is_not_in_calendar_becomes_a_fact(tmp_path: Path, root: Path) -> None:
    created = bring(tmp_path, root, card("N:;Мама;;;", "BDAY:1985-02-30"))

    assert data_lines_of(root / created[0]) == []
    assert facts_of(root / created[0]) == ("День рождения: 1985-02-30",)


def test_summary_names_organization_of_card_without_name(tmp_path: Path, root: Path) -> None:
    """Android пишет контакт-организацию без `N` и `FN`: отчёт показывает, что это за карточка."""
    export = tmp_path / "export.vcf"
    export.write_bytes(card("ORG:Такси Везёт", "TEL:+7 000 111-22-33", version="2.1"))

    report = import_vcards([export], root)

    assert report.skipped_nameless == 1
    assert "Такси Везёт" in report.summary()
    assert "+7 000 111-22-33" in report.summary()


def test_summary_shows_what_nameless_cards_held(tmp_path: Path, root: Path) -> None:
    """Карточку без имени владелец заводит руками — отчёт показывает, что в ней было."""
    export = tmp_path / "export.vcf"
    export.write_bytes(card("TEL:+7 000 999-00-11", "NOTE:Сантехник"))

    summary = import_vcards([export], root).summary()

    assert "+7 000 999-00-11" in summary
    assert "Сантехник" in summary


def test_contact_text_keeps_every_value_on_one_line() -> None:
    from local_agents.contacts import check_contact_format

    contact = Contact(
        name="Мама\n## Журнал",
        phones=(("+70001112233", "дом\n## Факты"),),
        emails=("a@example.com\n### вчера",),
        facts=("строка\n## Журнал",),
    )

    assert check_contact_format("Мама.md", contact.text()) == []


# --- найдено ревью: команда и create_contact ---------------------------------------------------


def test_command_reports_wrong_call_in_russian_and_returns_code(
    capsys: pytest.CaptureFixture[str],
) -> None:
    from local_agents.cli import main

    code = main(["import", "--base"])

    assert code == 2
    assert "Команда вызвана неверно" in capsys.readouterr().err


def test_command_reports_exports_directory_that_is_a_file_without_traceback(
    project: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """На месте каталога выгрузок лежит файл — отказ с путём, а не трассировка."""
    from local_agents.cli import main

    (project / "data").mkdir()
    (project / "data" / "import").write_text("не каталог", encoding="utf-8")

    code = main(["import"])

    refusal = capsys.readouterr().err
    assert code == 2
    assert str(project / "data" / "import") in refusal
    assert "Импорт не начат" in refusal
    assert not (project / "data" / "base").exists()


def test_command_reports_project_in_home_of_unknown_user_without_traceback(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from local_agents.cli import main

    monkeypatch.setenv("LOCAL_AGENTS_PROJECT", "~no-such-user-for-local-agents/project")

    code = main(["undo"])

    refusal = capsys.readouterr().err
    assert code == 2
    assert "LOCAL_AGENTS_PROJECT" in refusal
    assert "Команда не выполнена" in refusal


@pytest.mark.parametrize("argv", [["--help"], ["chat"], ["import"]], ids=["help", "chat", "import"])
def test_command_outside_a_clone_asks_for_the_project_variable(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    argv: list[str],
) -> None:
    """Пакет установлен не из клона, переменная не задана — сообщение, а не трассировка."""
    from local_agents import settings
    from local_agents.cli import main

    monkeypatch.delenv("LOCAL_AGENTS_PROJECT")
    monkeypatch.setattr(
        settings, "__file__", str(tmp_path / "site-packages" / "local_agents" / "settings.py")
    )

    code = main(argv)

    refusal = capsys.readouterr().err
    assert code == 2
    assert "LOCAL_AGENTS_PROJECT" in refusal
    assert "Команда не выполнена" in refusal


def test_command_reports_unknown_home_directory_without_traceback(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    from local_agents.cli import main

    export = tmp_path / "export.vcf"
    export.write_bytes(card("N:;Мама;;;"))

    code = main(["import", str(export), "--base", "~no-such-user-for-local-agents/base"])

    assert code != 0
    assert "Traceback" not in capsys.readouterr().err


@pytest.mark.parametrize("birthday", ["--07-01", "--0701"])
def test_create_contact_accepts_birthday_without_year(root: Path, birthday: str) -> None:
    """Формат Базы знает день рождения без года — tool тоже должен его принимать."""
    from local_agents.contacts import contact_tools
    from local_agents.toolkit import Toolbox

    result = Toolbox(contact_tools(root)).call(
        "create_contact", {"name": "Мама", "birthday": birthday}
    )

    assert not result.is_error, result.text
    assert data_lines_of(root / "Мама.md") == ["- день рождения: --07-01"]


def test_create_contact_rejects_birthday_without_year_that_is_not_in_calendar(root: Path) -> None:
    from local_agents.contacts import contact_tools
    from local_agents.toolkit import Toolbox

    result = Toolbox(contact_tools(root)).call(
        "create_contact", {"name": "Мама", "birthday": "--13-01"}
    )

    assert result.is_error
    assert "--13-01" in result.text


# --- найдено ревью тикета #24 ------------------------------------------------------------------


@pytest.mark.parametrize(
    "argv",
    [["--help"], ["chat", "--help"], ["import", "--help"], ["undo", "--help"], ["mcp", "--help"]],
    ids=["program", "chat", "import", "undo", "mcp"],
)
def test_help_survives_a_percent_sign_in_the_project_directory(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    argv: list[str],
) -> None:
    """Путь в справке — не шаблон: argparse подставляет в текст справки через `%`."""
    from local_agents.cli import main

    project = tmp_path / "100%done" / "%(prog)s"
    monkeypatch.setenv("LOCAL_AGENTS_PROJECT", str(project))

    code = main(argv)

    assert code == 0
    assert str(project / "config.toml") in "".join(capsys.readouterr().out.split())


@pytest.mark.parametrize("base", [".", "data", "..", "data/..", "data/import"])
def test_base_from_settings_that_holds_the_settings_or_the_exports_is_refused(
    project: Path, base: str
) -> None:
    """База в самом Каталоге проекта затянула бы в свою Историю настройки, Выгрузки и код."""
    from local_agents.settings import SettingsError, load_settings

    (project / "config.toml").write_text(f'base = "{base}"\n', encoding="utf-8")

    with pytest.raises(SettingsError) as refusal:
        load_settings()

    assert str(project / "config.toml") in str(refusal.value)
    assert "base" in str(refusal.value)
    assert "data/base" in str(refusal.value)


@pytest.mark.parametrize("base", ["data/base", "people", "data/contacts", "data/import-old"])
def test_base_next_to_the_exports_is_accepted(project: Path, base: str) -> None:
    from local_agents.settings import load_settings

    (project / "config.toml").write_text(f'base = "{base}"\n', encoding="utf-8")

    assert load_settings().base == project / base


@pytest.mark.skipif(shutil.which("git") is None, reason="в системе нет git")
def test_command_refuses_the_project_directory_as_the_base(
    project: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """`--base` на сам Каталог проекта: его git — история кода, а не История Базы."""
    from local_agents.cli import main

    (project / "data" / "import").mkdir(parents=True)
    (project / "data" / "import" / "a.vcf").write_bytes(card("N:;Мама;;;"))
    subprocess.run(["git", "init", "-q", str(project)], check=True)

    code = main(["import", "--base", str(project)])

    assert code == 2
    assert "Команда не выполнена" in capsys.readouterr().err
    assert not list(project.glob("*.md"))
    log = subprocess.run(
        ["git", "-C", str(project), "log", "--oneline"], capture_output=True, text=True
    )
    assert log.stdout == ""
