"""Structured page-state source.

Avito's rendered DOM is the weakest thing an extractor can depend on: class names, star
painting and tab markup change between deployments, and v3.4/v3.5 spent most of their
hardening budget chasing exactly that. A page's *serialized* state does not move nearly as
often, so where one is published this module reads it and hands the extractors structured
observations instead of DOM guesses.

Two kinds of serialized state exist, and they are treated very differently:

``application/ld+json``
    A published W3C/schema.org vocabulary. ``Review.reviewRating.ratingValue`` means one
    specific thing by specification, so the mappings below are written against the standard
    and are verifiable without access to any particular site.

Site-specific blobs (``window.__initialData__`` and friends)
    Their shape is a private implementation detail of whoever deployed the page. This module
    therefore does **not** guess at their contents. It records a bounded *structural*
    fingerprint — key paths, types and lengths, never values — so that a real run produces the
    evidence needed to write real mappings later. Fingerprints are diagnostics, never
    observations.

Authority rules, following ARCHITECTURE.md:

* A structured value may turn ``UNKNOWN`` into ``KNOWN``. It never overwrites a value the DOM
  already observed, and a disagreement is recorded rather than silently resolved.
* Structured state never proves completeness. A page may publish a promotional subset of
  reviews or items for search engines; ``expected_count``, ``COMPLETE`` and history
  eligibility are unaffected by anything in this module.
* A value that cannot be validated is simply not emitted. Nothing here ever produces
  ``ABSENT_CONFIRMED``, because a key missing from a document is not evidence of absence.
"""

from __future__ import annotations

import json
import logging
import re
from dataclasses import dataclass, field
from typing import Any

from .enums import ObservationState, PriceType
from .models import ObservedValue, PriceObservation

_logger = logging.getLogger("avito_collector")

# Bounded capture budget. A storefront page can carry megabytes of serialized state and none
# of it is worth persisting in full; the project keeps fingerprints, not payloads.
MAX_SCRIPTS = 20
MAX_SCRIPT_CHARS = 262_144
MAX_TOTAL_CHARS = 1_048_576
MAX_NODES = 400

# Fingerprint bounds.
MAX_FINGERPRINT_PATHS = 200
MAX_FINGERPRINT_DEPTH = 6

# Value bounds. Long free text is truncated rather than dropped, and the truncation is visible.
MAX_TEXT_CHARS = 4_000
MAX_DESCRIPTION_CHARS = 20_000

SOURCE_JSON_LD = "structured_json_ld"


# ---------------------------------------------------------------------------------------
# Capture
# ---------------------------------------------------------------------------------------

# Collects serialized state in one bounded round trip. Script text is returned verbatim for
# parsing in Python; ``window.__*`` globals are *not* returned, only a shallow shape summary,
# because those objects can be arbitrarily large and cyclic.
_CAPTURE_SCRIPT = r"""
(limits) => {
  const out = {json_ld: [], next_data: null, globals: [], notes: []};
  let total = 0;

  const take = (text) => {
    if (!text) return null;
    if (text.length > limits.maxScriptChars) {
      out.notes.push('script_too_large:' + text.length);
      return null;
    }
    if (total + text.length > limits.maxTotalChars) {
      out.notes.push('total_budget_exhausted');
      return null;
    }
    total += text.length;
    return text;
  };

  try {
    const nodes = Array.from(
      document.querySelectorAll('script[type="application/ld+json"]')
    ).slice(0, limits.maxScripts);
    for (const node of nodes) {
      const text = take(node.textContent || '');
      if (text) out.json_ld.push(text);
    }
  } catch (err) {
    out.notes.push('json_ld_query_failed');
  }

  try {
    const nextData = document.getElementById('__NEXT_DATA__');
    if (nextData) out.next_data = take(nextData.textContent || '');
  } catch (err) {
    out.notes.push('next_data_read_failed');
  }

  // Shape only. Names and types of serialized state containers, so the next real run reveals
  // which blob is worth writing a mapping against. No values leave the page.
  const shape = (value, depth) => {
    if (value === null) return 'null';
    if (Array.isArray(value)) {
      return depth <= 0 ? 'array(' + value.length + ')'
                        : 'array(' + value.length + ')[' + shape(value[0], depth - 1) + ']';
    }
    const kind = typeof value;
    if (kind !== 'object') return kind;
    let keys = [];
    try { keys = Object.keys(value).slice(0, 12); } catch (err) { return 'object(unreadable)'; }
    return depth <= 0 ? 'object(' + keys.length + ')' : 'object{' + keys.join(',') + '}';
  };

  try {
    const names = Object.getOwnPropertyNames(window)
      .filter((name) => /^__[A-Za-z0-9_]+__?$/.test(name))
      .slice(0, 32);
    for (const name of names) {
      let described = 'unreadable';
      try { described = shape(window[name], 2); } catch (err) { described = 'unreadable'; }
      out.globals.push({name: name, shape: described});
    }
  } catch (err) {
    out.notes.push('globals_scan_failed');
  }

  return out;
}
"""


