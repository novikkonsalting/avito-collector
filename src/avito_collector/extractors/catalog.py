from __future__ import annotations

import logging
import re
from urllib.parse import urlsplit

from .common import abs_url, commercial_from_local_text, known, parse_price, unknown
from ..enums import CommercialState, Contour, ContourState, ObservationState, StopReason
from ..identity import stable_item_identity
from ..models import CatalogItem, ContourQuality
from ..quality import assess_list_contour

_logger = logging.getLogger("avito_collector")

# Strong, identified Avito listing containers. All site-specific assumptions are kept here.
CARD_SELECTORS = (
    '[data-marker="item"]',
    'article[data-item-id]',
    '[data-item-id]',
)

TITLE_SELECTORS = (
    '[data-marker="item-title"]',
    '[data-marker*="item-title"]',
    '[itemprop="name"]',
    'h3',
    'a[title]',
)

LINK_SELECTORS = (
    'a[data-marker="item-title"]',
    'a[data-marker*="item-title"]',
    'a[itemprop="url"]',
    'a[href]',
)

PRICE_SELECTORS = (
    '[data-marker="item-price"]',
    '[data-marker*="price"]',
    '[itemprop="price"]',
)

EMPTY_EVIDENCE_SELECTORS = (
    '[data-marker*="catalog-empty"]',
    '[data-marker*="items-empty"]',
    '[data-marker*="no-items"]',
    '[data-marker="empty-state"]',
)

END_EVIDENCE_SELECTORS = (
    '[data-marker*="end-of-list"]',
    '[data-marker*="list-end"]',
)

EMPTY_PATTERNS = (
    "нет активных объявлений",
    "пока нет объявлений",
    "объявлений пока нет",
    "ничего не найдено",
)
END_PATTERNS = (
    "вы посмотрели все объявления",
    "больше объявлений нет",
)

ITEM_ID_RE = re.compile(r"_(\d{6,})(?:[/?#]|$)")


def _safe_count(locator) -> int:
    try:
        return locator.count()
    except Exception:
        return 0


def _safe_text(locator) -> str | None:
    try:
        if not locator.count():
            return None
        value = (locator.inner_text() or "").strip()
        return value or None
    except Exception:
        return None


def _safe_attr(locator, name: str) -> str | None:
    try:
        if not locator.count():
            return None
        value = locator.get_attribute(name)
        return value.strip() if isinstance(value, str) and value.strip() else None
    except Exception:
        return None


def _first_text(root, selectors: tuple[str, ...]) -> tuple[str | None, str | None]:
    for selector in selectors:
        value = _safe_text(root.locator(selector).first)
        if value:
            return value, selector
    return None, None


def _body_text(page) -> str:
    try:
        return (page.locator("body").inner_text() or "").lower()
    except Exception:
        return ""


def _strong_text_evidence(page, selectors, patterns):
    for selector in selectors:
        try:
            loc = page.locator(selector)
            for i in range(loc.count()):
                text = (loc.nth(i).inner_text() or "").strip().lower()
                for pattern in patterns:
                    if pattern in text:
                        return True, selector, pattern
        except Exception:
            continue
    return False, None, None


def _weak_body_match(page, patterns) -> str | None:
    body = _body_text(page)
    return next((pattern for pattern in patterns if pattern in body), None)


def _looks_like_item_url(url: str) -> bool:
    """Accept only public Avito listing URLs, never arbitrary Avito numeric links.

    The previous generic fallback treated support.avito.ru/articles/<number> as an item because
    the URL contained a long numeric ID. That polluted the catalog and detail history. A
    listing fallback now requires a normal marketplace host plus the canonical ``_<item_id>``
    suffix used by listing URLs. Unknown future URL shapes are intentionally rejected rather
    than guessed, preserving the collector's UNKNOWN semantics.
    """
    try:
        parsed = urlsplit(url)
        host = (parsed.hostname or "").lower()
        if host not in {"avito.ru", "www.avito.ru", "m.avito.ru"}:
            return False
        path = parsed.path or ""
        lower = path.lower()
        if any(part in lower for part in ("/articles/", "/help/", "/brands/", "/profile/")):
            return False
        return bool(ITEM_ID_RE.search(path + ("?" + parsed.query if parsed.query else "")))
    except Exception:
        return False


def _find_item_link(card, base_url: str, native_id: str | None = None) -> tuple[str | None, str | None]:
    for selector in LINK_SELECTORS:
        try:
            loc = card.locator(selector)
            for i in range(min(loc.count(), 12)):
                href = _safe_attr(loc.nth(i), "href")
                if not href:
                    continue
                url = abs_url(base_url, href)
                if _looks_like_item_url(url):
                    return url, selector
                # Inside a structurally identified card, a public data-item-id is itself stable
                # item identity.  Avito sometimes renders a title href without the historical
                # ``_<id>`` suffix; rejecting it lost real cards even though the local card had
                # a native item id.  This relaxation is intentionally limited to primary cards.
                if native_id and str(native_id).isdigit():
                    try:
                        parsed = urlsplit(url)
                        host = (parsed.hostname or "").lower()
                        path = (parsed.path or "").lower()
                        if host in {"avito.ru", "www.avito.ru", "m.avito.ru"} and not any(
                            part in path for part in ("/articles/", "/help/", "/brands/", "/profile/")
                        ):
                            return url, selector
                    except Exception:
                        pass
        except Exception:
            continue
    return None, None


def _generic_item_anchors(page):
    """Fallback when Avito changes card container markers.

    We do not infer cards from arbitrary page text. Only anchors carrying a stable numeric
    Avito item identity are returned; each anchor is then parsed in its nearest local
    container. This is intentionally weaker evidence than a known data-marker container.
    """
    try:
        return page.locator('a[href]').filter(has=page.locator('xpath=.'))
    except Exception:
        return None


