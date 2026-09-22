# Avito Competitor Intelligence Collector v3.7.0

Локальное Windows-приложение для воспроизводимого сбора публично отображаемых данных продавцов Avito по ТЗ v2.0. Collector сохраняет различие между **неизвестностью** и **подтверждённым отсутствием**: `UNKNOWN` не превращается в `0/FALSE/NO/EMPTY/REMOVED`, а partial/failed snapshot не повреждает authoritative history.

## Установка — только чистая

Эта поставка предназначена для установки в **новую папку**, а не для копирования файлов поверх предыдущей версии.

1. Распакуйте ZIP, например в `E:\avito_competitor_intelligence_collector_v3_5\`.
2. Дважды кликните `install_windows.bat`.
3. Установщик удаляет только локальную `.venv` и build-кэш внутри этой папки, создаёт окружение заново и устанавливает Collector **не в editable-режиме**.
4. После установки выполняется проверка реальной версии/пути модуля. Должно быть `collector_version = 3.7.0`.
5. Для дальнейшей работы — двойной клик `run_collector.bat`.

`verify_install.bat` в любой момент показывает версию, build ID, extraction semantic version и фактический путь установленного Python-пакета. Это защищает от ситуации, когда Windows продолжает запускать старый код.

## Обычный сценарий

Главный экран: **ссылка продавца → глубина сбора → НАЧАТЬ СБОР → прогресс → результат**.

Режимы:

- **Стандартный** — профиль, полный наблюдаемый каталог, детерминированная выборка подробных объявлений, отзывы, visual evidence;
- **Быстрый** — без открытия detailed item pages;
- **Полный** — подробная обработка всех найденных catalog items;
- **Настроить вручную** — технические `0 / N / all`.

## CAPTCHA / проверка безопасности

Collector не решает CAPTCHA автоматически и не обходит ограничения Avito.

Если Avito показывает проверку:

1. Chromium **остаётся открытым**.
2. GUI показывает состояние ожидания ручного действия.
3. Пройдите CAPTCHA непосредственно в открытом Chromium.
4. **Enter не требуется** — runtime вообще не использует `input()/stdin`.
5. Collector ждёт, пока обычная страница Avito станет наблюдаемой несколько последовательных раз, и продолжает автоматически.

По умолчанию ручное ожидание длится 900 секунд. Кратковременный пустой DOM после редиректа не считается успешным прохождением проверки.

## Через какой браузер идёт наблюдение — 3.6.0

Параметр `browser.mode` в `config.toml` выбирает транспорт. На то, **что** и **как** собирается,
он не влияет: экстракторы, quality, history и export одинаковы в обоих режимах.

- `playwright` (по умолчанию) — Playwright запускает собственную сборку Chromium. Ничего
  дополнительно устанавливать не нужно, поведение прежнее.
- `cdp` — Collector подключается к обычному Chrome/Edge по локальному debug-порту. Браузер
  запущен как обычно, с обычным постоянным профилем, поэтому страница не видит
  automation-конфигурацию: на одном и том же бинарнике Chromium в режиме `playwright`
  `navigator.webdriver === true`, в режиме `cdp` — `false`.

Включение:

```toml
[browser]
mode = "cdp"
cdp_user_data_dir = "data/chrome_cdp_profile"
```

При первом запуске откроется окно браузера с **отдельным** профилем — войдите в Avito вручную
один раз, дальше сессия сохраняется. Отдельный профиль здесь не прихоть: современные релизы
Chrome не открывают remote-debugging порт на профиле по умолчанию, поэтому подключиться к своему
повседневному Chrome не получится.

Что важно понимать про этот режим:

- Это **не** обход ограничений Avito и не маскировка. Командная строка не содержит флагов,
  меняющих fingerprint или отключающих защитные механизмы браузера. CAPTCHA по-прежнему
  проходится вручную, и весь механизм ожидания человека работает как раньше.
- Режим не гарантирует отсутствия CAPTCHA. Он убирает automation-конфигурацию запуска, но
  поведенческие признаки и ограничения по IP остаются. Насколько реже Avito будет показывать
  проверку — вопрос измерения, а не теории: оба режима переключаются флагом именно для того,
  чтобы это можно было сравнить по `ACCESS_CHECK`-событиям в `run.log`.
- Пока debug-порт открыт, любой локальный процесс может управлять этим профилем браузера и
  читать его куки. Поэтому используется выделенный профиль, а не основной.
- Браузер не закрывается после прогона: он ваш, хранит сессию и переиспользуется следующим
  продавцом в массовом режиме.
- `headless = true` в этом режиме запрещён валидацией конфигурации.

## Устойчивость навигации

`Page.goto` имеет ограниченные повторные попытки для временных сетевых ошибок (`ERR_CONNECTION_RESET`, timeout и т. п.). Это не proxy rotation и не обход ограничений — только bounded retry обычной навигации.

Закрытие пользователем Chromium трактуется как контролируемое прерывание/ABORT, а не как подтверждение отсутствия данных.

## Batch GUI Status v2 — 3.5.1

Массовый режим использует тот же SQLite progress/state слой, что и одиночный запуск. GUI получает `run_id` каждого продавца сразу после создания run, показывает живые `PROFILE / CATALOG / DETAILS / REVIEWS / VISUAL / EXPORT`, отдельную строку каждого продавца и различает техническое `COMPLETED` от `RESEARCH_READY`. Общий progress bar объединяет число завершённых продавцов и прогресс текущего run. После завершения batch итоговая таблица остаётся на экране до возврата на главный экран.

Это изменение интерфейса и orchestration telemetry; `EXTRACTION_SEMANTIC_VERSION` остаётся `3.5.0`, поэтому совместимая authoritative history не сбрасывается.

## Extraction v3.5

Зависимость от DOM Avito изолирована в `src/avito_collector/extractors/`.

Базовые hardening-изменения v3.2 сохранены, а в v3.5 после второго массового live-прогона дополнительно усилены:
- rating отзывов читает глубокое локальное SVG/CSS/ARIA-состояние пяти звёзд; при UNKNOWN в `quality.json` сохраняются только ограниченные технические fingerprints, без полного HTML;
- review-tab resolver умеет кликать semantic/pointer/hit-test targets и сам видимый текст `Отзывы N`, включая delegated React click; успешность всё равно подтверждается review-context evidence;
- reviews/catalog lazy-load прокручивают реальный внутренний scroll-container пошагово и делают ограниченные recovery sweeps при недоборе относительно известного count;
- `Активные N>0` + фильтрованное `Ничего не найдено` + локальное `Показать все` рассматривается как неполный catalog view и раскрывается, а не как empty seller;
- catalog reconciliation отдельно считает visible containers, stable identities, unresolved cards и nested/duplicate containers;
- вход в каталог выполняется через реальную публичную вкладку `Объявления N / Активные N`, без синтеза категорийного URL;
- visible primary cards с native `data-item-id` не теряются при изменении формата item URL; скрытые DOM-карточки не считаются наблюдаемыми;
- `Активные 0` + локальный explicit empty state корректно дают подтверждённый пустой каталог;
- stable `sellerId` может безопасно разрешиться позднее после публичной навигации и повысить identity до HIGH до authoritative history;
- reviews tab resolver поддерживает дополнительные кликабельные DOM-варианты и обязан подтвердить review context;
- rating отзывов извлекается по локальному визуальному состоянию ordinal star nodes, а не по самим числам `1..5`;
- отдельно контролируется полнота rated subsection: недобор относительно `Отзывы N` запрещает COMPLETE даже при достигнутом конце страницы;
- transient failure одной detailed item page имеет bounded retry и не отменяет обработку остальных выбранных объявлений;
- gallery total может подтверждаться локальным counter/ordinal structure/полностью открытым thumbnail set, но не числом скачанных файлов;
- массовый запуск создаёт чистый `batch_latest.zip` только с результатами текущего batch.

Сохранённые гарантии v3.2:

- строит review identity только из стабильных публичных признаков; повторные DOM-проходы не создают новые отзывы;
- различает rated/unrated reviews и хранит отсутствие оценки как `NOT_APPLICABLE`;
- подтверждает фактический reviews-context после перехода по вкладке;
- извлекает seller name/counts только из локального seller header/tab context, без глобального `h1` и склейки соседних чисел;
- обрабатывает catalog expansion controls (`Показать все/ещё`) до применения `STABLE_NO_GROWTH`;
- при смене extraction semantics создаёт новый baseline без кросс-версионных `NEW/REMOVED/PRICE_CHANGED`, затем атомарно переводит reference на текущую версию.

Из-за изменения semantics версия `EXTRACTION_SEMANTIC_VERSION = 3.5.0`: если пользователь вручную переносит старую БД, старые authoritative snapshots сохраняются, но не сравниваются как совместимая reference-history с новой extraction semantics; создаётся новый baseline.

## Структурный источник — 3.7.0

Где страница публикует собственное сериализованное состояние, Collector читает его вместо
угадывания по разметке. Разбирается `application/ld+json` — опубликованный словарь schema.org:
имя продавца, `aggregateRating`, заголовок/описание/изображения/цена объявления, а также оценка,
автор, дата и текст отзыва.

Как это встроено в модель достоверности:

- структурное значение заполняет **только** то, что DOM не смог наблюдать, и никогда не
  перезаписывает уже наблюдённое; расхождение попадает в `quality.json` и `run.log`;
- структурные значения имеют `confidence=LOW`, поэтому они дают вам читаемое значение, но не
  дают контуру PROFILE права стать authoritative reference — непроверенный источник не может
  породить ложный `RATING_CHANGED`;
- полноту структурное состояние не доказывает никогда: страница может публиковать рекламное
  подмножество отзывов, поэтому `expected_count` и `COMPLETE` не затрагиваются;
- отсутствие ключа в документе не превращается в `ABSENT_CONFIRMED`;
- неоднозначность даёт UNKNOWN: два product-узла на странице, диапазон `AggregateOffer` или
  rating на шкале 1..10 не принимаются.

Специфичные для сайта блобы (`window.__initialData__` и подобные) **не угадываются**. В
диагностику контура PROFILE записывается только их структурный отпечаток — пути ключей, типы и
длины, без значений. После живого прогона `quality.json` покажет, где именно Avito хранит
данные, и это станет основанием для настоящего маппинга:

```json
"structured_state": {
  "json_ld_nodes": 5,
  "json_ld_types": {"Organization": 1, "Product": 1, "Review": 1},
  "state_globals": ["__initialData__"]
}
```

## Где лежат логи

```text
install.log
output/
├── gui.log
└── runs/
    └── <RUN_ID>/
        └── run.log
