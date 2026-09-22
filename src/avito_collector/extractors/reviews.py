from __future__ import annotations

import logging
import re
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from .common import abs_url, absent, known, unknown
from ..enums import Contour, ContourState, ObservationState, ReviewIdentityQuality, StopReason
from ..identity import review_identity, stable_item_id
from ..models import ContourQuality, ObservedValue, Review
from ..quality import assess_list_contour

_logger = logging.getLogger("avito_collector")

REVIEW_SELECTORS = (
    '[data-marker="review"]',
    '[data-marker*="review-item"]',
    '[data-marker*="review/card"]',
    'article[data-review-id]',
    '[data-review-id]',
)
EMPTY_EVIDENCE_SELECTORS = (
    '[data-marker*="reviews-empty"]',
    '[data-marker*="review-empty"]',
    '[data-marker="empty-state"]',
)
END_EVIDENCE_SELECTORS = (
    '[data-marker*="reviews-end"]',
    '[data-marker*="end-of-list"]',
)
EMPTY_PATTERNS = ("отзывов пока нет", "нет отзывов", "пока никто не оставил отзыв")
END_PATTERNS = ("вы посмотрели все отзывы", "больше отзывов нет")
_DATE_LINE_RE = re.compile(
    r"(?:^|\b)(?:сегодня|вчера|\d{1,2}\s+(?:января|февраля|марта|апреля|мая|июня|июля|августа|сентября|октября|ноября|декабря)(?:\s+\d{4})?)(?:\b|$)",
    re.I,
)
_UI_ONLY_LINES = {
    "показать целиком",
    "показать полностью",
    "читать полностью",
    "развернуть",
    "свернуть",
}


def _canonical_text(value: str | None) -> str | None:
    if value is None:
        return None
    lines: list[str] = []
    for raw in str(value).replace("\u00a0", " ").splitlines():
        line = re.sub(r"[ \t]+", " ", raw).strip()
        if not line or line.casefold() in _UI_ONLY_LINES:
            continue
        lines.append(line)
    result = "\n".join(lines).strip()
    return result or None


def _reviews_section_visible(page) -> bool:
    """True only when review *content* is visible, not merely a seller navigation tab."""
    try:
        payload = page.evaluate(
            r"""
            () => {
              const norm=(v)=>(v||'').replace(/\u00a0/g,' ').replace(/[ \t]+/g,' ').trim();
              const visible=(el)=>!!(el&&el.getClientRects&&el.getClientRects().length);
              const heads=Array.from(document.querySelectorAll('h1,h2,h3,h4,h5,h6,[role="heading"]')).filter(visible);
              const h=heads.find(el=>/^Отзывы(?:\s+\d[\d ]*)?(?:\s+о\s+продавце)?$/i.test(norm(el.textContent)) || /^Отзывы\s+о\s+продавце/i.test(norm(el.textContent)));
              if(!h) return false;
              let cur=h.parentElement;
              for(let i=0;cur&&i<7;i++,cur=cur.parentElement){
                const t=norm(cur.innerText);
                if(/Покупатель/i.test(t)||/Отзывы без оценки/i.test(t)) return true;
              }
              return false;
            }
            """
        )
        return bool(payload)
    except Exception:
        return False


def _reviews_context_evidence(page) -> tuple[bool, str]:
    if _reviews_section_visible(page):
        return True, "review_content_visible"
    strong_empty, selector, pattern = _strong_text_evidence(page, EMPTY_EVIDENCE_SELECTORS, EMPTY_PATTERNS)
    if strong_empty:
        return True, f"explicit_empty:{selector}:{pattern}"
    try:
        state = page.evaluate(
            r"""
            () => {
              const norm=(v)=>(v||'').replace(/\u00a0/g,' ').replace(/\s+/g,' ').trim();
              const visible=(el)=>!!(el&&el.getClientRects&&el.getClientRects().length);
              const all=Array.from(document.querySelectorAll('body *')).filter(visible);
              const reviewRe=/^Отзывы(?:\s+\d[\d ]*)?(?:\s+о\s+продавце)?$/i;
              const tabs=all.filter(el=>reviewRe.test(norm(el.innerText)) && norm(el.innerText).length<100);
              const active=tabs.some(el=>{
                const clickable=el.closest('a,button,[role="tab"]')||el;
                const cls=String(clickable.getAttribute?.('class')||'').toLowerCase();
                return clickable.getAttribute?.('aria-selected')==='true' || clickable.getAttribute?.('aria-current')==='page' || /active|selected|current/.test(cls);
              });
              const buyers=all.filter(el=>/Покупатель/i.test(norm(el.innerText)) && norm(el.innerText).length<500).length;
              const dedicatedHeading=Array.from(document.querySelectorAll('h1,h2,h3,h4,h5,h6,[role="heading"]')).filter(visible)
                .some(el=>reviewRe.test(norm(el.textContent)));
              return {active,buyers,dedicatedHeading};
            }
            """
        )
        if isinstance(state, dict):
            if state.get("active") and int(state.get("buyers") or 0) > 0:
                return True, "active_review_tab_with_rows"
            if state.get("active") and state.get("dedicatedHeading"):
                return True, "active_review_tab_with_heading"
    except Exception:
        pass
    return False, "review_context_not_confirmed"


