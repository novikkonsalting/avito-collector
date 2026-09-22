from __future__ import annotations

import hashlib
import re
from urllib.parse import parse_qs, urlsplit

from .common import known, parse_int_display, text_first, unknown
from ..enums import ObservationState
from ..models import ObservedValue, SellerProfile
from ..state import PageState, fill_unknown, seller_signals


_GENERIC_HEADINGS = {
    "лучшие предложения",
    "объявления",
    "отзывы",
    "информация",
    "адрес",
    "скидки продавца",
    "о продавце",
}


def _known(value, source: str, evidence: str | None = None, confidence: str = "HIGH") -> ObservedValue:
    return ObservedValue(ObservationState.KNOWN, value, source, evidence, confidence)


def _obs_text(page, selectors, confidence: str = "HIGH"):
    text, source = text_first(page, list(selectors))
    return _known(text, source, confidence=confidence) if text is not None else unknown("selectors_exhausted")


def _obs_int(page, selectors, confidence: str = "HIGH"):
    text, source = text_first(page, list(selectors))
    if text is None:
        return unknown("selectors_exhausted")
    value = parse_int_display(text)
    return _known(value, source, text, confidence) if value is not None else unknown(source, text)


def _body_text(page) -> str:
    try:
        return page.locator("body").inner_text() or ""
    except Exception:
        return ""


def _regex_unique_int(text: str, patterns: tuple[str, ...], source: str):
    """Conservative integer extraction used only as a textual fallback.

    The caller should provide a capture group that is locally bound to a label.  Values are
    reconciled rather than taking the first match.  v3.2 deliberately avoids patterns where
    ``\\s`` can bridge unrelated lines and concatenate neighbouring numbers.
    """
    values: list[int] = []
    snippets: list[str] = []
    for pattern in patterns:
        for match in re.finditer(pattern, text, flags=re.I | re.M):
            raw = match.group(1)
            digits = re.sub(r"\D", "", raw or "")
            if not digits:
                continue
            values.append(int(digits))
            snippets.append(match.group(0))
    unique = sorted(set(values))
    if len(unique) == 1:
        return _known(unique[0], source, " | ".join(snippets[:5]), "LOW")
    if len(unique) > 1:
        return unknown(source, f"ambiguous_values={unique}")
    return unknown(source, "no_match")


def _regex_unique_rating(text: str, source: str):
    matches: list[tuple[float, str]] = []
    patterns = (
        # Same line / adjacent line only.  Do not let whitespace consume digits belonging to
        # the review count (the v3.1 4,8 + 373 => 8373 class of bug).
        r"(?<!\d)([1-5][.,]\d)(?!\d)[^\n]{0,50}(?:\n[ \t]*)?(?:\d[\d \t\u00a0]*)[ \t]+(?:отзыв|отзыва|отзывов)\b",
        r"(?<!\d)([1-5][.,]\d)(?!\d)[ \t]*(?:\n[ \t]*)?(?:Отзывы[ \t]*)?(?:\d[\d \t\u00a0]*)",
    )
    for pattern in patterns:
        for match in re.finditer(pattern, text, flags=re.I | re.M):
            try:
                value = float(match.group(1).replace(",", "."))
            except ValueError:
                continue
            if 1.0 <= value <= 5.0:
                matches.append((value, match.group(0)))
    values = sorted({value for value, _ in matches})
    if len(values) == 1:
        snippets = [snippet for value, snippet in matches if value == values[0]][:3]
        return _known(values[0], source, " | ".join(snippets), "LOW")
    if len(values) > 1:
        return unknown(source, f"ambiguous_values={values}")
    return unknown(source, "no_match")


def _regex_unique_text(text: str, patterns: tuple[str, ...], source: str):
    values: list[str] = []
    for pattern in patterns:
        for match in re.finditer(pattern, text, flags=re.I | re.M):
            value = (match.group(1) if match.lastindex else match.group(0)).strip()
            if value:
                values.append(value)
    unique = list(dict.fromkeys(values))
    if len(unique) == 1:
        return _known(unique[0], source, unique[0], "LOW")
    if len(unique) > 1:
        return unknown(source, f"ambiguous_values={unique[:8]}")
    return unknown(source, "no_match")


def _seller_id_from_url(seller_url: str) -> str | None:
    try:
        path = urlsplit(seller_url).path
    except Exception:
        return None
    match = re.search(r"(?:^|/)i(\d{6,})(?:/|$)", path)
    return match.group(1) if match else None


