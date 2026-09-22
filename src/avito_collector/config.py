from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
import tomllib


@dataclass(slots=True)
class CollectorConfig:
    # Crawler safety / completeness heuristics.
    catalog_stable_rounds: int = 3
    reviews_stable_rounds: int = 3
    max_catalog_iterations: int = 100
    max_reviews_iterations: int = 100

    # Requested research depth.
    detail_sample_size: int = 10
    gallery_download_limit: int = 20

    # Visual comparison thresholds (64-bit perceptual distance domain).
    visual_change_distance: int = 8
    visual_duplicate_distance: int = 4

    # Navigation / pacing.
    navigation_timeout: int = 60_000
    navigation_retries: int = 3
    navigation_retry_delay_seconds: float = 2.0
    delay_between_item_pages: float = 1.5
    detail_item_retries: int = 2

    # Resume coherence.
    resume_freshness_minutes: int = 45

    # Browser/runtime.
    headless: bool = False
    debug: bool = False
    output_dir: str = "output"
    database_path: str = "data/avito_intelligence.db"
    browser_channel: str = "chromium"
    user_data_dir: str = "data/browser_profile"
    viewport_width: int = 1440
    viewport_height: int = 1200

    # Browser transport.
    #   "playwright" — Playwright launches its own Chromium (historical default).
    #   "cdp"        — attach over CDP to an ordinary Chrome/Edge started normally.
    # CDP mode exists so the collector observes Avito through a regular browser build with a
    # persistent, user-owned profile instead of an automation-launched one. It performs no
    # fingerprint manipulation and no access bypass; the manual CAPTCHA handoff is unchanged.
    browser_mode: str = "playwright"
    cdp_port: int = 9222
    cdp_user_data_dir: str = "data/chrome_cdp_profile"
    cdp_executable: str = ""
    cdp_autostart: bool = True
    cdp_connect_timeout_seconds: float = 30.0

    # Human access-check handoff. The program never solves CAPTCHA automatically.
    manual_access_timeout_seconds: int = 900
    manual_access_poll_seconds: float = 1.0
    access_clear_confirmations: int = 3

    # Default research preset.
    details_mode: str = "N"
    details_n: int | None = None
    collect_reviews: bool = True
    collect_visuals: bool = True

    def effective_details_n(self) -> int:
        return self.detail_sample_size if self.details_n is None else self.details_n

    def validate(self) -> "CollectorConfig":
        errors: list[str] = []
        integer_ranges = {
            "catalog_stable_rounds": (self.catalog_stable_rounds, 1, 20),
            "reviews_stable_rounds": (self.reviews_stable_rounds, 1, 20),
            "max_catalog_iterations": (self.max_catalog_iterations, 1, 1000),
            "max_reviews_iterations": (self.max_reviews_iterations, 1, 1000),
            "detail_sample_size": (self.detail_sample_size, 0, 10_000),
            "gallery_download_limit": (self.gallery_download_limit, 0, 500),
            "visual_change_distance": (self.visual_change_distance, 0, 64),
            "visual_duplicate_distance": (self.visual_duplicate_distance, 0, 64),
            "navigation_timeout": (self.navigation_timeout, 1_000, 300_000),
            "navigation_retries": (self.navigation_retries, 0, 10),
            "detail_item_retries": (self.detail_item_retries, 0, 5),
            "resume_freshness_minutes": (self.resume_freshness_minutes, 1, 10_080),
            "viewport_width": (self.viewport_width, 640, 7680),
            "viewport_height": (self.viewport_height, 480, 4320),
            "manual_access_timeout_seconds": (self.manual_access_timeout_seconds, 30, 3600),
            "access_clear_confirmations": (self.access_clear_confirmations, 1, 10),
            "cdp_port": (self.cdp_port, 1024, 65535),
        }
        if self.details_n is not None:
            integer_ranges["details_n"] = (self.details_n, 0, 10_000)

        for name, (value, lo, hi) in integer_ranges.items():
            if isinstance(value, bool) or not isinstance(value, int):
                errors.append(f"{name} must be an integer, got {type(value).__name__}")
            elif not lo <= value <= hi:
                errors.append(f"{name} must be {lo}..{hi}, got {value}")

        numeric_ranges = {
            "manual_access_poll_seconds": (self.manual_access_poll_seconds, 0.2, 10.0),
            "navigation_retry_delay_seconds": (self.navigation_retry_delay_seconds, 0.0, 30.0),
            "delay_between_item_pages": (self.delay_between_item_pages, 0.0, 60.0),
            "cdp_connect_timeout_seconds": (self.cdp_connect_timeout_seconds, 1.0, 300.0),
        }
        for name, (value, lo, hi) in numeric_ranges.items():
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                errors.append(f"{name} must be a number")
            elif not lo <= float(value) <= hi:
                errors.append(f"{name} must be {lo}..{hi}")

        for name in ("headless", "debug", "collect_reviews", "collect_visuals", "cdp_autostart"):
            if not isinstance(getattr(self, name), bool):
                errors.append(f"{name} must be true/false")

        if self.details_mode not in {"0", "N", "all"}:
            errors.append("details_mode must be 0, N or all")
        if self.details_mode == "N" and self.effective_details_n() < 1:
            errors.append(
                "details_mode=N requires detail_sample_size/details_n >= 1; use details_mode=0 to disable details"
            )
        if self.browser_channel not in {"chromium", "chrome", "msedge"}:
            errors.append("browser.channel must be one of: chromium, chrome, msedge")
        if self.browser_mode not in {"playwright", "cdp"}:
            errors.append("browser.mode must be one of: playwright, cdp")
        if self.browser_mode == "cdp":
            # The manual access handoff requires a visible window, and in CDP mode the window
            # belongs to the user's own browser, so a headless request cannot be honoured.
            if self.headless:
                errors.append("browser.mode=cdp cannot be combined with headless=true")
            if not str(self.cdp_user_data_dir).strip():
                errors.append("browser.cdp_user_data_dir must not be empty when browser.mode=cdp")
        if not str(self.output_dir).strip():
            errors.append("output_dir must not be empty")
        if not str(self.database_path).strip():
            errors.append("database_path must not be empty")
        if not str(self.user_data_dir).strip():
            errors.append("browser.user_data_dir must not be empty")

        if errors:
            raise ValueError("Configuration validation error: " + "; ".join(errors))
        return self


