"""Общие файловые tools для локальной модели: `read`, `grep`, `glob`, `edit`.

Работают только внутри корневого каталога, который получают параметром, и ничего не знают
о том, что в нём лежит. Каждый вызов самодостаточен: читает диск в момент вызова и не помнит
прежних вызовов. Тексты для модели — на английском: кириллица стоит больше токенов.

`Root`, `format_warning`, `write_atomic` и `create_atomic` — то, на чём слой поверх строит свои
tools с теми же границами и той же защитой данных.
"""

from __future__ import annotations

import contextlib
import os
import re
import secrets
import stat
import tempfile
import unicodedata
from collections.abc import Callable, Iterator, Sequence
from pathlib import Path

from local_agents.toolkit import Tool, ToolError

# (относительный путь, полный текст) -> список проблем; пусто = формат цел
FormatCheck = Callable[[str, str], Sequence[str]]

_GREP_LINE_CHARS = 300


def file_tools(
    root: str | Path,
    *,
    max_result_chars: int = 12_000,
    check: FormatCheck | None = None,
) -> list[Tool]:
    files = _Files(Root(root), max_result_chars, check)
    return [
        Tool("read", _READ_DESCRIPTION, _READ_PARAMETERS, files.read),
        Tool("grep", _GREP_DESCRIPTION, _GREP_PARAMETERS, files.grep),
        Tool("glob", _GLOB_DESCRIPTION, _GLOB_PARAMETERS, files.glob),
        Tool("edit", _EDIT_DESCRIPTION, _EDIT_PARAMETERS, files.edit),
    ]


class Root:
    """Корневой каталог: пути внутри него и работа с файлами с ошибками, адресованными модели."""

    def __init__(self, root: str | Path) -> None:
        self.path = Path(os.path.realpath(root))

    def resolve(self, path: str) -> Path:
        """Путь внутри корня. `..`, абсолютные пути и симлинки наружу отклоняются."""
        resolved = Path(os.path.realpath(self.path / path))
        if not self.contains(resolved):
            raise ToolError(
                f"Path {path!r} is outside the base directory. Use a path relative to the "
                "base directory, for example 'notes/file.md'."
            )
        return resolved

    def contains(self, real_path: Path) -> bool:
        return real_path == self.path or self.path in real_path.parents

    def relative(self, path: Path) -> str:
        return path.relative_to(self.path).as_posix() if path != self.path else "."

    def read_text(self, target: Path) -> str:
        rel = self.relative(target)
        try:
            return target.read_bytes().decode("utf-8")
        except (FileNotFoundError, NotADirectoryError):
            raise ToolError(
                f"File {rel!r} does not exist. Use glob to find files by name."
            ) from None
        except UnicodeDecodeError:
            raise ToolError(f"{rel!r} is not a UTF-8 text file and cannot be read.") from None
        except OSError as error:
            raise ToolError(f"{rel!r} cannot be read: {error.strerror or error}.") from None

    def write_text(self, target: Path, text: str) -> None:
        """Атомарно заменяет текст существующего файла."""
        rel = self.relative(target)
        # Файл, помеченный только для чтения, не меняем, хотя переименование это позволяет.
        if not os.access(target, os.W_OK):
            raise ToolError(f"{rel} is read-only and cannot be changed.")
        try:
            write_atomic(target, text)
        except OSError as error:
            raise ToolError(f"{rel} cannot be changed: {error.strerror or error}.") from None


def format_warning(rel: str, problems: Sequence[str]) -> str:
    """Предупреждение для результата tool о файле со сломанным форматом; пусто, если он цел."""
    if not problems:
        return ""
    return f"\nWarning: the format of {rel} has problems:{_bulleted(problems)}"


def _bulleted(items: Sequence[str]) -> str:
    return "".join(f"\n- {item}" for item in items)


