"""Parse rejected_candidates.jsonl rotations -> compact near-miss records + coarse aggregates.

Streams ~2.1GB across active + rotated files. Keeps per-row detail only for
near-miss subset (shortfall<=3c or net_edge>=-0.02); everything else goes into
coarse counters. Output: data/_exec_audit/rejects_nearmiss.jsonl + rejects_agg.json
"""
import json, glob, pickle, collections, os, sys, time

FILES = [
    'logs/rejected_candidates.jsonl.20261206-132624',
    'logs/rejected_candidates.jsonl.20261205-095408',
    'logs/rejected_candidates.jsonl.20261204-035039',
    'logs/rejected_candidates.jsonl',
]
OUT_NM = 'data/_exec_audit/rejects_nearmiss.jsonl'
OUT_AGG = 'data/_exec_audit/rejects_agg.json'

def fnum(v):
    try: return float(v)
    except Exception: return None

t0 = time.time()
n_rows = 0
nm_written = 0
# coarse aggregates over ALL rows: count by (route, price_bucket, reject top-family)
agg_route_bucket = collections.Counter()
agg_reason = collections.Counter()
# near-miss detail records
nm = open(OUT_NM, 'w', encoding='utf-8')

for path in FILES:
    if not os.path.exists(path):
        print('missing', path); continue
    print('parsing', path, flush=True)
    with open(path, 'r', encoding='utf-8', errors='replace') as f:
        for line in f:
            n_rows += 1
            try:
                d = json.loads(line)
            except Exception:
                continue
            if d.get('type') != 'rejected_candidate':
                continue
            route = d.get('route') or '?'
            pb = d.get('price_bucket') or '?'
            cr = d.get('canonical_reason') or d.get('reject_reason') or '?'
            agg_route_bucket[(route, pb, cr)] += 1
            agg_reason[cr] += 1
            # near-miss criteria
            sf = fnum(d.get('true_shortfall_cents'))
            ne = fnum(d.get('net_edge'))
            th = fnum(d.get('edge_threshold')) or fnum(d.get('dynamic_threshold'))
            near = False
            if sf is not None and sf <= 3.0: near = True
            if ne is not None and th is not None and (th - ne) * 100.0 <= 3.0 and ne > -0.05: near = True
            if not near:
                continue
            side = d.get('side')
            sv = (d.get('side_verdicts') or {}).get(side) or {}
            px = fnum(d.get('executable_price_cents'))
            if px is None: px = fnum(d.get('held_price_cents'))
            fee = fnum(d.get('fee_cents'))
            tte = fnum(d.get('tte_seconds'))
            dist = fnum(d.get('underlying_distance_from_strike'))
            rec = {
                'ts': d.get('event_ts_utc'),
                'ticker': d.get('ticker'), 'asset': d.get('asset'),
                'side': side, 'route': route,
                'lane': sv.get('admission_owner'),
                'adm_decision': sv.get('admission_decision'),
                'adm_reason': sv.get('admission_reason'),
                'px': px, 'basis': d.get('entry_price_basis'),
                'fee': fee, 'tte': tte,
                'dist': dist, 'spot': fnum(d.get('spot_price')),
                'strike': fnum(d.get('strike_price')),
                'mny': fnum(d.get('log_moneyness')),
                'p_model': fnum(d.get('model_p_selected')),
                'net_edge': ne, 'thresh': th, 'shortfall': sf,
                'bucket': pb,
                'reason': cr, 'subreason': d.get('structural_subreason'),
                'reject': d.get('reject_reason'),
                'qstate': d.get('quote_state'),
                'bimb': fnum(d.get('book_imbalance')),
                'qty': fnum(d.get('intended_quantity')),
                'ev_c': fnum(sv.get('eff_ev_cents')) or fnum(sv.get('conservative_net_ev_cents')),
            }
            nm.write(json.dumps(rec) + '\n')
            nm_written += 1
            if nm_written % 20000 == 0:
                print(f'  {nm_written} near-miss rows, {n_rows} total, {time.time()-t0:.0f}s', flush=True)
    print(f'  done {path}: {n_rows} rows total, {time.time()-t0:.0f}s', flush=True)
nm.close()
agg = {
    'route_bucket_reason': { '|'.join(k): v for k, v in agg_route_bucket.items()},
    'reason': dict(agg_reason),
    'n_rows': n_rows, 'n_nearmiss': nm_written,
}
with open(OUT_AGG, 'w') as f:
    json.dump(agg, f)
print('DONE', n_rows, 'rows,', nm_written, 'near-miss,', f'{time.time()-t0:.0f}s')