def _generic_review_payloads(page) -> dict:
    """Extract one bounded semantic card per visible review.

    The algorithm anchors on local "Покупатель" metadata and chooses the largest ancestor that
    still contains exactly one buyer/date identity. This bounded one-review region remains stable
    when "Показать целиком" expands/collapses and cannot swallow neighbouring review cards.
    """
    script = r"""
    () => {
      const compact=(v)=>(v||'').replace(/\u00a0/g,' ').replace(/[ \t]+/g,' ').trim();
      const raw=(el)=>(el?.innerText||'').replace(/\u00a0/g,' ');
      const visible=(el)=>!!(el&&el.getClientRects&&el.getClientRects().length);
      const countBuyer=(t)=>(t.match(/Покупатель/gi)||[]).length;
      const hasDate=(t)=>/(?:^|\n|\s)(?:сегодня|вчера|\d{1,2}\s+(?:января|февраля|марта|апреля|мая|июня|июля|августа|сентября|октября|ноября|декабря)(?:\s+\d{4})?)(?=\s|[·•—,;:]|$)/i.test(t||'');
      const heads=Array.from(document.querySelectorAll('h1,h2,h3,h4,h5,h6,[role="heading"]')).filter(visible);
      const reviewHeading=heads.find(h=>/^Отзывы(?:\s+\d[\d ]*)?(?:\s+о\s+продавце)?$/i.test(compact(h.textContent)) || /^Отзывы\s+о\s+продавце/i.test(compact(h.textContent)));
      if(!reviewHeading) return {rows:[],section_found:false,unrated_heading_seen:false,load_more_visible:false,section_boundary:false,scroll_height:document.body.scrollHeight};

      let scope=reviewHeading.parentElement||document.body;
      for(let i=0;scope&&i<8;i++,scope=scope.parentElement){
        const t=raw(scope);
        if(countBuyer(t)>=1 && t.length<250000) break;
      }
      scope=scope||document.body;
      const unratedHeading=heads.find(h=>/^Отзывы без оценки/i.test(compact(h.textContent)));

      const leaves=Array.from(scope.querySelectorAll('*')).filter(el=>{
        if(!visible(el)) return false;
        const t=compact(el.innerText);
        if(!t || !/Покупатель/i.test(t) || t.length>450) return false;
        return !Array.from(el.children||[]).some(ch=>/Покупатель/i.test(compact(ch.innerText)));
      });

      const rows=[]; const used=new Set(); const chosen=[];
      for(const leaf of leaves){
        let card=null; let cur=leaf;
        for(let depth=0;cur&&depth<12;depth++,cur=cur.parentElement){
          const t=raw(cur); const buyers=countBuyer(t);
          if(buyers>1) break;
          const lines=t.split(/\r?\n/).map(x=>compact(x)).filter(Boolean);
          const substantial=t.length>=35 && lines.length>=3;
          // Choose the *smallest* bounded ancestor that already contains the date plus enough
          // card content. This prevents a temporarily single visible review from escalating to
          // the entire reviews section/page. Deal-status text is intentionally not required:
          // unrated Avito rows and some rated layouts omit that literal.
          if(buyers===1 && substantial && hasDate(t)){ card=cur; break; }
          const parent=cur.parentElement;
          if(!parent || countBuyer(raw(parent))>1) break;
        }
        if(!card || used.has(card)) continue;
        used.add(card); chosen.push(card);
        const text=raw(card).trim();
        const contentTruncated = Array.from(card.querySelectorAll('button,a,[role="button"]')).some(el => {
          const t = compact(el.innerText).toLowerCase();
          return ['показать целиком','показать полностью','читать полностью','развернуть'].includes(t);
        });
        const anchors=Array.from(card.querySelectorAll('a[href]')).slice(0,30).map(a=>({href:a.href,text:compact(a.innerText)}));
        const labelNodes=Array.from(card.querySelectorAll('[aria-label],[title],img[alt]')).slice(0,160);
        const labels=labelNodes.map(el=>compact(el.getAttribute('aria-label')||el.getAttribute('title')||el.getAttribute('alt'))).filter(Boolean);
        const ratingNodes=Array.from(card.querySelectorAll('[data-marker*="rating"],[class*="rating"],[data-marker*="star"],[class*="star"],[aria-label*="из 5"],[aria-label*="/ 5"]')).slice(0,180);
        const ratingTexts=ratingNodes.map(el=>compact((el.getAttribute&&el.getAttribute('aria-label'))||el.innerText||el.textContent)).filter(Boolean);
        let starRating=null; let starEvidence=null; let starDebug=[];
        const rgb=(v)=>{const m=(v||'').match(/rgba?\((\d+),\s*(\d+),\s*(\d+)/i); return m?[+m[1],+m[2],+m[3]]:null;};
        const saturation=(rgbv)=>{
          if(!rgbv) return 0; const mx=Math.max(...rgbv),mn=Math.min(...rgbv); return mx===0?0:(mx-mn)/mx;
        };
        const starDescriptor=(el)=>{
          const nodes=[el,...Array.from(el.querySelectorAll?.('*')||[]).slice(0,50)];
          const chunks=[]; let activeHint=false; let inactiveHint=false; let coloredHint=false;
          for(const n of nodes){
            const attrValues=['class','style','fill','stroke','opacity','data-state','data-status','data-marker','href','xlink:href']
              .map(k=>String(n.getAttribute?.(k)||'')).filter(Boolean).join(';').toLowerCase();
            const ariaChecked=String(n.getAttribute?.('aria-checked')||'').toLowerCase();
            const ariaSelected=String(n.getAttribute?.('aria-selected')||'').toLowerCase();
            const ariaCurrent=String(n.getAttribute?.('aria-current')||'').toLowerCase();
            const useHref=n.matches?.('use')?(n.getAttribute('href')||n.getAttribute('xlink:href')||''):'';
            let st=null, bef=null, aft=null;
            try{st=getComputedStyle(n); bef=getComputedStyle(n,'::before'); aft=getComputedStyle(n,'::after');}catch(_){}
            const styleSig=[st?.color,st?.fill,st?.stroke,st?.opacity,st?.backgroundColor,st?.backgroundImage,st?.clipPath,
                            bef?.color,bef?.backgroundColor,bef?.backgroundImage,bef?.content,
                            aft?.color,aft?.backgroundColor,aft?.backgroundImage,aft?.content].filter(Boolean).join('|').toLowerCase();
            const combined=`${attrValues}|${useHref}|${styleSig}`;
            const explicitActive = ariaChecked==='true' || ariaSelected==='true' || ariaCurrent==='true' || ariaCurrent==='page';
            const explicitInactive = ariaChecked==='false' || ariaSelected==='false';
            if((explicitActive || /(?:^|[^a-z])(filled|active|selected|checked|full|positive|rating[_-]?on|star[_-]?on)(?:[^a-z]|$)/.test(combined)) && !/(unfilled|inactive|unchecked|empty|disabled|outline|rating[_-]?off|star[_-]?off)/.test(combined)) activeHint=true;
            if(explicitInactive || /(unfilled|inactive|unchecked|empty|disabled|outline|rating[_-]?off|star[_-]?off)/.test(combined)) inactiveHint=true;
            for(const color of [st?.color,st?.fill,st?.stroke,bef?.color,bef?.backgroundColor,aft?.color,aft?.backgroundColor]){
              const c=rgb(color); if(c && saturation(c)>0.35 && Math.max(...c)-Math.min(...c)>45) coloredHint=true;
            }
            chunks.push(combined.slice(0,700));
          }
          const signature=chunks.join('||').replace(/\s+/g,' ').slice(0,3500);
          return {signature,activeHint,inactiveHint,coloredHint};
        };
        const resolveFiveStars=(stars,source)=>{
          if(starRating!==null || stars.length!==5) return;
          const desc=stars.map(starDescriptor);
          starDebug=desc.map((d,i)=>({i:i+1,a:d.activeHint,n:d.inactiveHint,c:d.coloredHint,s:d.signature.slice(0,260)}));
          // Strong explicit per-star state always wins.
          if(desc.every(d=>d.activeHint&&!d.inactiveHint)){
            starRating=5; starEvidence=`${source}:explicit_active=5/5`; return;
          }
          let prefix=0;
          while(prefix<5 && desc[prefix].activeHint && !desc[prefix].inactiveHint) prefix++;
          if(prefix>=1 && prefix<5 && desc.slice(prefix).every(d=>d.inactiveHint && !d.activeHint)){
            starRating=prefix; starEvidence=`${source}:explicit_transition=${prefix}/5`; return;
          }
          // DOM/SVG/CSS often differs only deep in <use>/<path>/pseudo style.  Compare complete
          // bounded subtree signatures, not just the wrapper style used in v3.4.
          const sigs=desc.map(d=>d.signature);
          const first=sigs[0]; let samePrefix=1;
          while(samePrefix<5 && sigs[samePrefix]===first) samePrefix++;
          const tail=new Set(sigs.slice(samePrefix));
          if(samePrefix>=1 && samePrefix<5 && tail.size===1 && !tail.has(first)){
            starRating=samePrefix; starEvidence=`${source}:subtree_transition=${samePrefix}/5`; return;
          }
          // Five identical stars are accepted as 5 only with positive visual evidence.  Uniform
          // wrappers without a filled/coloured/active cue remain UNKNOWN rather than guessed.
          if(samePrefix===5 && desc.every(d=>d.coloredHint || (d.activeHint&&!d.inactiveHint))){
            starRating=5; starEvidence=`${source}:uniform_positive_visual_state=5/5`; return;
          }
        };

        // First: exactly five ordinal accessibility nodes. These are stable across several Avito
        // DOM variants, but their ordinals are positions, not ratings; rating comes from state.
        const ordinalStars=labelNodes.filter(el=>{
          const label=compact(el.getAttribute('aria-label')||el.getAttribute('title')||el.getAttribute('alt'));
          return /^[1-5](?:[.,]\d)?\s*(?:из|\/)\s*5$/i.test(label);
        }).slice(0,12);
        if(ordinalStars.length===5) resolveFiveStars(ordinalStars,'ordinal_stars');

        // Second: local SVG/icon groups. Use the nearest five star-like visible nodes, including
        // deep <use href="#star-filled"> / <path> differences that v3.4 missed.
        if(starRating===null){
          const starLike=Array.from(card.querySelectorAll('svg,[data-marker*="star"],[class*="star"]')).filter(visible).filter(el=>{
            const d=starDescriptor(el).signature.toLowerCase();
            return /star|rating|score|reit|оцен|звезд|звёзд/.test(d);
          });
          const unique=[]; const seenStar=new Set();
          for(const el of starLike){
            const key=el; if(seenStar.has(key)) continue; seenStar.add(key); unique.push(el); if(unique.length>=5) break;
          }
          if(unique.length===5) resolveFiveStars(unique,'star_icons');
        }

        // Finally, explicit single-value rating labels/data attributes are authoritative and do
        // not depend on icon painting. Exclude ordinal 1..5 labels as a group.
        if(starRating===null){
          const explicit=[];
          for(const el of [card,...Array.from(card.querySelectorAll('[aria-label],[title],[data-rating],[data-score],[data-value]')).slice(0,220)]){
            const vals=[el.getAttribute?.('aria-label'),el.getAttribute?.('title'),el.getAttribute?.('data-rating'),el.getAttribute?.('data-score'),el.getAttribute?.('data-value')].filter(Boolean);
            for(const rawv of vals){
              const txt=compact(rawv); let m=null;
              if((m=txt.match(/(?:рейтинг|оценка)\s*[:=\-]?\s*([1-5](?:[.,]\d)?)(?:\s*(?:из|\/)\s*5)?/i))) explicit.push({v:+m[1].replace(',','.'),e:txt});
              else if((m=txt.match(/^([1-5](?:[.,]\d)?)\s*(?:звезд|звёзд|stars?)$/i))) explicit.push({v:+m[1].replace(',','.'),e:txt});
            }
          }
          const vals=[...new Set(explicit.map(x=>x.v))];
          if(vals.length===1){starRating=vals[0];starEvidence=`explicit_rating:${explicit[0].e}`;}
        }
        let nativeId=card.getAttribute('data-review-id')||null;
        if(!nativeId){const n=card.querySelector('[data-review-id]'); if(n) nativeId=n.getAttribute('data-review-id');}
        const unrated=!!(unratedHeading && (unratedHeading.compareDocumentPosition(card)&Node.DOCUMENT_POSITION_FOLLOWING));
        const token=String(rows.length);
        try{card.setAttribute('data-aicc-review-card',token);}catch(_){}
        rows.push({text,anchors,labels,rating_texts:ratingTexts,star_rating:starRating,star_evidence:starEvidence,star_debug:starDebug,native_id:nativeId,unrated,row_index:rows.length,dom_token:token,bounded_card:true,content_truncated:contentTruncated});
      }

      const buttons=Array.from(scope.querySelectorAll('button,a,[role="button"]')).filter(el=>{
        if(!visible(el)) return false;
        const t=compact(el.innerText).toLowerCase();
        return /^(показать (ещ[её]|больше)|ещ[её] отзыв|загрузить ещ[её])/.test(t);
      });
      const last=chosen.length?chosen[chosen.length-1]:null;
      const footer=document.querySelector('footer');
      const boundary=!!(last && footer && (last.compareDocumentPosition(footer)&Node.DOCUMENT_POSITION_FOLLOWING));
      return {rows,section_found:true,unrated_heading_seen:!!unratedHeading,load_more_visible:buttons.length>0,section_boundary:boundary,footer_boundary:boundary,scroll_height:document.body.scrollHeight};
    }
    """
    try:
        result = page.evaluate(script)
        return result if isinstance(result, dict) else {"rows": []}
    except Exception:
        return {"rows": []}


