"""Fill-realized bias instrument: claimed edge -> actual fill -> settlement, per cohort.

The missing layer between eval-level counterfactual (edge_bias.by_source, which
assumes every eval fills at quoted px) and ledger P&L.  For each order attempt
since Dec 2 we compute, per contract:

  claimed   = ev_net (net edge claimed at decision time, cents)
  realized  = settlement pnl of the FILLED qty at attempt cost px - fee
  cf_unfill = settlement pnl the UNFILLED qty would have made at same px - fee

Adverse selection shows up as:  mean(realized) << mean(cf over all qty)
concentrated in maker/post-only cohorts.  Claim-vs-fill-realized gap =
mean(claimed) - mean(realized)  is the TRUE bias incl. selection effects.

Cohorts: asset | side | lane | route | post_only | price_band | tte_band
Outputs: data/_exec_audit/fill_realized_bias.json + console tables.
"""
import json, pickle, collections, datetime, math, os

settle = pickle.load(open('data/_exec_audit/settlements.pkl', 'rb'))
SINCE = datetime.datetime(2026, 12, 2, tzinfo=datetime.timezone.utc).timestamp()

def px_band(c):
    if c is None: return '?'
    if c < 50: return 'lt50'
    if c < 70: return '50-69'
    if c < 75: return '70-74'
    if c < 80: return '75-79'
    if c < 85: return '80-84'
    if c < 90: return '85-89'
    if c < 95: return '90-94'
    return '95+'

def tte_band(t):
    if t is None: return '?'
    if t <= 60: return '<=60s'
    if t <= 150: return '60-150s'
    if t <= 300: return '150-300s'
    if t <= 600: return '300-600s'
    return '>600s'

class Cell:
    __slots__ = ('n', 'qty', 'fq', 'uq', 'claim_s', 'real_s', 'cfu_s', 'cfall_s',
                 'wins', 'losses', 'shortfall_s', 'n_px')
    def __init__(self):
        self.n = 0; self.qty = 0.0; self.fq = 0.0; self.uq = 0.0
        self.claim_s = 0.0; self.real_s = 0.0; self.cfu_s = 0.0; self.cfall_s = 0.0
        self.wins = 0; self.losses = 0; self.shortfall_s = 0.0; self.n_px = 0
    def add(self, claim, pnl_pc, fq, uq, cost, econ, win):
        self.n += 1; self.qty += fq + uq; self.fq += fq; self.uq += uq
        self.claim_s += claim * (fq + uq)
        if fq > 0:
            self.real_s += pnl_pc * fq
            self.cfall_s += pnl_pc * fq
            if win: self.wins += fq
            else: self.losses += fq
        if uq > 0:
            self.cfu_s += pnl_pc * uq
            self.cfall_s += pnl_pc * uq
        if econ is not None and cost is not None:
            self.shortfall_s += (cost - econ) * fq   # + = paid more than econ px
            self.n_px += fq
    def row(self):
        fq = max(self.fq, 1e-9)
        allq = max(self.qty, 1e-9)
        realized_pc = self.real_s / fq if self.fq > 0 else float('nan')
        cfu_pc = self.cfu_s / max(self.uq, 1e-9) if self.uq > 0 else float('nan')
        cfall_pc = self.cfall_s / allq
        return {
            'att': self.n, 'qty': round(self.qty, 1), 'fill_rate': round(self.fq / allq, 3),
            'claimed_pc': round(self.claim_s / allq, 2) if allq else None,
            'realized_pc': round(realized_pc, 2) if self.fq > 0 else None,
            'cf_unfilled_pc': round(cfu_pc, 2) if self.uq > 0 else None,
            'cf_all_pc': round(cfall_pc, 2),
            # adverse selection = CF on the UNFILLED population minus realized on FILLED
            'adv_sel_gap_pc': round(cfu_pc - realized_pc, 2) if (self.fq > 0 and self.uq > 0) else None,
            'claim_real_gap_pc': round(self.claim_s / allq - realized_pc, 2) if self.fq > 0 else None,
            'wr_filled': round(self.wins / max(self.wins + self.losses, 1e-9), 3),
            'px_shortfall_c': round(self.shortfall_s / max(self.n_px, 1e-9), 2) if self.n_px else None,
        }

