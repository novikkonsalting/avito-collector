from __future__ import annotations

import builtins
from types import SimpleNamespace

import pytest

import avito_collector.browser as browser_module
from avito_collector.browser import AccessBlocked, BrowserSession


class FakePage:
    def __init__(self):
        self.url = "https://www.avito.ru/brands/test"
        self.goto_calls: list[str] = []
        self.waits: list[int] = []
        self.closed = False

    def is_closed(self):
        return self.closed

    def goto(self, url, **_kwargs):
        self.url = url
        self.goto_calls.append(url)

    def wait_for_timeout(self, ms):
        self.waits.append(ms)


def _cfg(**overrides):
    data = {
        "headless": False,
        "navigation_timeout": 45_000,
        "navigation_retries": 2,
        "navigation_retry_delay_seconds": 0.0,
        "manual_access_timeout_seconds": 30,
        "manual_access_poll_seconds": 0.2,
        "access_clear_confirmations": 3,
    }
    data.update(overrides)
    return SimpleNamespace(**data)


def test_goto_waits_for_manual_access_without_console_input(monkeypatch):
    session = BrowserSession(_cfg())
    session.page = FakePage()
    sequence = iter([
        ("BLOCKED", "captcha"),  # first ensure_access
        ("BLOCKED", "captcha"),
        ("CLEAR", "ok"),
        ("CLEAR", "ok"),
        ("CLEAR", "ok"),
    ])
    monkeypatch.setattr(session, "_access_state", lambda: next(sequence))

    def forbidden_input(*_args, **_kwargs):
        raise AssertionError("Browser handoff must not depend on input()/stdin")

    monkeypatch.setattr(builtins, "input", forbidden_input)
    session.goto("https://www.avito.ru/brands/test")

    assert session.page.goto_calls == ["https://www.avito.ru/brands/test"]
    assert len(session.page.waits) >= 4


def test_manual_access_timeout_is_controlled_access_block(monkeypatch):
    session = BrowserSession(_cfg(manual_access_timeout_seconds=30))
    session.page = FakePage()
    monkeypatch.setattr(session, "_access_state", lambda: ("BLOCKED", "captcha"))

    # _wait_for_manual_access reads monotonic for started/deadline and then loop checks.
    values = iter([0.0, 0.0, 31.0])
    monkeypatch.setattr(browser_module.time, "monotonic", lambda: next(values))

    with pytest.raises(AccessBlocked, match="not completed within 30 seconds"):
        session._wait_for_manual_access()


def test_source_tree_contains_no_runtime_console_input():
    from pathlib import Path
    source = Path(__file__).parents[1] / "src" / "avito_collector"
    offenders = []
    for path in source.rglob("*.py"):
        text = path.read_text(encoding="utf-8")
        # comments/docstrings may mention input(); executable calls must not exist.
        for line_no, line in enumerate(text.splitlines(), 1):
            stripped = line.strip()
            if stripped.startswith("#"):
                continue
            if "input(" in line and "no stdin" not in line.lower() and "there is no" not in line.lower():
                offenders.append(f"{path.name}:{line_no}:{line}")
    assert not offenders
