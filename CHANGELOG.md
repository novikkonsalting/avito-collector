# Changelog

## 3.7.0 — 2026-09-22

Structured page-state source.

- Added `state.py`: where a page publishes serialized state, it is read as a source instead of
  being inferred from the DOM. This is the layer v3.4/v3.5 spent their hardening budget
  substituting for, by reading painted SVG stars and delegated React clicks.
- `application/ld+json` is mapped against the published schema.org vocabulary, so the mappings
  are verifiable without access to any particular live page: seller name, `aggregateRating`,
  item title/description/images/price, and review rating, author, date and body.
- Review records are keyed with the collector's own `review_identity` rules, so a structured
  review and a crawled review either agree on identity or do not join at all.
- Ambiguity yields UNKNOWN rather than a plausible guess: two seller nodes or two product nodes
  on one page claim nothing, an `AggregateOffer` or several offers are not a price for this
  item, a non-RUB or fractional price is rejected, and a rating on a scale other than 1..5 is
  refused rather than rescaled — 8/10 is not 4/5 worth of evidence.
- Structured values carry LOW confidence and fill only what the DOM left UNKNOWN. They never
  overwrite an observation, and a disagreement is recorded in the contour diagnostics and the
  run log rather than silently resolved.
- Consequently a structured value can hand the user a readable rating while never granting the
  PROFILE contour history authority: LOW confidence on a critical field keeps the contour
  PARTIAL through the existing `_profile_quality` rules. A wrong rating can therefore never be
  promoted to a reference and emit a false `RATING_CHANGED`.
- Structured state never proves completeness. A page may publish a promotional subset of
  reviews or items for search engines, so `expected_count`, `COMPLETE` and history eligibility
  are untouched by this module. Listed images are gallery identity, never a photo total.
- Nothing here produces `ABSENT_CONFIRMED`: a key missing from a document is not evidence that
  a value is absent.
- Site-specific state blobs (`window.__initialData__` and friends) are **not** guessed at.
  Their shape is recorded as a bounded structural fingerprint — key paths, types and lengths,
  never values — in the PROFILE contour diagnostics, so a real run produces the evidence needed
  to write real mappings. Fingerprints are diagnostics, never observations.
- Capture is bounded (script count, per-script and total size, node count, fingerprint breadth
  and depth) and can never fail a contour: an unreadable page yields empty state and a note.
- `EXTRACTION_SEMANTIC_VERSION` remains `3.5.0`. Snapshots that can become references are
  unaffected, because a contour the DOM fully observed has no gaps to fill and a contour with
  gaps is not history-eligible either way.

## 3.6.0 — 2026-09-22

Browser transport option and a Pillow compatibility fix.

- Added `browser.mode`: `playwright` (unchanged default) or `cdp`. In CDP mode the collector
  attaches over a loopback debug port to an ordinary Chrome/Edge release build running an
  ordinary persistent profile, instead of a Playwright-launched automation browser. Measured on
  one and the same Chromium binary: `navigator.webdriver` is `true` under the existing
  `launch_persistent_context` path and `false` when attached over CDP.
- CDP mode starts a browser itself when none is listening (`browser.cdp_autostart`), using an
  explicit `--user-data-dir` — a functional requirement, since current Chrome releases ignore
  `--remote-debugging-port` on the default profile. The launch command line contains no flag
  that alters the browser fingerprint or disables a browser security control, and a regression
  test enforces that.
- CDP ownership rules: the attached context is never closed, a busy tab is never hijacked, the
  collector's own tab is closed only while another tab stays open, and the browser process is
  left running so a batch reuses the signed-in profile. Closing the last remaining tab was
  observed to terminate a real browser and is now prevented.
- `browser.mode=cdp` combined with `headless=true` is rejected by configuration validation: the
  manual access handoff requires a visible window that this mode cannot fabricate.
- CAPTCHA handling is unchanged in both transports. There is still no solver, no bypass, no
  stealth or fingerprint manipulation, and no proxy rotation.
- Fixed a latent crash in visual fingerprinting: `visual.py` called `Image.get_flattened_data()`,
  which exists only from Pillow 12, while `pyproject.toml` allows `Pillow>=10,<13`. On Pillow
  10/11 every visual hash raised `AttributeError` and the VISUAL contour failed. Pixel access
  now works across the whole supported range, and `getdata()` — deprecated in Pillow 12 and
  removed in Pillow 14 — is no longer the only path. The hash values are unchanged, so
  `HASH_METHOD` stays `visualhash-64-v2` and stored visual references stay comparable.
- Registered `BROWSER` as a log category so transport events are not emitted outside the
  category registry.
- `EXTRACTION_SEMANTIC_VERSION` remains `3.5.0`: nothing about how a page is read changed, so
  compatible authoritative history is not reset.