def _seller_id_from_page(page, seller_url: str) -> tuple[str | None, str | None, str | None]:
    """Resolve a stable public seller identity from explicit seller-id evidence.

    Slug storefronts may expose an opaque ``sellerId`` only in seller-scoped navigation links.
    Generic numbers and item IDs are deliberately ignored.
    """
    candidates: list[tuple[str, str, str]] = []

    for source, raw_url in (("current_url", getattr(page, "url", "")), ("requested_url", seller_url)):
        try:
            query = parse_qs(urlsplit(raw_url).query)
        except Exception:
            query = {}
        for key in ("sellerId", "seller_id", "userId", "profileId"):
            for value in query.get(key, []):
                value = str(value).strip()
                if re.fullmatch(r"[A-Za-z0-9_-]{6,96}", value):
                    candidates.append((value, f"{source}:{key}", raw_url))

    for selector, attr in (
        ('[data-seller-id]', 'data-seller-id'),
        ('[data-user-id]', 'data-user-id'),
        ('[data-profile-id]', 'data-profile-id'),
    ):
        try:
            loc = page.locator(selector)
            for i in range(min(loc.count(), 20)):
                value = (loc.nth(i).get_attribute(attr) or '').strip()
                if re.fullmatch(r"[A-Za-z0-9_-]{6,96}", value):
                    candidates.append((value, selector, f"{attr}={value}"))
        except Exception:
            continue

    try:
        rows = page.evaluate(
            r"""
            () => {
              const visible=(el)=>!!(el&&el.getClientRects&&el.getClientRects().length);
              return Array.from(document.querySelectorAll('a[href]')).filter(visible).slice(0,3000)
                .map(a=>({href:a.href||a.getAttribute('href')||'', text:(a.innerText||'').replace(/\u00a0/g,' ').replace(/\s+/g,' ').trim()}))
                .filter(x=>/[?&](?:sellerId|seller_id|userId|profileId)=/i.test(x.href));
            }
            """
        )
    except Exception:
        rows = []
    for row in rows or []:
        href = str(row.get('href') or '')
        try:
            split = urlsplit(href)
            if split.hostname and not split.hostname.lower().endswith('avito.ru'):
                continue
            query = parse_qs(split.query)
        except Exception:
            continue
        for key in ("sellerId", "seller_id", "userId", "profileId"):
            for value in query.get(key, []):
                value = str(value).strip()
                if re.fullmatch(r"[A-Za-z0-9_-]{6,96}", value):
                    candidates.append((value, f"visible_seller_link:{key}", href))

    try:
        content = page.content()
    except Exception:
        content = ""
    for key in ("sellerId", "userId", "profileId"):
        for match in re.finditer(rf'"{key}"\s*:\s*"?([A-Za-z0-9_-]{{6,96}})"?', content):
            candidates.append((match.group(1), f"structured_page_state:{key}", match.group(0)))

    if not candidates:
        return None, None, None

    def is_strong(source: str) -> bool:
        return source.startswith(("current_url:", "requested_url:", "visible_seller_link:", "[data-"))

    strong_rows = [row for row in candidates if is_strong(row[1])]
    working = strong_rows or candidates
    by_value: dict[str, list[tuple[str, str]]] = {}
    for value, source, evidence in working:
        by_value.setdefault(value, []).append((source, evidence))
    if len(by_value) != 1:
        summary = ','.join(f"{key}:{len(rows)}" for key, rows in sorted(by_value.items()))
        return None, "seller_id_conflict", summary

    value, evidence_rows = next(iter(by_value.items()))
    sources = {source for source, _ in evidence_rows}
    if not strong_rows and len(evidence_rows) < 2:
        return None, "seller_id_weak_singleton", evidence_rows[0][1]
    source = "+".join(sorted(sources)[:4])
    evidence = " | ".join(row for _, row in evidence_rows[:5])
    return value, source, evidence


