"""Regressions for the structured page-state source.

The mappings are written against the published schema.org vocabulary, so they are testable
without access to any particular live site. What these tests pin down is the part that matters
for this project's safety invariants: an ambiguous document must yield UNKNOWN rather than a
plausible guess, and nothing here may manufacture completeness or absence.
"""

from __future__ import annotations

import json

from avito_collector.enums import ObservationState, PriceType, ReviewIdentityQuality
from avito_collector.identity import review_identity
from avito_collector.models import ObservedValue
from avito_collector.state import (
    PageState,
    clean_text,
    coerce_int,
    coerce_number,
    collect_page_state,
    fill_unknown,
    flatten_json_ld,
    item_signals,
    node_types,
    parse_captured_state,
    rating_value,
    review_signals,
    seller_signals,
    structural_fingerprint,
)


def _state(*documents) -> PageState:
    return parse_captured_state({"json_ld": [json.dumps(d) for d in documents]})


# ---------------------------------------------------------------------------------------
# Document navigation
# ---------------------------------------------------------------------------------------


def test_flatten_handles_single_node_array_and_graph():
    single = flatten_json_ld({"@type": "Product", "name": "A"})
    array = flatten_json_ld([{"@type": "Product", "name": "A"}, {"@type": "Offer"}])
    graph = flatten_json_ld({"@graph": [{"@type": "Product"}, {"@type": "Organization"}]})

    assert len(single) == 1
    assert len(array) == 2
    assert {t for n in graph for t in node_types(n)} == {"Product", "Organization"}


def test_flatten_reaches_reviews_nested_inside_their_subject():
    """A Review is normally published inside the Product or Organization it describes."""
    state = _state(
        {
            "@type": "Organization",
            "name": "Seller",
            "review": [
                {"@type": "Review", "reviewBody": "good"},
                {"@type": "Review", "reviewBody": "bad"},
            ],
        }
    )
    assert len([n for n in state.json_ld if "Review" in node_types(n)]) == 2


def test_node_types_accepts_string_list_and_bare_type_key():
    assert node_types({"@type": "Product"}) == ["Product"]
    assert node_types({"@type": ["Product", "Offer"]}) == ["Product", "Offer"]
    assert node_types({"type": "Review"}) == ["Review"]
    assert node_types({"@type": 5}) == []
    assert node_types("not a node") == []


def test_unparseable_documents_are_noted_not_raised():
    state = parse_captured_state({"json_ld": ["{not json", '{"@type":"Product"}']})
    assert any(n.startswith("json_ld_unparseable") for n in state.notes)
    assert len(state.json_ld) == 1


def test_capture_failure_yields_empty_state_rather_than_breaking_a_contour():
    class _ExplodingPage:
        url = "https://www.avito.ru/brands/test"

        def evaluate(self, *_a, **_k):
            raise RuntimeError("execution context destroyed")

    state = collect_page_state(_ExplodingPage())
    assert state.available is False
    assert any(n.startswith("capture_failed") for n in state.notes)


# ---------------------------------------------------------------------------------------
# Value validation
# ---------------------------------------------------------------------------------------


def test_rating_on_the_standard_five_point_scale_is_accepted():
    assert rating_value({"ratingValue": 4.8}) == 4.8
    assert rating_value({"ratingValue": "4,8"}) == 4.8
    assert rating_value({"ratingValue": 5, "bestRating": 5}) == 5.0


def test_rating_on_a_different_scale_is_not_rescaled_into_a_guess():
    """8/10 is not 4/5 worth of evidence; an unfamiliar scale stays UNKNOWN."""
    assert rating_value({"ratingValue": 8, "bestRating": 10}) is None
    assert rating_value({"ratingValue": 80, "bestRating": 100}) is None


def test_rating_outside_the_declared_scale_is_rejected():
    assert rating_value({"ratingValue": 7}) is None
    assert rating_value({"ratingValue": -1}) is None
    assert rating_value({"ratingValue": "отлично"}) is None
    assert rating_value(None) is None


