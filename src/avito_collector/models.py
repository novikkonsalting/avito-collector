from __future__ import annotations

from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from typing import Any

from .enums import (
    CommercialState,
    Contour,
    ContourState,
    ObservationState,
    PriceType,
    ReviewIdentityQuality,
    StopReason,
)


def utcnow_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


@dataclass
class ObservedValue:
    state: ObservationState
    value: Any = None
    source: str | None = None
    evidence: str | None = None
    confidence: str = "NORMAL"

    def to_dict(self) -> dict:
        return {
            "state": self.state.value,
            "value": self.value,
            "source": self.source,
            "evidence": self.evidence,
            "confidence": self.confidence,
        }

    @classmethod
    def from_dict(cls, data: dict | None) -> "ObservedValue":
        data = data or {}
        return cls(
            ObservationState(data.get("state", ObservationState.UNKNOWN.value)),
            data.get("value"),
            data.get("source"),
            data.get("evidence"),
            data.get("confidence", "NORMAL"),
        )


@dataclass
class PriceObservation:
    price_type: PriceType = PriceType.UNKNOWN
    price_value: int | None = None
    price_text: str | None = None
    source: str | None = None

    def to_dict(self) -> dict:
        result = asdict(self)
        result["price_type"] = self.price_type.value
        return result

    @classmethod
    def from_dict(cls, data: dict | None) -> "PriceObservation":
        data = data or {}
        return cls(
            PriceType(data.get("price_type", PriceType.UNKNOWN.value)),
            data.get("price_value"),
            data.get("price_text"),
            data.get("source"),
        )


@dataclass
class CatalogItem:
    item_id: str
    item_url: str
    title: str | None = None
    position_first_seen: int | None = None
    price: PriceObservation = field(default_factory=PriceObservation)
    location: ObservedValue = field(default_factory=lambda: ObservedValue(ObservationState.UNKNOWN))
    published_text: ObservedValue = field(default_factory=lambda: ObservedValue(ObservationState.UNKNOWN))
    published_at: ObservedValue = field(default_factory=lambda: ObservedValue(ObservationState.UNKNOWN))
    short_description: ObservedValue = field(default_factory=lambda: ObservedValue(ObservationState.UNKNOWN))
    delivery_state: CommercialState = CommercialState.UNKNOWN
    warranty_state: CommercialState = CommercialState.UNKNOWN
    installment_state: CommercialState = CommercialState.UNKNOWN
    promoted_state: CommercialState = CommercialState.UNKNOWN
    cover_url: ObservedValue = field(default_factory=lambda: ObservedValue(ObservationState.UNKNOWN))
    cover_hash: str | None = None
    cover_hash_method: str | None = None
    listing_screenshot: str | None = None
    # NATIVE: data-item-id; URL_ID: stable numeric ID extracted from URL; URL_FALLBACK: hash of URL path.
    identity_quality: str = "UNKNOWN"

    def to_dict(self) -> dict:
        result = asdict(self)
        result["price"] = self.price.to_dict()
        for key in ["location", "published_text", "published_at", "short_description", "cover_url"]:
            result[key] = getattr(self, key).to_dict()
        for key in ["delivery_state", "warranty_state", "installment_state", "promoted_state"]:
            result[key] = getattr(self, key).value
        return result

    @classmethod
    def from_dict(cls, data: dict) -> "CatalogItem":
        item = cls(
            item_id=str(data["item_id"]),
            item_url=data["item_url"],
            title=data.get("title"),
            position_first_seen=data.get("position_first_seen"),
            price=PriceObservation.from_dict(data.get("price")),
            location=ObservedValue.from_dict(data.get("location")),
            published_text=ObservedValue.from_dict(data.get("published_text")),
            published_at=ObservedValue.from_dict(data.get("published_at")),
            short_description=ObservedValue.from_dict(data.get("short_description")),
            delivery_state=CommercialState(data.get("delivery_state", CommercialState.UNKNOWN.value)),
            warranty_state=CommercialState(data.get("warranty_state", CommercialState.UNKNOWN.value)),
            installment_state=CommercialState(data.get("installment_state", CommercialState.UNKNOWN.value)),
            promoted_state=CommercialState(data.get("promoted_state", CommercialState.UNKNOWN.value)),
            cover_url=ObservedValue.from_dict(data.get("cover_url")),
            cover_hash=data.get("cover_hash"),
            cover_hash_method=data.get("cover_hash_method"),
            listing_screenshot=data.get("listing_screenshot"),
            identity_quality=data.get("identity_quality", "UNKNOWN"),
        )
        return item