```

## Результаты

По каждому run создаются SQLite observations/snapshots/history и research pack:

```text
output/runs/<RUN_ID>/
├── manifest.json
├── quality.json
├── seller.json
├── catalog.json
├── reviews.json
├── changes.json
├── summary.json
├── report.xlsx
├── competitor_research_pack.zip
├── detailed_items/
├── seller/
├── reviews/
└── catalog/
```

`PACK_VALID` означает структурно корректный export. `RESEARCH_READY` отдельно показывает, подтверждена ли полнота обязательных запрошенных contours.

После массового запуска дополнительно создаются:

```text
output/
├── batch_summary.json
├── batch_summary_<timestamp>.json
├── batch_<timestamp>.zip
└── batch_latest.zip
```

Для проверки массового прогона достаточно передать `output\batch_latest.zip`: он содержит только summary/manifest текущего batch и research pack каждого продавца, без старых run, БД, browser profile и WAL.

## Диагностика

В GUI: **Настройки / Диагностика → Скопировать диагностику**.

Также доступны:

- `verify_install.bat` — версия и фактический runtime path;
- `run_collector.bat db-check` — integrity/schema check;
- `run_collector.bat pack-check <zip>` — проверка research pack.

## CLI

```bat
run_collector.bat collect "https://www.avito.ru/brands/..." --details N --n 10
run_collector.bat collect "URL" --details all
run_collector.bat collect "URL" --details 0
run_collector.bat batch sellers.txt --details N --n 10
run_collector.bat resume RUN_ID
run_collector.bat db-check
run_collector.bat version
```

## Тесты

Для разработческой проверки:

```bat
run_tests.bat
```

Набор покрывает нормативные acceptance/regression cases, history safety, migrations, resume/idempotency, export contract, false-empty, review identity, visual comparison, GUI helpers и отдельные access/CAPTCHA regression tests без stdin.

Live validation на реальном Avito зависит от текущей доступности сайта и не подменяется fixture-тестами.