def _payload_rating(payload: dict):
    if payload.get("unrated"):
        return ObservedValue(ObservationState.NOT_APPLICABLE)
    star_rating = payload.get('star_rating')
    if isinstance(star_rating, (int, float)) and 1 <= float(star_rating) <= 5:
        return known(
            float(star_rating),
            "semantic_review_rating_visual",
            str(payload.get('star_evidence') or f'active_stars={star_rating}'),
        )
    candidates = list(payload.get("labels") or []) + list(payload.get("rating_texts") or [])
    patterns = (
        r"([1-5](?:[.,]\d)?)\s*(?:из|/)\s*5",
        r"(?:рейтинг|оценка)\s*[:\-]?\s*([1-5](?:[.,]\d)?)\b",
        r"\b([1-5](?:[.,]\d)?)\s*(?:звезд|звёзд|звезды|звезды|star)",
    )
    values: set[float] = set()
    evidence: list[str] = []
    for raw in candidates:
        for pattern in patterns:
            match = re.search(pattern, str(raw), re.I)
            if match:
                try:
                    value = float(match.group(1).replace(",", "."))
                except ValueError:
                    continue
                if 1 <= value <= 5:
                    values.add(value)
                    evidence.append(str(raw))
    # A set {1,2,3,4,5} is a common accessibility representation of five star icons.  Without
    # visual-state evidence it is ambiguous, but it is not five contradictory business ratings.
    if values == {1.0, 2.0, 3.0, 4.0, 5.0}:
        return unknown("semantic_review_rating", "five_ordinal_star_labels_without_visual_state")
    if len(values) == 1:
        value = next(iter(values))
        return known(value, "semantic_review_rating", " | ".join(evidence[:5]))
    if len(values) > 1:
        return unknown("semantic_review_rating", f"contradictory_values={sorted(values)}")
    return unknown("review_rating_not_found")


def _payload_item(payload: dict, base: str):
    for anchor in payload.get("anchors") or []:
        href = anchor.get("href") or ""
        if not href or not re.search(r"_(\d{6,})(?:[/?#]|$)", href):
            continue
        if "support.avito.ru" in href or "/articles/" in href or "/brands/" in href:
            continue
        candidate = abs_url(base, href)
        return candidate, stable_item_id(candidate), (anchor.get("text") or "").strip() or None
    return None, None, None


def _parse_semantic_review_payload(payload: dict, idx: int, base: str, seller_name: str | None = None):
    raw = str(payload.get("text") or "").replace("\u00a0", " ").strip()
    lines = [re.sub(r"[ \t]+", " ", line).strip() for line in raw.splitlines() if line.strip()]
    if not lines:
        return None

    buyer_idx = next((i for i, line in enumerate(lines) if "Покупатель" in line), None)
    author = lines[0] if buyer_idx is None or buyer_idx == 0 else lines[max(0, buyer_idx - 1)]

    date = None
    for line in lines[: max(8, (buyer_idx or 0) + 3)]:
        match = _DATE_LINE_RE.search(line)
        if match:
            date = match.group(0).strip()
            break

    deal_status = None
    meta_idx = None
    for i, line in enumerate(lines):
        m = re.search(
            r"(Сделка состоялась|Сделка сорвалась|Сделка не состоялась|Не договорились|Товар не куплен)",
            line,
            re.I,
        )
        if m:
            deal_status = m.group(1)
            meta_idx = i
            break

    item_url, item_id, item_title_anchor = _payload_item(payload, base)
    item_title = item_title_anchor
    if meta_idx is not None:
        meta = lines[meta_idx]
        tail = re.split(
            r"Сделка состоялась|Сделка сорвалась|Сделка не состоялась|Не договорились|Товар не куплен",
            meta,
            maxsplit=1,
            flags=re.I,
        )[-1]
        tail = re.sub(r"^[\s·•—:-]+", "", tail).strip()
        if tail and tail.lower() != "покупатель":
            item_title = item_title or tail

    reply_start = None
    seller_norm = re.sub(r"\s+", " ", seller_name or "").strip().casefold()
    for i, line in enumerate(lines):
        ln = re.sub(r"\s+", " ", line).strip().casefold()
        if ln in {"ответ продавца", "ответ от продавца"}:
            reply_start = i
            break
        if seller_norm and (ln == seller_norm or (len(seller_norm) >= 12 and seller_norm in ln)):
            reply_start = i
            break

    body_start = (meta_idx + 1) if meta_idx is not None else ((buyer_idx + 1) if buyer_idx is not None else 1)
    body_end = reply_start if reply_start is not None else len(lines)
    review_lines = [line for line in lines[body_start:body_end] if line != author and not (date and line == date)]
    if item_title:
        item_norm = re.sub(r'\s+', ' ', item_title).strip().casefold()
        review_lines = [
            line for line in review_lines
            if re.sub(r'\s+', ' ', line).strip().casefold() != item_norm
        ]
    review_text = _canonical_text("\n".join(review_lines))

    reply = None
    reply_date = None
    if reply_start is not None:
        tail = lines[reply_start + 1 :]
        for i, line in enumerate(tail[:4]):
            m = _DATE_LINE_RE.search(line)
            if m:
                reply_date = m.group(0).strip()
                tail = tail[i + 1 :]
                break
        reply = _canonical_text("\n".join(tail))

    native = payload.get("native_id") or None
    key, identity_quality = review_identity(native, author, date, item_id, idx)
    review = Review(key, identity_quality, native_review_id=native)
    review.rating = _payload_rating(payload)
    review.review_date = known(date, "semantic_review_card") if date else unknown("review_date_not_found")
    review.review_text = known(review_text, "semantic_review_card") if review_text else unknown("review_text_not_found")
    review.author_display_name = known(author, "semantic_review_card") if author else unknown("review_author_not_found")
    review.item_title = known(item_title, "semantic_review_card") if item_title else unknown("review_item_not_found")
    review.item_url = known(item_url, "semantic_review_card") if item_url else unknown("review_item_not_found")
    review.item_id = known(item_id, "semantic_review_card") if item_id else unknown("review_item_not_found")
    if reply:
        review.seller_reply = known(reply, "semantic_review_card")
    elif payload.get("bounded_card") and not payload.get("content_truncated"):
        # Positive absence evidence is allowed only for a bounded, fully rendered review card.
        # If the card exposes a "show full" affordance we retain UNKNOWN because the hidden
        # content may not have been observed yet.
        review.seller_reply = absent("bounded_semantic_review_card", "seller reply not present in fully rendered review card")
    else:
        review.seller_reply = unknown("reply_absence_not_proven")
    review.seller_reply_date = (
        known(reply_date, "semantic_review_card")
        if reply and reply_date
        else (
            unknown("reply_date_not_found")
            if reply
            else (
                ObservedValue(ObservationState.NOT_APPLICABLE)
                if review.seller_reply.state == ObservationState.ABSENT_CONFIRMED
                else unknown("reply_date_not_applicable_not_proven")
            )
        )
    )
    review.helpful_count = unknown("helpful_count_not_displayed_or_not_parsed")
    review.deal_status = known(deal_status, "semantic_review_card") if deal_status else unknown("deal_status_not_found")
    return review


