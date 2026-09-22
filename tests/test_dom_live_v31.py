from pathlib import Path
import pytest
import shutil
from playwright.sync_api import sync_playwright
from avito_collector.extractors.seller import extract_seller_profile
from avito_collector.extractors.catalog import _fallback_payloads
from avito_collector.extractors.reviews import _generic_review_payloads, _parse_semantic_review_payload
from avito_collector.enums import ObservationState

FIX = Path(__file__).parent / 'fixtures' / 'live_storefront_v31.html'


def _browser():
    pw = sync_playwright().start()
    try:
        b = pw.chromium.launch(headless=True)
    except Exception:
        system = shutil.which('chromium') or shutil.which('chromium-browser') or shutil.which('google-chrome')
        if not system:
            pw.stop(); pytest.skip('Playwright Chromium binary not installed')
        try:
            b = pw.chromium.launch(headless=True, executable_path=system, args=['--no-sandbox'])
        except Exception:
            pw.stop(); pytest.skip('No runnable Chromium binary available')
    return pw, b


def test_live_storefront_semantics_fixture():
    pw, b = _browser()
    try:
        p = b.new_page(); p.set_content(FIX.read_text(encoding='utf-8'))
        seller = extract_seller_profile(p, 'https://www.avito.ru/brands/i355607882/')
        assert seller.active_items_displayed.value == 5
        assert seller.reviews_displayed.value == 7
        assert seller.rating.value == 5.0
        assert seller.member_since.value == 'На Авито с августа 2023'

        payloads = _fallback_payloads(p)
        assert len(payloads) == 5
        assert all('support.avito.ru' not in row['href'] for row in payloads)

        meta = _generic_review_payloads(p)
        assert meta['section_found'] is True
        assert meta['unrated_heading_seen'] is True
        assert meta['footer_boundary'] is True
        assert len(meta['rows']) == 10
        reviews = [
            _parse_semantic_review_payload(row, i, p.url, 'ТЕХНО-SALE. Бытовая техника проверенная временем.')
            for i, row in enumerate(meta['rows'])
        ]
        assert sum(r.rating.state == ObservationState.NOT_APPLICABLE for r in reviews) == 3
        assert any(r.seller_reply.state == ObservationState.KNOWN for r in reviews)
    finally:
        b.close(); pw.stop()