def _seller_header_payload(page) -> dict:
    """Read seller identity and counters from a bounded seller-header region.

    This prevents generic page headings such as "Лучшие предложения" from becoming seller_name
    and avoids global-number regexes.  The payload is best-effort; callers preserve UNKNOWN when
    the region cannot be recognized.
    """
    script = r"""
    () => {
      const norm = (v) => (v || '').replace(/\u00a0/g, ' ').replace(/[ \t]+/g, ' ').trim();
      const visible = (el) => !!(el && el.getClientRects && el.getClientRects().length);
      const generic = new Set(['лучшие предложения','объявления','отзывы','информация','адрес','скидки продавца','о продавце']);
      const all = Array.from(document.querySelectorAll('body *'));
      const member = all.find(el => visible(el) && /^На Авито с /i.test(norm(el.textContent)) && norm(el.textContent).length < 180);
      const reviewLeaf = all.find(el => visible(el) && /^\d[\d ]*\s+отзыв/i.test(norm(el.textContent)) && norm(el.textContent).length < 100);
      let root = member || reviewLeaf || null;
      if (root) {
        let best = root;
        for (let i=0; root && i<8; i++, root=root.parentElement) {
          const t = norm(root.innerText);
          if (t.length > 40 && t.length < 5000 && /(отзыв|подписчик|На Авито с)/i.test(t)) best = root;
          if (t.length > 5000) break;
        }
        root = best;
      }
      const scope = root || document.body;
      const controlEls = Array.from(document.querySelectorAll('a[href],button,[role="tab"], [data-marker*="tab"]')).filter(visible);
      // Some Avito storefront variants render tab labels/counts as plain div/span siblings.
      // Include only short leaf-like elements whose whole text is a recognized counter label,
      // keeping this structural fallback bounded rather than scanning arbitrary numbers.
      for (const el of all) {
        if (!visible(el)) continue;
        const t = norm(el.innerText);
        if (!/^(?:Отзывы|Объявления|Активные|Завершённые)\s*\d[\d ]*$/i.test(t)) continue;
        const childSame = Array.from(el.children || []).some(ch => /^(?:Отзывы|Объявления|Активные|Завершённые)\s*\d[\d ]*$/i.test(norm(ch.innerText)));
        if (!childSame) controlEls.push(el);
      }
      const controls = Array.from(new Set(controlEls))
        .map(el => ({text:norm(el.innerText), href:el.href || el.getAttribute?.('href') || null, aria:norm(el.getAttribute?.('aria-label'))}))
        .filter(x => x.text && x.text.length < 160);
      const names = Array.from(scope.querySelectorAll('[data-marker*="seller-info/name"],[data-marker*="seller-name"],[data-marker*="profile-name"],h1,h2,h3'))
        .filter(visible)
        .map(el => norm(el.innerText || el.textContent))
        .filter(t => t && t.length >= 2 && t.length <= 240 && !generic.has(t.toLowerCase()) && !/^Отзывы\b/i.test(t) && !/^Объявления\b/i.test(t));
      const metaTitle = document.querySelector('meta[property="og:title"]')?.content || document.title || '';
      return {header_found: !!root, header_text: norm(scope.innerText), controls, names, meta_title: norm(metaTitle)};
    }
    """
    try:
        payload = page.evaluate(script)
        return payload if isinstance(payload, dict) else {}
    except Exception:
        return {}


def _control_count(payload: dict, labels: tuple[str, ...], source: str) -> ObservedValue:
    values: list[int] = []
    evidence: list[str] = []
    for control in payload.get("controls") or []:
        text = re.sub(r"\s+", " ", str(control.get("text") or "").replace("\u00a0", " ")).strip()
        for label in labels:
            # Both "Отзывы 373" and "373 отзывов" are accepted, but numbers cannot cross lines.
            patterns = (
                rf"^{label}[ \t]*(\d[\d \t]*)$",
                rf"^(\d[\d \t]*)[ \t]+{label}$",
            )
            for pattern in patterns:
                m = re.search(pattern, text, re.I)
                if m:
                    values.append(int(re.sub(r"\D", "", m.group(1))))
                    evidence.append(text)
    unique = sorted(set(values))
    if len(unique) == 1:
        return _known(unique[0], source, " | ".join(evidence[:5]), "HIGH")
    if len(unique) > 1:
        return unknown(source, f"contradictory_controls={unique}")
    return unknown(source, "no_control_match")


def _header_rating(payload: dict) -> ObservedValue:
    text = str(payload.get("header_text") or "")
    # Bind decimal rating to the review count within the bounded header only.
    m = re.search(
        r"(?<!\d)([1-5][.,]\d)(?!\d)[^\n]{0,30}(?:\n[ \t]*)?(\d[\d \t]*)[ \t]+(?:отзыв|отзыва|отзывов)\b",
        text,
        re.I,
    )
    if m:
        return _known(float(m.group(1).replace(",", ".")), "seller_header_rating", m.group(0), "HIGH")
    return unknown("seller_header_rating", "no_match")


