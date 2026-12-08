# Execution-Starvation Deep Audit — 2026-12-07

**Question:** which lanes/buckets is the model repeatedly trying to trade but
starved of execution, and would those unfilled intents have won or lost?
Conditioned on market conditions, time-of-day (UTC), and TTE.

**Sources** (all read-only; live DBs untouched):
- `data/kalshi_order_attempts.db` — every entry order attempt Aug 18 → Dec 7
  (27,473 entries; payload carries lane/owner/route/price/TTE/regime/EV).
- `data/decision_audit.db` — settlement spine + per-attempt book snapshots
  (point lookups only; DB is 8.2 GB live — bulk scans avoided deliberately).
- `logs/settlement_outcomes.jsonl` — 63,019 settled tickers (complete coverage).
- `logs/rejected_candidates.jsonl` (+3 rotations) — eval-level rejects, ~2.1 GB.
- Shadow cohorts: `late_taker_shadow`, `late_window_shadow`,
  `pinned_fav_maker_shadow`, `lwf_shadow`, `cheap_no_research`.
- `data/kalshi_fills.db` — realized fills for contrast.

**Windows:** primary = current build era **2026-12-02 → 12-07** (~5 days,
post-decision_audit rebuild). Attempts/shadows also summarized all-history.

**Counterfactual convention:** held-side settle-CF per contract =
`(win ? 100−cost : −cost) − entry_fee`, cost = limit/ask/bid per route basis,
qty = intended contracts (unfilled remainder for partials). Deduped to first
eval/attempt per `(ticker, side, lane/route/src)` — repeated re-quotes of the
same intent count once. **Quote-quality conditioning is the decisive cut**
(see §4).

---

## 1. Headline verdict

**The execution starvation is mostly *correct*.** Across ~14k deduped starved
intents in the current era, every apparently-profitable pocket dissolves under
proper conditioning:

| Starved cohort | Naive CF | After conditioning | Verdict |
|---|---|---|---|
| drift_fav / cbp / evidence_escape maker orders (50–84c) | **+~900c** | adverse-selection mirage — same lanes' *filled* trades lost −1,200c realized | correctly starved |
| settlement_convergence unfilled taker orders | **−209c** (140 intents) | n/a — would have *lost* | correctly starved |
| reject near-misses, all buckets | mixed | **−8,063c on WS-fresh quotes** (2,478 intents) | gates calibrated |
| deep longshots <10c near-miss | +4,652c naive | **−2,131c on fresh quotes**; +EV only on `REST_VERIFIED_DEGRADED` stale books | stale-quote artifact |
| pf maker-shadow 80–89c, TTE<300s | +1,339c naive | **~+75c on proper dedupe** — regime coin-flip (Dec-06 −693c / Dec-07 +714c), BTC-NO −480c toxic | noise, not edge |
| cheap_no / LWF / threshold_cell shadows | −7,000c+ | confirmed dead on every cut | correctly dark |

**The system's actual Dec-2+ bleed (−902c realized) came from *filled* trades**
(cbp −843c, drift_fav −339c), not from starvation. Starvation cost ≈ 0 after
conditioning; the forgone-profit headlines are mirages.

## 2. Order-attempt starvation (model submitted, never filled)

246 unfilled entry attempts since Dec 2 → **189 deduped intents** (198 filled
for contrast). Realized settle P&L by lane (canonical fills accounting):
settlement_convergence **+298c** (180 mkts — the workhorse, profitable),
evidence_escape −18c, drift_fav −339c, cbp **−843c**.

### Starved intents by lane (CF, deduped)

| lane | intents | WR | CF P&L | mechanism |
|---|---|---|---|---|
| drift_fav | 21 | 67% | **+376c** | maker 50–69c NO bids; rejects = `fill_adjusted_edge_below_threshold`, generic REJECTED |
| current_build_provisional | 9 | 78% | **+324c** | maker 70–84c BTC-NO; expired-sweep misses + edge rejects |
| evidence_cell_escape | 19 | 68% | +206c | maker 50–69c, TTE>600s, ATM moneyness |
| settlement_convergence | 140 | 96% | **−209c** | taker IOC rejects at 90–99c |

### Starvation mechanisms (settlement_convergence, the volume lane)

- `edge_lost_at_submit:not_marketable_coherent` — 54 intents, price moved
  between decision and submit. CF ≈ **+280c forgone**, but concentrated at
  97–99c where wins pay ~1c: economically ~breakeven.
- `reprice_would_cross` / `taker_buy_below_ask` — ~20 intents; the router
  refused to chase asks above the edge budget.
- **`reprice_would_cross side_ask 96c` on `KXBTC15M-26DEC020030-30`: −555c**
  and `market_repriced:favorable_drift:11c` on the same market: **−594c** —
  two rejects *saved* ~$11 on one market (BTC NO@92→96→99c chase refused;
  settled against the position).
- `expired_market_sweep*` cancels — 16 intents, **−98c**: resting orders that
  never filled would have *lost*.

### Starved by price bucket / TTE / hour (attempts)

