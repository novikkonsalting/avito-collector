from __future__ import annotations

from avito_collector.enums import ContourState, ObservationState, ReviewIdentityQuality
from avito_collector.identity import review_identity
from avito_collector.models import ObservedValue, Review, SellerProfile
from avito_collector.orchestrator import _profile_quality
from avito_collector.extractors.reviews import _canonical_text, _merge_review, _parse_semantic_review_payload
from avito_collector.extractors.seller import _regex_unique_int, _seller_id_from_page


def ov(state, value=None, source=None, evidence=None, confidence='NORMAL'):
    return ObservedValue(state, value, source, evidence, confidence)


def test_review_identity_does_not_change_with_dom_iteration():
    a = review_identity(None, 'Надежда Андреевна', '6 июня', None, 1)
    b = review_identity(None, 'Надежда Андреевна', '6 июня', None, 9999)
    assert a == b
    assert a[1] == ReviewIdentityQuality.SYNTHETIC_UNIQUE


def test_review_expansion_does_not_create_second_entity():
    payload_a = {
        'text': 'Evgenii\n28 ноября 2023 · Покупатель\nСделка состоялась\nВсё хорошо. Матрас отличный.',
        'labels': ['5 из 5'], 'rating_texts': [], 'anchors': [], 'unrated': False,
    }
    payload_b = {
        'text': 'Evgenii\n28 ноября 2023 · Покупатель\nСделка состоялась\nВсё хорошо. Матрас отличный.\nПоказать целиком',
        'labels': ['5 из 5'], 'rating_texts': [], 'anchors': [], 'unrated': False,
    }
    a = _parse_semantic_review_payload(payload_a, 0, 'https://www.avito.ru/brands/x')
    b = _parse_semantic_review_payload(payload_b, 47, 'https://www.avito.ru/brands/x')
    assert a.review_key == b.review_key
    merged, conflict = _merge_review(a, b)
    assert not conflict
    assert merged.review_text.value == 'Всё хорошо. Матрас отличный.'


def test_ui_affordance_is_not_review_text():
    assert _canonical_text('Текст\nПоказать целиком\n') == 'Текст'


def test_unrated_rating_is_not_applicable():
    r = _parse_semantic_review_payload({
        'text': 'AnP\nсегодня · Покупатель\nНе договорились\nИнтересные варианты',
        'labels': [], 'rating_texts': [], 'anchors': [], 'unrated': True,
    }, 0, 'https://www.avito.ru/brands/x')
    assert r.rating.state == ObservationState.NOT_APPLICABLE
    assert r.rating.value is None




def test_bounded_full_review_confirms_reply_absence():
    r = _parse_semantic_review_payload({
        'text': 'Наталья\n3 сентября · Покупатель\nСделка состоялась\nОтличный продавец',
        'labels': ['5 из 5'], 'rating_texts': [], 'anchors': [], 'unrated': False,
        'bounded_card': True, 'content_truncated': False,
    }, 0, 'https://www.avito.ru/brands/x')
    assert r.seller_reply.state == ObservationState.ABSENT_CONFIRMED
    assert r.seller_reply_date.state == ObservationState.NOT_APPLICABLE


def test_truncated_review_does_not_confirm_reply_absence():
    r = _parse_semantic_review_payload({
        'text': 'Наталья\n3 сентября · Покупатель\nСделка состоялась\nОтличный продавец\nПоказать целиком',
        'labels': ['5 из 5'], 'rating_texts': [], 'anchors': [], 'unrated': False,
        'bounded_card': True, 'content_truncated': True,
    }, 0, 'https://www.avito.ru/brands/x')
    assert r.seller_reply.state == ObservationState.UNKNOWN

def test_line_bounded_review_count_never_concatenates_rating_digit():
    body = '4,8\n373 отзыва\nНа Авито с февраля 2014'
    obs = _regex_unique_int(
        body,
        (r'(?<!\d)(\d[\d \t\u00a0]*)[ \t]+(?:отзыв|отзыва|отзывов)\b',),
        'reviews',
    )
    assert obs.state == ObservationState.KNOWN
    assert obs.value == 373


def test_line_bounded_catalog_count_reads_149_not_59():
    body = 'Лучшие предложения\n59\nОбъявления 149\nОтзывы 373'
    obs = _regex_unique_int(
        body,
        (r'(?:^|\n)[ \t]*Объявления[ \t]*(?:\n[ \t]*)?(\d[\d \t\u00a0]*)(?=\n|[ \t]*$)',),
        'items',
    )
    assert obs.state == ObservationState.KNOWN
    assert obs.value == 149


