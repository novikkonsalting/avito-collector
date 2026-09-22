# Configuration reference — v3.5.1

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