def test_counts_reject_anything_that_is_not_a_plain_whole_number():
    assert coerce_int(373) == 373
    assert coerce_int("373") == 373
    assert coerce_int("4 422") == 4422
    assert coerce_int(12.0) == 12
    assert coerce_int(12.5) is None
    assert coerce_int(-3) is None
    assert coerce_int(True) is None
    assert coerce_int("373 отзыва") is None
    assert coerce_number("1 299,50") == 1299.5


def test_clean_text_normalises_and_bounds():
    assert clean_text("  a  b\n c ") == "a b c"
    assert clean_text("") is None
    assert clean_text(None) is None
    assert len(clean_text("x" * 99_999)) == 4_000


# ---------------------------------------------------------------------------------------
# Seller mapping
# ---------------------------------------------------------------------------------------


def test_seller_signals_read_name_rating_and_displayed_count():
    state = _state(
        {
            "@type": "Organization",
            "name": "МегаСток- Лидер на рынке",
            "aggregateRating": {"@type": "AggregateRating", "ratingValue": "4.8", "reviewCount": 373},
        }
    )
    signals = seller_signals(state)

    assert signals["seller_name"].value == "МегаСток- Лидер на рынке"
    assert signals["rating"].value == 4.8
    assert signals["reviews_displayed"].value == 373
    assert all(v.state == ObservationState.KNOWN for v in signals.values())
    assert all(v.source == "structured_json_ld" for v in signals.values())


def test_two_seller_nodes_make_attribution_ambiguous_so_nothing_is_claimed():
    state = _state(
        {"@type": "Organization", "name": "Marketplace"},
        {"@type": "Store", "name": "Storefront"},
    )
    assert seller_signals(state) == {}


def test_seller_without_structured_rating_yields_no_rating_signal():
    state = _state({"@type": "Organization", "name": "Seller"})
    signals = seller_signals(state)
    assert "seller_name" in signals
    assert "rating" not in signals
    assert "reviews_displayed" not in signals


def test_seller_signals_are_empty_when_the_page_publishes_nothing():
    assert seller_signals(PageState()) == {}


# ---------------------------------------------------------------------------------------
# Item mapping
# ---------------------------------------------------------------------------------------


def _product(**overrides):
    node = {"@type": "Product", "name": "Холодильник", "description": "Описание"}
    node.update(overrides)
    return node


def test_item_signals_read_title_description_and_single_price():
    state = _state(_product(offers={"@type": "Offer", "price": "12500", "priceCurrency": "RUB"}))
    signals = item_signals(state)

    assert signals["title"].value == "Холодильник"
    assert signals["description_full"].value == "Описание"
    assert signals["price"].price_type == PriceType.NORMAL
    assert signals["price"].price_value == 12500


def test_price_range_is_not_a_price_for_this_item():
    state = _state(
        _product(offers={"@type": "AggregateOffer", "lowPrice": 100, "highPrice": 900, "price": 100})
    )
    assert "price" not in item_signals(state)


def test_several_offers_leave_the_price_unknown():
    state = _state(
        _product(
            offers=[
                {"@type": "Offer", "price": 100, "priceCurrency": "RUB"},
                {"@type": "Offer", "price": 200, "priceCurrency": "RUB"},
            ]
        )
    )
    assert "price" not in item_signals(state)


def test_foreign_currency_and_non_integer_prices_are_rejected():
    usd = _state(_product(offers={"@type": "Offer", "price": 100, "priceCurrency": "USD"}))
    kopecks = _state(_product(offers={"@type": "Offer", "price": 99.99, "priceCurrency": "RUB"}))
    assert "price" not in item_signals(usd)
    assert "price" not in item_signals(kopecks)


def test_zero_price_is_left_to_the_page_wording_rather_than_called_free():
    """FREE is a real Avito state, but a bare 0 in a document does not prove 'Даром'."""
    state = _state(_product(offers={"@type": "Offer", "price": 0, "priceCurrency": "RUB"}))
    assert "price" not in item_signals(state)