class _Files:
    def __init__(self, root: Root, max_chars: int, check: FormatCheck | None) -> None:
        self.root = root
        self.max_chars = max_chars
        self.check = check

    # --- tools -------------------------------------------------------------------------

    def read(self, path: str, offset: int = 1, limit: int | None = None) -> str:
        target = self.root.resolve(path)
        rel = self.root.relative(target)
        if target.is_dir():
            raise ToolError(
                f"{path!r} is a folder, not a file. To list its files call glob with "
                f"pattern '*' and path {rel!r}."
            )
        lines = _split_lines(self.root.read_text(target))
        total = len(lines)
        first = max(offset, 1)
        if total == 0 and first == 1:
            return "[the file is empty]"
        if first > total:
            raise ToolError(
                f"offset {offset} is beyond the end of the file: {rel} has {total} lines."
            )
        end = total if limit is None or limit < 1 else min(total, first - 1 + limit)

        shown: list[str] = []
        used = 0
        index = first - 1
        while index < end and used + len(lines[index]) <= self.max_chars:
            shown.append(lines[index])
            used += len(lines[index])
            index += 1

        if index == end:
            body = "".join(shown)
            if end == total:
                return body
            return _with_note(
                body, f"[lines {first}-{end} of {total}; continue with offset={end + 1}]"
            )
        if shown:
            return _with_note(
                "".join(shown),
                f"[lines {first}-{index} of {total}: the file is longer than one result and "
                f"the rest is NOT shown. To find something in it, call grep with path set to "
                f"this file; to read on, continue with offset={index + 1}]",
            )
        # Одна строка длиннее потолка: показываем её начало и идём дальше.
        cut = lines[index].rstrip("\n")[: max(self.max_chars - 1, 0)]
        rest = (
            f"continue with offset={index + 2}"
            if index + 1 < total
            else "it is the last line of the file"
        )
        return _with_note(
            cut,
            f"[line {index + 1} of {total} is too long and is shown cut to {len(cut)} "
            f"characters; {rest}]",
        )

    def grep(
        self,
        pattern: str,
        path: str = ".",
        glob: str | None = None,
        ignore_case: bool = True,
    ) -> str:
        start = self.root.resolve(path)
        if not start.exists():
            raise ToolError(f"{path!r} does not exist. Use glob to see which files exist.")
        files = list(self._walk(start))
        if glob:
            accepts = _glob_matcher(glob, start if start.is_dir() else start.parent, self.root.path)
            files = [file for file in files if accepts(file)]

        # Шаблон ищется и как выражение, и как обычный текст: «7 (916)» — валидное
        # выражение, но ищут им именно этот текст.
        flags = re.IGNORECASE if ignore_case else 0
        needle = _nfc(pattern)
        regexes = [re.compile(re.escape(needle), flags)]
        note = ""
        try:
            regexes.append(re.compile(needle, flags))
        except re.error:
            note = "[the pattern is not a valid regular expression, so it was searched as text]"

        matches = self._search(files, regexes)
        if not matches:
            # Фраза из нескольких слов не находится, если в файле слова стоят иначе.
            words = [word for word in pattern.split() if any(char.isalpha() for char in word)]
            advice = (
                " Try one word of it: in the files the words may go in another order."
                if len(words) > 1
                else ""
            )
            return f"No matches found for {pattern!r}.{advice}"
        return _listing(
            matches,
            self.max_chars,
            "matches; narrow the pattern, or set path or glob, to see the rest",
            note,
        )

    def glob(self, pattern: str, path: str = ".") -> str:
        start = self.root.resolve(path)
        if not start.is_dir():
            raise ToolError(
                f"{path!r} is not a folder. Leave path out to search the whole base directory."
            )
        # Имя каталога вместо шаблона — просьба показать его содержимое.
        named = pattern.strip().rstrip("/")
        if named and not set(named) & set("*?["):
            folder = Path(os.path.realpath(start / named))
            if folder.is_dir() and self.root.contains(folder):
                start, pattern = folder, "**"

        accepts = _glob_matcher(pattern, start, self.root.path)
        found = [self.root.relative(file) for file in self._walk(start) if accepts(file)]
        if not found:
            return f"No files match {pattern!r}."
        found.sort(key=_alphabetical)
        return _listing(
            found, self.max_chars, "files; use a narrower pattern or set path to see the rest"
        )

    def edit(self, path: str, old_string: str, new_string: str) -> str:
        target = self.root.resolve(path)
        if target.is_dir():
            raise ToolError(f"{path!r} is a folder, not a file.")
        if not target.exists():
            raise ToolError(
                f"File {path!r} does not exist. edit changes existing files and cannot "
                "create one. Use glob to find the file."
            )
        if old_string == "":
            raise ToolError(
                "old_string is empty. Copy into old_string the exact fragment of the file "
                "that must be replaced."
            )
        if old_string == new_string:
            raise ToolError("old_string and new_string are the same, so nothing would change.")

        rel = self.root.relative(target)
        text = self.root.read_text(target)
        if old_string not in text:
            # Фрагмент из результата поиска может отличаться от файла формой Юникода.
            for normalize in (_nfc, _nfd):
                if normalize(old_string) in text:
                    old_string, new_string = normalize(old_string), normalize(new_string)
                    break
        count = _count_occurrences(text, old_string)
        if count == 0:
            raise ToolError(
                f"old_string was not found in {rel}. Read the file again and copy the "
                "fragment exactly as it is there, with the same spaces and line breaks."
            )
        if count > 1:
            raise ToolError(
                f"old_string occurs {count} times in {rel}. Add the neighbouring lines to "
                "old_string so that it matches exactly one place."
            )
        new_text = text.replace(old_string, new_string, 1)

        warning = ""
        if self.check is not None:
            problems = list(self.check(rel, new_text))
            if problems and not self.check(rel, text):
                raise ToolError(
                    f"The edit was not applied because it would break the format of "
                    f"{rel}:{_bulleted(problems)}\n"
                    "The file is unchanged. Fix new_string and try again."
                )
            warning = format_warning(rel, problems)
        self.root.write_text(target, new_text)
        return (
            f"Edited {rel}: replaced {_count_lines(old_string)} line(s) with "
            f"{_count_lines(new_string)} line(s).{warning}"
        )

    # --- общее -------------------------------------------------------------------------

    def _walk(self, start: Path) -> Iterator[Path]:
        """Файлы под `start`. Имена с точки пропускаются, в том числе за симлинком."""
        if start.is_file():
            yield start
            return
        for folder, folders, names in os.walk(start):
            folders[:] = sorted(name for name in folders if not name.startswith("."))
            for name in sorted(names):
                file = Path(folder, name)
                if name.startswith(".") or not file.is_file():
                    continue
                if file.is_symlink() and not self._searchable(Path(os.path.realpath(file))):
                    continue
                yield file

    def _searchable(self, real_path: Path) -> bool:
        """Цель симлинка лежит внутри корня и не в скрытом каталоге."""
        return self.root.contains(real_path) and not any(
            part.startswith(".") for part in real_path.relative_to(self.root.path).parts
        )

    def _search(self, files: Sequence[Path], regexes: Sequence[re.Pattern[str]]) -> list[str]:
        matches: list[str] = []
        for file in files:
            try:
                text = file.read_bytes().decode("utf-8")
            except (OSError, UnicodeDecodeError):
                continue
            rel = self.root.relative(file)
            for number, line in enumerate(_split_lines(text), start=1):
                shown = line.rstrip("\r\n")
                if any(regex.search(_nfc(shown)) for regex in regexes):
                    if len(shown) > _GREP_LINE_CHARS:
                        shown = shown[:_GREP_LINE_CHARS] + "…"
                    matches.append(f"{rel}:{number}:{shown}")
        return matches


