from __future__ import annotations
import json
from .enums import *
from .visual import visually_changed

def _price(item): return (item.get("price") or {})
def compare_catalog(reference_data,current_data,visual_threshold=8):
    old={x["item_id"]:x for x in reference_data.get("items",[])}; new={x["item_id"]:x for x in current_data.get("items",[])}; events=[]
    for k,x in new.items():
        if k not in old: events.append({"event_type":"NEW","entity_key":k,"event_reason":"ITEM_PRESENT_CURRENT_ABSENT_REFERENCE","current":x})
        else:
            op,np=_price(old[k]),_price(x)
            known_types={'NORMAL','FREE'}
            if op.get('price_type') in known_types and np.get('price_type') in known_types:
                old_price=(op.get('price_type'),op.get('price_value'))
                new_price=(np.get('price_type'),np.get('price_value'))
                if old_price!=new_price:
                    events.append({"event_type":"PRICE_CHANGED","entity_key":k,"event_reason":"KNOWN_PRICE_OBSERVATION_CHANGED","old":op,"new":np})
    for k,x in old.items():
        if k not in new: events.append({"event_type":"REMOVED","entity_key":k,"event_reason":"ITEM_ABSENT_FROM_COMPLETE_CURRENT_CATALOG","reference":x})
    return events

def compare_reviews(reference_data,current_data):
    old={x["review_key"]:x for x in reference_data.get("reviews",[])}; new={x["review_key"]:x for x in current_data.get("reviews",[])}; events=[]
    def stable(x): return x.get("identity_quality") in {"NATIVE","SYNTHETIC_UNIQUE"}
    for k,x in new.items():
        if not stable(x): continue
        if k not in old: events.append({"event_type":"NEW_REVIEW","entity_key":k,"event_reason":"STABLE_REVIEW_PRESENT_CURRENT_ABSENT_REFERENCE"}); continue
        if not stable(old[k]): continue
        ot=(old[k].get("review_text") or {}); nt=(x.get("review_text") or {})
        if ot.get("state")=="KNOWN" and nt.get("state")=="KNOWN" and ot.get("value")!=nt.get("value"): events.append({"event_type":"REVIEW_CHANGED","entity_key":k,"event_reason":"STABLE_IDENTITY_KNOWN_TEXT_CHANGED"})
        orp=(old[k].get("seller_reply") or {}); nrp=(x.get("seller_reply") or {})
        if orp.get("state")=="ABSENT_CONFIRMED" and nrp.get("state")=="KNOWN": events.append({"event_type":"SELLER_REPLY_ADDED","entity_key":k,"event_reason":"REPLY_ABSENT_CONFIRMED_TO_KNOWN"})
    for k,x in old.items():
        if stable(x) and k not in new: events.append({"event_type":"REVIEW_REMOVED","entity_key":k,"event_reason":"STABLE_REVIEW_ABSENT_FROM_COMPLETE_CURRENT_REVIEWS"})
    return events

def compare_visual(reference_data,current_data,visual_threshold=8):
    def key(x): return f"{x.get('entity_type')}:{x.get('entity_key')}:{x.get('role')}"
    old={key(x):x for x in reference_data.get('observations',[]) if x.get('visual_hash')}
    new={key(x):x for x in current_data.get('observations',[]) if x.get('visual_hash')}
    events=[]
    for k,n in new.items():
        o=old.get(k)
        if not o: continue
        if o.get('hash_method') and o.get('hash_method')==n.get('hash_method') and visually_changed(o.get('visual_hash'),n.get('visual_hash'),visual_threshold):
            events.append({'event_type':'VISUAL_CHANGED','entity_key':k,'event_reason':'COMPARABLE_VISUAL_DISTANCE_ABOVE_THRESHOLD','old_hash':o.get('visual_hash'),'new_hash':n.get('visual_hash'),'hash_method':n.get('hash_method'),'role':n.get('role')})
    return events

def history_events_for(db,seller_key,contour,current_snapshot_id,visual_threshold=8):
    current=db.snapshot(current_snapshot_id); ref=db.reference(seller_key,contour)
    if not current or not current["history_eligible"]: return [],False
    if ref is None:
        return [{"event_type":"BASELINE_CREATED","entity_key":None,"event_reason":"FIRST_HISTORY_ELIGIBLE_SNAPSHOT"}],True
    if ref["semantic_version"] != current["semantic_version"]:
        return [{"event_type":"BASELINE_CREATED","entity_key":None,"event_reason":"INCOMPATIBLE_REFERENCE_SEMANTICS_NEW_BASELINE","old_semantic_version":ref["semantic_version"],"new_semantic_version":current["semantic_version"]}],True
    rd=json.loads(ref["data_json"]); cd=json.loads(current["data_json"])
    if contour=="CATALOG": return compare_catalog(rd,cd,visual_threshold),False
    if contour=="REVIEWS": return compare_reviews(rd,cd),False
    if contour=="VISUAL": return compare_visual(rd,cd,visual_threshold),False
    if contour=="PROFILE":
        events=[]; ro=(rd.get("rating") or {}); co=(cd.get("rating") or {})
        if ro.get("state")=="KNOWN" and co.get("state")=="KNOWN" and ro.get("value")!=co.get("value"): events.append({"event_type":"RATING_CHANGED","entity_key":seller_key,"event_reason":"KNOWN_RATING_CHANGED","old":ro.get("value"),"new":co.get("value")})
        return events,False
    return [],False
