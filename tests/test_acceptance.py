from __future__ import annotations
import json,sqlite3
from pathlib import Path
from PIL import Image
import pytest
from avito_collector.enums import *
from avito_collector.models import *
from avito_collector.quality import assess_list_contour,false_empty_quality
from avito_collector.history import compare_catalog,compare_reviews,compare_visual,history_events_for
from avito_collector.sampling import representative_sample
from avito_collector.identity import review_identity
from avito_collector.visual import hash_file,visually_changed,HASH_METHOD
from avito_collector.db import Database,MIGRATIONS,now
from avito_collector.exporter import export_research_pack
from avito_collector.extractors.common import parse_price
from avito_collector import DB_SCHEMA_VERSION,EXTRACTION_SEMANTIC_VERSION

def qcat(expected, collected, stop=None):
    return ContourQuality(Contour.CATALOG,True,ContourState.UNKNOWN,expected_count=expected,expected_count_state=ObservationState.KNOWN if expected is not None else ObservationState.UNKNOWN,collected_unique_count=collected,parsed_count=collected,stop_reason=stop)

def item(i,price=None,h=None,url=None):
    p={'price_type':'UNKNOWN','price_value':None,'price_text':None}
    if price is not None:p={'price_type':'NORMAL','price_value':price,'price_text':str(price)}
    return {'item_id':str(i),'item_url':url or f'https://x/{i}','title':f'i{i}','price':p,'cover_hash':h,'cover_hash_method':HASH_METHOD if h else None}

def review(k,text='A',iq='NATIVE',reply_state='ABSENT_CONFIRMED',reply=None):
    ov=lambda state,val=None:{'state':state,'value':val,'source':None,'evidence':None,'confidence':'NORMAL'}
    return {'review_key':k,'identity_quality':iq,'review_text':ov('KNOWN',text),'seller_reply':ov(reply_state,reply)}

# A. True empty catalog
def test_A_true_empty_catalog():
    q=assess_list_contour(qcat(None,0),explicit_empty=True)
    assert q.expected_count==0 and q.state==ContourState.COMPLETE and q.history_eligible

# B. False empty catalog
def test_B_false_empty_catalog():
    q=false_empty_quality(Contour.CATALOG)
    assert q.expected_count is None and q.coverage_pct is None and q.state!=ContourState.COMPLETE and not q.history_eligible
    assert not [e for e in compare_catalog({'items':[item(1)]},{'items':[item(1)]}) if e['event_type']=='REMOVED']

# C. Known count complete
def test_C_known_count_complete():
    q=assess_list_contour(qcat(5,5))
    assert q.state==ContourState.COMPLETE

# D. Known count partial
def test_D_known_count_partial():
    q=assess_list_contour(qcat(100,34),end_confirmed=False)
    assert q.state==ContourState.PARTIAL and not q.history_eligible

# E. Stable rounds is not complete
def test_E_stable_rounds_not_complete():
    q=assess_list_contour(qcat(None,5,StopReason.STABLE_NO_GROWTH))
    assert q.state==ContourState.PARTIAL and not q.history_eligible

# F/G first reference and partial between complete
def test_F_G_reference_safety(tmp_path):
    db=Database(tmp_path/'a.db');db.upsert_seller('s','u','1','HIGH')
    def run(rid,state,eligible,items):
        db.create_run(rid,'s','COMPLETED','2',EXTRACTION_SEMANTIC_VERSION,{})
        q=ContourQuality(Contour.CATALOG,True,state,eligible,'ok' if eligible else 'partial').to_dict()
        sid=db.save_snapshot(rid,'CATALOG',q,{'run_id':rid,'items':items},EXTRACTION_SEMANTIC_VERSION)
        if eligible:
            ev,_=history_events_for(db,'s','CATALOG',sid);db.commit_history('s','CATALOG',sid,ev);return ev
        return []
    evA=run('A',ContourState.COMPLETE,True,[item(1),item(2)])
    assert [e['event_type'] for e in evA]==['BASELINE_CREATED']
    run('B',ContourState.PARTIAL,False,[item(1)])
    assert db.reference('s','CATALOG')['snapshot_id']=='A:CATALOG'
    evC=run('C',ContourState.COMPLETE,True,[item(1),item(3)])
    assert {e['event_type'] for e in evC}=={'NEW','REMOVED'}
    assert next(e for e in evC if e['event_type']=='REMOVED')['entity_key']=='2'
    db.close()

# H. Price unavailable
def test_H_price_unknown_no_change():
    old=item(1,11900);new=item(1,None)
    assert not [e for e in compare_catalog({'items':[old]},{'items':[new]}) if e['event_type']=='PRICE_CHANGED']

