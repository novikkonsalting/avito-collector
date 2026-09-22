from __future__ import annotations

import pytest

from avito_collector.config import CollectorConfig
from avito_collector.enums import ContourState, ObservationState, StopReason
from avito_collector.models import ObservedValue
from avito_collector.extractors.catalog import (
    _catalog_card_reconciliation,
    _fallback_payloads,
    _item_from_fallback,
    crawl_catalog,
)
from avito_collector.extractors.reviews import (
    _enter_reviews_context,
    _generic_review_payloads,
    _parse_semantic_review_payload,
)


def ov(value: int) -> ObservedValue:
    return ObservedValue(ObservationState.KNOWN, value, "seller_catalog_tab", f"Активные {value}", "HIGH")


@pytest.fixture(scope="module")
def browser_bundle():
    from playwright.sync_api import sync_playwright
    import shutil

    pw = sync_playwright().start()
    try:
        browser = pw.chromium.launch(headless=True)
    except Exception:
        system = shutil.which("chromium") or shutil.which("chromium-browser") or shutil.which("google-chrome")
        if not system:
            pw.stop()
            pytest.skip("No Chromium available")
        browser = pw.chromium.launch(headless=True, executable_path=system, args=["--no-sandbox"])
    yield browser
    browser.close()
    pw.stop()


class Session:
    def __init__(self, page):
        self.page = page

    def assert_access(self):
        return None

    def goto(self, url):
        self.page.goto(url)


def test_filtered_zero_card_view_expands_when_expected_positive(browser_bundle):
    page = browser_bundle.new_page()
    try:
        page.set_content(
            """<html><body>
            <nav><button>Активные 3</button></nav>
            <section id="catalog"><p>Ничего не найдено</p><p>У продавца нет таких объявлений в Все регионы</p>
              <button id="show" onclick="
                document.querySelector('#catalog').insertAdjacentHTML('beforeend', `
                <article data-item-id='8100000001'><a href='https://www.avito.ru/moskva/bytovaya_tehnika/a'>A</a><h3>A</h3></article>
                <article data-item-id='8100000002'><a href='https://www.avito.ru/moskva/bytovaya_tehnika/b'>B</a><h3>B</h3></article>
                <article data-item-id='8100000003'><a href='https://www.avito.ru/moskva/bytovaya_tehnika/c'>C</a><h3>C</h3></article>`);
                this.remove();">Показать все</button>
            </section></body></html>"""
        )
        items, q, _end, _empty = crawl_catalog(
            Session(page), ov(3), CollectorConfig(catalog_stable_rounds=1, max_catalog_iterations=8)
        )
        assert len(items) == 3
        assert {x.item_id for x in items} == {"8100000001", "8100000002", "8100000003"}
        assert q.state == ContourState.COMPLETE
        assert q.history_eligible is True
        assert q.diagnostics["expansion_control_seen"] is True
        assert q.diagnostics["expansion_clicks"] >= 1
    finally:
        page.close()


def test_catalog_internal_scroll_surface_loads_late_card(browser_bundle):
    page = browser_bundle.new_page()
    try:
        page.set_content(
            """<html><body>
            <div id="list" style="height:120px;overflow-y:auto;border:1px solid #000">
              <article data-item-id="8200000001"><a href="https://www.avito.ru/moskva/bytovaya_tehnika/a">A</a><h3>A</h3></article>
              <article data-item-id="8200000002"><a href="https://www.avito.ru/moskva/bytovaya_tehnika/b">B</a><h3>B</h3></article>
              <div style="height:700px"></div>
            </div>
            <script>
              document.querySelector('#list').addEventListener('scroll', function(){
                if(this.scrollTop>0 && !document.querySelector('[data-item-id="8200000003"]')){
                  this.insertAdjacentHTML('beforeend', '<article data-item-id="8200000003"><a href="https://www.avito.ru/moskva/bytovaya_tehnika/c">C</a><h3>C</h3></article>');
                }
              });
            </script></body></html>"""
        )
        items, q, _end, _empty = crawl_catalog(
            Session(page), ov(3), CollectorConfig(catalog_stable_rounds=1, max_catalog_iterations=8)
        )
        assert len(items) == 3
        assert q.state == ContourState.COMPLETE
        assert q.stop_reason == StopReason.EXPECTED_COUNT_REACHED
    finally:
        page.close()


def test_identified_local_fallback_uses_native_id_when_href_has_no_suffix(browser_bundle):
    page = browser_bundle.new_page()
    try:
        page.set_content(
            """<html><body><div data-item-id="8300000001">
            <a href="https://www.avito.ru/moskva/bytovaya_tehnika/stiralnaya_mashina"><h3>Машина</h3></a>
            <img src="https://10.img.avito.st/a.jpg"><span>12 000 ₽</span>
            </div></body></html>"""
        )
        rows = _fallback_payloads(page)
        assert len(rows) == 1
        assert rows[0]["item_id"] == "8300000001"
        item = _item_from_fallback(rows[0], page.url, 1)
        assert item is not None
        assert item.item_id == "8300000001"
    finally:
        page.close()


