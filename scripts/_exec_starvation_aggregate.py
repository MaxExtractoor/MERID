"""Aggregate starved-candidate cohorts -> CF win/loss by lane x bucket x asset x side x TTE x hour x moneyness.

Inputs:
  data/_exec_audit/attempts.jsonl          (order attempts, has 'cf' precomputed? no - recompute here)
  data/_exec_audit/shadow_candidates.jsonl (has win/pnl per record)
  data/_exec_audit/rejects_nearmiss.jsonl  (optional, when parser finishes)
  data/_exec_audit/settlements.pkl
Output: data/_exec_audit/cohorts.json + console summary
"""
import json, pickle, collections, datetime, math, os, sys

settle = pickle.load(open('data/_exec_audit/settlements.pkl','rb'))
SINCE = datetime.datetime(2026,12,2,tzinfo=datetime.timezone.utc).timestamp()  # current-build era

def bucket_px(c):
    if c is None: return '?'
    if c < 50: return 'lt50'
    if c < 70: return '50-69'
    if c < 85: return '70-84'
    if c < 90: return '85-89'
    if c < 93: return '90-92'
    if c < 94: return '93'
    if c < 96: return '94-95'
    if c < 99: return '96-98'
    return '99+'

def bucket_tte(t):
    if t is None: return '?'
    if t <= 60: return '<=60s'
    if t <= 150: return '60-150s'
    if t <= 300: return '150-300s'
    if t <= 600: return '300-600s'
    if t <= 900: return '600-900s'
    return '>900s'

def bucket_dist(d):
    # d = signed distance in bps favoring held side (pos = ITM-ish for held side)
    if d is None: return '?'
    if d <= -100: return 'deep_OTM(<-100bps)'
    if d <= -25: return 'OTM(-100..-25)'
    if d <= -5: return 'slightly_OTM(-25..-5)'
    if d < 5: return 'ATM(+-5bps)'
    if d < 25: return 'slightly_ITM(5..25)'
    if d <= 100: return 'ITM(25..100)'
    return 'deep_ITM(>100bps)'

def _reject_dist_bps(r):
    """underlying_distance_from_strike is absolute spot-strike; convert to held-side-signed bps."""
    d = r.get('dist'); k = r.get('strike')
    if d is None or not k: return None
    try:
        bps = d / float(k) * 1e4
    except Exception:
        return None
    return bps if r.get('side') == 'yes' else -bps

class Agg:
    __slots__=('n','qty','nw','pnl','evals')
    def __init__(self): self.n=0; self.qty=0.0; self.nw=0; self.pnl=0.0; self.evals=0
    def add(self, win, pnl, qty=1.0, evals=1):
        self.n+=1; self.qty+=qty; self.nw+= 1 if win else 0; self.pnl+=pnl*qty; self.evals+=evals
    def row(self):
        return {'intents':self.n,'evals':self.evals,'qty':round(self.qty,1),
                'wr':round(self.nw/max(self.n,1),3),'pnl_c':round(self.pnl,1)}

def dedupe_first(recs, keyfn):
    """Keep first record per dedupe key (earliest ts)."""
    seen={}
    for r in sorted(recs, key=lambda x:x['ts']):
        k=keyfn(r)
        if k not in seen: seen[k]=r
    return list(seen.values())

def agg_dim(records, keyfn, min_n=1, qty_key='qty'):
    out=collections.defaultdict(Agg)
    for r in records:
        k=keyfn(r)
        if k is None: continue
        out[k].add(r['win'], r['pnl'], r.get(qty_key,1.0))
    return { '|'.join(str(x) for x in (k if isinstance(k,tuple) else (k,))): v.row()
            for k,v in out.items() if v.n>=min_n}

def agg_all(recs, dims, dedupe_key=None):
    """Return {dim_name: {cohort: stats}} computed on deduped intents."""
    dd = dedupe_first(recs, dedupe_key) if dedupe_key else recs
    res={}
    for name,fn in dims:
        res[name]=agg_dim(dd,fn)
    return res, len(dd), len(recs)