cells = collections.defaultdict(Cell)
tot = Cell()
n_skip = 0
for line in open('data/_exec_audit/attempts.jsonl'):
    r = json.loads(line)
    if r['ts'] < SINCE: continue
    ry = settle.get(r['ticker'])
    if ry is None or r.get('cost') is None: continue
    held = r.get('held')
    if held not in ('yes', 'no'): continue
    cost = float(r['cost']); fee = float(r.get('fee_pc') or 0.0)
    win = (held == 'yes') == bool(ry)
    pnl_pc = (100.0 - cost if win else -cost) - fee
    qty = float(r.get('qty') or 0.0)
    fq = float(r.get('filled_qty') or 0.0)
    if r.get('status') == 'FILLED':
        fq = max(fq, 1e-9) if fq <= 0 else fq
    uq = max(qty - fq, 0.0) if r.get('status') != 'FILLED' else max(qty - fq, 0.0)
    if qty <= 0 and fq <= 0: continue
    if qty <= 0: qty = fq
    uq = max(qty - fq, 0.0)
    claim = float(r.get('ev_net') if r.get('ev_net') is not None else (r.get('gross_edge') or 0.0))
    econ = r.get('econ_px')
    econ = float(econ) if econ is not None else None
    asset = r.get('asset') or r['ticker'].split('-')[0].replace('KX','')
    side = held
    lane = r.get('lane') or '?'
    route = r.get('route') or '?'
    po = 'maker' if (r.get('post_only') or route in ('maker_bid','post_only','maker')) else 'taker?'
    pb = px_band(cost); tb = tte_band(r.get('tte'))
    keys = [
        ('asset|side', f'{asset}|{side}'),
        ('asset|side|lane', f'{asset}|{side}|{lane}'),
        ('asset|side|route', f'{asset}|{side}|{route}'),
        ('asset|side|pxband', f'{asset}|{side}|{pb}'),
        ('asset|side|pxband|route', f'{asset}|{side}|{pb}|{route}'),
        ('side|pxband', f'{side}|{pb}'),
        ('side|pxband|route', f'{side}|{pb}|{route}'),
        ('side|pxband|po', f'{side}|{pb}|{po}'),
        ('lane|side|pxband', f'{lane}|{side}|{pb}'),
        ('all', 'ALL'),
    ]
    for name, k in keys:
        cells[(name, k)].add(claim, pnl_pc, fq, uq, cost, econ, win)
    tot.add(claim, pnl_pc, fq, uq, cost, econ, win)
    n_skip += 0

out = {'generated': datetime.datetime.now(datetime.timezone.utc).isoformat(),
       'since': '2026-12-02', 'dims': {}}
for (dim, k), c in sorted(cells.items()):
    row = c.row()
    if row['att'] < 3: continue
    out['dims'].setdefault(dim, {})[k] = row
json.dump(out, open('data/_exec_audit/fill_realized_bias.json', 'w'), indent=1)

def show(dim, filt=None, n=25):
    d = out['dims'].get(dim, {})
    rows = [(k, v) for k, v in d.items() if (filt is None or filt(k, v))]
    rows.sort(key=lambda kv: -(kv[1]['qty'] or 0))
    print(f'\n=== {dim} ===')
    print(f"{'cohort':42} {'att':>4} {'fill%':>6} {'claim':>6} {'real':>6} {'cfU':>6} {'cfAll':>6} {'advSel':>7} {'c-r gap':>7} {'wr':>5}")
    for k, v in rows[:n]:
        f = lambda x: f'{x:>6}' if isinstance(x, (int, float)) else f'{"-":>6}'
        print(f"{k:42} {v['att']:>4} {v['fill_rate']:>6.2f} {f(v['claimed_pc'])} {f(v['realized_pc'])} "
              f"{f(v['cf_unfilled_pc'])} {f(v['cf_all_pc'])} {f(v['adv_sel_gap_pc'])} {f(v['claim_real_gap_pc'])} {v['wr_filled']:>5.2f}")

show('all')
show('side|pxband|route', lambda k, v: v['att'] >= 8, 30)
show('asset|side|pxband|route', lambda k, v: v['att'] >= 8 and ('75-79' in k or '80-84' in k or '85-89' in k), 30)
show('lane|side|pxband', lambda k, v: v['att'] >= 8, 30)
print('\nwrote data/_exec_audit/fill_realized_bias.json')
