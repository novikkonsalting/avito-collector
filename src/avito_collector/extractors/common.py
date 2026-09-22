from __future__ import annotations
import re
import logging
from urllib.parse import urljoin,urlparse
from ..models import ObservedValue,PriceObservation
from ..enums import ObservationState,PriceType,CommercialState

_logger = logging.getLogger("avito_collector")

def dom_debug(page, operation: str, selector: str, exc: Exception) -> None:
    try:
        url = getattr(page, "url", None)
    except Exception:
        url = None
    _logger.debug(
        "DOM fallback failed",
        extra={"category":"DOM","operation":operation,"entity":selector,"url":url,"reason":f"{type(exc).__name__}: {exc}"},
    )

def text_first(page,selectors:list[str]):
    for sel in selectors:
        try:
            loc=page.locator(sel).first
            if loc.count():
                t=(loc.inner_text() or "").strip()
                if t:return t,sel
        except Exception as exc:
            dom_debug(page, "text_first", sel, exc)
    return None,None

def attr_first(page,selectors:list[str],attr:str):
    for sel in selectors:
        try:
            loc=page.locator(sel).first
            if loc.count():
                v=loc.get_attribute(attr)
                if v:return v,sel
        except Exception as exc:
            dom_debug(page, "attr_first", sel, exc)
    return None,None

def known(v,source=None,evidence=None): return ObservedValue(ObservationState.KNOWN,v,source,evidence)
def unknown(source=None,evidence=None): return ObservedValue(ObservationState.UNKNOWN,None,source,evidence)
def absent(source=None,evidence=None): return ObservedValue(ObservationState.ABSENT_CONFIRMED,None,source,evidence)

def parse_int_display(text:str|None):
    if not text:return None
    m=re.search(r"(\d[\d\s\u00a0]*)",text)
    return int(re.sub(r"\D","",m.group(1))) if m else None

def parse_price(text:str|None):
    if not text:return PriceObservation(PriceType.UNKNOWN,None,text)
    low=text.strip().lower()
    if "бесплат" in low or low in {"даром","0 ₽ бесплатно"}: return PriceObservation(PriceType.FREE,None,text,"visible_text")
    nums=re.sub(r"[^0-9]","",text)
    if nums:return PriceObservation(PriceType.NORMAL,int(nums),text,"visible_text")
    return PriceObservation(PriceType.UNKNOWN,None,text,"visible_text")

def commercial_from_local_text(text:str|None,positive_words:list[str],negative_words:list[str]|None=None):
    if text is None:return CommercialState.UNKNOWN
    low=text.lower()
    if any(w in low for w in positive_words):return CommercialState.YES
    if negative_words and any(w in low for w in negative_words):return CommercialState.NO
    return CommercialState.UNKNOWN

def abs_url(base,url): return urljoin(base,url) if url else None
