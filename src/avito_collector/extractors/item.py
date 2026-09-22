from __future__ import annotations

import re
import shutil
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit

from .common import abs_url, absent, known, parse_price, text_first, unknown
from ..enums import ObservationState
from ..models import DetailedItem


DESCRIPTION_SELECTORS = (
    '[data-marker="item-view/item-description"]',
    '[data-marker*="item-description"]',
    '[itemprop="description"]',
)
CHARACTERISTIC_ROOTS = (
    '[data-marker="item-view/item-params"]',
    '[data-marker*="item-params"]',
    '[data-marker*="params"]',
    'ul[class*="params"]',
    'dl[class*="params"]',
)
GALLERY_ROOTS = (
    '[data-marker="image-frame/image-wrapper"]',
    '[data-marker*="image-gallery"]',
    '[data-marker*="gallery"]',
    '[class*="gallery"]',
)


def _click_visible(page, selectors: tuple[str, ...]) -> None:
    for selector in selectors:
        try:
            button = page.locator(selector).first
            if button.count() and button.is_visible() and button.is_enabled():
                button.click(timeout=3000)
                page.wait_for_timeout(250)
        except Exception:
            continue


def _expand_item_content(page) -> None:
    # Normal visible controls only. This is not an access-control bypass; it simply expands
    # content that is already public in the item interface.
    _click_visible(
        page,
        (
            '[data-marker*="item-description"] button',
            'button:has-text("Показать полностью")',
            'button:has-text("Развернуть")',
            'button:has-text("Читать полностью")',
            'button:has-text("Все характеристики")',
            'button:has-text("Показать характеристики")',
        ),
    )


def _description(page):
    text, source = text_first(page, list(DESCRIPTION_SELECTORS))
    if text is not None:
        return known(text, source)

    for selector in (
        '[data-marker*="description-empty"]',
        '[data-marker*="item-description"]',
    ):
        try:
            root = page.locator(selector).first
            if root.count():
                raw = (root.inner_text() or "").strip().lower()
                if "описание отсутствует" in raw or "без описания" in raw:
                    return absent(selector, raw)
        except Exception:
            continue
    return unknown("description_structure_not_recognized")


def _parse_characteristic_root(root):
    result: dict[str, str] = {}
    raw = ''
    try:
        raw = (root.inner_text() or '').strip()
    except Exception:
        raw = ''

    try:
        dts = root.locator('dt')
        dds = root.locator('dd')
        if dts.count() and dts.count() == dds.count():
            for i in range(dts.count()):
                key = (dts.nth(i).inner_text() or '').strip()
                value = (dds.nth(i).inner_text() or '').strip()
                if key and value:
                    result[key] = value
    except Exception:
        pass

    # Some rendered/serialized parameter blocks preserve escaped newlines literally.
    # Normalize those separators before key/value parsing; this is deterministic and does not
    # infer any missing value.
    normalized_raw = raw.replace('\\n', '\n').replace('\\r', '\n')
    lines = [line.strip() for line in normalized_raw.splitlines() if line.strip()]
    for line in lines:
        if ':' in line:
            key, value = line.split(':', 1)
            if key.strip() and value.strip():
                result.setdefault(key.strip(), value.strip())

    if not result and len(lines) >= 2 and len(lines) % 2 == 0:
        for i in range(0, len(lines), 2):
            if lines[i] and lines[i + 1]:
                result.setdefault(lines[i], lines[i + 1])
    return result, raw