def _header_labeled_count(payload: dict, noun_re: str, source: str) -> ObservedValue:
    text = str(payload.get("header_text") or "")
    matches = re.findall(rf"(?<!\d)(\d[\d \t\u00a0]*)[ \t]+(?:{noun_re})\b", text, re.I)
    values = sorted({int(re.sub(r"\D", "", x)) for x in matches if re.sub(r"\D", "", x)})
    if len(values) == 1:
        return _known(values[0], source, " | ".join(matches[:5]), "HIGH")
    if len(values) > 1:
        return unknown(source, f"ambiguous_values={values}")
    return unknown(source, "no_match")




def _name_from_header_text(payload: dict) -> ObservedValue:
    text = str(payload.get("header_text") or "")
    for raw in text.splitlines():
        value = re.sub(r"\s+", " ", raw.replace("\u00a0", " ")).strip()
        if not value or len(value) < 2 or len(value) > 240:
            continue
        low = value.casefold()
        if low in _GENERIC_HEADINGS:
            continue
        if re.fullmatch(r"[1-5](?:[.,]\d)?", value):
            continue
        if re.search(r"(?:отзыв|подписчик|на авито с|отвечает|данные подтверждены|документы проверены|компания проверена)", low):
            continue
        if re.fullmatch(r"(?:написать|подписаться|показать все|ещ[её])", low):
            continue
        # A bounded seller header's first remaining human-readable line is a much stronger
        # identity candidate than a global page heading.
        return _known(value, "seller_header_text_line", value, "HIGH")
    return unknown("seller_header_text_line", "no_name_candidate")

def _seller_name(payload: dict, page) -> ObservedValue:
    # Site-specific strong selectors first, but never generic h1.
    text, source = text_first(
        page,
        [
            '[data-marker="seller-info/name"]',
            '[data-marker*="seller-name"]',
            '[data-marker*="profile-name"]',
            '[data-marker*="seller-info"] h1',
        ],
    )
    if text and text.strip().casefold() not in _GENERIC_HEADINGS:
        return _known(text.strip(), source, confidence="HIGH")

    for candidate in payload.get("names") or []:
        value = str(candidate).strip()
        if value and value.casefold() not in _GENERIC_HEADINGS:
            return _known(value, "seller_header_region", value, "HIGH")

    header_line = _name_from_header_text(payload)
    if header_line.state == ObservationState.KNOWN:
        return header_line

    # Metadata is weaker than a bounded header but still safer than a global h1.  Strip common
    # Avito suffixes and reject generic section titles.
    meta = str(payload.get("meta_title") or "").strip()
    meta = re.split(r"\s+[—|-]\s+Авито", meta, maxsplit=1, flags=re.I)[0].strip()
    if meta and meta.casefold() not in _GENERIC_HEADINGS and meta.casefold() != "авито":
        return _known(meta, "og_or_document_title", meta, "LOW")
    return unknown("seller_header_name_not_recognized")


def _section_text(page, heading_pattern: str, source: str) -> ObservedValue:
    script = r"""
    (pattern) => {
      const re = new RegExp(pattern, 'i');
      const norm = (v) => (v || '').replace(/\u00a0/g, ' ').replace(/[ \t]+/g, ' ').trim();
      const visible = (el) => !!(el && el.getClientRects && el.getClientRects().length);
      const candidates = Array.from(document.querySelectorAll('h1,h2,h3,h4,h5,h6,[role="heading"]')).filter(visible);
      const h = candidates.find(el => re.test(norm(el.textContent)));
      if (!h) return null;
      let best = null;
      for (let cur=h.parentElement, depth=0; cur && depth<5; cur=cur.parentElement, depth++) {
        const text = norm(cur.innerText);
        if (text.length > norm(h.innerText).length + 8 && text.length < 6000) { best = text; break; }
      }
      if (!best) return null;
      const title = norm(h.innerText);
      best = best.replace(title, '').trim();
      return best || null;
    }
    """
    try:
        value = page.evaluate(script, heading_pattern)
        if isinstance(value, str) and value.strip():
            return _known(value.strip(), source, value.strip()[:1000], "HIGH")
    except Exception:
        pass
    return unknown(source, "section_not_recognized")