def semantic_review_card_locators(page, seller_name: str | None = None):
    """Return canonical semantic Review objects paired with their temporary DOM locators."""
    meta = _generic_review_payloads(page)
    result = []
    for i, payload in enumerate(meta.get("rows") or []):
        review = _parse_semantic_review_payload(payload, i, getattr(page, "url", ""), seller_name=seller_name)
        token = payload.get("dom_token")
        if review is None or token is None:
            continue
        try:
            locator = page.locator(f'[data-aicc-review-card="{token}"]').first
            if locator.count():
                result.append((review, locator))
        except Exception:
            continue
    return result


def _query_reviews_url(url: str) -> str:
    split = urlsplit(url)
    query = dict(parse_qsl(split.query))
    query["tab"] = "reviews"
    return urlunsplit((split.scheme, split.netloc, split.path, urlencode(query), split.fragment))


def _review_nav_candidates(page) -> list[dict]:
    """Resolve real review-tab interaction targets from the visible ``Отзывы N`` label.

    Avito uses several tab implementations: semantic buttons/anchors, React delegated click
    handlers on plain containers, and text leaves whose click bubbles to an ancestor.  Candidate
    discovery therefore keeps both semantic ancestors and the exact visible text leaf.  A click
    is never considered successful until ``_reviews_context_evidence`` proves review content.
    """
    script = r"""
    () => {
      const norm=(v)=>(v||'').replace(/\u00a0/g,' ').replace(/[ \t]+/g,' ').trim();
      const visible=(el)=>!!(el&&el.getClientRects&&el.getClientRects().length);
      const reviewRe=/^Отзывы(?:\s+\d[\d ]*)?(?:\s+о\s+продавце)?$/i;
      const leaves=Array.from(document.querySelectorAll('body *')).filter(el=>{
        if(!visible(el)) return false; const t=norm(el.innerText);
        if(!t||t.length>120||!reviewRe.test(t)) return false;
        return !Array.from(el.children||[]).some(ch=>reviewRe.test(norm(ch.innerText)));
      });
      const out=[]; const usedTargets=new Set(); const usedLabels=new Set();
      const add=(target,leaf,kind,priority)=>{
        if(!target||!visible(target)||usedTargets.has(target)) return false;
        const text=norm(leaf.innerText)||norm(target.innerText);
        let bbox=null; try{const r=target.getBoundingClientRect();bbox={x:r.x,y:r.y,w:r.width,h:r.height};}catch(_){}
        // Multiple nested DOM nodes can expose the same visible label.  Keep only the highest
        // quality interaction target for that rendered label/position; otherwise one tab may be
        // attempted four times (button + pointer ancestor + text leaf + hit-test target).
        const labelKey=[text,Math.round(bbox?.x||0),Math.round(bbox?.y||0),Math.round(bbox?.w||0),Math.round(bbox?.h||0)].join('|');
        if(usedLabels.has(labelKey)) return false;
        const href=target.href||target.getAttribute?.('href')||null;
        const role=target.getAttribute?.('role')||null;
        const token=String(out.length); try{target.setAttribute('data-aicc-review-nav',token);}catch(_){}
        let cursor=null; try{cursor=getComputedStyle(target).cursor;}catch(_){}
        usedTargets.add(target); usedLabels.add(labelKey);
        out.push({token,text,href,tag:target.tagName,role,kind,priority,bbox,cursor});
        return true;
      };
      for(const leaf of leaves){
        let chosen=false;
        // 1) Prefer the nearest genuine semantic ancestor.  One visible tab should produce one
        // candidate; fallback event strategies live in _click_review_nav rather than duplicate
        // candidate rows.
        let cur=leaf;
        for(let d=0;cur&&d<10&&!chosen;d++,cur=cur.parentElement){
          if(cur.matches?.('a[href],button,[role="tab"],[role="button"],[tabindex],[onclick]')) chosen=add(cur,leaf,'semantic_ancestor',d);
        }
        // 2) Some React tabs expose pointer cursor but no semantic attributes.
        cur=leaf;
        for(let d=0;cur&&d<10&&!chosen;d++,cur=cur.parentElement){
          try{if(getComputedStyle(cur).cursor==='pointer') chosen=add(cur,leaf,'pointer_ancestor',20+d);}catch(_){}
        }
        // 3) Clickable descendants in a wrapping tab row (rare inverted DOM structure).
        for(let host=leaf.parentElement,d=0;host&&d<5&&!chosen;d++,host=host.parentElement){
          for(const child of Array.from(host.querySelectorAll?.('a[href],button,[role="tab"],[role="button"],[tabindex],[onclick]')||[])){
            if(visible(child) && reviewRe.test(norm(child.innerText)) && add(child,leaf,'semantic_descendant',10+d)){chosen=true;break;}
          }
        }
        // 4) If no semantic target exists, use the actual hit-test node when it differs from the
        // text leaf. This covers overlays while still yielding one candidate.
        if(!chosen){
          try{
            const r=leaf.getBoundingClientRect(); const hit=document.elementFromPoint(r.left+r.width/2,r.top+r.height/2);
            if(hit && hit!==leaf) chosen=add(hit,leaf,'hit_test_target',60);
          }catch(_){}
        }
        // 5) Last resort: the exact text leaf. Pointer/click events bubble to unmarked delegated
        // React ancestors, which is required by one observed Avito tab variant.
        if(!chosen) add(leaf,leaf,'text_leaf_bubble',80);
      }
      return out.sort((a,b)=>a.priority-b.priority);
    }
    """
    try:
        rows = page.evaluate(script)
        return rows if isinstance(rows, list) else []
    except Exception:
        return []


def _click_review_nav(page, candidate: dict) -> bool:
    """Try bounded UI interaction strategies for one review-tab candidate.

    This is normal user-interface interaction, not an access-control bypass.  Each strategy only
    dispatches ordinary pointer/click events to the visible review label/ancestor; downstream
    code still requires positive review-context evidence before collection starts.
    """
    token = str(candidate.get("token") or "")
    if not token:
        return False
    try:
        loc = page.locator(f'[data-aicc-review-nav="{token}"]').first
        if not loc.count() or not loc.is_visible():
            return False
        try:
            loc.scroll_into_view_if_needed(timeout=3000)
        except Exception:
            pass
        # Native Playwright click first because it most closely matches a user click.
        for force in (False, True):
            try:
                loc.click(timeout=6000, force=force)
                return True
            except Exception:
                pass
        # React delegated listeners can sit on an unmarked ancestor.  Dispatch a complete
        # bubbling pointer/mouse sequence on the exact visible target.
        try:
            clicked = page.evaluate(
                r"""
                (token) => {
                  const el=document.querySelector(`[data-aicc-review-nav="${token}"]`); if(!el) return false;
                  const opts={bubbles:true,cancelable:true,view:window};
                  for(const type of ['pointerdown','mousedown','pointerup','mouseup','click']){
                    try{el.dispatchEvent(type.startsWith('pointer')?new PointerEvent(type,opts):new MouseEvent(type,opts));}catch(_){try{el.dispatchEvent(new MouseEvent(type,opts));}catch(__){}}
                  }
                  return true;
                }
                """,
                token,
            )
            if clicked:
                return True
        except Exception:
            pass
        # Last bounded strategy: physical click at the current element centre.
        try:
            box = loc.bounding_box()
            if box and box.get('width', 0) > 0 and box.get('height', 0) > 0:
                page.mouse.click(box['x'] + box['width'] / 2, box['y'] + box['height'] / 2)
                return True
        except Exception:
            pass
    except Exception:
        return False
    return False