- Buckets: 50–69c **+560c**, 70–84c **+297c** (the maker mid-band mirage),
  90–92c **−461c**, 60–150s TTE **−342c** vs 300–900s **+1,023c**.
- Hour: 05:00 UTC cluster **−1,102c** (99c settlement rejects), 10:00 UTC
  +625c — regime-dependent, not structural.
- Moneyness (book snapshots): ATM(±10) dominant; no clean moneyness edge.

## 3. Shadow cohorts (model evaluated, lane never armed)

95,330 evals → **8,270 deduped intents** (Dec 4→7 active files).

| lane | intents | WR | CF P&L | note |
|---|---|---|---|---|
| current_build_provisional (late_taker) | 918 | 53% | **+907c** | see §5 — partially survives conditioning |
| pinned_fav_shadow | 1,453 | 87% | **+1,041c** | see §5 — dissolves on conditioning |
| pinned_fav (in-band shadow) | 46 | 98% | +213c | tiny |
| settlement_convergence | 672 | 50% | −391c | consistent w/ attempts −209c |
| late_window / trend_favorite | 2,859 | ~50% | −1,365c | dead |
| threshold_cell | 70 | 43% | −1,049c | dead |
| evidence_escape | 1,142 | 46% | −2,664c | quarantine justified |
| cheap_no_research | 1,686 | 19% | −4,275c | corpse confirmed again |

By moneyness (shadows): ITM 25–100bps **+347c** (97% WR) is the only positive
zone; all OTM buckets −2,000c+. By book regime: `both_sides` −4,745c,
`one_sided_*` −2,657c — candidates on one-sided/degraded books lose.

## 4. Reject near-misses — the decisive quote-quality cut

`rejected_candidates.jsonl` near-miss subset (shortfall ≤3c or net-edge within
3c of threshold): 29.7k evals → **5,481 deduped intents** (coverage
Dec 4→6 at time of writing; parser continuing into Dec 3–4 + active file —
conclusions are structural, not coverage-sensitive).

**CF P&L by quote_state × price bucket:**

| quote_state | lt50 | 50–69 | 70–84 | 85–89 | 90–92 | 93 | 94–95 | 96–98 | 99+ | TOTAL |
|---|---|---|---|---|---|---|---|---|---|---|
| WS_FRESH_VERIFIED (n=2,478) | −2,131 | −2,548 | −1,783 | **+278** | −1,197 | −92 | −433 | −196 | +39 | **−8,063c** |
| REST_VERIFIED_DEGRADED (n=2,643) | +6,310 | −2,273 | −1,607 | −225 | −1,475 | −21 | −66 | +40 | +13 | +696c |
| NONE_UNTRUSTED / ? (n=360) | +590 | +803 | −600 | +69 | −1,062 | +57 | −508 | −76 | +5 | −722c |

- On **fresh, trusted quotes every near-miss bucket is negative** except a
  small 85–89c pocket (+278c, n=76) — the edge gates are correctly calibrated.
- The apparent sub-50c "profit" (+4,652c naive) is **entirely a
  degraded-book artifact**: `REST_VERIFIED_DEGRADED` +6,310c vs
  `WS_FRESH_VERIFIED` −2,131c on the same cohort. You cannot transact at
  stale quotes; the market already moved.
- By TTE (fresh quotes dominate): 600–900s −8,565c and 300–600s −4,652c are
  the toxic zones; 150–300s +1,569c and 60–150s +986c look positive *only*
  because degraded quotes concentrate there — on fresh quotes they too are
  negative-to-flat.
- Moneyness: slightly-OTM −25..−5bps +2,653c naive → also quote-state
  driven; ITM buckets −5,673c/−3,747c on fresh tape (favorites at ask are
  efficiently priced — no free edge).

## 5. The two pockets that survived conditioning — verdicts

### 5a. pf maker-shadow 80–89c, TTE<300s — NOISE, do not promote

Naive +1,339c → +422c on fresh quotes (n=190, WR 88.9%). Re-deduped per market
at first in-cell eval: n=580, **net ≈ +75c (+0.13c/contract) — breakeven**.

- **Regime coin-flip: Dec-05 +0.6c, Dec-06 −692.8c (n=219), Dec-07 +714.0c
  (n=194)** — opposite signs on consecutive days.
- TTE sub-bands unstable: 150–300s +83c, 60–150s **−90c**, <60s +82c.
- **BTC-NO cell: 56 intents, −480c** — consistently toxic.
- Hour-of-day: 11h −275c, 19h −262c vs 17h +233c, 10h +174c — session noise.

This is the 85–89c sub-band the Nov audits falsified under
ride-to-settlement; the maker-bid CF is regime luck, not edge.

### 5b. cbp late_taker shadow — the one live candidate, regime-fragile

`late_taker_shadow` records owned by `current_build_provisional`: **918
deduped intents, WR 52.8%, +907c CF (avg +0.99c/contract)** — survives
quote-age (<2s: +825c) and depth (>0: +1,107c) conditioning because it's a
*taker-at-ask* cohort (no queue-position mirage).

