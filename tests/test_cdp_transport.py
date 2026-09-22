"""Regressions for the CDP browser transport and the Pillow compatibility shim.

These tests cover the parts that are cheap to get wrong and expensive to discover live:
the launch command line, the shutdown contract against a browser the collector does not own,
and configuration validation.
"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest

from avito_collector.browser import BrowserSession, chrome_launch_args, find_browser_executable
from avito_collector.config import CollectorConfig
from avito_collector.visual import dhash_bytes


def _cdp_cfg(**overrides):
    data = {
        "browser_mode": "cdp",
        "cdp_port": 9222,
        "cdp_user_data_dir": "data/chrome_cdp_profile",
        "cdp_executable": "",
        "cdp_autostart": True,
        "cdp_connect_timeout_seconds": 30.0,
        "browser_channel": "chrome",
        "viewport_width": 1440,
        "viewport_height": 1200,
        "headless": False,
        "navigation_timeout": 45_000,
    }
    data.update(overrides)
    return SimpleNamespace(**data)


# --------------------------------------------------------------------------------------
# Launch command line
# --------------------------------------------------------------------------------------


def test_launch_args_always_pass_an_explicit_user_data_dir():
    """Current Chrome releases ignore --remote-debugging-port on the default profile.

    An explicit --user-data-dir is therefore a functional requirement of CDP mode, not a
    stylistic choice, and must never be dropped from the command line.
    """
    args = chrome_launch_args("/usr/bin/google-chrome", _cdp_cfg())
    user_data = [a for a in args if a.startswith("--user-data-dir=")]
    assert len(user_data) == 1
    assert Path(user_data[0].split("=", 1)[1]).is_absolute()


def test_launch_args_bind_the_debug_port_to_loopback():
    args = chrome_launch_args("/usr/bin/google-chrome", _cdp_cfg(cdp_port=9333))
    assert "--remote-debugging-port=9333" in args
    assert "--remote-debugging-address=127.0.0.1" in args


def test_launch_args_do_not_manipulate_fingerprint_or_disable_security():
    """CDP mode uses an ordinary browser; it is not a stealth or bypass mechanism."""
    args = chrome_launch_args("/usr/bin/google-chrome", _cdp_cfg())
    forbidden = (
        "--disable-blink-features",
        "--disable-web-security",
        "--ignore-certificate-errors",
        "--proxy-server",
        "--user-agent",
        "--disable-features=IsolateOrigins",
    )
    for arg in args:
        assert not arg.startswith(forbidden), f"unexpected fingerprint/security flag: {arg}"


def test_launch_args_start_the_executable_that_was_resolved():
    args = chrome_launch_args("/opt/custom/chrome", _cdp_cfg())
    assert args[0] == "/opt/custom/chrome"


def test_find_browser_executable_accepts_known_channels():
    # Whatever this machine has installed, resolution must not raise for any allowed channel.
    for channel in ("chromium", "chrome", "msedge"):
        result = find_browser_executable(channel)
        assert result is None or Path(result).exists()


# --------------------------------------------------------------------------------------
# Shutdown contract
# --------------------------------------------------------------------------------------


class _FakePage:
    def __init__(self, url="about:blank"):
        self.url = url
        self.closed = False

    def is_closed(self):
        return self.closed

    def close(self):
        self.closed = True

    def set_default_timeout(self, _ms):
        pass


class _FakeContext:
    def __init__(self, pages):
        self.pages = pages
        self.closed = False
        self.new_pages = 0

    def close(self):
        self.closed = True

    def new_page(self):
        self.new_pages += 1
        page = _FakePage()
        self.pages.append(page)
        return page


class _FakeBrowser:
    def __init__(self, context):
        self.contexts = [context]
        self.closed = False

    def close(self):
        self.closed = True


class _FakePlaywright:
    def __init__(self):
        self.stopped = False

    def stop(self):
        self.stopped = True


def _attached_session(pages):
    session = BrowserSession(_cdp_cfg())
    context = _FakeContext(pages)
    session.pw = _FakePlaywright()
    session.cdp_mode = True
    session.context = context
    session.browser = _FakeBrowser(context)
    return session, context


def test_exit_never_closes_a_context_the_collector_does_not_own():
    """Closing the CDP context would close tabs in the user's own browser window."""
    user_tab = _FakePage("https://mail.example.com/inbox")
    session, context = _attached_session([user_tab])
    session.page = user_tab
    session._owns_page = False

    session.__exit__(None, None, None)

    assert context.closed is False
    assert user_tab.closed is False
    assert session.browser.closed is True  # detach only
    assert session.pw.stopped is True


def test_exit_closes_only_the_tab_the_collector_opened():
    user_tab = _FakePage("https://mail.example.com/inbox")
    our_tab = _FakePage("https://www.avito.ru/brands/test")
    session, context = _attached_session([user_tab, our_tab])
    session.page = our_tab
    session._owns_page = True

    session.__exit__(None, None, None)

    assert our_tab.closed is True
    assert user_tab.closed is False
    assert context.closed is False


def test_exit_leaves_the_last_tab_open_so_the_browser_survives():
    """A browser whose last tab closes shuts down.

    Verified against a real Chromium: closing the only remaining tab terminated the process,
    which would discard the signed-in profile the next seller in a batch reuses.
    """
    only_tab = _FakePage("https://www.avito.ru/brands/test")
    session, context = _attached_session([only_tab])
    session.page = only_tab
    session._owns_page = True

    session.__exit__(None, None, None)

    assert only_tab.closed is False
    assert session.browser.closed is True