def _information_tab_value(page, label: str) -> ObservedValue:
    """Read a public seller Information tab through normal UI interaction.

    Avito storefronts can keep Address/Delivery/Payment behind tabs.  Leaving those as UNKNOWN
    while marking PROFILE complete was one of the live-run defects.  This helper clicks only an
    identified control inside the local "Информация" section and reads the resulting bounded
    section text; no hidden data is queried.
    """
    click_script = r"""
    (wanted) => {
      const norm=(v)=>(v||'').replace(/\u00a0/g,' ').replace(/\s+/g,' ').trim();
      const visible=(el)=>!!(el&&el.getClientRects&&el.getClientRects().length);
      const heads=Array.from(document.querySelectorAll('h1,h2,h3,h4,h5,h6,[role="heading"]')).filter(visible);
      const h=heads.find(el=>/^Информация$/i.test(norm(el.textContent)));
      if(!h) return false;
      let scope=h.parentElement;
      for(let i=0;scope&&i<6;i++,scope=scope.parentElement){
        const controls=Array.from(scope.querySelectorAll('button,a,[role="tab"],[role="button"],[tabindex],[onclick]')).filter(visible);
        const names=new Set(controls.map(x=>norm(x.innerText)));
        if(names.has('Главное') && names.has('Адрес')){
          const target=controls.find(x=>norm(x.innerText)===wanted);
          if(!target) return false;
          target.click(); return true;
        }
      }
      return false;
    }
    """
    read_script = r"""
    () => {
      const norm=(v)=>(v||'').replace(/\u00a0/g,' ').replace(/[ \t]+/g,' ').trim();
      const visible=(el)=>!!(el&&el.getClientRects&&el.getClientRects().length);
      const heads=Array.from(document.querySelectorAll('h1,h2,h3,h4,h5,h6,[role="heading"]')).filter(visible);
      const h=heads.find(el=>/^Информация$/i.test(norm(el.textContent)));
      if(!h) return null;
      for(let scope=h.parentElement,depth=0;scope&&depth<6;scope=scope.parentElement,depth++){
        const controls=Array.from(scope.querySelectorAll('button,a,[role="tab"],[role="button"],[tabindex],[onclick]')).filter(visible);
        const names=new Set(controls.map(x=>norm(x.innerText)));
        if(!(names.has('Главное')&&names.has('Адрес'))) continue;
        const clone=scope.cloneNode(true);
        for(const el of Array.from(clone.querySelectorAll('button,a,[role="tab"],h1,h2,h3,h4,h5,h6,[role="heading"]'))){
          const t=norm(el.innerText||el.textContent);
          if(['Информация','Главное','Адрес','Доставка','Оплата','Читать полностью','Показать полностью'].includes(t)) el.remove();
        }
        const text=norm(clone.innerText);
        if(text && text.length<12000) return text;
      }
      return null;
    }
    """
    try:
        clicked = bool(page.evaluate(click_script, label))
        if not clicked:
            return unknown(f"seller_information_tab:{label}", "tab_not_found")
        page.wait_for_timeout(450)
        value = page.evaluate(read_script)
        if isinstance(value, str) and value.strip():
            # Reject a tab shell that contains no value beyond generic tab labels.
            cleaned = re.sub(r"\s+", " ", value).strip()
            if cleaned and cleaned.casefold() not in {"главное адрес доставка оплата", "информация"}:
                return _known(cleaned, f"seller_information_tab:{label}", cleaned[:1500], "HIGH")
        return unknown(f"seller_information_tab:{label}", "content_not_observed")
    except Exception as exc:
        return unknown(f"seller_information_tab:{label}", f"{type(exc).__name__}: {exc}")


def _restore_information_main(page) -> None:
    try:
        page.evaluate(
            r"""
            () => {
              const norm=(v)=>(v||'').replace(/\u00a0/g,' ').replace(/\s+/g,' ').trim();
              const visible=(el)=>!!(el&&el.getClientRects&&el.getClientRects().length);
              const heads=Array.from(document.querySelectorAll('h1,h2,h3,h4,h5,h6,[role="heading"]')).filter(visible);
              const h=heads.find(el=>/^Информация$/i.test(norm(el.textContent)));
              if(!h) return false;
              for(let scope=h.parentElement,depth=0;scope&&depth<6;scope=scope.parentElement,depth++){
                const target=Array.from(scope.querySelectorAll('button,a,[role="tab"],[role="button"],[tabindex],[onclick]')).find(x=>visible(x)&&norm(x.innerText)==='Главное');
                if(target){target.click();return true;}
              }
              return false;
            }
            """
        )
        page.wait_for_timeout(250)
    except Exception:
        pass


