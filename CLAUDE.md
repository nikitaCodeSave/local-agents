# local-agents
<!-- harness -->

Локальный агентный функционал: инструменты (tools) для локальных LLM, которые расширяют то, что
агенты могут делать в системе, — чтобы они совершали больше действий и доводили задачи до конца.
Готово — новое действие агента проверено тестом.

## Commands

```bash
uv sync                                                # установка
uv run pytest                                          # все тесты; один: uv run pytest tests/test_x.py::test_y
uv run ruff check . && uv run ruff format --check .    # lint / format
uv run pyright                                         # typecheck
```

Проверка всего репозитория — эти команды завершаются с кодом 0; локально — по просьбе владельца
и перед каждым слиянием, которое делает агент; в CI — когда CI появится.

## Boundaries

- **Always:** обновлять тест или схему tool'а, которых касается изменение ·
  harness observations go to the kit's repository (/harness:wrap files them)
- **Ask first:** новый CI job · новый класс медленных тестов (Docker, сеть, прогоны с живой
  моделью, браузерный end-to-end)
- **Разрешено заранее** (владелец, 2026-12-05; для карты Контактов, issue #2): прогоны с живой
  моделью на `127.0.0.1:8000/v1` · агент сам открывает PR и сливает его без `/harness:wrap`,
  когда команды проверки завершились с кодом 0 и ревью пройдено
- **Never:** force-push · `git reset --hard` — продублировано в `.claude/settings.json`
- Доступ к файлам и секретам этой машины не ограничен — решение владельца.

## Agent skills

### Issue tracker

Задачи и спеки — GitHub Issues этого репозитория, через `gh`.
См. `docs/agents/issue-tracker.md`.

### Triage labels

Пять канонических ролей, метка = имя роли (`needs-triage`,
`needs-info`, `ready-for-agent`, `ready-for-human`, `wontfix`).
См. `docs/agents/triage-labels.md`.

### Domain docs

Single-context: `GLOSSARY.md` и `docs/adr/` в корне, создаются
при первом термине или решении. См. `docs/agents/domain.md`.
