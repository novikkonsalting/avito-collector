from __future__ import annotations

import hashlib
import re
import unicodedata
from urllib.parse import urlsplit, urlunsplit

from .enums import ReviewIdentityQuality


def canonical_url(url: str) -> str:
    s = urlsplit(url)
    return urlunsplit((s.scheme.lower(), s.netloc.lower(), s.path.rstrip("/"), "", ""))


def stable_item_identity(url: str, native: str | None = None) -> tuple[str, str]:
    if native and str(native).isdigit():
        return str(native), "NATIVE"
    # Avito listing URLs expose a stable numeric ID after an underscore. Unknown shapes are
    # hashed only for storage and are not considered sufficiently stable for continuity.
    match = re.search(r"(?:_|/)(\d{6,})(?:\?|$|/)", url)
    if match:
        return match.group(1), "URL_ID"
    return hashlib.sha256(canonical_url(url).encode()).hexdigest()[:20], "URL_FALLBACK"


def stable_item_id(url: str, native: str | None = None) -> str:
    return stable_item_identity(url, native)[0]


def _norm_identity_part(value: str | None) -> str:
    if not value:
        return ""
    value = unicodedata.normalize("NFKC", str(value)).replace("\u00a0", " ")
    value = re.sub(r"\s+", " ", value).strip().casefold()
    return value


def review_identity(
    native_id: str | None,
    author: str | None,
    date: str | None,
    item_id: str | None,
    ordinal_hint: int | None = None,
):
    """Return a continuity-safe review identity.

    Mutable review text and seller reply are intentionally never used.  For sufficiently
    specific public metadata we produce a synthetic continuity identity.  When the metadata is
    weak, the key is still deterministic *without* an iteration/DOM ordinal; this prevents the
    same ambiguous review from multiplying on every lazy-scroll pass.  AMBIGUOUS identities are
    stored but history continuity remains disabled by the history layer.

    ``ordinal_hint`` is retained for backwards API compatibility but is deliberately ignored.
    """
    if native_id:
        return str(native_id), ReviewIdentityQuality.NATIVE

    author_n = _norm_identity_part(author)
    date_n = _norm_identity_part(date)
    item_n = _norm_identity_part(item_id)
    parts = [author_n, date_n, item_n]
    present = sum(bool(x) for x in parts)
    base = "|".join(parts)

    # Two independent stable observations are sufficient for a synthetic identity.  Examples:
    # author+date, author+item, date+item.  This is deterministic across DOM rescans.
    if present >= 2:
        return (
            "syn_" + hashlib.sha256(base.encode("utf-8")).hexdigest()[:24],
            ReviewIdentityQuality.SYNTHETIC_UNIQUE,
        )

    # Preserve one diagnostic observation for a weak identity instead of inventing a new key
    # per scan.  Distinct reviews that cannot be separated remain explicitly AMBIGUOUS.
    weak_base = base or "no-stable-review-fields"
    return (
        "amb_" + hashlib.sha256(weak_base.encode("utf-8")).hexdigest()[:24],
        ReviewIdentityQuality.AMBIGUOUS,
    )


def ambiguous_collision_key(base_key: str, ordinal: int) -> str:
    """Legacy helper retained for compatibility.

    v3.2 no longer uses collision proliferation in the crawler.  Callers outside the crawler can
    still request a deterministic diagnostic key when explicitly needed.
    """
    return "amb_" + hashlib.sha256(f"{base_key}|collision|{ordinal}".encode()).hexdigest()[:24]
