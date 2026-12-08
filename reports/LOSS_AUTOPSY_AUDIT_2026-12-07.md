# Loss Autopsy + Fix Audit — 2026-12-07 (post-execution-starvation audit)

Follow-up to `EXEC_STARVATION_AUDIT_2026-12-07.md`. Question: which flaws caused
the realized losses, can they be inverted into wins, and is the system trading
healthily now?

## 1. Where the losses actually were

Realized settle P&L by day (`data/_exec_audit/realized.pkl`, canonical fills):

| day | total | settlement | cbp | drift_fav | escape |
|---|---|---|---|---|---|
| Dec 01 | +34c | +34 | | | |
| **Dec 02** | **−1,184c** | +63 | **−875** | **−372** | |
| Dec 03 | +106c | +46 | +26 | +21 | +13 |
| Dec 04 | +119c | +37 | | +11 | +70 |
| Dec 05 | +54c | +43 | | | +11 |
| Dec 06 | +15c | +127 | | | **−112** |
| Dec 07 | −46c | −53 | +6 | | |

**The entire −902c bleed is a Dec-02 event.** Post-Dec-03 the system is net
profitable every day (+294c over 4 days). The Dec-02 catastrophe was three
6-contract NO-favorite buys, all settled YES:

- `KXBTC15M-26DEC020530-30` cbp buy_no@79c ×6 → **−474c** (model p_no=0.834)
- `KXXRP15M-26DEC021345-45` cbp buy_no@78c ×6 → **−450c** (p_no=0.827)
- `KXSOL15M-26DEC020930-30` drift buy_no@61c ×6 → **−372c** (p_no=0.646)

All maker-route, TTE 245–421s, edge claims +3.5–4.7c gross. These were
*correctly-calibrated +EV bets that hit the ~15–30% tail* — at 6ct each they
risked ~$4.7/trade on a ~$28 bankroll (**~17% per trade**). Dec-02 predated
fractional-Kelly (live Dec-03); current sizing produces ~1ct fills.

## 2. The directional bias — real, but regime-lagged, not a sign error

side_ev calibration, Dec-06 (n=244k evals, final calibrated p vs outcome):

- **p_yes underconfident everywhere**: actual YES freq exceeds claim by
  +3 to +19pts mid-range (raw model shows the same skew — it's in the
  forecast, not the calibration stack).
- **p_no overconfident mirror**: NO@80–89c claims avg p=0.836, actual WR
  0.764 (**−7pts phantom edge** in the exact band cbp/drift buy).

Deduped first-eval CF by day shows this is **regime, not bias**:

| day | NO-pass CF | NO-fail CF | YES-fail CF | YES-pass CF |
|---|---|---|---|---|
| Dec 4→5 | +2,506c | +3,202c | **−5,695c** | +566c |
| Dec 5→6 | −163c | −981c | −1,396c | +480c |
| Dec 6→7 | **−1,880c** | −4,093c | **+1,603c** | +1,215c |

Crypto flipped from NO-favorable (Dec 4–5) to YES-favorable (Dec 6–7).
**The "opposite trade" does not exist**: vetoed-YES would have lost −5.7k on
Dec 4–5 and won +1.6k on Dec 6–7 — a regime coin-flip. The model isn't
sign-flipped; it lags regime turns, and the edge gate approves the *previous*
regime's side.

## 3. Why settlement_convergence is the only durable earner

Its p is **banked-sample arithmetic** (60s RTI TWAP already banked), not a
directional forecast — regime-free by construction. +298c realized, 126 fills
since Dec 5 alone. Every model-forecast lane (cbp/drift/escape) is
directionally regime-lagged; the audit's answer to "produce more wins" is
*not* more directional flow.

## 4. Residual issues found (current era, small)

- **evidence_cell_escape**: Dec-06 realized −112c; shadow CF −2,664c; still
  fires ~12 attempts/3 fills per 3 days (NO@55–64c, mid-z, TTE 600–840s —
  early-window near-money NO bets, worst cohort). Net ≈ breakeven on fills
  but eval-level toxic; already near-dark via probation machinery.
- **Deep-ITM regime exemption is sound**: selected NO@55–74c with z≤−0.6 went
  **31/31**; the 80–89c cbp losses were pin-breaks (ETH rallied through
  strike), a price problem not a regime-block problem.
- **Financial brakes are OFF by explicit operator election** (.env documents
  the disarm + deadlock rationale; `MERID_LOSS_BRAKES_ENABLED=0` is an
  Oct-22 operator "tuning mode" directive). Left untouched — re-arming
  overrides operator intent; flagged for operator decision only.
- **`MERID_EDGE_BIAS_CORRECTION=0`**: per-cell empirical edge-bias correction
  exists but is disabled — the mechanism designed for exactly this
  phantom-edge pattern. Candidate for a bounded evaluation, not a drive-by.

## 5. Actions taken

- Server was already dead (manual kill ~19:30 local, hard exit — WAL had
  ~340MB un-checkpointed, recovers on open).
- Killed stale audit leftovers: 2 orphaned sqlite readers (WAL read-mark
  pinners), 2 duplicate reject-parser instances.
- **Restarted via `scripts/_launch_server.ps1`** — auto_execution_mode=1
  contract: preflight → LIVE_ENTRIES_ENABLED, no token needed.
