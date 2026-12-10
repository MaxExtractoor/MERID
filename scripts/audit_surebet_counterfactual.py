"""Counterfactual: buy every tail-window sure-bet eval at executable price.

Joins rejected_candidates.jsonl tail evals (TTE<=150s) against
kalshi_15m_markets settlement outcomes. For each (ticker, side) keeps the
latest-TTE eval (most banked settlement info) where model_p_selected>=0.90
and executable price >=85c — the "sure bet" the operator wants executed.

PnL per contract (cents): win -> (100 - px) - fee ; loss -> -px - fee.
Stratified by price band x TTE band. Read-only; no orders.
"""
import json, sqlite3, sys, collections

DB = 'data/kalshi_15m_markets.db'
DB = 'data/kalshi_15m_audit.db'
OUTCOMES = {}
con = sqlite3.connect(DB)
for tk, yo in con.execute("select market_ticker, yes_outcome from kalshi_15m_markets"):
    if yo is not None:
        OUTCOMES[tk] = int(yo)
con.close()
print(f"outcomes loaded: {len(OUTCOMES)}", flush=True)

# latest-TTE eval per (ticker, side) among sure-bet candidates
best = {}
path = 'logs/rejected_candidates.jsonl'
n = 0
with open(path, 'rb') as f:
    for line in f:
        n += 1
        if n % 200000 == 0:
            print(f"  scanned {n}", flush=True)
        try:
            d = json.loads(line)
        except Exception:
            continue
        if d.get('type') != 'rejected_candidate':
            continue
        try:
            tte = float(d.get('tte_seconds') or 9999)
        except Exception:
            continue
        if tte > 150 or tte < 10:
            continue
        side = d.get('side')
        px = d.get('executable_price_cents')
        if px is None:
            px = d.get('held_price_cents')
        try:
            px = float(px)
        except Exception:
            continue
        p = d.get('model_p_selected')
        try:
            p = float(p)
        except Exception:
            continue
        if p < 0.90 or px < 85 or px > 99.5:
            continue
        tk = d.get('ticker')
        if tk not in OUTCOMES:
            continue
        key = (tk, side)
        cur = best.get(key)
        if cur is None or tte < cur[0]:
            best[key] = (tte, px, p, d)

print(f"sure-bet (ticker,side) evals with outcome: {len(best)}", flush=True)

def band(px):
    if px < 90: return '85-90'
    if px < 94: return '90-94'
    if px < 96: return '94-96'
    if px < 98: return '96-98'
    return '98-99'

def tteband(t):
    if t <= 45: return '10-45s'
    if t <= 90: return '45-90s'
    return '90-150s'

agg = collections.defaultdict(lambda: [0, 0.0])  # key -> [n, pnl_cents]
detail = []
for (tk, side), (tte, px, p, d) in best.items():
    yo = OUTCOMES[tk]
    won = (side == 'yes' and yo == 1) or (side == 'no' and yo == 0)
    fee = float(d.get('fee_cents') or 0.0)
    pnl = (100.0 - px - fee) if won else (-px - fee)
    k = (band(px), tteband(tte))
    agg[k][0] += 1
    agg[k][1] += pnl
    detail.append((tk[-14:], side, round(tte), px, round(p, 3), 'W' if won else 'L', round(pnl, 2)))

print("\n=== counterfactual PnL (cents/contract, one entry per ticker-side) ===")
for k in sorted(agg):
    n_, pnl = agg[k]
    print(f"  px {k[0]:>7}  tte {k[1]:>8}  n={n_:>3}  pnl={pnl:>8.1f}c  avg={pnl/n_:>6.2f}c")

# also: what the system actually admitted (net_edge>0 records are rare); show near-miss band
tot_n = sum(v[0] for v in agg.values()); tot_p = sum(v[1] for v in agg.values())
print(f"\nTOTAL n={tot_n} pnl={tot_p:.1f}c avg={tot_p/max(tot_n,1):.2f}c")

# wins/losses by band for the favorite side overall
wl = collections.defaultdict(lambda: [0, 0])
for (tk, side), (tte, px, p, d) in best.items():
    yo = OUTCOMES[tk]
    won = (side == 'yes' and yo == 1) or (side == 'no' and yo == 0)
    wl[band(px)][0 if won else 1] += 1
print("\nwin/loss by price band:")
for b in ['85-90', '90-94', '94-96', '96-98', '98-99']:
    w, l = wl.get(b, [0, 0])
    n_ = w + l
    print(f"  {b}: {w}W/{l}L  winrate={w/max(n_,1)*100:.1f}%  breakeven~{(100-sum(1 for _ in [0]))/1:.0f}?")
