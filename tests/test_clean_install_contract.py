from pathlib import Path

from avito_collector import BUILD_ID, EXTRACTION_SEMANTIC_VERSION, __version__
from avito_collector.browser import BrowserSession
from avito_collector.config import CollectorConfig


def test_runtime_version_boundary():
    assert __version__ == "3.7.0"
    # Neither the CDP transport nor the structured-state source moves the extraction
    # boundary. The transport changes how a page is reached, not how it is read; the
    # structured source only fills gaps at LOW confidence, which keeps the contour
    # ineligible, so no snapshot that can become a reference is affected.
    assert EXTRACTION_SEMANTIC_VERSION == "3.5.0"
    assert "clean-v3" in BUILD_ID


def test_installer_is_clean_non_editable_install():
    root = Path(__file__).parents[1]
    text = (root / "install_windows.bat").read_text(encoding="utf-8")
    lower = text.lower()
    assert 'rmdir /s /q ".venv"' in lower
    assert 'pip install --no-cache-dir --force-reinstall ".[dev]"' in lower
    assert "pip install -e" not in lower
    assert "avito_collector.cli version" in text
    assert 'collector_version' in text and '3.7.0' in text


def test_retry_policy_is_bounded_and_only_networkish():
    cfg = CollectorConfig(navigation_retries=3).validate()
    assert cfg.navigation_retries == 3
    assert BrowserSession._is_retryable_navigation_error(RuntimeError("net::ERR_CONNECTION_RESET"))
    assert BrowserSession._is_retryable_navigation_error(RuntimeError("Navigation timeout of 60000 ms exceeded"))
    assert not BrowserSession._is_retryable_navigation_error(RuntimeError("selector parser bug"))


def test_catalog_does_not_treat_every_item_prefixed_marker_as_a_card():
    from avito_collector.extractors.catalog import CARD_SELECTORS
    assert '[data-marker^="item-"]' not in CARD_SELECTORS


def test_packaging_metadata_version_matches_runtime_version():
    # pyproject.toml silently lagged behind __init__.py through 3.6/3.7; the installer
    # builds a wheel from this metadata, so a drifted version ships under the wrong name.
    import tomllib

    root = Path(__file__).parents[1]
    metadata = tomllib.loads((root / "pyproject.toml").read_text(encoding="utf-8"))
    assert metadata["project"]["version"] == __version__