def _characteristics(page):
    """Merge every identified item-parameter block instead of taking only the first one.

    Current Avito item pages can expose a short "О товаре" block and a second full
    "Характеристики" block. Treating the first block as the entire contract silently lost model,
    dimensions and other fields in live validation.
    """
    merged: dict[str, str] = {}
    evidence: list[str] = []
    used: list[str] = []
    identified = False
    nonempty_container = False

    seen_nodes: set[str] = set()
    for selector in CHARACTERISTIC_ROOTS:
        try:
            roots = page.locator(selector)
            for i in range(min(roots.count(), 20)):
                root = roots.nth(i)
                identified = True
                # Avoid parsing the same DOM node repeatedly through overlapping selectors.
                try:
                    node_key = root.evaluate('(el) => el.outerHTML.slice(0, 300)')
                except Exception:
                    node_key = f'{selector}:{i}'
                if node_key in seen_nodes:
                    continue
                seen_nodes.add(node_key)
                parsed, raw = _parse_characteristic_root(root)
                if raw:
                    nonempty_container = True
                    evidence.append(raw)
                if parsed:
                    used.append(selector)
                    for key, value in parsed.items():
                        # Preserve the first observed value when overlapping roots disagree;
                        # contradictory duplicates are not silently overwritten.
                        if key not in merged:
                            merged[key] = value
                        elif merged[key] != value:
                            merged[f'{key} [duplicate]'] = value
        except Exception:
            continue

    if merged:
        return known(merged, ','.join(dict.fromkeys(used)) or 'identified_parameter_blocks', '\n\n'.join(evidence))
    if identified and not nonempty_container:
        return absent('identified_parameter_blocks', 'identified characteristics containers were empty')
    if identified:
        return unknown('identified_parameter_blocks', '\n\n'.join(evidence))
    return unknown('characteristics_structure_not_recognized')

def _commercial(page, description=None):
    selectors = (
        '[data-marker*="delivery"]',
        '[data-marker*="services"]',
        '[data-marker*="seller-services"]',
        '[data-marker*="guarantee"]',
        '[data-marker*="warranty"]',
        '[data-marker*="installment"]',
        '[data-marker*="payment"]',
    )
    texts: list[str] = []
    used: list[str] = []
    for selector in selectors:
        try:
            locator = page.locator(selector)
            for i in range(locator.count()):
                text = (locator.nth(i).inner_text() or '').strip()
                if text:
                    texts.append(text)
                    used.append(selector)
        except Exception:
            continue
    if texts:
        return known('\n'.join(dict.fromkeys(texts)), ','.join(dict.fromkeys(used)))

    # Commercial conditions are often stated only in the public description. Preserve the
    # exact source lines rather than converting keyword absence to NO.
    if description is not None and description.state == ObservationState.KNOWN and isinstance(description.value, str):
        terms = ('достав', 'гарант', 'оплат', 'рассроч', 'самовывоз', 'подключ', 'установ', 'утилиз')
        lines = []
        for raw in description.value.splitlines():
            line = raw.strip()
            if line and any(term in line.lower() for term in terms):
                lines.append(line)
        if lines:
            return known('\n'.join(dict.fromkeys(lines)), 'description_commercial_terms')
    return unknown('commercial_blocks_not_recognized')

def _canonical_image_url(url: str) -> str:
    """Deduplicate size/query variants without treating the URL as visual identity."""
    try:
        split = urlsplit(url)
        return urlunsplit((split.scheme, split.netloc, split.path, "", ""))
    except Exception:
        return url


def _image_url(img) -> str | None:
    for attr in ("src", "data-src", "data-lazy-src"):
        try:
            value = img.get_attribute(attr)
            if value:
                return value
        except Exception:
            continue
    try:
        srcset = img.get_attribute("srcset")
        if srcset:
            # Prefer the last/largest candidate when density/width descriptors are present.
            last = srcset.split(",")[-1].strip().split(" ", 1)[0]
            return last or None
    except Exception:
        pass
    return None