# ---------------- load attempts ----------------
attempts=[]
for line in open('data/_exec_audit/attempts.jsonl'):
    r=json.loads(line)
    if r['ts'] < SINCE: continue
    ry=settle.get(r['ticker'])
    if ry is None or r['cost'] is None: continue
    if r['held'] not in ('yes','no'): continue
    win=(r['held']=='yes')==bool(ry)
    unfilled=max(r['qty']-r.get('filled_qty',0.0),0.0)
    fee=r['fee_pc'] or 0.0
    pnl_pc=(100.0-r['cost'] if win else -r['cost'])-fee
    cls = 'FILLED' if r['status']=='FILLED' else ('REJECTED' if r['status']=='REJECTED' else 'CANCELED_NF')
    attempts.append({'ts':r['ts'],'ticker':r['ticker'],'asset':r['asset'],'side':r['held'],
        'px':r['cost'],'qty':(r.get('filled_qty') or r['qty']) if cls=='FILLED' else unfilled,
        'win':win,'pnl':pnl_pc,'pnl_pc':pnl_pc,'lane':r['lane'] or '?','route':r['route'] or '?','cls':cls,
        'tte':r['tte'],'regime':r['regime'],'hour':datetime.datetime.utcfromtimestamp(r['ts']).hour,
        'src':'attempt','reason':r.get('route_reason') or r.get('term_reason')})
starved_att=[a for a in attempts if a['cls']!='FILLED' and a['qty']>0.001]
filled_att=[a for a in attempts if a['cls']=='FILLED']
print(f'attempts since Dec2: total={len(attempts)} starved={len(starved_att)} filled={len(filled_att)}')

# ---------------- load shadow candidates ----------------
shadows=[]
if os.path.exists('data/_exec_audit/shadow_candidates.jsonl'):
    for line in open('data/_exec_audit/shadow_candidates.jsonl'):
        r=json.loads(line)
        ts=r.get('ts')
        ep = datetime.datetime.fromisoformat(str(ts).replace('Z','+00:00')).timestamp() if isinstance(ts,str) else ts
        if ep is None or ep < SINCE: continue
        dist = r.get('dist')
        if dist is None and r.get('lmny') is not None:
            try: dist = float(r['lmny']) * 1e4 * (1 if r['side'] == 'yes' else -1)
            except Exception: dist = None
        shadows.append({'ts':ep,'ticker':r['ticker'],'asset':r.get('asset'),'side':r['side'],
            'px':r['px'],'qty':1.0,'win':r['win'],'pnl':r['pnl'],'pnl_pc':r['pnl'],
            'lane':r.get('lane') or r.get('src'),'route':r.get('src'),'cls':'SHADOW',
            'tte':r.get('tte'),'regime':r.get('regime'),'hour':r.get('hour'),
            'src':r.get('src'),'flags':r.get('flags'),'p':r.get('p'),'ev':r.get('ev'),
            'dist':dist,'lmny':r.get('lmny'),'z':r.get('z'),'vol':r.get('vol')})
print(f'shadow candidates since Dec2: {len(shadows)}')

# ---------------- load rejects near-miss ----------------
rejects=[]
if os.path.exists('data/_exec_audit/rejects_nearmiss.jsonl'):
    for line in open('data/_exec_audit/rejects_nearmiss.jsonl'):
        r=json.loads(line)
        ts=r.get('ts')
        try: ep=datetime.datetime.fromisoformat(str(ts).replace('Z','+00:00')).timestamp()
        except Exception: continue
        if ep < SINCE: continue
        ry=settle.get(r.get('ticker'))
        if ry is None or r.get('px') is None: continue
        side=r.get('side')
        if side not in ('yes','no'): continue
        win=(side=='yes')==bool(ry)
        fee=r.get('fee') or 0.0
        pnl=(100.0-r['px'] if win else -r['px'])-fee
        rejects.append({'ts':ep,'ticker':r['ticker'],'asset':r.get('asset'),'side':side,
            'px':r['px'],'qty':1.0,'win':win,'pnl':pnl,'pnl_pc':pnl,
            'lane':r.get('lane') or '?','route':r.get('route') or '?','cls':'REJECT_NEAR',
            'tte':r.get('tte'),'regime':None,'hour':datetime.datetime.utcfromtimestamp(ep).hour,
            'src':'reject_nearmiss','reason':r.get('reason'),'sub':r.get('subreason'),
            'reject':r.get('reject'),'shortfall':r.get('shortfall'),'net_edge':r.get('net_edge'),
            'thresh':r.get('thresh'),'p':r.get('p_model'),'ev':r.get('ev_c'),
            'dist': _reject_dist_bps(r),  # held-side-signed bps
            'qstate':r.get('qstate'),'bimb':r.get('bimb'),'bucket':r.get('bucket')})