@dataclass
class PageState:
    """Serialized state observed on one page."""

    json_ld: list[dict] = field(default_factory=list)
    next_data: dict | None = None
    globals: list[dict] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)

    @property
    def available(self) -> bool:
        return bool(self.json_ld or self.next_data)

    def diagnostics(self) -> dict:
        """Bounded, value-free description for quality.json."""
        types: dict[str, int] = {}
        for node in self.json_ld:
            for name in node_types(node):
                types[name] = types.get(name, 0) + 1
        data: dict[str, Any] = {
            "json_ld_nodes": len(self.json_ld),
            "json_ld_types": dict(sorted(types.items())[:40]),
            "next_data_present": self.next_data is not None,
            "state_globals": [g.get("name") for g in self.globals][:32],
        }
        if self.next_data is not None:
            data["next_data_shape"] = structural_fingerprint(self.next_data)
        if self.notes:
            data["capture_notes"] = self.notes[:20]
        return data


def collect_page_state(page) -> PageState:
    """Read serialized state from a live page. Never raises; an unreadable page yields empty state."""
    limits = {
        "maxScripts": MAX_SCRIPTS,
        "maxScriptChars": MAX_SCRIPT_CHARS,
        "maxTotalChars": MAX_TOTAL_CHARS,
    }
    try:
        raw = page.evaluate(_CAPTURE_SCRIPT, limits)
    except Exception as exc:  # A missing state source must never fail a contour.
        _logger.debug(
            "Structured page state could not be captured",
            extra={
                "category": "PARSER",
                "operation": "collect_page_state",
                "url": getattr(page, "url", None),
                "reason": f"{type(exc).__name__}: {exc}",
            },
        )
        return PageState(notes=[f"capture_failed:{type(exc).__name__}"])
    return parse_captured_state(raw)


def parse_captured_state(raw: dict | None) -> PageState:
    """Turn a raw capture payload into parsed, flattened state."""
    raw = raw or {}
    notes = list(raw.get("notes") or [])

    nodes: list[dict] = []
    for index, text in enumerate(raw.get("json_ld") or []):
        try:
            parsed = json.loads(text)
        except (ValueError, TypeError):
            notes.append(f"json_ld_unparseable:{index}")
            continue
        nodes.extend(flatten_json_ld(parsed))
        if len(nodes) >= MAX_NODES:
            notes.append("json_ld_node_budget_exhausted")
            nodes = nodes[:MAX_NODES]
            break

    next_data = None
    if raw.get("next_data"):
        try:
            next_data = json.loads(raw["next_data"])
        except (ValueError, TypeError):
            notes.append("next_data_unparseable")

    globals_ = [g for g in (raw.get("globals") or []) if isinstance(g, dict)][:32]
    return PageState(json_ld=nodes, next_data=next_data, globals=globals_, notes=notes)