def _fallback_payloads(page) -> list[dict]:
    """Return item payloads from one-item local containers when marker selectors degrade.

    The fallback is classified.  A container that encloses exactly one stable item identity and
    has normal card evidence (image/text or semantic container tag) is an IDENTIFIED_LOCAL
    source, matching the TЗ fallback hierarchy.  Bare anchors remain WEAK and can never make a
    snapshot authoritative by themselves.
    """
    script = r"""
    () => {
      const out = [];
      const seen = new Set();
      const visible = (el) => !!(el && el.getClientRects && el.getClientRects().length);
      const idRe = /_(\d{6,})(?:[/?#]|$)/;
      const allowedHosts = new Set(['avito.ru', 'www.avito.ru', 'm.avito.ru']);
      const itemId = (href) => {
        try {
          const u = new URL(href, location.href);
          if (!allowedHosts.has(u.hostname.toLowerCase())) return null;
          const p = u.pathname.toLowerCase();
          if (p.includes('/articles/') || p.includes('/help/') || p.includes('/brands/') || p.includes('/profile/')) return null;
          const m = u.href.match(idRe); return m ? m[1] : null;
        } catch (_) { return null; }
      };
      for (const a of document.querySelectorAll('a[href]')) {
        if (!visible(a)) continue;
        const id = itemId(a.getAttribute('href'));
        if (!id || seen.has(id)) continue;
        let root = a.closest('[data-marker="item"],[data-item-id],article,li');
        if (!root) {
          let p = a.parentElement;
          for (let i = 0; p && i < 7; i++, p = p.parentElement) {
            const text = (p.innerText || '').trim();
            const ids = new Set(Array.from(p.querySelectorAll('a[href]')).map(x => itemId(x.getAttribute('href'))).filter(Boolean));
            if (ids.size === 1 && text.length >= 20 && text.length <= 5000 && p.querySelector('img')) { root = p; break; }
            if (ids.size > 1) break;
          }
        }
        root = root || a;
        const ids = new Set(Array.from(root.querySelectorAll('a[href]')).map(x => itemId(x.getAttribute('href'))).filter(Boolean));
        if (!ids.size && root === a) ids.add(id);
        if (ids.size !== 1 || !ids.has(id)) continue;
        seen.add(id);
        const img = root.querySelector('img');
        const text = (root.innerText || '').trim();
        const semanticTag = root.matches('[data-item-id],article,li,[data-marker="item"]');
        const localQuality = (semanticTag || (img && text.length >= 20 && text.length <= 5000)) ? 'IDENTIFIED_LOCAL' : 'WEAK';
        const titleNode = root.querySelector('[data-marker="item-title"],[data-marker*="item-title"],h3,[itemprop="name"]') || a;
        const priceNode = root.querySelector('[data-marker="item-price"],[data-marker*="price"],[itemprop="price"]');
        out.push({
          item_id: id,
          href: a.href,
          title: (titleNode.textContent || titleNode.getAttribute('title') || '').trim() || null,
          text,
          price_text: priceNode ? (priceNode.textContent || '').trim() : null,
          cover: img ? (img.currentSrc || img.src || img.getAttribute('data-src')) : null,
          data_item_id: root.getAttribute ? root.getAttribute('data-item-id') : null,
          local_quality: localQuality,
          root_tag: root.tagName || null,
        });
      }
      // Recovery for current Avito variants where the card exposes native data-item-id but
      // the title href no longer ends with _<id>. This is still IDENTIFIED_LOCAL evidence.
      for(const root of Array.from(document.querySelectorAll('[data-item-id]')).filter(visible)) {
        const native=String(root.getAttribute('data-item-id')||'').trim();
        if(!/^\d{6,}$/.test(native) || seen.has(native)) continue;
        const anchors=Array.from(root.querySelectorAll('a[href]')).filter(visible);
        const a=anchors.find(x=>{
          try{const u=new URL(x.href||x.getAttribute('href'),location.href); const p=u.pathname.toLowerCase(); return allowedHosts.has(u.hostname.toLowerCase())&&!p.includes('/articles/')&&!p.includes('/help/')&&!p.includes('/brands/')&&!p.includes('/profile/');}catch(_){return false;}
        });
        if(!a) continue;
        seen.add(native);
        const img=root.querySelector('img'); const text=(root.innerText||'').trim();
        const titleNode=root.querySelector('[data-marker="item-title"],[data-marker*="item-title"],h3,[itemprop="name"]')||a;
        const priceNode=root.querySelector('[data-marker="item-price"],[data-marker*="price"],[itemprop="price"]');
        out.push({item_id:native,href:a.href,title:(titleNode.textContent||titleNode.getAttribute('title')||'').trim()||null,text,price_text:priceNode?(priceNode.textContent||'').trim():null,cover:img?(img.currentSrc||img.src||img.getAttribute('data-src')):null,data_item_id:native,local_quality:'IDENTIFIED_LOCAL',root_tag:root.tagName||null});
      }
      return out;
    }
    """
    try:
        result = page.evaluate(script)
        return result if isinstance(result, list) else []
    except Exception:
        return []


def _local_observation(card, selectors: tuple[str, ...], reason: str):
    value, source = _first_text(card, selectors)
    return known(value, source) if value else unknown(reason)