def test_gallery_urls_are_identity_not_a_photo_total():
    state = _state(_product(image=["https://img/1.jpg", "https://img/2.jpg"]))
    signals = item_signals(state)
    assert signals["gallery_urls"] == ["https://img/1.jpg", "https://img/2.jpg"]
    # Counting the listed images would be exactly the "download count as total" mistake the
    # collector already refuses to make.
    assert "photo_count_total" not in signals


def test_two_products_on_one_page_make_item_attribution_ambiguous():
    state = _state(_product(name="A"), _product(name="B"))
    assert item_signals(state) == {}


# ---------------------------------------------------------------------------------------
# Review mapping
# ---------------------------------------------------------------------------------------


def test_review_rating_comes_from_the_document_not_from_painted_stars():
    state = _state(
        {
            "@type": "Review",
            "author": {"@type": "Person", "name": "Иван"},
            "datePublished": "2026-03-04",
            "reviewRating": {"@type": "Rating", "ratingValue": 3},
            "reviewBody": "Средне",
        }
    )
    (record,) = review_signals(state)
    assert record["rating"] == 3.0
    assert record["author"] == "Иван"
    assert record["text"] == "Средне"


def test_review_key_matches_the_collectors_own_identity_rules():
    """A structured review and a crawled review must agree on identity, or not join at all."""
    state = _state(
        {
            "@type": "Review",
            "author": {"name": "Иван"},
            "datePublished": "2026-03-04",
            "reviewRating": {"ratingValue": 5},
        }
    )
    (record,) = review_signals(state)
    expected_key, expected_quality = review_identity(None, "Иван", "2026-03-04", None)

    assert record["review_key"] == expected_key
    assert record["identity_quality"] == expected_quality == ReviewIdentityQuality.SYNTHETIC_UNIQUE


def test_review_without_a_rating_or_body_is_not_worth_joining():
    state = _state({"@type": "Review", "author": {"name": "Иван"}})
    assert review_signals(state) == []


def test_bare_author_string_is_accepted():
    state = _state(
        {"@type": "Review", "author": "Иван", "reviewRating": {"ratingValue": 4}}
    )
    (record,) = review_signals(state)
    assert record["author"] == "Иван"
    assert record["rating"] == 4.0


# ---------------------------------------------------------------------------------------
# Fill policy
# ---------------------------------------------------------------------------------------


def test_structured_value_fills_an_unknown_observation():
    current = ObservedValue(ObservationState.UNKNOWN, None, "dom_miss")
    candidate = ObservedValue(ObservationState.KNOWN, 4.8, "structured_json_ld")

    result = fill_unknown(current, candidate, field="rating")

    assert result.state == ObservationState.KNOWN
    assert result.value == 4.8
    assert result.source == "structured_json_ld"


def test_structured_value_never_overwrites_an_existing_observation():
    current = ObservedValue(ObservationState.KNOWN, 4.9, "seller_header_rating")
    candidate = ObservedValue(ObservationState.KNOWN, 4.8, "structured_json_ld")
    disagreements: list[str] = []

    result = fill_unknown(current, candidate, field="rating", disagreements=disagreements)

    assert result.value == 4.9
    assert result.source == "seller_header_rating"
    assert disagreements == ["rating:dom=4.9;json_ld=4.8"]


def test_agreement_is_not_recorded_as_a_disagreement():
    current = ObservedValue(ObservationState.KNOWN, 4.8, "seller_header_rating")
    candidate = ObservedValue(ObservationState.KNOWN, 4.8, "structured_json_ld")
    disagreements: list[str] = []

    fill_unknown(current, candidate, field="rating", disagreements=disagreements)

    assert disagreements == []


def test_absent_confirmed_is_never_produced_by_a_missing_key():
    """A key missing from a document is not evidence that the value is absent."""
    current = ObservedValue(ObservationState.UNKNOWN, None, "dom_miss")
    assert fill_unknown(current, None, field="rating").state == ObservationState.UNKNOWN

    state = _state({"@type": "Organization", "name": "Seller"})
    for signal in seller_signals(state).values():
        assert signal.state != ObservationState.ABSENT_CONFIRMED


