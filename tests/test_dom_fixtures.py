from pathlib import Path
import pytest
import shutil
from playwright.sync_api import sync_playwright
from avito_collector.extractors.seller import extract_seller_profile
from avito_collector.extractors.catalog import parse_card
from avito_collector.extractors.item import _description,_characteristics,_gallery
from avito_collector.extractors.reviews import parse_review
from avito_collector.enums import ObservationState,PriceType,ReviewIdentityQuality

FIX=Path(__file__).parent/'fixtures'

def _browser():
    pw=sync_playwright().start()
    try:
        b=pw.chromium.launch(headless=True)
    except Exception:
        system = shutil.which('chromium') or shutil.which('chromium-browser') or shutil.which('google-chrome')
        if not system:
            pw.stop(); pytest.skip('Playwright Chromium binary not installed')
        try:
            b=pw.chromium.launch(headless=True, executable_path=system, args=['--no-sandbox'])
        except Exception:
            pw.stop(); pytest.skip('No runnable Chromium binary available')
    return pw,b

def test_seller_fixture():
    pw,b=_browser()
    try:
        p=b.new_page(); p.route('**/*', lambda route: route.abort()); p.set_content((FIX/'seller.html').read_text(encoding='utf-8'), wait_until='domcontentloaded')
        s=extract_seller_profile(p,'https://www.avito.ru/brands/test')
        assert s.seller_id.value=='123456' and s.identity_quality=='HIGH'
        assert s.active_items_displayed.value==17 and s.reviews_displayed.value==125
    finally:b.close();pw.stop()

def test_catalog_fixture():
    pw,b=_browser()
    try:
        p=b.new_page(); p.route('**/*', lambda route: route.abort()); p.set_content((FIX/'catalog.html').read_text(encoding='utf-8'), wait_until='domcontentloaded')
        c=parse_card(p.locator('[data-marker="item"]'),p.url,1)
        assert c.item_id=='100001' and c.price.price_type==PriceType.NORMAL and c.price.price_value==15900
        assert c.location.value=='Москва' and c.delivery_state.value=='YES'
    finally:b.close();pw.stop()

def test_item_fixture():
    pw,b=_browser()
    try:
        p=b.new_page(); p.route('**/*', lambda route: route.abort()); p.set_content((FIX/'item.html').read_text(encoding='utf-8'), wait_until='domcontentloaded')
        d=_description(p);ch=_characteristics(p);urls,total,gstate=_gallery(p)
        assert d.state==ObservationState.KNOWN and 'Полный публичный' in d.value
        assert ch.state==ObservationState.KNOWN and ch.value['Бренд']=='Bosch'
        assert len(urls)==2 and total.value==7 and gstate==ObservationState.KNOWN
    finally:b.close();pw.stop()

def test_review_fixture():
    pw,b=_browser()
    try:
        p=b.new_page(); p.route('**/*', lambda route: route.abort()); p.set_content((FIX/'reviews.html').read_text(encoding='utf-8'), wait_until='domcontentloaded')
        r=parse_review(p.locator('[data-marker="review"]'),0,p.url,True)
        assert r.identity_quality==ReviewIdentityQuality.NATIVE and r.review_text.value=='Всё отлично'
        assert r.seller_reply.state==ObservationState.KNOWN and r.helpful_count.value==3
    finally:b.close();pw.stop()