# --- вспомогательное -----------------------------------------------------------------------


def _nfc(text: str) -> str:
    return unicodedata.normalize("NFC", text)


def _nfd(text: str) -> str:
    return unicodedata.normalize("NFD", text)


def _alphabetical(rel_path: str) -> tuple[str, str]:
    """Ключ сортировки без учёта регистра; «ё» идёт сразу после «е», как в алфавите."""
    return _nfc(rel_path).casefold().replace("ё", "е\U0010ffff"), rel_path


def _split_lines(text: str) -> list[str]:
    """Строки с их `\\n`; в отличие от `splitlines`, делит только по `\\n`."""
    parts = text.split("\n")
    lines = [part + "\n" for part in parts[:-1]]
    if parts[-1]:
        lines.append(parts[-1])
    return lines


def _count_lines(text: str) -> int:
    return len(_split_lines(text))


def _count_occurrences(text: str, fragment: str) -> int:
    """Число вхождений с учётом пересекающихся: «\\n\\n» в «\\n\\n\\n» встречается дважды."""
    count = 0
    index = text.find(fragment)
    while index != -1:
        count += 1
        index = text.find(fragment, index + 1)
    return count


def _with_note(body: str, note: str) -> str:
    if not note:
        return body
    if body and not body.endswith("\n"):
        body += "\n"
    return body + note