# ---------------------------------------------------------------------------------------
# Fingerprints
# ---------------------------------------------------------------------------------------


def test_fingerprint_describes_shape_and_never_leaks_values():
    payload = {
        "seller": {"name": "SECRET-NAME", "rating": 4.8, "phone": "SECRET-PHONE"},
        "items": [{"id": "SECRET-ID"}, {"id": "other"}],
    }
    printed = "\n".join(structural_fingerprint(payload))

    assert "seller.name: str" in printed
    assert "seller.rating: float" in printed
    assert "items[]: array(2)" in printed
    for secret in ("SECRET-NAME", "SECRET-PHONE", "SECRET-ID", "4.8"):
        assert secret not in printed


def test_fingerprint_is_bounded_on_hostile_input():
    wide = {f"key_{i}": i for i in range(5_000)}
    deep: dict = {}
    cursor = deep
    for i in range(50):
        cursor["next"] = {}
        cursor = cursor["next"]

    assert len(structural_fingerprint(wide)) <= 200
    assert len(structural_fingerprint(deep)) <= 200


def test_diagnostics_are_bounded_and_value_free():
    state = _state(
        {
            "@type": "Organization",
            "name": "SECRET-NAME",
            "aggregateRating": {"@type": "AggregateRating", "ratingValue": 4.8},
        }
    )
    diagnostics = state.diagnostics()

    assert diagnostics["json_ld_nodes"] >= 1
    assert "Organization" in diagnostics["json_ld_types"]
    assert "SECRET-NAME" not in json.dumps(diagnostics, ensure_ascii=False)


def test_state_globals_are_recorded_by_shape_for_a_later_real_mapping():
    """The site-specific blob shape is captured so real mappings can be written from evidence."""
    state = parse_captured_state(
        {"globals": [{"name": "__initialData__", "shape": "object{seller,items,reviews}"}]}
    )
    assert state.diagnostics()["state_globals"] == ["__initialData__"]


# ---------------------------------------------------------------------------------------
# Integration with the PROFILE contour
# ---------------------------------------------------------------------------------------


def _profile(**overrides):
    from avito_collector.models import SellerProfile

    def obs(value, confidence="HIGH", source="dom"):
        if value is None:
            return ObservedValue(ObservationState.UNKNOWN, None, "dom_miss")
        return ObservedValue(ObservationState.KNOWN, value, source, None, confidence)

    fields = {
        "seller_name": obs("Seller"),
        "rating": obs(4.9),
        "reviews_displayed": obs(373),
        "active_items_displayed": obs(149),
        "followers_count": obs(4422),
        "member_since": obs("февраль 2014"),
        "verification_status": obs("Данные подтверждены"),
        "response_time": obs("Отвечает за час"),
        "profile_description": obs("О продавце"),
        "address": obs("Москва"),
        "working_hours": obs("9-18"),
        "delivery_info": obs("Есть"),
        "payment_info": obs("Карта"),
    }
    fields.update({k: obs(v) if not isinstance(v, ObservedValue) else v for k, v in overrides.items()})
    return SellerProfile(
        seller_key="sk",
        seller_url="https://www.avito.ru/brands/test",
        seller_id=obs("0c8c925a"),
        identity_quality="HIGH",
        **fields,
    )


def test_structured_fill_supplies_a_rating_the_dom_missed():
    from avito_collector.extractors.seller import apply_structured_signals

    profile = _profile(rating=None)
    state = _state(
        {
            "@type": "Organization",
            "name": "Seller",
            "aggregateRating": {"ratingValue": 4.8, "reviewCount": 373},
        }
    )

    conflicts = apply_structured_signals(profile, state)

    assert profile.rating.state == ObservationState.KNOWN
    assert profile.rating.value == 4.8
    assert profile.rating.source == "structured_json_ld"
    assert conflicts == []