def parse_card(card, base_url: str, pos: int):
    """Parse one identified card without promoting missing fields to negative facts."""
    try:
        native = (
            _safe_attr(card, "data-item-id")
            or _safe_attr(card, "data-id")
            or None
        )
        url, link_source = _find_item_link(card, base_url, native)
        if not url:
            return None

        item_id, identity_quality = stable_item_identity(
            url, native if native and native.isdigit() else None
        )
        title, _ = _first_text(card, TITLE_SELECTORS)
        local_text = (_safe_text(card) or "").strip()

        price_text = None
        price_source = None
        for selector in PRICE_SELECTORS:
            locator = card.locator(selector).first
            raw = _safe_attr(locator, "content") or _safe_text(locator)
            if raw:
                # Accept explicit FREE or a numeric/rouble-looking local price.
                if "бесплат" in raw.lower() or "₽" in raw or re.search(r"\d", raw):
                    price_text = raw
                    price_source = selector
                    break
        price = parse_price(price_text)
        if price_source and not price.source:
            price.source = price_source

        cover = None
        cover_source = None
        for selector in ('img[data-marker*="image"]', 'img'):
            try:
                img = card.locator(selector).first
                if img.count():
                    cover = (
                        _safe_attr(img, "src")
                        or _safe_attr(img, "data-src")
                        or _safe_attr(img, "srcset")
                    )
                    if cover and "," in cover:
                        cover = cover.split(",", 1)[0].strip().split(" ", 1)[0]
                    if cover:
                        cover_source = selector
                        break
            except Exception:
                continue

        promoted = CommercialState.UNKNOWN
        lower = local_text.lower()
        if any(word in lower for word in ("продвинуто", "реклама", "xl-объявление")):
            promoted = CommercialState.YES

        return CatalogItem(
            item_id=item_id,
            item_url=url,
            title=title,
            position_first_seen=pos,
            price=price,
            location=_local_observation(
                card,
                ('[data-marker="item-location"]', '[data-marker*="location"]', '[class*="geo"]'),
                "card_location_not_found",
            ),
            published_text=_local_observation(
                card,
                ('[data-marker="item-date"]', '[data-marker*="date"]', 'time'),
                "card_date_not_found",
            ),
            published_at=unknown("published_datetime_normalization_not_proven"),
            short_description=_local_observation(
                card,
                ('[data-marker*="description"]', '[class*="description"]'),
                "card_short_description_not_found",
            ),
            delivery_state=commercial_from_local_text(local_text, ["достав"]),
            warranty_state=commercial_from_local_text(local_text, ["гарант"]),
            installment_state=commercial_from_local_text(local_text, ["рассроч"]),
            promoted_state=promoted,
            cover_url=(known(abs_url(base_url, cover), cover_source) if cover else unknown("card_cover_not_found")),
            identity_quality=identity_quality,
        )
    except Exception as exc:
        _logger.warning(
            "Catalog card parse failed",
            extra={
                "category": "PARSER",
                "operation": "parse_catalog_card",
                "entity": str(pos),
                "url": base_url,
                "contour": "CATALOG",
                "reason": f"{type(exc).__name__}: {exc}",
            },
        )
        return None


def _item_from_fallback(payload: dict, base_url: str, pos: int) -> CatalogItem | None:
    href = payload.get("href")
    native = str(payload.get("data_item_id") or payload.get("item_id") or "")
    if not href:
        return None
    if not _looks_like_item_url(href):
        # A structurally identified local card with native data-item-id may use a newer public
        # Avito href without the historical _<id> suffix. Allow only safe marketplace URLs.
        if not native.isdigit():
            return None
        try:
            parsed=urlsplit(abs_url(base_url, href)); host=(parsed.hostname or '').lower(); path=(parsed.path or '').lower()
            if host not in {"avito.ru","www.avito.ru","m.avito.ru"} or any(x in path for x in ("/articles/","/help/","/brands/","/profile/")):
                return None
        except Exception:
            return None
    item_id, identity_quality = stable_item_identity(href, native if native.isdigit() else None)
    text = str(payload.get("text") or "")
    cover = payload.get("cover")
    return CatalogItem(
        item_id=item_id,
        item_url=abs_url(base_url, href),
        title=(str(payload.get("title")).strip() if payload.get("title") else None),
        position_first_seen=pos,
        price=parse_price(payload.get("price_text")),
        location=unknown("fallback_card_location_not_structured"),
        published_text=unknown("fallback_card_date_not_structured"),
        published_at=unknown("published_datetime_normalization_not_proven"),
        short_description=unknown("fallback_card_description_not_structured"),
        delivery_state=commercial_from_local_text(text, ["достав"]),
        warranty_state=commercial_from_local_text(text, ["гарант"]),
        installment_state=commercial_from_local_text(text, ["рассроч"]),
        promoted_state=(
            CommercialState.YES
            if any(word in text.lower() for word in ("продвинуто", "реклама", "xl-объявление"))
            else CommercialState.UNKNOWN
        ),
        cover_url=(known(abs_url(base_url, cover), "generic_item_anchor") if cover else unknown("fallback_cover_not_found")),
        identity_quality=identity_quality,
    )


def _identified_cards(page):
    for selector in CARD_SELECTORS:
        try:
            locator = page.locator(selector)
            total = locator.count()
            if not total:
                continue
            visible = 0
            for i in range(total):
                try:
                    visible += int(locator.nth(i).is_visible())
                except Exception:
                    continue
            if visible:
                return locator, selector, visible
        except Exception:
            continue
    return None, None, 0