def _dispatch_review_nav_fallback(page, candidate: dict) -> bool:
    """Dispatch bubbling pointer events after a native click returned but did not switch tabs."""
    token = str(candidate.get("token") or "")
    if not token:
        return False
    try:
        ok = bool(page.evaluate(
            r"""
            (token) => {
              const el=document.querySelector(`[data-aicc-review-nav="${token}"]`); if(!el) return false;
              const r=el.getBoundingClientRect();
              const opts={bubbles:true,cancelable:true,view:window,clientX:r.left+r.width/2,clientY:r.top+r.height/2};
              for(const type of ['pointerdown','mousedown','pointerup','mouseup','click']){
                try{el.dispatchEvent(type.startsWith('pointer')?new PointerEvent(type,opts):new MouseEvent(type,opts));}
                catch(_){try{el.dispatchEvent(new MouseEvent(type,opts));}catch(__){}}
              }
              return true;
            }
            """,
            token,
        ))
        if ok:
            page.wait_for_timeout(350)
            return True
    except Exception:
        pass
    try:
        loc=page.locator(f'[data-aicc-review-nav="{token}"]').first
        box=loc.bounding_box() if loc.count() and loc.is_visible() else None
        if box:
            page.mouse.click(box['x']+box['width']/2, box['y']+box['height']/2)
            return True
    except Exception:
        pass
    return False

def _wait_reviews_context(session, attempts: int = 10, delay_ms: int = 500) -> tuple[bool, str]:
    reason = "review_context_not_confirmed"
    for _ in range(attempts):
        try:
            session.assert_access()
            confirmed, reason = _reviews_context_evidence(session.page)
            if confirmed:
                return True, reason
            session.page.wait_for_timeout(delay_ms)
        except Exception as exc:
            reason = f"context_wait_error:{type(exc).__name__}"
            break
    return False, reason


def _enter_reviews_context(session, seller_url: str) -> tuple[str, bool, str]:
    page = session.page
    if page.url.rstrip("/") != seller_url.rstrip("/"):
        session.goto(seller_url)
        page = session.page
    if _reviews_section_visible(page):
        return page.url, True, "embedded_reviews_section"

    # Re-resolve candidates after each failed attempt because SPA clicks may rerender the seller
    # navigation even when review context was not reached.  Limit attempts to keep navigation
    # deterministic and bounded.
    attempted: set[tuple[str, str, str]] = set()
    for _round in range(3):
        candidates = _review_nav_candidates(session.page)
        fresh = []
        for c in candidates:
            key = (str(c.get('text') or ''), str(c.get('href') or ''), str(c.get('kind') or ''))
            if key not in attempted:
                attempted.add(key); fresh.append(c)
        if not fresh:
            break
        for candidate in fresh[:12]:
            href = candidate.get("href")
            try:
                clicked = _click_review_nav(session.page, candidate)
                if clicked:
                    session.page.wait_for_timeout(700)
                    session.assert_access()
                    confirmed, reason = _wait_reviews_context(session, attempts=7, delay_ms=450)
                    if confirmed:
                        return session.page.url, True, f"interface_click:{candidate.get('kind')}:{candidate.get('tag')}:{reason}"
                    # A native click can return successfully even when React delegates the real
                    # handler to an unmarked ancestor/overlay. Try one bubbling/pointer fallback
                    # on the same visible target before abandoning this candidate.
                    if _dispatch_review_nav_fallback(session.page, candidate):
                        confirmed, reason = _wait_reviews_context(session, attempts=7, delay_ms=450)
                        if confirmed:
                            return session.page.url, True, f"interface_bubble:{candidate.get('kind')}:{candidate.get('tag')}:{reason}"
                # A public href can still be stronger than the synthesized ?tab=reviews fallback.
                if href:
                    session.goto(abs_url(seller_url, href))
                    confirmed, reason = _wait_reviews_context(session, attempts=10, delay_ms=450)
                    if confirmed:
                        return session.page.url, True, f"interface_href:{candidate.get('kind')}:{candidate.get('tag')}:{reason}"
                # If an unsuccessful strategy navigated away from the seller, restore the seller
                # page before candidate discovery is repeated.
                if not _reviews_section_visible(session.page) and session.page.url.rstrip('/') != seller_url.rstrip('/'):
                    try:
                        session.goto(seller_url)
                    except Exception:
                        pass
            except Exception:
                try:
                    if session.page.url.rstrip('/') != seller_url.rstrip('/'):
                        session.goto(seller_url)
                except Exception:
                    pass
                continue

    # Compatibility fallback.  It is never authoritative unless the resulting page independently
    # proves review context.  Keeping this fallback preserves support for older storefronts while
    # preventing a query parameter from masquerading as a successful tab transition.
    fallback = _query_reviews_url(getattr(session.page, "url", "") or seller_url)
    try:
        session.goto(fallback)
        confirmed, reason = _wait_reviews_context(session, attempts=6, delay_ms=500)
        return session.page.url, confirmed, f"query_tab_fallback:{reason}"
    except Exception:
        return getattr(session.page, "url", fallback), False, "query_tab_fallback:navigation_failed"

def reviews_url(url: str) -> str:
    return _query_reviews_url(url)


def _blocks(page):
    for selector in REVIEW_SELECTORS:
        try:
            locator = page.locator(selector)
            if locator.count():
                return locator, selector
        except Exception:
            continue
    return None, None


def _first_text(block, selectors):
    for selector in selectors:
        try:
            locator = block.locator(selector).first
            if locator.count():
                text = (locator.inner_text() or "").strip()
                if text:
                    return text, locator, selector
        except Exception:
            continue
    return None, None, None


def _strong_text_evidence(page, selectors, patterns):
    for selector in selectors:
        try:
            locator = page.locator(selector)
            for i in range(locator.count()):
                text = (locator.nth(i).inner_text() or "").strip().lower()
                for pattern in patterns:
                    if pattern in text:
                        return True, selector, pattern
        except Exception:
            continue
    return False, None, None


def _weak_body_match(page, patterns):
    try:
        body = (page.locator("body").inner_text() or "").lower()
    except Exception:
        return None
    return next((pattern for pattern in patterns if pattern in body), None)


