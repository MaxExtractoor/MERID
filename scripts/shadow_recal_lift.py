#!/usr/bin/env python
"""Shadow replay: what would MERID_RECAL_TWO_SIDED have done on recent evals?

Loads the decision spine (side-evals with calibrated_probability,
executable_entry_price_cents, expected_net_ev_cents, cf_status,
settled_yes) and the refit tail-calibration artifact carrying per-knot
counts, then computes the bounded lift ``adjust_*`` would add on top of
today's cap-only behavior.

Approximation (documented, conservative where it matters):
  * ``calibrated_probability`` is the post-pipeline p (tail cap + streaming
    tighten already applied).  We treat it as the flag-off tail output and
    add ``_lift_delta(capped=calibrated_p, observed, n_eff)`` — this can
    *overstate* the lift when the true pre-tail p was higher (smaller gap),
    so flip counts are an upper bound.
  * ``expected_net_ev_cents`` is linear in p to first order, so
    ``net_ev_flag_on ≈ net_ev + lift*100`` cents.
  * Settlement-lane evals skip tail calibration entirely — excluded.

Outputs a JSON report + console summary to reports/.
"""
import json
import os
import sys
import time
from pathlib import Path

os.environ.setdefault("MERID_RECAL_TWO_SIDED", "1")  # enable lift math for replay

import numpy as np
import pandas as pd

sys.path.insert(0, ".")
from merid.risk.probability.tail_calibrator import (  # noqa: E402
    TailProbabilityCalibrator,
    _pava_isotonic_full,
)

SPINE = "data/decision_spine.pkl"
ARTIFACT = "data/probability_tail_calibration_v3.json"
OUT = "reports/recal_lift_shadow.json"
DAYS = 4.0