def _catalog_expansion_state(page, click: bool = False, expected_count: int | None = None) -> dict:
    """Find/click a catalog-local expansion control, including zero-card filtered views.

    v3.4 required at least two already visible item links before accepting ``Показать все``.  A
    real Avito seller can instead show ``Активные 223`` + a filtered ``Ничего не найдено`` view
    and a ``Показать все`` control.  When a strong seller-tab expected count is positive, that
    control is positive evidence that the current view is not the complete catalog.
    """
    script = r"""
    (args) => {
      const doClick=!!args.click, expected=args.expected;
      const norm=(v)=>(v||'').replace(/\u00a0/g,' ').replace(/[ \t]+/g,' ').trim();
      const visible=(el)=>!!(el&&el.getClientRects&&el.getClientRects().length);
      const idRe=/_(\d{6,})(?:[/?#]|$)/;
      const ids=(root)=>{
        const out=new Set();
        for(const el of Array.from(root.querySelectorAll?.('[data-item-id]')||[])){
          if(!visible(el)) continue; const v=String(el.getAttribute('data-item-id')||'').trim(); if(/^\d{6,}$/.test(v)) out.add(v);
        }
        for(const a of Array.from(root.querySelectorAll?.('a[href]')||[])){
          if(!visible(a)) continue; const m=(a.href||'').match(idRe); if(m) out.add(m[1]);
        }
        return out;
      };
      const total=ids(document).size;
      const body=norm(document.body?.innerText||'').toLowerCase();
      const filteredEmpty=/(ничего не найдено|у продавца нет таких объявлений|нет таких объявлений)/i.test(body);
      const nodes=Array.from(document.querySelectorAll('button,a,[role="button"],[role="tab"]')).filter(visible);
      const results=[];
      for(const el of nodes){
        const t=norm(el.innerText);
        if(!/^(Показать все(?: объявления)?|Показать ещё(?: объявления)?|Показать еще(?: объявления)?|Показать больше(?: объявлений)?|Ещё объявления|Еще объявления)$/i.test(t)) continue;
        let local=false, localText='';
        for(let cur=el.parentElement,depth=0;cur&&depth<9;cur=cur.parentElement,depth++){
          localText=norm(cur.innerText);
          if(ids(cur).size>=1 || /объяв|активн|ничего не найдено|нет таких объявлений/i.test(localText)){local=true;break;}
          if(localText.length>12000) break;
        }
        // With a strong expected>0, a visible show-all control inside a local empty/catalog region
        // is actionable even when zero item cards have rendered yet.
        const expectedRecovery = Number.isInteger(expected) && expected>0 && /объяв|активн|ничего не найдено|нет таких объявлений/i.test(localText);
        if(!(local || total>=2 || expectedRecovery)) continue;
        results.push({el,text:t,local,expectedRecovery});
      }
      if(!results.length) return {visible:false,clicked:false,text:null,total_items:total,filtered_empty:filteredEmpty,url:location.href};
      const picked=results[0];
      if(doClick){
        try{
          let ok=false;
          try{picked.el.click();ok=true;}catch(_){}
          if(!ok){const opts={bubbles:true,cancelable:true,view:window};try{picked.el.dispatchEvent(new MouseEvent('click',opts));ok=true;}catch(_){}}
          if(!ok) return {visible:true,clicked:false,text:picked.text,total_items:total,filtered_empty:filteredEmpty,url:location.href};
        }catch(_){return {visible:true,clicked:false,text:picked.text,total_items:total,filtered_empty:filteredEmpty,url:location.href};}
      }
      return {visible:true,clicked:!!doClick,text:picked.text,total_items:total,filtered_empty:filteredEmpty,url:location.href,expected_recovery:picked.expectedRecovery};
    }
    """
    try:
        result = page.evaluate(script, {"click": click, "expected": expected_count})
        return result if isinstance(result, dict) else {"visible": False, "clicked": False}
    except Exception:
        return {"visible": False, "clicked": False}


def _try_expand(page, expected_count: int | None = None) -> bool:
    before = _catalog_expansion_state_compat(page, False, expected_count)
    if not before.get("visible"):
        return False
    before_count = int(before.get("total_items") or 0)
    before_url = str(before.get('url') or getattr(page, 'url', ''))
    before_empty = bool(before.get('filtered_empty'))
    try:
        before_height = int(page.evaluate("document.body.scrollHeight") or 0)
    except Exception:
        before_height = 0
    state = _catalog_expansion_state_compat(page, True, expected_count)
    if not state.get("clicked"):
        return False
    try:
        page.wait_for_timeout(1400)
    except Exception:
        pass
    after = _catalog_expansion_state_compat(page, False, expected_count)
    try:
        after_height = int(page.evaluate("document.body.scrollHeight") or 0)
    except Exception:
        after_height = before_height
    after_count = int(after.get("total_items") or before_count)
    after_url = str(after.get('url') or getattr(page, 'url', ''))
    after_empty = bool(after.get('filtered_empty'))
    return (
        (not after.get("visible"))
        or after_count > before_count
        or after_height > before_height
        or after_url != before_url
        or (before_empty and not after_empty)
    )



def _catalog_expansion_state_compat(page, click: bool, expected_count: int | None = None) -> dict:
    """Call the v3.5 expansion API while tolerating test/plugin monkeypatches using v3.4 signature."""
    try:
        return _catalog_expansion_state(page, click=click, expected_count=expected_count)
    except TypeError:
        return _catalog_expansion_state(page, click=click)


def _try_expand_compat(page, expected_count: int | None = None) -> bool:
    try:
        return _try_expand(page, expected_count)
    except TypeError:
        return _try_expand(page)