print(f'reject near-miss since Dec2: {len(rejects)}')

ALL = {'ATTEMPT_STARVED':starved_att, 'ATTEMPT_FILLED':filled_att,
       'SHADOW':shadows, 'REJECT_NEAR':rejects}
DEDUPE = {
    'ATTEMPT_STARVED': lambda r:(r['ticker'],r['side'],r['lane']),
    'ATTEMPT_FILLED': lambda r:(r['ticker'],r['side'],r['lane']),
    'SHADOW':         lambda r:(r['ticker'],r['side'],r['src']),
    'REJECT_NEAR':    lambda r:(r['ticker'],r['side'],r['route'],r['lane']),
}
DIMS = [
    ('by_lane', lambda r:(r['lane'],)),
    ('by_route', lambda r:(r['route'],)),
    ('by_px_bucket', lambda r:(bucket_px(r['px']),)),
    ('by_asset_side', lambda r:(r['asset'],r['side'])),
    ('by_tte', lambda r:(bucket_tte(r.get('tte')),)),
    ('by_hour', lambda r:(r.get('hour'),)),
    ('by_lane_px', lambda r:(r['lane'],bucket_px(r['px']))),
    ('by_regime', lambda r:(str(r.get('regime'))[:30] if r.get('regime') else None,)),
    ('by_mny', lambda r:(bucket_dist(r.get('dist')),)),
    ('by_asset', lambda r:(r['asset'],)),
]

result={}
for name,recs in ALL.items():
    if not recs: continue
    dd = dedupe_first(recs, DEDUPE[name])
    print(f'\n########## {name}: evals/attempts={len(recs)} deduped_intents={len(dd)} ##########')
    result[name]={'_n_evals':len(recs),'_n_intents':len(dd),'dims':{}}
    for dim,fn in DIMS:
        result[name]['dims'][dim]=agg_dim(dd,fn)
    d=result[name]['dims']
    print('-- by lane (deduped intents) --')
    for k,v in sorted(d['by_lane'].items(), key=lambda x:-x[1]['pnl_c'])[:15]:
        print(f"  {k:45} intents={v['intents']:5} wr={v['wr']:.2f} pnl={v['pnl_c']:>10}c qty={v['qty']:>8}")
    print('-- by px bucket --')
    for k,v in sorted(d['by_px_bucket'].items(), key=lambda x:x[0]):
        print(f"  {k:10} intents={v['intents']:5} wr={v['wr']:.2f} pnl={v['pnl_c']:>10}c")
    print('-- by tte --')
    for k,v in sorted(d['by_tte'].items(), key=lambda x:x[0]):
        print(f"  {k:10} intents={v['intents']:5} wr={v['wr']:.2f} pnl={v['pnl_c']:>10}c")
    if name in ('SHADOW','REJECT_NEAR'):
        print('-- by moneyness --')
        for k,v in sorted(d['by_mny'].items(), key=lambda x:x[0]):
            print(f"  {k:22} intents={v['intents']:5} wr={v['wr']:.2f} pnl={v['pnl_c']:>10}c")
        print('-- by regime --')
        for k,v in sorted(d['by_regime'].items(), key=lambda x:-x[1]['pnl_c'])[:10]:
            print(f"  {k:32} intents={v['intents']:5} wr={v['wr']:.2f} pnl={v['pnl_c']:>10}c")

with open('data/_exec_audit/cohorts.json','w') as f:
    json.dump(result,f,indent=1)
print('\nwrote data/_exec_audit/cohorts.json')
