from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from avito_collector.config import CollectorConfig
from avito_collector.enums import ContourState, ObservationState
from avito_collector.models import ObservedValue
from avito_collector.extractors import catalog as catalog_mod
from avito_collector.extractors import reviews as reviews_mod
from avito_collector.extractors.catalog import parse_card, crawl_catalog
from avito_collector.extractors.reviews import _generic_review_payloads, _parse_semantic_review_payload
from avito_collector.extractors.seller import extract_seller_profile, refresh_seller_identity
from avito_collector.orchestrator import Collector


def ov(state, value=None, source=None, evidence=None, confidence='HIGH'):
    return ObservedValue(state, value, source, evidence, confidence)


@pytest.fixture(scope="module")
def browser_bundle():
    from playwright.sync_api import sync_playwright
    import shutil
    pw = sync_playwright().start()
    try:
        browser = pw.chromium.launch(headless=True)
    except Exception:
        system = shutil.which('chromium') or shutil.which('chromium-browser') or shutil.which('google-chrome')
        if not system:
            pw.stop(); pytest.skip('No Chromium available')
        browser = pw.chromium.launch(headless=True, executable_path=system, args=['--no-sandbox'])
    yield browser
    browser.close(); pw.stop()


def _new_page(browser_bundle):
    return browser_bundle.new_page()


class Session:
    def __init__(self, page): self.page = page
    def assert_access(self): return None
    def goto(self, url): self.page.goto(url)


def test_true_empty_markerless_catalog_is_complete_with_known_zero(browser_bundle):
    page = _new_page(browser_bundle)
    try:
        page.set_content('''<html><body>
          <nav><button>Активные 0</button><button>Завершённые 0</button></nav>
          <section><div>У продавца нет активных объявлений</div></section>
        </body></html>''')
        expected = ov(ObservationState.KNOWN, 0, 'seller_catalog_tab', 'Активные 0')
        items, q, _end, empty = crawl_catalog(Session(page), expected, CollectorConfig(catalog_stable_rounds=1, max_catalog_iterations=2))
        assert items == []
        assert empty is True
        assert q.state == ContourState.COMPLETE
        assert q.history_eligible is True
        assert q.expected_count == 0
        assert q.coverage_pct == 100.0
        assert q.stop_reason.value == 'EXPLICIT_EMPTY_STATE'
    finally:
        page.close()


def test_primary_card_native_id_survives_href_without_suffix(browser_bundle):
    page = _new_page(browser_bundle)
    try:
        page.set_content('''<article data-item-id="8123456789">
          <a data-marker="item-title" href="https://www.avito.ru/moskva/bytovaya_tehnika/stiralnaya_mashina"><h3>Стиральная машина</h3></a>
          <span data-marker="item-price">12 000 ₽</span>
        </article>''')
        item = parse_card(page.locator('article').first, page.url, 1)
        assert item is not None
        assert item.item_id == '8123456789'
        assert item.identity_quality == 'NATIVE'
    finally:
        page.close()


def test_review_ordinal_star_styles_resolve_three_of_five(browser_bundle):
    page = _new_page(browser_bundle)
    try:
        page.set_content('''<html><body><h2>Отзывы</h2><section>
          <article>
            <div>Ольга</div><div>22 июля · Покупатель</div><div>Сделка состоялась</div><p>Хороший магазин</p>
            <span aria-label="1 из 5" style="color: rgb(240, 100, 20)">★</span>
            <span aria-label="2 из 5" style="color: rgb(240, 100, 20)">★</span>
            <span aria-label="3 из 5" style="color: rgb(240, 100, 20)">★</span>
            <span aria-label="4 из 5" style="color: rgb(180, 180, 180)">★</span>
            <span aria-label="5 из 5" style="color: rgb(180, 180, 180)">★</span>
          </article>
        </section><footer>footer</footer></body></html>''')
        meta = _generic_review_payloads(page)
        assert len(meta['rows']) == 1
        review = _parse_semantic_review_payload(meta['rows'][0], 0, page.url)
        assert review.rating.state == ObservationState.KNOWN
        assert review.rating.value == 3.0
    finally:
        page.close()


def test_review_ordinal_star_styles_resolve_five_of_five(browser_bundle):
    page = _new_page(browser_bundle)
    try:
        stars = ''.join(f'<span aria-label="{i} из 5" style="color: rgb(240, 100, 20)">★</span>' for i in range(1,6))
        page.set_content(f'''<html><body><h2>Отзывы</h2><section><article>
          <div>Наталья</div><div>3 сентября · Покупатель</div><div>Сделка состоялась</div><p>Отлично</p>{stars}
        </article></section><footer>footer</footer></body></html>''')
        review = _parse_semantic_review_payload(_generic_review_payloads(page)['rows'][0], 0, page.url)
        assert review.rating.state == ObservationState.KNOWN
        assert review.rating.value == 5.0
    finally:
        page.close()