def _catalog_card_reconciliation(page) -> dict:
    """Describe visible card containers vs stable identities without changing observations.

    This diagnostic distinguishes ``150 containers / 149 unique identities`` from a real parser
    miss, duplicate/nested card containers, and lazy-load incompleteness.  Only bounded snippets
    are returned; no full HTML or session data is persisted.
    """
    script = r"""
    () => {
      const visible=(el)=>!!(el&&el.getClientRects&&el.getClientRects().length);
      const norm=(v)=>(v||'').replace(/\u00a0/g,' ').replace(/\s+/g,' ').trim();
      const idRe=/_(\d{6,})(?:[/?#]|$)/;
      const roots=[]; const seenRoot=new Set();
      for(const sel of ['[data-marker="item"]','article[data-item-id]','[data-item-id]']){
        for(const el of Array.from(document.querySelectorAll(sel))){
          if(!visible(el)||seenRoot.has(el)) continue; seenRoot.add(el); roots.push(el);
        }
        if(roots.length) break;
      }
      const rows=[];
      for(const el of roots){
        const native=String(el.getAttribute('data-item-id')||el.getAttribute('data-id')||'').trim();
        const links=Array.from(el.querySelectorAll('a[href]')).filter(visible).slice(0,8).map(a=>a.href||a.getAttribute('href')||'');
        const urlId=links.map(h=>h.match(idRe)?.[1]).find(Boolean)||null;
        const id=/^\d{6,}$/.test(native)?native:urlId;
        rows.push({id:id||null,native:native||null,href:links[0]||null,text:norm(el.innerText).slice(0,260)});
      }
      const counts={}; for(const r of rows){if(r.id) counts[r.id]=(counts[r.id]||0)+1;}
      const unresolved=rows.filter(r=>!r.id);
      const duplicates=Object.entries(counts).filter(([,n])=>n>1).map(([id,n])=>({id,count:n}));
      return {
        visible_containers:rows.length,
        resolved_containers:rows.length-unresolved.length,
        unique_resolved_ids:Object.keys(counts).length,
        unresolved_count:unresolved.length,
        duplicate_container_identities:duplicates.slice(0,20),
        unresolved_examples:unresolved.slice(0,5),
      };
    }
    """
    try:
        result = page.evaluate(script)
        return result if isinstance(result, dict) else {}
    except Exception:
        return {}


def _scroll_catalog(page) -> dict:
    """Advance the actual catalog lazy-load surface, not only ``window``.

    Large storefronts may render cards in an internal scrollable panel.  The routine scrolls a
    local panel when present; otherwise it scrolls the last visible card into view and advances
    the window incrementally so intersection observers have a chance to load more items.
    """
    script = r"""
    () => {
      const visible=(el)=>!!(el&&el.getClientRects&&el.getClientRects().length);
      const cards=Array.from(document.querySelectorAll('[data-marker="item"],article[data-item-id],[data-item-id]')).filter(visible);
      const last=cards.length?cards[cards.length-1]:null;
      let target=null;
      if(last){
        for(let cur=last.parentElement,depth=0;cur&&depth<10;cur=cur.parentElement,depth++){
          const st=getComputedStyle(cur); const scrollable=cur.scrollHeight>cur.clientHeight+30 && /(auto|scroll)/i.test(st.overflowY||'');
          if(scrollable){target=cur;break;}
        }
      }
      if(target){
        try{target.setAttribute('data-aicc-catalog-scroll','1');}catch(_){}
        const before=target.scrollTop,bh=target.scrollHeight,ch=target.clientHeight;
        target.scrollTop=Math.min(target.scrollHeight, target.scrollTop + Math.max(ch*0.85,650));
        return {kind:'container',before,after:target.scrollTop,before_height:bh,after_height:target.scrollHeight,client_height:ch,at_end:(target.scrollTop+ch>=target.scrollHeight-5)};
      }
      const before=window.scrollY,bh=document.body.scrollHeight,ch=window.innerHeight;
      if(last){try{last.scrollIntoView({block:'end',inline:'nearest'});}catch(_){} }
      window.scrollBy(0,Math.max(ch*0.75,600));
      return {kind:'window',before,after:window.scrollY,before_height:bh,after_height:document.body.scrollHeight,client_height:ch,at_end:(window.scrollY+ch>=document.body.scrollHeight-5)};
    }
    """
    try:
        first = page.evaluate(script)
        page.wait_for_timeout(950)
        second = page.evaluate(
            r"""
            (prior)=>{
              if(!prior) return null;
              if(prior.kind==='container'){
                const el=document.querySelector('[data-aicc-catalog-scroll="1"]'); if(!el) return prior;
                return {...prior,after:el.scrollTop,after_height:el.scrollHeight,client_height:el.clientHeight,at_end:(el.scrollTop+el.clientHeight>=el.scrollHeight-5)};
              }
              return {...prior,after:window.scrollY,after_height:document.body.scrollHeight,client_height:window.innerHeight,at_end:(window.scrollY+window.innerHeight>=document.body.scrollHeight-5)};
            }
            """,
            first,
        )
        return second if isinstance(second, dict) else (first if isinstance(first, dict) else {})
    except Exception:
        try: page.wait_for_timeout(700)
        except Exception: pass
        return {}


def _catalog_recovery_sweep(page) -> None:
    """One bounded top→bottom sweep to recover virtualized/lazy cards below expected count."""
    try:
        page.evaluate(
            r"""
            () => {
              const el=document.querySelector('[data-aicc-catalog-scroll="1"]');
              if(el){el.scrollTop=0;return 'container';}
              window.scrollTo(0,0);return 'window';
            }
            """
        )
        page.wait_for_timeout(500)
        page.evaluate(
            r"""
            () => {
              const el=document.querySelector('[data-aicc-catalog-scroll="1"]');
              if(el){el.scrollTop=el.scrollHeight;return;}
              window.scrollTo(0,document.body.scrollHeight);
            }
            """
        )
        page.wait_for_timeout(1000)
    except Exception:
        return