# I. FREE
def test_I_free_price():
    p=parse_price('Бесплатно');assert p.price_type==PriceType.FREE and p.price_value is None

# J. Review text changed
def test_J_review_changed():
    ev=compare_reviews({'reviews':[review('r','A')]},{'reviews':[review('r','B')]})
    assert any(e['event_type']=='REVIEW_CHANGED' for e in ev)

# K. Ambiguous review
def test_K_ambiguous_review_no_continuity():
    ev=compare_reviews({'reviews':[review('r','A','AMBIGUOUS')]},{'reviews':[review('r','B','AMBIGUOUS')]})
    assert ev==[]
    k1,q1=review_identity(None,'Иван',None,None,1);k2,q2=review_identity(None,'Иван',None,None,1)
    assert q1==ReviewIdentityQuality.AMBIGUOUS and k1==k2

# L. Review parser failure semantics
def test_L_review_parser_failure():
    q=false_empty_quality(Contour.REVIEWS)
    assert q.state!=ContourState.COMPLETE and not q.history_eligible

# M/N visual URL-only vs actual pixels
def test_M_N_visual_change(tmp_path):
    a=tmp_path/'a.png';b=tmp_path/'b.png';c=tmp_path/'c.png'
    Image.new('RGB',(32,32),'white').save(a);Image.new('RGB',(32,32),'white').save(b)
    im=Image.new('RGB',(32,32),'black');
    for x in range(16,32):
        for y in range(32):im.putpixel((x,y),(255,255,255))
    im.save(c)
    ha,hb,hc=hash_file(a),hash_file(b),hash_file(c)
    old={'entity_type':'item','entity_key':'1','role':'cover','visual_hash':ha,'hash_method':HASH_METHOD,'url':'https://cdn/old'}
    same={'entity_type':'item','entity_key':'1','role':'cover','visual_hash':hb,'hash_method':HASH_METHOD,'url':'https://cdn/new'}
    assert not any(e['event_type']=='VISUAL_CHANGED' for e in compare_visual({'observations':[old]},{'observations':[same]},0))
    changed={'entity_type':'item','entity_key':'1','role':'cover','visual_hash':hc,'hash_method':HASH_METHOD,'url':'https://cdn/new2'}
    assert any(e['event_type']=='VISUAL_CHANGED' for e in compare_visual({'observations':[old]},{'observations':[changed]},0))

# O. Crash/resume idempotency primitives
def test_O_resume_no_duplicates(tmp_path):
    db=Database(tmp_path/'r.db');db.upsert_seller('s','u','1','HIGH');db.create_run('r','s','IN_PROGRESS','2',EXTRACTION_SEMANTIC_VERSION,{})
    db.save_item('r','1',item(1));db.save_item('r','1',item(1,200));assert db.conn.execute('select count(*) from item_observations').fetchone()[0]==1
    q=ContourQuality(Contour.CATALOG,True,ContourState.COMPLETE,True,'ok').to_dict();sid=db.save_snapshot('r','CATALOG',q,{'run_id':'r','items':[item(1)]},EXTRACTION_SEMANTIC_VERSION);ev,_=history_events_for(db,'s','CATALOG',sid);db.commit_history('s','CATALOG',sid,ev);db.commit_history('s','CATALOG',sid,ev)
    assert db.conn.execute('select count(*) from history_events').fetchone()[0]==1
    db.close()

# P. stale checkpoint algorithm tested without browser by time arithmetic
def test_P_stale_checkpoint(tmp_path,monkeypatch):
    from avito_collector.config import CollectorConfig
    from avito_collector.orchestrator import Collector
    cfg=CollectorConfig(database_path=str(tmp_path/'s.db'),output_dir=str(tmp_path/'out'),resume_freshness_minutes=1)
    c=Collector(cfg);c.db.upsert_seller('s','https://example.invalid','1','HIGH');c.db.create_run('r','s','IN_PROGRESS','2',EXTRACTION_SEMANTIC_VERSION,{'DETAILS':False})
    c.db.save_checkpoint('r','catalog',{'x':1});c.db.conn.execute("UPDATE checkpoints SET updated_at='2000-01-01T00:00:00+00:00' WHERE run_id='r'");c.db.conn.commit()
    called={}
    def fake_collect(url,mode,n,resume_run_id=None):called['resume']=resume_run_id;return {'new':True}
    monkeypatch.setattr(c,'collect',fake_collect);res=c.resume('r');assert res=={'new':True} and called['resume'] is None
    assert c.db.get_run('r')['status']=='ABORTED';c.close()