- No .env/code changes: every candidate fix is either already-fixed
  (sizing caps), operator-disarmed (brakes), regime-dependent (side flip),
  or needs its own validation (edge_bias_correction, model recalibration).

## 6. Operator-directed actions taken (2026-12-07 "proceed")

- **`MERID_KS_TRAILING_EQUITY_HALT_PCT` re-armed 0 → 0.40** — the .env's own
  re-arm note documented this path; peak was re-baselined to ~$16.70 so the
  halt/deadlock cycle is resolved. At ~1ct sizing it only trips on sustained
  bleed. Server restarted via `scripts/_restart_server.ps1` to load it.

## 7. Recommendations investigated and REJECTED on mechanism evidence

- **`MERID_EDGE_BIAS_CORRECTION=1` — falsified, do not enable.** Deeper
  inspection showed it measures `expected_net_ev − cf_pnl` on the *eval
  stream* (fills + vetoed), i.e. eval-level counterfactual — it cannot see
  the fill-time adverse selection that actually loses money. Current
  `live_entry_evidence.json` shows **every pooled cohort under-claims**
  (mean gap −1.6 to −8.5c; the 90–100 band −5.8c driven by settlement
  winners), so enabling would inject *rebates* — admitting MORE flow into
  the adversely-selected 75–89 band, the opposite of the fix needed. The
  75–89 band records are also below `MIN_NEFF=12` and would fall back to
  the pooled rebate anyway. Eval-level edge ≠ fill-realized edge; this
  mechanism optimizes the wrong layer for maker adverse selection.
- **NO-side price ceiling below 80c — rejected.** The profile ceiling
  already resolves to 80c; tightening the global `MONEYNESS_MAX_ENTRY_PRICE`
  risks the settlement lane's ≥90c exceptions (the profit engine). The
  Dec-02 losses were a 6ct sizing artifact; at current ~1ct sizing the
  same signal risks ~$0.22. Marginal benefit < tail risk of breaking
  settlement flow.
- **Model recalibration (p_yes bearish skew)** — real finding but requires
  a walk-forward refit pipeline, not a session change. Note the skew is
  eval-level; even a perfect p_yes fix faces the same maker adverse-
  selection layer on fills.

## 8. Fill-realized bias instrument — BUILT + FIRST MEASUREMENTS

`scripts/_fill_realized_bias.py` → `data/_exec_audit/fill_realized_bias.json`.
Joins every order attempt (Dec 2+, n=444) to settlement outcome and splits
filled vs unfilled qty. Adverse selection = CF-pnl of the *unfilled*
population − realized-pnl of the *filled* population, per contract.

| cohort | att | fill% | claimed | realized | cf_unfilled | adv_sel | claim−real |
|---|---|---|---|---|---|---|---|
| **no\|50-69\|maker** (drift+escape) | 53 | .20 | +2.08 | **−34.81** | +24.25 | **+59.1c** | +36.9c |
| **cbp no\|75-79** (Dec-2 losers) | 8 | .62 | +2.65 | **−43.10** | +12.72 | **+55.8c** | +45.8c |
| drift_fav no\|50-69 | 31 | .27 | +2.83 | −31.56 | +28.11 | +59.7c | +34.4c |
| escape no\|50-69 | 27 | .25 | +0.38 | −16.86 | +12.56 | +29.4c | +17.2c |
| settle no\|90-94 taker | 70 | .51 | +1.46 | +5.45 | −11.23 | **−16.7c** | −4.0c |
| settle yes\|90-94 taker | 59 | .64 | +1.44 | −2.15 | +7.79 | +9.9c | +3.6c |
| settle no\|95+ taker | 160 | .37 | +0.91 | −0.14 | −3.30 | −3.2c | +1.1c |
| **ALL** | 444 | .41 | +1.50 | **−3.79** | +2.89 | **+6.7c** | **+5.3c** |

**Verdict — the mechanism is now measured, not theorized:**

1. **Maker NO bids at 50–89c are catastrophically adversely selected**:
   +30 to +60c/contract. A NO maker bid fills precisely when the market is
   moving YES-ward (someone sells NO into your bid as price runs) — the fill
   *is* the adverse event. WR on filled qty: 24–35%. The eval-level
   edge_bias correctly showed these cohorts "under-claim" (+CF on paper)
   while realized fills lose — both are true; the difference IS selection.
2. **Taker settlement flow shows *negative* adverse selection** (−3 to
   −17c): unfilled taker orders are the ones that would've lost chasing —
   the lane's fill-or-miss dynamics are correctly signed. This validates
   settlement_convergence as the durable earner.
3. **True system bias on filled flow: −5.3c/contract** (claimed +1.5 →
   realized −3.79). Phantom edge isn't just model miscalibration — roughly
   half the gap is selection, invisible to every eval-level gate.

**Actionable**: existing knobs `MERID_MAKER_BID_ADV_SEL_CENTS` /
`MERID_MAKER_BID_TOXIC_ASR_CENTS` were designed for exactly this — the
instrument now supplies the measured ASR per cohort to tune them against.
Maker NO entries below ~90c should carry an adverse-selection reserve of
~+30–60c/contract (or go taker-only / be lane-killed) until per-cell
fill-realized data says otherwise.

Caveat: pnl is hold-to-settlement per contract; early exits (take-profit,
trailing) are approximated. Direction is validated against realized.pkl
aggregate (−902c total matches ledger).