def load_config(path: str | Path = "config.toml") -> CollectorConfig:
    p = Path(path)
    if not p.exists():
        return CollectorConfig().validate()

    raw = tomllib.loads(p.read_text(encoding="utf-8"))
    collector = raw.get("collector", {})
    browser = raw.get("browser", {})
    research = raw.get("research", {})

    cfg = CollectorConfig(
        **collector,
        browser_channel=browser.get("channel", "chromium"),
        user_data_dir=browser.get("user_data_dir", "data/browser_profile"),
        viewport_width=browser.get("viewport_width", 1440),
        viewport_height=browser.get("viewport_height", 1200),
        manual_access_timeout_seconds=browser.get("manual_access_timeout_seconds", 900),
        manual_access_poll_seconds=browser.get("manual_access_poll_seconds", 1.0),
        access_clear_confirmations=browser.get("access_clear_confirmations", 3),
        browser_mode=browser.get("mode", "playwright"),
        cdp_port=browser.get("cdp_port", 9222),
        cdp_user_data_dir=browser.get("cdp_user_data_dir", "data/chrome_cdp_profile"),
        cdp_executable=browser.get("cdp_executable", ""),
        cdp_autostart=browser.get("cdp_autostart", True),
        cdp_connect_timeout_seconds=browser.get("cdp_connect_timeout_seconds", 30.0),
        details_mode=research.get("details_mode", "N"),
        details_n=research.get("details_n"),
        collect_reviews=research.get("collect_reviews", True),
        collect_visuals=research.get("collect_visuals", True),
    )
    return cfg.validate()