# ---------------------------------------------------------------------------------------
# JSON-LD navigation
# ---------------------------------------------------------------------------------------


def flatten_json_ld(document: Any, _depth: int = 0) -> list[dict]:
    """Flatten a JSON-LD document into a list of typed nodes.

    Handles the three shapes a document may take: a single node, a top-level array, and a
    ``@graph`` container. Nested nodes reachable through known containment properties are
    included as well, because a ``Review`` is usually published inside the ``Product`` or
    ``Organization`` it describes rather than at the top level.
    """
    if _depth > MAX_FINGERPRINT_DEPTH:
        return []

    collected: list[dict] = []
    if isinstance(document, list):
        for entry in document[:MAX_NODES]:
            collected.extend(flatten_json_ld(entry, _depth + 1))
        return collected

    if not isinstance(document, dict):
        return collected

    if "@graph" in document:
        collected.extend(flatten_json_ld(document.get("@graph"), _depth + 1))

    if node_types(document):
        collected.append(document)

    for key in ("review", "reviews", "itemListElement", "offers", "aggregateRating", "item"):
        value = document.get(key)
        if isinstance(value, (list, dict)):
            collected.extend(flatten_json_ld(value, _depth + 1))

    return collected[:MAX_NODES]


def node_types(node: Any) -> list[str]:
    """Return a node's ``@type`` values as a list; a node may declare several."""
    if not isinstance(node, dict):
        return []
    raw = node.get("@type") or node.get("type")
    if isinstance(raw, str):
        return [raw]
    if isinstance(raw, list):
        return [x for x in raw if isinstance(x, str)]
    return []


def nodes_of_type(state: PageState, *wanted: str) -> list[dict]:
    targets = {w.casefold() for w in wanted}
    return [n for n in state.json_ld if any(t.casefold() in targets for t in node_types(n))]


# ---------------------------------------------------------------------------------------
# Validation. A structured value is accepted only when it is unambiguous.
# ---------------------------------------------------------------------------------------


def clean_text(value: Any, limit: int = MAX_TEXT_CHARS) -> str | None:
    if not isinstance(value, str):
        return None
    text = re.sub(r"\s+", " ", value.replace(" ", " ")).strip()
    if not text:
        return None
    return text[:limit]


def coerce_int(value: Any) -> int | None:
    """Accept an integral count. Rejects floats with a fractional part and formatted junk."""
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value if value >= 0 else None
    if isinstance(value, float):
        return int(value) if value >= 0 and value.is_integer() else None
    if isinstance(value, str):
        text = value.strip().replace(" ", "").replace(" ", "")
        if re.fullmatch(r"\d+", text):
            return int(text)
    return None


def coerce_number(value: Any) -> float | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, str):
        text = value.strip().replace(" ", "").replace(" ", "").replace(",", ".")
        if re.fullmatch(r"\d+(?:\.\d+)?", text):
            return float(text)
    return None


def rating_value(node: Any) -> float | None:
    """Read a schema.org rating, but only on the familiar 1..5 scale.

    ``bestRating`` defaults to 5 per schema.org. A document that declares a different scale is
    not translated: rescaling a 8/10 into 4/5 would invent precision the page never published,
    and this project treats an ambiguous observation as UNKNOWN rather than a guess.
    """
    if not isinstance(node, dict):
        return None

    best = coerce_number(node.get("bestRating"))
    if best is not None and abs(best - 5.0) > 1e-9:
        return None
    worst = coerce_number(node.get("worstRating"))
    if worst is not None and worst < 0:
        return None

    value = coerce_number(node.get("ratingValue"))
    if value is None:
        return None
    floor = worst if worst is not None else 0.0
    if not floor <= value <= 5.0:
        return None
    return round(value, 2)