def parse_review(block, idx: int, base: str, trusted_structure: bool = False):
    """Parse a site-identified review block.  Semantic fallback handles marker-less cards."""
    try:
        native = block.get_attribute("data-review-id") or block.get_attribute("id")
        author, _, _ = _first_text(block, ('[data-marker*="author"]', '[class*="author"]', '[data-marker*="name"]'))
        date = None
        try:
            time_locator = block.locator("time").first
            if time_locator.count():
                date = (time_locator.get_attribute("datetime") or time_locator.inner_text() or "").strip() or None
        except Exception:
            pass
        if not date:
            date, _, _ = _first_text(block, ('[data-marker*="date"]', '[class*="date"]'))

        rating = None
        for selector in ('[aria-label*="из 5"]', '[aria-label*="Рейтинг"]', '[data-marker*="rating"]'):
            try:
                loc = block.locator(selector).first
                if not loc.count():
                    continue
                raw = loc.get_attribute("aria-label") or loc.inner_text() or ""
                for pattern in (r"([1-5](?:[.,]\d)?)\s*(?:из|/)\s*5", r"(?:Рейтинг|Оценка)\s*([1-5](?:[.,]\d)?)"):
                    m = re.search(pattern, raw, re.I)
                    if m:
                        rating = float(m.group(1).replace(",", ".")); break
                if rating is not None:
                    break
            except Exception:
                continue

        review_text, _, review_text_source = _first_text(block, ('[data-marker*="review-text"]', '[data-marker*="text"]', '[class*="reviewText"]'))
        review_text = _canonical_text(review_text)
        if review_text is None:
            p, _, source = _first_text(block, ("p",))
            review_text = _canonical_text(p)
            review_text_source = source

        reply, reply_locator, reply_source = _first_text(block, ('[data-marker*="seller-reply"]', '[data-marker*="answer"]', '[class*="answer"]'))
        reply = _canonical_text(reply)
        reply_date = None
        if reply_locator is not None:
            try:
                reply_time = reply_locator.locator("time").first
                if reply_time.count():
                    reply_date = (reply_time.get_attribute("datetime") or reply_time.inner_text() or "").strip() or None
            except Exception:
                pass

        item_title = item_url = item_id = None
        try:
            anchors = block.locator("a[href]")
            for i in range(min(anchors.count(), 12)):
                href = anchors.nth(i).get_attribute("href")
                if not href:
                    continue
                candidate = abs_url(base, href)
                if re.search(r"_(\d{6,})(?:[/?#]|$)", candidate):
                    item_url = candidate
                    item_id = stable_item_id(candidate)
                    item_title = (anchors.nth(i).inner_text() or "").strip() or None
                    break
        except Exception:
            pass

        helpful = None
        helpful_text, _, helpful_source = _first_text(block, ('[data-marker*="helpful"]', '[class*="helpful"]'))
        if helpful_text:
            match = re.search(r"(\d[\d \t\u00a0]*)", helpful_text)
            if match:
                helpful = int(re.sub(r"\D", "", match.group(1)))
        deal_status, _, deal_source = _first_text(block, ('[data-marker*="deal-status"]', '[data-marker*="deal"]', '[class*="dealStatus"]'))

        key, identity_quality = review_identity(native, author, date, item_id, idx)
        review = Review(key, identity_quality, native_review_id=native)
        review.rating = known(rating, "review_block") if rating is not None else unknown("review_rating_not_found")
        review.review_date = known(date, "review_block") if date else unknown("review_date_not_found")
        review.review_text = known(review_text, review_text_source) if review_text else unknown("review_text_not_found")
        review.author_display_name = known(author, "review_block") if author else unknown("review_author_not_found")
        review.item_title = known(item_title, "review_block") if item_title else unknown("review_item_not_found")
        review.item_url = known(item_url, "review_block") if item_url else unknown("review_item_not_found")
        review.item_id = known(item_id, "review_block") if item_id else unknown("review_item_not_found")
        review.seller_reply = (
            known(reply, reply_source)
            if reply
            else (absent("trusted_review_structure", "seller reply marker absent") if trusted_structure else unknown("reply_absence_not_proven"))
        )
        review.seller_reply_date = (
            known(reply_date, "seller_reply_block")
            if reply and reply_date
            else (unknown("reply_date_not_found") if reply else ObservedValue(ObservationState.NOT_APPLICABLE))
        )
        review.helpful_count = known(helpful, helpful_source) if helpful is not None else unknown("helpful_count_not_displayed_or_not_parsed")
        review.deal_status = known(deal_status, deal_source) if deal_status else unknown("deal_status_not_displayed_or_not_parsed")
        return review
    except Exception as exc:
        _logger.warning(
            "Review parse failed",
            extra={"category": "PARSER", "operation": "parse_review", "entity": str(idx), "url": base, "contour": "REVIEWS", "reason": f"{type(exc).__name__}: {exc}"},
        )
        return None


def _merge_observation(old: ObservedValue, new: ObservedValue, *, mutable_text: bool = False) -> tuple[ObservedValue, bool]:
    if old.state != ObservationState.KNOWN and new.state == ObservationState.KNOWN:
        return new, False
    if old.state == ObservationState.KNOWN and new.state != ObservationState.KNOWN:
        return old, False
    if old.state != ObservationState.KNOWN and new.state != ObservationState.KNOWN:
        # NOT_APPLICABLE is stronger than UNKNOWN for the same observed card.
        if old.state == ObservationState.UNKNOWN and new.state == ObservationState.NOT_APPLICABLE:
            return new, False
        return old, False
    if old.value == new.value:
        return old, False
    if mutable_text:
        old_text = _canonical_text(str(old.value)) or ""
        new_text = _canonical_text(str(new.value)) or ""
        if old_text == new_text:
            return ObservedValue(ObservationState.KNOWN, old_text, old.source or new.source, old.evidence or new.evidence), False
        # During a single run expansion can reveal a longer version of the same text.  Prefer the
        # more complete observation without creating a new entity.
        if old_text and new_text and (old_text in new_text or new_text in old_text):
            chosen = new if len(new_text) >= len(old_text) else old
            chosen.value = new_text if len(new_text) >= len(old_text) else old_text
            return chosen, False
        # A mutable-field conflict inside one observation window is diagnostic, not new identity.
        return (new if len(new_text) > len(old_text) else old), True
    return old, True


def _merge_review(existing: Review, incoming: Review) -> tuple[Review, bool]:
    """Merge repeated DOM observations of the same canonical review identity.

    Critical identity fields may mark the row AMBIGUOUS if they conflict. Mutable text/reply
    differences never cause a second row; they are merged conservatively and can be diagnosed.
    """
    conflict = False
    identity_fields = ("author_display_name", "review_date", "item_id", "item_url")
    mutable_fields = ("review_text", "seller_reply", "seller_reply_date")
    other_fields = ("rating", "item_title", "deal_status", "helpful_count")
    for field in identity_fields:
        merged, c = _merge_observation(getattr(existing, field), getattr(incoming, field))
        setattr(existing, field, merged); conflict = conflict or c
    for field in mutable_fields:
        merged, c = _merge_observation(getattr(existing, field), getattr(incoming, field), mutable_text=field in {"review_text", "seller_reply"})
        setattr(existing, field, merged); conflict = conflict or c
    for field in other_fields:
        merged, c = _merge_observation(getattr(existing, field), getattr(incoming, field))
        setattr(existing, field, merged); conflict = conflict or c
    if existing.identity_quality != ReviewIdentityQuality.NATIVE and incoming.identity_quality == ReviewIdentityQuality.AMBIGUOUS:
        existing.identity_quality = ReviewIdentityQuality.AMBIGUOUS
    if conflict and any(
        getattr(existing, f).state == ObservationState.KNOWN and getattr(incoming, f).state == ObservationState.KNOWN and getattr(existing, f).value != getattr(incoming, f).value
        for f in identity_fields
    ):
        existing.identity_quality = ReviewIdentityQuality.AMBIGUOUS
    return existing, conflict


def _try_expand(page) -> bool:
    selectors = (
        '[data-marker*="show-more"]',
        'button:has-text("Показать ещё")',
        'button:has-text("Показать еще")',
        'button:has-text("Ещё отзывы")',
        'button:has-text("Еще отзывы")',
        'button:has-text("Загрузить ещё")',
        'button:has-text("Загрузить еще")',
    )
    for selector in selectors:
        try:
            button = page.locator(selector).first
            if button.count() and button.is_visible() and button.is_enabled():
                button.click(timeout=5000)
                page.wait_for_timeout(700)
                return True
        except Exception:
            continue
    return False



