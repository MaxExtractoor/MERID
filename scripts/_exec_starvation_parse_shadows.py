"""Extract settle-joinable candidate records from shadow cohort jsonl files.

Output: data/_exec_audit/shadow_candidates.jsonl  (one compact record per candidate eval)
Fields normalized across sources: ts, ticker, asset, side, src, lane, px, fee,
tte, hour, dist_bps, regime, p_model, ev, flags...
"""
import json, os, pickle, datetime, math

settle = pickle.load(open('data/_exec_audit/settlements.pkl','rb'))
OUT = 'data/_exec_audit/shadow_candidates.jsonl'

def ts_epoch(ts):
    try:
        return datetime.datetime.fromisoformat(str(ts).replace('Z','+00:00')).timestamp()
    except Exception:
        return None

def hour_of(ts):
    e = ts_epoch(ts) if isinstance(ts, str) else ts
    if e is None: return None
    return datetime.datetime.utcfromtimestamp(e).hour

def dist_bps(spot, strike, side):
    try:
        s, k = float(spot), float(strike)
        if not s or not k: return None
        d = (s - k) / k * 1e4
        return d if side == 'yes' else -d
    except Exception:
        return None

def w(path):
    if not os.path.exists(path): return
    with open(path, 'r', encoding='utf-8', errors='replace') as f:
        for line in f:
            try: d = json.loads(line)
            except Exception: continue
            yield d

def emit(rec):
    tk = rec.get('ticker')
    ry = settle.get(tk) if tk else None
    if ry is None: return  # unsettled or unknown
    side = rec.get('side')
    if side not in ('yes','no'): return
    px = rec.get('px')
    if px is None or px <= 0 or px >= 100: return
    win = (side == 'yes') == bool(ry)
    fee = rec.get('fee') or 0.0
    pnl = (100.0 - px if win else -px) - fee
    rec['win'] = win; rec['pnl'] = pnl; rec['ry'] = int(ry)
    rec['hour'] = hour_of(rec.get('ts'))
    OUT_F.write(json.dumps(rec) + '\n')

OUT_F = open(OUT, 'w', encoding='utf-8')
n = 0

# ---- late_taker_shadow: taker at side ask ----
for d in w('logs/late_taker_shadow.jsonl'):
    side = d.get('side'); 
    if side == 'yes': px = d.get('yes_ask_cents')
    elif side == 'no': px = d.get('no_ask_cents')
    else: continue
    emit({'ts': d.get('event_ts_utc'), 'src': 'late_taker_shadow', 'ticker': d.get('ticker'),
          'asset': d.get('asset'), 'side': side, 'px': px, 'fee': d.get('taker_fee_cents'),
          'tte': d.get('tte_seconds'), 'lane': d.get('admission_owner'),
          'p': d.get('p_calibrated'), 'ev': d.get('net_edge_taker') or d.get('fee_inclusive_edge'),
          'regime': d.get('regime'), 'flags': {'sel': d.get('was_selected'), 'bf': d.get('bookflow_block')},
          'dist': dist_bps(d.get('spot_price') if 'spot_price' in d else None, None, side)})
    n += 1

# ---- pinned_fav_maker_shadow: maker at entry_price_cents ----
for d in w('logs/pinned_fav_maker_shadow.jsonl'):
    emit({'ts': d.get('event_ts_utc'), 'src': 'pf_maker_shadow', 'ticker': d.get('ticker'),
          'asset': d.get('asset'), 'side': d.get('side'), 'px': d.get('entry_price_cents'),
          'fee': d.get('maker_fee_est_cents'), 'tte': d.get('tte_seconds'),
          'lane': 'pinned_fav_shadow', 'p': d.get('p_selected'),
          'ev': d.get('maker_ev_est_cents'), 'regime': None,
          'flags': {'inband': d.get('in_live_band'), 'wq': d.get('would_qualify'),
                    'gates': [d.get('gate_min_p_pass'), d.get('gate_min_ev_pass'),
                              d.get('gate_tte_pass'), d.get('gate_moneyness_pass'), d.get('gate_daily_cap_pass')]},
          'dist': dist_bps(d.get('spot_price'), d.get('strike_price'), d.get('side'))})
    n += 1