## 3.5.1 — 2026-09-08

- Rebuilt batch GUI status handling around authoritative `run_id` and SQLite checkpoints/snapshots.
- Added a per-seller batch table with Waiting / Running / Research ready / Completed partial / Error states.
- Current seller now shows live PROFILE/CATALOG/DETAILS/REVIEWS/VISUAL/EXPORT states exactly like single mode.
- Overall progress now combines completed sellers with the current seller's contour progress instead of jumping only seller-by-seller.
- Technical `COMPLETED` no longer renders as “ready” unless `research_ready=true`.
- Batch result screen remains visible after completion so the user can inspect all seller statuses.
- Added `run_started` batch lifecycle telemetry; callback failures remain non-authoritative and cannot affect collection.
- `EXTRACTION_SEMANTIC_VERSION` remains `3.5.0`; no history baseline reset is required.


## 3.5.0 — 2026-09-08

Extraction hardening after the second five-seller mass live validation.

- Review rating extraction now inspects bounded deep SVG/CSS/ARIA state (including `<use href=...>`, descendant classes/styles, pseudo-element paint and explicit active/inactive markers) instead of comparing only wrapper styles. Unknown ratings export bounded diagnostic star fingerprints for the next live repair cycle without full HTML.
- Reviews tab navigation now resolves semantic ancestors, pointer ancestors, hit-test targets and the exact visible `Отзывы N` text leaf. If an ordinary click returns without switching context, one bounded bubbling pointer/mouse fallback is attempted; collection still starts only after positive review-context evidence.
- Review-tab candidate resolution now collapses nested duplicates to one highest-quality interaction target per rendered label; the same visible tab is no longer attempted repeatedly as button + pointer ancestor + text leaf + hit-test target.
- Review scrolling advances internal panels/window incrementally and performs bounded recovery sweeps while observed rated rows remain below a strong seller badge. Local page-boundary evidence can no longer claim `END_OF_LIST_CONFIRMED` at e.g. 133/150 rated rows.
- Catalog expansion now supports filtered zero-card states such as `Активные 223` + `Ничего не найдено` + catalog-local `Показать все`; a positive expected count prevents that filtered view from being mistaken for an empty seller.
- Catalog scrolling detects internal scroll containers, advances incrementally and performs bounded recovery sweeps below a known expected count.
- Added catalog card reconciliation diagnostics: visible containers, unique resolved identities, unresolved cards and duplicate/nested containers are separated. Unresolved visible cards count as parser degradation; bounded examples are exported in quality diagnostics.
- IDENTIFIED_LOCAL fallback can recover a native public `data-item-id` even when the item href no longer carries the historical `_<item_id>` suffix.
- Added regressions for zero-card filtered expansion, internal catalog lazy scroll, native-id/no-suffix fallback, deep SVG star transitions, plain-text delegated review tabs, duplicate card containers and internal review lazy scroll.
- Extraction semantic version advanced to `3.5.0`; older authoritative snapshots remain preserved but are not compared across this boundary.

## 3.4.0 — 2026-09-08

Mass-run hardening after a five-seller live batch validation.

- Catalog entry now prefers the seller's real public `Объявления N` / `Активные N` control and its actual href/click state; the collector no longer invents a category route to reach the full catalog.
- Primary catalog cards with a native public `data-item-id` are accepted even when Avito changes the historical `_<item_id>` URL suffix. Bare-link fallback remains strict.
- Hidden catalog cards are excluded from collection/count evidence; only visible primary cards participate in the current observation.
- True-empty protection now recognizes the strong combination `KNOWN active_count=0` + visible local `У продавца нет активных объявлений`, producing `CATALOG=COMPLETE`, `expected=0`, `coverage=100%` instead of false-empty UNKNOWN.
- Seller identity can be upgraded before PROFILE history and again after catalog navigation when a public stable `sellerId` becomes visible. The run/seller key is safely adopted before authoritative catalog history.
- Review navigation uses a broader local clickable-ancestor/element-at-point resolver for tab variants such as `Отзывы 150`; synthetic query navigation remains non-authoritative unless review context is independently confirmed.
- Review star extraction now compares the local visual style of ordinal `1 из 5 ... 5 из 5` nodes, resolving style transitions such as 3/5 and a uniform active row as 5/5 instead of treating ordinals as contradictory ratings.
- Review completeness separately validates the rated subsection: `rated_expected_count` from the seller badge is compared with observed rated rows even when an unrated section makes total expected count UNKNOWN. A mismatch forces `PARTIAL/history_eligible=false`.
- Detailed-item collection has bounded per-item retry for transient blank/connection/access-observation failures and continues to later selected items instead of aborting the entire DETAILS contour on one item.
- Gallery total can additionally be proven from an explicit local counter, contiguous gallery ordinals, or a fully visible/unclipped local thumbnail set with no remaining gallery navigation. Download count is still never used as total evidence.
- Information tabs accept additional public clickable control variants (`role=button`, `tabindex`, `onclick`).
- Batch mode now writes one clean `batch_<timestamp>.zip` and `batch_latest.zip` containing exactly the current batch manifest/summary and each seller's research pack; unrelated old runs, DB, browser profile and WAL files are excluded.
- Added mass-run regressions for marker-less true empty, native-id cards without URL suffix, star-style rating 3/5 and 5/5, rated-count mismatch, late sellerId upgrade, clean batch bundle, and complete thumbnail-gallery count.
- Extraction semantic version advanced to `3.4.0`; older authoritative snapshots remain preserved but are not compared across this semantic boundary.
- Windows clean installer now fails early with a clear message on Python <3.11, and `run_tests.bat` explicitly runs every v3.4 mass-run regression in addition to the earlier 70 deterministic tests.

