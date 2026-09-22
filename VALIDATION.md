# Validation v3.5.1

Финальная локальная проверка после extraction hardening по второму массовому live-прогону:

- **74/74** deterministic/unit/GUI regression tests passed;
- **22/22** isolated browser/live-derived/mass-run regression cases passed;
- всего **96/96** проверок прошли;
- Playwright/DOM regressions запускаются изолированными pytest-процессами, потому что последовательное завершение нескольких Chromium contexts в одном процессе в этой Linux-среде иногда занимает непропорционально долго; отдельные cases проходят стабильно;
- `compileall`, import, CLI version/help и SQLite `db-check` — passed;
- GUI startup smoke под `xvfb-run` — passed; отдельный synthetic batch-GUI regression подтвердил переход `Waiting → Running → Completed partial`, live contour polling по `run_id` и отсутствие скачка общего progress после завершения seller;
- wheel build через `pip wheel --no-build-isolation` — passed;
- installed-wheel isolation smoke — passed: загружена версия `3.5.1` из отдельного target/site-packages, а не из source tree.

Live Avito повторно из текущей среды не запускался. v3.5.1 сохраняет extraction v3.5 и основана на фактическом пяти-продавцовом `batch_latest.zip` пользователя и regressions, построенных по обнаруженным классам дефектов. Следующий пользовательский batch является live acceptance для v3.5.

## Что покрывает deterministic suite

Из установленной Windows-папки:

```bat
run_tests.bat
```

Базовые нормативные cases ТЗ включают true/false empty, expected-count complete/partial, stable rounds, initial reference, partial-between-complete, UNKNOWN price transition, FREE, review change/ambiguity/parser failure, visual URL-only/actual change, crash/resume, stale resume, migration, partial research pack и full-text contract.

Дополнительно проверяются:

- отсутствие runtime `input()/stdin` в CAPTCHA/access flow;
- manual CAPTCHA wait без EOF и несколько CLEAR-наблюдений перед продолжением;
- config validation;
- GUI command helpers;
- clean-install/package imports;
- semantic-version/history baseline transition;
- canonical review identity/deduplication;
- strict seller/profile quality;
- catalog expansion before stable stop;
- real Reviews-context confirmation;
- late sellerId upgrade;
- clean batch ZIP isolation.

## v3.5 live-derived regression boundary

Последний массовый прогон дал четыре основных P0-класса, на которых построен v3.5:

1. **Filtered/zero-card catalog recovery.** `expected>0` вместе с `Ничего не найдено` и локальным `Показать все` не считается empty; crawler должен раскрыть полный список и продолжить обход.
2. **Internal lazy-scroll recovery.** Catalog и Reviews умеют пошагово прокручивать внутренний scroll-container, а не только окно документа, и делать bounded recovery sweeps при недоборе относительно сильного expected count.
3. **Card reconciliation.** `visible card containers`, resolved unique item IDs, unresolved containers и duplicate/nested containers считаются отдельно. Видимая неразрешённая карточка является parser degradation и не исчезает молча.
4. **Actual review-star state.** Rating извлекается только из локально доказанного SVG/CSS/ARIA состояния пяти звёзд; ordinal labels сами по себе не являются значением рейтинга. Deep `<use>/<path>`/style transitions и uniform positive 5/5 покрыты browser fixtures.

Дополнительно Reviews tab resolver поддерживает semantic ancestor, pointer ancestor, hit-test и plain text leaf с bubbling events для delegated React handlers. Один и тот же визуальный tab нормализуется в один highest-quality candidate; collection начинается только после положительного review-context evidence.

## Browser/live-derived cases

Изолированный набор включает:

- seller/catalog/item/review DOM fixtures;
- compact live-derived storefront;
- large tabbed storefront с `Объявления 149` / `Отзывы 373`;
- marker-less true empty;
- native item ID при URL без исторического suffix;
- review star styles 3/5 и 5/5;
- rated-count mismatch;
- late public sellerId;
- clean batch transport ZIP;
- provable gallery total;
- filtered zero-card `Показать все` recovery;
- internal catalog lazy scroll;
- deep SVG `<use>` rating transitions;
- delegated plain-text Reviews tab;
- catalog reconciliation duplicate containers;
- internal Reviews lazy scroll.

## Clean-install verification

`install_windows.bat`:

1. проверяет Python >=3.11;
2. создаёт новую `.venv`;
3. устанавливает package/dependencies и Playwright Chromium;
4. проверяет `collector_version = 3.5.1`;
5. выводит реальный `module_path`;
6. выполняет SQLite `db-check`;
7. после успешной установки позволяет запускать GUI двойным кликом через `run_collector.bat`.

## Live validation still required

Offline fixtures не заменяют production validation. Для окончательной массовой приёмки остаются требования ТЗ:

- несколько seller с отличающейся структурой/объёмом;
- seller >100 объявлений;
- seller >100 отзывов;
- два последовательных полных run одного seller;
- реальное изменение;
- artificial partial без повреждения reference;
- crash/resume;
- false-empty/true-empty;
- независимый downstream consumer research pack.

Любое изменение production extraction logic после validation seller требует повторного соответствующего live set.

## v3.5.1 batch-GUI regressions

- user-facing batch result explicitly separates `COMPLETED + research_ready=true` from `COMPLETED + research_ready=false`;
- overall batch progress includes current-run progress and never jumps ahead after a seller has finished;
- `Collector.batch()` emits `run_started` with `run_id`, index, total and seller so GUI polling is tied to the correct SQLite run;
- GUI smoke covers batch preparation, seller start, `run_started`, live contour polling, partial completion and transition to the next seller.

Extraction semantics remain `3.5.0`; v3.5.1 is a GUI/orchestration telemetry release.