def test_exit_ignores_already_closed_tabs_when_counting():
    stale = _FakePage("https://www.avito.ru/old")
    stale.closed = True
    our_tab = _FakePage("https://www.avito.ru/brands/test")
    session, _context = _attached_session([stale, our_tab])
    session.page = our_tab
    session._owns_page = True

    session.__exit__(None, None, None)

    # Only one tab is really open, so closing it would end the browser.
    assert our_tab.closed is False


def test_playwright_mode_still_closes_its_own_context():
    session = BrowserSession(_cdp_cfg(browser_mode="playwright"))
    context = _FakeContext([])
    session.pw = _FakePlaywright()
    session.cdp_mode = False
    session.context = context

    session.__exit__(None, None, None)

    assert context.closed is True
    assert session.pw.stopped is True


def test_acquire_page_reuses_a_blank_tab_instead_of_opening_another():
    blank = _FakePage("about:blank")
    session, context = _attached_session([blank])

    page = session._acquire_cdp_page()

    assert page is blank
    assert context.new_pages == 0
    assert session._owns_page is True


def test_acquire_page_opens_a_new_tab_rather_than_hijacking_a_used_one():
    busy = _FakePage("https://mail.example.com/inbox")
    session, context = _attached_session([busy])

    page = session._acquire_cdp_page()

    assert page is not busy
    assert context.new_pages == 1
    assert session._owns_page is True


# --------------------------------------------------------------------------------------
# Configuration
# --------------------------------------------------------------------------------------


def test_cdp_mode_rejects_headless():
    """The manual CAPTCHA handoff needs a visible window, which CDP mode cannot fabricate."""
    with pytest.raises(ValueError, match="cdp cannot be combined with headless"):
        CollectorConfig(browser_mode="cdp", headless=True).validate()


def test_unknown_browser_mode_is_rejected():
    with pytest.raises(ValueError, match="browser.mode"):
        CollectorConfig(browser_mode="extension").validate()


def test_cdp_port_must_be_a_usable_non_privileged_port():
    with pytest.raises(ValueError, match="cdp_port"):
        CollectorConfig(browser_mode="cdp", cdp_port=80).validate()


def test_cdp_user_data_dir_must_not_be_empty():
    with pytest.raises(ValueError, match="cdp_user_data_dir"):
        CollectorConfig(browser_mode="cdp", cdp_user_data_dir="  ").validate()


def test_playwright_mode_remains_the_default_and_stays_valid():
    cfg = CollectorConfig().validate()
    assert cfg.browser_mode == "playwright"


def test_cdp_config_round_trips_from_toml(tmp_path):
    from avito_collector.config import load_config

    path = tmp_path / "config.toml"
    path.write_text(
        "[browser]\n"
        'mode = "cdp"\n'
        "cdp_port = 9444\n"
        'cdp_user_data_dir = "data/custom_profile"\n'
        "cdp_autostart = false\n",
        encoding="utf-8",
    )
    cfg = load_config(path)
    assert cfg.browser_mode == "cdp"
    assert cfg.cdp_port == 9444
    assert cfg.cdp_user_data_dir == "data/custom_profile"
    assert cfg.cdp_autostart is False


# --------------------------------------------------------------------------------------
# Pillow compatibility
# --------------------------------------------------------------------------------------


def _png_bytes(color):
    import io

    from PIL import Image

    buffer = io.BytesIO()
    Image.new("RGB", (64, 64), color).save(buffer, "PNG")
    return buffer.getvalue()


def test_visual_hash_works_on_the_installed_pillow():
    digest = dhash_bytes(_png_bytes("white"))
    assert len(digest) == 16
    int(digest, 16)


def test_visual_hash_supports_pillow_versions_without_get_flattened_data(monkeypatch):
    """pyproject allows Pillow>=10,<13. get_flattened_data only exists from Pillow 12."""
    from PIL import Image

    from avito_collector import visual

    real_resize = Image.Image.resize

    class _LegacyImage:
        """A Pillow 10/11-shaped image: getdata() exists, get_flattened_data() does not."""

        def __init__(self, inner):
            self._inner = inner

        def resize(self, size):
            return _LegacyImage(real_resize(self._inner, size))

        def getdata(self):
            return real_resize(self._inner, self._inner.size).getdata()

        def __getattr__(self, name):
            if name == "get_flattened_data":
                raise AttributeError(name)
            return getattr(self._inner, name)

    original_open = visual.Image.open
    monkeypatch.setattr(
        visual.Image, "open", lambda *a, **k: _LegacyImage(original_open(*a, **k).convert("L"))
    )
    monkeypatch.setattr(_LegacyImage, "convert", lambda self, _mode: self, raising=False)

    digest = visual.dhash_bytes(_png_bytes("white"))
    assert len(digest) == 16


def test_visual_hash_is_stable_across_both_pillow_pixel_apis():
    """The shim must not change the hash, or history would see phantom VISUAL_CHANGED events."""
    from PIL import Image

    from avito_collector import visual

    image = Image.new("L", (9, 4))
    image.putdata(list(range(36)))

    modern = list(image.get_flattened_data()) if hasattr(image, "get_flattened_data") else None
    legacy = list(image.getdata())

    assert visual._flat_pixels(image) == legacy
    if modern is not None:
        assert modern == legacy