## 3.2.0 — 2026-09-07

Extraction & Quality Hardening after two live seller runs.

- Review identity became canonical and independent of DOM iteration/order; mutable review text and seller reply do not participate in identity.
- Repeated review observations are merged in-run instead of producing hundreds of AMBIGUOUS duplicates; UI affordances such as `Показать целиком` are removed from canonical review text.
- Semantic review-card extraction uses bounded local cards around buyer/date evidence, supports rated and explicit unrated sections, and preserves unrated rating as `NOT_APPLICABLE`.
- Seller profile extraction is bounded to seller header/tab regions. Generic page `h1` is no longer accepted as seller identity; critical counters are line/local-control bounded.
- PROFILE quality is stricter: unresolved normative fields or LOW-confidence critical metrics keep the contour PARTIAL and history-ineligible.
- Catalog crawler became an expansion state machine: catalog-local `Показать все/ещё` controls are processed before stable-no-growth can stop the crawl. Expected counts require exact equality; over-collection is contradiction.
- Catalog fallback distinguishes IDENTIFIED_LOCAL containers from WEAK bare-link fallback; weak fallback cannot authorize history.
- Visual quality warnings are bounded (`count + examples`) rather than logging hundreds of entity IDs.
- Semantic review cards can be tied back to DOM elements for per-review screenshots without multiplying visual obligations.
- Bounded, fully rendered semantic review cards can confirm seller-reply absence; truncated cards retain UNKNOWN.
- Extraction semantic version advanced to `3.2.0`; incompatible references receive a baseline-only semantic transition.
- Windows `run_tests.bat` isolates Playwright DOM fixtures into separate pytest processes.

## 3.1.0 — 2026-09-07

Live-validation fixes based on a real seller storefront run:

- reviews are now collected from the embedded seller-page **Отзывы** section when Avito renders them there;
- added local semantic review-card fallback for obfuscated/changed DOM, including seller replies;
- explicit **Отзывы без оценки** rows are preserved with `rating=NOT_APPLICABLE`;
- seller badge count is not misused as total expected review count when an unrated section is present;
- support/help numeric links can no longer enter the catalog as fake item IDs;
- active item count understands the `Активные 5 / Завершённые 0` storefront tabs;
- seller rating, member-since and verification received conservative visible-text fallbacks;
- item characteristics merge all identified parameter blocks instead of silently keeping only the first;
- gallery extraction can recover the local thumbnail image cluster while keeping `photo_count_total=UNKNOWN` unless total count is actually proved;
- commercial terms can preserve exact delivery/warranty/payment lines from the public description when dedicated blocks are absent;
- result/Excel summaries distinguish total review records from rated and unrated reviews;
- extraction semantic version raised to `3.1.0`, so incompatible v3.0 references are not compared as authoritative history.

## 3.0.0 — 2026-09-07

Полная чистая поставка после обнаружения того, что предыдущая Windows-установка продолжала запускать старый runtime с `input()/Enter` при CAPTCHA.

- clean installer: `.venv` всегда пересоздаётся, пакет ставится non-editable, затем проверяются version/build/module path;
- добавлен `verify_install.bat`;
- runtime полностью исключает `input()/stdin` из manual access flow;
- CAPTCHA ждёт ручного прохождения в открытом браузере и требует несколько последовательных CLEAR-наблюдений;
- bounded navigation retry для временных сетевых reset/timeout;
- явный `BrowserClosed` → run abort semantics;
- catalog extraction переработан: data-marker layer + stable item-link fallback, более жёсткий false-empty gate;
- seller identity/count extraction усилен;
- reviews route определяется по интерфейсу профиля перед fallback;
- detailed item extraction раскрывает публичные description/characteristics и строже изолирует gallery;
- extraction semantic version поднята до `3.0.0` для защиты history от несовместимого сравнения;
- GUI обновлён под новые access-status messages и диагностику build ID / module path.