def _listing(lines: Sequence[str], max_chars: int, rest_advice: str, note: str = "") -> str:
    """Список по строке на элемент; не поместившийся хвост заменяется пометкой с общим числом."""
    shown: list[str] = []
    used = 0
    for line in lines:
        used += len(line) + 1
        if used > max_chars:
            break
        shown.append(line)
    if len(shown) < len(lines):
        note = f"[showing the first {len(shown)} of {len(lines)} {rest_advice}]"
    return _with_note("".join(line + "\n" for line in shown), note)


def _glob_matcher(pattern: str, start: Path, root: Path) -> Callable[[Path], bool]:
    """Шаблон без `/` сравнивается с именем файла, с `/` — с путём от каталога поиска."""
    cleaned = _nfc(pattern.strip())
    while cleaned.startswith("./"):
        cleaned = cleaned[2:]
    cleaned = cleaned.lstrip("/")
    regex = re.compile(_glob_to_regex(cleaned), re.IGNORECASE)
    by_name = "/" not in cleaned

    def accepts(file: Path) -> bool:
        if by_name:
            return regex.fullmatch(_nfc(file.name)) is not None
        # Модель может отсчитать путь и от каталога поиска, и от корня — принимаем оба.
        return any(
            regex.fullmatch(_nfc(file.relative_to(origin).as_posix())) is not None
            for origin in (start, root)
        )

    return accepts


def _glob_to_regex(pattern: str) -> str:
    out: list[str] = []
    index = 0
    while index < len(pattern):
        char = pattern[index]
        if pattern.startswith("**/", index):
            out.append("(?:.*/)?")
            index += 3
        elif pattern.startswith("**", index):
            out.append(".*")
            index += 2
        elif char == "*":
            out.append("[^/]*")
            index += 1
        elif char == "?":
            out.append("[^/]")
            index += 1
        elif char == "[" and "]" in pattern[index + 2 :]:
            close = pattern.index("]", index + 2)
            inner = pattern[index + 1 : close]
            negate = inner[0] in "!^"
            inner = inner[1:] if negate else inner
            out.append("[" + ("^" if negate else "") + inner.replace("\\", "\\\\") + "]")
            index = close + 1
        else:
            out.append(re.escape(char))
            index += 1
    return "".join(out)


def write_atomic(target: Path, text: str) -> None:
    """Запись через временный файл и переименование: файл либо прежний, либо новый целиком."""
    mode = stat.S_IMODE(target.stat().st_mode)
    handle, temporary = tempfile.mkstemp(dir=target.parent, prefix=f".{target.name}.")
    try:
        _write_synced(handle, text)
        os.chmod(temporary, mode)
        os.replace(temporary, target)
    except BaseException:
        with contextlib.suppress(FileNotFoundError):
            os.unlink(temporary)
        raise