def _gallery_cluster_urls(page, root_selector: str) -> list[str]:
    """Recover thumbnail URLs from the local image cluster around an identified gallery root."""
    script = r"""
    (selector) => {
      const canonical = (raw) => {
        try { const u = new URL(raw, location.href); return `${u.protocol}//${u.host}${u.pathname}`; }
        catch (_) { return raw || ''; }
      };
      const src = (img) => img.currentSrc || img.src || img.getAttribute('data-src') || img.getAttribute('data-lazy-src') || '';
      const first = document.querySelector(selector);
      if (!first) return [];
      let node = first;
      let best = [];
      for (let depth = 0; node && depth < 8; depth++, node = node.parentElement) {
        const imgs = Array.from(node.querySelectorAll('img'));
        const seen = new Set();
        const urls = [];
        for (const img of imgs) {
          const raw = src(img);
          if (!raw) continue;
          let parsed;
          try { parsed = new URL(raw, location.href); } catch (_) { continue; }
          // Item photos are served from Avito image/CDN hosts. Exclude icons/avatars/logos.
          const host = parsed.hostname.toLowerCase();
          if (!(host.includes('avito.st') || host.includes('avito.ru'))) continue;
          const key = canonical(parsed.href);
          if (seen.has(key)) continue;
          seen.add(key);
          urls.push(parsed.href);
        }
        if (urls.length > best.length && urls.length <= 60) best = urls;
        if (urls.length >= 2 && urls.length <= 60) {
          // Stop at the first compact ancestor containing a real image cluster.
          const rect = node.getBoundingClientRect();
          if (rect.width > 250 && rect.height > 150) return urls;
        }
      }
      return best;
    }
    """
    try:
        result = page.evaluate(script, root_selector)
        return result if isinstance(result, list) else []
    except Exception:
        return []



def _explicit_gallery_total(page, root_selector: str, observed_urls: int) -> tuple[int | None, str | None, str | None]:
    """Return an explicit gallery total from the nearest bounded gallery context.

    Avito often renders the ``1 / N`` counter as a sibling of the image frame rather than a
    descendant of it.  We therefore inspect the gallery root and a few compact ancestors, but we
    never scan arbitrary page text.  The nearest ancestor with a non-contradictory counter wins.
    """
    script = r"""
    (selector) => {
      const norm=(v)=>(v||'').replace(/\u00a0/g,' ').replace(/[ \t]+/g,' ').trim();
      const first=document.querySelector(selector); if(!first) return [];
      const out=[];
      let scope=first;
      for(let depth=0;scope&&depth<6;depth++,scope=scope.parentElement){
        const imageCount=scope.querySelectorAll('img').length;
        if(imageCount>100) break;
        const nodes=[scope,...Array.from(scope.querySelectorAll(
          '[aria-label],[title],[data-marker*="image-count"],[data-marker*="gallery-count"],[data-marker*="count"],[class*="counter"],button'
        )).slice(0,500)];
        for(const el of nodes){
          const candidates=[
            el.getAttribute?.('aria-label'), el.getAttribute?.('title'),
            el.getAttribute?.('data-marker'), el.innerText, el.textContent
          ].map(norm).filter(Boolean);
          for(const raw of candidates){
            if(raw.length>160) continue;
            let m=raw.match(/(?:фото(?:графия|графии|графий)?|изображение)?\s*(\d+)\s*(?:из|\/)\s*(\d+)(?:\s*фото(?:графии|графий)?)?/i);
            if(m) out.push({depth,total:+m[2],evidence:raw});
            else {
              m=raw.match(/(?:всего\s*)?(\d+)\s*(?:фото(?:графия|графии|графий)?|изображени(?:е|я|й))/i);
              if(m) out.push({depth,total:+m[1],evidence:raw});
            }
          }
        }
        // Some carousels expose only one ordinal per thumbnail/slide ("Фото 1",
        // "Изображение 2") and no explicit 1/N counter. A contiguous local ordinal set is
        // structural evidence of total size; gaps or duplicates are not promoted.
        const ordinals=[];
        for(const el of nodes){
          const raw=norm(el.getAttribute?.('aria-label')||el.getAttribute?.('title')||'');
          const m=raw.match(/^(?:фото|изображение)\s*(\d+)$/i); if(m) ordinals.push(+m[1]);
        }
        const uniq=Array.from(new Set(ordinals)).sort((a,b)=>a-b);
        if(uniq.length>=2 && uniq.every((v,i)=>v===i+1)) out.push({depth,total:uniq[uniq.length-1],evidence:`contiguous_local_ordinals=1..${uniq[uniq.length-1]}`});
      }
      return out;
    }
    """
    try:
        rows = page.evaluate(script, root_selector)
    except Exception:
        return None, None, None

    by_depth: dict[int, dict[int, list[str]]] = {}
    for row in rows or []:
        try:
            depth = int(row.get('depth', 99))
            total = int(row.get('total'))
        except Exception:
            continue
        if total < observed_urls or total > 1000:
            continue
        by_depth.setdefault(depth, {}).setdefault(total, []).append(str(row.get('evidence') or ''))

    for depth in sorted(by_depth):
        values = by_depth[depth]
        if len(values) == 1:
            total = next(iter(values))
            return total, 'gallery_local_explicit_counter', ' | '.join(values[total][:5])
        if len(values) > 1:
            return None, 'gallery_local_explicit_counter', f'contradictory_totals_at_depth_{depth}={sorted(values)}'
    return None, None, None