# ---- cheap_no_research: side, taker at side ask / maker at side bid ----
for d in w('logs/cheap_no_research.jsonl'):
    side = d.get('side')
    if side == 'yes':
        px_t, px_m = d.get('yes_ask_cents'), d.get('yes_bid_cents')
        fee_t, fee_m = d.get('fee_cents_taker'), d.get('fee_cents_maker')
    else:
        px_t, px_m = d.get('no_ask_cents'), d.get('no_bid_cents')
        fee_t, fee_m = d.get('fee_cents_taker'), d.get('fee_cents_maker')
    for mode, px, fee in (('taker', px_t, fee_t), ('maker', px_m, fee_m)):
        if px is None: continue
        emit({'ts': d.get('event_ts_utc'), 'src': f'cheap_no_{mode}', 'ticker': d.get('ticker'),
              'asset': d.get('asset'), 'side': side, 'px': px, 'fee': fee,
              'tte': d.get('tte_seconds'), 'lane': 'cheap_no_research',
              'p': d.get('p_no_calibrated'), 'ev': d.get('net_edge_taker') if mode=='taker' else d.get('net_edge_maker'),
              'regime': d.get('regime'), 'flags': {'sel': d.get('was_selected'), 'tier': d.get('research_tier'),
                                                    'elig': d.get('research_eligible'), 'excl': d.get('research_exclusions')},
              'lmny': d.get('log_moneyness'), 'z': d.get('z_score')})
        n += 1

# ---- lwf_shadow candidate records ----
for d in w('logs/lwf_shadow.jsonl'):
    if d.get('type') != 'lwf_shadow': continue
    side = d.get('side')
    # exec_limit_cents is the lane's assumed exec price; fall back to side ask
    px = d.get('exec_limit_cents')
    if px is None:
        px = d.get('ask_cents')
    role = d.get('exec_role') or '?'
    emit({'ts': d.get('event_ts_utc'), 'src': f'lwf_{role}', 'ticker': d.get('ticker'),
          'asset': d.get('asset'), 'side': side, 'px': px,
          'fee': d.get('taker_fee_cents') if role == 'taker' else None,
          'tte': d.get('tte_seconds'), 'lane': d.get('lane') or d.get('admission_owner'),
          'p': d.get('p_calibrated_side') or d.get('p_effective'),
          'ev': d.get('margin_lane_cents') or d.get('engine_net_edge_taker'),
          'regime': d.get('regime') or d.get('dir_regime'),
          'flags': {'sel': d.get('engine_was_selected'), 'admit': d.get('lane_would_admit'),
                    'verdict': d.get('lane_verdict'), 'fail': d.get('first_failed_stage'),
                    'exec': d.get('exec_assumption')},
          'dist': dist_bps(d.get('spot_price'), d.get('strike'), side),
          'z': d.get('z_cushion'), 'vol': d.get('annualized_vol')})
    n += 1

# ---- late_window_shadow: window-level; model favorite = higher-priced side at its ask ----
for d in w('logs/late_window_shadow.jsonl'):
    ya, na = d.get('yes_ask_cents'), d.get('no_ask_cents')
    if ya is None or na is None: continue
    # favorite side = the expensive contract (market-implied leader)
    if ya >= na:
        side, px = 'yes', ya
    else:
        side, px = 'no', na
    # fee estimate: taker ~ use 1.5c flat worst-case? use kalshi approx later; store 0 and flag
    emit({'ts': d.get('ts_utc'), 'src': 'late_window_shadow', 'ticker': d.get('ticker'),
          'asset': d.get('asset'), 'side': side, 'px': px, 'fee': 0.0,
          'tte': d.get('seconds_to_expiry'), 'lane': 'late_window',
          'p': None, 'ev': None, 'regime': None,
          'flags': {'rej': d.get('rejection_reason'), 'hypo': d.get('hypothetical_mode'),
                    'band': d.get('tte_band_10s'), 'extra': d.get('extra')},
          'dist': dist_bps(d.get('spot_price'), d.get('strike'), side),
          'vol': d.get('annualized_vol')})
    n += 1

OUT_F.close()
print('emitted settled candidates:', n)