def _catalog_nav_candidates(page, expected_count: int | None = None) -> list[dict]:
    """Return real seller catalog controls without synthesizing a category route."""
    script = r"""
    (expected) => {
      const norm=(v)=>(v||'').replace(/\u00a0/g,' ').replace(/[ \t]+/g,' ').trim();
      const visible=(el)=>!!(el&&el.getClientRects&&el.getClientRects().length);
      const labelRe=/^(?:Объявления|Активные)(?:\s+\d[\d ]*)?$/i;
      const leaves=Array.from(document.querySelectorAll('body *')).filter(el=>{
        if(!visible(el)) return false;
        const t=norm(el.innerText); if(!labelRe.test(t)||t.length>100) return false;
        return !Array.from(el.children||[]).some(ch=>labelRe.test(norm(ch.innerText)));
      });
      const out=[]; const used=new Set();
      for(const leaf of leaves){
        let targets=[];
        let cur=leaf;
        for(let d=0;cur&&d<7;d++,cur=cur.parentElement){
          if(cur.matches?.('a[href],button,[role="tab"],[role="button"],[tabindex],[onclick]')) targets.push(cur);
          const child=Array.from(cur.querySelectorAll?.('a[href],button,[role="tab"],[role="button"],[tabindex],[onclick]')||[])
            .find(x=>visible(x)&&labelRe.test(norm(x.innerText)));
          if(child) targets.push(child);
          if(targets.length) break;
        }
        try{
          const r=leaf.getBoundingClientRect(); const hit=document.elementFromPoint(r.left+r.width/2,r.top+r.height/2);
          const h=hit?.closest?.('a[href],button,[role="tab"],[role="button"],[tabindex],[onclick]'); if(h) targets.unshift(h);
        }catch(_){}
        for(const target of targets){
          if(!target||!visible(target)) continue;
          const text=norm(leaf.innerText)||norm(target.innerText);
          const m=text.match(/(\d[\d ]*)$/); const count=m?parseInt(m[1].replace(/\s/g,''),10):null;
          const href=target.href||target.getAttribute?.('href')||null;
          const key=[text,href||'',target.tagName,target.getAttribute?.('role')||''].join('|');
          if(used.has(key)) continue; used.add(key);
          const token=String(out.length); try{target.setAttribute('data-aicc-catalog-nav',token);}catch(_){}
          out.push({token,text,count,href,tag:target.tagName,role:target.getAttribute?.('role')||null,exact_expected:(expected!==null&&count===expected)});
        }
      }
      return out;
    }
    """
    try:
        rows = page.evaluate(script, expected_count)
        rows = rows if isinstance(rows, list) else []
        return sorted(rows, key=lambda row: (not bool(row.get("exact_expected")), not str(row.get("text") or "").lower().startswith("объявления")))
    except Exception:
        return []


def _click_catalog_nav(page, candidate: dict) -> bool:
    try:
        token = str(candidate.get("token") or "")
        if token:
            loc = page.locator(f'[data-aicc-catalog-nav="{token}"]').first
            if loc.count() and loc.is_visible():
                loc.scroll_into_view_if_needed(timeout=3000)
                loc.click(timeout=8000)
                return True
    except Exception:
        pass
    return False


def _catalog_context_evidence(page, expected_count: int | None = None) -> tuple[bool, str]:
    cards, selector, count = _identified_cards(page)
    if count:
        return True, f"identified_cards:{selector}:{count}"
    payloads = _fallback_payloads(page)
    if payloads:
        return True, f"stable_item_links:{len(payloads)}"
    if expected_count == 0 and _semantic_explicit_empty(page, expected_count):
        return True, "explicit_empty"
    # A positive seller-tab count plus a visible catalog-local "Показать все" control proves we
    # are in a partial/filtered catalog context even before any cards have rendered.
    if expected_count is not None and expected_count > 0:
        expansion = _catalog_expansion_state_compat(page, False, expected_count)
        if expansion.get("visible"):
            return True, "catalog_expansion_control_before_cards"
    return False, "catalog_context_not_confirmed"


def enter_catalog_context(session, seller_url: str, expected_count_obs) -> tuple[str, bool, str]:
    """Prefer the seller's real public catalog tab/href; never manufacture a category URL."""
    page = session.page
    expected = expected_count_obs.value if expected_count_obs.state == ObservationState.KNOWN and isinstance(expected_count_obs.value, int) else None
    candidates = _catalog_nav_candidates(page, expected)
    for candidate in candidates:
        try:
            if _click_catalog_nav(page, candidate):
                page.wait_for_timeout(1000)
                session.assert_access()
                confirmed, reason = _catalog_context_evidence(page, expected)
                if confirmed:
                    return page.url, True, f"interface_click:{candidate.get('tag')}:{reason}"
            href = candidate.get("href")
            if href:
                session.goto(abs_url(seller_url, href))
                confirmed, reason = _catalog_context_evidence(session.page, expected)
                if confirmed:
                    return session.page.url, True, f"interface_href:{candidate.get('tag')}:{reason}"
        except Exception:
            continue
    confirmed, reason = _catalog_context_evidence(page, expected)
    return page.url, confirmed, f"current_page:{reason}"