# Q. Migration previous schema to current
def test_Q_migration(tmp_path):
    p=tmp_path/'m.db';conn=sqlite3.connect(p);conn.executescript(MIGRATIONS[1]);conn.execute("INSERT INTO schema_meta(version,applied_at,notes) VALUES(1,'x','legacy')");conn.execute("INSERT INTO sellers VALUES('s','1','u','HIGH','x','x')");conn.commit();conn.close()
    db=Database(p);assert db.schema_version()==DB_SCHEMA_VERSION;assert db.conn.execute("select seller_key from sellers").fetchone()[0]=='s';db.integrity_check();db.close()

# R/S pack validity, partial readiness, full-text state contract
def test_R_S_export_contract(tmp_path):
    run={'run_id':'r','started_at':'2026-01-01','finished_at':'2026-01-02'}
    seller={'seller_key':'s','seller_name':{'state':'KNOWN','value':'Seller'}}
    qualities={
      'PROFILE':ContourQuality(Contour.PROFILE,True,ContourState.COMPLETE,True,'ok').to_dict(),
      'CATALOG':ContourQuality(Contour.CATALOG,True,ContourState.COMPLETE,True,'ok').to_dict(),
      'DETAILS':ContourQuality(Contour.DETAILS,True,ContourState.COMPLETE,True,'ok').to_dict(),
      'REVIEWS':ContourQuality(Contour.REVIEWS,True,ContourState.PARTIAL,False,'partial').to_dict(),
      'VISUAL':ContourQuality(Contour.VISUAL,False,ContourState.NOT_REQUESTED,False,'nr').to_dict(),
    }
    d={'item_id':'1','item_url':'u','title':'t','price':{'price_type':'NORMAL','price_value':100,'price_text':'100'},'description_full':{'state':'KNOWN','value':'FULL TEXT'},'characteristics':{'state':'ABSENT_CONFIRMED','value':None},'commercial_terms_text':{'state':'UNKNOWN','value':None},'photo_count_total':{'state':'KNOWN','value':0},'gallery_state':'ABSENT_CONFIRMED','evidence_files':[],'gallery_files':[]}
    z,m=export_research_pack(tmp_path,run,seller,qualities,[item(1,100)],[d],[],[],{'PROFILE':True,'CATALOG':True,'DETAILS':True,'REVIEWS':True,'VISUAL':False},'representative-v1',[])
    assert z.exists() and m['pack_valid'] is True and m['research_ready'] is False
    ij=json.loads((tmp_path/'detailed_items/1/item.json').read_text());assert ij['description_full']['value']=='FULL TEXT'

def test_known_free_to_normal_is_price_change():
    old=item(1,None);old['price']={'price_type':'FREE','price_value':None,'price_text':'Бесплатно'}
    new=item(1,500)
    assert any(e['event_type']=='PRICE_CHANGED' for e in compare_catalog({'items':[old]},{'items':[new]}))

def test_authoritative_snapshot_is_immutable(tmp_path):
    db=Database(tmp_path/'immutable.db');db.upsert_seller('s','u','1','HIGH');db.create_run('r','s','IN_PROGRESS','2',EXTRACTION_SEMANTIC_VERSION,{})
    q=ContourQuality(Contour.CATALOG,True,ContourState.COMPLETE,True,'ok').to_dict()
    sid=db.save_snapshot('r','CATALOG',q,{'run_id':'r','items':[item(1)]},EXTRACTION_SEMANTIC_VERSION)
    ev,_=history_events_for(db,'s','CATALOG',sid);db.commit_history('s','CATALOG',sid,ev)
    partial=ContourQuality(Contour.CATALOG,True,ContourState.PARTIAL,False,'bad').to_dict()
    db.save_snapshot('r','CATALOG',partial,{'run_id':'r','items':[]},EXTRACTION_SEMANTIC_VERSION)
    row=db.snapshot(sid);assert row['state']=='COMPLETE' and json.loads(row['data_json'])['items'][0]['item_id']=='1'
    db.close()