@dataclass
class DetailedItem:
    item_id: str
    item_url: str
    title: str | None
    price: PriceObservation
    description_full: ObservedValue
    characteristics: ObservedValue
    commercial_terms_text: ObservedValue
    photo_count_total: ObservedValue
    gallery_state: ObservationState
    photos_downloaded: int = 0
    captured_at: str = field(default_factory=utcnow_iso)
    evidence_files: list[str] = field(default_factory=list)
    gallery_files: list[str] = field(default_factory=list)
    gallery_urls: list[str] = field(default_factory=list)
    item_screenshot: str | None = None
    cover_file: str | None = None

    def to_dict(self) -> dict:
        result = asdict(self)
        result["price"] = self.price.to_dict()
        for key in ["description_full", "characteristics", "commercial_terms_text", "photo_count_total"]:
            result[key] = getattr(self, key).to_dict()
        result["gallery_state"] = self.gallery_state.value
        return result

    @classmethod
    def from_dict(cls, data: dict) -> "DetailedItem":
        return cls(
            item_id=str(data["item_id"]),
            item_url=data["item_url"],
            title=data.get("title"),
            price=PriceObservation.from_dict(data.get("price")),
            description_full=ObservedValue.from_dict(data.get("description_full")),
            characteristics=ObservedValue.from_dict(data.get("characteristics")),
            commercial_terms_text=ObservedValue.from_dict(data.get("commercial_terms_text")),
            photo_count_total=ObservedValue.from_dict(data.get("photo_count_total")),
            gallery_state=ObservationState(data.get("gallery_state", ObservationState.UNKNOWN.value)),
            photos_downloaded=int(data.get("photos_downloaded", 0)),
            captured_at=data.get("captured_at") or utcnow_iso(),
            evidence_files=list(data.get("evidence_files", [])),
            gallery_files=list(data.get("gallery_files", [])),
            gallery_urls=list(data.get("gallery_urls", [])),
            item_screenshot=data.get("item_screenshot"),
            cover_file=data.get("cover_file"),
        )


@dataclass
class Review:
    review_key: str
    identity_quality: ReviewIdentityQuality
    native_review_id: str | None = None
    rating: ObservedValue = field(default_factory=lambda: ObservedValue(ObservationState.UNKNOWN))
    review_date: ObservedValue = field(default_factory=lambda: ObservedValue(ObservationState.UNKNOWN))
    review_text: ObservedValue = field(default_factory=lambda: ObservedValue(ObservationState.UNKNOWN))
    author_display_name: ObservedValue = field(default_factory=lambda: ObservedValue(ObservationState.UNKNOWN))
    item_title: ObservedValue = field(default_factory=lambda: ObservedValue(ObservationState.UNKNOWN))
    item_url: ObservedValue = field(default_factory=lambda: ObservedValue(ObservationState.UNKNOWN))
    item_id: ObservedValue = field(default_factory=lambda: ObservedValue(ObservationState.UNKNOWN))
    seller_reply: ObservedValue = field(default_factory=lambda: ObservedValue(ObservationState.UNKNOWN))
    seller_reply_date: ObservedValue = field(default_factory=lambda: ObservedValue(ObservationState.UNKNOWN))
    deal_status: ObservedValue = field(default_factory=lambda: ObservedValue(ObservationState.UNKNOWN))
    helpful_count: ObservedValue = field(default_factory=lambda: ObservedValue(ObservationState.UNKNOWN))
    screenshot: str | None = None

    def to_dict(self) -> dict:
        result = asdict(self)
        result["identity_quality"] = self.identity_quality.value
        for key, value in self.__dict__.items():
            if isinstance(value, ObservedValue):
                result[key] = value.to_dict()
        return result

    @classmethod
    def from_dict(cls, data: dict) -> "Review":
        review = cls(
            review_key=data["review_key"],
            identity_quality=ReviewIdentityQuality(data.get("identity_quality", ReviewIdentityQuality.AMBIGUOUS.value)),
            native_review_id=data.get("native_review_id"),
            screenshot=data.get("screenshot"),
        )
        for key in [
            "rating",
            "review_date",
            "review_text",
            "author_display_name",
            "item_title",
            "item_url",
            "item_id",
            "seller_reply",
            "seller_reply_date",
            "deal_status",
            "helpful_count",
        ]:
            setattr(review, key, ObservedValue.from_dict(data.get(key)))
        return review


