# Architecture — v3.6.0

## Runtime layers

1. **Windows GUI / CLI** — один пользовательский интерфейс и один CLI, работающие через общее ядро; GUI не содержит собственной extraction/history логики.
2. **BrowserSession** — один persistent browser context на run, bounded navigation retry, manual CAPTCHA wait без stdin, screenshots/downloads. Транспорт выбирается `browser.mode` и является единственной частью системы, которая знает, чей это браузер.
3. **Avito adapters** — `extractors/seller.py`, `catalog.py`, `item.py`, `reviews.py`; все DOM assumptions локализованы здесь.
4. **Observation / quality** — `KNOWN / ABSENT_CONFIRMED / UNKNOWN / NOT_APPLICABLE`, contour states, completeness evidence, false-empty gate.
5. **SQLite persistence** — schema migrations, sellers, runs, snapshots, item/review/detail observations, visuals, checkpoints, references.
6. **History** — deterministic comparison только с последним authoritative reference; event generation + reference advance атомарны.
7. **Visual** — evidence files, perceptual fingerprints, comparable-method metadata, duplicate/change thresholds.
8. **Export** — machine-readable research pack, Excel, checksum/integrity validation.

## Manual access state machine

```text
NAVIGATE
   │
   ├─ normal Avito page ───────────────► EXTRACT
   │
   ├─ temporary network error ─► bounded retry ─► NAVIGATE / FAILED
   │
   └─ CAPTCHA/security check
          │
          ▼
      WAIT_FOR_HUMAN
      browser remains open
      no input()/stdin
          │
          ├─ BLOCKED/UNKNOWN ─► continue waiting
          ├─ CLEAR x N ───────► EXTRACT
          ├─ timeout ─────────► ACCESS_ISSUE / incomplete contour
          └─ browser closed ──► ABORTED run
```

Transient blank/redirect DOM is `UNKNOWN`, not successful CAPTCHA completion. По умолчанию требуется 3 последовательных CLEAR-наблюдения.

## Extraction fallback strength

Внутренний приоритет соответствует ТЗ:

**structured/identified DOM → local fallback selector → stable local link heuristic → page-wide heuristic**.

Слабый fallback может сохранить observation, но не получает automatic authority. В частности:

- generic catalog fallback принимает только Avito links со стабильным numeric item identity;
- reviews query-route используется только если реальная review-ссылка в seller UI не найдена;
- page-wide empty/end text остаётся stop heuristic и не доказывает COMPLETE.

## Safety invariants

- Observation failure ≠ absence.
- `UNKNOWN` никогда автоматически не нормализуется в `0/FALSE/NO/EMPTY/REMOVED`.
- Stop ≠ complete.
- Coverage ≠ authority.
- Только `history_eligible=true` snapshot может стать reference.
- PARTIAL/UNKNOWN/FAILED не создают negative disappearance history.
- `REMOVED/REVIEW_REMOVED` требуют COMPLETE+eligible current contour.
- Первый eligible snapshot создаёт baseline без массовых NEW/REMOVED.
- `KNOWN→UNKNOWN` не является business event.
- Review continuity требует достаточной identity.
- History commit + reference advance атомарны.
- Resume допустим только в coherent observation window.
- Extraction semantic boundary v3.5.0 не сравнивает старые incompatible references с новой parser semantics: первый eligible v3.5 snapshot создаёт baseline-only event и атомарно становится новым reference.

## v3.5 live storefront extraction boundary

For compact embedded storefronts and large tabbed storefronts, extraction uses bounded semantic regions and explicit UI-state transitions rather than global page regexes. v3.5 keeps seller-ID/history safety and adds deep star-state inspection, delegated review-tab interaction, incremental internal-scroll recovery, filtered-empty catalog expansion and card reconciliation diagnostics. Review identities are canonical across repeated DOM scans, actual Reviews navigation is confirmed before crawling, and catalog expansion controls are exhausted before `STABLE_NO_GROWTH` can stop a crawl. Numeric URLs are not identities by themselves: catalog fallback accepts only marketplace listing URL shapes with the canonical `_itemId` suffix and rejects support/help/profile routes. Weak fallbacks can preserve observations but cannot authorize negative history.

When extraction semantics change, old authoritative snapshots remain stored. The first current-semantic history-eligible snapshot is committed as a baseline-only transition (`INCOMPATIBLE_REFERENCE_SEMANTICS_NEW_BASELINE`) and atomically becomes the new reference, so no cross-version `NEW/REMOVED/PRICE_CHANGED` events are invented.

## Batch GUI telemetry — v3.5.1

`Collector.batch()` emits a `run_started` lifecycle event with the authoritative `run_id` immediately after run creation. The GUI then polls that run's SQLite checkpoints/snapshots with the same progress renderer used by single collection. Batch UI state is therefore keyed by seller/run rather than inferred from unstructured log lines. Seller rows use `Waiting / Running / Research ready / Completed partial / Error`; technical `COMPLETED` never renders as research-ready unless `research_ready=true`. This telemetry does not alter extraction or history semantics.


## Browser transport — v3.6.0

`BrowserSession` поддерживает два взаимозаменяемых транспорта. Граница проведена так, что
всё выше слоя 2 их не различает: экстракторы, orchestrator, quality, history и export работают
только с `session.page` и не знают, как эта страница была получена.

```text
browser.mode = "playwright"        browser.mode = "cdp"
        │                                  │
launch_persistent_context          connect_over_cdp(127.0.0.1:port)
Playwright-owned Chromium          ordinary Chrome/Edge release build
automation launch config           ordinary launch config
Playwright owns the process        the user owns the process
        │                                  │
        └──────────► session.page ◄────────┘
```

Ownership rules for the CDP transport:

- Контекст, к которому произошло подключение, **никогда** не закрывается: он содержит вкладки
  пользователя.
- Вкладка занимается только пустая (`about:blank`/новая вкладка); занятая вкладка не перехватывается.
- Своя вкладка закрывается на выходе, но лишь при наличии другой открытой: браузер, у которого
  закрыли последнюю вкладку, завершается, а это уничтожило бы залогиненный профиль, ради
  которого режим и существует.
- Процесс браузера не завершается Collector'ом. `browser.close()` для CDP-подключения — это
  отсоединение, а не остановка процесса.

Безопасность и границы режима:

- Командная строка автозапуска содержит только debug-порт, привязанный к `127.0.0.1`, явный
  `--user-data-dir`, подавление first-run диалогов и размер окна. Ни одного флага, меняющего
  fingerprint или отключающего защитные механизмы браузера.
- Явный `--user-data-dir` — функциональное требование: современные релизы Chrome игнорируют
  `--remote-debugging-port` на профиле по умолчанию.
- Открытый debug-порт означает, что любой локальный процесс может управлять этим профилем;
  поэтому режим использует выделенный профиль, а не основной профиль пользователя.
- `EXTRACTION_SEMANTIC_VERSION` остаётся `3.5.0`. Транспорт меняет способ доступа к странице, а
  не способ её чтения, поэтому совместимая authoritative history не сбрасывается.
