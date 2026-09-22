from __future__ import annotations

import logging
import time
from pathlib import Path
from urllib.parse import urlsplit

from playwright.sync_api import TimeoutError as PlaywrightTimeoutError, Error as PlaywrightError, sync_playwright


class AccessBlocked(RuntimeError):
    """The current Avito page cannot be observed without manual user action/access."""


class BrowserClosed(RuntimeError):
    """The user or browser closed the interactive browser/context."""


class NavigationFailed(RuntimeError):
    """Navigation failed after the configured bounded retry policy."""


ACCESS_PATTERNS = (
    "докажите, что вы не робот",
    "подтвердите, что вы человек",
    "пройдите проверку",
    "проверка безопасности",
    "captcha",
    "доступ ограничен",
    "слишком много запросов",
    "мы заметили подозрительную активность",
)

ACCESS_URL_PATTERNS = (
    "/captcha",
    "/blocked",
    "/challenge",
)

NETWORK_RETRY_MARKERS = (
    "ERR_CONNECTION_RESET",
    "ERR_CONNECTION_CLOSED",
    "ERR_NETWORK_CHANGED",
    "ERR_TIMED_OUT",
    "ERR_CONNECTION_TIMED_OUT",
    "ERR_HTTP2_PROTOCOL_ERROR",
    "Navigation timeout",
    "Timeout",
)