# Structured values are emitted at LOW confidence on purpose. The confidence field records how
# well corroborated an observation is, and these mappings, however faithful to the schema.org
# specification, have not yet been confirmed against a live page of the site being collected.
# LOW has a concrete consequence in _profile_quality: a critical field carrying it keeps the
# contour PARTIAL, so structured state can add information a user can read while never granting
# history authority to an unverified source. Promotion is a decision for live evidence.
STRUCTURED_CONFIDENCE = "LOW"


def _observed(value: Any, detail: str) -> ObservedValue:
    return ObservedValue(
        ObservationState.KNOWN, value, SOURCE_JSON_LD, detail, confidence=STRUCTURED_CONFIDENCE
    )


# ---------------------------------------------------------------------------------------
# Mappings
# ---------------------------------------------------------------------------------------

_SELLER_TYPES = ("Organization", "LocalBusiness", "Store", "Person", "OnlineStore")


def seller_signals(state: PageState) -> dict[str, ObservedValue]:
    """Structured seller facts. Only unambiguous, single-candidate values are returned."""
    signals: dict[str, ObservedValue] = {}
    sellers = nodes_of_type(state, *_SELLER_TYPES)
    if not sellers:
        return signals

    # Several seller-ish nodes on one page (for example a marketplace plus a storefront) make
    # attribution ambiguous, so nothing is claimed.
    if len(sellers) > 1:
        return signals
    seller = sellers[0]

    name = clean_text(seller.get("name"))
    if name:
        signals["seller_name"] = _observed(name, "json_ld:name")

    aggregate = seller.get("aggregateRating")
    if isinstance(aggregate, dict):
        rating = rating_value(aggregate)
        if rating is not None:
            signals["rating"] = _observed(rating, "json_ld:aggregateRating.ratingValue")

        count = coerce_int(aggregate.get("reviewCount"))
        if count is None:
            count = coerce_int(aggregate.get("ratingCount"))
        if count is not None:
            # Displayed count only. Completeness is decided by the crawler, never by a document.
            signals["reviews_displayed"] = _observed(count, "json_ld:aggregateRating.reviewCount")

    return signals


def item_signals(state: PageState) -> dict[str, Any]:
    """Structured facts about a single offered item."""
    signals: dict[str, Any] = {}
    products = nodes_of_type(state, "Product", "IndividualProduct", "Vehicle")
    if len(products) != 1:
        return signals
    product = products[0]

    title = clean_text(product.get("name"))
    if title:
        signals["title"] = _observed(title, "json_ld:name")

    description = clean_text(product.get("description"), MAX_DESCRIPTION_CHARS)
    if description:
        signals["description_full"] = _observed(description, "json_ld:description")

    images = product.get("image")
    if isinstance(images, str):
        images = [images]
    if isinstance(images, list):
        urls = [clean_text(x) for x in images if isinstance(x, str)]
        urls = [u for u in urls if u]
        if urls:
            # Gallery *identity*, never gallery *totality*: a document listing three images is
            # not evidence that the listing has three. photo_count_total stays the crawler's.
            signals["gallery_urls"] = urls[:100]

    price = _price_from_offers(product.get("offers"))
    if price is not None:
        signals["price"] = price

    return signals


def _price_from_offers(offers: Any) -> PriceObservation | None:
    """Read a single unambiguous price.

    An ``AggregateOffer`` describes a range, and a list of offers describes several prices;
    neither is a price for this item, so both are left UNKNOWN.
    """
    if isinstance(offers, list):
        if len(offers) != 1:
            return None
        offers = offers[0]
    if not isinstance(offers, dict):
        return None
    if any(t.casefold() == "aggregateoffer" for t in node_types(offers)):
        return None

    currency = clean_text(offers.get("priceCurrency"))
    if currency and currency.upper() != "RUB":
        return None

    value = coerce_number(offers.get("price"))
    if value is None or value < 0:
        return None
    if value == 0:
        # Zero is a real Avito state ("Даром"), but only the page's own wording proves it.
        return None
    if not float(value).is_integer():
        return None
    return PriceObservation(PriceType.NORMAL, int(value), offers.get("price"), SOURCE_JSON_LD)