def test_semantic_version_change_creates_new_baseline_without_mass_events(tmp_path):
    db=Database(tmp_path/'semantic.db');db.upsert_seller('s','u','1','HIGH')
    db.create_run('old','s','COMPLETED','2','1.0',{})
    q=ContourQuality(Contour.CATALOG,True,ContourState.COMPLETE,True,'ok').to_dict()
    s1=db.save_snapshot('old','CATALOG',q,{'run_id':'old','items':[item(1),item(2)]},'1.0')
    ev,_=history_events_for(db,'s','CATALOG',s1);db.commit_history('s','CATALOG',s1,ev)
    db.create_run('new','s','COMPLETED','2','2.0',{})
    s2=db.save_snapshot('new','CATALOG',q,{'run_id':'new','items':[item(3)]},'2.0')
    ev2,_=history_events_for(db,'s','CATALOG',s2)
    assert [e['event_type'] for e in ev2]==['BASELINE_CREATED']
    assert ev2[0]['event_reason']=='INCOMPATIBLE_REFERENCE_SEMANTICS_NEW_BASELINE'
    db.commit_history('s','CATALOG',s2,ev2)
    assert db.reference('s','CATALOG')['snapshot_id']=='new:CATALOG'
    db.close()

# Representative sample deterministic and non-prefix
def test_representative_sample_deterministic():
    items=[CatalogItem(str(i),f'u{i}',f't{i}',i,PriceObservation(PriceType.NORMAL,i*100)) for i in range(1,21)]
    a=representative_sample(items,6);b=representative_sample(items,6)
    assert [x.item_id for x in a]==[x.item_id for x in b]
    assert [x.item_id for x in a]!=[x.item_id for x in items[:6]]
    assert '20' in [x.item_id for x in a]


def test_batch_progress_summary_and_failure_isolation(tmp_path, monkeypatch):
    from avito_collector.config import CollectorConfig
    from avito_collector.orchestrator import Collector

    sellers = tmp_path / 'sellers.txt'
    sellers.write_text(
        'https://www.avito.ru/brands/one\n'
        'https://www.avito.ru/brands/fail\n'
        'https://www.avito.ru/brands/two\n',
        encoding='utf-8',
    )
    cfg = CollectorConfig(
        database_path=str(tmp_path / 'batch.db'),
        output_dir=str(tmp_path / 'output'),
        user_data_dir=str(tmp_path / 'browser_profile'),
    )
    collector = Collector(cfg)

    def fake_collect(self, url, details_mode=None, n=None, resume_run_id=None):
        if url.endswith('/fail'):
            raise RuntimeError('synthetic seller failure')
        return {
            'qualities': {
                'PROFILE': {'state': 'COMPLETE'},
                'CATALOG': {'state': 'COMPLETE'},
            },
            'manifest': {'research_ready': True},
            'zip_path': str(tmp_path / (url.rsplit('/', 1)[-1] + '.zip')),
        }

    monkeypatch.setattr(Collector, 'collect', fake_collect)
    events = []
    try:
        rows, summary = collector.batch(str(sellers), 'N', 10, progress_cb=events.append)
    finally:
        collector.close()

    assert [row['run_status'] for row in rows] == ['COMPLETED', 'FAILED', 'COMPLETED']
    assert len(events) == 6
    assert events[0] == {'event': 'start', 'index': 1, 'total': 3, 'seller': 'https://www.avito.ru/brands/one'}
    assert events[-1]['event'] == 'done' and events[-1]['index'] == 3 and events[-1]['total'] == 3
    assert summary.exists()
    stable = tmp_path / 'output' / 'batch_summary.json'
    assert stable.exists()
    assert json.loads(stable.read_text(encoding='utf-8')) == rows


def test_batch_emits_run_started_with_run_id_for_gui_progress(tmp_path):
    from types import SimpleNamespace
    from avito_collector.orchestrator import Collector

    sellers = tmp_path / 'sellers.txt'
    sellers.write_text('https://www.avito.ru/brands/one\n', encoding='utf-8')
    fake = SimpleNamespace(cfg=SimpleNamespace(output_dir=str(tmp_path / 'output')))

    def collect(url, details_mode=None, n=None, lifecycle_cb=None):
        assert lifecycle_cb is not None
        lifecycle_cb({'event': 'run_started', 'run_id': 'run-123', 'seller': url, 'requested_scope': {'DETAILS': True}})
        return {
            'run_id': 'run-123',
            'qualities': {'PROFILE': {'state': 'COMPLETE'}},
            'manifest': {'research_ready': False},
            'zip_path': str(tmp_path / 'missing-pack.zip'),
        }

    fake.collect = collect
    events = []
    rows, _summary = Collector.batch(fake, str(sellers), 'N', 10, progress_cb=events.append)
    assert [event['event'] for event in events] == ['start', 'run_started', 'done']
    assert events[1]['run_id'] == 'run-123'
    assert events[1]['index'] == 1 and events[1]['total'] == 1
    assert rows[0]['run_id'] == 'run-123'
