from __future__ import annotations
from .models import CatalogItem
from .enums import PriceType
ALGORITHM_VERSION="representative-v1"

def representative_sample(items:list[CatalogItem], n:int)->list[CatalogItem]:
    if n<=0 or not items:return []
    if n>=len(items):return list(items)
    chosen=[]; seen=set()
    def add(i):
        if 0<=i<len(items) and items[i].item_id not in seen: chosen.append(items[i]); seen.add(items[i].item_id)
    for i in [0,len(items)//2,len(items)-1]: add(i)
    priced=sorted([x for x in items if x.price.price_type==PriceType.NORMAL and x.price.price_value is not None],key=lambda x:(x.price.price_value,x.position_first_seen or 0,x.item_id))
    for pos in [0,len(priced)//2,len(priced)-1] if priced else []:
        x=priced[pos]
        if x.item_id not in seen: chosen.append(x); seen.add(x.item_id)
    if len(chosen)<n:
        step=(len(items)-1)/max(1,n-1)
        for j in range(n): add(round(j*step))
    if len(chosen)<n:
        for i in range(len(items)): add(i)
    return chosen[:n]
