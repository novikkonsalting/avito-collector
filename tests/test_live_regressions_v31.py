from avito_collector.enums import ObservationState, ReviewIdentityQuality
from avito_collector.extractors.catalog import _looks_like_item_url
from avito_collector.extractors.reviews import _parse_semantic_review_payload
from avito_collector.extractors.seller import _regex_unique_int, _regex_unique_rating, _regex_unique_text


def test_support_article_is_never_catalog_item():
    assert not _looks_like_item_url('https://support.avito.ru/articles/200026938')
    assert not _looks_like_item_url('https://www.avito.ru/brands/i355607882/')
    assert _looks_like_item_url('https://www.avito.ru/moskva/bytovaya_tehnika/stiralnaya_mashina_8071260004')


def test_storefront_active_tab_count_is_known():
    body = 'Активные\n5\nЗавершённые\n0\nОтзывы\n5,0\n7 отзывов'
    obs = _regex_unique_int(
        body,
        (r'(?:^|\n)\s*Активные\s*([\d\s\u00a0]+)(?:\s|$)',),
        'seller_page_text_items_count',
    )
    assert obs.state == ObservationState.KNOWN
    assert obs.value == 5


def test_storefront_rating_and_member_since_text_fallbacks():
    body = 'ТЕХНО-SALE\n5,0\n7 отзывов\n43 подписчика\nНа Авито с августа 2023\nДанные подтверждены'
    rating = _regex_unique_rating(body, 'rating')
    member = _regex_unique_text(body, (r'(На\s+Авито\s+с\s+[^\n]+)',), 'member')
    assert rating.state == ObservationState.KNOWN and rating.value == 5.0
    assert member.state == ObservationState.KNOWN and member.value == 'На Авито с августа 2023'


def test_semantic_review_payload_keeps_review_and_seller_reply_separate():
    payload = {
        'text': (
            'Evgenii\n28 ноября 2023 · Покупатель\n'
            'Сделка состоялась · Матрас новый. Бесплатная доставка\n'
            'Всё хорошо. Матрас отличный, привезли быстро.\n'
            'ТЕХНО-SALE. Бытовая техника проверенная временем.\n'
            '23 ноября 2023\nСпасибо за покупку! Желаем Вам здоровья.'
        ),
        'anchors': [],
        'labels': ['5 из 5'],
        'native_id': None,
        'unrated': False,
    }
    review = _parse_semantic_review_payload(
        payload,
        0,
        'https://www.avito.ru/brands/i355607882/',
        seller_name='ТЕХНО-SALE. Бытовая техника проверенная временем.',
    )
    assert review is not None
    assert review.author_display_name.value == 'Evgenii'
    assert review.rating.value == 5.0
    assert 'Матрас отличный' in review.review_text.value
    assert 'Спасибо за покупку' in review.seller_reply.value
    assert review.identity_quality == ReviewIdentityQuality.SYNTHETIC_UNIQUE


def test_unrated_review_is_explicitly_not_applicable_not_zero():
    payload = {
        'text': 'AnP\nсегодня · Покупатель\nНе договорились · Холодильники б/у\nИнтересные варианты',
        'anchors': [],
        'labels': [],
        'native_id': None,
        'unrated': True,
    }
    review = _parse_semantic_review_payload(payload, 2, 'https://www.avito.ru/brands/i355607882/')
    assert review is not None
    assert review.rating.state == ObservationState.NOT_APPLICABLE
    assert review.rating.value is None