def review_signals(state: PageState) -> list[dict]:
    """Structured reviews, keyed so they can be joined onto crawled reviews.

    The key is built with the collector's own identity rules, so a structured review and a
    crawled review agree on identity or do not join at all. These records never affect how many
    reviews are expected or whether the REVIEWS contour is complete.
    """
    from .identity import review_identity  # local import keeps module import order simple

    records: list[dict] = []
    for node in nodes_of_type(state, "Review", "UserReview"):
        author = node.get("author")
        if isinstance(author, dict):
            author_name = clean_text(author.get("name"))
        else:
            author_name = clean_text(author)

        date = clean_text(node.get("datePublished"))
        rating = rating_value(node.get("reviewRating"))
        body = clean_text(node.get("reviewBody") or node.get("description"))

        item_id = None
        subject = node.get("itemReviewed")
        if isinstance(subject, dict):
            item_id = clean_text(subject.get("sku") or subject.get("productID") or subject.get("name"))

        if rating is None and not body:
            continue  # nothing worth joining

        key, quality = review_identity(None, author_name, date, item_id)
        records.append(
            {
                "review_key": key,
                "identity_quality": quality,
                "rating": rating,
                "author": author_name,
                "date": date,
                "text": body,
                "item_id": item_id,
            }
        )
    return records[:MAX_NODES]


# ---------------------------------------------------------------------------------------
# Structured fill
# ---------------------------------------------------------------------------------------


def fill_unknown(
    current: ObservedValue,
    candidate: ObservedValue | None,
    *,
    field: str,
    disagreements: list[str] | None = None,
) -> ObservedValue:
    """Use a structured value only where the DOM produced nothing.

    A structured source is, in principle, stronger than a DOM guess. It is nevertheless not
    allowed to overwrite an observation here, because these mappings have not yet been
    confirmed against a live page of the site being collected. Promotion to a winning source is
    a decision for evidence, not for optimism — so until then a conflict is recorded and the
    DOM observation stands.
    """
    if candidate is None or candidate.state != ObservationState.KNOWN:
        return current
    if current is not None and current.state == ObservationState.KNOWN:
        if current.value != candidate.value and disagreements is not None:
            disagreements.append(f"{field}:dom={current.value!r};json_ld={candidate.value!r}")
        return current
    return candidate


# ---------------------------------------------------------------------------------------
# Fingerprints for state whose shape is not yet known
# ---------------------------------------------------------------------------------------


def structural_fingerprint(
    value: Any,
    *,
    max_paths: int = MAX_FINGERPRINT_PATHS,
    max_depth: int = MAX_FINGERPRINT_DEPTH,
) -> list[str]:
    """Describe a JSON structure by shape alone, never by content.

    Produces entries such as ``seller.ratings[]: array(149)`` and ``seller.name: str``. Values
    are deliberately excluded: the point is to learn where a site keeps its data so real
    mappings can be written, not to persist a copy of the page.
    """
    paths: list[str] = []

    def walk(node: Any, prefix: str, depth: int) -> None:
        if len(paths) >= max_paths:
            return
        if isinstance(node, dict):
            if depth >= max_depth:
                paths.append(f"{prefix}: object({len(node)})")
                return
            for key in sorted(node.keys(), key=str)[:64]:
                if len(paths) >= max_paths:
                    return
                walk(node[key], f"{prefix}.{key}" if prefix else str(key), depth + 1)
        elif isinstance(node, list):
            paths.append(f"{prefix}[]: array({len(node)})")
            if node and depth < max_depth:
                walk(node[0], f"{prefix}[0]", depth + 1)
        else:
            paths.append(f"{prefix}: {type(node).__name__}")

    walk(value, "", 0)
    return paths[:max_paths]