def test_profile_cannot_be_complete_with_unknown_description_and_address():
    knownv = lambda v: ov(ObservationState.KNOWN, v, 'strong', 'HIGH')
    unknownv = lambda: ov(ObservationState.UNKNOWN)
    p = SellerProfile(
        '1', 'https://www.avito.ru/brands/i1234567', knownv('1234567'), knownv('Seller'),
        knownv(5.0), knownv(7), knownv(5), knownv(43), knownv('На Авито с 2023'),
        knownv('Данные подтверждены'), knownv('Отвечает около 30 минут'),
        unknownv(), unknownv(), unknownv(), unknownv(), unknownv(), 'HIGH'
    )
    q = _profile_quality(p)
    assert q.state == ContourState.PARTIAL
    assert not q.history_eligible
    assert any('profile_description' in warning for warning in q.warnings)


def test_weak_critical_profile_value_cannot_authorize_complete():
    strong = lambda v: ov(ObservationState.KNOWN, v, 'strong', None, 'HIGH')
    weak = lambda v: ov(ObservationState.KNOWN, v, 'fallback', None, 'LOW')
    absent = lambda: ov(ObservationState.ABSENT_CONFIRMED)
    p = SellerProfile(
        '1', 'u', strong('1'), strong('Seller'), weak(4.8), strong(373), strong(149), strong(4422),
        strong('На Авито с 2014'), absent(), absent(), absent(), absent(), absent(), absent(), absent(), 'HIGH'
    )
    q = _profile_quality(p)
    assert q.state == ContourState.PARTIAL
    assert q.structural_ambiguity
    assert not q.history_eligible


def test_catalog_expands_before_stable_stop(monkeypatch):
    from avito_collector.config import CollectorConfig
    from avito_collector.extractors import catalog as mod
    from avito_collector.models import CatalogItem

    state = {'expanded': False}

    class Page:
        url = 'https://www.avito.ru/brands/megastok'
        def evaluate(self, script, *args):
            if script == 'document.body.scrollHeight':
                return 1000 if state['expanded'] else 500
            return None
        def wait_for_timeout(self, _ms):
            pass

    class Session:
        page = Page()
        def assert_access(self):
            pass

    monkeypatch.setattr(mod, '_identified_cards', lambda page: (None, None, 0))

    def payloads(page):
        n = 149 if state['expanded'] else 17
        return [
            {
                'item_id': str(8000000000 + i),
                'href': f'https://www.avito.ru/moskva/bytovaya_tehnika/x_{8000000000+i}',
                'title': f'item {i}', 'text': 'карточка 10 000 ₽', 'price_text': '10 000 ₽',
                'cover': None, 'data_item_id': str(8000000000+i), 'local_quality': 'IDENTIFIED_LOCAL'
            }
            for i in range(n)
        ]

    monkeypatch.setattr(mod, '_fallback_payloads', payloads)
    monkeypatch.setattr(mod, '_strong_text_evidence', lambda *a, **k: (False, None, None))
    monkeypatch.setattr(mod, '_weak_body_match', lambda *a, **k: None)
    monkeypatch.setattr(mod, '_catalog_expansion_state', lambda page, click=False: {'visible': not state['expanded'], 'clicked': False})

    def expand(page):
        state['expanded'] = True
        return True
    monkeypatch.setattr(mod, '_try_expand', expand)

    expected = ov(ObservationState.KNOWN, 149, 'seller_catalog_tab', 'Объявления 149', 'HIGH')
    cfg = CollectorConfig(catalog_stable_rounds=1, max_catalog_iterations=5)
    items, q, *_ = mod.crawl_catalog(Session(), expected, cfg)
    assert state['expanded']
    assert len(items) == 149
    assert q.state == ContourState.COMPLETE
    assert q.expected_count == 149