- **Structure:** all intents sit at TTE 150–300s (the late-taker lane's
  window). Sub-30c prices lose −729c; profit concentrates at px 30–50c
  (+711c), 70–85c (+452c), 85–95c (+379c).
- **Side asymmetry is the real signal:** BTC-YES +1,103c, SOL-YES +762c,
  DOGE-YES +681c, ETH-NO +339c, XRP-NO +198c vs BTC-NO **−889c**,
  SOL-NO −549c, ETH-YES −377c, XRP-YES −322c. Net ≈ a "crypto YES late-window
  momentum" phenomenon — economically adjacent to settlement_convergence but
  at TTE 150–300s and prices 30–95c (below its 90c floor).
- **Regime fragility:** by date Dec-04 +61c, Dec-05 +186c, Dec-06 +805c,
  **Dec-07 −145c** — the edge decayed to negative on the most recent day.
- WR 52.8% means profit comes from payoff asymmetry, not hit rate — fat
  left tail if the YES-momentum regime breaks (cf. the 12-07 BTC crash).

**Verdict:** worth *shadow-tracking*, not promotion. If the YES-side
70–95c / TTE 150–300s cell stays positive through the next regime, it's a
candidate for a bounded settlement-adjacent lane; the BTC-NO/SOL-NO/
ETH-YES/XRP-YES cells should stay excluded. n=918 over ~3.5 days is still
thin for a regime-conditional claim.

## 6. What the starvation is actually costing

Quantified forgone P&L, current era, honest conditioning:

- **Real execution starvation (orders rejected/canceled): ≈ −100c to +400c
  depending on lane — and the positive part is the maker adverse-selection
  mirage.** The only non-mirage component is settlement_convergence taker
  rejects ≈ +280c gross at 97–99c prices that are economically ~0 after fees.
- **Eval-level starvation (rejected_candidates near-miss): −8,063c on fresh
  quotes — i.e., the gates *saved* ~$80 vs naive CF.** This is the strongest
  evidence the veto stack is well-calibrated.
- **Shadow lanes: cheap_no −4,275c, evidence_escape −2,664c, LWF −650c,
  threshold_cell −1,049c, late_window −1,365c — all correctly dark.**
  pf_shadow +1,041c dissolves on conditioning (§5a). **cbp late_taker +907c
  is the lone survivor (§5b) — regime-fragile, Dec-07 already negative.**
- **Net honest answer: starvation costs approximately nothing today.** The
  model's unfilled intents are, on executable prices, correctly filtered.
  The realized −902c Dec-2+ bleed lives in *filled* cbp/drift trades, not in
  anything the gates blocked.

## 7. Conditions summary (what the user asked for)

- **Time-of-day (UTC):** no stable hourly edge anywhere. Worst clusters:
  05h (settlement 99c rejects −1.1k), 08h/11h/13h/19–20h (pf 80–89c negative
  sessions). Best: 10h, 15h, 17h, 21–23h — all regime-dependent.
- **TTE:** maker-lane starved profit lives at TTE 300–900s (where books are
  wide and model edge is real but unproven executable); settlement-tail
  starvation (60–150s) is *correctly* negative (−342c attempts). The
  80–89c/TTE<300s pf pocket is the only late-window candidate and it's noise.
- **Market conditions:** moneyness ITM(25–100bps) is the only positive shadow
  zone (+347c); OTM/longshot zones are toxic on fresh quotes; one-sided book
  regimes lose −2.7k; degraded quotes manufacture fake edge.
- **Asset×side:** the only coherent signal is cbp late-taker YES-side on
  BTC/SOL/DOGE (+2,546c combined) vs NO-side and ETH-YES/XRP-YES negative —
  a late-window crypto-YES momentum pocket adjacent to settlement_convergence
  coverage. BTC-NO is toxic in both the pf sub-90 pocket (−480c) and cbp
  late-taker (−889c) — consistent with the 12-07 BTC crash losses.

## 8. Caveats

- CF assumes fill at the quoted price; for maker bids this ignores queue
  position and adverse selection — the single biggest mirage source, and the
  reason filled-vs-starved P&L diverges so sharply in maker lanes.
- Reject near-miss coverage was Dec 4→6 (+active file still parsing at write
  time); conclusions are structural (quote-state split), not n-sensitive.
- Shadow candidates are eval-level: "would have won" ≠ "would have filled".
- Settle-hold CF ignores the exit stack; realized fills used canonical
  accounting (proceeds + settlement delta) which nets exits correctly.

## 9. Artifacts

- `data/_exec_audit/attempts.jsonl` — 27,473 parsed entry attempts w/ economics
- `data/_exec_audit/shadow_candidates.jsonl` — 121k settled shadow evals
- `data/_exec_audit/rejects_nearmiss.jsonl` — near-miss reject subset (growing)
- `data/_exec_audit/settlements.pkl`, `cohorts.json`, `realized.pkl`,
  `attempt_snaps.pkl`
- Scripts: `scripts/_exec_starvation_parse_rejects.py`,
  `_exec_starvation_parse_shadows.py`, `_exec_starvation_aggregate.py`