def main() -> int:
    t0 = time.time()
    cal = TailProbabilityCalibrator.from_dict(json.load(open(ARTIFACT)))
    print(f"calibrator loaded: yes_knots={len(cal.yes_held_prices)} "
          f"no_knots={len(cal.no_held_prices)} dual_no={cal.no_curve_is_dual}")

    df = pd.read_pickle(SPINE)
    print(f"spine: {df.shape} loaded {time.time()-t0:.0f}s")

    cutoff = time.time() - DAYS * 86400
    df = df[
        (df["decision_ts"] >= cutoff)
        & (df["executable"] == True)  # noqa: E712
        & (df["counterfactual_execution_status"].isin(
            ["FULLY_EXECUTABLE", "PARTIALLY_EXECUTABLE", None]))
        & (df["calibrated_probability"].notna())
        & (df["executable_entry_price_cents"].notna())
        & (~df["decision_lane"].fillna("").str.contains("settlement", case=False))
    ].copy()
    print(f"eligible evals last {DAYS}d: {len(df)}")

    px = df["executable_entry_price_cents"].astype(float) / 100.0
    p = df["calibrated_probability"].astype(float).clip(0.0, 1.0)
    side = df["side"].astype(str).str.lower()
    asset = df["ticker"].astype(str).str.extract(r"^KX([A-Z]+)15M", expand=False).fillna("").str.upper()
    df = df.assign(asset=asset)

    # Vectorized observed/n_eff lookup per row via the calibrator's step
    # functions.  Per-asset curves used when populated (same rule as
    # adjust_*: asset sub-curve if has_asset_curve else pooled).
    obs = np.empty(len(df))
    neff = np.empty(len(df))
    for a in asset.unique():
        mask = (asset == a).to_numpy()
        sub = cal._asset_curve(a)
        c = sub if sub is not None else cal
        for s in ("yes", "no"):
            sm = mask & (side == s).to_numpy()
            if not sm.any():
                continue
            prices = px.to_numpy()[sm]
            if s == "yes":
                kx, ky, kn = c.yes_held_prices, c.yes_actual_probs, c.yes_held_n
            else:
                kx, ky, kn = c.no_held_prices, c.no_actual_probs, c.no_held_n
            idx = np.searchsorted(np.asarray(kx), prices, side="left")
            idx = np.clip(idx, 0, len(kx) - 1)
            # searchsorted side='left' gives first knot >= price — matches
            # _lookup's "first x >= price" semantics.
            obs[sm] = np.asarray(ky)[idx]
            if kn is not None:
                neff[sm] = np.asarray(kn)[idx]
            else:
                neff[sm] = np.nan

    capped = np.minimum(p, obs + cal.buffer)

    # _lift_delta vectorized: gates + shrink + cap
    min_neff = cal._recal_min_neff()
    lift_cap = cal._recal_lift_cap()
    prior_k = cal._recal_prior_k()
    z = cal._recal_lift_z()
    gap = obs - capped
    se = np.sqrt(np.maximum(obs * (1.0 - obs), 1e-9) / np.maximum(neff, 1e-9))
    lift = np.where(
        (neff >= min_neff) & (gap > z * se) & (gap > 0),
        np.minimum(gap * (neff / (neff + prior_k)), lift_cap),
        0.0,
    )
    p_flag_on = np.minimum(capped + lift, obs + cal.buffer)
    # flag can only raise p vs today; clamp at observed+buffer already done.
    delta_p = np.maximum(0.0, p_flag_on - p)
    lift_cents = delta_p * 100.0

    net_ev = df["expected_net_ev_cents"].astype(float)
    net_ev_flag = net_ev + lift_cents

    out = {
        "artifact": ARTIFACT,
        "window_days": DAYS,
        "n_evals": int(len(df)),
        "n_lift_positive": int((lift_cents > 1e-9).sum()),
        "lift_cents": {
            "mean": float(lift_cents.mean()),
            "p50": float(np.percentile(lift_cents, 50)),
            "p90": float(np.percentile(lift_cents, 90)),
            "p99": float(np.percentile(lift_cents, 99)),
            "max": float(lift_cents.max()),
        },
        "flips": {
            "net_ev_gt0_today": int((net_ev > 0).sum()),
            "net_ev_gt0_flag_on": int((net_ev_flag > 0).sum()),
            "newly_positive": int(((net_ev <= 0) & (net_ev_flag > 0)).sum()),
            "newly_positive_fully_exec": int(
                ((net_ev <= 0) & (net_ev_flag > 0)
                 & (df["counterfactual_execution_status"] == "FULLY_EXECUTABLE")).sum()
            ),
        },
        "by_exclusion_reason_top": df.assign(
            lift_cents=lift_cents, net_ev_flag=net_ev_flag
        ).groupby("exclusion_reason").agg(
            n=("lift_cents", "size"),
            mean_lift_c=("lift_cents", "mean"),
            newly_pos=("net_ev_flag", lambda s: int(((net_ev.loc[s.index] <= 0) & (s > 0)).sum())),
        ).sort_values("n", ascending=False).head(15).to_dict("index"),
        "by_lane": df.assign(lift_cents=lift_cents).groupby(
            df["decision_lane"].fillna("none")
        ).agg(n=("lift_cents", "size"), mean_lift_c=("lift_cents", "mean")).to_dict("index"),
        "by_asset": df.assign(lift_cents=lift_cents).groupby("asset").agg(
            n=("lift_cents", "size"), mean_lift_c=("lift_cents", "mean"),
            p90_lift_c=("lift_cents", lambda s: float(np.percentile(s, 90))),
        ).to_dict("index"),
    }

    Path(OUT).parent.mkdir(exist_ok=True)
    with open(OUT, "w") as f:
        json.dump(out, f, indent=2, default=str)

    print(json.dumps({k: out[k] for k in ("n_evals", "n_lift_positive", "lift_cents", "flips")}, indent=1))
    print(f"wrote {OUT} ({time.time()-t0:.0f}s total)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