def extract_seller_profile(page, seller_url: str):
    payload = _seller_header_payload(page)
    seller_name = _seller_name(payload, page)

    seller_id_raw, seller_id_source, seller_id_evidence = _seller_id_from_page(page, seller_url)
    if not seller_id_raw:
        seller_id_raw = _seller_id_from_url(seller_url)
        if seller_id_raw:
            seller_id_source = "seller_url_brand_id"
            seller_id_evidence = seller_url

    seller_id = (
        _known(seller_id_raw, seller_id_source or "seller_identity", seller_id_evidence, confidence="HIGH")
        if seller_id_raw
        else unknown(seller_id_source or "seller_id_not_found", seller_id_evidence)
    )
    canon = seller_url.split("?", 1)[0].rstrip("/")
    fallback = hashlib.sha256(canon.encode("utf-8")).hexdigest()[:20]
    seller_key = seller_id_raw or "url_" + fallback

    # Critical profile metrics: bounded structural sources first.
    rating = _obs_text(
        page,
        ('[data-marker="seller-info/rating"]', '[data-marker*="seller-rating"]'),
    )
    if rating.state == ObservationState.KNOWN:
        m = re.search(r"([1-5](?:[.,]\d)?)", str(rating.value))
        rating = (
            _known(float(m.group(1).replace(",", ".")), rating.source or "seller_rating", str(rating.value), "HIGH")
            if m
            else unknown(rating.source, str(rating.value))
        )
    else:
        rating = _header_rating(payload)

    reviews = _control_count(payload, (r"Отзывы",), "seller_reviews_tab")
    if reviews.state != ObservationState.KNOWN:
        reviews = _header_labeled_count(payload, r"отзыв|отзыва|отзывов", "seller_header_reviews_count")

    active_control = _control_count(payload, (r"Активные", r"Объявления"), "seller_catalog_tab")
    active_marker = _obs_int(
        page,
        (
            '[data-marker="items-count"]',
            '[data-marker*="items-count"]',
            '[data-marker*="active-items"]',
        ),
    )
    if active_control.state == ObservationState.KNOWN and active_marker.state == ObservationState.KNOWN:
        if active_control.value == active_marker.value:
            active = _known(active_control.value, "seller_catalog_tab+items_marker", f"{active_control.evidence} | {active_marker.evidence}", "HIGH")
        else:
            active = unknown(
                "seller_catalog_count_conflict",
                f"tab={active_control.value}; marker={active_marker.value}",
            )
    elif active_control.state == ObservationState.KNOWN:
        active = active_control
    elif active_marker.state == ObservationState.KNOWN:
        active = active_marker
    else:
        active = unknown("seller_catalog_count_not_found")

    followers = _header_labeled_count(
        payload,
        r"подписчик|подписчика|подписчиков",
        "seller_header_followers_count",
    )

    body = _body_text(page)
    # Weak textual fallbacks are line-bounded and are never allowed to concatenate neighbouring
    # UI numbers.  Quality evaluation can see confidence=LOW.
    if rating.state == ObservationState.UNKNOWN:
        rating = _regex_unique_rating(body, "seller_page_text_rating")
    if reviews.state == ObservationState.UNKNOWN:
        reviews = _regex_unique_int(
            body,
            (r"(?<!\d)(\d[\d \t\u00a0]*)[ \t]+(?:отзыв|отзыва|отзывов)\b",),
            "seller_page_text_reviews_count",
        )
    if active.state == ObservationState.UNKNOWN:
        active = _regex_unique_int(
            body,
            (
                r"(?:^|\n)[ \t]*Активные[ \t]*(?:\n[ \t]*)?(\d[\d \t\u00a0]*)(?=\n|[ \t]*$)",
                r"(?:^|\n|\b)Активные[ \t:]*(\d[\d \t\u00a0]*)(?=\D|$)",
                r"(?:^|\n)[ \t]*Объявления[ \t]*(?:\n[ \t]*)?(\d[\d \t\u00a0]*)(?=\n|[ \t]*$)",
                r"(?:^|\n|\b)Объявления[ \t:]*(\d[\d \t\u00a0]*)(?=\D|$)",
            ),
            "seller_page_text_items_count",
        )
    if followers.state == ObservationState.UNKNOWN:
        followers = _regex_unique_int(
            body,
            (r"(?<!\d)(\d[\d \t\u00a0]*)[ \t]+(?:подписчик|подписчика|подписчиков)\b",),
            "seller_page_text_followers_count",
        )

    member_since = _obs_text(page, ('[data-marker*="registration"]',))
    if member_since.state == ObservationState.UNKNOWN:
        member_since = _regex_unique_text(
            body,
            # Stop at a section separator/bullet/newline so follower count is not swallowed.
            (r"(На[ \t]+Авито[ \t]+с[ \t]+[^\n∙·|]+)",),
            "seller_page_text_member_since",
        )

    verification = _obs_text(page, ('[data-marker*="verification"]',))
    if verification.state == ObservationState.UNKNOWN:
        verification = _regex_unique_text(
            body,
            (r"(Данные подтверждены|Документы проверены|Компания проверена)",),
            "seller_page_text_verification",
        )

    response_time = _obs_text(page, ('[data-marker*="reply-time"]',))
    if response_time.state == ObservationState.UNKNOWN:
        response_time = _regex_unique_text(
            body,
            (r"(Отвечает[^\n]{0,80}(?:минут|час(?:а|ов)?))",),
            "seller_page_text_response_time",
        )

    description = _obs_text(
        page,
        ('[data-marker*="profile-description"]', '[data-marker*="seller-description"]'),
    )
    if description.state == ObservationState.UNKNOWN:
        # Prefer the public Information/Main tab; fall back to a bounded visible section.
        description = _information_tab_value(page, "Главное")
        if description.state == ObservationState.UNKNOWN:
            description = _section_text(page, r"^Информация$|^О продавце$", "seller_information_section")

    address = _obs_text(page, ('[data-marker*="address"]', '[data-marker*="location"]'))
    if address.state == ObservationState.UNKNOWN:
        address = _information_tab_value(page, "Адрес")
        if address.state == ObservationState.UNKNOWN:
            address = _section_text(page, r"^Адрес$", "seller_address_section")

    working_hours = _obs_text(page, ('[data-marker*="working-hours"]',))
    delivery_info = _obs_text(page, ('[data-marker*="delivery"]',))
    if delivery_info.state == ObservationState.UNKNOWN:
        delivery_info = _information_tab_value(page, "Доставка")
    payment_info = _obs_text(page, ('[data-marker*="payment"]',))
    if payment_info.state == ObservationState.UNKNOWN:
        payment_info = _information_tab_value(page, "Оплата")
    _restore_information_main(page)

    return SellerProfile(
        seller_key,
        seller_url,
        seller_id,
        seller_name,
        rating,
        reviews,
        active,
        followers,
        member_since,
        verification,
        response_time,
        description,
        address,
        working_hours,
        delivery_info,
        payment_info,
        "HIGH" if seller_id_raw else "LOW",
    )