def test_reviews_repeated_scan_is_deduplicated(monkeypatch):
    from avito_collector.config import CollectorConfig
    from avito_collector.extractors import reviews as mod

    payload = {
        'text': 'Наталья\n3 сентября · Покупатель\nСделка состоялась\nОтличный продавец',
        'anchors': [], 'labels': ['5 из 5'], 'rating_texts': [], 'native_id': None,
        'unrated': False, 'row_index': 0,
    }

    class Page:
        url = 'https://www.avito.ru/brands/i355607882/'
        def evaluate(self, script, *args):
            if script == 'document.body.scrollHeight': return 1000
            return None
        def wait_for_timeout(self, _ms): pass

    class Session:
        page = Page()
        def assert_access(self): pass

    monkeypatch.setattr(mod, '_enter_reviews_context', lambda *a, **k: (Session.page.url, True, 'embedded_reviews_section'))
    monkeypatch.setattr(mod, '_blocks', lambda page: (None, None))
    monkeypatch.setattr(mod, '_generic_review_payloads', lambda page: {
        'rows': [payload], 'section_found': True, 'unrated_heading_seen': False,
        'load_more_visible': False, 'section_boundary': True, 'scroll_height': 1000,
    })
    monkeypatch.setattr(mod, '_strong_text_evidence', lambda *a, **k: (False, None, None))
    monkeypatch.setattr(mod, '_weak_body_match', lambda *a, **k: None)
    monkeypatch.setattr(mod, '_try_expand', lambda page: False)

    cfg = CollectorConfig(reviews_stable_rounds=1, max_reviews_iterations=4)
    expected = ov(ObservationState.KNOWN, 1, 'seller_reviews_tab', 'Отзывы 1', 'HIGH')
    rows, q = mod.crawl_reviews(Session(), Session.page.url, expected, cfg)
    assert len(rows) == 1
    assert rows[0].rating.value == 5.0
    assert q.collected_unique_count == 1


def test_unconfirmed_review_navigation_is_unknown_not_zero(monkeypatch):
    from avito_collector.config import CollectorConfig
    from avito_collector.extractors import reviews as mod

    class Page:
        url = 'https://www.avito.ru/brands/megastok'
    class Session:
        page = Page()

    monkeypatch.setattr(mod, '_enter_reviews_context', lambda *a, **k: (Session.page.url, False, 'query_tab_fallback:review_context_not_confirmed'))
    expected = ov(ObservationState.KNOWN, 373, 'seller_reviews_tab', 'Отзывы 373', 'HIGH')
    rows, q = mod.crawl_reviews(Session(), Session.page.url, expected, CollectorConfig())
    assert rows == []
    assert q.state == ContourState.UNKNOWN
    assert q.expected_count is None
    assert not q.history_eligible


def test_complete_review_list_with_unknown_rated_stars_is_parser_degraded(monkeypatch):
    from avito_collector.config import CollectorConfig
    from avito_collector.extractors import reviews as mod

    payload = {
        'text': 'Ольга\n22 июля · Покупатель\nСделка состоялась\nХороший магазин',
        'anchors': [],
        'labels': ['1 из 5', '2 из 5', '3 из 5', '4 из 5', '5 из 5'],
        'rating_texts': [],
        'native_id': None,
        'unrated': False,
        'row_index': 0,
        'bounded_card': True,
        'content_truncated': False,
    }

    class Page:
        url = 'https://www.avito.ru/brands/x'
        def wait_for_timeout(self, _ms): pass
    class Session:
        page = Page()
        def assert_access(self): pass

    monkeypatch.setattr(mod, '_enter_reviews_context', lambda *a, **k: (Session.page.url, True, 'embedded_reviews_section'))
    monkeypatch.setattr(mod, '_blocks', lambda page: (None, None))
    monkeypatch.setattr(mod, '_generic_review_payloads', lambda page: {
        'rows': [payload], 'section_found': True, 'unrated_heading_seen': False,
        'load_more_visible': False, 'section_boundary': True, 'scroll_height': 1000,
    })
    monkeypatch.setattr(mod, '_strong_text_evidence', lambda *a, **k: (False, None, None))
    monkeypatch.setattr(mod, '_weak_body_match', lambda *a, **k: None)
    monkeypatch.setattr(mod, '_try_expand', lambda page: False)
    monkeypatch.setattr(mod, '_scroll_reviews', lambda page: {'before_height': 1000, 'after_height': 1000, 'at_end': True})

    rows, q = mod.crawl_reviews(
        Session(), Session.page.url,
        ov(ObservationState.KNOWN, 1, 'seller_reviews_tab', 'Отзывы 1', 'HIGH'),
        CollectorConfig(reviews_stable_rounds=1, max_reviews_iterations=4),
    )
    assert len(rows) == 1
    assert rows[0].rating.state == ObservationState.UNKNOWN
    assert q.state == ContourState.PARTIAL
    assert not q.history_eligible
    assert q.history_reason == 'REVIEW_RATING_PARSER_DEGRADED'


def test_semantic_star_style_rating_is_supported():
    r = _parse_semantic_review_payload({
        'text': 'Ольга\n22 июля · Покупатель\nСделка состоялась\nХороший магазин',
        'labels': [], 'rating_texts': [], 'star_rating': 5, 'star_evidence': 'active_stars=5/5',
        'anchors': [], 'unrated': False,
    }, 0, 'https://www.avito.ru/brands/x')
    assert r.rating.state == ObservationState.KNOWN
    assert r.rating.value == 5.0