def _review_html(stars: str) -> str:
    return f"""<html><body><h2>Отзывы</h2><section><article>
      <div>Анна</div><div>7 сентября · Покупатель</div><div>Сделка состоялась</div>
      <p>Текст отзыва</p>{stars}</article></section><footer>footer</footer></body></html>"""


def test_rating_reads_deep_svg_use_filled_empty_transition(browser_bundle):
    page = browser_bundle.new_page()
    try:
        stars = "".join(
            f'<span aria-label="{i} из 5"><svg width="20" height="20"><use href="#star-{"filled" if i <= 3 else "empty"}"></use></svg></span>'
            for i in range(1, 6)
        )
        page.set_content(_review_html(stars))
        payload = _generic_review_payloads(page)["rows"][0]
        review = _parse_semantic_review_payload(payload, 0, page.url)
        assert review.rating.state == ObservationState.KNOWN
        assert review.rating.value == 3.0
        assert "explicit_transition=3/5" in (review.rating.evidence or "")
    finally:
        page.close()


def test_rating_reads_five_deep_svg_filled_stars(browser_bundle):
    page = browser_bundle.new_page()
    try:
        stars = "".join(
            f'<span aria-label="{i} из 5"><svg width="20" height="20"><use href="#star-filled"></use></svg></span>'
            for i in range(1, 6)
        )
        page.set_content(_review_html(stars))
        review = _parse_semantic_review_payload(_generic_review_payloads(page)["rows"][0], 0, page.url)
        assert review.rating.state == ObservationState.KNOWN
        assert review.rating.value == 5.0
    finally:
        page.close()


def test_review_tab_plain_text_leaf_bubbles_to_unmarked_react_like_parent(browser_bundle):
    page = browser_bundle.new_page()
    try:
        page.set_content(
            """<html><body><div id="tabs"><div id="reviewsTab"><span>Отзывы 373</span></div></div>
            <main id="content"><h2>Главная</h2></main></body></html>"""
        )
        page.evaluate(
            """() => document.querySelector('#reviewsTab').addEventListener('click', () => {
              document.querySelector('#content').innerHTML = '<h2>Отзывы</h2><section><article><div>Анна</div><div>7 сентября · Покупатель</div><p>Отлично</p></article></section>';
            })"""
        )
        url, confirmed, source = _enter_reviews_context(Session(page), page.url)
        assert confirmed is True
        assert "interface_click" in source
        assert "Покупатель" in page.locator("body").inner_text()
    finally:
        page.close()


def test_catalog_reconciliation_distinguishes_duplicate_containers(browser_bundle):
    page = browser_bundle.new_page()
    try:
        page.set_content(
            """<html><body>
            <div data-item-id="8400000001"><span data-item-id="8400000001">A</span></div>
            <div data-item-id="8400000002">B</div>
            </body></html>"""
        )
        d = _catalog_card_reconciliation(page)
        assert d["visible_containers"] == 3
        assert d["unique_resolved_ids"] == 2
        assert d["unresolved_count"] == 0
        assert d["duplicate_container_identities"][0]["id"] == "8400000001"
    finally:
        page.close()


def test_reviews_internal_scroll_loads_missing_rated_rows(browser_bundle):
    from avito_collector.extractors.reviews import crawl_reviews

    page = browser_bundle.new_page()
    try:
        def card(name, day):
            return f'''<article><div>{name}</div><div>{day} сентября · Покупатель</div><div>Сделка состоялась</div>
              <p>Отзыв {name}</p><span aria-label="Рейтинг 5 из 5">★★★★★</span></article>'''
        page.set_content(f'''<html><body><h2>Отзывы</h2>
          <div id="reviews" style="height:140px;overflow-y:auto;border:1px solid #000">
            {card('Анна',1)}{card('Борис',2)}<div style="height:700px"></div>
          </div>
          <script>
            const box=document.querySelector('#reviews');
            box.addEventListener('scroll', function(){{
              if(this.scrollTop>0 && !document.querySelector('#late-review')){{
                this.insertAdjacentHTML('beforeend', `<article id="late-review"><div>Вера</div><div>3 сентября · Покупатель</div><div>Сделка состоялась</div><p>Отзыв Вера</p><span aria-label="Рейтинг 5 из 5">★★★★★</span></article>`);
              }}
            }});
          </script><footer>footer</footer></body></html>''')
        expected = ObservedValue(ObservationState.KNOWN, 3, 'seller_reviews_tab', 'Отзывы 3', 'HIGH')
        rows, q = crawl_reviews(
            Session(page), page.url, expected,
            CollectorConfig(reviews_stable_rounds=1, max_reviews_iterations=10),
        )
        assert len(rows) == 3
        assert q.diagnostics['observed_rated_row_count'] == 3
        assert q.stop_reason in {StopReason.EXPECTED_COUNT_REACHED, StopReason.END_OF_LIST_CONFIRMED}
    finally:
        page.close()