def _scroll_reviews(page) -> dict:
    """Advance the real review lazy-load surface incrementally.

    v3.4 jumped directly to ``scrollHeight``.  Some large Avito review panels load chunks through
    intersection/scroll observers and can skip rows when jumped from the top to the end.  v3.5
    advances by roughly one viewport and refreshes structural scroll evidence after layout.
    """
    script = r"""
    () => {
      const norm=(v)=>(v||'').replace(/\u00a0/g,' ').replace(/[ \t]+/g,' ').trim();
      const visible=(el)=>!!(el&&el.getClientRects&&el.getClientRects().length);
      const heads=Array.from(document.querySelectorAll('h1,h2,h3,h4,h5,h6,[role="heading"]')).filter(visible);
      const h=heads.find(el=>/^Отзывы(?:\s*\d[\d ]*)?(?:\s+о\s+продавце)?$/i.test(norm(el.textContent)) || /^Отзывы\s+о\s+продавце/i.test(norm(el.textContent)));
      let target=null;
      const lastCard=Array.from(document.querySelectorAll('[data-aicc-review-card]')).filter(visible).slice(-1)[0]||null;
      const anchor=lastCard||h;
      if(anchor){
        for(let cur=anchor.parentElement,depth=0;cur&&depth<11;cur=cur.parentElement,depth++){
          const st=getComputedStyle(cur);
          const scrollable=cur.scrollHeight>cur.clientHeight+20 && /(auto|scroll)/i.test(st.overflowY||'');
          if(scrollable){target=cur;break;}
        }
      }
      if(target){
        try{target.setAttribute('data-aicc-reviews-scroll','1');}catch(_){}
        const before=target.scrollTop,bh=target.scrollHeight,ch=target.clientHeight;
        target.scrollTop=Math.min(target.scrollHeight,target.scrollTop+Math.max(ch*0.85,650));
        return {kind:'container',before,after:target.scrollTop,before_height:bh,after_height:target.scrollHeight,client_height:ch,at_end:(target.scrollTop+ch>=target.scrollHeight-4)};
      }
      const before=window.scrollY,bh=document.body.scrollHeight,ch=window.innerHeight;
      if(lastCard){try{lastCard.scrollIntoView({block:'end',inline:'nearest'});}catch(_){} }
      window.scrollBy(0,Math.max(ch*0.75,600));
      return {kind:'window',before,after:window.scrollY,before_height:bh,after_height:document.body.scrollHeight,client_height:ch,at_end:(window.scrollY+ch>=document.body.scrollHeight-4)};
    }
    """
    try:
        result = page.evaluate(script)
        page.wait_for_timeout(900)
        result2 = page.evaluate(
            r"""
            (prior) => {
              if(!prior) return null;
              if(prior.kind==='window') return {...prior, after:window.scrollY, after_height:document.body.scrollHeight, at_end:(window.scrollY+window.innerHeight>=document.body.scrollHeight-4)};
              const el=document.querySelector('[data-aicc-reviews-scroll="1"]');
              if(!el) return prior;
              return {...prior, after:el.scrollTop, after_height:el.scrollHeight, client_height:el.clientHeight, at_end:(el.scrollTop+el.clientHeight>=el.scrollHeight-4)};
            }
            """,
            result,
        )
        return result2 if isinstance(result2, dict) else (result if isinstance(result, dict) else {})
    except Exception:
        try: page.wait_for_timeout(700)
        except Exception: pass
        return {}


def _reviews_recovery_sweep(page) -> None:
    """Bounded top→bottom sweep used only when rated rows remain below a strong badge count."""
    try:
        page.evaluate(
            r"""
            () => {
              const el=document.querySelector('[data-aicc-reviews-scroll="1"]');
              if(el){el.scrollTop=0;return;}
              window.scrollTo(0,0);
            }
            """
        )
        page.wait_for_timeout(500)
        page.evaluate(
            r"""
            () => {
              const el=document.querySelector('[data-aicc-reviews-scroll="1"]');
              if(el){el.scrollTop=el.scrollHeight;return;}
              window.scrollTo(0,document.body.scrollHeight);
            }
            """
        )
        page.wait_for_timeout(1000)
    except Exception:
        return

