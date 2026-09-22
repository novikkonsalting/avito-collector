from pathlib import Path

import pytest
import shutil
from playwright.sync_api import sync_playwright

from avito_collector.config import CollectorConfig
from avito_collector.enums import ContourState, ObservationState
from avito_collector.extractors.catalog import crawl_catalog
from avito_collector.extractors.reviews import _enter_reviews_context, _generic_review_payloads, _parse_semantic_review_payload, _review_nav_candidates
from avito_collector.extractors.seller import extract_seller_profile
from avito_collector.models import ObservedValue

FIX = Path(__file__).parent / 'fixtures' / 'live_storefront_v32_large.html'


def _browser():
    pw = sync_playwright().start()
    try:
        browser = pw.chromium.launch(headless=True)
    except Exception:
        system = shutil.which('chromium') or shutil.which('chromium-browser') or shutil.which('google-chrome')
        if not system:
            pw.stop()
            pytest.skip('Playwright Chromium binary not installed')
        try:
            browser = pw.chromium.launch(headless=True, executable_path=system, args=['--no-sandbox'])
        except Exception:
            pw.stop()
            pytest.skip('No runnable Chromium binary available')
    return pw, browser


class _Session:
    def __init__(self, page):
        self.page = page
    def assert_access(self):
        return None
    def goto(self, url):
        # This fixture exercises the visible tab/button path, not network navigation.
        self.page.goto(url)


def test_large_tabbed_storefront_profile_catalog_and_reviews_navigation():
    pw, browser = _browser()
    try:
        page = browser.new_page()
        page.set_content(FIX.read_text(encoding='utf-8'))
        seller = extract_seller_profile(page, 'https://www.avito.ru/brands/megastok')
        assert seller.seller_name.state == ObservationState.KNOWN
        assert seller.seller_name.value == 'МегаСток- Лидер на рынке'
        assert seller.rating.value == 4.8
        assert seller.reviews_displayed.value == 373
        assert seller.active_items_displayed.value == 149
        assert seller.followers_count.value == 4422
        assert seller.seller_id.state == ObservationState.KNOWN
        assert seller.seller_id.value == '0c8c925a731243c506950d933b329545'
        assert seller.identity_quality == 'HIGH'

        session = _Session(page)
        expected = ObservedValue(ObservationState.KNOWN, 149, 'seller_catalog_tab', 'Объявления 149', 'HIGH')
        items, quality, *_ = crawl_catalog(
            session,
            expected,
            CollectorConfig(catalog_stable_rounds=1, max_catalog_iterations=5),
        )
        assert len(items) == 149
        assert quality.state == ContourState.COMPLETE
        assert quality.diagnostics['expansion_clicks'] >= 1

        nav_candidates = _review_nav_candidates(page)
        assert len(nav_candidates) == 1
        assert nav_candidates[0]['tag'] == 'BUTTON'
        assert nav_candidates[0]['text'] == 'Отзывы 373'

        _target, confirmed, source = _enter_reviews_context(session, 'about:blank')
        assert confirmed is True
        assert source.startswith('interface_click:')
        meta = _generic_review_payloads(page)
        assert meta['section_found'] is True
        assert len(meta['rows']) == 1
        review = _parse_semantic_review_payload(meta['rows'][0], 0, page.url)
        assert review.rating.state == ObservationState.KNOWN
        assert review.rating.value == 5.0
    finally:
        browser.close()
        pw.stop()
