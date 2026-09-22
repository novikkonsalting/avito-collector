# Configuration reference — v3.7.0

Все значения хранятся в `config.toml`. Неверная конфигурация завершается validation error **до начала сбора**.

| Parameter | Type | Default | Allowed / meaning |
|---|---|---:|---|
| `catalog_stable_rounds` | int | 3 | 1..20; stop heuristic, не доказательство COMPLETE |
| `reviews_stable_rounds` | int | 3 | 1..20; stop heuristic, не доказательство COMPLETE |
| `max_catalog_iterations` | int | 100 | 1..1000 |
| `max_reviews_iterations` | int | 100 | 1..1000 |
| `detail_sample_size` | int | 10 | 0..10000; default N sample size |
| `gallery_download_limit` | int | 20 | 0..500; не меняет `photo_count_total` |
| `visual_change_distance` | int | 8 | 0..64 |
| `visual_duplicate_distance` | int | 4 | 0..64 |
| `navigation_timeout` | int ms | 60000 | 1000..300000 |
| `navigation_retries` | int | 3 | 0..10; bounded retry только для временных network errors |
| `navigation_retry_delay_seconds` | float sec | 2.0 | 0..30 |
| `delay_between_item_pages` | float sec | 1.5 | 0..60 |
| `resume_freshness_minutes` | int | 45 | 1..10080; coherent resume window |
| `headless` | bool | false | CAPTCHA вручную возможна только при `false` |
| `debug` | bool | false | сохраняет ограниченные DOM diagnostic artifacts по правилам ТЗ |
| `output_dir` | string | `output` | non-empty local path |
| `database_path` | string | `data/avito_intelligence.db` | non-empty local path |
| `browser.mode` | string | `playwright` | `playwright`, `cdp`; транспорт наблюдения (см. ниже) |
| `browser.cdp_port` | int | 9222 | 1024..65535; локальный debug-порт, только `127.0.0.1` |
| `browser.cdp_user_data_dir` | string | `data/chrome_cdp_profile` | выделенный профиль; обязателен для `mode=cdp` |
| `browser.cdp_executable` | string | `""` | пусто = автопоиск установленного Chrome/Edge |
| `browser.cdp_autostart` | bool | true | запускать браузер, если на порту никто не слушает |
| `browser.cdp_connect_timeout_seconds` | float sec | 30.0 | 1..300; ожидание появления debug-порта |
| `browser.channel` | string | `chromium` | `chromium`, `chrome`, `msedge` |
| `browser.user_data_dir` | string | `data/browser_profile` | persistent local profile; никогда не входит в research pack |
| `browser.viewport_width` | int | 1440 | 640..7680 |
| `browser.viewport_height` | int | 1200 | 480..4320 |
| `browser.manual_access_timeout_seconds` | int sec | 900 | 30..3600; максимум ожидания ручной проверки Avito |
| `browser.manual_access_poll_seconds` | float sec | 1.0 | 0.2..10 |
| `browser.access_clear_confirmations` | int | 3 | 1..10; число последовательных CLEAR-наблюдений после CAPTCHA |
| `research.details_mode` | string | `N` | `0`, `N`, `all` |
| `research.details_n` | int/null | null | optional override; иначе `detail_sample_size` |
| `research.collect_reviews` | bool | true | true/false |
| `research.collect_visuals` | bool | true | true/false |

Если `details_mode=N`, effective sample size должен быть минимум 1. Для отключения detailed pages используется `details_mode=0`.

`navigation_retries` не является механизмом обхода ограничений сайта: он работает только для временных ошибок обычной навигации (`ERR_CONNECTION_RESET`, timeout и сходные ошибки) и имеет жёсткий верхний лимит.

Coverage может использоваться как исследовательская метрика/предупреждение, но никакой threshold не даёт snapshot authority автоматически.

### `detail_item_retries`

Тип: integer. По умолчанию `2`, диапазон `0..5`. Число повторных попыток одной detailed item page при временном `NavigationFailed` или непродолжительном неопределённом access-state. После исчерпания попыток item фиксируется как failed, а Collector продолжает остальные выбранные объявления.


### `browser.mode`

Транспорт, через который Collector наблюдает страницы. На извлечение, quality и history не влияет
ни один из режимов: меняется только то, **каким браузером** открывается страница.

- `playwright` — Playwright сам запускает и владеет своей сборкой Chromium. Исторический режим
  по умолчанию, работает без предустановленного Chrome.
- `cdp` — Collector подключается к обычному Chrome/Edge через локальный debug-порт. Браузер —
  обычная релизная сборка с обычным постоянным профилем, то есть он не запущен в
  automation-конфигурации. Измерено на одном и том же бинарнике Chromium: в режиме
  `playwright` страница видит `navigator.webdriver === true`, в режиме `cdp` — `false`.

Это не механизм обхода ограничений и не маскировка: командная строка не содержит флагов,
меняющих fingerprint или отключающих защитные механизмы браузера (это зафиксировано тестом
`test_launch_args_do_not_manipulate_fingerprint_or_disable_security`). Ручное прохождение CAPTCHA
остаётся обязательным и работает одинаково в обоих режимах.

Практические следствия `mode=cdp`:

- `browser.cdp_user_data_dir` должен быть **отдельным** каталогом. Современные релизы Chrome не
  открывают remote-debugging порт на профиле по умолчанию, поэтому использовать свой повседневный
  профиль Chrome не получится. Войдите в Avito один раз в открывшемся окне — сессия сохранится
  в этом каталоге.
- Пока порт открыт, любой локальный процесс может управлять этим профилем браузера и читать его
  куки. Именно поэтому используется выделенный профиль, а не основной.
- `headless = true` несовместим с `mode = cdp` и отклоняется валидацией: ручная проверка доступа
  требует видимого окна.
- `browser.viewport_width/height` в режиме `cdp` задают размер окна при автозапуске и являются
  подсказкой, а не гарантией: контекст уже существует, и Collector намеренно не включает
  эмуляцию viewport.
- Браузер **не закрывается** после прогона: он принадлежит пользователю, хранит залогиненную
  сессию и переиспользуется следующим продавцом в массовом режиме. Своя вкладка закрывается, но
  только если открыта ещё хотя бы одна — иначе закрытие последней вкладки завершило бы браузер.
