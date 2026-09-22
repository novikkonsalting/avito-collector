# CLAUDE.md — avito-collector

Рабочие правила для агента в этом репозитории. Читается перед любой задачей.

## Что это

Локальный Windows-инструмент сбора публичных данных продавцов Avito с
uncertainty-safe историей. Не веб-сервис: GUI на tkinter + CLI на typer,
хранилище — локальный SQLite, выгрузка — research pack (ZIP) и Excel.

Целевая платформа — **Windows**. Linux/macOS годятся для разработки и тестов,
кроме GUI-модулей (нужен tkinter).

## Стек

- Python **>=3.11**
- Playwright (Chromium) — навигация
- SQLite — хранилище, версионированные миграции
- openpyxl — Excel-выгрузка
- Pillow — перцептивные отпечатки скриншотов
- typer — CLI
- pytest — тесты

## Команды

Разработка (Linux/macOS):

```bash
python -m venv .venv
.venv/bin/python -m pip install ".[dev]"
PYTHONPATH=src .venv/bin/python -m pytest -q
```

Без tkinter GUI-модули не собираются — исключить явно:

```bash
PYTHONPATH=src .venv/bin/python -m pytest -q \
  --ignore=tests/test_gui_batch_status_v351.py \
  --ignore=tests/test_gui_helpers.py
```

Windows: `run_tests.bat` (полный прогон), `install_windows.bat` (чистая установка),
`run_collector.bat` (запуск), `verify_install.bat` (проверка версии).

CLI:

```bat
run_collector.bat collect "URL" --details N --n 10
run_collector.bat batch sellers.txt --details N --n 10
run_collector.bat resume RUN_ID
run_collector.bat db-check
run_collector.bat version
```

**Установка только non-editable.** `pip install -e` в этом проекте запрещён и
проверяется тестом `test_installer_is_clean_non_editable_install`. Для локального
цикла разработки используйте `PYTHONPATH=src`, как делает `run_tests.bat`.

## Слои

Порядок важен: каждый слой знает только о нижележащих.

1. **GUI / CLI** (`gui.py`, `cli.py`) — общее ядро. Собственной extraction/history
   логики в GUI нет и быть не должно.
2. **BrowserSession** (`browser.py`) — один persistent context на run, bounded retry,
   ожидание ручной CAPTCHA без stdin. Единственное место, знающее про транспорт
   (`browser.mode`).
3. **Avito adapters** (`extractors/`) — **все** DOM-допущения локализованы здесь.
   `state.py` рядом: читает то, что страница публикует сама, от разметки не зависит.
4. **Observation / quality** (`quality.py`, `enums.py`) — `KNOWN / ABSENT_CONFIRMED /
   UNKNOWN / NOT_APPLICABLE`, contour states, false-empty gate.
5. **SQLite** (`db.py`) — миграции, наблюдения, чекпоинты, references.
6. **History** (`history.py`) — сравнение только с последним authoritative reference.
7. **Visual** (`visual.py`) — отпечатки, пороги изменения/дубликата.
8. **Export** (`exporter.py`) — research pack, Excel, контроль целостности.

## Инварианты — нарушать нельзя

Это ядро смысла продукта, а не стилистика. Любая правка, задевающая их, требует
явного обсуждения с автором.

- Отсутствие наблюдения ≠ отсутствие сущности.
- `UNKNOWN` никогда автоматически не превращается в `0 / FALSE / NO / EMPTY / REMOVED`.
- Stop ≠ complete. Coverage ≠ authority.
- Reference-ом может стать только snapshot с `history_eligible=true`.
- `PARTIAL / UNKNOWN / FAILED` не порождают negative disappearance history.
- `REMOVED / REVIEW_REMOVED` требуют COMPLETE+eligible текущего контура.
- Первый eligible snapshot создаёт baseline без массовых NEW/REMOVED.
- Переход `KNOWN → UNKNOWN` не является бизнес-событием.
- History commit и сдвиг reference атомарны.
- Resume допустим только внутри coherent observation window.
- Слабый fallback может сохранить observation, но не получает automatic authority.

## Приоритет извлечения

```
structured/identified DOM → local fallback selector → stable local link heuristic → page-wide heuristic
```

Ниже по списку — слабее. В частности: catalog fallback принимает только ссылки с
каноничным `_itemId`; page-wide текст «пусто/конец» остаётся stop heuristic и не
доказывает COMPLETE.

## Версии

Четыре константы в `src/avito_collector/__init__.py`:

| Константа | Смысл |
|---|---|
| `__version__` | версия сборки, дублируется в `pyproject.toml`, `install_windows.bat`, документации |
| `DB_SCHEMA_VERSION` | схема SQLite, меняется только вместе с миграцией в `db.py` |
| `EXPORT_SCHEMA_VERSION` | контракт research pack |
| `EXTRACTION_SEMANTIC_VERSION` | **граница семантики извлечения** |

`EXTRACTION_SEMANTIC_VERSION` поднимается только когда изменилось, *что именно
означают* извлечённые данные. Смена транспорта или добавление источника, который
заполняет пробелы на LOW confidence, границу не двигают. При её сдвиге старые
authoritative snapshots сохраняются, а первый eligible snapshot новой семантики
коммитится как baseline-only переход и атомарно становится новым reference —
межверсионные `NEW/REMOVED/PRICE_CHANGED` не выдумываются.

При подъёме `__version__` обновить: `__init__.py` (версия и `BUILD_ID`),
`pyproject.toml`, `install_windows.bat`, `START_HERE.txt`, README/ARCHITECTURE/
CONFIGURATION, и ожидаемые значения в `tests/test_clean_install_contract.py`.

## Чего не делать

- Не выносить DOM-селекторы за пределы `extractors/`.
- Не добавлять extraction- или history-логику в `gui.py`.
- Не использовать `input()` / stdin в пути ожидания CAPTCHA — окно браузера должно
  оставаться открытым, ввод не требуется.
- Не нормализовать неопределённость в ноль ради «красивой» выгрузки.
- Не расширять `CARD_SELECTORS` до широких маркеров вроде `[data-marker^="item-"]`.
- Не менять миграции задним числом — только новая миграция вперёд.
- Не коммитить `config.toml`, `data/`, `output/` (в `.gitignore`).

## Тесты

Фикстуры реальной разметки лежат в `tests/fixtures/`. Browser-зависимые тесты
пропускаются без установленного Chromium — это нормально, но перед правкой
экстракторов их стоит прогнать локально.

При исправлении бага в извлечении: сначала добавить фикстуру или regression-тест,
воспроизводящий поломку, потом чинить. Разметка Avito меняется молча — тест это
единственный способ заметить регресс.

Файлы `test_regressions_v3*.py` привязаны к версиям: новый баг — новый тест в файле
текущей версии, старые не переписывать.