def test_rated_badge_mismatch_blocks_review_completeness(monkeypatch):
    payloads = [
        {'text': 'A\n1 сентября · Покупатель\nСделка состоялась\nA', 'star_rating': 5, 'star_evidence': 'x', 'anchors': [], 'labels': [], 'rating_texts': [], 'unrated': False, 'bounded_card': True},
        {'text': 'B\n2 сентября · Покупатель\nСделка состоялась\nB', 'star_rating': 5, 'star_evidence': 'x', 'anchors': [], 'labels': [], 'rating_texts': [], 'unrated': False, 'bounded_card': True},
        {'text': 'C\n3 сентября · Покупатель\nБез оценки', 'anchors': [], 'labels': [], 'rating_texts': [], 'unrated': True, 'bounded_card': True},
    ]
    class Page:
        url = 'https://www.avito.ru/brands/x'
        def wait_for_timeout(self, _): pass
    class S:
        page = Page()
        def assert_access(self): pass
    monkeypatch.setattr(reviews_mod, '_enter_reviews_context', lambda *a, **k: (S.page.url, True, 'fixture'))
    monkeypatch.setattr(reviews_mod, '_blocks', lambda page: (None, None))
    monkeypatch.setattr(reviews_mod, '_generic_review_payloads', lambda page: {
        'rows': payloads, 'section_found': True, 'unrated_heading_seen': True,
        'load_more_visible': False, 'section_boundary': True,
    })
    monkeypatch.setattr(reviews_mod, '_strong_text_evidence', lambda *a, **k: (False, None, None))
    monkeypatch.setattr(reviews_mod, '_weak_body_match', lambda *a, **k: None)
    monkeypatch.setattr(reviews_mod, '_try_expand', lambda page: False)
    monkeypatch.setattr(reviews_mod, '_scroll_reviews', lambda page: {'before_height': 1000, 'after_height': 1000})
    rows, q = reviews_mod.crawl_reviews(S(), S.page.url, ov(ObservationState.KNOWN, 3, 'seller_reviews_tab', 'Отзывы 3'), CollectorConfig(reviews_stable_rounds=1, max_reviews_iterations=3))
    assert len(rows) == 3
    assert q.state == ContourState.PARTIAL
    assert not q.history_eligible
    assert q.history_reason == 'RATED_REVIEW_COUNT_MISMATCH'
    assert q.diagnostics['observed_rated_row_count'] == 2


def test_refresh_seller_identity_after_late_public_sellerid():
    class EmptyLoc:
        def count(self): return 0
    class Page:
        url = 'https://www.avito.ru/brands/store/all?sellerId=99bbfe504d64717ad81c4896cacd9314'
        def locator(self, _): return EmptyLoc()
        def evaluate(self, _): return []
        def content(self): return '<html></html>'
    # minimal profile built through a real extractor is not needed; use a compact object contract
    from avito_collector.models import SellerProfile
    u=lambda: ov(ObservationState.UNKNOWN)
    p=SellerProfile('url_old','https://www.avito.ru/brands/store',u(),u(),u(),u(),u(),u(),u(),u(),u(),u(),u(),u(),u(),u(),'LOW')
    p=refresh_seller_identity(p, Page(), p.seller_url)
    assert p.identity_quality == 'HIGH'
    assert p.seller_key == '99bbfe504d64717ad81c4896cacd9314'
    assert p.seller_id.value == p.seller_key


def test_batch_creates_clean_transport_zip(tmp_path: Path):
    pack = tmp_path / 'output' / 'runs' / 'run1' / 'competitor_research_pack.zip'
    pack.parent.mkdir(parents=True)
    pack.write_bytes(b'PK\x05\x06' + b'\x00'*18)  # minimal empty ZIP
    sellers = tmp_path / 'sellers.txt'
    sellers.write_text('https://www.avito.ru/brands/a\n', encoding='utf-8')

    fake = SimpleNamespace(cfg=SimpleNamespace(output_dir=str(tmp_path/'output')))
    def collect(url, details, n):
        return {'qualities': {'CATALOG': {'state': 'COMPLETE'}}, 'manifest': {'research_ready': False}, 'zip_path': str(pack)}
    fake.collect = collect
    results, summary = Collector.batch(fake, str(sellers))
    assert len(results) == 1
    latest = tmp_path/'output'/'batch_latest.zip'
    assert latest.exists()
    import zipfile
    with zipfile.ZipFile(latest) as zf:
        names=set(zf.namelist())
        assert 'batch_summary.json' in names
        assert 'batch_manifest.json' in names
        assert any(name.endswith('/competitor_research_pack.zip') for name in names)
        assert all('browser_profile' not in name and '.db' not in name for name in names)


def test_gallery_total_can_be_proved_by_complete_visible_thumbnail_set(browser_bundle):
    from avito_collector.extractors.item import _gallery
    page = _new_page(browser_bundle)
    try:
        thumbs = ''.join(
            f'<img src="https://10.img.avito.st/{i}.jpg" style="width:80px;height:60px">'
            for i in range(1, 6)
        )
        page.set_content(f'''<html><body><div data-marker="image-gallery">
          <img src="https://10.img.avito.st/1.jpg" style="width:600px;height:400px">
          <div style="width:500px;overflow:hidden">{thumbs}</div>
        </div></body></html>''', wait_until='domcontentloaded')
        urls, count_obs, state = _gallery(page)
        assert len(urls) == 5
        assert state == ObservationState.KNOWN
        assert count_obs.state == ObservationState.KNOWN
        assert count_obs.value == 5
        assert count_obs.source == 'gallery_complete_thumbnail_set'
    finally:
        page.close()