def create_atomic(target: Path, text: str) -> None:
    """Создаёт новый файл целиком и не заменяет существующий: тогда `FileExistsError`.

    Текст пишется во временный файл, который затем получает имя `target` жёсткой ссылкой:
    ссылка, в отличие от переименования, не ложится поверх существующего файла.
    """
    temporary = target.with_name(f".{target.name}.{secrets.token_hex(4)}")
    # Права — как у обычного нового файла: 0o666 за вычетом umask.
    handle = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o666)
    try:
        _write_synced(handle, text)
        os.link(temporary, target)
    finally:
        with contextlib.suppress(FileNotFoundError):
            os.unlink(temporary)


def _write_synced(handle: int, text: str) -> None:
    """Пишет текст в открытый файл и дожидается, пока он окажется на диске."""
    with os.fdopen(handle, "wb") as stream:
        stream.write(text.encode("utf-8"))
        stream.flush()
        os.fsync(stream.fileno())


# --- описания для модели -------------------------------------------------------------------

_PATH_NOTE = "Path relative to the base directory, for example 'notes/file.md'."

_READ_DESCRIPTION = (
    "Read a text file. Returns the text of the file exactly as it is stored. "
    "A large file is returned in parts: when the result ends with a line like "
    "'[... continue with offset=N]', call read again with that offset to get the next part. "
    "To find the right file first, use glob (by file name) or grep (by text inside files)."
)
_READ_PARAMETERS = {
    "type": "object",
    "properties": {
        "path": {"type": "string", "description": _PATH_NOTE},
        "offset": {
            "type": "integer",
            "description": "Number of the first line to return; lines are counted from 1.",
        },
        "limit": {"type": "integer", "description": "How many lines to return at most."},
    },
    "required": ["path"],
}

_GREP_DESCRIPTION = (
    "Search for text inside files. Returns one line per match in the form "
    "'path:line number:text of the line'. Letter case is ignored by default. "
    "pattern is a regular expression; a plain word, name or number works as it is. "
    "Without path all files are searched. Use grep to find which files mention something, "
    "then read the file you need."
)
_GREP_PARAMETERS = {
    "type": "object",
    "properties": {
        "pattern": {"type": "string", "description": "Text or regular expression to find."},
        "path": {
            "type": "string",
            "description": "Folder or single file to search in, relative to the base directory.",
        },
        "glob": {
            "type": "string",
            "description": "Search only files whose name matches, for example '*.md'.",
        },
        "ignore_case": {
            "type": "boolean",
            "description": "Set to false to match letter case exactly. Default: true.",
        },
    },
    "required": ["pattern"],
}

_GLOB_DESCRIPTION = (
    "Find files by name. Returns the matching file paths, one per line, in alphabetical "
    "order. In pattern, '*' stands for any characters, '?' for one character and '**' for "
    "any folders: '*.md' finds every .md file at any depth, 'notes/*.md' only the files "
    "directly in 'notes', '*smith*' the files whose name contains 'smith'. Letter case is "
    "ignored. Use glob to see which files exist; use grep to search inside files."
)
_GLOB_PARAMETERS = {
    "type": "object",
    "properties": {
        "pattern": {"type": "string", "description": "File name pattern, for example '*.md'."},
        "path": {
            "type": "string",
            "description": "Folder to search in, relative to the base directory.",
        },
    },
    "required": ["pattern"],
}

_EDIT_DESCRIPTION = (
    "Change a file by replacing one exact fragment of its text. The rest of the file stays "
    "untouched. old_string must be copied from the file exactly, with the same spaces and "
    "line breaks, and must occur in the file exactly once: if it occurs several times, "
    "include the neighbouring lines. To add text, put an existing line into old_string and "
    "the same line plus the new text into new_string. To delete the fragment, pass an empty "
    "new_string. edit cannot create a file."
)
_EDIT_PARAMETERS = {
    "type": "object",
    "properties": {
        "path": {"type": "string", "description": _PATH_NOTE},
        "old_string": {
            "type": "string",
            "description": "Exact fragment of the file to replace. Must be unique in the file.",
        },
        "new_string": {
            "type": "string",
            "description": "Text to put in its place. Empty string deletes the fragment.",
        },
    },
    "required": ["path", "old_string", "new_string"],
}