def _complete_thumbnail_total(page, root_selector: str, observed_urls: int) -> tuple[int | None, str | None, str | None]:
    """Prove total from a fully exposed local thumbnail strip/grid.

    This is deliberately different from ``photos_downloaded``: evidence comes from the public
    gallery DOM before downloads.  We accept it only when all local thumbnail candidates are
    visible, the thumbnail container is not horizontally clipped/scrollable, and no visible
    next/more gallery control remains.
    """
    if observed_urls < 2:
        return None, None, None
    script = r"""
    (selector) => {
      const first=document.querySelector(selector); if(!first) return null;
      const visible=(el)=>!!(el&&el.getClientRects&&el.getClientRects().length);
      const src=(img)=>img.currentSrc||img.src||img.getAttribute('data-src')||img.getAttribute('data-lazy-src')||'';
      const canon=(raw)=>{try{const u=new URL(raw,location.href);return `${u.protocol}//${u.host}${u.pathname}`;}catch(_){return raw||'';}};
      const norm=(v)=>(v||'').replace(/\u00a0/g,' ').replace(/\s+/g,' ').trim().toLowerCase();
      for(let scope=first,depth=0;scope&&depth<7;scope=scope.parentElement,depth++){
        const imgs=Array.from(scope.querySelectorAll('img')).filter(visible);
        const thumbs=imgs.filter(img=>{const r=img.getBoundingClientRect(); return r.width>=30&&r.height>=30&&r.width<=240&&r.height<=200;});
        if(thumbs.length<2||thumbs.length>100) continue;
        const urls=Array.from(new Set(thumbs.map(x=>canon(src(x))).filter(Boolean)));
        if(urls.length<2) continue;
        const controls=Array.from(scope.querySelectorAll('button,[role="button"],a')).filter(visible);
        const more=controls.some(el=>{
          const t=norm((el.getAttribute?.('aria-label')||'')+' '+(el.getAttribute?.('title')||'')+' '+(el.innerText||''));
          return /(следующ|далее|впер[её]д|next|ещ[её]\s+фото|показать\s+ещ[её])/.test(t);
        });
        let clipped=false;
        const parents=Array.from(new Set(thumbs.map(x=>x.parentElement).filter(Boolean)));
        for(const parent of parents){ if(parent.scrollWidth>parent.clientWidth+6) clipped=true; }
        if(!more&&!clipped&&thumbs.every(visible)) return {total:urls.length,depth,evidence:`visible_unclipped_thumbnails=${urls.length}`};
      }
      return null;
    }
    """
    try:
        row = page.evaluate(script, root_selector)
    except Exception:
        row = None
    if isinstance(row, dict):
        try:
            total = int(row.get('total'))
        except Exception:
            total = 0
        if total >= observed_urls and total <= 1000:
            return total, 'gallery_complete_thumbnail_set', str(row.get('evidence') or f'thumbnails={total}')
    return None, None, None