def test_five_ordinal_star_labels_without_visual_state_stay_unknown():
    r = _parse_semantic_review_payload({
        'text': 'Ольга\n22 июля · Покупатель\nСделка состоялась\nХороший магазин',
        'labels': ['1 из 5', '2 из 5', '3 из 5', '4 из 5', '5 из 5'],
        'rating_texts': [], 'anchors': [], 'unrated': False,
    }, 0, 'https://www.avito.ru/brands/x')
    assert r.rating.state == ObservationState.UNKNOWN
    assert r.rating.value is None


def test_failed_deal_metadata_is_not_review_text():
    r = _parse_semantic_review_payload({
        'text': 'Ольга\n22 июля · Покупатель\nСделка сорвалась · Холодильники б/у. Отличное состояние. Доставка\nМагазин очень хороший',
        'labels': ['5 из 5'], 'rating_texts': [], 'anchors': [], 'unrated': False,
    }, 0, 'https://www.avito.ru/brands/x')
    assert r.deal_status.value == 'Сделка сорвалась'
    assert r.item_title.value == 'Холодильники б/у. Отличное состояние. Доставка'
    assert r.review_text.value == 'Магазин очень хороший'


def test_slug_seller_identity_can_resolve_from_visible_seller_link():
    class EmptyLocator:
        def count(self): return 0
    class Page:
        url = 'https://www.avito.ru/brands/megastok'
        def locator(self, _selector): return EmptyLocator()
        def evaluate(self, _script):
            return [{'href': 'https://www.avito.ru/brands/megastok/all/bytovaya_tehnika?sellerId=0c8c925a731243c506950d933b329545', 'text': 'Показать все'}]
        def content(self): return '<html></html>'
    value, source, evidence = _seller_id_from_page(Page(), Page.url)
    assert value == '0c8c925a731243c506950d933b329545'
    assert 'visible_seller_link:sellerId' in source
    assert 'sellerId=' in evidence


def test_semantic_version_boundary_creates_new_baseline_and_advances_reference(tmp_path):
    import logging
    from avito_collector.config import CollectorConfig
    from avito_collector.db import Database
    from avito_collector.models import ContourQuality
    from avito_collector.orchestrator import Collector
    from avito_collector.enums import Contour, ContourState

    db_path = tmp_path / 'semantic-boundary.db'
    db = Database(db_path)
    db.upsert_seller('s', 'https://www.avito.ru/brands/i1234567', '1234567', 'HIGH')

    old_q = ContourQuality(
        Contour.CATALOG, True, ContourState.COMPLETE, True,
        'COMPLETE_WITH_SUFFICIENT_EVIDENCE', collected_unique_count=1, parsed_count=1,
    )
    db.create_run('old', 's', 'COMPLETED', '3.1.0', '3.1.0', {'CATALOG': True})
    old_sid = db.save_snapshot(
        'old', 'CATALOG', old_q.to_dict(),
        {'run_id': 'old', 'items': [{'item_id': '1'}]}, '3.1.0'
    )
    db.commit_history(
        's', 'CATALOG', old_sid,
        [{'event_type': 'BASELINE_CREATED', 'entity_key': None, 'event_reason': 'FIRST_HISTORY_ELIGIBLE_SNAPSHOT'}],
        expected_reference_snapshot_id=None,
    )
    db.close()

    cfg = CollectorConfig(database_path=str(db_path), output_dir=str(tmp_path / 'out'))
    collector = Collector(cfg)
    collector.db.create_run('new', 's', 'COMPLETED', '3.5.0', '3.5.0', {'CATALOG': True})
    current_q = ContourQuality(
        Contour.CATALOG, True, ContourState.COMPLETE, True,
        'COMPLETE_WITH_SUFFICIENT_EVIDENCE', collected_unique_count=1, parsed_count=1,
    )
    current_sid, events = collector._save_snapshot_and_history(
        logging.getLogger('test'), 'new', 's', 'CATALOG', current_q,
        {'run_id': 'new', 'items': [{'item_id': '2'}]},
    )
    ref = collector.db.reference('s', 'CATALOG')
    assert ref['snapshot_id'] == current_sid
    assert ref['semantic_version'] == '3.5.0'
    assert [e['event_type'] for e in events] == ['BASELINE_CREATED']
    assert events[0]['event_reason'] == 'INCOMPATIBLE_REFERENCE_SEMANTICS_NEW_BASELINE'
    collector.close()