class BrowserSession:
    """Single persistent visible browser used for one logical run.

    Important safety property: CAPTCHA/security checks are handled only by keeping the
    browser open and waiting for the human user. There is no stdin prompt, CAPTCHA solver,
    stealth/fingerprint manipulation, proxy rotation, or automatic bypass.
    """

    def __init__(self, cfg, logger=None):
        self.cfg = cfg
        self.logger = logger
        self.pw = None
        self.context = None
        self.page = None
        self.last_requested_url: str | None = None

    def _log(self, level, category, message, **extra):
        if self.logger:
            self.logger.log(level, message, extra={"category": category, **extra})

    def __enter__(self):
        self.pw = sync_playwright().start()
        profile = Path(self.cfg.user_data_dir)
        profile.mkdir(parents=True, exist_ok=True)

        launch_kwargs = {
            "headless": self.cfg.headless,
            "viewport": {"width": self.cfg.viewport_width, "height": self.cfg.viewport_height},
            "locale": "ru-RU",
        }
        if self.cfg.browser_channel != "chromium":
            launch_kwargs["channel"] = self.cfg.browser_channel

        self.context = self.pw.chromium.launch_persistent_context(str(profile), **launch_kwargs)
        self.page = self.context.pages[0] if self.context.pages else self.context.new_page()
        self.page.set_default_timeout(self.cfg.navigation_timeout)
        return self

    def __exit__(self, *_args):
        # Shutdown only when the run itself is leaving this context. During a manual
        # access check no code path closes the context.
        try:
            if self.context:
                self.context.close()
        finally:
            if self.pw:
                self.pw.stop()

    def _page_alive(self) -> bool:
        try:
            return self.page is not None and not self.page.is_closed()
        except Exception:
            return False

    def _ensure_page_alive(self) -> None:
        if not self._page_alive():
            raise BrowserClosed("The interactive browser page was closed.")

    @staticmethod
    def _is_retryable_navigation_error(exc: BaseException) -> bool:
        message = str(exc)
        return any(marker.lower() in message.lower() for marker in NETWORK_RETRY_MARKERS)

    def goto(self, url: str):
        """Navigate with bounded retries, then enforce the manual access gate."""
        self.last_requested_url = url
        self._ensure_page_alive()
        attempts = self.cfg.navigation_retries + 1

        for attempt in range(1, attempts + 1):
            self._log(
                logging.INFO,
                "NAVIGATION",
                "Navigate",
                url=url,
                operation="goto",
                reason=f"attempt={attempt}/{attempts}",
            )
            try:
                self.page.goto(url, wait_until="domcontentloaded", timeout=self.cfg.navigation_timeout)
                self.page.wait_for_timeout(700)
                self.ensure_access()
                return
            except BrowserClosed:
                raise
            except AccessBlocked:
                # ensure_access() already attempted the complete manual handoff.
                raise
            except (PlaywrightTimeoutError, PlaywrightError) as exc:
                if not self._page_alive():
                    raise BrowserClosed("The interactive browser was closed during navigation.") from exc
                if attempt >= attempts or not self._is_retryable_navigation_error(exc):
                    self._log(
                        logging.ERROR,
                        "NAVIGATION",
                        "Navigation failed",
                        url=url,
                        operation="goto",
                        reason=repr(exc),
                    )
                    raise NavigationFailed(f"Navigation failed for {url}: {exc}") from exc

                self._log(
                    logging.WARNING,
                    "NAVIGATION",
                    "Temporary navigation error; retrying",
                    url=url,
                    operation="goto",
                    reason=repr(exc),
                )
                self.page.wait_for_timeout(int(self.cfg.navigation_retry_delay_seconds * 1000))

        raise NavigationFailed(f"Navigation failed for {url}")

    def _access_state(self) -> tuple[str, str]:
        """Return (state, evidence): BLOCKED / CLEAR / UNKNOWN.

        UNKNOWN is intentionally not treated as CLEAR. This avoids a transient blank body
        during a CAPTCHA redirect being mistaken for successful manual completion.
        """
        self._ensure_page_alive()
        url = (self.page.url or "").lower()
        if any(marker in url for marker in ACCESS_URL_PATTERNS):
            return "BLOCKED", f"url:{url}"

        try:
            body = (self.page.locator("body").inner_text(timeout=5000) or "").strip()
        except PlaywrightError as exc:
            if not self._page_alive():
                raise BrowserClosed("The interactive browser was closed while checking access.") from exc
            self._log(
                logging.WARNING,
                "ACCESS_CHECK",
                "Unable to read page while checking access",
                url=getattr(self.page, "url", None),
                reason=repr(exc),
            )
            return "UNKNOWN", repr(exc)

        lowered = body.lower()
        for pattern in ACCESS_PATTERNS:
            if pattern in lowered:
                return "BLOCKED", f"text:{pattern}"

        # A real Avito page after a challenge should have a usable DOM/body. A very short
        # or empty body can be a transition frame; keep waiting instead of claiming CLEAR.
        host = urlsplit(self.page.url or "").netloc.lower()
        if "avito.ru" not in host or len(body) < 80:
            return "UNKNOWN", f"host={host};body_len={len(body)}"
        return "CLEAR", "avito_body_observable"

    def ensure_access(self) -> None:
        state, evidence = self._access_state()
        if state == "CLEAR":
            return
        if state == "UNKNOWN":
            # Outside a known manual challenge we cannot assert access. Treat it as a
            # conservative access issue rather than a successful observation.
            self._log(
                logging.WARNING,
                "ACCESS_CHECK",
                "Avito access state could not be confirmed",
                url=self.page.url,
                reason=evidence,
            )
            raise AccessBlocked("Avito access state could not be confirmed.")

        self._log(
            logging.WARNING,
            "ACCESS_CHECK",
            "Avito access check detected",
            url=self.page.url,
            reason=evidence,
        )
        if self.cfg.headless:
            raise AccessBlocked("Manual Avito access check cannot be completed in headless mode.")
        self._wait_for_manual_access()

    # Backward-compatible name used by crawlers/tests.
    def assert_access(self):
        return self.ensure_access()

    def _wait_for_manual_access(self) -> None:
        timeout_seconds = int(self.cfg.manual_access_timeout_seconds)
        poll_seconds = float(self.cfg.manual_access_poll_seconds)
        required_clear = int(self.cfg.access_clear_confirmations)
        started = time.monotonic()
        deadline = started + timeout_seconds
        initial_url = self.page.url
        clear_streak = 0

        self._log(
            logging.WARNING,
            "ACCESS_CHECK",
            "Manual Avito access check required; browser will stay open until the user completes it",
            url=initial_url,
            operation="MANUAL_WAIT",
            reason=f"timeout_seconds={timeout_seconds};clear_confirmations={required_clear}",
        )

        while time.monotonic() < deadline:
            self._ensure_page_alive()
            try:
                self.page.wait_for_timeout(max(200, int(poll_seconds * 1000)))
            except PlaywrightError as exc:
                if not self._page_alive():
                    raise BrowserClosed("Browser was closed during the manual Avito access check.") from exc
                raise

            state, evidence = self._access_state()
            if state == "CLEAR":
                clear_streak += 1
                if clear_streak < required_clear:
                    continue

                # CAPTCHA providers can occasionally finish on a generic Avito page.
                # Do not start extraction from a different page than the one requested.
                if self.last_requested_url:
                    try:
                        requested = urlsplit(self.last_requested_url)
                        current = urlsplit(self.page.url or "")
                        same_target = (
                            requested.netloc.lower() == current.netloc.lower()
                            and requested.path.rstrip("/") == current.path.rstrip("/")
                        )
                    except Exception:
                        same_target = False
                    if not same_target:
                        self._log(
                            logging.INFO,
                            "ACCESS_CHECK",
                            "Manual check cleared on a different Avito page; returning to requested URL",
                            url=self.page.url,
                            operation="MANUAL_WAIT",
                            reason=f"requested={self.last_requested_url}",
                        )
                        try:
                            self.page.goto(
                                self.last_requested_url,
                                wait_until="domcontentloaded",
                                timeout=self.cfg.navigation_timeout,
                            )
                            self.page.wait_for_timeout(700)
                        except PlaywrightError as exc:
                            if not self._page_alive():
                                raise BrowserClosed(
                                    "Browser was closed while returning from the manual access check."
                                ) from exc
                            self._log(
                                logging.WARNING,
                                "ACCESS_CHECK",
                                "Could not return to requested URL after manual check yet",
                                url=self.last_requested_url,
                                operation="MANUAL_WAIT",
                                reason=repr(exc),
                            )
                        clear_streak = 0
                        continue

                elapsed = round(time.monotonic() - started, 1)
                self._log(
                    logging.INFO,
                    "ACCESS_CHECK",
                    "Manual Avito access check passed; collection is continuing",
                    url=self.page.url,
                    operation="MANUAL_WAIT",
                    reason=f"elapsed_seconds={elapsed}",
                )
                self.page.wait_for_timeout(800)
                return

            clear_streak = 0
            if state == "UNKNOWN":
                self._log(
                    logging.INFO,
                    "ACCESS_CHECK",
                    "Waiting for Avito page to become observable after manual action",
                    url=self.page.url,
                    operation="MANUAL_WAIT",
                    reason=evidence,
                )

        self._log(
            logging.WARNING,
            "ACCESS_CHECK",
            "Manual Avito access check timed out",
            url=getattr(self.page, "url", initial_url),
            operation="MANUAL_WAIT",
            reason=f"timeout_seconds={timeout_seconds}",
        )
        raise AccessBlocked(
            f"Manual Avito access check was not completed within {timeout_seconds} seconds."
        )



    def capture_debug_regions(self, contour: str, directory: Path) -> list[Path]:
        """Save bounded, sanitized DOM fragments for extractor repair when debug=true.

        Full HTML/browser storage is intentionally not persisted. Scripts, forms and value-like
        attributes are stripped from cloned fragments before writing.
        """
        self._ensure_page_alive()
        contour = str(contour).upper()
        selectors = {
            "PROFILE": [
                '[data-marker*="seller-info"]', '[data-marker*="profile"]', 'aside',
                '[role="tablist"]', '[data-marker*="tabs"]',
            ],
            "CATALOG": [
                '[data-marker="item"]', '[data-item-id]', 'article',
                '[role="tablist"]', '[data-marker*="items"]',
            ],
            "REVIEWS": [
                '[data-marker="review"]', '[data-review-id]',
                '[data-marker*="review"]', '[role="tablist"]',
            ],
            "DETAILS": [
                '[data-marker*="item-description"]', '[data-marker*="item-params"]',
                '[data-marker*="gallery"]', '[data-marker*="image"]',
            ],
        }.get(contour, [])
        if not selectors:
            return []
        script = r"""
        (selectors) => {
          const out=[]; const seen=new Set();
          const sanitize=(node)=>{
            const clone=node.cloneNode(true);
            clone.querySelectorAll('script,style,noscript,form,input,textarea,select,option').forEach(x=>x.remove());
            for(const el of [clone,...clone.querySelectorAll('*')]){
              for(const a of Array.from(el.attributes||[])){
                const n=a.name.toLowerCase();
                if(n.startsWith('on') || ['value','srcdoc','nonce','integrity','crossorigin'].includes(n)) el.removeAttribute(a.name);
              }
            }
            return clone.outerHTML.slice(0,50000);
          };
          for(const selector of selectors){
            let nodes=[]; try{nodes=Array.from(document.querySelectorAll(selector)).slice(0,8);}catch(_){continue;}
            for(const node of nodes){
              let html=''; try{html=sanitize(node);}catch(_){continue;}
              if(!html || seen.has(html)) continue; seen.add(html);
              out.push({selector,html});
              if(out.length>=20) return out;
            }
          }
          return out;
        }
        """
        try:
            fragments = self.page.evaluate(script, selectors)
        except Exception as exc:
            self._log(logging.WARNING, "DOM", "Debug DOM capture failed", contour=contour, reason=repr(exc))
            return []
        directory.mkdir(parents=True, exist_ok=True)
        paths: list[Path] = []
        for idx, row in enumerate(fragments or [], 1):
            html = row.get("html") if isinstance(row, dict) else None
            if not html:
                continue
            target = directory / f"{contour.lower()}_{idx:02d}.html"
            target.write_text(f"<!-- selector: {row.get('selector')} -->\n{html}", encoding="utf-8")
            paths.append(target)
        if paths:
            self._log(logging.INFO, "DOM", "Bounded debug DOM fragments captured", contour=contour, reason=f"count={len(paths)}")
        return paths

    def screenshot(self, path: Path, full_page: bool = True):
        self._ensure_page_alive()
        path.parent.mkdir(parents=True, exist_ok=True)
        if path.exists():
            return path
        self.page.screenshot(path=str(path), full_page=full_page)
        self._log(logging.INFO, "VISUAL", "Screenshot captured", url=self.page.url, entity=str(path))
        return path

    def download(self, url: str, path: Path) -> bool:
        try:
            self._ensure_page_alive()
            if path.exists():
                return True
            response = self.context.request.get(url, timeout=self.cfg.navigation_timeout)
            if not response.ok:
                self._log(
                    logging.WARNING,
                    "VISUAL",
                    "Visual download returned non-OK response",
                    url=url,
                    reason=str(response.status),
                )
                return False
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(response.body())
            return True
        except Exception as exc:
            self._log(logging.ERROR, "VISUAL", "Visual download failed", url=url, reason=repr(exc))
            return False