def _gallery(page):
    for root_selector in GALLERY_ROOTS:
        try:
            roots = page.locator(root_selector)
            if not roots.count():
                continue

            urls: list[str] = []
            seen: set[str] = set()
            for r in range(min(roots.count(), 10)):
                imgs = roots.nth(r).locator("img")
                for i in range(imgs.count()):
                    raw = _image_url(imgs.nth(i))
                    if not raw:
                        continue
                    absolute = abs_url(page.url, raw)
                    key = _canonical_image_url(absolute)
                    if key in seen:
                        continue
                    seen.add(key)
                    urls.append(absolute)

            if len(urls) <= 1:
                for raw in _gallery_cluster_urls(page, root_selector):
                    absolute = abs_url(page.url, raw)
                    key = _canonical_image_url(absolute)
                    if key in seen:
                        continue
                    seen.add(key)
                    urls.append(absolute)

            total, total_source, total_evidence = _explicit_gallery_total(page, root_selector, len(urls))
            if total is None:
                total, total_source, total_evidence = _complete_thumbnail_total(page, root_selector, len(urls))

            if not urls:
                return [], unknown(root_selector, "gallery container found but image URLs absent"), ObservationState.UNKNOWN

            # Do not equate number of DOM/downloaded images with total gallery size.
            count_obs = (
                known(total, total_source, total_evidence)
                if total is not None
                else unknown(total_source or "gallery_total_not_explicit", total_evidence)
            )
            return urls, count_obs, ObservationState.KNOWN
        except Exception:
            continue

    # Explicit local no-photo evidence only.
    for selector in ('[data-marker*="no-photo"]', '[data-marker*="image-empty"]'):
        try:
            loc = page.locator(selector).first
            if loc.count() and loc.is_visible():
                return [], known(0, selector), ObservationState.ABSENT_CONFIRMED
        except Exception:
            continue

    return [], unknown("gallery_structure_not_recognized"), ObservationState.UNKNOWN


def extract_detailed_item(session, catalog_item, out_dir: Path, cfg):
    session.goto(catalog_item.item_url)
    page = session.page
    _expand_item_content(page)

    title, _ = text_first(page, ['h1', '[data-marker="item-view/title-info"]'])
    price_text, _ = text_first(
        page,
        ['[data-marker="item-view/item-price"]', '[data-marker*="item-price"]', '[itemprop="price"]'],
    )
    price = parse_price(price_text) if price_text else catalog_item.price
    description = _description(page)
    characteristics = _characteristics(page)
    commercial = _commercial(page, description)
    urls, count_obs, gallery_state = _gallery(page)

    item_dir = out_dir / "detailed_items" / catalog_item.item_id
    item_dir.mkdir(parents=True, exist_ok=True)
    screenshot = item_dir / "item_view.png"
    session.screenshot(screenshot, full_page=True)
    evidence_files = [str(screenshot.relative_to(out_dir)).replace("\\", "/")]
    gallery_files: list[str] = []

    for idx, url in enumerate(urls[: cfg.gallery_download_limit], 1):
        target = item_dir / "gallery" / f"{idx:03d}.jpg"
        if session.download(url, target):
            relative = str(target.relative_to(out_dir)).replace("\\", "/")
            gallery_files.append(relative)
            evidence_files.append(relative)

    cover_file = None
    if gallery_files:
        source = out_dir / gallery_files[0]
        cover = item_dir / "cover.jpg"
        try:
            shutil.copy2(source, cover)
            cover_file = str(cover.relative_to(out_dir)).replace("\\", "/")
            evidence_files.append(cover_file)
        except Exception:
            cover_file = gallery_files[0]
    elif getattr(catalog_item, "cover_url", None) and catalog_item.cover_url.state == ObservationState.KNOWN:
        cover = item_dir / "cover.jpg"
        if session.download(catalog_item.cover_url.value, cover):
            cover_file = str(cover.relative_to(out_dir)).replace("\\", "/")
            evidence_files.append(cover_file)

    return DetailedItem(
        catalog_item.item_id,
        catalog_item.item_url,
        title or catalog_item.title,
        price,
        description,
        characteristics,
        commercial,
        count_obs,
        gallery_state,
        photos_downloaded=len(gallery_files),
        evidence_files=evidence_files,
        gallery_files=gallery_files,
        gallery_urls=urls,
        item_screenshot=str(screenshot.relative_to(out_dir)).replace("\\", "/"),
        cover_file=cover_file,
    )