def crawl_reviews(session, seller_url: str, expected_count_obs, cfg, checkpoint_cb=None, seed_reviews=None, seller_name: str | None = None):
    _target_url, context_confirmed, route_source = _enter_reviews_context(session, seller_url)
    page = session.page
    reviews = {review.review_key: review for review in (seed_reviews or [])}
    failed_keys: set[str] = set()
    stable = 0
    stop = None
    end_confirmed = False
    explicit_empty = False
    container_seen = bool(reviews)
    merge_conflicts = 0
    identity_conflicts = 0
    semantic_fallback_used = False
    unrated_section_seen = False
    last_scroll_height = None
    scroll_stable = 0
    expected_reached_rounds = 0
    rating_debug_examples: list[dict] = []
    recovery_sweeps = 0

    if not context_confirmed:
        quality = ContourQuality(
            Contour.REVIEWS,
            True,
            ContourState.UNKNOWN,
            False,
            "REVIEWS_CONTEXT_NOT_CONFIRMED",
            expected_count=None,
            expected_count_state=ObservationState.UNKNOWN,
            expected_count_source=getattr(expected_count_obs, "source", None),
            collected_unique_count=len(reviews),
            parsed_count=len(reviews),
            stop_reason=StopReason.STABLE_NO_GROWTH,
            warnings=[f"Reviews route source: {route_source}", "Reviews navigation did not prove review context"],
            diagnostics={"route_source": route_source, "review_context_confirmed": False},
        )
        return list(reviews.values()), quality

    for iteration in range(cfg.max_reviews_iterations):
        session.assert_access()
        before = len(reviews)
        blocks, selector = _blocks(page)
        primary_parsed = 0
        if blocks is not None:
            container_seen = True
            for i in range(blocks.count()):
                block = blocks.nth(i)
                trusted = selector == '[data-marker="review"]' or bool(block.get_attribute("data-review-id"))
                review = parse_review(block, i, page.url, trusted_structure=trusted)
                if review is None:
                    failed_keys.add(f"{selector}:{i}")
                    continue
                primary_parsed += 1
                existing = reviews.get(review.review_key)
                if existing is None:
                    reviews[review.review_key] = review
                else:
                    merged, conflict = _merge_review(existing, review)
                    reviews[review.review_key] = merged
                    merge_conflicts += int(conflict)
                    identity_conflicts += int(merged.identity_quality == ReviewIdentityQuality.AMBIGUOUS and conflict)

        # Marker-less storefronts are common. Use semantic local-card fallback only when the
        # identified marker layer is absent/degraded, avoiding duplicate identities from two
        # independent parsers over the same DOM.
        payload_meta = _generic_review_payloads(page) if blocks is None or primary_parsed == 0 else {"rows": []}
        rows = payload_meta.get("rows") or []
        if rows:
            semantic_fallback_used = True
            container_seen = True
            unrated_section_seen = unrated_section_seen or bool(payload_meta.get("unrated_heading_seen"))
            for i, payload in enumerate(rows):
                review = _parse_semantic_review_payload(payload, i, page.url, seller_name=seller_name)
                if review is None:
                    failed_keys.add(f"semantic:{i}")
                    continue
                if review.rating.state == ObservationState.UNKNOWN and payload.get("star_debug") and len(rating_debug_examples) < 5:
                    rating_debug_examples.append({
                        "review_key": review.review_key,
                        "author": review.author_display_name.value if review.author_display_name.state == ObservationState.KNOWN else None,
                        "date": review.review_date.value if review.review_date.state == ObservationState.KNOWN else None,
                        "star_debug": payload.get("star_debug")[:5],
                        "labels": list(payload.get("labels") or [])[:12],
                        "rating_texts": list(payload.get("rating_texts") or [])[:12],
                    })
                existing = reviews.get(review.review_key)
                if existing is None:
                    reviews[review.review_key] = review
                else:
                    merged, conflict = _merge_review(existing, review)
                    reviews[review.review_key] = merged
                    merge_conflicts += int(conflict)
                    identity_conflicts += int(merged.identity_quality == ReviewIdentityQuality.AMBIGUOUS and conflict)

        stable = stable + 1 if len(reviews) == before else 0

        strong_empty, _, _ = _strong_text_evidence(page, EMPTY_EVIDENCE_SELECTORS, EMPTY_PATTERNS)
        if strong_empty and not reviews:
            explicit_empty = True
            stop = StopReason.EXPLICIT_EMPTY_STATE
            break
        strong_end, _, _ = _strong_text_evidence(page, END_EVIDENCE_SELECTORS, END_PATTERNS)
        if strong_end:
            end_confirmed = True
            stop = StopReason.END_OF_LIST_CONFIRMED
            break

        expected_known = expected_count_obs.state == ObservationState.KNOWN and isinstance(expected_count_obs.value, int)
        displayed_expected = expected_count_obs.value if expected_known else None
        if displayed_expected is not None and len(reviews) >= displayed_expected and not unrated_section_seen:
            expected_reached_rounds += 1
        else:
            expected_reached_rounds = 0

        if checkpoint_cb:
            checkpoint_cb({
                "iteration": iteration,
                "review_keys": sorted(reviews),
                "collected": len(reviews),
                "route_source": route_source,
                "unrated_section_seen": unrated_section_seen,
                "merge_conflicts": merge_conflicts,
            })

        expanded = _try_expand(page)
        if expanded:
            stable = 0
            continue

        scroll_info = _scroll_reviews(page)
        height = int(scroll_info.get("before_height") or 0)
        new_height = int(scroll_info.get("after_height") or height)
        if last_scroll_height is not None and new_height == last_scroll_height == height:
            scroll_stable += 1
        else:
            scroll_stable = 0
        last_scroll_height = new_height

        # Reaching the rated badge is not enough until one additional stable pass proves that an
        # unrated section did not appear.  If unrated exists, total expected remains UNKNOWN.
        if displayed_expected is not None and expected_reached_rounds >= 2 and scroll_stable >= 1 and not unrated_section_seen:
            if len(reviews) == displayed_expected:
                stop = StopReason.EXPECTED_COUNT_REACHED
                break

        current_unrated_rows = sum(1 for review in reviews.values() if review.rating.state == ObservationState.NOT_APPLICABLE)
        current_rated_rows = len(reviews) - current_unrated_rows
        rated_subsection_satisfied = displayed_expected is None or current_rated_rows >= displayed_expected

        # Local page-boundary evidence cannot prove the end of the rated subsection while the
        # seller badge still says more rated reviews exist.  v3.4 could stop at 133/150 and label
        # the stop END_OF_LIST_CONFIRMED; v3.5 keeps crawling/recovery and ultimately reports a
        # heuristic/partial stop if the missing rows never become observable.
        if unrated_section_seen and rated_subsection_satisfied and stable >= cfg.reviews_stable_rounds and scroll_stable >= 1 and not payload_meta.get("load_more_visible"):
            end_confirmed = True
            stop = StopReason.END_OF_LIST_CONFIRMED
            break

        if payload_meta.get("section_boundary") and rated_subsection_satisfied and stable >= cfg.reviews_stable_rounds and scroll_stable >= 1 and not payload_meta.get("load_more_visible"):
            end_confirmed = True
            stop = StopReason.END_OF_LIST_CONFIRMED
            break

        weak_empty = _weak_body_match(page, EMPTY_PATTERNS)
        weak_end = _weak_body_match(page, END_PATTERNS)
        if weak_empty and not reviews:
            stop = StopReason.STABLE_NO_GROWTH
            break
        if weak_end:
            stop = StopReason.STABLE_NO_GROWTH
            break
        if stable >= cfg.reviews_stable_rounds and scroll_stable >= 1:
            current_unrated_rows = sum(1 for review in reviews.values() if review.rating.state == ObservationState.NOT_APPLICABLE)
            current_rated_rows = len(reviews) - current_unrated_rows
            if displayed_expected is not None and current_rated_rows < displayed_expected and recovery_sweeps < 2:
                recovery_sweeps += 1
                _reviews_recovery_sweep(page)
                stable = 0
                scroll_stable = 0
                continue
            stop = StopReason.STABLE_NO_GROWTH
            break
    else:
        stop = StopReason.MAX_ITERATIONS

    expected_known = expected_count_obs.state == ObservationState.KNOWN and isinstance(expected_count_obs.value, int)
    displayed_expected = expected_count_obs.value if expected_known else None
    expected = None if unrated_section_seen else displayed_expected
    expected_state = ObservationState.UNKNOWN if unrated_section_seen else (ObservationState.KNOWN if expected is not None else ObservationState.UNKNOWN)
    quality = ContourQuality(
        Contour.REVIEWS,
        True,
        ContourState.UNKNOWN,
        expected_count=expected,
        expected_count_state=expected_state,
        expected_count_source=("seller_badge_rated_reviews_only" if unrated_section_seen else getattr(expected_count_obs, "source", None)),
        collected_unique_count=len(reviews),
        parsed_count=len(reviews),
        failed_count=len(failed_keys),
        stop_reason=stop,
    )
    quality.warnings.append(f"Reviews route source: {route_source}")
    if semantic_fallback_used:
        quality.warnings.append("Reviews used bounded semantic local-card extraction")
    if unrated_section_seen:
        quality.warnings.append(
            f"Seller badge displayed {displayed_expected if displayed_expected is not None else 'UNKNOWN'} rated review(s); explicit unrated-review section observed, so total expected_count remains UNKNOWN"
        )
    if merge_conflicts:
        quality.warnings.append(f"Repeated review observations merged with {merge_conflicts} intra-run field conflict(s); no duplicate entities created")
    ambiguous_count = sum(1 for review in reviews.values() if review.identity_quality == ReviewIdentityQuality.AMBIGUOUS)
    if ambiguous_count:
        quality.warnings.append(f"ambiguous_review_identities={ambiguous_count}; continuity events disabled for those rows")
    rated_observed = sum(1 for review in reviews.values() if review.rating.state == ObservationState.KNOWN)
    unrated_observed = sum(1 for review in reviews.values() if review.rating.state == ObservationState.NOT_APPLICABLE)
    unknown_rating_observed = sum(1 for review in reviews.values() if review.rating.state == ObservationState.UNKNOWN)
    rated_row_count = len(reviews) - unrated_observed
    quality.diagnostics.update({
        "route_source": route_source,
        "rated_expected_count": displayed_expected,
        "rated_expected_count_state": (ObservationState.KNOWN.value if displayed_expected is not None else ObservationState.UNKNOWN.value),
        "unrated_section_seen": unrated_section_seen,
        "observed_rated_count": rated_observed,
        "observed_rated_row_count": rated_row_count,
        "observed_unrated_count": unrated_observed,
        "observed_unknown_rating_count": unknown_rating_observed,
        "merge_conflicts": merge_conflicts,
        "identity_conflicts": identity_conflicts,
        "ambiguous_identity_count": ambiguous_count,
        "semantic_fallback_used": semantic_fallback_used,
        "rating_unknown_examples": rating_debug_examples,
        "recovery_sweeps": recovery_sweeps,
    })

    if not container_seen and not reviews and not explicit_empty:
        quality.expected_count = None
        quality.expected_count_state = ObservationState.UNKNOWN
        quality.coverage_pct = None
        quality.state = ContourState.UNKNOWN
        quality.history_eligible = False
        quality.history_reason = "FALSE_EMPTY_PROTECTION"
        quality.warnings.append("Reviews container/rows/strong explicit empty state not found")
        return list(reviews.values()), quality

    contradictory = expected is not None and len(reviews) > expected
    if contradictory:
        quality.warnings.append(f"Collected {len(reviews)} exceeds expected {expected}")

    quality = assess_list_contour(
        quality,
        explicit_empty=explicit_empty,
        end_confirmed=end_confirmed,
        parser_degraded=bool(failed_keys),
        contradictory_count=contradictory,
    )

    # The seller badge remains authoritative for the rated subsection even when an explicit
    # unrated section makes total expected_count unknown.  Proving the page boundary is not
    # enough if fewer rated rows were actually captured.
    if displayed_expected is not None and rated_row_count != displayed_expected:
        delta = displayed_expected - rated_row_count
        quality.warnings.append(
            f"rated_review_count_mismatch expected={displayed_expected} observed={rated_row_count} delta={delta}"
        )
        quality.diagnostics["rated_count_mismatch"] = True
        quality.structural_ambiguity = True
        if quality.state == ContourState.COMPLETE:
            quality.state = ContourState.PARTIAL
        quality.history_eligible = False
        quality.history_reason = "RATED_REVIEW_COUNT_MISMATCH"

    # A complete list with unresolved ratings on ordinary (rated) review cards is still a
    # parser-degraded review contour.  The list boundary may be proven, but the required review
    # contract is not fully observed.  Explicit "Отзывы без оценки" rows are NOT_APPLICABLE and
    # do not trigger this gate.
    if unknown_rating_observed:
        quality.warnings.append(
            f"review_rating_parser_degradation={unknown_rating_observed}; rated review rows have UNKNOWN rating"
        )
        quality.diagnostics["rating_parser_degraded"] = True
        quality.structural_ambiguity = True
        if quality.state == ContourState.COMPLETE:
            quality.state = ContourState.PARTIAL
        quality.history_eligible = False
        quality.history_reason = "REVIEW_RATING_PARSER_DEGRADED"

    # Semantic rows may prove completeness, but ambiguous identities cannot authorize continuity.
    if ambiguous_count and quality.history_eligible:
        quality.history_eligible = False
        quality.history_reason = "REVIEW_IDENTITY_AMBIGUITY"
    if route_source.startswith("query_tab_fallback") and quality.history_eligible and not context_confirmed:
        quality.history_eligible = False
        quality.history_reason = "REVIEWS_ROUTE_FALLBACK_NOT_AUTHORITATIVE"
        if quality.state == ContourState.COMPLETE:
            quality.state = ContourState.PARTIAL

    return list(reviews.values()), quality