def refresh_seller_identity(profile: SellerProfile, page, seller_url: str) -> SellerProfile:
    """Upgrade a LOW URL fallback if a stable public sellerId becomes observable later."""
    value, source, evidence = _seller_id_from_page(page, seller_url)
    if not value:
        return profile
    profile.seller_id = _known(value, source or "seller_identity_refresh", evidence, confidence="HIGH")
    profile.seller_key = value
    profile.identity_quality = "HIGH"
    return profile


# Fields a structured document may contribute to. Deliberately limited to facts schema.org
# defines unambiguously; everything else stays with the DOM adapters above.
_STRUCTURED_PROFILE_FIELDS = ("seller_name", "rating", "reviews_displayed")


def apply_structured_signals(profile: SellerProfile, state: PageState) -> list[str]:
    """Fill profile fields the DOM could not resolve from the page's own structured state.

    Returns the disagreements found, for the contour diagnostics. The profile is mutated in
    place, and only where an observation was missing: a structured document never overrules
    something the DOM actually saw. Because structured values carry LOW confidence, filling a
    critical field keeps PROFILE ``PARTIAL`` — the user gains a readable value without the
    contour gaining history authority it has not earned.
    """
    signals = seller_signals(state)
    if not signals:
        return []

    disagreements: list[str] = []
    for name in _STRUCTURED_PROFILE_FIELDS:
        setattr(
            profile,
            name,
            fill_unknown(
                getattr(profile, name),
                signals.get(name),
                field=name,
                disagreements=disagreements,
            ),
        )
    return disagreements