@dataclass
class ContourQuality:
    contour: Contour
    requested: bool
    state: ContourState
    history_eligible: bool = False
    history_reason: str = "NOT_EVALUATED"
    expected_count: int | None = None
    expected_count_state: ObservationState = ObservationState.UNKNOWN
    expected_count_source: str | None = None
    collected_unique_count: int = 0
    parsed_count: int = 0
    failed_count: int = 0
    coverage_pct: float | None = None
    stop_reason: StopReason | None = None
    completion_evidence: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    structural_ambiguity: bool = False
    access_issue: bool = False
    temporal_coherent: bool = True
    semantic_version: str = "3.5.0"
    diagnostics: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict:
        result = asdict(self)
        for key in ["contour", "state", "expected_count_state", "stop_reason"]:
            value = getattr(self, key)
            result[key] = value.value if value is not None else None
        return result

    @classmethod
    def from_dict(cls, data: dict) -> "ContourQuality":
        return cls(
            contour=Contour(data["contour"]),
            requested=bool(data.get("requested")),
            state=ContourState(data.get("state", ContourState.UNKNOWN.value)),
            history_eligible=bool(data.get("history_eligible")),
            history_reason=data.get("history_reason", "NOT_EVALUATED"),
            expected_count=data.get("expected_count"),
            expected_count_state=ObservationState(data.get("expected_count_state", ObservationState.UNKNOWN.value)),
            expected_count_source=data.get("expected_count_source"),
            collected_unique_count=int(data.get("collected_unique_count", 0)),
            parsed_count=int(data.get("parsed_count", 0)),
            failed_count=int(data.get("failed_count", 0)),
            coverage_pct=data.get("coverage_pct"),
            stop_reason=StopReason(data["stop_reason"]) if data.get("stop_reason") else None,
            completion_evidence=list(data.get("completion_evidence", [])),
            warnings=list(data.get("warnings", [])),
            structural_ambiguity=bool(data.get("structural_ambiguity")),
            access_issue=bool(data.get("access_issue")),
            temporal_coherent=bool(data.get("temporal_coherent", True)),
            semantic_version=data.get("semantic_version", "3.5.0"),
            diagnostics=dict(data.get("diagnostics") or {}),
        )


@dataclass
class SellerProfile:
    seller_key: str
    seller_url: str
    seller_id: ObservedValue
    seller_name: ObservedValue
    rating: ObservedValue
    reviews_displayed: ObservedValue
    active_items_displayed: ObservedValue
    followers_count: ObservedValue
    member_since: ObservedValue
    verification_status: ObservedValue
    response_time: ObservedValue
    profile_description: ObservedValue
    address: ObservedValue
    working_hours: ObservedValue
    delivery_info: ObservedValue
    payment_info: ObservedValue
    identity_quality: str = "LOW"
    captured_at: str = field(default_factory=utcnow_iso)

    def to_dict(self) -> dict:
        result = asdict(self)
        for key, value in self.__dict__.items():
            if isinstance(value, ObservedValue):
                result[key] = value.to_dict()
        return result

    @classmethod
    def from_dict(cls, data: dict) -> "SellerProfile":
        return cls(
            seller_key=data["seller_key"],
            seller_url=data["seller_url"],
            seller_id=ObservedValue.from_dict(data.get("seller_id")),
            seller_name=ObservedValue.from_dict(data.get("seller_name")),
            rating=ObservedValue.from_dict(data.get("rating")),
            reviews_displayed=ObservedValue.from_dict(data.get("reviews_displayed")),
            active_items_displayed=ObservedValue.from_dict(data.get("active_items_displayed")),
            followers_count=ObservedValue.from_dict(data.get("followers_count")),
            member_since=ObservedValue.from_dict(data.get("member_since")),
            verification_status=ObservedValue.from_dict(data.get("verification_status")),
            response_time=ObservedValue.from_dict(data.get("response_time")),
            profile_description=ObservedValue.from_dict(data.get("profile_description")),
            address=ObservedValue.from_dict(data.get("address")),
            working_hours=ObservedValue.from_dict(data.get("working_hours")),
            delivery_info=ObservedValue.from_dict(data.get("delivery_info")),
            payment_info=ObservedValue.from_dict(data.get("payment_info")),
            identity_quality=data.get("identity_quality", "LOW"),
            captured_at=data.get("captured_at") or utcnow_iso(),
        )