def _semantic_explicit_empty(page, expected_count: int | None = None) -> bool:
    """Strong true-empty evidence for marker-less storefronts.

    A page-wide phrase alone remains weak.  We accept it only when the profile/tab independently
    reports a known zero and a visible leaf explicitly states that the seller has no active ads.
    """
    if expected_count != 0:
        return False
    script = r"""
    () => {
      const norm=(v)=>(v||'').replace(/\u00a0/g,' ').replace(/\s+/g,' ').trim().toLowerCase();
      const visible=(el)=>!!(el&&el.getClientRects&&el.getClientRects().length);
      const patterns=['у продавца нет активных объявлений','нет активных объявлений','пока нет объявлений','объявлений пока нет'];
      const leaves=Array.from(document.querySelectorAll('body *')).filter(el=>visible(el)&&el.children.length===0);
      return leaves.some(el=>{const t=norm(el.textContent); return patterns.some(p=>t===p||t.includes(p));});
    }
    """
    try:
        return bool(page.evaluate(script))
    except Exception:
        return False

def crawl_catalog(session, expected_count_obs, cfg, checkpoint_cb=None, seed_items=None):
    page = session.page
    items = {item.item_id: item for item in (seed_items or [])}
    failed_keys: set[str] = set()
    stable = 0
    stop = None
    end_confirmed = False
    explicit_empty = False
    container_seen = bool(items)
    weak_stop_warning = None
    fallback_used = False
    weak_fallback_used = False
    identified_local_fallback_used = False
    last_visible_count = 0
    expansion_seen = False
    expansion_clicks = 0
    unresolved_expansion = False
    last_scroll_height = None
    scroll_stable = 0
    reconciliation: dict = {}
    recovery_sweeps = 0

    expected_known = expected_count_obs.state == ObservationState.KNOWN and isinstance(expected_count_obs.value, int)
    expected = expected_count_obs.value if expected_known else None

    for iteration in range(cfg.max_catalog_iterations):
        session.assert_access()
        before = len(items)
        cards, selector, visible_count = _identified_cards(page)
        last_visible_count = max(last_visible_count, visible_count)
        current_reconciliation = _catalog_card_reconciliation(page)
        if current_reconciliation:
            # Keep the richest/latest structural picture.
            if int(current_reconciliation.get("visible_containers") or 0) >= int(reconciliation.get("visible_containers") or 0):
                reconciliation = current_reconciliation

        if cards is not None:
            container_seen = True
            for i in range(cards.count()):
                try:
                    if not cards.nth(i).is_visible():
                        continue
                except Exception:
                    continue
                parsed = parse_card(cards.nth(i), page.url, i + 1)
                if parsed:
                    items.setdefault(parsed.item_id, parsed)
                else:
                    failed_keys.add(f"{selector}:{i}")

        # Marker degradation does not force a page-wide textual guess.  We recover only stable
        # item URLs from bounded one-item local containers and classify source strength.
        if cards is None or (visible_count > 0 and len(items) == before):
            payloads = _fallback_payloads(page)
            if payloads:
                fallback_used = True
                container_seen = True
                for i, payload in enumerate(payloads, 1):
                    quality = str(payload.get("local_quality") or "WEAK")
                    if quality == "IDENTIFIED_LOCAL":
                        identified_local_fallback_used = True
                    else:
                        weak_fallback_used = True
                    parsed = _item_from_fallback(payload, page.url, i)
                    if parsed:
                        items.setdefault(parsed.item_id, parsed)
                    else:
                        failed_keys.add(f"fallback:{i}")

        stable = stable + 1 if len(items) == before else 0

        strong_empty, _, _ = _strong_text_evidence(page, EMPTY_EVIDENCE_SELECTORS, EMPTY_PATTERNS)
        semantic_empty = _semantic_explicit_empty(page, expected)
        if (strong_empty or semantic_empty) and not items:
            explicit_empty = True
            stop = StopReason.EXPLICIT_EMPTY_STATE
            break

        # Expansion is part of the catalog state machine and is checked BEFORE count/end
        # completion. A visible "Показать все" is direct evidence of partial render and therefore
        # invalidates an otherwise matching expected count until the control is exhausted.
        expansion_state = _catalog_expansion_state_compat(page, False, expected)
        if expansion_state.get("visible"):
            expansion_seen = True
            if _try_expand_compat(page, expected):
                expansion_clicks += 1
                stable = 0
                unresolved_expansion = False
                if checkpoint_cb:
                    checkpoint_cb({
                        "iteration": iteration,
                        "item_ids": sorted(items),
                        "collected": len(items),
                        "visible_card_count": visible_count,
                        "fallback_used": fallback_used,
                        "expansion_clicked": True,
                    })
                continue
            unresolved_expansion = True

        # Exact expected count is authoritative evidence only after public expansion controls
        # have been exhausted and no contradiction/parser degradation is visible.
        if expected is not None and expected > 0 and len(items) == expected and not unresolved_expansion:
            stop = StopReason.EXPECTED_COUNT_REACHED
            break

        strong_end, _, _ = _strong_text_evidence(page, END_EVIDENCE_SELECTORS, END_PATTERNS)
        if strong_end and not unresolved_expansion:
            end_confirmed = True
            stop = StopReason.END_OF_LIST_CONFIRMED
            break

        weak_empty = _weak_body_match(page, EMPTY_PATTERNS)
        weak_end = _weak_body_match(page, END_PATTERNS)
        if weak_empty and not items:
            stop = StopReason.STABLE_NO_GROWTH
            weak_stop_warning = f"Weak page-wide empty text observed: {weak_empty!r}; not accepted as empty evidence"
            break
        if weak_end:
            stop = StopReason.STABLE_NO_GROWTH
            weak_stop_warning = f"Weak page-wide end text observed: {weak_end!r}; not accepted as end evidence"
            break

        if checkpoint_cb:
            checkpoint_cb({
                "iteration": iteration,
                "item_ids": sorted(items),
                "collected": len(items),
                "visible_card_count": visible_count,
                "fallback_used": fallback_used,
                "weak_fallback_used": weak_fallback_used,
                "expansion_seen": expansion_seen,
                "expansion_clicks": expansion_clicks,
                "stop_reason": None,
            })

        scroll_info = _scroll_catalog(page)
        height = int(scroll_info.get("before_height") or 0)
        new_height = int(scroll_info.get("after_height") or height)
        scroll_position_same = scroll_info.get("before") == scroll_info.get("after")
        if last_scroll_height is not None and height == last_scroll_height == new_height and scroll_position_same:
            scroll_stable += 1
        else:
            scroll_stable = 0
        last_scroll_height = new_height

        if stable >= cfg.catalog_stable_rounds and scroll_stable >= 1:
            if unresolved_expansion:
                continue
            # Below a strong expected count, run bounded recovery sweeps before accepting the
            # heuristic stop. This helps virtualized/internal-scroll storefronts expose late rows.
            if expected is not None and len(items) < expected and recovery_sweeps < 2:
                recovery_sweeps += 1
                _catalog_recovery_sweep(page)
                stable = 0
                scroll_stable = 0
                continue
            stop = StopReason.STABLE_NO_GROWTH
            break
    else:
        stop = StopReason.MAX_ITERATIONS

    quality = ContourQuality(
        Contour.CATALOG,
        True,
        ContourState.UNKNOWN,
        expected_count=expected,
        expected_count_state=(expected_count_obs.state if expected_known else ObservationState.UNKNOWN),
        expected_count_source=expected_count_obs.source,
        collected_unique_count=len(items),
        parsed_count=len(items),
        failed_count=len(failed_keys),
        stop_reason=stop,
        # IDENTIFIED_LOCAL is a recognized local-container fallback; bare-anchor fallback remains
        # structurally ambiguous and cannot authorize history.
        structural_ambiguity=weak_fallback_used,
        diagnostics={
            'expected_source_confidence': getattr(expected_count_obs, 'confidence', None),
            'primary_card_markers_seen': last_visible_count > 0,
            'max_visible_primary_cards': last_visible_count,
            'fallback_used': fallback_used,
            'identified_local_fallback_used': identified_local_fallback_used,
            'weak_fallback_used': weak_fallback_used,
            'expansion_control_seen': expansion_seen,
            'expansion_clicks': expansion_clicks,
            'unresolved_expansion_control': unresolved_expansion,
            'parser_failure_count': len(failed_keys),
            'card_reconciliation': reconciliation,
            'recovery_sweeps': recovery_sweeps,
        },
    )

    if weak_stop_warning:
        quality.warnings.append(weak_stop_warning)
    if identified_local_fallback_used:
        quality.warnings.append("Catalog used identified local-container fallback because primary Avito card markers were unavailable")
    if weak_fallback_used:
        quality.warnings.append("Catalog used weak stable-item-link fallback; structural authority disabled")
    if expansion_seen:
        quality.warnings.append(f"catalog_expansion_controls_seen=true; clicks={expansion_clicks}")
    if unresolved_expansion:
        quality.warnings.append("UNUSED_EXPANSION_CONTROL: visible catalog expansion control could not be activated")
        quality.structural_ambiguity = True

    # Strong false-empty protection from the specification.
    if not container_seen and not items and not explicit_empty:
        quality.state = ContourState.UNKNOWN
        quality.history_eligible = False
        quality.history_reason = "FALSE_EMPTY_PROTECTION"
        quality.expected_count = None
        quality.expected_count_state = ObservationState.UNKNOWN
        quality.coverage_pct = None
        quality.warnings.append("Catalog container/cards/strong explicit empty state not found")
        return list(items.values()), quality, False, False

    if container_seen and not items and not explicit_empty:
        quality.state = ContourState.UNKNOWN
        quality.history_eligible = False
        quality.history_reason = "PARSER_DEGRADED_NO_ITEM_IDENTITY"
        quality.expected_count = None if expected == 0 else expected
        quality.coverage_pct = None if quality.expected_count is None else 0.0
        quality.structural_ambiguity = True
        quality.warnings.append(f"Catalog structure was visible ({last_visible_count} card candidate(s)) but no stable item identity was parsed")
        return list(items.values()), quality, False, False

    contradictory = expected is not None and len(items) > expected
    if expected == 0 and items:
        contradictory = True
    if contradictory:
        quality.warnings.append(f"Collected {len(items)} exceeds expected {expected}")

    unresolved_visible = int((reconciliation or {}).get("unresolved_count") or 0)
    duplicate_container_ids = list((reconciliation or {}).get("duplicate_container_identities") or [])
    if unresolved_visible:
        quality.warnings.append(f"unresolved_visible_catalog_cards={unresolved_visible}; see diagnostics.card_reconciliation")
    if duplicate_container_ids:
        quality.warnings.append(f"duplicate_visible_card_containers={len(duplicate_container_ids)}; unique item identity preserved")
    parser_degraded = bool(failed_keys) or unresolved_visible > 0
    quality = assess_list_contour(
        quality,
        explicit_empty=explicit_empty,
        end_confirmed=end_confirmed and not weak_fallback_used,
        parser_degraded=parser_degraded,
        contradictory_count=contradictory,
    )

    # A strong expected count plus exact stable identities can prove completeness through an
    # identified local-container fallback. A WEAK fallback never can.
    if weak_fallback_used and quality.history_eligible:
        quality.history_eligible = False
        quality.history_reason = "STRUCTURAL_FALLBACK_NOT_AUTHORITATIVE"
        if quality.state == ContourState.COMPLETE:
            quality.state = ContourState.PARTIAL

    return list(items.values()), quality, end_confirmed, explicit_empty