def test_structured_fill_can_never_grant_profile_history_authority():
    """The safety property of this whole layer.

    An unverified structured source may hand the user a value to read. It may not turn a
    contour that failed to observe a critical field into an authoritative reference, because a
    wrong rating promoted to reference would emit a false RATING_CHANGED on the next run.
    """
    from avito_collector.extractors.seller import apply_structured_signals
    from avito_collector.enums import ContourState
    from avito_collector.orchestrator import _profile_quality

    profile = _profile(rating=None)
    before = _profile_quality(profile)
    assert before.state == ContourState.PARTIAL
    assert before.history_eligible is False

    apply_structured_signals(
        profile,
        _state({"@type": "Organization", "name": "Seller", "aggregateRating": {"ratingValue": 4.8}}),
    )
    after = _profile_quality(profile)

    assert profile.rating.value == 4.8          # the user gains the value
    assert after.state == ContourState.PARTIAL  # and the contour gains no authority
    assert after.history_eligible is False
    assert "rating" in after.diagnostics["weak_critical_fields"]


def test_a_fully_observed_profile_is_unchanged_by_structured_state():
    from avito_collector.extractors.seller import apply_structured_signals
    from avito_collector.enums import ContourState
    from avito_collector.orchestrator import _profile_quality

    profile = _profile()
    baseline = _profile_quality(profile)
    assert baseline.state == ContourState.COMPLETE
    assert baseline.history_eligible is True

    apply_structured_signals(
        profile,
        _state({"@type": "Organization", "name": "Other", "aggregateRating": {"ratingValue": 1.0}}),
    )
    after = _profile_quality(profile)

    assert profile.rating.value == 4.9
    assert profile.seller_name.value == "Seller"
    assert after.state == ContourState.COMPLETE
    assert after.history_eligible is True


def test_disagreement_between_dom_and_document_is_reported_not_resolved():
    from avito_collector.extractors.seller import apply_structured_signals

    profile = _profile()
    conflicts = apply_structured_signals(
        profile,
        _state({"@type": "Organization", "name": "Seller", "aggregateRating": {"ratingValue": 1.0}}),
    )

    assert conflicts == ["rating:dom=4.9;json_ld=1.0"]
    assert profile.rating.value == 4.9


def test_a_page_without_structured_state_changes_nothing():
    from avito_collector.extractors.seller import apply_structured_signals

    profile = _profile(rating=None)
    assert apply_structured_signals(profile, PageState()) == []
    assert profile.rating.state == ObservationState.UNKNOWN


def test_structured_observations_are_marked_low_confidence():
    from avito_collector.state import STRUCTURED_CONFIDENCE

    state = _state({"@type": "Organization", "name": "S", "aggregateRating": {"ratingValue": 4.8}})
    assert STRUCTURED_CONFIDENCE == "LOW"
    assert all(v.confidence == "LOW" for v in seller_signals(state).values())


def test_structured_diagnostics_survive_the_quality_json_export():
    """An export crash would land at the end of a long live run, which is the worst moment.

    quality.json is written from ContourQuality.to_dict(), so whatever the structured source
    puts into diagnostics has to be plain JSON all the way down.
    """
    from avito_collector.orchestrator import _profile_quality

    profile = _profile()
    state = parse_captured_state(
        {
            "json_ld": ['{"@type":"Organization","name":"S","aggregateRating":{"ratingValue":4.8}}'],
            "next_data": '{"props":{"seller":{"id":"a"}}}',
            "globals": [{"name": "__initialData__", "shape": "object{seller,items}"}],
            "notes": ["total_budget_exhausted"],
        }
    )
    quality = _profile_quality(profile)
    quality.diagnostics["structured_state"] = state.diagnostics()
    quality.diagnostics["structured_disagreements"] = ["rating:dom=4.9;json_ld=4.8"]

    restored = json.loads(json.dumps({"contours": {"PROFILE": quality.to_dict()}}, ensure_ascii=False))
    structured = restored["contours"]["PROFILE"]["diagnostics"]["structured_state"]

    assert structured["json_ld_types"] == {"Organization": 1}
    assert structured["state_globals"] == ["__initialData__"]
    assert structured["capture_notes"] == ["total_budget_exhausted"]
